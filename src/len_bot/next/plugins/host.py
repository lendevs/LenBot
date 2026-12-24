"""Load configured plugin packages and run them at the plugin error boundary (M14)."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
import importlib.util
import inspect
import logging
from pathlib import Path
import re
import shutil
from string import Template
import sys
import time
from typing import TYPE_CHECKING, Literal, get_type_hints
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError, create_model

from ..config import HostConfig
from ..tools.external_tools import ExternalTool
from ..platform.adapter import PlatformCallError
from ..platform.identity import MENTION_ALL
from ..platform.messages import ChatMessage, Segment
from ..media.images import image_url, platform_reference
from ...plugin import (MARK, Audio, Content, GenerationRole, Image, Mention, Text,
                     CompactRequest, Invocation, Notice, Plugin, PluginContext, RecallBlock, RecallRequest, Sent)
from .kv import PluginKV
from .data import prepare_data
from ..models.client import ChatModel, ModelReply
from ..models.request import request_model
from ..chat.schedule_time import Cron, next_cron, parse_cron
from ..chat.request_source import SOURCE_DESCRIPTION, source_message
from ..chat.recap import estimate_content
from ..runtime.logs import SECRETS, error_text, log_context, log_event, recorded_errors
from ..tools.skills import Skill, load_plugin_skills
from .process import describe, proxy_class
from .manifest import PERMISSION_TITLES, Manifest, discover, read_manifest, redact_values, secret_values
from ..storage.store import encode
from ...image_assets import MAX_IMAGE_BYTES, inspect_image
from ..tools.http_read import fetch_public
from .store import PluginStore
from ..prompt_files import read_prompt

if TYPE_CHECKING:
    from ..runtime.network import NetworkRuntime


logger = logging.getLogger(__name__)
STRICT = ConfigDict(extra="forbid", strict=True)
ERROR_LIMIT = 20
# A plugin's own start() or stop() that never returns would hold the host start (and with it every
# scene) or the shutdown. Data migration before start() has no limit: it may legitimately be long.
PLUGIN_START_SECONDS = 60.0
PLUGIN_STOP_SECONDS = 30.0
# Recall runs before the turn's first model request, so it is part of the wait for the first reply.
RECALL_SECONDS = 10.0
# Compaction runs while a request waits for room; a plugin may write the recap with its own model call.
COMPACT_SECONDS = 120.0
# What ``ctx.native_memory`` may do: the native files stay as they are while a plugin is the memory.
NATIVE_READS = ("browse", "read", "search", "history")
JSON_RESULT = TypeAdapter(JsonValue, config=ConfigDict(strict=True, allow_inf_nan=False))


async def _limited(call: Coroutine, seconds: float, what: str) -> None:
    limit = asyncio.timeout(seconds)
    try:
        async with limit:
            await call
    except TimeoutError as error:
        if not limit.expired():
            raise
        raise TimeoutError(f"插件 {what} 超过 {seconds:g} 秒未返回，已取消") from error


@dataclass
class Background:
    method: str
    seconds: int
    last_started: float | None = None
    last_finished: float | None = None
    last_error: str | None = None
    task: asyncio.Task | None = field(default=None, repr=False)


@dataclass
class CronJob:
    name: str
    scene: str
    cron: Cron
    timezone: str
    next_run: float
    last_started: float | None = None
    last_finished: float | None = None
    last_error: str | None = None


@dataclass(frozen=True)
class ToolEntry:
    description: str
    summary: str | None
    model: type[BaseModel]
    method: str
    needs_source: bool


@dataclass
class Loaded:
    name: str
    directory: Path | None
    manifest: Manifest | None
    scenes: tuple[str, ...]
    values: dict[str, object] = field(default_factory=dict)
    status: Literal["loaded", "running", "failed", "stopped"] = "failed"
    error: str | None = None
    instance: Plugin | None = None
    context: PluginContext | None = None
    commands: dict[str, tuple[str, str]] = field(default_factory=dict)     # name -> (description, method)
    mention_commands: set[str] = field(default_factory=set)
    fullmatches: dict[str, tuple[str, str]] = field(default_factory=dict)
    patterns: list[Pattern] = field(default_factory=list)
    disabled_commands: dict[str, str] = field(default_factory=dict)        # name -> description
    disabled_fullmatches: dict[str, str] = field(default_factory=dict)     # text -> description
    disabled_patterns: list[Pattern] = field(default_factory=list)
    disabled_rules: tuple[str, ...] = ()
    notices: dict[str, str] = field(default_factory=dict)                   # type -> method
    message_hook: tuple[str, str] | None = None                            # description, method
    tools: dict[str, ToolEntry] = field(default_factory=dict)
    unavailable_tools: dict[str, str] = field(default_factory=dict)
    recall: str | None = None                                               # method
    compact: str | None = None                                              # method
    memory_tool: ToolEntry | None = None
    backgrounds: list[Background] = field(default_factory=list)
    crons: dict[tuple[str, str], CronJob] = field(default_factory=dict)
    instructions: str | None = None
    skills: tuple[Skill, ...] = ()
    errors: deque = field(default_factory=lambda: deque(maxlen=ERROR_LIMIT))
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    stop_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    config_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(frozen=True)
class Pattern:
    expression: re.Pattern[str]
    description: str
    method: str
    priority: int


MEDIA_SEGMENTS = frozenset({"image", "audio", "file", "video"})


def platform_parts(scene: str, parts: Sequence[Content]) -> tuple[list[Content], str | None]:
    """Check mentions against the scene's platform; drop a mention of everyone where the platform has none."""
    platform = scene.split(":", 1)[0]
    kept: list[Content] = []
    omitted = None
    for part in parts:
        if isinstance(part, Mention):
            if part.user == "all" and platform not in MENTION_ALL:
                omitted = f"{platform} 没有全员提醒，已省略提及全体成员"
                continue
            if part.user != "all" and not part.user.startswith(platform + ":"):
                raise ValueError(f"插件 Mention 的账号 {part.user} 不属于场景 {scene} 的平台 {platform}")
        kept.append(part)
    if not kept:
        raise ValueError(f"{platform} 没有全员提醒，这条消息只有提及全体成员，没有可发送的内容")
    return kept, omitted


@dataclass(frozen=True)
class Waiter:
    record: Loaded
    future: asyncio.Future
    task: asyncio.Task | None


@dataclass(frozen=True)
class Matched:
    record: Loaded
    label: str
    method: str
    arguments: tuple = ()
    waiter: Waiter | None = None


def _arguments(tool: str, function: Callable, *, needs_source: bool) -> type[BaseModel]:
    hints = get_type_hints(function, include_extras=True)
    fields = {}
    for parameter in list(inspect.signature(function).parameters.values())[2:]:
        if parameter.kind not in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY):
            raise ValueError(f"工具 {tool} 的参数 {parameter.name} 必须是普通命名参数")
        if parameter.name not in hints:
            raise ValueError(f"工具 {tool} 的参数 {parameter.name} 缺少类型标注")
        default = ... if parameter.default is parameter.empty else parameter.default
        fields[parameter.name] = (hints[parameter.name], default)
    if needs_source:
        if "source_message_id" in fields:
            raise ValueError(f"工具 {tool} 的 source_message_id 由宿主提供，不能声明在处理函数中")
        fields["source_message_id"] = (str, Field(min_length=1, description=SOURCE_DESCRIPTION))
    return create_model(f"PluginTool_{tool}", __config__=STRICT, **fields)


