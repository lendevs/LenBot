"""Turn pacing, main reasoning effort and Chat-Last request assembly."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from len_bot.next.chat.session import Chat
from len_bot.next.config import load_config
from len_bot.next.models.client import ChatModel, MissingAssistantContent
from len_bot.next.models.limits import LimitReached, ModelBudget
from len_bot.next.models.slots import ModelSlots
from len_bot.next.persona.profile import load_persona
from len_bot.next.platform.onebot_messages import parse_message
from len_bot.next.storage.store import Store

from test_next_model import recorded_response, recorded_text_response
from test_next_native_models import peer_server

SCENE = 'onebot:group:80001'


def _instance(root: Path, **mind):
    role = root / 'role'
    role.mkdir(parents=True)
    (role / 'persona.yaml').write_text(json.dumps({
        'id': 'synthetic', 'name': '合成角色', 'brief': '合成。', 'behavior': '正常对话。',
        'self_reference': ['我'], 'aliases': [], 'tools': 'all', 'skills': [], 'styles': []}, ensure_ascii=False))
    for name, body in [('voice.md', '简短。'), ('boundaries.md', '合成。'), ('examples.yaml', '[]\n')]:
        (role / name).write_text(body, encoding='utf-8')
    (root / 'lenbot.config.json').write_text(json.dumps({
        'compaction': {'input_tokens': 20000}, 'mode': 'isolated', 'scene': SCENE, 'bot_id': 'onebot:90001',
        'owners': ['onebot:70001'], 'timezone': 'UTC', 'database': 'state.sqlite3', 'persona': str(role),
        'voice_mode': 'direct', 'max_steps': 2,
        'models': {'providers': {'synthetic': {'api': 'openai-chat', 'base_url': 'http://127.0.0.1:9/v1',
                                               'api_key': 'synthetic-unused-key'}},
                   'roles': {'mind': {'provider': 'synthetic', 'model': 'synthetic-mind',
                                      'context_window_tokens': 64000, **mind}}},
    }, ensure_ascii=False), encoding='utf-8')
    return load_config(root), load_persona(role)


def _receive(store: Store, text: str, user: int = 70001, message_id: int = 50001, image: bool = False) -> None:
    segments = [{'type': 'text', 'data': {'text': text}}]
    if image:
        segments.append({'type': 'image', 'data': {'url': 'https://example.invalid/a.png', 'file': 'a.png'}})
    raw = {'post_type': 'message', 'message_type': 'group', 'self_id': 90001, 'group_id': 80001,
           'user_id': user, 'message_id': message_id, 'time': 1790000000,
           'sender': {'nickname': '合成成员', 'role': 'member'}, 'message': segments}
    store.enqueue(parse_message(raw, own_message_ids=set()), raw, 1790000000)


def _calls(*calls: tuple[str, dict]) -> tuple[int, str, bytes]:
    return 200, 'application/json', json.dumps({
        'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': f'call-{index}', 'type': 'function',
             'function': {'name': name, 'arguments': json.dumps(arguments, ensure_ascii=False)}}
            for index, (name, arguments) in enumerate(calls)]}, 'finish_reason': 'tool_calls'}],
        'usage': {'prompt_tokens': 100, 'completion_tokens': 4}}).encode()


async def _no_new(*_):
    return False


async def _unused_wait(_: float) -> str:
    return 'unused'


def _snapshot(body: dict) -> str | list[dict]:
    for message in body['messages']:
        if message['role'] == 'user':
            content = message['content']
            first_text = content if isinstance(content, str) else content[0]['text']
            if '<当前场景状态与参考>' in first_text:
                return content
    raise AssertionError('请求缺少轮次快照')


async def _turn(config, persona, replies, later: list[tuple[int, str]] = (), wrap=None, image=False):
    """One direct turn; ``later`` messages arrive after the turn's input was taken."""
    received = []
    server = await peer_server(replies, received)
    async with server:
        config.models.providers['synthetic'].base_url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
        with Store(config.database) as store:
            _receive(store, '帮我查一下刚才说的', image=image)
            if image:
                from len_bot.next.storage.store import ImageAsset
                store.save_image(SCENE, '50001', 1, ImageAsset(jpeg=b'\xff\xd8fixture', width=8, height=8,
                                                              animated=False, fetched_at=1790000000))
            async with ChatModel(config.model_settings('mind')) as mind:
                chat = Chat(config, persona, store, mind)
                if wrap is not None:
                    chat.toolset.execute = wrap(chat.toolset.execute)
                pending = store.pending_messages(SCENE)
                batch = (pending[-1][0], [chat.context.batch([pending[-1][1]])])
                for index, (user, text) in enumerate(later):
                    _receive(store, text, user, 50002 + index)

                async def append_new(_continuing, turn_id):
                    arrived = store.pending_messages(SCENE)
                    if not arrived:
                        return False
                    store.append_batch(SCENE, arrived[-1][0], [chat.context.batch([item[1] for item in arrived])],
                                       turn_id=turn_id)
                    return True

                result = await chat.run_turn(batch=batch, append_new=append_new, wait_for_messages=_unused_wait,
                                             attention_state={}, direct=True)
    return result, [body for _, _, body in received]


