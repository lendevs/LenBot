"""Model tool and OneBot boundaries for persistent attention over loopback HTTP."""

import asyncio
import json
from dataclasses import replace

import pytest
from pydantic import ValidationError

from len_bot.next.chat.attention import SceneRunner
from len_bot.next.chat.declarations import AttentionArguments
from len_bot.next.chat.session import Chat
from len_bot.next.configuration.chat import AttentionDeclarations, Proactive, TurnDisposition
from len_bot.next.models.client import ChatModel, ToolCall
from len_bot.next.storage.store import Store
from test_native_tool_calls import SCENE, _instance, _receive, _unused_wait
from test_next_native_models import peer_server

START = 1790000000.0


def message(user, ident, text, *, direct=False, reply=None):
    segments = [{'type': 'text', 'data': {'text': text}}]
    if direct:
        segments.insert(0, {'type': 'at', 'data': {'qq': '90001'}})
    if reply is not None:
        segments.insert(0, {'type': 'reply', 'data': {'id': str(reply)}})
    return {'post_type': 'message', 'message_type': 'group', 'self_id': 90001, 'group_id': 80001,
            'user_id': user, 'message_id': ident, 'time': int(START),
            'sender': {'nickname': '匿名成员', 'role': 'member'}, 'message': segments}


def response(name, args, ident):
    body = {'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [
        {'id': ident, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}]},
        'finish_reason': 'tool_calls'}], 'usage': {'prompt_tokens': 100, 'completion_tokens': 20}}
    return 200, 'application/json', json.dumps(body).encode()


def config_for(root, mode='enforce'):
    config, persona = _instance(root)
    config.attention.declarations = AttentionDeclarations(mode=mode)
    config.attention.disposition = TurnDisposition(mode='record' if mode == 'record' else 'enforce')
    config.compaction.input_tokens = 20000
    config.models.roles.mind.context_window_tokens = 64000
    config.attention.direct_idle_seconds = config.attention.focus_idle_seconds = 0
    return config, persona


@pytest.mark.parametrize('args', [
    {'action': 'resolve'}, {'action': 'drop', 'id': 'i1', 'reason': 'extra'},
    {'action': 'intend', 'when': [], 'minutes': 2, 'reason': '等待'},
    {'action': 'intend', 'when': [{'type': 'at', 'minutes': 2}], 'minutes': 2, 'reason': '等待'},
    {'action': 'intend', 'when': [{'type': 'at', 'minutes': 3}], 'minutes': 2, 'reason': '等待'},
    {'action': 'intend', 'when': [{'type': 'at', 'minutes': 1}, {'type': 'person', 'people': ['onebot:1']}],
     'match': 'all', 'minutes': 2, 'reason': '等待'},
    {'action': 'intend', 'when': [{'type': 'topic', 'keywords': [' ']}], 'minutes': 2, 'reason': '等待'},
    {'action': 'intend', 'when': [{'type': 'person', 'people': ['unqualified']}], 'minutes': 2, 'reason': '等待'},
])
def test_tool_rejects_incomplete_or_unexecutable_conditions(args):
    with pytest.raises(ValidationError):
        AttentionArguments.model_validate(args)


@pytest.mark.parametrize('value', [{'max_intents': 0}, {'max_minutes': 0}, {'max_conditions': True}, {'sweep_pressure': 2}])
def test_configuration_rejects_invalid_bounds_and_removed_experiments(value):
    with pytest.raises(ValidationError):
        AttentionDeclarations.model_validate(value)


