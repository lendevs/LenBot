"""Only the host can turn a group message ID into a confirmed OneBot recall."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from len_bot.next.platform.adapter import PlatformCallError
from len_bot.plugin import Invocation, Notice, Segment
from len_bot.plugin_testing import PluginTest
from test_next_plugins import _copy_sample

GROUP = "onebot:group:80001"
OTHER = "onebot:group:80002"
IMAGE = Segment("image", {"file": "photo"})


def package(root, permissions='["moderate"]'):
    directory = _copy_sample(root, "sample")
    if permissions is not None:
        path = directory / "plugin.toml"
        path.write_text(f"permissions = {permissions}\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    return directory


@pytest.mark.asyncio
@pytest.mark.parametrize("permissions", [None, "[]", '["history", "send"]'])
async def test_recall_always_requires_explicit_permission(tmp_path, permissions):
    async with PluginTest(package(tmp_path, permissions)) as bot:
        ctx = Invocation(bot.host.plugins["sample"].context, GROUP, bot.add_message("", message_id="42"))
        with pytest.raises(PermissionError, match="moderate"):
            await ctx.recall_message()


@pytest_asyncio.fixture
async def group(tmp_path):
    async with PluginTest(package(tmp_path), scenes=[GROUP, OTHER, "onebot:private:70001", "telegram:group:-1"],
                          bots={"telegram": "telegram:90002"}) as bot:
        runtime = bot.host.runtime
        runtime.platform_call = AsyncMock(return_value={"status": "ok", "retcode": 0})
        runtime.runners[GROUP] = SimpleNamespace(state=SimpleNamespace(closed=False, paused=False))
        bot.host.config.delivery = "live"
        ctx = Invocation(bot.host.plugins["sample"].context, GROUP, bot.add_message("", message_id="-42", parts=[IMAGE]))
        yield bot, ctx, runtime.platform_call


@pytest.mark.asyncio
async def test_recall_uses_current_scene_and_only_a_validated_id(group):
    bot, ctx, call = group
    assert await ctx.recall_message() is None
    call.assert_awaited_once_with("delete_msg", {"message_id": -42}, scene=GROUP)
    # Only the platform notice marks the stored message recalled.
    assert not bot.host.runtime.store.find_message(GROUP, "-42").recalled
    bot.add_message("older", message_id="2147483647")
    await ctx.recall_message("2147483647")
    call.assert_awaited_with("delete_msg", {"message_id": 2147483647}, scene=GROUP)


@pytest.mark.asyncio
async def test_recall_refuses_noncanonical_or_out_of_range_ids(group):
    _, ctx, call = group
    for invalid in ("", "0", "-0", "+1", "01", " 1", "1\n", "１２", "2147483648", "-2147483649", True, 1, {}):
        with pytest.raises(ValueError):
            await ctx.recall_message(invalid)
    with pytest.raises(ValueError):
        await replace(ctx, message=None).recall_message()
    call.assert_not_called()


@pytest.mark.asyncio
async def test_recall_rechecks_group_delivery_and_plugin_lifecycle(group):
    bot, ctx, call = group
    host = bot.host
    with pytest.raises(PermissionError):
        await replace(ctx, scene=OTHER).recall_message()
    for scene in ("onebot:private:70001", "telegram:group:-1", "onebot:group:80003"):
        with pytest.raises(PermissionError):
            await replace(ctx, scene=scene).recall_message("-42")
    host.config.delivery = "simulated"
    with pytest.raises(PermissionError):
        await ctx.recall_message()
    host.config.delivery = "live"
    state = host.runtime.runners[GROUP].state
    state.closed = True
    with pytest.raises(PermissionError):
        await ctx.recall_message()
    state.closed = False
    host.plugins["sample"].scenes = (OTHER,)
    with pytest.raises(PermissionError):
        await ctx.recall_message()
    host.plugins["sample"].scenes = (GROUP,)
    await host.stop_plugin("sample")
    with pytest.raises(RuntimeError):
        await ctx.recall_message()
    call.assert_not_called()


@pytest.mark.asyncio
async def test_recall_requires_a_stored_inbound_message_for_this_bot(group):
    bot, ctx, call = group
    store = bot.host.runtime.store
    bot.add_message("elsewhere", scene=OTHER, message_id="41")
    bot.add_message("echo", sender=ctx.bot_id, message_id="43")
    for index, change in enumerate((dict(send_status="sent"), dict(send_status="simulated"),
                                    dict(platform="telegram"), dict(bot_id="onebot:90002")), start=44):
        message = replace(ctx.message, id=str(index), platform_message_id=str(index), **change)
        store.enqueue(message, {}, message.time)
    for identifier in ("40", "41", "43", "44", "45", "46", "47"):
        with pytest.raises(PermissionError):
            await ctx.recall_message(identifier)
    store.save_notice(Notice(GROUP, "group_recall", None, None, None, 1, {}, "-42", None))
    with pytest.raises(ValueError, match="已撤回"):
        await ctx.recall_message()
    call.assert_not_called()


@pytest.mark.asyncio
async def test_recall_requires_unambiguous_success_and_never_retries(group):
    _, ctx, call = group
    for receipt in (None, [], {}, {"retcode": 0}, {"status": "ok"}, {"status": "failed", "retcode": 0},
                    {"status": "async", "retcode": 0}, {"status": "ok", "retcode": 1},
                    {"status": "ok", "retcode": False}, {"status": "ok", "retcode": 0.0},
                    {"status": "ok", "retcode": "0"}):
        call.reset_mock()
        call.return_value = receipt
        with pytest.raises(RuntimeError, match="OneBot"):
            await ctx.recall_message()
        call.assert_awaited_once()
    call.reset_mock()
    call.side_effect = TimeoutError("no receipt")
    with pytest.raises(RuntimeError, match="OneBot"):
        await ctx.recall_message()
    call.assert_awaited_once()


@pytest.mark.asyncio
async def test_platform_receipt_contents_never_reach_plugin_errors(group):
    _, ctx, call = group
    call.side_effect = PlatformCallError("OneBot HTTP 500: private", submitted=True)
    with pytest.raises(RuntimeError) as error:
        await ctx.recall_message()
    assert "private" not in str(error.value)
    call.side_effect = None
    for receipt in ("private", {"status": "private", "retcode": 10, "data": "private"},
                    {"status": "ok", "retcode": "private"}):
        call.return_value = receipt
        with pytest.raises(RuntimeError) as error:
            await ctx.recall_message()
        assert "private" not in str(error.value)


@pytest.mark.asyncio
async def test_without_image_handlers_mixed_messages_still_skip_text_rules(tmp_path):
    async with PluginTest(package(tmp_path, '["send"]')) as bot:
        assert not await bot.message("/示例", parts=[IMAGE])
        assert await bot.message("/示例")
        await bot.host.stop_plugin("sample")
        with patch.dict(bot.host.plugins, clear=True):
            assert not await bot.message("/示例", parts=[IMAGE])
            assert not await bot.message("", parts=[IMAGE])


@pytest.mark.asyncio
async def test_process_plugin_cannot_request_recall(tmp_path):
    directory = package(tmp_path)
    manifest = directory / "plugin.toml"
    manifest.write_text('isolation = "process"\n' + manifest.read_text(encoding="utf-8"), encoding="utf-8")
    (directory / "__init__.py").write_text('''from len_bot.plugin import Plugin, command
class Sample(Plugin):
    @command("test", "test")
    async def check(self, ctx, args):
        await ctx.recall_message()
''', encoding="utf-8")
    async with PluginTest(directory) as bot:
        with pytest.raises(RuntimeError, match="进程隔离"):
            await bot.message("/test", message_id="42")


HANDLER = '''from len_bot.plugin import Plugin, command, on_message

class Sample(Plugin):
    def message_probe(self, ctx, message):
        message.platform_message_id = "999"
        return message.sender.uid == "onebot:70001"

    @on_message("检查图片")
    async def check(self, ctx):
        await ctx.recall_message()
        return "confirmed"

    @command("wait", "wait")
    async def wait(self, ctx, args):
        await ctx.wait_message()
'''


@pytest.mark.asyncio
async def test_image_dispatch_keeps_the_original_target_and_waiter_priority(tmp_path):
    directory = package(tmp_path, '["moderate", "history"]')
    (directory / "__init__.py").write_text(HANDLER, encoding="utf-8")
    async with PluginTest(directory, scenes=[GROUP, "onebot:private:70001"]) as bot:
        runtime = bot.host.runtime
        runtime.platform_call = AsyncMock(return_value={"status": "ok", "retcode": 0})
        runtime.runners[GROUP] = SimpleNamespace(state=SimpleNamespace(closed=False, paused=False))
        bot.host.config.delivery = "live"
        assert not await bot.message("ordinary")
        assert not await bot.message("", parts=[IMAGE], scene="onebot:private:70001")
        assert not await bot.message("", parts=[IMAGE], sender="onebot:70002")
        assert not await bot.message("", parts=[IMAGE], sender="onebot:90001")
        assert await bot.message("/wait")
        assert await bot.message("", parts=[IMAGE])
        runtime.platform_call.assert_not_called()
        assert await bot.message("", parts=[IMAGE], message_id="-2147483648")
        runtime.platform_call.assert_awaited_once_with("delete_msg", {"message_id": -2147483648}, scene=GROUP)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["def other", "async def message_probe"])
async def test_image_probe_must_exist_and_be_synchronous(tmp_path, replacement):
    directory = package(tmp_path)
    (directory / "__init__.py").write_text(HANDLER.replace("def message_probe", replacement), encoding="utf-8")
    with pytest.raises(RuntimeError, match="message_probe"):
        async with PluginTest(directory):
            pytest.fail("invalid probe loaded")


@pytest.mark.asyncio
async def test_invalid_probe_cannot_claim_an_image(tmp_path):
    directory = package(tmp_path)
    (directory / "__init__.py").write_text(HANDLER.replace('return message.sender.uid == "onebot:70001"',
                                                         'return "false"'), encoding="utf-8")
    async with PluginTest(directory) as bot:
        assert not await bot.message("", parts=[IMAGE])
        assert "message_probe" in bot.state()["plugins"][0]["errors"][-1]["where"]
