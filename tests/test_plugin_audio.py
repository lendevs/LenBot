import asyncio
import base64
import io
import json
from pathlib import Path
import wave

import pytest
from websockets.asyncio.server import serve

from len_bot.audio_assets import MAX_AUDIO_BYTES, inspect_audio
from len_bot.next.config import load_host_config
from len_bot.next.models.client import ChatModel
from len_bot.next.persona.profile import load_persona
from len_bot.next.platform.feishu import Feishu
from len_bot.next.platform.messages import ChatMessage, Segment, Sender, _body, render_body
from len_bot.next.platform.onebot import OneBot, _is_heavy_action
from len_bot.next.platform.telegram import Telegram
from len_bot.next.plugins import codec
from len_bot.next.plugins.delivery import prepare_parts
from len_bot.next.plugins.host import PluginHost
from len_bot.next.runtime.network import NetworkRuntime
from len_bot.next.storage.store import Store
from len_bot.plugin import Audio, Mention, Text
from len_bot.plugin_testing import PluginTest
from test_scene_commands_protocol import SCENE, Peer, until, write_config


@pytest.fixture
def wav_bytes():
    output = io.BytesIO()
    with wave.open(output, 'wb') as audio:
        audio.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\0\0' * 80)
    return output.getvalue()


@pytest.mark.asyncio
async def test_audio_is_a_standalone_part_and_description_is_rendered(wav_bytes):
    audio = Audio(wav_bytes, 'short sample')
    prepared = await prepare_parts('demo', [Text('Hi'), Mention('onebot:123'), audio, Text('Bye')], 50, '1')
    assert [[item.type for item in part.segments] for part in prepared] == [
        ['reply', 'text', 'mention'], ['audio'], ['text']]
    assert prepared[1].audio_bytes == wav_bytes
    summary = '[语音1：插件 demo 提供的语音说明：short sample]'
    assert render_body(prepared[1].segments) == summary
    assert _body(prepared[1].segments, audio={}) == summary
    assert _body(prepared[1].segments, audio={1: 'transcription'}) == '[语音1：transcription]'
    audio_first = await prepare_parts('demo', [audio, Text('Bye')], 50, '1')
    assert [[item.type for item in part.segments] for part in audio_first] == [['audio'], ['reply', 'text']]
    assert audio_first[1].segments[0] == Segment('reply', {'id': '1'})
    assert codec.part_from(codec.part_value(audio)) == audio
    assert repr(wav_bytes) not in repr(audio)


@pytest.mark.asyncio
@pytest.mark.parametrize('data', [b'', b'unknown', b'RIFF\0\0\0\0WAVE', None])
async def test_invalid_audio_rejected_before_any_delivery(data, wav_bytes):
    with pytest.raises(ValueError):
        await prepare_parts('demo', [Text('Hi'), Audio(b'X' * (MAX_AUDIO_BYTES + 1) if data is None else data,
                                                       'sample')], 50, None)
    for description in (' ', None):
        with pytest.raises(ValueError, match='非空内容说明'):
            Audio(wav_bytes, description)


@pytest.mark.parametrize('data', [b'OggS\0' + b'\0' * 21 + b'\1\1x', b'\xff\xfb\x90\x00',
                                  b'ID3\x04\0\0\0\0\0\0x', b'#!SILK_V3x', b'\x02#!SILK_V3x', b'#!AMR\nx'])
def test_recognizes_supported_media_headers(data):
    inspect_audio(data)


def test_wav_truncated_audio_and_process_payload_are_rejected(wav_bytes):
    with pytest.raises(ValueError):
        inspect_audio(wav_bytes[:-4])
    with pytest.raises(ValueError):
        codec.part_from({'audio': '*', 'description': 'sample'})
    with pytest.raises(ValueError, match='10000000'):
        codec.part_value(Audio(b'x' * (MAX_AUDIO_BYTES + 1), 'sample'))