@pytest.mark.asyncio
async def test_model_intent_survives_unrelated_closed_turn_and_restart(tmp_path):
    config, persona = config_for(tmp_path)
    closed = {'state': 'closed', 'minutes': 5}
    replies = [
        response('attention', {'action': 'intend', 'when': [{'type': 'person', 'people': ['onebot:70001']}],
                              'minutes': 60, 'reason': '等待报错日志', 'end_turn': True, 'disposition': closed}, 'c1'),
        response('end_turn', {'disposition': closed}, 'c2'),
        response('attention', {'action': 'keep', 'id': 'i1', 'end_turn': True}, 'c3'),
        response('attention', {'action': 'resolve', 'id': 'i1', 'end_turn': True, 'disposition': closed}, 'c4'),
    ]
    requests, events, now = [], [], [START]
    server = await peer_server(replies, requests)
    async with server:
        config.models.providers['synthetic'].base_url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
        with Store(config.database, now=lambda: now[0]) as store:
            async with ChatModel(config.model_settings('mind')) as model:
                def runner():
                    value = SceneRunner(Chat(config, persona, store, model, now=lambda: now[0]), events.append)
                    value.closing = True
                    return value
                live = runner()
                live.receive(message(70001, 1, '安装失败', direct=True))
                await asyncio.wait_for(live.run(), 5)
                assert live.state.declared.find('i1').reason == '等待报错日志'
                now[0] += 10
                live.receive(message(70002, 2, '天气如何', direct=True))
                await asyncio.wait_for(live.run(), 5)
                assert live.state.disposition.state == 'closed'
                live = runner()
                now[0] += 10
                receipt = live.receive(message(70001, 3, '先去吃饭'))
                assert receipt['wake_verdict']['woke'] and receipt['wake_verdict']['channel'] == 'attention'
                assert live.state.pending.channel == 'attention'
                await asyncio.wait_for(live.run(), 5)
                assert live.state.declared.find('i1')
                now[0] += 10
                live.receive(message(70001, 4, '报错日志如下'))
                await asyncio.wait_for(live.run(), 5)
                assert live.state.declared.intents == []
                now[0] += 1
                live.receive(message(70001, 5, '嗯'))
                assert live.state.pending is None
    turns = [event for event in events if 'turn_id' in event]
    assert len(turns) == len(requests) == 4
    assert all(turn['status'] == 'settled' and turn['failed_tools'] == 0 for turn in turns)
    assert '本轮候选' in json.dumps(requests[-1][2], ensure_ascii=False)
    assert 'i1' in json.dumps(requests[-1][2], ensure_ascii=False)


@pytest.mark.asyncio
async def test_timer_wakes_without_messages_once_and_expires(tmp_path):
    config, persona = config_for(tmp_path)
    requests, events, now = [], [], [START]
    replies = [response('attention', {'action': 'intend', 'when': [{'type': 'at', 'minutes': 1}],
                'minutes': 3, 'reason': '查看赛果', 'end_turn': True}, 't1'),
               response('attention', {'action': 'keep', 'id': 'i1', 'end_turn': True}, 't2')]
    server = await peer_server(replies, requests)
    async with server:
        config.models.providers['synthetic'].base_url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
        with Store(config.database, now=lambda: now[0]) as store:
            async with ChatModel(config.model_settings('mind')) as model:
                live = SceneRunner(Chat(config, persona, store, model, now=lambda: now[0]), events.append)
                live.closing = True
                live.receive(message(70001, 1, '稍后查看赛果', direct=True))
                await asyncio.wait_for(live.run(), 5)
                assert live.schedule_deadline(now[0]) == START + 60
                now[0] += 60
                await asyncio.wait_for(live.run(), 5)
                assert len(requests) == 2
                assert live.state.declared.find('i1')
                await asyncio.wait_for(live.run(), 5)
                assert len(requests) == 2
                now[0] = START + 180
                await live.ready_messages(wait=False)
                assert live.state.declared.intents == []
                assert live.schedule_deadline(now[0]) is None
    assert [event['channel'] for event in events if 'turn_id' in event] == ['direct', 'attention']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['record', 'context'])
async def test_nonexecuting_modes_keep_baseline_wakes_and_validate_tool_actions(tmp_path, mode):
    config, persona = config_for(tmp_path, mode)
    config.attention.focus_seconds = 0
    now = [START]
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda event: None)
        turn = store.start_turn(SCENE)
        tool = ToolCall('x1', 'attention', {'action': 'intend', 'when': [{'type': 'person', 'people': ['onebot:70001']}],
                                        'minutes': 10, 'reason': '等待'})
        result, _, _ = await live.chat.toolset.execute(turn, tool, _unused_wait)
        assert json.loads(result)['id'] == 'i1'
        live.receive(message(70001, 1, '嗯'))
        assert live.state.pending is None
        with pytest.raises(ValueError, match='没有生效'):
            await live.chat.toolset.execute(turn, ToolCall('x2', 'attention', {'action': 'resolve', 'id': 'missing'}), _unused_wait)
        assert live.state.declared.find('i1')
        with pytest.raises(ValueError, match='closed'):
            await live.chat.toolset.execute(turn, ToolCall('x3', 'end_turn', {'disposition': {
                'state': 'closed', 'minutes': 2, 'people': ['onebot:70001']}}), _unused_wait)
        assert live.chat.toolset.turn_disposition is None


@pytest.mark.asyncio
async def test_disabled_tool_is_not_executable_and_off_state_keeps_original_shape(tmp_path):
    config, persona = _instance(tmp_path)
    config.attention.declarations = None
    with Store(config.database) as store:
        live = SceneRunner(Chat(config, persona, store, None), lambda event: None)
        assert 'declared' not in store.load_attention(SCENE)
        assert 'disposition' not in store.load_attention(SCENE)
        assert 'attention' not in live.chat.toolset.tool_names
        assert 'end_turn' in live.chat.toolset.tool_names
        turn = store.start_turn(SCENE)
        with pytest.raises(ValueError, match='未开放'):
            await live.chat.toolset.execute(turn, ToolCall('x', 'attention', {'action': 'drop', 'id': 'i1'}), _unused_wait)
        with pytest.raises(ValueError, match='不接受额外参数'):
            await live.chat.toolset.execute(turn, ToolCall('x2', 'end_turn', {'disposition': {'state': 'open'}}), _unused_wait)


