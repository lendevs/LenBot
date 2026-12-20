"""Public local plugin harness: real lifecycle and KV, captured simulated delivery."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
import asyncio
import shutil
import tempfile
import time
from types import SimpleNamespace
from uuid import uuid4

from .next.config import HostConfig
from .next.platform.identity import validate_scene
from .next.media.images import platform_reference
from .next.platform.messages import ChatMessage, Notice, Sender, Segment
from .plugin import Audio, CompactRequest, Content, Image, RecallRequest, Sent, Text
from .next.plugins.host import PluginHost, platform_parts
from .next.plugins.data import write_version
from .next.plugins.manifest import parse_manifest
from .next.plugins.store import PluginStore
from .next.storage.store import Store


@dataclass(frozen=True)
class Delivery:
    plugin: str
    scene: str
    parts: tuple[Content, ...]
    reply_to: str | None
    status: str = 'simulated'

    @property
    def text(self) -> str:
        return ''.join(item.text for item in self.parts if isinstance(item, Text))


class _LocalHost(PluginHost):
    def __init__(self, config: HostConfig, deliveries: list[Delivery], *, now: Callable[[], float], model_enabled: bool):
        super().__init__(config, core_tools=set(), now=now)
        self.model_enabled = model_enabled
        self.deliveries = deliveries
        # Each ctx.quiet call as (scene, seconds, direct); seconds None lifts.
        self.quiets: list[tuple[str, float | None, str]] = []
        # Media references or URLs -> bytes that fetch_media returns.
        self.media: dict[str, bytes] = {}
        self.messages: list[ChatMessage] = []
        # Per scene: the session position at the start of the simulated turn that tool calls run in.
        self.turn_floors: dict[str, int] = {}
        # Values a plugin saved with update_config, by plugin name; the root file of a real host.
        self.saved_configs: dict[str, dict] = {}
        self.runtime = SimpleNamespace(store=Store(config.database), mcp=None, slots=None, runners={},
            save_plugin_config=self._save_config, refresh_external_tools=lambda: None)

    async def _save_config(self, name: str, values: dict) -> None:
        self.saved_configs[name] = values

    def source_floor(self, scene: str) -> int | None:
        return self.turn_floors.get(scene, 0)

    async def send_parts(self, plugin: str, scene: str, parts: Sequence[Content], reply_to: str | None) -> Sent:
        self._permit(self._speaking(plugin, scene), 'send')
        parts, omitted = platform_parts(scene, parts)
        captured = tuple(Text(self.redact(plugin, item.text)) if isinstance(item, Text) else
                         replace(item, description=self.redact(plugin, item.description))
                         if isinstance(item, (Audio, Image)) else item
                         for item in parts)
        self.deliveries.append(Delivery(plugin, scene, captured, reply_to))
        report = 'Captured locally; no platform message was sent'
        return Sent('simulated', report if omitted is None else f'{report}；{omitted}')

    def recent_messages(self, plugin: str, scene: str, limit: int) -> list[ChatMessage]:
        self._permit(self._active(plugin, scene), 'history')
        return [item for item in self.messages if item.scene == scene][-limit:]

    def messages_between(self, plugin: str, scene: str, after: float, before: float,
                         offset: int, limit: int) -> list[ChatMessage]:
        self._permit(self._active(plugin, scene), 'history')
        selected = sorted((item for item in self.messages if item.scene == scene and after <= item.time < before),
                          key=lambda item: item.time)
        return selected[offset:offset + limit]

    def emit_event(self, plugin: str, scene: str, text: str) -> None:
        self._permit(self._speaking(plugin, scene), 'events')
        PluginStore(self.runtime.store).add_plugin_event(scene, plugin, 'event', self.redact(plugin, text))

    def quiet(self, plugin: str, scene: str, seconds: float | None, direct: str) -> None:
        self._permit(self._active(plugin, scene), 'quiet')
        self.quiets.append((scene, seconds, direct))

    async def fetch_media(self, plugin: str, scene: str, segment: Segment, max_bytes: int) -> bytes:
        self._permit(self._active(plugin, scene), 'history')
        keys = [segment.data.get(key) for key in (('file_id', 'image_key', 'file_key') if platform_reference(segment.data)
                                                   else ('url',))]
        found = next((self.media[key] for key in keys if isinstance(key, str) and key in self.media), None)
        if found is None:
            raise RuntimeError(f'Local plugin testing has no media for {segment.data!r}; register it with add_media')
        if len(found) > max_bytes:
            raise ValueError(f'media exceeds {max_bytes} bytes')
        return found

    async def generate(self, plugin, scene, prompt, role, system):
        self._permit(self._active(plugin, scene), 'generate')
        if not self.model_enabled:
            raise RuntimeError('Local plugin testing does not provide a model; pass explicit models to PluginTest')
        return await super().generate(plugin, scene, prompt, role, system)

    async def memory(self, plugin, scene, arguments):
        self._permit(self._active(plugin, scene), 'memory')
        raise RuntimeError('Local plugin testing does not provide a memory service')

    async def delegate(self, plugin, scene, requester, goal, deliverable, context, materials):
        self._permit(self._active(plugin, scene), 'delegate')
        raise RuntimeError('Local plugin testing does not provide a task worker')


class PluginTest:
    """Use ``async with PluginTest(package, config=..., scenes=...)`` in author tests.

    Copies source to a temporary installation, calls actual start/stop, and uses
    the normal matching, handlers, tools, scene permissions and on-disk KV.
    ``deliveries`` contain simulated sends and ``quiets`` the ``ctx.quiet`` calls. Network calls made directly by the
    plugin still execute; this harness does not sandbox plugin Python code.
    """

    def __init__(self, package: Path, *, config: dict | None = None,
                 scenes: Sequence[str] = ('onebot:group:80001',), owners: Sequence[str] = (),
                 now: Callable[[], float] = time.time, models: dict | None = None,
                 data: Path | None = None, data_version: int | None = None, memory: bool = False,
                 bots: Mapping[str, str] | None = None):
        """``bots`` gives the bot account of other platforms' scenes, such as ``{"telegram": "telegram:7001"}``;
        OneBot scenes use ``onebot:90001``. ``memory`` makes the plugin every scene's ``memory_plugin``. ``data`` is copied in as the plugin's existing data directory; ``data_version`` records the
        version it was written with (data without one counts as 1). A higher manifest ``data_version``
        then runs ``migrate_data`` before ``start``, as on a real upgrade."""
        self.now, self.models = now, models
        self.data, self.data_version, self.memory_scenes = data, data_version, memory
        self.package = Path(package)
        self.manifest = parse_manifest(self.package / 'plugin.toml')
        self.manifest.require_compatible()
        self.values = {} if config is None else config
        self.scenes = tuple(validate_scene(scene) for scene in scenes)
        self.manifest.values_model(self.scenes).model_validate(self.values)
        self.owners = list(owners)
        self.bots = dict(bots or {})
        unknown = set(self.bots) - {'telegram', 'feishu'}
        if unknown:
            raise ValueError(f'bots 只能为 telegram、feishu 给出 Bot 账号：{sorted(unknown)}')
        self.deliveries: list[Delivery] = []
        self.host: _LocalHost | None = None
        # Handler tasks suspended in wait_message; the next message() resumes and settles them.
        self.waiting: set[asyncio.Task] = set()
        self.temporary = None

    async def __aenter__(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='lenbot-plugin-test-')
        root = Path(self.temporary.name).resolve()
        plugins = root / 'plugins'
        shutil.copytree(self.package, plugins / self.manifest.name,
                        ignore=shutil.ignore_patterns('.git', '__pycache__', '.venv'))
        if self.data is not None:
            shutil.copytree(self.data, root / 'plugin-data' / self.manifest.name)
            if self.data_version is not None:
                write_version(root / 'plugin-data' / self.manifest.name, self.data_version)
        config = HostConfig.model_validate({
            'bot_id': 'onebot:90001', 'owners': self.owners, 'mode': 'isolated-multi',
            'timezone': 'Asia/Shanghai', 'database': root / 'messages.db',
            'delivery': 'simulated', 'onebot': None, 'compaction': {'input_tokens': 2000},
            **({} if 'telegram' not in self.bots else {'telegram': {
                'bot_id': self.bots['telegram'], 'bot_token': self.bots['telegram'].split(':', 1)[1] + ':' + 'T' * 35}}),
            **({} if 'feishu' not in self.bots else {'feishu': {
                'bot_id': self.bots['feishu'], 'app_id': 'cli_plugintest', 'app_secret': 'plugin-test-secret'}}),
            'models': self.models if self.models is not None else {'providers': {'local': {'api': 'openai-chat', 'base_url': 'http://127.0.0.1:9/v1',
                                              'api_key': 'synthetic'}},
                       'roles': {'mind': {'provider': 'local', 'model': 'local', 'context_window_tokens': 8192}}},
            'plugins': {'paths': [plugins], 'data_directory': root / 'plugin-data', self.manifest.name: self.values},
            'scenes': {scene: {'persona': root / 'unused-role', 'plugins': [self.manifest.name],
                               **({'memory_plugin': self.manifest.name} if self.memory_scenes else {})}
                       for scene in self.scenes},
        })
        try:
            self.host = _LocalHost(config, self.deliveries, now=self.now, model_enabled=self.models is not None)
            await self.host.start()
            record = self.host.plugins[self.manifest.name]
            if record.status != 'running':
                raise RuntimeError(record.error)
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, *exception):
        try:
            if self.host is not None:
                await self.host.close()
        finally:
            if self.host is not None:
                self.host.runtime.store.db.close()
            self.temporary.cleanup()

    @property
    def saved_config(self) -> dict | None:
        """The settings the plugin last saved with ``update_config``, as the root file would hold them."""
        return self.host.saved_configs.get(self.manifest.name)

    def add_message(self, text: str, *, scene: str = 'onebot:group:80001', sender: str = 'onebot:70001',
                    message_id: str | None = None, timestamp: float | None = None,
                    parts: Sequence[Segment] = (), received: bool = True) -> ChatMessage:
        """Store text followed by optional message parts; return its actual ID for source calls.

        A message belongs to the simulated turn tool calls run in, as one received since the last
        ``new_turn``. ``received=False`` stores it without the session having taken it in, like a
        message that arrived after the turn's batch was formed.
        """
        scene = validate_scene(scene)
        HostConfig.valid_bot_id(sender)
        identifier = uuid4().hex if message_id is None else message_id
        bot = self.host.bot_for(scene)
        segments = [Segment('text', {'text': text}), *parts]
        message = ChatMessage(id=identifier, platform=scene.split(':', 1)[0], bot_id=bot,
                              scene=scene, platform_message_id=identifier, sender=Sender(sender, 'Test user', None, None),
                              time=self.host.now() if timestamp is None else timestamp,
                              segments=segments, reply_to=None,
                              mentions_bot=any(item.type == 'mention' and item.data.get('user') == bot for item in segments),
                              is_self=sender == bot, send_status='received')
        self.host.messages.append(message)
        store = self.host.runtime.store
        seq = store.enqueue(message, {}, message.time)
        if received:
            with store.db:
                store.db.execute(
                    "INSERT INTO mind_sessions(scene,last_message_seq) VALUES (?,?) "
                    "ON CONFLICT(scene) DO UPDATE SET last_message_seq=MAX(last_message_seq,excluded.last_message_seq)",
                    (scene, seq))
        return message

    def add_media(self, reference: str, data: bytes) -> None:
        """What ``fetch_media`` returns for a segment naming ``reference`` (a ``file_id``, ``image_key``, ``file_key`` or ``url``)."""
        self.host.media[reference] = data

    def new_turn(self, scene: str = 'onebot:group:80001') -> None:
        """Start the next simulated turn: earlier messages stop being valid request sources.

        Messages taken in after this call (``add_message``) are the new turn's received messages.
        """
        scene = validate_scene(scene)
        self.host.turn_floors[scene] = self.host.runtime.store.session_through(scene)

    def preview_tools(self, scene: str = 'onebot:group:80001') -> list[dict]:
        """Discovery, full schema, shared instructions and availability in this scene."""
        return self.host.tool_previews(scene)

    async def wait_tasks(self, name_prefix: str) -> None:
        """Wait for work explicitly named by the author (exclude perpetual tasks)."""
        tasks = [task for task in self.host.tasks
                 if task.get_name().startswith(f'{self.manifest.name}:{name_prefix}')]
        record = self.host.plugins[self.manifest.name]
        previous_error = record.errors[-1] if record.errors else None
        await asyncio.gather(*tasks)
        if record.errors and record.errors[-1] is not previous_error:
            raise RuntimeError(record.errors[-1]['error'])

    async def message(self, text: str, *, scene: str = 'onebot:group:80001', sender: str = 'onebot:70001',
                      parts: Sequence[Segment] = (), message_id: str | None = None) -> bool:
        """Return whether a real handler consumed this text and its optional message parts.

        Returns once the handlers this message started or resumed have finished or are waiting in
        ``wait_message``; the next ``message`` call answers such a wait.
        """
        message = self.add_message(text, scene=scene, sender=sender, parts=parts, message_id=message_id)
        matched = self.host.match_message(message, ())
        if matched is None:
            return False
        previous_error = matched.record.errors[-1] if matched.record.errors else None
        tasks_before = set(self.host.tasks)
        self.host.dispatch_message(message, matched)
        await self._settle({task for task in self.host.tasks if task not in tasks_before} | self.waiting)
        if matched.record.errors and matched.record.errors[-1] is not previous_error:
            raise RuntimeError(matched.record.errors[-1]['error'])
        return True

    async def notice(self, notice_type: str, *, sub_type: str | None = None, user: str | None = None,
                     operator: str | None = None, scene: str = 'onebot:group:80001', message_id: str | None = None,
                     duration: int | None = None, raw: dict | None = None) -> int:
        """Deliver one platform notice to ``@on_notice`` handlers; return how many handlers ran."""
        scene = validate_scene(scene)
        for account in (user, operator):
            if account is not None:
                HostConfig.valid_bot_id(account)
        notice = Notice(scene=scene, notice_type=notice_type, sub_type=sub_type, user_id=user, operator_id=operator,
                        time=self.host.now(), raw={} if raw is None else raw, platform_message_id=message_id,
                        duration=duration)
        record = self.host.plugins[self.manifest.name]
        previous_error = record.errors[-1] if record.errors else None
        tasks_before = set(self.host.tasks)
        count = self.host.handle_notice(notice)
        await self._settle({task for task in self.host.tasks if task not in tasks_before})
        if record.errors and record.errors[-1] is not previous_error:
            raise RuntimeError(record.errors[-1]['error'])
        return count

    async def _settle(self, tasks: set[asyncio.Task]) -> None:
        """Wait until each task has finished or is suspended in ``wait_message``."""
        pending = {task for task in tasks if not task.done()}
        while pending:
            waiting = {task for task in pending if task in self._waiting_tasks()}
            if waiting == pending:
                break
            await asyncio.wait(pending - waiting, timeout=0.01, return_when=asyncio.FIRST_COMPLETED)
            pending = {task for task in pending if not task.done()}
        self.waiting = pending
        for task in tasks - pending:
            if not task.cancelled() and task.exception() is not None:
                raise task.exception()

    def _waiting_tasks(self) -> set[asyncio.Task]:
        return {waiter.task for waiter in self.host.waiters.values()
                if waiter.task is not None and not waiter.future.done()}

    async def tool(self, name: str, arguments: dict, *, scene: str = 'onebot:group:80001') -> str:
        """Call the actual registered tool with normal schema and scene checks."""
        tools = {item.name: item for item in self.host.tools_for(scene)}
        return await tools[name].call(scene, arguments)

    async def memory(self, arguments: dict, *, scene: str = 'onebot:group:80001') -> str:
        """Call ``@memory_tool`` with normal schema and scene checks, as the chat memory tool would."""
        return await self.host.run_memory_tool(self.manifest.name, scene, arguments)

    async def recall(self, *, scene: str = 'onebot:group:80001', persona: str = 'test', recap: str | None = None,
                     tasks: Sequence[str] = (), budget_chars: int = 1500) -> list[dict]:
        """Run ``@recall`` on the scene's latest 8 added messages; return the items the chat would receive."""
        messages = tuple(item for item in self.host.messages if item.scene == scene)[-8:]
        return await self.host.recall(self.manifest.name, RecallRequest(
            scene, persona, uuid4().hex, self.host.now(), messages, recap, tuple(tasks), budget_chars))

    async def compact(self, source: str, *, scene: str = 'onebot:group:80001', persona: str = 'test',
                      budget_tokens: int = 4096) -> str:
        """Run ``@compact`` on ``source`` with the host's checks; return the recap the host would adopt."""
        return await self.host.compact(self.manifest.name, CompactRequest(
            scene, persona, uuid4().hex, source, budget_tokens))

    def events(self, scene: str = 'onebot:group:80001') -> list[dict]:
        return PluginStore(self.host.runtime.store).plugin_events(scene)

    @property
    def quiets(self) -> list[tuple[str, float | None, str]]:
        return self.host.quiets

    def state(self) -> dict:
        return self.host.state()