VOICE_PLUGIN = '''
from len_bot.plugin import Audio, Plugin, Text, command
from pathlib import Path

class Voice(Plugin):
    @command('voice', 'send a generated fixture')
    async def voice(self, ctx, args):
        data = Path(__file__).with_name('sample.wav').read_bytes()
        label = 'sample ' + self.ctx.config['token']
        if args == 'mixed':
            result = await ctx.reply_parts([Text('first'), Audio(data, label), Text('not sent')])
        elif args == 'outlet':
            result = await self.ctx.send_audio(ctx.scene, data, label)
        elif args == 'missing':
            try:
                await self.ctx.send_parts(ctx.scene, [Audio(data, label)], reply_to='missing')
            except ValueError as error:
                await ctx.set_kv('result', {'status': 'rejected', 'identifiers': [], 'error': str(error)})
            return
        else:
            result = await ctx.reply_audio(data, label)
        await ctx.set_kv('result', {'status': result.status, 'identifiers': list(result.message_ids)})
'''
SECRET = 'synthetic-secret-value'


def package(path: Path, wav_bytes: bytes, *, isolation: str = 'inline', send: bool = True) -> Path:
    path.mkdir(parents=True)
    sample = Path(__file__).parent / 'fixtures/plugins/sample/plugin.toml'
    manifest = sample.read_text(encoding='utf-8').split('[config.')[0].replace('name = "sample"', 'name = "voice"')
    manifest += f'isolation = "{isolation}"\nchat_platforms = ["onebot"]\npermissions = {json.dumps(["send"] if send else [])}\n'
    manifest += '[config.token]\ntype = "secret"\ndescription = "synthetic fixture"\n'
    (path / 'plugin.toml').write_text(manifest, encoding='utf-8')
    (path / '__init__.py').write_text(VOICE_PLUGIN, encoding='utf-8')
    (path / 'sample.wav').write_bytes(wav_bytes)
    return path


@pytest.mark.asyncio
async def test_sdk_harness_captures_audio_with_redacted_description(tmp_path, wav_bytes):
    async with PluginTest(package(tmp_path / 'voice', wav_bytes), config={'token': SECRET}) as bot:
        assert await bot.message('/voice')
        audio, = bot.deliveries[-1].parts
        assert isinstance(audio, Audio) and audio.data == wav_bytes
        assert audio.description.startswith('sample ') and SECRET not in audio.description
        assert bot.deliveries[-1].status == 'simulated'
        with pytest.raises(PermissionError, match='未在场景'):
            await bot.host.send_parts('voice', 'onebot:group:999', [audio], None)


@pytest.mark.asyncio
async def test_audio_obeys_send_permission(tmp_path, wav_bytes):
    async with PluginTest(package(tmp_path / 'voice', wav_bytes, send=False), config={'token': SECRET}) as bot:
        with pytest.raises(PermissionError, match='permissions.*send'):
            await bot.host.send_parts('voice', SCENE, [Audio(wav_bytes, 'sample')], None)
        assert not bot.deliveries


@pytest.mark.asyncio
@pytest.mark.parametrize(('adapter', 'platform', 'scene'), [(Telegram, 'telegram', 'telegram:group:-1'),
                                                             (Feishu, 'feishu', 'feishu:group:oc_fake')])
async def test_unsupported_platform_fails_without_contacting_transport(adapter, platform, scene, wav_bytes):
    message = ChatMessage('1', platform, platform + ':bot', scene, None,
                          Sender(platform + ':bot', 'Bot', None, None), 1, [Segment('audio', {})],
                          None, False, True, 'simulated')
    result = await object.__new__(adapter).send_message(message, audio_bytes=wav_bytes)
    assert result.status == 'failed' and result.platform_message_id is None
    assert 'not supported' in result.error


class VoicePeer(Peer):
    reject_record = False

    async def serve(self, websocket):
        self.socket = websocket
        async for frame in websocket:
            request = json.loads(frame)
            self.sequence += 1
            failed = False
            if request['action'] == 'send_group_msg':
                self.sends.append(request['params'])
                failed = self.reject_record and any(part['type'] == 'record' for part in request['params']['message'])
            data = ({'user_id': 90001, 'nickname': 'Test bot'} if request['action'] == 'get_login_info'
                    else {'message_id': 900000 + self.sequence})
            await websocket.send(json.dumps({'status': 'failed' if failed else 'ok', 'retcode': 100 if failed else 0,
                                             'data': None if failed else data, 'echo': request['echo']}))