@pytest.mark.asyncio
async def test_candidates_batch_without_resolving_and_all_filters_unrelated_messages(tmp_path):
    config, persona = config_for(tmp_path)
    config.attention.focus_seconds = 0
    now = [START]
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda event: None)
        turn = store.start_turn(SCENE)
        for ident, match in [('any', 'any'), ('all', 'all')]:
            await live.chat.toolset.execute(turn, ToolCall(ident, 'attention', {
                'action': 'intend', 'when': [{'type': 'person', 'people': ['onebot:70001']},
                                            {'type': 'topic', 'keywords': ['日志']}],
                'match': match, 'minutes': 10, 'reason': ident}), _unused_wait)
        live.receive(message(70001, 1, '闲聊'))
        assert [item['intent'] for item in live.state.declared.matches] == ['i1']
        live.receive(message(70001, 2, '日志如下'))
        assert [item['intent'] for item in live.state.declared.matches] == ['i1', 'i2']
        assert live.state.pending.channel == 'attention'
        assert len(live.state.declared.intents) == 2
        # Duplicate platform delivery must not add another candidate.
        live.receive(message(70001, 2, '日志如下'))
        assert len(live.state.declared.matches) == 2
        await live.chat.toolset.execute(turn, ToolCall('drop', 'attention', {'action': 'drop', 'id': 'i1'}), _unused_wait)
        assert [item['intent'] for item in live.state.declared.matches] == ['i2']
        await live.chat.toolset.execute(turn, ToolCall('resolve', 'attention', {'action': 'resolve', 'id': 'i2'}), _unused_wait)
        assert live.state.pending is None


@pytest.mark.asyncio
async def test_attention_respects_blacklist_only_direct_and_quiet_and_role_removal(tmp_path):
    config, persona = config_for(tmp_path)
    config.attention.focus_seconds = 0
    now = [START]
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda event: None)
        turn = store.start_turn(SCENE)
        await live.chat.toolset.execute(turn, ToolCall('create', 'attention', {
            'action': 'intend', 'when': [{'type': 'topic', 'keywords': ['日志']}],
            'minutes': 10, 'reason': '等待日志'}), _unused_wait)
        live.receive(message(70005, 1, '日志'))  # Existing fixture blacklists this account.
        assert live.state.pending is None and live.state.declared.matches == []
        config.attention.only_direct = True
        live.receive(message(70001, 2, '日志'))
        assert live.state.pending is None
        config.attention.only_direct = False
        live.set_temporary_quiet(30, 'allow', 'onebot:70001')
        live.receive(message(70001, 3, '日志'))
        assert live.state.pending is None
        now[0] += 31
        live.receive(message(70001, 4, '日志'))
        assert live.state.pending.channel == 'attention'
        persona.tools = ['say']
        restarted = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda event: None)
        assert restarted.state.declared is None and restarted.state.pending is None
        assert 'attention' not in restarted.chat.toolset.tool_names


@pytest.mark.asyncio
async def test_context_timer_does_not_schedule_execution_and_expiry_cancels_queued_candidate(tmp_path):
    config, persona = config_for(tmp_path, 'context')
    config.attention.focus_seconds = 0
    now = [START]
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda event: None)
        turn = store.start_turn(SCENE)
        await live.chat.toolset.execute(turn, ToolCall('timer', 'attention', {
            'action': 'intend', 'when': [{'type': 'at', 'minutes': 1}],
            'minutes': 2, 'reason': '稍后检查'}), _unused_wait)
        store.end_turn(turn, 'settled')
        assert live.schedule_deadline(now[0]) == START + 120
        now[0] += 60
        assert await live.ready_messages(wait=False) is None
        config.attention.declarations.mode = 'enforce'
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda event: None)
        await live.ready_messages(wait=False)
        assert live.state.pending.channel == 'attention'
        now[0] = START + 120
        assert await live.ready_messages(wait=False) is None
        assert live.state.pending is None


class Draws:
    def __init__(self, *values):
        self.values = list(values)

    def random(self):
        return self.values.pop(0)