@pytest.mark.asyncio
@pytest.mark.parametrize('omit_content', [False, True])
async def test_missing_content_repeats_only_the_followup_request(tmp_path, omit_content):
    config, persona = _instance(tmp_path)
    first = recorded_response()
    message = first['choices'][0]['message']
    if omit_content:
        del message['content']
    else:
        message['content'] = '准备回复'
    message['tool_calls'][0]['function'] = {'name': 'say', 'arguments': json.dumps({'content': '好', 'end_turn': False})}
    missing = recorded_text_response()
    del missing['choices'][0]['message']['content']
    result, bodies = await _turn(config, persona, [
        (200, 'application/json', json.dumps(body).encode()) for body in (first, missing, recorded_text_response())
    ])
    assert result['status'] == 'settled', result['error']
    assert result['model_replies'] == 2 and len(result['expressions']) == 1
    assert len(bodies) == 3 and bodies[1] == bodies[2]
    assert bodies[1]['messages'][-1]['role'] == 'tool'
    assert bodies[1]['messages'][-2]['content'] == message.get('content')
    with Store(config.database) as store:
        calls = store.db.execute('SELECT error, mind_entry_seq FROM model_calls ORDER BY id').fetchall()
        assert [(error is None, seq is not None) for error, seq in calls] == [(True, True), (False, False), (True, True)]
        assert [row[0] for row in store.db.execute('SELECT output FROM usage ORDER BY id')] == [388, 382, 382]


@pytest.mark.asyncio
@pytest.mark.parametrize('role,limit,expected', [
    ('mind', None, 2), ('mind', 100, 1), ('recap', None, 1), ('vision', None, 1),
])
async def test_missing_content_retry_respects_role_and_budget(tmp_path, role, limit, expected):
    config, persona = _instance(tmp_path)
    config.limits.daily_tokens = limit
    body = recorded_text_response()
    del body['choices'][0]['message']['content']
    body['choices'][0]['message']['reasoning_content'] = 'private'
    received = []
    server = await peer_server([(200, 'application/json', json.dumps(body).encode())] * 3, received)
    config.models.providers['synthetic'].base_url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
    async with server, ChatModel(config.model_settings('mind')) as model:
        with Store(config.database) as store:
            slots = ModelSlots(1)
            slots.admit = ModelBudget(config, store).check
            chat = Chat(config, persona, store, model, vision=model, slots=slots)
            with pytest.raises(LimitReached if limit else MissingAssistantContent) as failure:
                await chat.request(store.start_turn(SCENE), role, [{'role': 'user', 'content': '你好'}], [])
            assert len(received) == expected
            if not limit:
                assert failure.value.response == body and 'private' not in str(failure.value)