class ReceiptHost(PluginHost):
    def __init__(self, config):
        super().__init__(config, core_tools=set())
        self.receipts = asyncio.Queue()

    async def set_kv(self, plugin, key, value):
        await super().set_kv(plugin, key, value)
        if (plugin, key) == ('voice', 'result'):
            self.receipts.put_nowait(value)


@pytest.mark.asyncio
@pytest.mark.parametrize('isolation', ['inline', 'process'])
async def test_voice_through_real_host_and_onebot_with_receipts(tmp_path, wav_bytes, isolation):
    peer = VoicePeer()
    package(tmp_path / 'plugins' / 'voice', wav_bytes, isolation=isolation)
    async with serve(peer.serve, '127.0.0.1', 0) as server:
        write_config(tmp_path, onebot={'mode': 'forward_ws', 'request_timeout_seconds': 1,
                                       'ws_url': f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}'},
                     plugins={'paths': ['plugins'], 'voice': {'token': SECRET}})
        path = tmp_path / 'lenbot.config.json'
        source = json.loads(path.read_text())
        source['scenes'][SCENE]['plugins'] = ['voice']
        path.write_text(json.dumps(source, ensure_ascii=False))
        config = load_host_config(tmp_path)
        plugins = ReceiptHost(config)
        with Store(config.database) as store:
            async with ChatModel(config.model_settings('mind')) as model:
                runtime = NetworkRuntime(config, [(config.scene_config(SCENE), load_persona(tmp_path / 'persona'))],
                                         store, model, plugins=plugins)
                task = asyncio.create_task(runtime.run(manage_signals=False))
                try:
                    await until(lambda: runtime.status == 'running', 10)
                    await until(lambda: plugins.plugins['voice'].status == 'running', 10)
                    await peer.say('/voice outlet')
                    await until(lambda: len(peer.sends) == 1, 5)
                    assert peer.sends[0]['message'] == [
                        {'type': 'record', 'data': {'file': 'base64://' + base64.b64encode(wav_bytes).decode('ascii')}}]
                    assert _is_heavy_action('send_group_msg', {'message': [{'type': 'record', 'data': {}}]})
                    result = await asyncio.wait_for(plugins.receipts.get(), 10)
                    assert result['status'] == 'sent' and len(result['identifiers']) == 1
                    record = store.find_message(SCENE, result['identifiers'][0])
                    assert record.reply_to is None and record.send_status == 'sent'
                    assert record.segments[0].type == 'audio'
                    assert 'sample ' in render_body(record.segments) and SECRET not in render_body(record.segments)
                    audio_report = store.db.execute(
                        "SELECT content FROM plugin_events WHERE plugin='voice' AND content LIKE '%语音说明%'").fetchone()[0]
                    assert 'sample ' in audio_report and SECRET not in audio_report

                    await peer.say('/voice missing')
                    result = await asyncio.wait_for(plugins.receipts.get(), 10)
                    assert result['status'] == 'rejected' and '没有平台消息 missing' in result['error']
                    assert len(peer.sends) == 1

                    peer.reject_record = True
                    await peer.say('/voice mixed')
                    result = await asyncio.wait_for(plugins.receipts.get(), 10)
                    assert result['status'] == 'partial' and len(result['identifiers']) == 1
                    assert [[part['type'] for part in send['message']] for send in peer.sends] == [
                        ['record'], ['reply', 'text'], ['record']]
                finally:
                    runtime.stop()
                    await asyncio.wait_for(task, 10)


@pytest.mark.asyncio
async def test_onebot_rejects_mixed_audio_before_transport(wav_bytes):
    bot = object.__new__(OneBot)
    voice = Segment('audio', {})
    for segments, data, reply_to in [([voice, Segment('text', {'text': 'hi'})], wav_bytes, None),
                                     ([voice, voice], wav_bytes, None), ([voice], None, None),
                                     ([voice], wav_bytes, '1'), ([Segment('text', {'text': 'hi'})], wav_bytes, None)]:
        message = ChatMessage('1', 'onebot', 'onebot:99', SCENE, None, Sender('onebot:99', 'Bot', None, None),
                              1, segments, reply_to, False, True, 'simulated')
        result = await bot.send_message(message, audio_bytes=data)
        assert result.status == 'failed' and result.platform_message_id is None