def test_exploration_draws_only_outside_rules_and_yields_to_ambient(tmp_path):
    config, persona = _instance(tmp_path)
    config.attention.focus_seconds = 0
    config.attention.explore_probability = 0.25
    now = [START]
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda event: None)
        live.random = Draws(0.5, 0.1)
        live.receive(message(70001, 1, '哈哈'))
        assert live.state.pending is None
        live.receive(message(70002, 2, '哈哈'))
        assert live.state.pending.channel == 'explore'
        assert live.wake_reason() == '[群里在聊]'
        assert live.deadline() == START + config.attention.focus_idle_seconds
        live.receive(message(70003, 3, '你们觉得怎么办？'))
        assert (live.state.pending.channel, live.state.pending.explored) == ('ambient', True)
        assert live.random.values == []
        live.receive(message(70001, 4, '下雨了', direct=True))
        assert (live.state.pending.channel, live.state.pending.explored) == ('direct', True)


def test_exploration_off_keeps_rule_wakes(tmp_path):
    config, persona = _instance(tmp_path)
    config.attention.focus_seconds = 0
    with Store(config.database, now=lambda: START) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: START), lambda event: None)
        live.random = Draws()
        live.receive(message(70001, 1, '哈哈'))
        assert live.state.pending is None
        live.receive(message(70002, 2, '你们觉得怎么办？'))
        assert (live.state.pending.channel, live.state.pending.explored) == ('ambient', False)


@pytest.mark.asyncio
async def test_direct_message_interrupts_recovery_without_claiming_proactive_turn(tmp_path, monkeypatch):
    config, persona = config_for(tmp_path)
    config.proactive = Proactive(idle_seconds=600)
    now, turns = START, []
    with Store(config.database, now=lambda: now) as store:
        async with ChatModel(config.model_settings('mind')) as model:
            live = SceneRunner(Chat(config, persona, store, model, now=lambda: now), lambda event: None)
            _receive(store, 70001, 1)
            now += 601
            assert live.proactive_times()[0] == now
            monkeypatch.setattr(model, 'recovery_delay', lambda: 10)

            async def turn(channel, **kwargs):
                turns.append(channel)
                live.state.pending = None
                live.close_input()

            live._turn = turn
            asyncio.get_running_loop().call_soon(live.receive, message(70002, 2, '在吗', direct=True))
            await asyncio.wait_for(live.run(), 1)
            assert turns == ['direct']


@pytest.mark.asyncio
async def test_exploration_draw_stays_on_turn_after_ambient_takes_over(tmp_path):
    config, persona = _instance(tmp_path)
    config.attention.focus_seconds = 0
    config.attention.explore_probability = 0.25
    now, turns = [START], []
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda event: None)
        live.random = Draws(0.1)
        live.closing = True

        async def turn(channel, **kwargs):
            turns.append((channel, kwargs['channels']))
            live.state.pending = None

        live._turn = turn
        live.receive(message(70001, 1, '哈哈'))
        live.receive(message(70002, 2, '你们觉得怎么办？'))
        now[0] += config.attention.focus_max_seconds
        await asyncio.wait_for(live.run(), 5)
    assert turns == [('ambient', {'ambient', 'explore'})]


@pytest.mark.asyncio
async def test_silent_exploration_turn_keeps_ambient_backoff(tmp_path):
    config, persona = _instance(tmp_path)
    config.attention.focus_seconds = 0
    config.attention.explore_probability = 1
    config.compaction.input_tokens = 20000
    config.models.roles.mind.context_window_tokens = 64000
    body = json.dumps({'choices': [{'message': {'role': 'assistant', 'content': '不接话'}, 'finish_reason': 'stop'}],
                       'usage': {'prompt_tokens': 100, 'completion_tokens': 4}}).encode()
    requests, events, now = [], [], [START]
    server = await peer_server([(200, 'application/json', body)], requests)
    async with server:
        config.models.providers['synthetic'].base_url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
        with Store(config.database, now=lambda: now[0]) as store:
            async with ChatModel(config.model_settings('mind')) as model:
                live = SceneRunner(Chat(config, persona, store, model, now=lambda: now[0]), events.append)
                live.closing = True
                live.receive(message(70001, 1, '哈哈'))
                assert live.state.pending.channel == 'explore'
                now[0] += config.attention.focus_max_seconds
                await asyncio.wait_for(live.run(), 5)
    [turn] = [event for event in events if 'turn_id' in event]
    assert (turn['channel'], turn['status'], turn['silence_level']) == ('explore', 'settled', 0)
    assert '[群里在聊]' in json.dumps(requests[0][2], ensure_ascii=False)
    assert '参与分' not in json.dumps(requests[0][2], ensure_ascii=False)