@pytest.mark.asyncio
@pytest.mark.parametrize('reason,fields,status', [
    ('stop', {'content': None}, 'settled'),
    ('stop', {'content': ''}, 'settled'),
    ('stop', {'refusal': 'declined'}, 'error'),
    ('stop', {'content': None, 'refusal': 'declined'}, 'error'),
    ('stop', {'content': 'text', 'refusal': 'declined'}, 'error'),
    ('stop', {'function_call': {'name': 'say', 'arguments': '{}'}}, 'error'),
    ('stop', {'tool_calls': {}}, 'error'),
    ('tool_calls', {'tool_calls': []}, 'error'),
    ('content_filter', {}, 'error'),
    ('length', {}, 'error'),
])
async def test_other_chat_replies_never_trigger_a_content_retry(tmp_path, reason, fields, status):
    config, persona = _instance(tmp_path)
    body = {'choices': [{'finish_reason': reason, 'message': {'role': 'assistant', **fields}}]}
    result, bodies = await _turn(config, persona, [(200, 'application/json', json.dumps(body).encode())] * 2)
    assert result['status'] == status and len(bodies) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('reason,refusal', [('stop', None), ('tool_calls', 'declined')])
async def test_contradictory_tool_reply_is_neither_executed_nor_retried(tmp_path, reason, refusal):
    config, persona = _instance(tmp_path)
    body = recorded_response()
    choice = body['choices'][0]
    del choice['message']['content']
    choice['message']['refusal'] = refusal
    choice['finish_reason'] = reason
    result, bodies = await _turn(config, persona, [(200, 'application/json', json.dumps(body).encode())] * 2)
    assert result['status'] == 'error' and result['failed_tools'] == 0 and len(bodies) == 1


@pytest.mark.asyncio
async def test_last_step_after_a_lookup_offers_expression_and_silence(tmp_path):
    config, persona = _instance(tmp_path)
    result, bodies = await _turn(config, persona, [
        _calls(('recall_chat', {'action': 'recent'})),
        _calls(('say', {'content': '没找到', 'end_turn': True})),
    ])
    assert result['status'] == 'settled', result['error']
    first, last = ({tool['function']['name'] for tool in body['tools']} for body in bodies)
    assert 'recall_chat' in first and last <= {'say', 'react', 'message_reaction', 'end_turn'}
    assert {'say', 'end_turn'} <= last
    assert '这是本轮最后一步' in _snapshot(bodies[1])
    assert '还没查到的也说一声' not in _snapshot(bodies[1])
    assert '这是本轮最后一步' not in _snapshot(bodies[0])
    assert bodies[1]['messages'][-1]['role'] == 'tool'
    assert '这是本轮最后一步' not in bodies[1]['messages'][-1]['content']


@pytest.mark.asyncio
async def test_last_step_keeps_all_tools_once_the_turn_has_spoken(tmp_path):
    config, persona = _instance(tmp_path)
    result, bodies = await _turn(config, persona, [
        _calls(('say', {'content': '我查查', 'end_turn': False}), ('recall_chat', {'action': 'recent'})),
        _calls(('say', {'content': '没找到', 'end_turn': True})),
    ])
    assert result['status'] == 'settled', result['error']
    assert 'recall_chat' in {tool['function']['name'] for tool in bodies[1]['tools']}
    assert '这是本轮最后一步' not in _snapshot(bodies[1])


@pytest.mark.asyncio
async def test_a_followup_from_the_same_person_continues_the_turn(tmp_path):
    config, persona = _instance(tmp_path)
    config.max_steps = 4
    result, bodies = await _turn(config, persona, [
        _calls(('say', {'content': '好', 'end_turn': True})),
        _calls(('say', {'content': '这个也行', 'end_turn': True})),
    ], later=[(70001, '还有第二件事')])
    assert result['status'] == 'settled' and len(bodies) == 2, result
    assert '还有第二件事' in json.dumps(bodies[1]['messages'], ensure_ascii=False)
    assert result['extensions'] == 1


@pytest.mark.asyncio
async def test_other_people_talking_does_not_hold_the_turn_open(tmp_path):
    config, persona = _instance(tmp_path)
    config.max_steps = 4
    result, bodies = await _turn(config, persona, [
        _calls(('say', {'content': '好', 'end_turn': True})),
    ], later=[(70002, '别人在聊别的')])
    assert result['status'] == 'settled' and len(bodies) == 1 and result['extensions'] == 0


