"""Plugin authoring interface (version 1).

A plugin package defines exactly one ``Plugin`` subclass and marks its entry
points with the decorators below. The host loads it, gives it a ``PluginContext``
and calls the marked methods at the plugin's own error boundary.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Literal, Protocol

from pydantic import JsonValue

# Public message types for plugin authors; explicit re-exports.
from .next.platform.messages import ChatMessage as ChatMessage, Notice as Notice, Segment as Segment, Sender as Sender
from .next.platform.messages import render_body


INTERFACE = 1
MARK = "__lenbot_plugin__"


def command(name: str, description: str, *, allow_mentions: bool = False):
    """Exact command ``/name``; optional body mentions remain in ``ctx.message``."""
    if not re.fullmatch(r"[^\s/]{1,32}", name):
        raise ValueError(f"命令名必须是 1–32 个非空白字符且不含 /：{name!r}")
    return _mark(("command", name, description, allow_mentions))


def fullmatch(text: str, description: str):
    """Plain-text exact match after outer whitespace; handler ``(self, ctx)``."""
    if not text or text.strip() != text:
        raise ValueError("全文匹配须为非空且不带首尾空白的文本")
    return _mark(("fullmatch", text, description))


def regex(pattern: str, description: str, *, priority: int = 0):
    """Full regex match; handler ``(self, ctx, match: re.Match[str])``."""
    return _mark(("regex", re.compile(pattern), description, priority))


def on_message(description: str):
    """Claim OneBot group messages containing images when synchronous message_probe(self, ctx, message) returns True.

    One inline handler per plugin, called with (self, ctx: Invocation).
    """
    if not description.strip():
        raise ValueError("on_message 需要非空说明")
    return _mark(("message", description.strip()))


def on_notice(notice: str):
    """OneBot ``notice_type`` or ``notice_type.sub_type``; handler ``(self, ctx, notice: Notice)``."""
    if not re.fullmatch(r"[a-z_]+(\.[a-z_]+)?", notice):
        raise ValueError(f"通知类型必须是 notice_type 或 notice_type.sub_type：{notice!r}")
    return _mark(("notice", notice))


def tool(name: str, description: str, *, summary: str | None = None, needs_source: bool = False):
    """Low-frequency tool with explicit discovery text and optional real message source.

    The host owns ``source_message_id`` when needs_source is set; do not declare
    it in the handler. Return str or a JSON value.
    """
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
        raise ValueError(f"工具名只能使用字母、数字、下划线和连字符，最长 64：{name!r}")
    return _mark(("tool", name, description, summary, needs_source))


def background(every: str):
    """Periodic task ``(self, ctx: PluginContext)``; ``every`` is like ``30s``, ``5m`` or ``1h``."""
    match = re.fullmatch(r"([1-9][0-9]*)(s|m|h)", every)
    if match is None:
        raise ValueError(f"后台间隔必须写成正整数加 s/m/h：{every!r}")
    seconds = int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
    if seconds < 10:
        raise ValueError("后台间隔不能少于 10 秒")
    return _mark(("background", seconds))


def memory_tool(description: str):
    """The chat ``memory`` tool for scenes whose ``memory_plugin`` names this plugin.

    Handler ``(self, ctx: Invocation, ...)`` with typed named arguments, as for ``tool``; it replaces
    the native memory tool there, and ``ctx.memory`` and task workers in those scenes call it too.
    At most one per plugin; in-process plugins only.
    """
    return _mark(("memory_tool", description))


def recall():
    """Automatic recall for scenes whose ``memory_plugin`` names this plugin.

    Handler ``(self, request: RecallRequest) -> Sequence[RecallBlock]``, in the order to show; the host
    keeps the blocks within ``request.budget_chars``. At most one per plugin.
    """
    return _mark(("recall",))


def compact():
    """Compaction for scenes whose ``recap_plugin`` names this plugin.

    Handler ``(self, request: CompactRequest) -> str``: the recap that replaces the current one and
    the entries in ``request.source``. The host checks it against ``request.budget_tokens`` and
    adopts it. At most one per plugin.
    """
    return _mark(("compact",))


def message_text(message: ChatMessage, *, names: Mapping[str, str] | None = None) -> str:
    """The words of one message as the chat context shows them, without the quoted reply.

    Media and mentions become placeholders such as ``[图片1]``, ``[语音1]`` and
    ``[提及 onebot:70001]``; ``names`` maps accounts to display names for mentions.
    """
    return render_body(message.segments, names=names)


def _mark(value: tuple):
    def decorate(function: Callable) -> Callable:
        if hasattr(function, MARK):
            raise ValueError(f"{function.__name__} 只能标记为一种插件入口")
        setattr(function, MARK, value)
        return function
    return decorate


@dataclass(frozen=True)
class Sent:
    """Actual outcome of a plugin send; ``simulated`` never reached the platform."""
    status: Literal["sent", "failed", "unconfirmed", "simulated", "partial"]
    report: str
    message_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Text:
    text: str


@dataclass(frozen=True)
class Image:
    data: bytes = field(repr=False)
    description: str


@dataclass(frozen=True)
class Audio:
    data: bytes = field(repr=False)
    description: str

    def __post_init__(self) -> None:
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("插件语音须提供非空内容说明")


@dataclass(frozen=True)
class Mention:
    user: str


Content = Text | Image | Audio | Mention
GenerationRole = Literal["mind", "learner"]


@dataclass(frozen=True)
class RecallRequest:
    """One turn's automatic recall, taken once before the turn's first model request.

    ``messages`` are the latest messages the bot has read or delivered, oldest first; undelivered
    bot messages are left out. ``recap`` is the scene's current compaction recap and ``tasks`` one
    line per unfinished work task.
    """
    scene: str
    persona: str
    turn_id: str
    observed_at: float
    messages: tuple[ChatMessage, ...]
    recap: str | None
    tasks: tuple[str, ...]
    budget_chars: int


@dataclass(frozen=True)
class CompactRequest:
    """One compaction: ``source`` is the current recap and the oldest complete conversation entries, as text.

    The returned recap must fit ``budget_tokens`` by the host's estimate of about three UTF-8 bytes
    per token.
    """
    scene: str
    persona: str
    turn_id: str
    source: str
    budget_tokens: int


@dataclass(frozen=True)
class RecallBlock:
    """One piece of recalled material; ``title`` names its source in the panel and the prompt."""
    title: str
    text: str




class HostPort(Protocol):
    @property
    def bot_id(self) -> str: ...
    def bot_for(self, scene: str) -> str: ...
    def scene_timezone(self, scene: str) -> str: ...
    def scene_closed(self, scene: str) -> bool: ...
    def now(self) -> float: ...
    async def fetch_image(self, plugin: str, url: str, timeout_seconds: float) -> bytes: ...
    async def fetch_media(self, plugin: str, scene: str, segment: Segment, max_bytes: int) -> bytes: ...
    async def send_text(self, plugin: str, scene: str, text: str, reply_to: str | None) -> Sent: ...
    async def send_parts(self, plugin: str, scene: str, parts: Sequence[Content], reply_to: str | None) -> Sent: ...
    async def recall_message(self, plugin: str, scene: str, message_id: str) -> None: ...
    def emit_event(self, plugin: str, scene: str, text: str) -> None: ...
    def quiet(self, plugin: str, scene: str, seconds: float | None, direct: Literal["allow", "defer"]) -> None: ...
    def recent_messages(self, plugin: str, scene: str, limit: int) -> list[ChatMessage]: ...
    def messages_between(self, plugin: str, scene: str, after: float, before: float,
                         offset: int, limit: int) -> list[ChatMessage]: ...
    async def get_kv(self, plugin: str, key: str, default: JsonValue) -> JsonValue: ...
    async def set_kv(self, plugin: str, key: str, value: JsonValue) -> None: ...
    async def delete_kv(self, plugin: str, key: str) -> bool: ...
    async def update_config(self, plugin: str, changes: dict) -> dict: ...
    async def memory(self, plugin: str, scene: str, arguments: dict) -> str: ...
    async def native_memory(self, plugin: str, scene: str, arguments: dict) -> str: ...
    async def report_memory_progress(self, plugin: str, scene: str, message_id: str) -> None: ...
    async def generate(self, plugin: str, scene: str, prompt: str, role: GenerationRole,
                       system: str | None) -> str: ...
    async def delegate(self, plugin: str, scene: str, requester: str, goal: str, deliverable: str,
                       context: str, materials: Sequence[str]) -> dict: ...
    async def wait_message(self, plugin: str, scene: str, sender: str | None,
                           timeout_seconds: float) -> ChatMessage | None: ...
    def cron(self, plugin: str, name: str, scene: str, expression: str, timezone: str,
             handler: Callable[[Invocation], Awaitable[None]]) -> asyncio.Task: ...
    def start_task(self, plugin: str, name: str, coroutine: Coroutine) -> asyncio.Task: ...
    def report_error(self, plugin: str, where: str, error: Exception) -> str: ...
    def require_owner(self, scene: str, requester_id: str) -> None: ...
    def redact(self, plugin: str, text: str) -> str: ...


@dataclass(frozen=True)
class PluginContext:
    """Host capabilities granted to one loaded plugin."""
    name: str
    config: Mapping[str, object]
    data_dir: Path
    enabled_scenes: tuple[str, ...]
    host: HostPort = field(repr=False)

    @property
    def scenes(self) -> tuple[str, ...]:
        """Scenes that enable this plugin and are open; a scene closed in the panel is left out.

        Switching only a scene's chat off keeps it here: that stops waking the model, not plugins.
        """
        return tuple(scene for scene in self.enabled_scenes if not self.host.scene_closed(scene))

    @property
    def bot_id(self) -> str:
        """The root bot account; ``bot_for(scene)`` is the account that speaks in a scene."""
        return self.host.bot_id

    def bot_for(self, scene: str) -> str:
        """The bot account of the scene's platform, such as ``telegram:7001`` in a Telegram group."""
        return self.host.bot_for(self._scene(scene))

    @staticmethod
    def platform(scene: str) -> str:
        """The chat platform of a scene: ``onebot``, ``telegram`` or ``feishu``."""
        return scene.split(":", 1)[0]

    async def fetch_media(self, scene: str, segment: Segment, *, max_bytes: int = 20_000_000) -> bytes:
        """The file of an image, audio, file or video segment of a message in ``scene``.

        Platform references (Telegram ``file_id``, Feishu ``image_key``) download through the platform;
        a segment with a ``url`` is read under the host's public network checks. Longer files raise.
        """
        if not 1 <= max_bytes <= 100_000_000:
            raise ValueError("max_bytes 必须在 1 到 100000000 之间")
        return await self.host.fetch_media(self.name, self._scene(scene), segment, max_bytes)

    @property
    def log(self) -> logging.Logger:
        """This plugin's logger; records join the host log with the plugin name and the current turn or task."""
        return logging.getLogger(f'len_bot.plugins.{self.name}')

    def start_task(self, name: str, coroutine: Coroutine) -> asyncio.Task:
        return self.host.start_task(self.name, name, coroutine)

    def cron(self, name: str, expression: str, handler: Callable[[Invocation], Awaitable[None]], *,
             scene: str, timezone: str) -> asyncio.Task:
        """Register a five-field cron at start; no missed-run replay after restart."""
        return self.host.cron(self.name, name, self._scene(scene), expression, timezone, handler)

    async def generate(self, scene: str, prompt: str, *, role: GenerationRole = "mind",
                       system: str | None = None) -> str:
        """One explicit model call, without tools, chat wake or automatic sending."""
        return await self.host.generate(self.name, self._scene(scene), prompt, role, system)

    async def fetch_image(self, url: str, *, timeout_seconds: float = 15) -> bytes:
        """Fetch and verify original public image bytes under host network and size limits."""
        return await self.host.fetch_image(self.name, url, timeout_seconds)

    def report_error(self, where: str, error: Exception) -> str:
        return self.host.report_error(self.name, where, error)

    def require_owner(self, scene: str, requester_id: str) -> None:
        self.host.require_owner(self._scene(scene), requester_id)

    async def update_config(self, changes: Mapping[str, object]) -> Mapping[str, object]:
        """Save changed fields of this plugin's settings to the root file; needs the ``configure`` permission.

        The host validates the result against the manifest's ``[config]`` and keeps the other fields. The new
        values apply at once: ``config`` returns them and the panel shows them. A plugin that read settings in
        ``start()`` uses the returned values for what it keeps running.
        """
        values = await self.host.update_config(self.name, dict(changes))
        if isinstance(self.config, dict) and self.config is not values:
            self.config.clear()
            self.config.update(values)
        return self.config

    def redact(self, text: str) -> str:
        return self.host.redact(self.name, text)

    def _scene(self, scene: str) -> str:
        if scene not in self.enabled_scenes:
            raise PermissionError(f"插件 {self.name} 未在场景 {scene} 启用")
        return scene

    def timezone(self, scene: str) -> str:
        return self.host.scene_timezone(self._scene(scene))

    def now(self) -> float:
        return self.host.now()

    async def send(self, scene: str, text: str, *, reply_to: str | None = None) -> Sent:
        if not text.strip():
            raise ValueError("插件发送的文字不能为空")
        return await self.host.send_text(self.name, self._scene(scene), text, reply_to)

    async def send_parts(self, scene: str, parts: Sequence[Content], *, reply_to: str | None = None) -> Sent:
        return await self.host.send_parts(self.name, self._scene(scene), parts, reply_to)

    async def send_image(self, scene: str, data: bytes, description: str, *, reply_to: str | None = None) -> Sent:
        return await self.send_parts(scene, [Image(data, description)], reply_to=reply_to)

    async def send_audio(self, scene: str, data: bytes, description: str) -> Sent:
        """Send a standalone voice message; voice messages carry no quote."""
        return await self.send_parts(scene, [Audio(data, description)])

    async def emit_event(self, scene: str, text: str) -> None:
        if not text.strip():
            raise ValueError("场景事件文字不能为空")
        self.host.emit_event(self.name, self._scene(scene), text)

    async def quiet(self, scene: str, seconds: float | None, *, direct: Literal["allow", "defer"] = "allow") -> None:
        """Keep the bot from joining in on its own in ``scene`` for ``seconds``; needs the ``quiet`` permission.

        Calling again renews it, and None lifts it. ``direct`` decides whether @, replies and private
        messages are still answered meanwhile. A longer quiet set by the owner stays, and lifting clears
        only the quiet this plugin set.
        """
        if seconds is not None and not 0 < seconds <= 86400:
            raise ValueError("seconds 必须大于 0 且不超过 86400")
        if direct not in ("allow", "defer"):
            raise ValueError("direct 必须是 allow 或 defer")
        self.host.quiet(self.name, self._scene(scene), seconds, direct)

    def recent_messages(self, scene: str, limit: int = 20) -> list[ChatMessage]:
        if not 1 <= limit <= 100:
            raise ValueError("limit 必须在 1 到 100 之间")
        return self.host.recent_messages(self.name, self._scene(scene), limit)

    def messages_between(self, scene: str, after: float, before: float, *, offset: int = 0,
                         limit: int = 200) -> list[ChatMessage]:
        """Stored messages with after <= time < before, oldest first; page with offset."""
        if not 1 <= limit <= 500:
            raise ValueError("limit 必须在 1 到 500 之间")
        if offset < 0 or after >= before:
            raise ValueError("需要 offset >= 0 且 after < before")
        return self.host.messages_between(self.name, self._scene(scene), after, before, offset, limit)

    async def get_kv(self, key: str, default: JsonValue = None) -> JsonValue:
        """Read plugin-local business state, never runtime configuration."""
        return await self.host.get_kv(self.name, key, default)

    async def set_kv(self, key: str, value: JsonValue) -> None:
        await self.host.set_kv(self.name, key, value)

    async def delete_kv(self, key: str) -> bool:
        return await self.host.delete_kv(self.name, key)

    async def memory(self, scene: str, arguments: dict) -> str:
        """Call the scene's memory tool: the native one, or its ``memory_plugin``'s; public content remains read-only."""
        return await self.host.memory(self.name, self._scene(scene), arguments)

    async def native_memory(self, scene: str, arguments: dict) -> str:
        """Read the scene's native memory files whichever memory is in use: browse, read, search or history."""
        return await self.host.native_memory(self.name, self._scene(scene), arguments)

    async def report_memory_progress(self, scene: str, message_id: str) -> None:
        """As the scene's ``memory_plugin``: messages through ``message_id`` are processed.

        Retention then may remove those originals once they expire; before the first report the
        plugin does not hold any back. The position never moves back.
        """
        await self.host.report_memory_progress(self.name, self._scene(scene), message_id)