@pytest.mark.asyncio
async def test_chat_status_names_the_reason_and_when_it_changes(tmp_path):
    from len_bot.next.configuration.chat import QuietHours
    from len_bot.next.models.limits import record_speech
    config, persona = config_for(tmp_path)
    config.attention.quiet_hours = QuietHours(start='23:00', end='07:00')
    config.limits.messages_per_hour = 1
    now = [START]
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda event: None)
        # START is 14:13:20 UTC; the configured quiet hours begin at 23:00.
        assert live.chat_status() == {'status': 'chatting', 'changes_at': START + 31600}
        record_speech(store, SCENE)
        assert live.chat_status() == {'status': 'limited', 'changes_at': START + 3600}
        live.set_temporary_quiet(600, 'allow', None)
        assert live.chat_status() == {'status': 'quiet', 'changes_at': START + 600}
        await live.set_paused(True)
        assert live.chat_status() == {'status': 'paused', 'changes_at': None}


def test_temporary_quiet_outlasting_the_quiet_hours_extends_the_period(tmp_path):
    from len_bot.next.configuration.chat import QuietHours
    config, persona = config_for(tmp_path)
    config.attention.quiet_hours = QuietHours(start='23:00', end='07:00')
    begin = START + 31600
    now = [begin + 6 * 3600]
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda event: None)
        assert live.quiet_period(now[0]) == (begin, begin + 8 * 3600)
        # 05:00 plus four hours ends at 09:00, after the configured 07:00: the period is the union of both.
        live.set_temporary_quiet(4 * 3600, 'allow', None)
        assert live.quiet_period(now[0]) == (begin, now[0] + 4 * 3600)
        assert live.chat_status() == {'status': 'quiet', 'changes_at': now[0] + 4 * 3600}
        # Ending inside the configured hours leaves them as they are.
        live.set_temporary_quiet(3600, 'allow', None)
        assert live.quiet_period(now[0]) == (begin, begin + 8 * 3600)