class PluginHost:
    """Loaded plugins of one multi-scene host; ``bind`` attaches the running scenes."""

    def __init__(self, config: HostConfig, *, core_tools: set[str], now: Callable[[], float] = time.time):
        self.config = config
        self.core_tools = core_tools
        self.started = False
        self.now = now
        self.runtime: NetworkRuntime | None = None
        self.on_update: Callable[[], None] | None = None
        settings = config.plugins
        self.plugins: dict[str, Loaded] = {}
        self.available: dict[str, list[dict]] = {}
        self.discovery_errors: list[str] = []
        self.commands: dict[str, str] = {}
        self.fullmatches: dict[str, str] = {}
        self.patterns: dict[str, str] = {}
        self.tool_owner: dict[str, str] = {}
        self.tasks: dict[asyncio.Task, str] = {}
        # (scene, sender or None for anyone) -> the plugin waiting for that next message.
        self.waiters: dict[tuple[str, str | None], Waiter] = {}
        self.closing = False
        found, self.discovery_errors = discover([] if settings is None else settings.paths)
        for name, directories in found.items():
            entries = []
            for directory in directories:
                try:
                    entries.append({"directory": str(directory), "manifest": read_manifest(directory), "error": None})
                except (OSError, ValueError) as error:
                    entries.append({"directory": str(directory), "manifest": None,
                                    "error": f"{type(error).__name__}: {error}"})
            self.available[name] = entries
        if settings is None:
            return
        previous = recorded_errors(config.logging.directory, 'plugin_error', 'plugin', limit=ERROR_LIMIT)
        for name, values in settings.configured.items():
            scenes = tuple(scene for scene, item in config.scenes.items() if name in item.plugins)
            record = Loaded(name, None, None, scenes, values=values,
                            disabled_rules=tuple(settings.disabled_rules.get(name, [])))
            record.errors.extend(previous.get(name, []))
            self.plugins[name] = record
            if name in settings.disabled:
                record.status = "stopped"
                continue
            try:
                self._load(record, found.get(name, []), values, settings.data_directory / name, core_tools,
                           settings.disabled_rules.get(name, []))
            except Exception as error:
                record.status, record.error = "failed", self.redact(name, f"{type(error).__name__}: {error}")
                self._remove_entries(record)
                logger.error("插件 %s 加载失败：%s", name, record.error)

    def _load(self, record: Loaded, directories: list[Path], values: dict, data_dir: Path,
              core_tools: set[str], disabled_rules: list[str] = (), described: list[dict] | None = None) -> None:
        if len(directories) != 1:
            raise ValueError("未在 plugins.paths 中找到" if not directories else
                             "多个目录提供同名插件：" + "、".join(map(str, directories)))
        record.directory = directory = directories[0]
        for cache in directory.rglob('__pycache__'):
            shutil.rmtree(cache)
        record.manifest = manifest = read_manifest(directory)
        SECRETS.add(secret_values(manifest, values))
        if unsupported := manifest.unsupported_scenes(record.scenes):
            raise ValueError(f"插件只支持 {'、'.join(manifest.chat_platforms)} 平台，不能在 {'、'.join(unsupported)} 启用")
        if manifest.model is not None:
            instructions = (directory / manifest.model.instructions).resolve()
            if not instructions.is_relative_to(directory.resolve()):
                raise ValueError("model.instructions 必须位于插件目录内")
            record.instructions = instructions.read_text(encoding="utf-8").strip()
        record.skills = load_plugin_skills(directory / "skills", record.name)
        try:
            parsed = manifest.values_model(self.config.scenes).model_validate(values)
        except ValidationError as error:
            raise ValueError(f"plugins.{record.name} 配置不合法：{error}") from error
        if manifest.isolation == "process":
            cls = proxy_class(directory, record.name, described)
        else:
            cls = self._import(directory, record.name)
        record.disabled_rules = tuple(disabled_rules)
        disabled_set = set(disabled_rules)
        matched_rules: set[str] = set()
        for attribute in dir(cls):
            mark = getattr(getattr(cls, attribute), MARK, None)
            if mark is None:
                continue
            if not inspect.iscoroutinefunction(getattr(cls, attribute)):
                raise ValueError(f"{attribute} 必须是 async 函数")
            rule_keys = (("/" + mark[1],) if mark[0] == "command"
                         else (f"fullmatch:{mark[1]}", mark[1]) if mark[0] == "fullmatch"
                         else (f"regex:{mark[1].pattern}", mark[1].pattern) if mark[0] == "regex"
                         else ())
            matched = [key for key in rule_keys if key in disabled_set]
            if matched:
                matched_rules.update(matched)
                if mark[0] == "command":
                    record.disabled_commands[mark[1]] = mark[2]
                elif mark[0] == "fullmatch":
                    record.disabled_fullmatches[mark[1]] = mark[2]
                elif mark[0] == "regex":
                    record.disabled_patterns.append(Pattern(mark[1], mark[2], attribute, mark[3]))
                continue
            if mark[0] == "command":
                if mark[1] in self.commands or mark[1] in record.commands:
                    raise ValueError(f"命令 /{mark[1]} 已由插件 {self.commands.get(mark[1], record.name)} 注册")
                record.commands[mark[1]] = (mark[2], attribute)
                if mark[3]:
                    record.mention_commands.add(mark[1])
            elif mark[0] == "fullmatch":
                if mark[1] in self.fullmatches or mark[1] in record.fullmatches:
                    raise ValueError(f"全文规则 {mark[1]!r} 已注册")
                record.fullmatches[mark[1]] = (mark[2], attribute)
            elif mark[0] == "regex":
                if mark[1].pattern in self.patterns or any(
                        item.expression.pattern == mark[1].pattern for item in record.patterns):
                    raise ValueError(f"正则规则 {mark[1].pattern!r} 已注册")
                record.patterns.append(Pattern(mark[1], mark[2], attribute, mark[3]))
            elif mark[0] == "message":
                if record.message_hook is not None:
                    raise ValueError("on_message 入口只能有一个")
                probe = getattr(cls, "message_probe", None)
                if not callable(probe) or inspect.iscoroutinefunction(probe):
                    raise ValueError("on_message 需要同步的 message_probe 方法")
                record.message_hook = (mark[1], attribute)
            elif mark[0] == "notice":
                if mark[1] in record.notices:
                    raise ValueError(f"通知 {mark[1]} 在本插件重复登记")
                record.notices[mark[1]] = attribute
            elif mark[0] == "recall":
                if record.recall is not None:
                    raise ValueError(f"recall 入口只能有一个，已有 {record.recall}")
                record.recall = attribute
            elif mark[0] == "memory_tool":
                if record.memory_tool is not None:
                    raise ValueError(f"memory_tool 入口只能有一个，已有 {record.memory_tool.method}")
                record.memory_tool = ToolEntry(mark[1], None, _arguments("memory", getattr(cls, attribute),
                                                                         needs_source=False), attribute, False)
            elif mark[0] == "compact":
                if record.compact is not None:
                    raise ValueError(f"compact 入口只能有一个，已有 {record.compact}")
                record.compact = attribute
            elif mark[0] == "tool":
                if mark[1] in core_tools or mark[1] in self.tool_owner or mark[1] in record.tools:
                    raise ValueError(f"工具名 {mark[1]} 与核心工具或其他插件工具重复")
                record.tools[mark[1]] = ToolEntry(mark[2], mark[3],
                    _arguments(mark[1], getattr(cls, attribute), needs_source=mark[4]), attribute, mark[4])
            else:
                record.backgrounds.append(Background(attribute, mark[1]))
        unused = disabled_set - matched_rules
        if unused:
            logger.warning("插件 %s 不存在以下规则，plugins.disabled_rules 中的条目未生效：%s",
                           record.name, "、".join(sorted(unused)))
        data_dir.mkdir(parents=True, exist_ok=True)
        record.context = PluginContext(name=record.name, config=parsed.model_dump(), data_dir=data_dir,
                                       enabled_scenes=record.scenes, host=self)
        record.instance = cls(record.context)
        record.status = "loaded"
        self.commands.update(dict.fromkeys(record.commands, record.name))
        self.fullmatches.update(dict.fromkeys(record.fullmatches, record.name))
        self.patterns.update(dict.fromkeys((item.expression.pattern for item in record.patterns), record.name))
        self.tool_owner.update(dict.fromkeys(record.tools, record.name))

    @staticmethod
    def _import(directory: Path, name: str) -> type[Plugin]:
        module_name = f"lenbot_plugin_{name}"
        spec = importlib.util.spec_from_file_location(module_name, directory / "__init__.py",
                                                      submodule_search_locations=[str(directory)])
        if spec is None or spec.loader is None:
            raise ValueError(f"{directory} 缺少可导入的 __init__.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[module_name]
            raise
        classes = [value for value in vars(module).values()
                   if isinstance(value, type) and issubclass(value, Plugin) and value is not Plugin
                   and (value.__module__ == module_name or value.__module__.startswith(module_name + "."))]
        if len(classes) != 1:
            raise ValueError(f"插件模块必须恰好定义一个 Plugin 子类，实际 {len(classes)} 个")
        return classes[0]

    def worker_exited(self, name: str, text: str) -> None:
        """An isolated plugin's process died: fail that plugin only and keep its error."""
        record = self.plugins.get(name)
        if record is None or record.status not in ("loaded", "running"):
            return
        record.status, record.error = "failed", self._record(record, "插件进程", RuntimeError(text))
        # Its background loops would only fail against the dead worker every period until a reload.
        for item in record.backgrounds:
            if item.task is not None:
                item.task.cancel()
        self._notify()

    def _remove_entries(self, record: Loaded) -> None:
        for name in record.commands:
            if self.commands.get(name) == record.name:
                del self.commands[name]
        for text in record.fullmatches:
            if self.fullmatches.get(text) == record.name:
                del self.fullmatches[text]
        for item in record.patterns:
            if self.patterns.get(item.expression.pattern) == record.name:
                del self.patterns[item.expression.pattern]
        for name in record.tools:
            if self.tool_owner.get(name) == record.name:
                del self.tool_owner[name]

    # Host capabilities used through PluginContext.

    @property
    def bot_id(self) -> str:
        return self.config.bot_id

    def start_task(self, plugin: str, name: str, coroutine: Coroutine) -> asyncio.Task:
        if self.closing or self.plugins[plugin].status not in {'loaded','running'}:
            coroutine.close()
            raise RuntimeError("插件未处于可运行状态，不创建后台任务")
        return self._spawn(self.plugins[plugin], name, coroutine)

    def report_error(self, plugin: str, where: str, error: Exception) -> str:
        return self._record(self.plugins[plugin], where, error)

    def require_owner(self, scene: str, requester_id: str) -> None:
        if scene not in self.config.scenes:
            raise PermissionError(f"未配置场景 {scene}")
        if requester_id in self.config.scene_config(scene).permissions.blacklist:
            raise PermissionError(f'账号 {requester_id} 在当前场景黑名单中')
        if requester_id not in self.config.owners:
            raise PermissionError(f"账号 {requester_id} 不具备主人账号权限（按根配置 owners 判断）")

    def redact(self, plugin: str, text: str) -> str:
        record = self.plugins[plugin]
        return redact_values(text, record.manifest, record.values)

    def scene_timezone(self, scene: str) -> str:
        return self.config.scene_timezone(scene)

    def scene_closed(self, scene: str) -> bool:
        """Whether the operator closed this scene in the panel; plugins stay silent there.

        A scene being added from the panel has no runner yet while its chat is built, and is open.
        """
        runner = None if self.runtime is None else self.runtime.runners.get(scene)
        return runner is not None and runner.state.closed

    def scene_paused(self, scene: str) -> bool:
        """Whether chat is paused for this scene (plugins still run, mind does not consume events)."""
        runner = None if self.runtime is None else self.runtime.runners.get(scene)
        return runner is not None and bool(runner.state.paused)

    def _speaking(self, plugin: str, scene: str) -> Loaded:
        record = self._active(plugin, scene)
        if self.scene_closed(scene):
            raise PermissionError(f"场景 {scene} 已关闭，插件 {plugin} 不在该群响应")
        return record

    def _active(self, plugin: str, scene: str | None = None) -> Loaded:
        record = self.plugins[plugin]
        if scene is not None and scene not in record.scenes:
            raise PermissionError(f"插件 {plugin} 未在场景 {scene} 启用")
        if self.closing or record.status not in {"loaded", "running"}:
            raise RuntimeError(f"插件 {plugin} 未处于可运行状态：{record.status}")
        return record

    def _permit(self, record: Loaded, permission: str) -> Loaded:
        """Check the plugin's declared capabilities and legacy defaults."""
        if record.manifest is None or not record.manifest.granted(permission):
            raise PermissionError(f"插件 {record.name} 未在 plugin.toml 的 permissions 中声明 {permission}"
                                  f"（{PERMISSION_TITLES[permission]}）")
        return record

    # KV runs in a worker thread: a lock wait in one plugin's file must not stall the event loop.
    async def get_kv(self, plugin: str, key: str, default: JsonValue) -> JsonValue:
        return await asyncio.to_thread(PluginKV(self._active(plugin).context.data_dir).get, key, default)

    async def set_kv(self, plugin: str, key: str, value: JsonValue) -> None:
        await asyncio.to_thread(PluginKV(self._active(plugin).context.data_dir).set, key, value)

    async def delete_kv(self, plugin: str, key: str) -> bool:
        return await asyncio.to_thread(PluginKV(self._active(plugin).context.data_dir).delete, key)

    async def update_config(self, plugin: str, changes: dict) -> dict:
        """Save changed fields of the plugin's own settings to the root file; they apply without a reload."""
        record = self._permit(self._active(plugin), "configure")
        unknown = sorted(set(changes) - set(record.manifest.config))
        if unknown:
            raise ValueError(f"插件 {plugin} 的配置没有这些字段：{'、'.join(unknown)}")
        writer = getattr(self.runtime, "save_plugin_config", None)
        if writer is None:
            raise RuntimeError("当前宿主没有根配置写入，插件不能修改自己的配置")
        async with record.config_lock:
            try:
                parsed = record.manifest.values_model(self.config.scenes).model_validate({**record.values, **changes})
            except ValidationError as error:
                raise ValueError(f"plugins.{plugin} 配置不合法：{error}") from error
            values = parsed.model_dump(mode="json")
            await writer(plugin, values)
            record.values = values
            SECRETS.add(secret_values(record.manifest, values))
            current = parsed.model_dump()
            record.context.config.clear()
            record.context.config.update(current)
        log_event(logger, "plugin_config_updated", plugin=plugin, fields=sorted(changes))
        self.runtime.refresh_external_tools()
        self._notify()
        return current

    def bot_for(self, scene: str) -> str:
        return self.config.bot_for(scene)

    async def fetch_media(self, plugin: str, scene: str, segment: Segment, max_bytes: int) -> bytes:
        """The file of an image, audio, file or video segment: through the platform, or its public URL."""
        self._permit(self._active(plugin, scene), "history")
        if segment.type not in MEDIA_SEGMENTS:
            raise ValueError(f"只能读取 {'、'.join(sorted(MEDIA_SEGMENTS))} 段的文件，实际为 {segment.type}")
        if platform_reference(segment.data):
            if self.runtime is None:
                raise RuntimeError("插件宿主尚未接入运行中的场景")
            return await self.runtime.fetch_media(scene, segment.data, max_bytes)
        _, _, data = await fetch_public(image_url(segment.data), 60, lambda _type, _prefix: max_bytes,
                                        fake_ip_networks=self.config.network.networks(),
                                        public_dns_url=self.config.network.public_dns_url)
        return data

    async def fetch_image(self, plugin: str, url: str, timeout_seconds: float) -> bytes:
        self._permit(self._active(plugin), "network")
        async with asyncio.timeout(timeout_seconds):
            _, _, data = await fetch_public(url, timeout_seconds, lambda _type, _prefix: MAX_IMAGE_BYTES,
                                           fake_ip_networks=self.config.network.networks(), public_dns_url=self.config.network.public_dns_url)
        await asyncio.to_thread(inspect_image, data)
        return data

    def source_floor(self, scene: str) -> int | None:
        """The scene session's last message seq when its running turn began; None when no turn runs."""
        chat = None if self.runtime is None else self.runtime.chats.get(scene)
        return None if chat is None else chat.toolset.source_floor

    def source_message(self, scene: str, platform_id: str) -> ChatMessage:
        return source_message(self.runtime.store, self.config.scene_config(scene), platform_id,
                              self.source_floor(scene))

    async def send_text(self, plugin: str, scene: str, text: str, reply_to: str | None) -> Sent:
        return await self.send_parts(plugin, scene, [Text(text)], reply_to)

    async def send_parts(self, plugin: str, scene: str, parts: Sequence[Content], reply_to: str | None) -> Sent:
        self._permit(self._speaking(plugin, scene), "send")
        if self.runtime is None:
            raise RuntimeError("插件宿主尚未接入运行中的场景")
        parts, omitted = platform_parts(scene, parts)
        safe_parts = [Text(self.redact(plugin, part.text)) if isinstance(part, Text)
                      else replace(part, description=self.redact(plugin, part.description)) if isinstance(part, (Audio, Image))
                      else part for part in parts]
        sent = await self.runtime.chats[scene].expression.send_plugin_content(plugin, safe_parts, reply_to=reply_to)
        return sent if omitted is None else replace(sent, report=f"{sent.report}；{omitted}")

    async def recall_message(self, plugin: str, scene: str, message_id: str) -> None:
        """OneBot delete_msg carries no group ID. Establish the target from this scene's stored message."""
        self._permit(self._speaking(plugin, scene), "moderate")
        if re.fullmatch(r"onebot:group:[1-9][0-9]*", scene) is None or self.config.delivery != "live":
            raise PermissionError("只允许在实际投递的 OneBot 群内撤回消息")
        if (type(message_id) is not str or re.fullmatch(r"-?[1-9][0-9]{0,9}", message_id) is None
                or not -(1 << 31) <= int(message_id) < (1 << 31)):
            raise ValueError("OneBot 消息 ID 必须是非零有符号 32 位整数的十进制字符串")
        if self.runtime is None or scene not in self.runtime.runners:
            raise RuntimeError("插件宿主尚未接入运行中的场景")
        target = self.runtime.store.find_message(scene, message_id)
        if (target is None or target.scene != scene or target.platform != "onebot"
                or target.platform_message_id != message_id or target.bot_id != self.bot_for(scene)
                or target.send_status != "received" or target.is_self or target.sender.uid == target.bot_id):
            raise PermissionError("只能撤回当前 Bot 在本群收到的消息")
        if target.recalled:
            raise ValueError("消息已撤回")
        try:
            receipt = await self.runtime.platform_call("delete_msg", {"message_id": int(message_id)}, scene=scene)
        except (PlatformCallError, TimeoutError):
            # Transport errors may include a raw HTTP response.
            raise RuntimeError("OneBot 撤回请求未获确认") from None
        if (not isinstance(receipt, dict) or receipt.get("status") != "ok"
                or type(receipt.get("retcode")) is not int or receipt["retcode"] != 0):
            raise RuntimeError("OneBot 未确认撤回消息")

    def emit_event(self, plugin: str, scene: str, text: str) -> None:
        self._permit(self._speaking(plugin, scene), "events")
        if self.runtime is None:
            raise RuntimeError("插件宿主尚未接入运行中的场景")
        now = datetime.fromtimestamp(self.now(), ZoneInfo(self.scene_timezone(scene)))
        content = Template(read_prompt("next_plugin_event.md")).substitute(
            plugin=plugin, time=now.isoformat(timespec="seconds"), text=self.redact(plugin, text.strip())).strip()
        delivered = self.scene_paused(scene)
        PluginStore(self.runtime.store).add_plugin_event(scene, plugin, "event", content, delivered=delivered)
        if not delivered:
            self.runtime.runners[scene].changed.set()
        self._notify()

    def quiet(self, plugin: str, scene: str, seconds: float | None, direct: Literal["allow", "defer"]) -> None:
        self._permit(self._active(plugin, scene), "quiet")
        if self.runtime is None:
            raise RuntimeError("插件宿主尚未接入运行中的场景")
        self.runtime.runners[scene].hold_quiet(f"plugin:{plugin}", seconds, direct)
        self._notify()

    def recent_messages(self, plugin: str, scene: str, limit: int) -> list[ChatMessage]:
        self._permit(self._active(plugin, scene), "history")
        if self.runtime is None:
            raise RuntimeError("插件宿主尚未接入运行中的场景")
        return self.runtime.store.recent(scene, limit)

    def messages_between(self, plugin: str, scene: str, after: float, before: float,
                         offset: int, limit: int) -> list[ChatMessage]:
        self._permit(self._active(plugin, scene), "history")
        if self.runtime is None:
            raise RuntimeError("插件宿主尚未接入运行中的场景")
        store = self.runtime.store
        with store.db.reading():
            return [message for _, message in store.search_messages(
                scene, query=None, who=None, after=after, before=before, snapshot=store.max_message_seq(scene),
                offset=offset, limit=limit)]

    async def memory(self, plugin: str, scene: str, arguments: dict) -> str:
        self._permit(self._active(plugin, scene), "memory")
        if self.runtime is None:
            raise RuntimeError("插件宿主尚未接入运行中的场景")
        chat = self.runtime.chats[scene]
        if "memory" not in chat.toolset.allowed_tool_names:
            raise PermissionError(f"场景 {scene} 当前加载角色未允许 memory，或场景没有记忆")
        return await chat.toolset.run_memory(arguments)

    async def native_memory(self, plugin: str, scene: str, arguments: dict) -> str:
        self._permit(self._active(plugin, scene), "memory")
        if self.runtime is None:
            raise RuntimeError("插件宿主尚未接入运行中的场景")
        chat = self.runtime.chats[scene]
        if chat.memory is None:
            raise ValueError(f"场景 {scene} 未配置原生记忆")
        if arguments.get("action") not in NATIVE_READS:
            raise PermissionError(f"原生记忆只读，允许的 action：{'、'.join(NATIVE_READS)}")
        return await chat.memory.execute(scene, arguments)

    def memory_definition(self, plugin: str) -> dict | None:
        """The ``memory`` tool from ``plugin``'s ``@memory_tool`` while the plugin is loaded, else None."""
        record = self.plugins.get(plugin)
        if record is None or record.memory_tool is None or record.status not in {"loaded", "running"}:
            return None
        return self._external_tool(record, "memory", record.memory_tool).definition

    async def run_memory_tool(self, plugin: str, scene: str, arguments: dict) -> str:
        """One ``memory`` call in a scene whose memory is ``plugin``, with the checks of a plugin tool."""
        record = self._active(plugin, scene)
        if record.memory_tool is None:
            raise ValueError(f"插件 {plugin} 没有 @memory_tool 入口")
        return await self._tool_call(record, "memory", record.memory_tool)(scene, arguments)

    async def report_memory_progress(self, plugin: str, scene: str, message_id: str) -> None:
        self._active(plugin, scene)
        if self.config.scenes[scene].memory_plugin != plugin:
            raise PermissionError(f"插件 {plugin} 不是场景 {scene} 的记忆实现，不能报告处理位置")
        if self.runtime is None:
            raise RuntimeError("插件宿主尚未接入运行中的场景")
        await self.runtime.store.call(PluginStore(self.runtime.store).report_memory_progress, scene, plugin, message_id)

    async def generate(self, plugin: str, scene: str, prompt: str, role: GenerationRole,
                       system: str | None) -> str:
        self._permit(self._active(plugin, scene), "generate")
        messages = ([] if system is None else [{"role": "system", "content": system}])
        messages.append({"role": "user", "content": prompt})

        def text_reply(reply: ModelReply) -> None:
            if reply.tool_calls or not reply.text.strip():
                raise ValueError(f"插件单次生成未返回完整文字：{encode(reply.message)}")

        async with ChatModel(self.config.model_settings(role)) as model:
            reply = await request_model(
                self.config, self.runtime.store, model, messages, [], scene=scene, role=role,
                plugin=plugin, slots=self.runtime.slots, validate=text_reply, notify=self._notify)
        return reply.text

    async def wait_message(self, plugin: str, scene: str, sender: str | None, timeout_seconds: float, *,
                           task: asyncio.Task | None = None) -> ChatMessage | None:
        """``task`` is the handler task the wait suspends when it is not the current one (process isolation)."""
        record = self._permit(self._active(plugin, scene), "history")
        if sender is not None:
            HostConfig.valid_bot_id(sender)
        key = (scene, sender)
        current = self.waiters.get(key)
        if current is not None and self._waiting(current):
            raise RuntimeError(f"插件 {current.record.name} 已在等场景 {scene} 中"
                               f"{'任何人' if sender is None else ' ' + sender + ' '}的下一条消息")
        waiter = Waiter(record, asyncio.get_running_loop().create_future(), task or asyncio.current_task())
        self.waiters[key] = waiter
        try:
            return await asyncio.wait_for(waiter.future, timeout_seconds)
        except TimeoutError:
            return None
        finally:
            if self.waiters.get(key) is waiter:
                del self.waiters[key]

    def _waiting(self, waiter: Waiter) -> bool:
        """A wait still served: its plugin instance is the running one and nobody answered yet."""
        return (not waiter.future.done() and self.plugins.get(waiter.record.name) is waiter.record
                and waiter.record.status == "running")

    async def delegate(self, plugin: str, scene: str, requester: str, goal: str, deliverable: str,
                       context: str, materials: Sequence[str]) -> dict:
        self._permit(self._active(plugin, scene), "delegate")
        if self.runtime.tasks is None:
            raise ValueError("当前宿主未启用独立工作任务")
        from ..work.tools import DelegateArguments
        arguments = DelegateArguments(goal=goal, deliverable=deliverable, requester=requester,
                                      context=context, materials=list(materials))
        return await self.runtime.tasks.delegate(scene, **arguments.model_dump(exclude={'resources'}), resources=arguments.resources)

    def cron(self, plugin: str, name: str, scene: str, expression: str, timezone: str,
             handler: Callable[[Invocation], Awaitable[None]]) -> asyncio.Task:
        record = self._permit(self._active(plugin, scene), "schedule")
        key = (scene, name)
        if key in record.crons:
            raise ValueError(f"插件 {plugin} 在 {scene} 已登记定点任务 {name}")
        cron = parse_cron("cron:" + expression)
        job = CronJob(name, scene, cron, timezone, next_cron(cron, timezone, self.now()))
        record.crons[key] = job
        return self.start_task(plugin, f"定点 {scene}/{name}", self._cron(record, job, handler))

    async def _cron(self, record: Loaded, job: CronJob,
                    handler: Callable[[Invocation], Awaitable[None]]) -> None:
        await record.ready.wait()
        while True:
            await asyncio.sleep(max(0, job.next_run - self.now()))
            if self.scene_closed(job.scene):
                job.next_run = next_cron(job.cron, job.timezone, self.now())
                continue
            job.last_started = self.now()
            try:
                await handler(Invocation(record.context, job.scene))
            except asyncio.CancelledError:
                raise
            except Exception as error:
                job.last_error = self._record(record, f"定点 {job.scene}/{job.name}", error)
            else:
                job.last_error = None
            job.last_finished = self.now()
            job.next_run = next_cron(job.cron, job.timezone, self.now())
            self._notify()

    def skills_for(self, scene: str) -> tuple[Skill, ...]:
        return tuple(skill for record in self.plugins.values()
                     if record.status in {"loaded", "running"} and scene in record.scenes for skill in record.skills)

    # Runtime entry points.

    def bind(self, runtime: NetworkRuntime) -> None:
        self.runtime = runtime

    def _notify(self) -> None:
        if self.on_update is not None:
            self.on_update()

    def _record(self, record: Loaded, where: str, error: BaseException) -> str:
        text = redact_values(error_text(error), record.manifest, record.values)
        where = redact_values(where, record.manifest, record.values)
        record.errors.append({"at": self.now(), "where": where, "error": text})
        with log_context(plugin=record.name):
            log_event(logger, 'plugin_error', f'插件 {record.name} {where} 出错', level=logging.ERROR,
                      error=error, where=where)
        self._notify()
        return text

    async def _guard(self, record: Loaded, where: str, call: Awaitable[object]) -> None:
        with log_context(plugin=record.name):
            try:
                await call
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._record(record, where, error)

    def _spawn(self, record: Loaded, where: str, call: Coroutine) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(self._guard(record, where, call), name=f"{record.name}:{where}")
        self.tasks[task] = record.name
        def finished(task):
            self.tasks.pop(task, None)
            call.close()
        task.add_done_callback(finished)
        return task

    def _unavailable_tools(self, record: Loaded, scene: str, *, record_error: bool = True) -> dict[str, str]:
        if record.instance is None or not record.tools:
            return {}
        try:
            result = record.instance.unavailable_tools(scene)
            if not isinstance(result, Mapping):
                raise TypeError(f"unavailable_tools 须返回映射，实际为 {type(result).__name__}")
            return {str(name): self.redact(record.name, str(reason)) for name, reason in result.items()}
        except Exception as error:
            detail = (self._record(record, '工具可用性检查', error) if record_error
                      else redact_values(error_text(error), record.manifest, record.values))
            return dict.fromkeys(record.tools, f"插件可用性检查失败：{detail}")

    def tools_for(self, scene: str, *, preparing: bool = False) -> list[ExternalTool]:
        tools = []
        for record in self.plugins.values():
            if (record.status != "running" and not (preparing and record.status == "loaded")) or scene not in record.scenes:
                continue
            unavailable = self._unavailable_tools(record, scene)
            for name, entry in record.tools.items():
                if name not in unavailable:
                    tools.append(self._external_tool(record, name, entry))
        return tools

    def _external_tool(self, record: Loaded, name: str, entry: ToolEntry) -> ExternalTool:
        return ExternalTool(name=name, description=entry.description, summary=entry.summary,
                            instructions=record.instructions, parameters=entry.model.model_json_schema(),
                            source=f"插件 {record.name}", call=self._tool_call(record, name, entry))

    def tool_previews(self, scene: str) -> list[dict]:
        """All configured plugin tools, including reasons they cannot be discovered."""
        previews = []
        for record in self.plugins.values():
            unavailable = self._unavailable_tools(record, scene, record_error=False)
            for name, entry in record.tools.items():
                tool = self._external_tool(record, name, entry)
                reasons = []
                if record.status != "running":
                    reasons.append(f"插件未运行：{record.status}")
                if scene not in record.scenes:
                    reasons.append("插件未在当前群启用")
                if self.scene_closed(scene):
                    reasons.append("当前群已关闭")
                if name in unavailable:
                    reasons.append(unavailable[name])
                previews.append({**tool.discovery, "summary": tool.discovery["description"],
                    "description": tool.description, "parameters": tool.definition["function"]["parameters"],
                    "instructions": tool.instructions, "scenes": list(record.scenes),
                    "needs_source": entry.needs_source, "reasons": reasons})
        return previews

    def _tool_call(self, record: Loaded, name: str, entry: ToolEntry
                   ) -> Callable[[str, dict], Awaitable[str]]:
        async def call(scene: str, arguments: dict) -> str:
            try:
                self._speaking(record.name, scene)
                if record.status != "running":
                    raise RuntimeError(f"插件 {record.name} 未运行：{record.status}；{record.error or '尚未启动或已停止'}")
                unavailable = record.instance.unavailable_tools(scene)
                if name in unavailable:
                    raise ValueError(unavailable[name])
                parsed = entry.model.model_validate(arguments)
                values = {key: getattr(parsed, key) for key in entry.model.model_fields}
                message = self.source_message(scene, values.pop("source_message_id")) if entry.needs_source else None
                with log_context(plugin=record.name):
                    task = asyncio.create_task(getattr(record.instance, entry.method)(
                        Invocation(record.context, scene, message), **values), name=f"{record.name}:tool:{name}")
                self.tasks[task] = record.name
                task.add_done_callback(lambda done: self.tasks.pop(done, None))
                try:
                    result = await task
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    raise RuntimeError(f"插件 {record.name} 已停止或重载，本次工具调用中断") from None
                if not isinstance(result, str):
                    result = encode(JSON_RESULT.validate_python(result))
            except Exception as error:
                safe = self._record(record, f"工具 {name}", error)
                if safe != f"{type(error).__name__}: {error}":
                    raise RuntimeError(safe) from None
                raise
            return redact_values(result, record.manifest, record.values)
        return call

    async def _entry(self, record: Loaded, attribute: str | None, where: str, mark: str, seconds: float,
                     argument: object) -> object:
        """Run one host-awaited entry under a time limit, as a task that stopping the plugin cancels."""
        if record.status != "running":
            raise RuntimeError(f"插件 {record.name} 未运行：{record.status}；{record.error or '尚未启动或已停止'}")
        if attribute is None:
            raise ValueError(f"插件 {record.name} 没有 @{mark} 入口")
        with log_context(plugin=record.name):
            task = asyncio.create_task(getattr(record.instance, attribute)(argument), name=f"{record.name}:{mark}")
        self.tasks[task] = record.name
        task.add_done_callback(lambda done: self.tasks.pop(done, None))
        limit = asyncio.timeout(seconds)
        try:
            async with limit:
                return await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise RuntimeError(f"插件 {record.name} 已停止或重载，本次{where}中断") from None
        except TimeoutError:
            if not limit.expired():
                raise
            raise TimeoutError(f"插件 {record.name} 的{where}超过 {seconds:g} 秒未返回，已取消") from None

    async def recall(self, plugin: str, request: RecallRequest) -> list[dict]:
        """Recall items from the scene's memory plugin in the native item shape, cut to the budget.

        A failure is recorded on the plugin and raised; the turn goes on without recall.
        """
        record = self._active(plugin, request.scene)
        try:
            blocks = await self._entry(record, record.recall, "自动召回", "recall", RECALL_SECONDS, request)
            if not isinstance(blocks, (list, tuple)) or not all(isinstance(block, RecallBlock) for block in blocks):
                raise TypeError("@recall 必须返回 RecallBlock 序列")
        except Exception as error:
            raise RuntimeError(self._record(record, "自动召回", error)) from None
        items, budget = [], request.budget_chars
        for block in blocks:
            text = redact_values(block.text, record.manifest, record.values)
            if budget <= 0:
                break
            if not text.strip():
                continue
            shown = text[:budget]
            items.append({"scope": f"plugin:{plugin}", "path": redact_values(block.title, record.manifest, record.values),
                          "content": shown, "kind": "plugin", "truncated": len(shown) < len(text)})
            budget -= len(shown)
        return items

    async def compact(self, plugin: str, request: CompactRequest) -> str:
        """A recap from the scene's compaction plugin, checked against the budget; failures are recorded and raised."""
        record = self._active(plugin, request.scene)
        try:
            recap = await self._entry(record, record.compact, "压缩", "compact", COMPACT_SECONDS, request)
            if not isinstance(recap, str) or not recap.strip():
                raise TypeError("@compact 必须返回非空文字")
            recap = redact_values(recap.strip(), record.manifest, record.values)
            if estimate_content(recap) > request.budget_tokens:
                raise ValueError(f"回想估算 {estimate_content(recap)} token，超过预算 {request.budget_tokens}")
        except Exception as error:
            raise RuntimeError(self._record(record, "压缩", error)) from None
        return recap

    def match_message(self, message: ChatMessage, other_bots: tuple[str, ...]) -> Matched | None:
        if (self.closing or message.is_self or message.sender.uid in other_bots or self.scene_closed(message.scene)
                or message.sender.uid in self.config.scene_config(message.scene).permissions.blacklist):
            return None
        for key in ((message.scene, message.sender.uid), (message.scene, None)):
            waiter = self.waiters.get(key)
            if waiter is not None and self._waiting(waiter) and message.scene in waiter.record.scenes:
                return Matched(waiter.record, "等待的回复", "", waiter=waiter)
        # Body mentions are accepted only by commands that explicitly opt in.
        pieces = []
        started = mentions = False
        for segment in message.segments:
            if segment.type == "text":
                pieces.append(segment.data["text"])
                started = started or bool(segment.data["text"].strip())
            elif not started and (segment.type == "reply" or
                                  (segment.type == "mention" and str(segment.data["user"]) == message.bot_id)):
                continue
            elif started and segment.type == "mention":
                mentions = True
                pieces.append(" ")
            else:
                if self.plugins and any(part.type == "image" for part in message.segments):
                    return self._match_image(message)
                return None
        text = "".join(pieces).strip()
        eligible = {name: item for name, item in self.plugins.items()
                    if item.status in {"loaded", "running"} and message.scene in item.scenes}
        match = re.fullmatch(r"/(\S+)(?:\s+(.*))?", text, re.DOTALL)
        if match is not None and (record := eligible.get(self.commands.get(match[1]))) is not None:
            if mentions and match[1] not in record.mention_commands:
                return None
            return Matched(record, f"命令 /{match[1]}", record.commands[match[1]][1], ((match[2] or "").strip(),))
        if mentions:
            return None
        if (record := eligible.get(self.fullmatches.get(text))) is not None:
            return Matched(record, f"全文 {text!r}", record.fullmatches[text][1])
        patterns = sorted(((record, item) for record in eligible.values() for item in record.patterns),
                          key=lambda pair: (-pair[1].priority, pair[0].name, pair[1].method))
        for record, item in patterns:
            if (match := item.expression.fullmatch(text)) is not None:
                return Matched(record, f"正则 {item.expression.pattern!r}", item.method, (match,))
        return None

    def _match_image(self, message: ChatMessage) -> Matched | None:
        if (not message.scene.startswith("onebot:group:") or message.platform != "onebot"
                or message.send_status != "received" or message.recalled):
            return None
        for record in self.plugins.values():
            if record.message_hook is None or record.status != "running" or message.scene not in record.scenes:
                continue
            try:
                # Matching precedes storage. A probe must not change the message the host will store.
                claimed = record.instance.message_probe(record.context, deepcopy(message))
                if type(claimed) is not bool:
                    raise TypeError("message_probe 必须返回 bool")
            except Exception as error:
                self._record(record, "message_probe", error)
                continue
            if claimed:
                description, method = record.message_hook
                return Matched(record, description, method)
        return None

    def message_report(self, message: ChatMessage, matched: Matched, result: str) -> str:
        now = datetime.fromtimestamp(self.now(), ZoneInfo(self.scene_timezone(message.scene)))
        return Template(read_prompt("next_plugin_handled.md")).substitute(
            plugin=matched.record.name, time=now.isoformat(timespec="seconds"),
            message_id=message.platform_message_id, sender_id=message.sender.uid,
            rule=self.redact(matched.record.name, matched.label),
            result=self.redact(matched.record.name, result)).strip()

    def dispatch_message(self, message: ChatMessage, matched: Matched) -> None:
        record = matched.record
        if matched.waiter is not None:
            answered = not matched.waiter.future.done()
            if answered:
                matched.waiter.future.set_result(message)
            report = self.message_report(
                message, matched, "已交给插件。" if answered else "插件的等待已结束，未处理这条消息。")
            delivered = self.scene_paused(message.scene)

            async def record_reply() -> None:
                await self.runtime.store.call(
                    PluginStore(self.runtime.store).add_plugin_event,
                    message.scene, record.name, "reply", report, delivered=delivered,
                )
                self._notify()

            self._spawn(record, matched.label, record_reply())
            return

        async def invoke() -> None:
            result = "处理被中断；未确认完成。"
            try:
                await record.ready.wait()
                self._speaking(record.name, message.scene)
                response = await getattr(record.instance, matched.method)(
                    Invocation(record.context, message.scene, message), *matched.arguments)
                if response is not None and not isinstance(response, str):
                    raise TypeError(f"插件消息处理器须返回说明文本或 None，实际 {type(response).__name__}")
                result = "处理结束。" + ("未提供额外结果说明。" if response is None else response)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                result = "处理失败：" + self._record(record, matched.label, error)
            finally:
                report = self.message_report(message, matched, result)
                delivered = self.scene_paused(message.scene)
                await self.runtime.store.call(
                    PluginStore(self.runtime.store).add_plugin_event,
                    message.scene, record.name, "reply", report, delivered=delivered,
                )
                self._notify()

        self._spawn(record, matched.label, invoke())

    def _dispatch(self, record: Loaded, where: str, method: Callable, *arguments: object) -> None:
        async def invoke() -> None:
            await record.ready.wait()
            if record.status != "running":
                raise RuntimeError(f"插件 {record.name} 未运行：{record.status}；{record.error}")
            await method(*arguments)
        self._spawn(record, where, invoke())

    def handle_notice(self, notice: Notice) -> int:
        keys = {notice.notice_type} | ({f"{notice.notice_type}.{notice.sub_type}"} if notice.sub_type else set())
        count = 0
        for record in self.plugins.values():
            if (record.status not in {"loaded", "running"} or notice.scene not in record.scenes
                    or self.scene_closed(notice.scene)):
                continue
            for key in sorted(keys & set(record.notices)):
                method = getattr(record.instance, record.notices[key])
                self._dispatch(record, f"通知 {key}", method, Invocation(record.context, notice.scene), notice)
                count += 1
        return count

    async def _background(self, record: Loaded, item: Background) -> None:
        method = getattr(record.instance, item.method)
        while True:
            item.last_started = self.now()
            try:
                await method(record.context)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                item.last_error = self._record(record, f"后台 {item.method}", error)
            else:
                item.last_error = None
            item.last_finished = self.now()
            self._notify()
            await asyncio.sleep(item.seconds)

    async def start_plugin(self, record: Loaded) -> None:
        async def start() -> None:
            data_dir = record.context.data_dir
            migrated = await prepare_data(record.name, record.manifest.data_version, data_dir,
                                          data_dir.parent / '.backups', record.instance.migrate_data)
            if migrated is not None:
                log_event(logger, 'plugin_data_migrated', **migrated)
            await _limited(record.instance.start(), PLUGIN_START_SECONDS, 'start()')
            if record.status != "loaded":
                return
            record.status = "running"
            record.error = None
            record.ready.set()
            for item in record.backgrounds:
                task = item.task = asyncio.create_task(self._background(record, item),
                                                       name=f"{record.name}:background:{item.method}")
                self.tasks[task] = record.name
                task.add_done_callback(lambda done: self.tasks.pop(done, None))
            self._notify()

        with log_context(plugin=record.name):
            task = asyncio.create_task(start(), name=f"{record.name}:start")
        self.tasks[task] = record.name
        task.add_done_callback(lambda done: self.tasks.pop(done, None))
        try:
            await task
        except asyncio.CancelledError:
            if record.status != "stopped":
                await self.stop_plugin(record.name)
            if asyncio.current_task().cancelling():
                raise
            return
        except Exception as error:
            failure = self._record(record, "启动", error)
            if record.status == "stopped":
                return
            try:
                await self.stop_plugin(record.name)
            except Exception as cleanup:
                self._record(record, "启动失败后清理", cleanup)
            record.status, record.error = "failed", failure
            record.ready.set()

    async def start(self) -> None:
        self.started = True
        for record in tuple(self.plugins.values()):
            if record.status == "loaded":
                await self.start_plugin(record)
        self._notify()

    def _unload_module(self, record: Loaded) -> None:
        prefix = f"lenbot_plugin_{record.name}"
        for name in list(sys.modules):
            if name == prefix or name.startswith(prefix + "."):
                del sys.modules[name]
        importlib.invalidate_caches()

    async def stop_plugin(self, name: str) -> None:
        record = self.plugins[name]
        async with record.stop_lock:
            record.status = "stopped"
            self._remove_entries(record)
            record.ready.set()
            owned = [task for task, owner in self.tasks.items() if owner == name]
            for task in owned:
                task.cancel()
            await asyncio.gather(*owned, return_exceptions=True)
            for task in owned:
                self.tasks.pop(task, None)
            record.crons.clear()
            try:
                if record.instance is not None:
                    await _limited(record.instance.stop(), PLUGIN_STOP_SECONDS, 'stop()')
            except Exception as error:
                record.status, record.error = "failed", self._record(record, "停止", error)
                raise
            finally:
                record.instance = None
                self._unload_module(record)
                self._notify()

    async def reload(self, name: str, saved: HostConfig) -> None:
        if self.closing:
            raise RuntimeError("插件宿主已结束，不能在停止后重载")
        previous_errors: list[dict] = []
        if name in self.plugins:
            await self.stop_plugin(name)
            previous_errors = list(self.plugins[name].errors)
        settings = saved.plugins
        if settings is None or name not in settings.configured:
            self.plugins.pop(name, None)
            self._notify()
            return
        scenes = tuple(scene for scene in self.config.scenes
                       if scene in saved.scenes and name in saved.scenes[scene].plugins)
        record = Loaded(name, None, None, scenes, values=settings.configured[name],
                        disabled_rules=tuple(settings.disabled_rules.get(name, [])))
        self.plugins[name] = record
        if name in settings.disabled:
            record.errors.extend(previous_errors)
            record.status = "stopped"
            self._notify()
            return
        found, self.discovery_errors = discover(settings.paths)
        reserved = set(self.core_tools)
        if self.runtime is not None and self.runtime.mcp is not None:
            reserved.update(tool.name for scene in self.config.scenes
                            for tool in self.runtime.mcp.tools_for(scene))
        try:
            directories = found.get(name, [])
            described = None
            if len(directories) == 1 and read_manifest(directories[0]).isolation == "process":
                # Importing in a fresh interpreter takes up to DESCRIBE_SECONDS; other scenes keep running.
                described = await asyncio.to_thread(describe, directories[0], name)
            self._load(record, directories, record.values, settings.data_directory / name, reserved,
                       settings.disabled_rules.get(name, []), described)
            if self.started or (self.runtime is not None and self.runtime.accepting):
                await self.start_plugin(record)
            if record.status == "failed" and previous_errors:
                new_errors = list(record.errors)
                record.errors.clear()
                record.errors.extend(previous_errors)
                record.errors.extend(new_errors)
        except Exception as error:
            record.errors.extend(previous_errors)
            record.status, record.error = "failed", self._record(record, "加载", error)
            self._remove_entries(record)
            self._unload_module(record)
        self._notify()

    async def close(self) -> None:
        self.closing = True
        results = await asyncio.gather(*(self.stop_plugin(name) for name in self.plugins), return_exceptions=True)
        self._notify()
        errors = [result for result in results if isinstance(result, Exception)]
        if errors:
            raise ExceptionGroup("插件停止失败", errors)

    def health(self, record: Loaded) -> dict:
        """A summary the panel can colour without reading the error list.

        failed and stopped follow the status; a running plugin is degraded while a background
        loop or cron job is failing or it recorded an error within the last hour."""
        now = self.now()
        recent = [item for item in record.errors if now - item["at"] < 3600]
        failing = ([f"后台 {item.method}" for item in record.backgrounds if item.last_error is not None]
                   + [f"定点 {job.scene}/{job.name}" for job in record.crons.values() if job.last_error is not None])
        if record.status in ("failed", "stopped"):
            level = record.status
        elif record.status == "loaded":
            level = "starting"
        else:
            level = "degraded" if failing or recent else "ok"
        return {"level": level, "errors_last_hour": len(recent), "failing": failing,
                "last_error_at": record.errors[-1]["at"] if record.errors else None}

    def _state_unavailable_tools(self, record: Loaded) -> dict[str, str]:
        reasons = dict(record.unavailable_tools)
        if record.status == "running" and record.instance is not None and record.tools and record.scenes:
            per_scene = [self._unavailable_tools(record, scene, record_error=False) for scene in record.scenes]
            for name in record.tools:
                if name not in reasons and all(name in item for item in per_scene):
                    reasons[name] = per_scene[0][name]
        return reasons

    def state(self) -> dict:
        plugins = []
        for record in self.plugins.values():
            plugins.append({
                "name": record.name, "status": record.status, "error": record.error,
                "title": None if record.manifest is None else record.manifest.title,
                "health": self.health(record),
                "directory": None if record.directory is None else str(record.directory),
                "version": record.manifest.version if record.status == "running" else None,
                "description": None if record.manifest is None else record.manifest.description,
                "isolation": None if record.manifest is None else record.manifest.isolation,
                "chat_platforms": None if record.manifest is None else record.manifest.chat_platforms,
                # None: the manifest does not declare permissions.
                "permissions": (None if record.manifest is None or record.manifest.permissions is None else
                                [{"name": name, "title": PERMISSION_TITLES[name]}
                                 for name in record.manifest.permissions]),
                "scenes": list(record.scenes),
                "commands": ([{"name": name, "description": description, "disabled": False}
                              for name, (description, _) in record.commands.items()]
                             + [{"name": name, "description": description, "disabled": True}
                                for name, description in record.disabled_commands.items()]),
                "rules": ([{"kind": "fullmatch", "pattern": text, "description": description, "disabled": False}
                           for text, (description, _) in record.fullmatches.items()]
                          + [{"kind": "fullmatch", "pattern": text, "description": description, "disabled": True}
                             for text, description in record.disabled_fullmatches.items()]
                          + [{"kind": "regex", "pattern": item.expression.pattern,
                              "description": item.description, "priority": item.priority, "disabled": False}
                             for item in record.patterns]
                          + [{"kind": "regex", "pattern": item.expression.pattern,
                              "description": item.description, "priority": item.priority, "disabled": True}
                             for item in record.disabled_patterns]),
                "disabled_rules": list(record.disabled_rules),
                "notices": sorted(record.notices),
                "tools": [{"name": name, "description": entry.description,
                           "summary": entry.description if entry.summary is None else entry.summary,
                           "parameters": entry.model.model_json_schema(), "needs_source": entry.needs_source}
                          for name, entry in record.tools.items()],
                "unavailable_tools": self._state_unavailable_tools(record),
                "instructions": record.instructions,
                # Memory entries a group may choose this plugin for: recall, memory_tool, compact.
                "memory_entries": [name for name, present in (("recall", record.recall is not None),
                                                              ("memory_tool", record.memory_tool is not None),
                                                              ("compact", record.compact is not None)) if present],
                "backgrounds": [{"method": item.method, "every_seconds": item.seconds,
                                 "last_started": item.last_started, "last_finished": item.last_finished,
                                 "last_error": item.last_error} for item in record.backgrounds],
                "errors": list(reversed(record.errors)),
                "crons": [{"name": job.name, "scene": job.scene, "expression": job.cron.expression,
                           "timezone": job.timezone, "next_run": job.next_run,
                           "last_started": job.last_started, "last_finished": job.last_finished,
                           "last_error": job.last_error} for job in record.crons.values()],
                "skills": [skill.name for skill in record.skills],
            })
        return {"plugins": plugins, "discovery_errors": self.discovery_errors}