@dataclass(frozen=True)
class Invocation:
    """One command, notice or tool call in a scene where the plugin is enabled."""
    plugin: PluginContext
    scene: str
    message: ChatMessage | None = None

    @property
    def config(self) -> Mapping[str, object]:
        return self.plugin.config

    @property
    def data_dir(self) -> Path:
        return self.plugin.data_dir

    @property
    def bot_id(self) -> str:
        """The bot account that speaks in this scene."""
        return self.plugin.bot_for(self.scene)

    @property
    def platform(self) -> str:
        """This scene's chat platform: ``onebot``, ``telegram`` or ``feishu``."""
        return self.plugin.platform(self.scene)

    async def fetch_media(self, segment: Segment, *, max_bytes: int = 20_000_000) -> bytes:
        return await self.plugin.fetch_media(self.scene, segment, max_bytes=max_bytes)

    def timezone(self) -> str:
        return self.plugin.timezone(self.scene)

    def now(self) -> float:
        return self.plugin.now()

    async def get_kv(self, key: str, default: JsonValue = None) -> JsonValue:
        self.plugin._scene(self.scene)
        return await self.plugin.get_kv(key, default)

    async def set_kv(self, key: str, value: JsonValue) -> None:
        self.plugin._scene(self.scene)
        await self.plugin.set_kv(key, value)

    async def delete_kv(self, key: str) -> bool:
        self.plugin._scene(self.scene)
        return await self.plugin.delete_kv(key)

    async def update_config(self, changes: Mapping[str, object]) -> Mapping[str, object]:
        """``PluginContext.update_config``; call ``require_owner()`` first when only the owner may change it."""
        self.plugin._scene(self.scene)
        return await self.plugin.update_config(changes)

    async def reply(self, text: str) -> Sent:
        """Send in this scene; a command reply quotes the command message."""
        reply_to = None if self.message is None else self.message.platform_message_id
        return await self.plugin.send(self.scene, text, reply_to=reply_to)

    async def recall_message(self, message_id: str | None = None) -> None:
        """Recall a received message in this OneBot group, by default the triggering message.

        Inline only. Requires explicit ``moderate`` permission. Returns only on OneBot confirmation.
        """
        if message_id is None:
            if self.message is None or self.message.platform_message_id is None:
                raise ValueError("撤回需要触发消息或明确的平台消息 ID")
            if self.message.scene != self.scene:
                raise PermissionError("触发消息不属于当前群")
            message_id = self.message.platform_message_id
        await self.plugin.host.recall_message(self.plugin.name, self.plugin._scene(self.scene), message_id)

    async def generate(self, prompt: str, *, role: GenerationRole = "mind", system: str | None = None) -> str:
        return await self.plugin.generate(self.scene, prompt, role=role, system=system)

    def require_owner(self) -> None:
        """Check the actual source sender, never a model-supplied account ID."""
        if self.message is None or self.message.is_self:
            raise PermissionError("此操作需要真实请求消息")
        self.plugin.require_owner(self.scene, self.message.sender.uid)

    async def fetch_image(self, url: str, *, timeout_seconds: float = 15) -> bytes:
        return await self.plugin.fetch_image(url, timeout_seconds=timeout_seconds)

    async def delegate(self, goal: str, deliverable: str, *, context: str = "",
                       materials: Sequence[str] = ()) -> dict:
        """Queue work for this invocation's actual sender; no synthetic background requester."""
        if self.message is None or self.message.is_self:
            raise ValueError("插件委派需要真实触发消息，请求人取这条消息的发送者")
        return await self.plugin.host.delegate(self.plugin.name, self.scene, self.message.sender.uid,
                                               goal, deliverable, context, materials)

    async def reply_parts(self, parts: Sequence[Content]) -> Sent:
        reply_to = None if self.message is None else self.message.platform_message_id
        return await self.plugin.send_parts(self.scene, parts, reply_to=reply_to)

    async def reply_image(self, data: bytes, description: str) -> Sent:
        return await self.reply_parts([Image(data, description)])

    async def reply_audio(self, data: bytes, description: str) -> Sent:
        """Send a standalone voice message in this invocation's scene."""
        return await self.reply_parts([Audio(data, description)])

    async def emit_event(self, text: str) -> None:
        await self.plugin.emit_event(self.scene, text)

    def recent_messages(self, limit: int = 20) -> list[ChatMessage]:
        return self.plugin.recent_messages(self.scene, limit)

    def messages_between(self, after: float, before: float, *, offset: int = 0, limit: int = 200) -> list[ChatMessage]:
        return self.plugin.messages_between(self.scene, after, before, offset=offset, limit=limit)

    async def memory(self, arguments: dict) -> str:
        return await self.plugin.memory(self.scene, arguments)

    async def wait_message(self, *, timeout_seconds: float = 60, sender: str | None = "same") -> ChatMessage | None:
        """Wait for the next message in this scene; ``None`` when ``timeout_seconds`` pass first.

        ``sender`` is ``"same"`` for this invocation's sender, an account such as ``onebot:70001``, or
        ``None`` for anyone. The message goes to the plugin instead of waking the chat, as a command
        does. One wait per scene and sender at a time.
        """
        if sender == "same":
            if self.message is None or self.message.is_self:
                raise ValueError("sender=\"same\" 需要真实触发消息；没有触发消息时写明账号或 None")
            sender = self.message.sender.uid
        if not 0 < timeout_seconds <= 600:
            raise ValueError("timeout_seconds 必须大于 0 且不超过 600")
        return await self.plugin.host.wait_message(self.plugin.name, self.plugin._scene(self.scene),
                                                   sender, timeout_seconds)


class Plugin:
    """Base class; subclasses mark entry points with the decorators above."""

    def __init__(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    def unavailable_tools(self, scene: str) -> Mapping[str, str]:
        """Tool names and configuration reasons; excludes these tools from discovery."""
        return {}

    async def migrate_data(self, from_version: int) -> None:
        """Bring ``ctx.data_dir`` and KV from ``from_version`` to the manifest's ``data_version``.

        Called before ``start`` only when the manifest's ``data_version`` is higher than the
        version the existing data was written with. The host copies the data directory first
        and puts it back if this raises; raising leaves the plugin failed, not half-migrated.
        """
        raise NotImplementedError(f'插件 {self.ctx.name} 提高了 data_version，但没有实现从 {from_version} 迁移的 migrate_data')

    async def start(self) -> None:
        """Called once after the platform connection is ready."""

    async def stop(self) -> None:
        """Called once at host shutdown after background tasks are cancelled."""


Handler = Callable[..., Awaitable[object]]