@pytest.mark.asyncio
@pytest.mark.parametrize(('channel', 'idle', 'maximum'), [('direct', 1.5, 4), ('named', 3, 8), ('focus', 4, 12)])
async def test_onebot_bursts_wait_for_image_caption_extend_same_speaker_and_keep_channel_cap(channel, idle, maximum):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location('latency_cases', Path(__file__).parents[1] / 'scripts/first_reply_latency.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    measured = await module.batches()
    rows = {row['case']: row for row in measured['rows'] if row['channel'] == channel}
    assert rows['single-text']['first_batch_seconds'] == idle
    assert rows['same-speaker']['first_batch_seconds'] == pytest.approx(idle * 1.4)
    assert rows['different-speaker']['first_batch_seconds'] == idle
    assert rows['several-speakers']['first_batch_seconds'] == idle
    assert rows['image-only']['first_batch_seconds'] == min(idle * 2, maximum)
    assert rows['image-then-caption']['consumed'] == [0, 1]
    assert not rows['image-then-caption']['cut']
    assert rows['at-cap']['first_batch_seconds'] == maximum
    # The waker's follow-ups keep extending across another speaker; a bystander's image does not.
    assert rows['interleaved-follow-up']['consumed'] == [0, 1, 2, 3]
    assert rows['interleaved-follow-up']['first_batch_seconds'] == pytest.approx(min(idle * 2.2, maximum))
    assert rows['bystander-image']['first_batch_seconds'] == idle
    assert not any(row['cut'] for row in rows.values())
    assert all(row['within_cap'] and row['model_requests'] == 0 for row in rows.values())


@pytest.mark.asyncio
async def test_panel_lists_intents_and_wrap_up_and_cancels_one(tmp_path):
    config, persona = config_for(tmp_path)
    closed = {'state': 'closed', 'minutes': 5}
    replies = [
        response('attention', {'action': 'intend', 'when': [{'type': 'person', 'people': ['onebot:70001']}],
                              'minutes': 60, 'reason': '等待报错日志', 'end_turn': True, 'disposition': closed}, 'c1'),
        response('attention', {'action': 'intend', 'when': [{'type': 'topic', 'keywords': ['日志']}],
                              'minutes': 30, 'reason': '日志话题', 'end_turn': True}, 'c2'),
    ]
    requests, now = [], [START]
    server = await peer_server(replies, requests)
    async with server:
        config.models.providers['synthetic'].base_url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
        with Store(config.database, now=lambda: now[0]) as store:
            async with ChatModel(config.model_settings('mind')) as model:
                def runner():
                    value = SceneRunner(Chat(config, persona, store, model, now=lambda: now[0]), lambda _: None)
                    value.closing = True
                    return value
                live = runner()
                live.receive(message(70001, 1, '安装失败', direct=True))
                await asyncio.wait_for(live.run(), 5)
                live.receive(message(70002, 2, '我也遇到了', direct=True))
                await asyncio.wait_for(live.run(), 5)
                live = runner()
                focus = live.focus_state()
                assert (focus['declarations'], focus['disposition'], focus['persona_allows']) == ('enforce', 'enforce', True)
                assert [(item['id'], item['reason'], item['until'] - item['created']) for item in focus['intents']] == [
                    ('i1', '等待报错日志', 3600), ('i2', '日志话题', 1800)]
                assert focus['intents'][0]['when'] == [{'type': 'person', 'people': ['onebot:70001']}]
                assert focus['wrap_up'] is None  # the second turn ended without a disposition
                after = live.drop_intent('i1')
                assert [item['id'] for item in after['intents']] == ['i2']
                with pytest.raises(ValueError, match='i1'):
                    live.drop_intent('i1')
                now[0] += config.attention.focus_seconds + 1  # past the baseline focus window
                receipt = live.receive(message(70001, 3, '嗯'))
                assert not receipt['wake_verdict']['woke']
                now[0] += 1800
                assert live.focus_state()['intents'] == []
    assert len(requests) == 2


def test_panel_routes_read_and_cancel_intents(tmp_path):
    import httpx

    from len_bot.next.chat.declarations import Declared, Intent
    from len_bot.next.config import load_host_config
    from len_bot.next.panel.app import create_app
    from len_bot.next.persona.profile import load_persona
    from len_bot.next.runtime.network import NetworkRuntime
    from test_next_panel_acts_as_owner import SCENE as PANEL_SCENE, write_instance

    write_instance(tmp_path, ['onebot:70001'])
    path = tmp_path / 'lenbot.config.json'
    source = json.loads(path.read_text())
    source['scenes'][PANEL_SCENE]['attention'] = {'only_direct': False, 'declarations': {'mode': 'enforce'}}
    path.write_text(json.dumps(source))
    config = load_host_config(tmp_path)

    async def run():
        with Store(config.database) as store:
            async with ChatModel(config.model_settings('mind')) as mind:
                runtime = NetworkRuntime(config, [(config.scene_config(PANEL_SCENE),
                                                   load_persona(config.scenes[PANEL_SCENE].persona))], store, mind)
                runner = runtime.runners[PANEL_SCENE]
                now = store.now()
                runner.state.declared = Declared(intents=[Intent('i1', [{'type': 'topic', 'keywords': ['日志']}], 'any',
                                                                 '等待日志', now, now + 600, None, None)], next_id=2)
                app = create_app(config, runtime, root=tmp_path)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
                    await client.post('/api/auth/login', json={'username': 'host-operator', 'password': 'synthetic-password'})
                    base = f'/api/host/scenes/{PANEL_SCENE}/focus'
                    focus = (await client.get(base)).json()
                    assert focus['declarations'] == 'enforce' and focus['disposition'] is None
                    assert [(item['id'], item['reason']) for item in focus['intents']] == [('i1', '等待日志')]
                    dropped = await client.delete(base + '/intents/i1')
                    assert dropped.status_code == 200 and dropped.json()['intents'] == []
                    assert (await client.delete(base + '/intents/i1')).status_code == 404
                assert store.load_attention(PANEL_SCENE)['declared']['intents'] == []
    asyncio.run(run())


def talking_instance(root, replies):
    config, persona = _instance(root)
    config.limits.messages_per_hour = None
    config.attention.speech_interval_seconds = 0
    config.compaction.input_tokens = 20000
    config.models.roles.mind.context_window_tokens = 64000
    return config, persona, [response('say', {'content': f'接一句{index}', 'end_turn': True}, f'call-{index}')
                             for index in range(replies)]


@pytest.mark.asyncio
async def test_a_followup_wakes_once_and_only_for_the_person_answered(tmp_path):
    config, persona, replies = talking_instance(tmp_path, 2)
    config.attention.focus_seconds = 600
    requests, now = [], [START]
    server = await peer_server(replies, requests)
    async with server:
        config.models.providers['synthetic'].base_url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
        with Store(config.database, now=lambda: now[0]) as store:
            async with ChatModel(config.model_settings('mind')) as model:
                live = SceneRunner(Chat(config, persona, store, model, now=lambda: now[0]), lambda _: None)
                live.closing = True
                live.receive(message(70001, 1, '问你个事', direct=True))
                now[0] += config.attention.direct_max_seconds
                await asyncio.wait_for(live.run(), 5)
                assert set(live.state.followups) == {'onebot:70001'}
                now[0] += 1
                bystander = live.receive(message(70002, 2, '哈哈'))['wake_verdict']
                assert not bystander['woke'] and not live.followup_waiting()
                now[0] += 1
                assert live.receive(message(70001, 3, f'{persona.name}，然后呢'))['wake_verdict']['channel'] == 'focus'
                assert live.state.followups == {} and live.followup_waiting()
                now[0] += config.attention.focus_max_seconds
                await asyncio.wait_for(live.run(), 5)
                # The answer opens the next follow-up; the bot's own message does not keep any other open.
                assert set(live.state.followups) == {'onebot:70001'}
                now[0] += config.attention.focus_seconds + 1
                assert live.receive(message(70001, 4, '还在吗'))['wake_verdict']['channel'] == 'ambient'
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_an_unanswered_interjection_doubles_the_wait_and_a_reply_resets_it(tmp_path):
    config, persona, replies = talking_instance(tmp_path, 3)
    config.attention.focus_seconds = 120
    requests, now = [], [START]
    server = await peer_server(replies, requests)
    async with server:
        config.models.providers['synthetic'].base_url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
        with Store(config.database, now=lambda: now[0]) as store:
            async with ChatModel(config.model_settings('mind')) as model:
                live = SceneRunner(Chat(config, persona, store, model, now=lambda: now[0]), lambda _: None)
                live.closing = True
                live.receive(message(70001, 1, '你们觉得怎么办？'))
                assert live.state.pending.channel == 'ambient' and live.deadline() == START
                await asyncio.wait_for(live.run(), 5)
                assert live.state.followups == {} and live.state.interjected_at == live.state.spoke_at == START
                assert live.ambient_interval() == config.attention.ambient_min_interval_seconds
                now[0] += config.attention.focus_seconds + 1
                assert await live.ready_messages(wait=False) is None
                assert live.state.silence_level == 1 and live.state.followups == {}
                live.receive(message(70002, 2, '今天下雨了'))
                interval = 2 * config.attention.ambient_min_interval_seconds
                assert live.ambient_interval() == interval and live.deadline() == START + interval
                now[0] = START + interval
                await asyncio.wait_for(live.run(), 5)
                now[0] += 10
                assert live.receive(message(70003, 3, '真的吗'))['wake_verdict']['channel'] == 'ambient'
                assert not live.followup_waiting()
                live.receive(message(70003, 4, '真的吗', direct=True))
                now[0] += config.attention.direct_max_seconds
                await asyncio.wait_for(live.run(), 5)
                assert live.state.silence_level == 0 and live.state.interjected_at is None
    assert len(requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('semantic_target', [None, '2'])
async def test_multi_person_turn_opens_focus_only_for_a_semantic_reply_target(tmp_path, monkeypatch, semantic_target):
    config, persona, replies = talking_instance(tmp_path, 1)
    now = [START]
    server = await peer_server(replies, [])
    async with server:
        config.models.providers['synthetic'].base_url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
        with Store(config.database, now=lambda: now[0]) as store:
            async with ChatModel(config.model_settings('mind')) as model:
                live = SceneRunner(Chat(config, persona, store, model, now=lambda: now[0]), lambda _: None)
                simulated = live.chat.expression.simulated_message

                def expressed(*args, **kwargs):
                    return replace(simulated(*args, **kwargs), semantic_reply_to=semantic_target)

                monkeypatch.setattr(live.chat.expression, 'simulated_message', expressed)
                live.receive(message(70001, 1, '问你个事', direct=True))
                live.receive(message(70002, 2, '我也有个问题', direct=True))
                now[0] += config.attention.direct_max_seconds
                live.close_input()
                await asyncio.wait_for(live.run(), 5)
                _, outgoing = store.own_expressions_after(SCENE, 0)[0]
                assert outgoing.reply_to is None and outgoing.semantic_reply_to == semantic_target
                assert set(live.state.followups) == ({'onebot:70002'} if semantic_target else set())


def test_the_speech_pace_lets_a_burst_out_then_holds_every_chat_wake(tmp_path):
    from len_bot.next.models.limits import record_speech
    config, persona = _instance(tmp_path)
    config.limits.messages_per_hour = None
    config.attention.speech_burst, config.attention.speech_interval_seconds = 2, 120
    now = [START]
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda _: None)
        record_speech(store, SCENE)
        assert live.pace_until() is None
        record_speech(store, SCENE)
        assert live.pace_until() == START + 120
        live.receive(message(70001, 1, '问你', direct=True))
        assert live.state.pending.channel == 'direct' and live.speech_hold() == START + 120
        now[0] += 60
        assert live.pace_until() == START + 120
        now[0] = START + 120
        assert live.pace_until() is None
        config.attention.speech_interval_seconds = 0
        record_speech(store, SCENE)
        assert live.pace_until() is None


@pytest.mark.asyncio
async def test_reopening_counts_joining_in_from_now_and_old_saved_fields_are_ignored(tmp_path):
    config, persona = _instance(tmp_path)
    config.attention.focus_seconds = 0
    now = [START]
    with Store(config.database, now=lambda: now[0]) as store:
        store.save_attention(SCENE, {'paused': True, 'silence_level': 1, 'focus_until': START + 60, 'followups': {'*': START},
                                     'focus_unanswered': 2})
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda _: None)
        assert live.state.paused and live.state.silence_level == 1
        assert live.state.followups == store.load_attention(SCENE)['followups'] == {}
        live.state.silence_level = 0
        now[0] += 100
        await live.set_paused(False)
        assert live.state.ambient_last_at == START + 100
        live.receive(message(70001, 1, '你们觉得怎么办？'))
        assert live.deadline() == START + 100 + config.attention.ambient_min_interval_seconds
        saved = store.load_attention(SCENE)
        saved['pending']['score'] = 0.4
        store.save_attention(SCENE, saved)
        restarted = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda _: None)
        assert restarted.state.pending.channel == 'ambient'


