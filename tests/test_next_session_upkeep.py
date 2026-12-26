"""Session upkeep continues the chat request and fills the memory and learning records in one chain."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json

import pytest

from len_bot.next.chat.session import Chat
from len_bot.next.chat import upkeep as upkeep_module
from len_bot.next.chat.upkeep import Plan, SessionUpkeep, parse_results
from len_bot.next.config import load_host_config
from len_bot.next.learning.jargon_store import JargonStore
from len_bot.next.learning.store import LearningStore
from len_bot.next.memory import local as local_module
from len_bot.next.memory.service import open_memory
from len_bot.next.models.client import ChatModel, ModelReply
from len_bot.next.persona.profile import load_persona
from len_bot.next.platform.messages import render_message
from len_bot.next.runtime.loop_monitor import MONITOR
from len_bot.next.storage.store import Store

from test_next_native_models import peer_server
from test_next_panel_acts_as_owner import SCENE, write_instance
import test_next_turn_speed as turns


def _text(value) -> tuple[int, str, bytes]:
    content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return 200, 'application/json', json.dumps({
        'choices': [{'message': {'role': 'assistant', 'content': content}, 'finish_reason': 'stop'}],
        'usage': {'prompt_tokens': 100, 'completion_tokens': 20}}).encode()


def _receive(store: Store, text: str, user: int, message_id: int) -> None:
    raw = {'post_type': 'message', 'message_type': 'group', 'self_id': 90001, 'group_id': 80001,
           'user_id': user, 'message_id': message_id, 'time': 1790000000,
           'sender': {'nickname': f'成员{user}', 'role': 'member'},
           'message': [{'type': 'text', 'data': {'text': text}}]}
    from len_bot.next.platform.onebot_messages import parse_message
    store.enqueue(parse_message(raw, own_message_ids=set()), raw, 1790000000)


@asynccontextmanager
async def _upkeep(root, replies):
    write_instance(root, ['onebot:70001'])
    path = root / 'lenbot.config.json'
    source = json.loads(path.read_text())
    source['models']['roles']['mind']['context_window_tokens'] = 64000
    source['compaction']['input_tokens'] = 30000
    source['memory'] = {'backend': 'local', 'local': {'directory': 'memory'}, 'ingest': {}}
    source['scenes'][SCENE]['learning'] = {'extract': True, 'jargon_extract': True, 'auto_adopt': True}
    received = []
    server = await peer_server(replies, received)
    async with server:
        source['models']['providers']['local']['base_url'] = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
        path.write_text(json.dumps(source, ensure_ascii=False))
        persona = root / 'persona/persona.yaml'
        persona.write_text(persona.read_text().replace(
            'tools: [tool_search, schedule, schedule_list, schedule_cancel]', 'tools: [say, memory]'))
        config = load_host_config(root)
        with Store(config.database) as store:
            async with (ChatModel(config.model_settings('mind')) as mind,
                        open_memory(config, store, active_personas={SCENE: 'synthetic-owner'}) as memory):
                chat = Chat(config.scene_config(SCENE), load_persona(config.scenes[SCENE].persona), store, mind,
                            memory=memory)
                upkeep = SessionUpkeep(config, store, mind, memory=memory)
                forks = []

                async def fork(_scene):
                    forks.append(await chat.upkeep_fork())
                    return forks[-1]
                upkeep.fork = fork
                yield upkeep, store, memory, forks, lambda: [body for _, _, body in received]


def _judgment(term, classification='uncertain', meaning=None, evidence=None):
    return {'term': term, 'classification': classification, 'group_meaning': meaning,
            'ordinary_meaning': None, 'difference': '群内的特定指代' if meaning else None,
            'usage_condition': '本群的构建讨论' if meaning else None,
            'aliases': [], 'evidence': evidence or []}


def _evidence(key, quote, kind='definition', episode='build'):
    return {'message_id': key, 'quote': quote, 'kind': kind, 'term_message_id': key, 'episode': episode}


def _group_messages(store: Store) -> None:
    for index, (user, text) in enumerate([(70002, '周末打游戏冲冲冲 yyds'), (70003, 'yyds 今天也是'),
                                          (70002, 'yyds yyds'), (70003, '真的 yyds')]):
        _receive(store, text, user, 40001 + index)
    # The latest message is in the current chat prefix. The other three still need their full text.
    store.append(SCENE, {"role": "user", "content": render_message(store.find_message(SCENE, "40004"), timezone="UTC")})


@pytest.mark.asyncio
async def test_one_pass_writes_memory_learns_and_records_one_upkeep_call(tmp_path):
    replies = [
        turns._calls(('memory', {'action': 'write', 'path': 'people/70002.md', 'content': '喜欢周末打游戏。',
                                 'reason': '40001 自己说的'}),
                     ('say', {'content': '我也想玩', 'end_turn': True})),
        _text({'expressions': [{'situation': '有人约周末打游戏', 'style': '冲冲冲', 'sources': ['40001']}],
               'terms': [_judgment('yyds', 'ordinary')]}),
    ]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)

        history, tools = forks[0]
        first = bodies()[0]
        assert first['tools'] == tools and first['messages'][:-1] == history
        instruction = first['messages'][-1]['content']
        assert instruction.startswith('<整理>') and '周末打游戏冲冲冲' in instruction
        results = [message['content'] for message in bodies()[1]['messages'] if message['role'] == 'tool']
        assert results[1] == '整理时只能用 memory 工具，say 没有执行。'

        job = memory.jobs.latest(SCENE)
        assert job['status'] == 'complete', job
        assert [write['path'] for write in job['details']['writes']] == ['people/70002.md']
        assert '喜欢周末打游戏' in (await memory.backend.read(SCENE, 'people/70002.md')).content
        learning = LearningStore(store)
        assert learning.latest(SCENE)['status'] == 'complete'
        assert [(item['situation'], item['style']) for item in learning.adopted(SCENE)] == [('有人约周末打游戏', '冲冲冲')]
        jargon = JargonStore(store)
        assert jargon.pending(SCENE) == []
        assert jargon.items(SCENE, 'ordinary', 20, 0)['items'][0]['count'] == 4
        assert jargon.matches(SCENE, ['yyds']) == []
        calls = store.db.execute('SELECT role, turn_id FROM model_calls').fetchall()
        assert [tuple(row) for row in calls] == [('upkeep', None), ('upkeep', None)]

        assert not await upkeep._step(SCENE)


@pytest.mark.asyncio
async def test_learning_switched_off_during_a_pass_keeps_its_candidates_pending(tmp_path):
    replies = [
        turns._calls(('memory', {'action': 'write', 'path': 'people/70002.md', 'content': '喜欢周末打游戏。',
                                 'reason': '40001 自己说的'})),
        _text({'expressions': [{'situation': '有人约周末打游戏', 'style': '冲冲冲', 'sources': ['40001']}],
               'terms': []}),
    ]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        _group_messages(store)
        # The panel saves learning off after the pass has begun.
        upkeep.on_update = lambda: setattr(upkeep.scenes[SCENE], 'learning', None)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        learning = LearningStore(store)
        assert learning.latest(SCENE)['status'] == 'complete'
        assert learning.adopted(SCENE) == []
        assert memory.jobs.latest(SCENE)['status'] == 'complete'


@pytest.mark.asyncio
async def test_an_unreadable_reply_is_asked_once_more(tmp_path):
    replies = [_text('不是 JSON'), _text({'expressions': [], 'terms': []})]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        _group_messages(store)
        upkeep.request(SCENE, 'expressions')
        assert await upkeep._step(SCENE)
        assert '没法解析' in bodies()[1]['messages'][-1]['content']
        assert memory.jobs.latest(SCENE)['status'] == 'complete'
        assert LearningStore(store).latest(SCENE)['status'] == 'complete'


@pytest.mark.asyncio
async def test_resume_before_heartbeat_keeps_upkeep_pending_without_a_batch(tmp_path, monkeypatch):
    async with _upkeep(tmp_path, [_text({})]) as (upkeep, store, memory, forks, bodies):
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        wall, clock = 1000.0, 100.0
        monkeypatch.setattr(MONITOR, 'wall', lambda: wall)
        monkeypatch.setattr(MONITOR, 'clock', lambda: clock)
        monitor = asyncio.create_task(MONITOR.run())
        try:
            await asyncio.sleep(0)
            wall += 120  # Sleep on a system whose monotonic clock did not advance.
            assert not await upkeep._step(SCENE)
            assert not forks and not bodies() and memory.jobs.latest(SCENE) is None
            clock += 4
            assert await upkeep._step(SCENE)
            assert memory.jobs.latest(SCENE)['status'] == 'complete'
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
async def test_second_failed_pass_waits_longer_but_manual_retry_still_runs(tmp_path):
    busy = (503, 'application/json', b'{}')
    async with _upkeep(tmp_path, [busy, busy, busy, _text({})]) as (upkeep, store, memory, forks, bodies):
        now = 1790000000.0
        store.now = lambda: now
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        now += 60
        assert await upkeep._step(SCENE)
        now += 60
        assert not await upkeep._step(SCENE)
        now += 60
        assert await upkeep._step(SCENE)
        upkeep.retry(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        assert memory.jobs.latest(SCENE)['status'] == 'complete'


@pytest.mark.asyncio
async def test_a_failed_pass_runs_again_by_itself(tmp_path, monkeypatch):
    replies = [_text('不是 JSON'), _text('还不是'), _text({'expressions': [], 'terms': []})]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        _group_messages(store)
        upkeep.request(SCENE, 'expressions')
        assert await upkeep._step(SCENE)
        assert memory.jobs.latest(SCENE)['status'] == 'failed'
        assert LearningStore(store).latest(SCENE)['status'] == 'failed'
        with pytest.raises(ValueError, match='请先重试'):
            upkeep.request(SCENE, 'memory')
        # Too soon after the failure.
        assert not await upkeep._step(SCENE)

        monkeypatch.setattr(upkeep_module, 'RETRY_DELAY_SECONDS', 0)
        assert await upkeep._step(SCENE)
        assert bodies()[2]['messages'][-1] == bodies()[0]['messages'][-1]
        assert memory.jobs.latest(SCENE)['status'] == 'complete'
        assert LearningStore(store).latest(SCENE)['status'] == 'complete'
        assert not await upkeep._step(SCENE)


@pytest.mark.asyncio
@pytest.mark.parametrize('already_requested', [False, True])
async def test_a_request_during_planning_reads_outlives_an_empty_plan(tmp_path, already_requested):
    async with _upkeep(tmp_path, [_text({'expressions': [], 'terms': []})]) as (upkeep, store, memory, forks, bodies):
        store.now = lambda: 1790000000.0
        if already_requested:
            upkeep.request(SCENE, 'expressions')
        read = store.read

        async def requested(function, /, *args, **kwargs):
            result = await read(function, *args, **kwargs)
            if function == store.memory_messages:
                store.read = read
                _group_messages(store)
                upkeep.request(SCENE, 'expressions')
            return result

        store.read = requested
        assert not await upkeep._step(SCENE)
        # Fresh messages below every threshold: only the kept request runs the pass.
        assert await upkeep._step(SCENE)
        assert LearningStore(store).latest(SCENE)['status'] == 'complete'


@pytest.mark.asyncio
async def test_a_request_during_the_history_fork_runs_the_new_messages_next(tmp_path):
    replies = [_text({'expressions': [], 'terms': []})] * 2
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        store.now = lambda: 1790000000.0
        _group_messages(store)
        upkeep.request(SCENE, 'expressions')
        fork = upkeep.fork

        async def requested(scene):
            upkeep.fork = fork
            _receive(store, '这一条也要整理', 70002, 40005)
            upkeep.request(scene, 'expressions')
            return await fork(scene)

        upkeep.fork = requested
        assert await upkeep._step(SCENE)
        assert await upkeep._step(SCENE)
        assert LearningStore(store).state(SCENE)['after_seq'] == store.max_message_seq(SCENE)
        assert len(bodies()) == 2


@pytest.mark.asyncio
async def test_items_that_fail_a_check_are_dropped_and_the_pass_completes(tmp_path):
    replies = [_text({'expressions': [{'situation': '有人约周末打游戏', 'style': '冲冲冲', 'sources': ['40001', '99999']},
                                      {'situation': '', 'style': '空情境', 'sources': ['40001']}],
                      'terms': [_judgment('yyds'), _judgment('不存在的词')]})]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        _group_messages(store)
        upkeep.request(SCENE, 'expressions')
        assert await upkeep._step(SCENE)
        assert memory.jobs.latest(SCENE)['status'] == 'complete'
        learning = LearningStore(store)
        assert learning.latest(SCENE)['status'] == 'complete'
        assert [item['style'] for item in learning.adopted(SCENE)] == ['冲冲冲']
        assert [item['term'] for item in JargonStore(store).items(SCENE, None, 10, 0)['items']] == ['yyds']


@pytest.mark.asyncio
async def test_messages_already_in_the_session_are_named_by_id(tmp_path):
    async with _upkeep(tmp_path, []) as (upkeep, store, memory, forks, bodies):
        _group_messages(store)
        rows = store.memory_messages(SCENE, 0, limit=10)
        plan = Plan(rows=rows, memory_after=0, expressions_after=0)
        history = [{'role': 'user', 'content': '<msg id="40001" from="成员70002">周末打游戏冲冲冲 yyds</msg>'}]
        tools = [{'type': 'function', 'function': {'name': 'memory', 'parameters': {}}}]
        instruction, keys, humans, writes_memory = await upkeep._instruction(SCENE, plan, history, tools)
        assert writes_memory and set(keys) == humans == {'40001', '40002', '40003', '40004'}
        assert 'id 为 40001 的消息' in instruction
        assert '周末打游戏冲冲冲' not in instruction and 'yyds 今天也是' in instruction


def _reply(text: str) -> ModelReply:
    return ModelReply(message={'role': 'assistant', 'content': text}, text=text, tool_calls=[], finish_reason='stop',
                      usage=None, token_usage=None)


def test_results_keep_only_items_citing_member_messages_of_the_pass():
    humans = {'1', '2'}
    texts = {'1': '今天 yyds', '2': '好耶'}
    results, dropped = parse_results(_reply('```json\n' + json.dumps({'terms': [_judgment('yyds')]}) + '\n```'),
                                     humans, texts, set())
    assert results['terms'] == [_judgment('yyds')] and results['expressions'] == [] and not dropped
    results, dropped = parse_results(_reply(json.dumps({
        'expressions': [{'situation': 'a', 'style': 'b', 'sources': ['9']}],
        'effects': [{'entry_seq': 5, 'reaction': 'agree', 'reason': '接话了'},
                    {'entry_seq': 6, 'reaction': 'agree', 'reason': '不在本批'}]})), humans, texts, {5})
    assert results['expressions'] == [] and results['effects'] == {5: ('agree', '接话了')}
    assert len(dropped) == 2
    with pytest.raises(ValueError, match='Invalid upkeep result'):
        parse_results(_reply('[]'), humans, texts, set())


@pytest.mark.parametrize('ingest', [True, False])
def test_memory_stays_loaded_while_upkeep_writes_with_it(tmp_path, ingest):
    write_instance(tmp_path, ['onebot:70001'])
    path = tmp_path / 'lenbot.config.json'
    source = json.loads(path.read_text())
    source['memory'] = {'backend': 'local', 'local': {'directory': 'memory'}, **({'ingest': {}} if ingest else {})}
    path.write_text(json.dumps(source, ensure_ascii=False))
    persona = tmp_path / 'persona/persona.yaml'
    persona.write_text(persona.read_text().replace(
        'tools: [tool_search, schedule, schedule_list, schedule_cancel]', 'tools: [tool_search, say, memory]'))
    config = load_host_config(tmp_path)

    async def tools():
        with Store(config.database) as store:
            async with (ChatModel(config.model_settings('mind')) as mind,
                        open_memory(config, store, active_personas={SCENE: 'synthetic-owner'}) as memory):
                chat = Chat(config.scene_config(SCENE), load_persona(config.scenes[SCENE].persona), store, mind,
                            memory=memory)
                return {tool['function']['name'] for tool in chat.toolset.tools}, chat.context.system
    names, system = asyncio.run(tools())
    assert ('memory' in names) is ingest
    assert ('长期记忆用 memory 工具读写' in system) is ingest
    assert ('用 tool_search 加载 memory 后按 path read' in system) is not ingest


@pytest.mark.asyncio
async def test_used_up_tool_rounds_ask_for_the_result(tmp_path):
    replies = [turns._calls(('memory', {'action': 'search', 'query': '游戏'})),
               _text({'expressions': [], 'terms': []})]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        upkeep.config.memory.ingest.max_steps = 1
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        last = bodies()[1]['messages']
        assert last[-2]['content'] == '整理的工具次数用完了，这次没有执行。' and '工具次数用完了' in last[-1]['content']
        assert memory.jobs.latest(SCENE)['status'] == 'complete'


@pytest.mark.asyncio
async def test_the_worker_keeps_running_after_an_unexpected_error(tmp_path, monkeypatch):
    monkeypatch.setattr(upkeep_module, 'ERROR_BACKOFF_SECONDS', 0)
    async with _upkeep(tmp_path, [_text({'expressions': [], 'terms': []})]) as (upkeep, store, memory, forks, bodies):
        _group_messages(store)
        working = upkeep.fork
        calls = []
        recovered = asyncio.Event()

        def updated():
            if calls and SCENE not in upkeep.errors:
                recovered.set()

        async def flaky(scene):
            calls.append(scene)
            if len(calls) == 1:
                raise OSError('synthetic database hiccup')
            return await working(scene)
        upkeep.fork = flaky
        upkeep.on_update = updated
        upkeep.request(SCENE, 'memory')
        upkeep.start()
        try:
            # Memory completes before learning; wait for the worker's recovery notification.
            await asyncio.wait_for(recovered.wait(), timeout=3)
            assert upkeep.running(SCENE)
            assert memory.jobs.latest(SCENE)['status'] == 'complete'
            assert LearningStore(store).latest(SCENE)['status'] == 'complete'
            assert JargonStore(store).latest(SCENE)['status'] == 'complete'
        finally:
            await upkeep.close()
        assert len(calls) == 2 and SCENE not in upkeep.errors


@pytest.mark.asyncio
async def test_jargon_discovery_reclassification_and_manual_priority(tmp_path):
    first = _judgment('洗锅', 'special', '清理构建缓存',
                      [_evidence('52001', '本群洗锅就是清理构建缓存')])
    ordinary = _judgment('早餐', 'ordinary')
    async with _upkeep(tmp_path, [_text({'terms': [first, ordinary]}),
                                  _text({'terms': [_judgment('洗锅', 'uncertain'), ordinary]}),
                                  _text({'terms': [first, ordinary]})]) as (upkeep, store, memory, forks, bodies):
        _receive(store, '本群洗锅就是清理构建缓存', 70002, 52001)
        _receive(store, '我在吃早餐', 70003, 52002)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        records = JargonStore(store)
        learned = records.items(SCENE, 'learned', 20, 0)['items']
        assert len(learned) == 1 and learned[0]['term'] == '洗锅'
        term = learned[0]
        match = records.matches(SCENE, ['这次构建要洗锅'])
        assert match[0]['meaning'] == '清理构建缓存' and match[0]['usage_condition'] == '本群的构建讨论'
        assert records.pending(SCENE) == []
        assert len(bodies()) == 1
        records.update(SCENE, term['id'], '人工指定的解释', 'adopted')
        _receive(store, '洗锅这个解释范围不准确', 70003, 52003)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        assert records.item(SCENE, term['id'])['classification'] == 'uncertain'
        assert records.matches(SCENE, ['洗锅'])[0]['meaning'] == '人工指定的解释'
        records.update(SCENE, term['id'], None, 'rejected')
        _receive(store, '本群洗锅就是清理构建缓存', 70002, 52004)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        assert records.item(SCENE, term['id'])['status'] == 'rejected'
        assert records.matches(SCENE, ['洗锅']) == []
        assert len(bodies()) == 3


@pytest.mark.parametrize('change', [
    {'classification': 'made_up'},
    {'group_meaning': None},
    {'evidence': [_evidence('bot', '洗锅就是清缓存')]},
    {'evidence': [_evidence('1', '原文没有这句话')]},
    {'evidence': [_evidence('3', '没问题', 'usage')]},
    {'evidence': [_evidence('1', '洗锅就是清缓存', 'usage')]},
    {'aliases': ['刷锅']},
    {'evidence': [_evidence(['1'], '洗锅就是清缓存')]},
])
def test_jargon_protocol_requires_grounded_special_usage(change):
    item = {**_judgment('洗锅', 'special', '清缓存', [_evidence('1', '洗锅就是清缓存')]), **change}
    results, dropped = parse_results(_reply(json.dumps({'terms': [item]})), {'1', '2', '3'},
                                     {'1': '洗锅就是清缓存', '2': '洗锅', '3': '没问题'}, set())
    assert results['terms'] == [] and dropped


def test_jargon_protocol_deduplicates_sources_and_accepts_adjacent_explanations():
    item = _judgment('洗锅', 'special', '清缓存',
                     [_evidence('2', '是指清缓存'), _evidence('2', '是指清缓存')])
    for evidence in item['evidence']:
        evidence['term_message_id'] = '1'
    results, dropped = parse_results(_reply(json.dumps({'terms': [item]})), {'1', '2'},
                                     {'1': '什么是洗锅？', '2': '是指清缓存'}, set())
    assert not dropped and len(results['terms'][0]['evidence']) == 1
    usage = _judgment('洗锅', 'special', '清缓存', [
        _evidence('1', '洗锅后编译好了', 'usage', 'day1'),
        _evidence('2', '先洗锅再重新构建', 'usage', 'day2')])
    results, dropped = parse_results(_reply(json.dumps({'terms': [usage]})), {'1', '2'},
                                     {'1': '洗锅后编译好了', '2': '先洗锅再重新构建'}, set())
    assert not dropped and results['terms'][0]['classification'] == 'special'


@pytest.mark.asyncio
async def test_alias_evidence_merges_automatic_forms_and_keeps_manual_control(tmp_path):
    alias = _judgment('手帐本', 'special', '固定资料标签', [
        _evidence('53002', '本群的手帐本和手账本都指固定资料标签')])
    alias['aliases'] = ['手账本']
    async with _upkeep(tmp_path, [_text({'terms': [_judgment('手账本')]}),
                                  _text({'terms': [alias]}),
                                  _text({'terms': [alias]})]) as (upkeep, store, memory, forks, bodies):
        _receive(store, '手账本今天有更新', 70002, 53001)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        records = JargonStore(store)
        _receive(store, '本群的手帐本和手账本都指固定资料标签', 70003, 53002)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        items = records.items(SCENE, None, 20, 0)['items']
        assert len(items) == 1 and items[0]['term'] == '手帐本'
        assert items[0]['count'] == 2
        assert records.matches(SCENE, ['手账本'])[0]['meaning'] == '固定资料标签'
        # An explicitly disabled spelling retains its decision during another merge.
        with store.db:
            store.db.execute("INSERT INTO jargon(scene,term,count,sample_seqs,status,updated) "
                             "VALUES (?, '手账本',1,'[1]','rejected',0)", (SCENE,))
        _receive(store, '本群的手帐本和手账本都指固定资料标签', 70003, 53003)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        assert records.items(SCENE, 'rejected', 20, 0)['items'][0]['term'] == '手账本'
        assert records.matches(SCENE, ['手账本']) == []
        assert records.matches(SCENE, ['手帐本'])[0]['meaning'] == '固定资料标签'


@pytest.mark.asyncio
async def test_latin_jargon_matches_whole_words_and_reassessment_removes_automatic_context(tmp_path):
    definition = _judgment('O', 'special', '本群的固定测试节点', [
        _evidence('54001', '在我们群 O 指固定测试节点')])
    async with _upkeep(tmp_path, [_text({'terms': [definition]}),
                                  _text({'terms': [_judgment('O', 'ordinary')]})]) as (upkeep, store, memory, forks, bodies):
        _receive(store, '在我们群 O 指固定测试节点', 70002, 54001)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        records = JargonStore(store)
        assert records.matches(SCENE, ['FOO OOPS']) == []
        assert records.matches(SCENE, ['节点 O 可以启动'])
        _receive(store, '现在 O 按普通字母使用了', 70003, 54002)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        assert records.matches(SCENE, ['O']) == []
        assert records.pending(SCENE) == []


@pytest.mark.asyncio
async def test_a_spelling_merged_as_an_alias_is_not_judged_again_and_known_terms_wait_for_a_due_pass(tmp_path):
    alias = _judgment('手帐本', 'special', '固定资料标签', [_evidence('53002', '本群的手帐本和手账本都指固定资料标签')])
    alias['aliases'] = ['手账本']
    async with _upkeep(tmp_path, [_text({'terms': [alias]})] * 2) as (upkeep, store, memory, forks, bodies):
        records = JargonStore(store)
        with store.db:
            store.db.execute("INSERT INTO jargon(scene,term,count,sample_seqs,status,updated) "
                             "VALUES (?, '手账本',1,'[1]','rejected',0), (?, '旧词',1,'[1]','pending',0)", (SCENE, SCENE))
        # Unjudged records alone do not start a pass.
        assert not await upkeep._step(SCENE) and bodies() == []
        _receive(store, '本群的手帐本和手账本都指固定资料标签', 70003, 53002)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        assert records.items(SCENE, 'rejected', 20, 0)['items'][0]['term'] == '手账本'
        assert [item['term'] for item in records.pending(SCENE)] == ['旧词']
        # The reply leaves out 旧词: asked once more, then it waits for a later pass.
        assert not await upkeep._step(SCENE)
        assert len(bodies()) == 2


@pytest.mark.asyncio
async def test_a_known_term_without_a_usable_judgment_waits_and_the_rest_of_the_pass_completes(tmp_path):
    unusable = _judgment('手账本', 'uncertain', None, [_evidence('53002', '这句不在原话里', kind='usage')])
    async with _upkeep(tmp_path, [_text({'terms': [_judgment('手账本')]}), _text({'terms': [unusable]}),
                                  _text({'terms': [unusable]})]) as (upkeep, store, memory, forks, bodies):
        _receive(store, '手账本今天有更新', 70002, 53001)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        before = memory.jobs.after(SCENE)
        _receive(store, '手账本又更新了', 70002, 53002)
        upkeep.request(SCENE, 'jargon')
        assert await upkeep._step(SCENE)
        assert SCENE not in upkeep._failures and len(bodies()) == 3
        assert memory.jobs.after(SCENE) > before
        assert JargonStore(store).state(SCENE)['after_seq'] == memory.jobs.after(SCENE)
        assert [item['term'] for item in JargonStore(store).pending(SCENE)] == ['手账本']


@pytest.mark.asyncio
async def test_upkeep_stuck_on_provider_failures_starts_over_once_the_chat_model_recovers(tmp_path, monkeypatch):
    busy = (429, 'application/json', b'{"error": {"message": "rate limited"}}')
    replies = [busy] * upkeep_module.AUTO_RETRIES + [_text({'expressions': [], 'terms': []})]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        _group_messages(store)
        monkeypatch.setattr(upkeep_module, 'RETRY_DELAY_SECONDS', 0)
        upkeep.request(SCENE, 'expressions')
        # The asked-for pass and its automatic retries all meet the provider limit.
        for _ in range(upkeep_module.AUTO_RETRIES):
            assert await upkeep._step(SCENE)
        # The usual automatic retries are used up; without a recovery it would wait for the panel.
        assert not await upkeep._step(SCENE)
        assert len(bodies()) == upkeep_module.AUTO_RETRIES
        assert memory.jobs.latest(SCENE)['status'] == 'failed'

        upkeep.model_recovered()
        assert await upkeep._step(SCENE)
        assert memory.jobs.latest(SCENE)['status'] == 'complete'
        assert LearningStore(store).latest(SCENE)['status'] == 'complete'
        # One recovery gives the attempts back once; nothing is left to run.
        upkeep.model_recovered()
        assert not await upkeep._step(SCENE)


@pytest.mark.asyncio
@pytest.mark.parametrize('over_budget', [False, True])
@pytest.mark.parametrize('memory_enabled', [True, False])
async def test_archived_or_over_budget_batch_uses_its_own_prefix(tmp_path, over_budget, memory_enabled):
    async with _upkeep(tmp_path, [_text({})]) as (upkeep, store, memory, forks, bodies):
        if not memory_enabled:
            await upkeep.set_memory_ingest(False)
        _receive(store, '这一条需要整理', 70002, 50001)
        if not over_budget:
            with store.db:
                store.db.execute("INSERT INTO mind_sessions(scene,last_message_seq) VALUES (?,?)",
                                 (SCENE, store.max_message_seq(SCENE)))
        prefix = '当前对话里的内容 ' + ('冷' * 31000 + ' id="50001"' if over_budget else 'id="60001"')
        store.append(SCENE, {'role': 'user', 'content': prefix})
        upkeep.request(SCENE, 'expressions')
        assert await upkeep._step(SCENE)
        [request] = bodies()
        system, instruction = request['messages']
        assert system['role'] == 'system' and instruction['role'] == 'user'
        assert '当前对话里的内容' not in str(request['messages'])
        assert '这一条需要整理' in instruction['content']
        assert [tool['function']['name'] for tool in request.get('tools', [])] == (['memory'] if memory_enabled else [])


@pytest.mark.asyncio
@pytest.mark.parametrize('accepted', [True, False])
async def test_memory_tools_share_draft_and_publish_only_after_valid_json(tmp_path, accepted):
    path, old = 'events/新事件.md', 'events/旧事件.md'
    body = '周末去看海。' * 400
    write = {'action': 'write', 'path': path, 'content': body, 'reason': '群友约定'}
    calls = [write, {'action': 'read', 'path': path}, {'action': 'delete', 'path': old, 'reason': '已结束'},
             {'action': 'read', 'path': old}, {'action': 'browse', 'path': 'events'},
             {'action': 'search', 'query': '看海'}, {**write, 'path': '../bad.md'}]
    replies = [turns._calls(*(('memory', call) for call in calls))]
    replies.extend([_text({})] if accepted else [_text('无 JSON'), _text('仍无 JSON')])
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        await memory.write(SCENE, old, '曾经约了去看海。', '之前的约定')
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        feedback = [m['content'] for m in bodies()[1]['messages'] if m['role'] == 'tool']
        assert json.loads(feedback[1])['content'] == body
        assert 'FileNotFoundError' in feedback[3]
        assert [node['path'] for node in json.loads(feedback[4])['nodes']] == [path]
        assert [hit['path'] for hit in json.loads(feedback[5])['hits']] == [path]
        assert 'unsupported segment' in feedback[6]
        job = memory.jobs.latest(SCENE)
        assert job['details']['tools'][0]['arguments'] == {k: v for k, v in write.items() if k != 'content'} | {
            'content_chars': len(body)}
        assert all(len(tool['result']) <= 500 for tool in job['details']['tools'])
        if accepted:
            assert job['status'] == 'complete'
            assert (await memory.backend.read(SCENE, path)).content == body
            assert [change['action'] for change in await memory.history(SCENE, old)] == ['write', 'delete']
        else:
            assert job['status'] == 'failed' and memory.jobs.after(SCENE) == 0
            assert await memory.history(SCENE, path) == []
            assert [change['action'] for change in await memory.history(SCENE, old)] == ['write']
            assert (await memory.backend.read(SCENE, old)).content == '曾经约了去看海。'


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [True, False])
async def test_interruption_before_final_reply_discards_memory_edits(tmp_path, monkeypatch, cancel):
    write = {'action': 'write', 'path': 'events/new.md', 'content': '尚未确认', 'reason': '整理'}
    async with _upkeep(tmp_path, [turns._calls(('memory', write))]) as (upkeep, store, memory, forks, bodies):
        waiting = asyncio.Event()
        complete = upkeep.mind.complete

        async def wait_for_final(messages, *args, **kwargs):
            if messages[-1]['role'] == 'tool':
                waiting.set()
                await asyncio.Future()
            return await complete(messages, *args, **kwargs)

        monkeypatch.setattr(upkeep.mind, 'complete', wait_for_final)
        upkeep.config.memory.ingest.timeout_seconds = 5 if cancel else .4
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        task = asyncio.create_task(upkeep._step(SCENE))
        await asyncio.wait_for(waiting.wait(), 2)
        assert await memory.history(SCENE, write['path']) == []
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await asyncio.wait_for(task, 2)
        assert memory.jobs.latest(SCENE)['status'] == ('interrupted' if cancel else 'failed')
        assert memory.jobs.after(SCENE) == 0
        assert await memory.backend.tree(SCENE) == []


@pytest.mark.asyncio
async def test_wait_for_model_slot_preserves_the_pass_budget(tmp_path):
    from len_bot.next.models.slots import ModelSlots

    async with _upkeep(tmp_path, [_text({})]) as (upkeep, store, memory, forks, bodies):
        upkeep.config.memory.ingest.timeout_seconds = .4
        upkeep.slots = ModelSlots(1)
        begun = asyncio.Event()
        upkeep.on_update = begun.set
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        async with upkeep.slots.slot():
            task = asyncio.create_task(upkeep._step(SCENE))
            await asyncio.wait_for(begun.wait(), 2)
            await asyncio.sleep(.5)
            assert not task.done() and not bodies()
        assert await task
        assert memory.jobs.latest(SCENE)['status'] == 'complete'


@pytest.mark.asyncio
async def test_ordinary_term_needs_five_new_message_samples(tmp_path):
    term = _judgment('早餐', 'ordinary')
    async with _upkeep(tmp_path, [_text({'terms': [term]}), _text({}), _text({'terms': [term]})]) as (
        upkeep, store, memory, forks, bodies,
    ):
        for start, count in [(0, 1), (1, 4), (5, 1)]:
            for offset in range(count):
                _receive(store, '今天的早餐', 70002, 61000 + start + offset)
            upkeep.request(SCENE, 'jargon')
            assert await upkeep._step(SCENE)
        instructions = [body['messages'][-1]['content'] for body in bodies()]
        assert len(instructions) == 3
        assert '上次评估位置' not in instructions[1]
        assert '上次评估位置' in instructions[2]
        item = upkeep.jargon.items(SCENE, 'ordinary', 10, 0)['items'][0]
        assert item['count'] == 6 and item['last_evaluated_seq'] == store.max_message_seq(SCENE)


@pytest.mark.asyncio
@pytest.mark.parametrize('conflict_kind', ['modified', 'created', 'deleted'])
async def test_memory_draft_aborts_commit_when_target_changed_externally(tmp_path, monkeypatch, conflict_kind):
    target = 'people/70002.md'
    write_call = ('memory', {'action': 'write', 'path': target, 'content': '后台整理草稿内容。', 'reason': '整理'})
    if conflict_kind == 'created':
        replies = [turns._calls(write_call), _text({'expressions': [], 'terms': []})]
    else:
        replies = [
            turns._calls(('memory', {'action': 'read', 'path': target})),
            turns._calls(write_call),
            _text({'expressions': [], 'terms': []}),
        ]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        if conflict_kind != 'created':
            await memory.write(SCENE, target, '人工初版内容。', '初始记录')
        _group_messages(store)

        complete = upkeep.mind.complete
        tampered = False

        async def tamper_before_final(messages, *args, **kwargs):
            nonlocal tampered
            if not tampered and messages[-1]['role'] == 'tool':
                tampered = True
                if conflict_kind == 'modified':
                    await memory.write(SCENE, target, '人工最新编辑。', '面板人工修改')
                elif conflict_kind == 'created':
                    await memory.write(SCENE, target, '人工新建内容。', '面板人工新建')
                else:
                    await memory.delete(SCENE, target, '面板人工删除', forget=False)
            return await complete(messages, *args, **kwargs)

        monkeypatch.setattr(upkeep.mind, 'complete', tamper_before_final)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)

        job = memory.jobs.latest(SCENE)
        assert job['status'] == 'failed'
        assert '在整理期间已被修改' in (job['error'] or '')
        assert memory.jobs.after(SCENE) == 0
        if conflict_kind == 'modified':
            assert (await memory.backend.read(SCENE, target)).content == '人工最新编辑。'
        elif conflict_kind == 'created':
            assert (await memory.backend.read(SCENE, target)).content == '人工新建内容。'
        else:
            with pytest.raises(FileNotFoundError):
                await memory.backend.read(SCENE, target)


@pytest.mark.asyncio
async def test_memory_draft_search_records_baseline_and_blocks_stale_write(tmp_path, monkeypatch):
    target = 'people/70002.md'
    write_call = ('memory', {'action': 'write', 'path': target, 'content': '基于旧搜索预览的草稿。', 'reason': '整理'})
    replies = [
        turns._calls(('memory', {'action': 'search', 'query': '草莓蛋糕'})),
        turns._calls(('memory', {'action': 'read', 'path': target})),
        turns._calls(write_call),
        _text({'expressions': [], 'terms': []}),
    ]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        await memory.write(SCENE, target, '群友喜欢草莓蛋糕。', '初始记录')
        _group_messages(store)

        complete = upkeep.mind.complete
        tampered = False

        async def tamper_after_search(messages, *args, **kwargs):
            nonlocal tampered
            if not tampered and messages[-1]['role'] == 'tool':
                tampered = True
                await memory.write(SCENE, target, '人工刚补充：群友对花生过敏且喜欢草莓蛋糕。', '面板修改')
            return await complete(messages, *args, **kwargs)

        monkeypatch.setattr(upkeep.mind, 'complete', tamper_after_search)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)

        job = memory.jobs.latest(SCENE)
        assert job['status'] == 'failed'
        assert '在整理期间已被修改' in (job['error'] or '')
        assert (await memory.backend.read(SCENE, target)).content == '人工刚补充：群友对花生过敏且喜欢草莓蛋糕。'


@pytest.mark.asyncio
async def test_memory_tools_share_draft_and_publish_on_win32_encoded_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(local_module.sys, 'platform', 'win32')
    path, old = 'events/新事件.md', 'events/旧事件.md'
    person = 'people/onebot:70001/profile.md'
    body = '周末去看海。'
    calls = [
        {'action': 'write', 'path': path, 'content': body, 'reason': '群友约定'},
        {'action': 'read', 'path': path},
        {'action': 'delete', 'path': old, 'reason': '已结束'},
        {'action': 'read', 'path': old},
        {'action': 'browse', 'path': 'events'},
        {'action': 'browse', 'path': 'people'},
        {'action': 'search', 'query': '看海'},
    ]
    replies = [turns._calls(*(('memory', call) for call in calls)), _text({})]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        await memory.write(SCENE, old, '曾经约了去看海。', '之前的约定')
        await memory.write(SCENE, person, '群友 70001 资料。', '人物建档')
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)

        feedback = [m['content'] for m in bodies()[1]['messages'] if m['role'] == 'tool']
        assert json.loads(feedback[1])['content'] == body
        assert 'FileNotFoundError' in feedback[3]
        assert [node['path'] for node in json.loads(feedback[4])['nodes']] == [path]
        assert [node['path'] for node in json.loads(feedback[5])['nodes']] == ['people/onebot:70001']
        assert [hit['path'] for hit in json.loads(feedback[6])['hits']] == [path]

        job = memory.jobs.latest(SCENE)
        assert job['status'] == 'complete'
        assert (await memory.backend.read(SCENE, path)).content == body
        assert [item['path'] for item in await memory.backend.tree(SCENE)] == [path, person]
        assert [change['action'] for change in await memory.history(SCENE, old)] == ['write', 'delete']
        scene_root = memory.backend.root / 'scenes' / 'onebot%3Agroup%3A80001'
        assert (scene_root / 'events' / '%E6%96%B0%E4%BA%8B%E4%BB%B6.md').exists()
        assert (scene_root / 'people' / 'onebot%3A70001' / 'profile.md').exists()

@pytest.mark.asyncio
async def test_due_memory_range_keeps_its_tail_after_failure(tmp_path):
    busy = (503, 'application/json', b'{}')
    async with _upkeep(tmp_path, [_text({}), busy, _text({})]) as (upkeep, store, memory, forks, bodies):
        now = 1790000001.0
        store.now = lambda: now
        await upkeep.disable(SCENE, 'expressions')
        await upkeep.disable(SCENE, 'jargon')
        ingest = upkeep.config.memory.ingest
        ingest.min_messages = 80
        ingest.idle_seconds = 0
        for i in range(79):
            _receive(store, f'样本{i}', 70002, 50001 + i)
        assert not await upkeep._step(SCENE)
        _receive(store, '尾段末条', 70002, 50080)
        end = store.max_message_seq(SCENE)
        assert await upkeep._step(SCENE)
        first = memory.jobs.after(SCENE)
        assert first < end and memory.jobs.latest(SCENE)['details']['message_count'] == 50

        _receive(store, '下轮才处理', 70002, 50081)
        assert await upkeep._step(SCENE)
        assert memory.jobs.latest(SCENE)['status'] == 'failed'
        assert memory.jobs.after(SCENE) == first
        now += 61
        assert await upkeep._step(SCENE)
        assert memory.jobs.after(SCENE) == end
        assert memory.jobs.latest(SCENE)['details']['message_count'] == 30
        assert '尾段末条' in str(bodies()[-1]['messages'])
        assert '下轮才处理' not in str(bodies()[-1]['messages'])
        assert not await upkeep._step(SCENE)


@pytest.mark.asyncio
@pytest.mark.parametrize('retry', [True, False])
async def test_memory_uses_own_prefix_for_large_history_or_retry(tmp_path, retry):
    replies = [(503, 'application/json', b'{}')] * 2 if retry else []
    async with _upkeep(tmp_path, [*replies, _text({})]) as (upkeep, store, memory, forks, bodies):
        now = 1790000001.0
        store.now = lambda: now
        _receive(store, '本轮记录', 70002, 50001)
        store.append(SCENE, {'role': 'user', 'content': '旧会话前缀' + ('长' * (1 if retry else 15000))})
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        if retry:
            assert '旧会话前缀' in str(bodies()[0]['messages'])
            now += 61
            assert await upkeep._step(SCENE)
            assert '旧会话前缀' in str(bodies()[1]['messages'])
            now += 121
            assert await upkeep._step(SCENE)
        messages = bodies()[-1]['messages']
        assert '旧会话前缀' not in str(messages)
        assert '本轮记录' in messages[-1]['content']
        assert memory.jobs.latest(SCENE)['status'] == 'complete'


@pytest.mark.asyncio
@pytest.mark.parametrize(('previous', 'shift', 'size'), [
    ('TimeoutError:', 0, 25), ('ValueError:', 0, 50), ('TimeoutError:', 1, 50),
])
async def test_persisted_timeouts_only_shrink_the_pending_memory_range(tmp_path, previous, shift, size):
    async with _upkeep(tmp_path, [_text({}) for _ in range(5)]) as (upkeep, store, memory, forks, bodies):
        await upkeep.disable(SCENE, 'expressions')
        await upkeep.disable(SCENE, 'jargon')
        for i in range(100):
            _receive(store, f'样本{i}', 70002, 60001 + i)
        first = store.memory_messages(SCENE, 0, limit=1)[0][0]
        jobs = memory.jobs
        for start, error in [(first + shift, previous), (first, 'TimeoutError:')]:
            jobs.status(jobs.create(SCENE, 'local', start, first + 49), 'failed', error)
        end = store.max_message_seq(SCENE)
        assert jobs.after(SCENE) == 0
        for i in range(100 // size):
            assert await upkeep._step(SCENE)
            assert jobs.latest(SCENE)['details']['message_count'] == size
            if i == 0:
                for n in range(100):
                    _receive(store, f'新记录{n}', 70002, 61001 + n)
        assert jobs.after(SCENE) == end
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        assert jobs.latest(SCENE)['details']['message_count'] == 50


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['preview', 'same_reply', 'over_budget'])
async def test_overwrite_requires_the_original_in_a_previous_reply(tmp_path, mode):
    path = 'events/example.md'
    read = ('memory', {'action': 'read', 'path': path})
    write = ('memory', {'action': 'write', 'path': path, 'content': '新稿', 'reason': '更正'})
    original = '原稿' * (7000 if mode == 'over_budget' else 1)
    if mode == 'same_reply':
        replies = [turns._calls(read, write)]
    else:
        lookup = ('memory', {'action': 'search', 'query': '原稿'}) if mode == 'preview' else read
        replies = [turns._calls(lookup), turns._calls(write)]
    async with _upkeep(tmp_path, [*replies, _text({})]) as (upkeep, store, memory, forks, bodies):
        await memory.write(SCENE, path, original, '初始记录')
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        assert memory.jobs.latest(SCENE)['status'] == 'failed'
        assert memory.jobs.after(SCENE) == 0
        assert (await memory.backend.read(SCENE, path)).content == original
        if mode == 'over_budget':
            feedback = [m['content'] for m in bodies()[1]['messages'] if m['role'] == 'tool']
            assert len(feedback) == 1 and '原稿' not in feedback[0]


@pytest.mark.asyncio
async def test_duplicate_read_leaves_one_write_round_and_a_tool_free_result(tmp_path):
    path = 'events/example.md'
    read = {'action': 'read', 'path': path}
    write = {'action': 'write', 'path': path, 'content': '记录补全', 'reason': '更正'}
    replies = [turns._calls(('memory', read)), turns._calls(('memory', dict(read, scope='scene'))),
               turns._calls(('memory', write)), _text({})]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        await memory.write(SCENE, path, '已有原稿', '初始记录')
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        job = memory.jobs.latest(SCENE)
        assert job['status'] == 'complete'
        assert job['details']['lookup_rounds'] == 2
        assert 0 < job['details']['lookup_tokens_estimate'] <= 12000
        assert not bodies()[-1].get('tools')
        results = [m['content'] for m in bodies()[-1]['messages'] if m['role'] == 'tool']
        assert sum('已有原稿' in result for result in results) == 1
        assert (await memory.backend.read(SCENE, path)).content == '记录补全'


@pytest.mark.asyncio
async def test_lookup_budget_is_shared_by_files_and_a_blocked_write_can_be_corrected(tmp_path):
    path = 'events/a.md'
    other = 'events/b.md'
    write = ('memory', {'action': 'write', 'path': path, 'content': '修正', 'reason': '更新'})
    replies = [turns._calls(write), turns._calls(*[('memory', {'action': 'read', 'path': p}) for p in (path, other)]),
               turns._calls(write), _text({})]
    async with _upkeep(tmp_path, replies) as (upkeep, store, memory, forks, bodies):
        await memory.write(SCENE, path, '甲' * 7000, '初始记录')
        await memory.write(SCENE, other, '乙' * 7000, '初始记录')
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        job = memory.jobs.latest(SCENE)
        assert job['status'] == 'complete' and len(job['details']['writes']) == 1
        results = [m['content'] for m in bodies()[-1]['messages'] if m['role'] == 'tool']
        assert '甲' * 7000 in results[1] and '乙' not in results[2]
        assert (await memory.backend.read(SCENE, path)).content == '修正'


@pytest.mark.asyncio
async def test_lookup_limit_never_returns_a_third_file_or_loops_forever(tmp_path):
    paths = ['events/a.md', 'events/b.md', 'events/c.md']
    replies = [turns._calls(('memory', {'action': 'read', 'path': path})) for path in paths]
    async with _upkeep(tmp_path, [*replies, _text({})]) as (upkeep, store, memory, forks, bodies):
        for path in paths:
            await memory.write(SCENE, path, f'原文 {path}', '初始记录')
        _group_messages(store)
        upkeep.request(SCENE, 'memory')
        assert await upkeep._step(SCENE)
        assert memory.jobs.latest(SCENE)['status'] == 'complete'
        assert len(bodies()) == 4 and not bodies()[-1].get('tools')
        results = [m['content'] for m in bodies()[-1]['messages'] if m['role'] == 'tool']
        assert len(results) == 3
        assert '原文 events/a.md' in results[0] and '原文 events/b.md' in results[1]
        assert '原文' not in results[2]