@pytest.mark.asyncio
async def test_new_messages_and_tool_results_use_the_main_reasoning_effort(tmp_path):
    config, persona = _instance(tmp_path, reasoning_effort='high', quick_reasoning_effort='low')
    config.max_steps = 4
    result, bodies = await _turn(config, persona, [
        _calls(('recall_chat', {'action': 'recent'})),
        _calls(('say', {'content': '找到了', 'end_turn': True})),
    ])
    assert result['status'] == 'settled', result['error']
    assert [body['reasoning_effort'] for body in bodies] == ['high', 'high']
    with Store(config.database) as store:
        recorded = [json.loads(row[0])['settings']['reasoning_effort'] for row in
                    store.db.execute("SELECT request FROM model_calls WHERE role='mind' ORDER BY id")]
    assert recorded == ['high', 'high']


def test_quick_effort_is_checked_against_the_provider_at_load(tmp_path):
    from len_bot.next.configuration.models import Models
    source = {'providers': {'a': {'api': 'anthropic', 'base_url': 'https://example.invalid/v1', 'api_key': 'k'}},
              'roles': {'mind': {'provider': 'a', 'model': 'm', 'context_window_tokens': 8000,
                                 'quick_reasoning_effort': 'low'}}}
    with pytest.raises(ValueError, match='温度'):
        Models.model_validate(source)
    source['roles']['mind']['temperature'] = None
    assert Models.model_validate(source).roles.mind.quick_reasoning_effort == 'low'


@pytest.mark.asyncio
async def test_read_only_calls_of_one_reply_run_together_and_keep_their_order(tmp_path):
    import asyncio
    config, persona = _instance(tmp_path)
    config.max_steps = 4
    events = []

    def wrap(execute):
        async def slow(turn_id, call, *args, **kwargs):
            if call.name == 'recall_chat':
                events.append(('start', call.id))
                await asyncio.sleep(0.1 if call.id == 'call-0' else 0.01)
                events.append(('end', call.id))
            return await execute(turn_id, call, *args, **kwargs)
        return slow

    result, bodies = await _turn(config, persona, [
        _calls(('recall_chat', {'action': 'recent'}), ('recall_chat', {'action': 'search', 'query': '刚才'})),
        _calls(('say', {'content': '好', 'end_turn': True})),
    ], wrap=wrap)
    assert result['status'] == 'settled', result['error']
    assert events[:2] == [('start', 'call-0'), ('start', 'call-1')]
    tools = [message for message in bodies[1]['messages'] if message['role'] == 'tool']
    assert [message['tool_call_id'] for message in tools] == ['call-0', 'call-1']


@pytest.mark.asyncio
async def test_without_a_vision_model_the_mind_sees_the_image_for_the_rest_of_the_turn(tmp_path):
    config, persona = _instance(tmp_path)
    config.max_steps = 4
    result, bodies = await _turn(config, persona, [
        _calls(('look', {'message': '50001'})),
        _calls(('say', {'content': '看到了', 'end_turn': True})),
    ], image=True)
    assert result['status'] == 'settled', result['error']
    assert isinstance(_snapshot(bodies[0]), str)
    state = _snapshot(bodies[1])
    assert state[1] == {'type': 'text', 'text': '<消息 50001 的第 1 张图片>'}
    assert state[2]['image_url']['url'].startswith('data:image/jpeg;base64,')
    tool = next(message for message in bodies[1]['messages'] if message['role'] == 'tool')
    assert '图片附在本轮接下来的请求里' in tool['content'] and 'description' not in tool['content']
    assert len(bodies) == 2


def test_a_text_only_mind_without_vision_has_no_look(tmp_path):
    from len_bot.next.chat.tools import tool_unavailable_reasons
    config, persona = _instance(tmp_path, image_input=False)
    assert '还没有设置看图模型' in tool_unavailable_reasons(config, persona, 'look')