@pytest.mark.asyncio
async def test_current_attention_exposes_live_temporary_quiet_and_quiet_hours(tmp_path):
    from len_bot.next.configuration.chat import QuietHours
    config, persona = config_for(tmp_path)
    config.attention.quiet_hours = QuietHours(start='23:00', end='07:00', direct='allow')
    now = [START]  # 14:13:20 UTC (outside 23:00-07:00)
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda _: None)
        state = {'role': 'user', 'content': '本轮开始时间：2026-10-21T14:13:20+00:00'}

        initial = (await live.chat.context.project(None, [], state))[-1]['content']
        assert '临时安静：' not in initial and '安静时段：' not in initial

        live.set_temporary_quiet(600, 'allow', 'onebot:70001')
        during_temp = (await live.chat.context.project(None, [], state))[-1]['content']
        assert '临时安静：' in during_temp and '"direct": "allow"' in during_temp and '"remaining_seconds": 600' in during_temp
        assert '安静时段：' not in during_temp

        # Once expired, temporary quiet disappears from the live state.
        now[0] += 601
        after_temp = (await live.chat.context.project(None, [], state))[-1]['content']
        assert '临时安静：' not in after_temp

        # Inside daily quiet_hours, the configured window and policy are surfaced.
        now[0] = START + 31600 + 60  # 23:01:00 UTC
        during_hours = (await live.chat.context.project(None, [], state))[-1]['content']
        assert '安静时段：' in during_hours and '"start": "23:00"' in during_hours and '"end": "07:00"' in during_hours
        assert '"direct": "allow"' in during_hours


@pytest.mark.asyncio
async def test_focus_ignores_pure_stickers_and_trivial_fillers_without_consuming_window(tmp_path):
    config, persona, replies = talking_instance(tmp_path, 1)
    config.attention.focus_seconds = 600
    now = [START]
    with Store(config.database, now=lambda: now[0]) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: now[0]), lambda _: None)
        live.state.followups['onebot:70001'] = START

        def raw_event(user, ident, segments):
            return {'post_type': 'message', 'message_type': 'group', 'self_id': 90001, 'group_id': 80001,
                    'user_id': user, 'message_id': ident, 'time': int(now[0]),
                    'sender': {'nickname': '匿名成员', 'role': 'member'}, 'message': segments}

        # Pure sticker / image, [表情] text, face segment, and trivial filler do not consume focus.
        noise_cases = [
            (70002, 10, [{'type': 'image', 'data': {'file': 'meme.gif', 'sub_type': 1}}]),
            (70001, 11, [{'type': 'text', 'data': {'text': '[表情]'}}]),
            (70002, 12, [{'type': 'face', 'data': {'id': '178'}}]),
            (70001, 13, [{'type': 'text', 'data': {'text': '嗯'}}]),
            (70002, 14, [{'type': 'text', 'data': {'text': '6'}}]),
        ]
        for user, ident, segments in noise_cases:
            now[0] += 1
            verdict = live.receive(raw_event(user, ident, segments))['wake_verdict']
            assert not verdict['woke'] and verdict['channel'] is None
            assert set(live.state.followups) == {'onebot:70001'}

        # A meaningful text follow-up still wakes on focus and consumes its window.
        now[0] += 1
        real = live.receive(message(70001, 15, '然后呢'))['wake_verdict']
        assert real['woke'] and real['channel'] == 'focus'
        assert 'onebot:70001' not in live.state.followups


def test_focus_wake_reason_states_when_to_keep_listening(tmp_path):
    config, persona = config_for(tmp_path)
    config.attention.focus_seconds = 600
    with Store(config.database, now=lambda: START) as store:
        live = SceneRunner(Chat(config, persona, store, None, now=lambda: START), lambda _: None)
        live.state.followups['onebot:70001'] = START
        live.receive(message(70001, 1, '然后呢'))
        assert live.state.pending.channel == 'focus'
        reason = live.wake_reason()
        assert reason.startswith('[对话继续：') and reason.endswith(']')
        assert reason == '[对话继续：仅当对方仍在接着你的话跟你聊时回应；已转去和群友聊别的事就直接结束本轮继续旁听]'
