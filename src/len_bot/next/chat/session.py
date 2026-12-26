"""Persistent scene-serial model loop, composing context, tools and expression."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from dataclasses import dataclass, field
from string import Template
from typing import Literal
from zoneinfo import ZoneInfo

import httpx

from ..media.audio import AudioService
from ..media.audio_store import AudioStore
from .context import ChatContext, style_text, turn_state
from .group_voice import measure_scene
from .expression import ChatExpression, MessageSender
from .tools import MemoryPlugins, SceneTools
from ..config import LabConfig
from .recap import (CompactionPlan, ContextBudgetError, continuation_request, estimate_content,
                    estimate_request, estimate_text_request, plan_compaction, recap_source)
from ..learning.expression_match import select_by_words
from ..learning.expression_selection import ExpressionService
from ..learning.store import DISLIKED_DAYS, LearningStore
from ..tools.external_tools import ExternalTool
from ..tools.skills import Skill
from ..models.limits import LimitReached, ModelBudget, SpeechLimitReached, check_speech

# Turn channels that may use the direct reserve besides direct wakes themselves.
RESERVE_CHANNELS = frozenset({"schedule", "task"})
# Learned expressions shown per turn, picked from a pool so lowered ones can drop out.
EXPRESSIONS_SHOWN = 5
EXPRESSION_POOL = 10
# Calls that speak, wait or close a turn; any other call means the turn looked something up.
QUIET_TOOLS = frozenset({"say", "react", "wait", "end_turn", "attention", "message_reaction"})
FINAL_STEP_TOOLS = frozenset({"say", "react", "message_reaction", "end_turn"})
EXPRESSION_TOOLS = frozenset({"say", "react", "message_reaction"})
PARALLEL_TOOLS = frozenset({"web_search", "web_read", "recall_chat", "look", "knowledge", "member_info", "group_files"})
RECALL_VECTOR_TIMEOUT_SECONDS = 0.75
# Consecutive sends not confirmed as delivered after which the turn ends; rewriting the message again would
# meet the same platform, and an unconfirmed send may already be in the group.
SEND_FAILURE_LIMIT = 2
# Automatic recap backoff after transient provider failures when the uncompacted request still fits the window.
RECAP_COOLDOWN_SECONDS = 300.0
RECAP_MIN_SECONDS = 5.0
MAX_REPLY_RESERVE_SECONDS = 40.0
from ..memory.service import MemoryService, MemorySettings, recall_cues
from ..reference.library import ReferenceLibrary
from ..reference.tool import changes_notice
from ..platform.messages import UploadResult, plain_text
from ..models.client import (ChatModel, MissingAssistantContent, ModelConnectionError, ModelHTTPError, ModelOutputLimitError,
                             ModelProtocolError, ModelReply)
from ..models.request import request_estimate, request_model
from ..models.slots import ModelSlots
from ..persona.profile import Persona, select_style
from ..platform.platform_tools import PlatformCall
from ..media.images import MediaFetch
from ..storage.store import Store, encode
from ..work.service import WorkTasks
from ..work.store import TaskStore
from ...plugin import CompactRequest, RecallRequest
from ..runtime.logs import add_context, log_event
from ..prompt_files import read_prompt
from ...media.images import image_block

logger = logging.getLogger(__name__)


def recall_request(store: Store, config: LabConfig, persona: str, turn_id: str, observed_at: float,
                   budget_chars: int) -> RecallRequest:
    """What the scene's memory plugin receives for one turn, read in one snapshot."""
    scene = config.scene
    messages = tuple(message for message in store.recent_context_messages(scene, limit=8)
                     if message.send_status in {"received", "sent", "simulated"})
    tasks = tuple(f"#{task.id} [{task.status}] {task.goal}" for task in TaskStore(store).list(scene, limit=20))
    return RecallRequest(scene, persona, turn_id, observed_at, messages, store.active_history(scene)[0], tasks,
                         budget_chars)


@dataclass(frozen=True)
class PreparedContext:
    messages: list[dict]
    input_tokens: int
    estimate_method: str
    snapshot_index: int = -1
    history: list[dict] = field(default_factory=list)


def with_images(messages: list[dict], looked: list[tuple[str, bytes]], *, snapshot_index: int = -1) -> list[dict]:
    """Attach the images the mind looked at in this turn to the per-request state message."""
    projected = messages.copy()
    state = projected[snapshot_index]
    if state["role"] != "user":
        raise ValueError("轮次快照必须是 user 消息")
    parts = [{"type": "text", "text": state["content"]}]
    for label, jpeg in looked:
        parts += [{"type": "text", "text": f"<{label}>"}, image_block(jpeg)]
    projected[snapshot_index] = {**state, "content": parts}
    return projected


def model_failure(error: ModelHTTPError | ModelConnectionError | TimeoutError, at: float) -> dict:
    """The kind of provider failure a turn ended on, for the owner's alert: an HTTP status, no connection or a timeout."""
    kind = (f"HTTP {error.status}" if isinstance(error, ModelHTTPError) else
            "请求超时" if isinstance(error, TimeoutError) else "连接失败")
    return {"kind": kind, "at": at, "error": f"{type(error).__name__}: {error}"}


def final_step(messages: list[dict], tools: list[dict], *, snapshot_index: int = -1) -> tuple[list[dict], list[dict]]:
    """Offer expression or silence on the last step of a lookup that has not responded."""
    projected = messages.copy()
    state = projected[snapshot_index]
    if state["role"] != "user":
        raise ValueError("轮次快照必须是 user 消息")
    projected[snapshot_index] = {**state, "content": state["content"] + "\n" + read_prompt("next_last_step.md")}
    return projected, [tool for tool in tools if tool["function"]["name"] in FINAL_STEP_TOOLS]


class Chat:
    def __init__(self, config: LabConfig, persona: Persona, store: Store,
                 mind: ChatModel, *,
                 vision: ChatModel | None = None,
                 memory: MemoryService | None = None,
                 tasks: WorkTasks | None = None,
                 expression_service: ExpressionService | None = None,
                 slots: ModelSlots | None = None,
                 send_message: MessageSender | None = None,
                 upload_file: Callable[[str, str, str], Awaitable[UploadResult]] | None = None,
                 platform_call: PlatformCall | None = None,
                 fetch_media: MediaFetch | None = None,
                 external_tools: list[ExternalTool] = (),
                 audio_service: AudioService | None = None,
                 plugins: MemoryPlugins | None = None,
                 reference: ReferenceLibrary | None = None,
                 on_update: Callable[[], None] | None = None,
                 on_compaction: Callable[[], None] | None = None,
                 on_reply_sample: Callable[[], None] | None = None,
                 now: Callable[[], float] = time.time,
                 on_trace: Callable[[dict], None] | None = None):
        self.config, self.persona, self.store = config, persona, store
        self.now = now
        self.on_trace = on_trace
        self.trace_step: int | None = None
        self.mind, self.vision = mind, vision
        self.audio = audio_service
        self.expression_service = expression_service
        self.expression_ids: list[int] | None = None
        if (config.memory is None) != (memory is None):
            raise ValueError("memory 服务必须与根配置的记忆后端一起提供")
        self.memory = memory
        if (config.memory_plugin is not None or config.recap_plugin is not None) and plugins is None:
            raise ValueError("memory_plugin 和 recap_plugin 需要插件宿主")
        self.plugins = plugins
        if (config.worker is None) != (tasks is None):
            raise ValueError("任务服务必须与根配置的 worker 一起提供")
        self.tasks = tasks
        self.slots = slots
        self.direct_request = False
        self.turn_channel: str | None = None
        # Set when non-direct input joins a turn after it already spoke: that follow-up
        # traffic answers at the normal hourly limit, not from the direct reserve.
        self.reserve_revoked = False
        # Set when a reminder or task result joins a running turn: it may answer from the reserve
        # like one that opened its own turn.
        self.reserve_request = False
        self.turn_expressions = 0
        # Delivered messages since the latest direct input; reactions do not count as an answer.
        self.turn_messages = 0
        # Actual wake channels seen by the current turn, snapshotted per expression.
        self.turn_channels: set[str] = set()
        # The running turn's time limit; stop_turn moves it to now.
        self.turn_deadline: asyncio.Timeout | None = None
        self.turn_stopped = False
        self.on_update = on_update
        self.on_compaction = on_compaction
        # The input estimate at which an automatic recap last ran out of its allowance; until the history
        # has grown by another keep_recent_tokens, turns go on with the existing recap instead of paying
        # for the same failing recap again.
        self.compaction_held_at: int | None = None
        # Cooldown timestamp after a transient provider/network error in automatic recap.
        self._recap_cooldown_until: float = 0.0
        # Live quiet state callback supplied by the scene runner when attached.
        self.quiet_state: Callable[[], dict | None] | None = None
        # Successful mind replies in the running turn, and the provider failure that ended it.
        self.turn_model_replies = 0
        self.turn_model_failure: dict | None = None
        # First unread non-expression tool result seq in the current turn, protected from folding across arriving chat.
        self._unseen_tool_seq: int | None = None
        if config.models.roles.vision is not None and vision is None:
            raise ValueError("vision 客户端必须与根配置的视觉模型绑定一起提供")
        self.skills = () if tasks is None else tasks.skills[config.scene]
        self.context = ChatContext(config, persona, store, platform=send_message is not None, memory=memory)
        self.context.quiet_state = lambda: None if self.quiet_state is None else self.quiet_state()
        self.expression = ChatExpression(
            config, persona, store, context=self.context,
            send_message=send_message,
            on_sent=on_trace,
            notify=self.notify, on_reply_sample=on_reply_sample, now=now,
            exclude_from_memory=None if memory is None else lambda seq: memory.jobs.exclude_records(config.scene, [seq]))
        self.expression.reserve = lambda: self.speech_reserve
        self.toolset = SceneTools(
            config, persona, store, expression=self.expression, request=self.request, vision=vision,
            memory=memory, tasks=tasks, audio=audio_service, upload_file=upload_file,
            platform_call=platform_call, notify=self.notify, now=now, plugins=plugins, reference=reference,
            fetch_media=fetch_media)
        self.set_external_tools(external_tools)

    def bind_delivery(self, send_message: Callable | None, upload_file: Callable | None,
                      platform_call: Callable | None) -> None:
        """Switch between platform and simulated delivery for the next turn; caller owns the scene lock."""
        self.expression.send_message = send_message
        self.toolset.upload_file, self.toolset.platform_call = upload_file, platform_call
        self.context.platform = send_message is not None
        self.set_external_tools(list(self.toolset.external.values()))

    def set_external_tools(self, external_tools: list[ExternalTool]) -> None:
        """Refresh both the available schemas and their system-prompt descriptions."""
        allowed = self.toolset.set_external_tools(external_tools)
        self.context.configure_tools(allowed, [tool.definition for tool in self.toolset.external.values()],
                                     skills=self.skills, external_info=[
                                         {"discovery": tool.discovery, "instructions": tool.instructions}
                                         for tool in self.toolset.external.values()])

    def notify(self) -> None:
        if self.on_update is not None:
            self.on_update()

    def trace(self, type: str, turn_id: str, **fields) -> None:
        if self.on_trace is not None:
            self.on_trace({'type': type, 'turn_id': turn_id, 'step': self.trace_step, **fields})

    def restore(self) -> bool:
        previous = self.store.last_mind_request(self.config.scene)
        resume = self.store.recover(self.config.scene)
        if set(self.store.load_discovered_tools(self.config.scene)) != self.toolset.discovered_tools:
            self.store.save_discovered_tools(self.config.scene, sorted(self.toolset.discovered_tools))
        notices = []
        if previous is not None and previous["messages"][0]["content"] != self.context.system:
            notices.append("本次启动已更新角色、表达模式或工具能力，当前系统设定生效。")
        history = self.store.recent(self.config.scene, 1)
        if history:
            last = datetime.fromtimestamp(history[-1].time, ZoneInfo(self.config.timezone)).isoformat()
            notices.append(f"群会话已恢复，上次保存聊天时间：{last}。离线期间的消息尚未取得。")
        self.context.host_state = "\n".join(notices) or None
        return resume

    async def request(self, turn_id: str, role: Literal["mind", "recap", "vision"],
                      messages: list[dict], tools: list[dict], *,
                      recap_target: CompactionPlan | None = None,
                      expression_ids: list[int] | None = None,
                      input_estimate: tuple[int, str] | None = None,
                      recall_items: list[dict] | None = None, quick: bool = False,
                      history_message_count: int | None = None) -> ModelReply:
        model_role = "mind" if role == "recap" else role
        model = getattr(self, model_role)
        def validate(reply: ModelReply) -> None:
            if role == "vision" and (reply.tool_calls or not reply.text.strip()):
                label = "视觉模型未返回完整描述"
                raise ValueError(f"{label}：{encode(reply.message)}")
            if recap_target is not None:
                if reply.tool_calls or not reply.text.strip():
                    raise ValueError(f"压缩模型未返回完整回想：{encode(reply.message)}")
                content_tokens = estimate_content(reply.text)
                if content_tokens > recap_target.summary_budget_tokens:
                    raise ContextBudgetError(
                        f"新回想正文估算 {content_tokens} token，超过本步回想预算 "
                        f"{recap_target.summary_budget_tokens}")

        for attempt in range(2):
            try:
                reply = await request_model(
                    self.config, self.store, model, messages, tools, scene=self.config.scene, role=role,
                    turn_id=turn_id, slots=self.slots, direct=self.direct_request,
                    output_tokens=self.config.recap_output_tokens if role == "recap" else None,
                    validate=validate, append_to_scene=role == "mind",
                    expression_ids=self.expression_ids if role == "mind" else expression_ids,
                    input_estimate=input_estimate, notify=self.notify, recall_items=recall_items, quick=quick or role == "recap",
                    history_message_count=history_message_count,
                    trace=None if self.on_trace is None else lambda event: self.trace('turn.step', turn_id, **event))
                break
            except MissingAssistantContent:
                if role != "mind" or attempt:
                    raise
                # Re-enter admission and usage accounting without replaying the turn's tools.
                self._check_stopped()
                self.check_limits()
            except (ModelHTTPError, ModelConnectionError, TimeoutError) as error:
                # A TimeoutError raised here is the request's own limit; the turn's deadline cancels from outside.
                if model_role == "mind":
                    self.turn_model_failure = model_failure(error, self.now())
                raise
        if role == "mind":
            self.turn_model_replies += 1
            self._unseen_tool_seq = None
        return reply

    async def compact(self, turn_id: str, plan: CompactionPlan, *, strategy: bool = True,
                      history: list[dict] | None = None, recap_deadline: float | None = None) -> str:
        """Run the selected compaction strategy and commit its completed recap.

        The native recap can continue the settled chat history with the same tools and reuse its
        cached prefix. If that prefix exceeds the context window, use the standalone request."""
        plugin = self.config.recap_plugin if strategy else None
        if plugin is not None:
            recap = await self.plugins.compact(plugin, CompactRequest(
                self.config.scene, self.persona.id, turn_id, plan.request_messages[-1]["content"],
                plan.summary_budget_tokens))
            log_event(logger, 'plugin_compaction', plugin=plugin, compact_through=plan.through)
        else:
            messages, tools = plan.request_messages, []
            used_continuation = False
            window_tokens = self.config.models.roles.mind.context_window_tokens
            if history is not None and plan.kept_first is not None:
                continued = continuation_request(history, plan)
                estimated, _ = await self.store.read(
                    request_estimate, self.config, self.store, self.mind, scene=self.config.scene, role="recap",
                    messages=continued, tools=self.toolset.tools, output_tokens=self.config.recap_output_tokens)
                if estimated <= window_tokens:
                    messages, tools = continued, self.toolset.tools
                    used_continuation = True
            if not used_continuation:
                required = estimate_request(plan.request_messages, [], self.config.recap_output_tokens)
                if required > window_tokens:
                    raise ContextBudgetError(
                        f"待压缩段的回想请求估算 {required} token，超过配置窗口 {window_tokens}，"
                        "请调大窗口或调小回想最大长度")
            # Bound the model work (including slot waits), never cancel a recap commit here.
            async with asyncio.timeout_at(recap_deadline):
                recap = (await self.request(turn_id, "recap", messages, tools, recap_target=plan)).text
        await self.store.call(self.store.commit_recap, self.config.scene, plan.through, recap)
        return recap

    async def upkeep_fork(self) -> tuple[list[dict], list[dict]]:
        """The chat request's system, tools and history without the turn state; caller owns the scene lock.

        Each upkeep pass starts here, and also measures how members of the scene write for later turns.
        """
        self.context.group_voice = await self.store.read(measure_scene, self.store, self.config)
        recap, entries = await self.store.read(self.store.active_history, self.config.scene)
        self.toolset.discovered_tools = set(await self.store.read(self.store.load_discovered_tools, self.config.scene))
        state = await self.store.read(turn_state, self.config, self.store, now=self.now())
        parts = await self.context.project_parts(recap, entries, state, turn_floor_seq=None)
        return [parts.system, *parts.history], self.toolset.tools

    async def compact_now(self) -> dict:
        """One explicit operator-requested compaction; caller owns the scene lock."""
        turn_id = self.store.start_turn(self.config.scene)
        try:
            async with asyncio.timeout(self.config.turn_timeout_seconds):
                recap, entries = self.store.active_history(self.config.scene)
                binding = self.config.models.roles.mind
                state = turn_state(self.config, self.store, now=self.now())
                parts = await self.context.project_parts(recap, entries, state, turn_floor_seq=None)
                projection = parts.messages()
                estimated, method = request_estimate(
                    self.config, self.store, self.mind, scene=self.config.scene, role="mind",
                    messages=projection, tools=self.toolset.tools, output_tokens=0)
                scale = (estimated / estimate_text_request(projection, self.toolset.tools, 0)
                         if method == "usage_assisted" else 1.0)
                plan = plan_compaction(
                    self.context.project_entries(entries), system=parts.system, state=parts.snapshot,
                    tools=self.toolset.core_tools, output_tokens=binding.max_output_tokens,
                    trigger_tokens=self.config.compaction.input_tokens,
                    keep_recent_tokens=self.config.compaction.keep_recent_tokens,
                    summary_output_tokens=self.config.recap_output_tokens,
                    reasoning_reserve_tokens=self.config.recap_reasoning_reserve, recap=recap,
                    summary_template=read_prompt("next_recap.md"),
                    window_tokens=binding.context_window_tokens,
                    source_entries=self.context.conversation_entries(entries), token_scale=scale,
                    allow_oversized_source=self.config.recap_plugin is None,
                    protect_from_seq=self._unseen_tool_seq,
                )
                recap = await self.compact(turn_id, plan, history=[parts.system, *parts.history])
        except BaseException as error:
            self.store.end_turn(turn_id, "error", f"{type(error).__name__}: {error}")
            self.notify()
            raise
        self.compaction_held_at = None
        self._recap_cooldown_until = 0.0
        self.store.end_turn(turn_id, "manual_compaction")
        if self.on_compaction is not None:
            self.on_compaction()
        self.notify()
        return {"turn_id": turn_id, "compact_through": plan.through, "recap": recap}

    async def hand_over(self, previous: str, current: str) -> str:
        """Fold the whole active session into a third-person handover; caller owns the scene lock.

        The next role starts from this recap instead of reading the previous role's lines as its own.
        """
        scene = self.config.scene
        if self.store.db.execute("SELECT 1 FROM turns WHERE scene=? AND ended IS NULL LIMIT 1", (scene,)).fetchone():
            raise ValueError("场景还有未结束或等待恢复的轮次，没有写交接")
        recap, entries = self.store.active_history(scene)
        if recap is None and not entries:
            return "skipped"
        template = Template(read_prompt("next_persona_handover.md")).safe_substitute(previous=previous, current=current)
        binding = self.config.models.roles.mind
        turn_id = self.store.start_turn(scene)
        try:
            async with asyncio.timeout(self.config.turn_timeout_seconds):
                if entries:
                    state = turn_state(self.config, self.store, now=self.now())
                    parts = await self.context.project_parts(recap, entries, state, turn_floor_seq=None)
                    pending_entries = self.context.project_entries(entries)
                    pending_source = self.context.conversation_entries(entries)
                    current_recap = recap
                    final_through = entries[-1][0]
                    # A handover follows its own template for the next role; fold every batch through the
                    # last active entry before committing once so no previous-role lines remain raw.
                    while pending_entries:
                        plan = plan_compaction(
                            pending_entries, system=parts.system, state=parts.snapshot,
                            tools=self.toolset.core_tools, output_tokens=binding.max_output_tokens,
                            trigger_tokens=self.config.compaction.input_tokens, keep_recent_tokens=0,
                            summary_output_tokens=self.config.recap_output_tokens,
                            reasoning_reserve_tokens=self.config.recap_reasoning_reserve, recap=current_recap,
                            summary_template=template, window_tokens=binding.context_window_tokens,
                            source_entries=pending_source, include_latest=True,
                        )
                        current_recap = (await self.request(
                            turn_id, "recap", plan.request_messages, [], recap_target=plan
                        )).text
                        pending_entries = [entry for entry in pending_entries if entry[0] > plan.through]
                        pending_source = [entry for entry in pending_source if entry[0] > plan.through]
                    await self.store.call(self.store.commit_recap, scene, final_through, current_recap)
                else:
                    # Only an earlier recap is active; rewrite it in place.
                    through = self.store.db.execute("SELECT compact_through FROM mind_sessions WHERE scene=?",
                                                    (scene,)).fetchone()[0]
                    budget = self.config.recap_output_tokens - self.config.recap_reasoning_reserve
                    plan = CompactionPlan(through, budget, [
                        {"role": "system", "content": Template(template).substitute(summary_budget_tokens=budget)},
                        {"role": "user", "content": recap_source(recap, [])}])
                    await self.compact(turn_id, plan, strategy=False)
        except BaseException as error:
            self.store.end_turn(turn_id, "error", f"{type(error).__name__}: {error}")
            self.notify()
            raise
        self.store.end_turn(turn_id, "persona_handover")
        if self.on_compaction is not None:
            self.on_compaction()
        self.notify()
        return "done"

    def adopt_persona(self, persona: Persona, skills: tuple[Skill, ...], external_tools: list[ExternalTool]) -> None:
        """Run the next turn as ``persona``; caller owns the scene lock and has updated ``config``.

        A role whose tools cannot be assembled leaves the previous role in place.
        """
        previous = self.persona, self.skills
        self.persona = self.context.persona = self.expression.persona = self.toolset.persona = persona
        self.skills = skills
        try:
            self.set_external_tools(external_tools)
        except Exception:
            self.persona = self.context.persona = self.expression.persona = self.toolset.persona = previous[0]
            self.skills = previous[1]
            self.set_external_tools(external_tools)
            raise

    async def announce_reference(self, now: float) -> None:
        """Tell the conversation which reference files it may have read have changed since."""
        changes = await self.toolset.reference.announce(self.config.scene, self.persona.id)
        if changes:
            moment = datetime.fromtimestamp(now, ZoneInfo(self.config.timezone)).isoformat(timespec="seconds")
            await self.store.call(self.store.append, self.config.scene,
                                  {"role": "user", "content": changes_notice(self.config.scene, changes, moment)})

    async def prepare_context(self, turn_id: str, *, observed_at: float, expression_style: str | None = None,
                              recalled: str | None = None) -> PreparedContext:
        binding = self.config.models.roles.mind
        trigger = self.config.compaction.input_tokens
        token_scale = 1.0
        compacted = False
        await self.announce_reference(observed_at)
        turn_floor_seq = await self.store.read(self.store.turn_floor, turn_id)
        while True:
            await self.store.call(AudioStore(self.store).append_late, self.config.scene)
            recap, entries = await self.store.read(self.store.active_history, self.config.scene)
            # Refresh only between model requests, never midway through a tool group.
            self.toolset.discovered_tools = set(await self.store.read(self.store.load_discovered_tools,
                                                                      self.config.scene))
            state = await self.store.read(turn_state, self.config, self.store, now=observed_at,
                                          expression_style=expression_style, recalled=recalled)
            parts = await self.context.project_parts(
                recap, entries, state, protect_from_seq=self._unseen_tool_seq, turn_floor_seq=turn_floor_seq,
            )
            messages = parts.messages()
            estimated, method = await self.store.read(
                request_estimate, self.config, self.store, self.mind, scene=self.config.scene,
                role='mind', messages=messages, tools=self.toolset.tools, output_tokens=0)
            if method == "usage_assisted":
                token_scale = estimated / estimate_text_request(messages, self.toolset.tools, 0)
            elif compacted:
                estimated = round(estimated * token_scale)
                method = "usage_scaled_after_recap" if token_scale != 1.0 else method
            prepared = PreparedContext(messages, estimated, method,
                                       snapshot_index=parts.snapshot_index, history=parts.history)
            if estimated <= trigger:
                return prepared
            hold = self.compaction_held_at
            fits = estimated + binding.max_output_tokens <= binding.context_window_tokens
            fits_cooldown = estimated + binding.max_output_tokens < binding.context_window_tokens
            if hold is not None and fits and estimated < hold + self.config.compaction.keep_recent_tokens:
                return prepared
            if fits_cooldown and self.store.now() < self._recap_cooldown_until:
                return prepared
            recap_deadline = None
            if fits_cooldown and self.config.recap_plugin is None and self.turn_deadline is not None:
                end = self.turn_deadline.when()
                if end is not None:
                    # Keep time for generation and tools, even on later calls of the same turn.
                    reserve = min(MAX_REPLY_RESERVE_SECONDS, self.config.turn_timeout_seconds / 2)
                    recap_deadline = end - reserve
                    if recap_deadline - asyncio.get_running_loop().time() < RECAP_MIN_SECONDS:
                        return prepared
            scale = token_scale
            try:
                plan = plan_compaction(
                    self.context.project_entries(entries, protect_from_seq=self._unseen_tool_seq),
                    system=parts.system, state=parts.snapshot, tools=self.toolset.core_tools,
                    output_tokens=binding.max_output_tokens, trigger_tokens=trigger,
                    keep_recent_tokens=self.config.compaction.keep_recent_tokens,
                    summary_output_tokens=self.config.recap_output_tokens,
                    reasoning_reserve_tokens=self.config.recap_reasoning_reserve,
                    recap=recap, summary_template=read_prompt("next_recap.md"),
                    window_tokens=binding.context_window_tokens,
                    source_entries=self.context.conversation_entries(entries), token_scale=scale,
                    allow_oversized_source=self.config.recap_plugin is None,
                    protect_from_seq=self._unseen_tool_seq,
                )
                # A cut into current entries needs the standalone request containing the full source.
                history = [parts.system, *parts.history] if turn_floor_seq is None or plan.through <= turn_floor_seq else None
                await self.compact(turn_id, plan, history=history, recap_deadline=recap_deadline)
            except (ModelOutputLimitError, ContextBudgetError) as error:
                # A recap that ran out of its allowance or budget keeps the existing recap and history; the
                # turn goes on uncompacted while the request still fits the window.
                if self.config.recap_plugin is not None or not fits:
                    raise
                self.compaction_held_at = estimated
                log_event(logger, 'compaction_held', level=logging.WARNING, error=error, input_tokens=estimated,
                          trigger_tokens=trigger, window_tokens=binding.context_window_tokens)
                return prepared
            except (ModelHTTPError, ModelConnectionError, TimeoutError, ModelProtocolError, ValueError) as error:
                if (
                    (isinstance(error, (ModelProtocolError, ValueError)) and self.config.recap_plugin is not None)
                    or self.turn_stopped
                    or not fits_cooldown
                ):
                    raise
                self.turn_model_failure = None
                self._recap_cooldown_until = self.store.now() + RECAP_COOLDOWN_SECONDS
                log_event(logger, 'compaction_cooldown', level=logging.WARNING, error=error, input_tokens=estimated,
                          trigger_tokens=trigger, window_tokens=binding.context_window_tokens,
                          cooldown_until=self._recap_cooldown_until)
                return prepared
            self.compaction_held_at = None
            self._recap_cooldown_until = 0.0
            compacted = True
            if self.on_compaction is not None:
                self.on_compaction()

    @property
    def speech_reserve(self) -> bool:
        """Direct wakes (@, replies to the bot, private chat), reminders and task results may
        still speak after the normal hourly limit. Audio transcripts and plugin events follow
        the normal limit like any other wake."""
        if self.reserve_revoked:
            return False
        return self.direct_request or self.reserve_request or self.turn_channel in RESERVE_CHANNELS

    def causal_competition(self, scene: str, read_through: int, semantic_target_id: str | None,
                           semantic_target_uid: str | None, looked_up: bool, total_holds: int,
                           weak_holds: int, *, allow_weak: bool = True) -> Literal["strong", "weak"] | None:
        if total_holds >= 2:
            return None
        excluded = {*self.config.permissions.blacklist, *self.config.attention.other_bot_ids}
        unread = [message for _, message, _ in self.store.messages_since_seq(scene, read_through)
                  if not message.is_self and message.send_status == "received" and message.sender.uid not in excluded]
        if not unread:
            return None
        private = scene.split(":", 2)[1] == "private"
        own_ids = self.store.own_ids(scene)
        weak = False
        for message in unread:
            if (private or message.mentions_bot or message.reply_to in own_ids
                    or (semantic_target_id is not None and message.reply_to == semantic_target_id)):
                return "strong"
            mentions_others = any(segment.type == "mention" and segment.data["user"] not in {
                "all", self.config.bot_id, message.sender.uid,
            } for segment in message.segments)
            if mentions_others:
                continue
            if semantic_target_uid is not None and message.sender.uid == semantic_target_uid:
                quoted = None if message.reply_to is None else self.store.find_message(scene, message.reply_to)
                if message.reply_to is None or (quoted is not None and quoted.sender.uid == semantic_target_uid):
                    return "strong"
            if (looked_up and allow_weak and weak_holds < 1 and message.reply_to is None
                    and (bool(plain_text(message).strip()) or any(segment.type != "text" for segment in message.segments))):
                weak = True
        return "weak" if weak else None

    def followup_arrived(self, talking: set[str]) -> bool:
        """A new message from someone this turn answers, or one that addresses the bot."""
        private = self.config.scene.split(":", 2)[1] == "private"
        return any(not message.is_self and (private or message.mentions_bot or message.sender.uid in talking)
                   for _, message, _ in self.store.pending_messages(self.config.scene))

    def check_limits(self, *, model: bool = False, direct: bool | None = None, max_age: float = 0.0) -> None:
        """``max_age`` lets a polling caller reuse token totals a few seconds old."""
        check_speech(self.store, self.config, direct=self.speech_reserve if direct is None else direct)
        if model and self.slots is not None and self.slots.admit is not None:
            budget = getattr(self.slots.admit, '__self__', None)
            if max_age > 0 and isinstance(budget, ModelBudget):
                budget.check(self.config.scene, max_age=max_age)
            else:
                self.slots.admit(self.config.scene)

    def stop_turn(self) -> None:
        """End the running turn at the step it is in, the way its time limit would; it is recorded as cancelled.

        A cancellation that arrives while the model connection is being opened can be absorbed there,
        so the turn also checks ``turn_stopped`` after each model reply.
        """
        if self.turn_deadline is not None and not self.turn_stopped:
            self.turn_stopped = True
            self.turn_deadline.reschedule(asyncio.get_running_loop().time())

    def _check_stopped(self) -> None:
        if self.turn_stopped:
            raise TimeoutError("turn stopped")

    async def select_learned_expressions(self, turn_id: str, *, direct: bool) -> list[dict]:
        scene = self.config.scene
        vectors = self.expression_service is not None and scene in self.expression_service.scenes
        if not vectors and self.config.learning is None:
            return []
        recent = await self.store.call(self.store.recent_context_messages, scene, limit=8)
        exclude = (self.config.bot_id, *self.config.attention.other_bot_ids)
        others = [message for message in recent if not message.is_self and message.sender.uid not in exclude]
        if vectors:
            query = "\n".join(self.context.render(message) for message in others)
            if query:
                try:
                    async with asyncio.timeout(RECALL_VECTOR_TIMEOUT_SECONDS):
                        return await self.expression_service.select(
                            scene, query, turn_id=turn_id, direct=direct, exclude_uids=exclude, limit=EXPRESSION_POOL,
                        )
                except (TimeoutError, ValueError, ConnectionError, ModelConnectionError, ModelHTTPError,
                        httpx.HTTPError) as error:
                    log_event(logger, 'expression_vector_fallback', level=logging.WARNING, error=error, turn_id=turn_id)
        text_query = "\n".join(self.context.render_text(message) for message in others)
        if not text_query.strip():
            return []
        adopted = await self.store.call(LearningStore(self.store).adopted, scene, exclude_uids=exclude)
        return select_by_words(adopted, text_query, limit=EXPRESSION_POOL)

    async def run_turn(self, *, batch: tuple[int, list[str]] | None,
                       append_new: Callable[[bool, str], Awaitable[bool]],
                       wait_for_messages: Callable[[float], Awaitable[str]],
                       attention_state: dict, followup: Callable[[], bool] | None = None,
                       scheduled: list[tuple[int, str]] | None = None,
                       task_notices: list[tuple[int, str]] | None = None,
                       plugin_events: list[tuple[int, str]] | None = None,
                       direct: bool = False, wake_received_at: float | None = None,
                       channels: set[str] | None = None,
                       proactive: tuple[str, str, float] | None = None, channel: str | None = None,
                       target_uids: Sequence[str] = ()) -> dict:
        self.direct_request = direct
        self.turn_channel = channel
        self.reserve_revoked = False
        self.reserve_request = False
        self.turn_expressions = 0
        self.turn_messages = 0
        self.turn_model_replies = 0
        self.turn_model_failure = None
        self._unseen_tool_seq = None
        observed_at = self.now()
        self.turn_channels = set() if channels is None else set(channels)
        scene = self.config.scene
        talking = set() if batch is None else {
            message.sender.uid for seq, message, _ in self.store.pending_messages(scene)
            if seq <= batch[0] and not message.is_self}
        # Requests may only cite messages the session takes in after this point; read before the batch joins.
        source_floor = self.store.session_through(scene)
        # Synchronous: a cancellation between this write and the try below would leave the turn open.
        turn_id = self.store.start_turn(scene, batch=batch, attention_state=attention_state,
                                       scheduled=scheduled, task_notices=task_notices,
                                       plugin_events=plugin_events,
                                       wake_received_at=wake_received_at, proactive=proactive,
                                       wake_channel=channel or 'resume')
        self.trace_step = None
        self.trace('turn.started', turn_id, channel=channel or 'resume', channels=sorted(self.turn_channels), direct=direct)
        add_context(turn_id=turn_id)
        # The link from waking input to this turn: message seqs, schedules, task notices and plugin events.
        log_event(logger, 'turn_start', channel=channel, channels=sorted(self.turn_channels), direct=direct,
                  batch=None if batch is None else {'through_seq': batch[0], 'entries': len(batch[1])},
                  schedules=[item[0] for item in scheduled or []], task_notices=[item[0] for item in task_notices or []],
                  plugin_events=[item[0] for item in plugin_events or []], proactive=proactive is not None)
        self.notify()
        expressions: list[str] = []
        extensions = 0
        failed_tools = 0
        failed_sends = 0
        total_holds = weak_holds = 0
        status, error_text = "step_limit", None
        limit_until = limit_kind = None
        phase = None
        self.toolset.source_floor = source_floor
        self.turn_stopped = False
        try:
            async with asyncio.timeout(self.config.turn_timeout_seconds) as self.turn_deadline:
                recalled = None
                self.trace('turn.step', turn_id, kind='recall', phase='start')
                recall_items = []
                recall_error = None
                self.expression_ids = None
                local_recall = (self.config.memory_plugin is None and self.memory is not None
                                and self.memory.settings.auto_recall)
                try:
                    if self.config.memory_plugin is not None:
                        phase = '插件自动召回'
                        budget = (MemorySettings.model_fields['recall_budget_chars'].default if self.memory is None
                                  else self.memory.settings.recall_budget_chars)
                        request = await self.store.read(recall_request, self.store, self.config, self.persona.id,
                                                        turn_id, observed_at, budget)
                        try:
                            recall_items = await self.plugins.recall(self.config.memory_plugin, request)
                        except Exception as error:
                            # Recorded on the plugin; this turn goes on without recalled memory.
                            recall_error = f'{type(error).__name__}: {error}'
                            log_event(logger, 'plugin_recall_failed', recall_error, level=logging.WARNING,
                                      plugin=self.config.memory_plugin)
                        if recall_items:
                            recalled = encode({"backend": "plugin:" + self.config.memory_plugin,
                                               "items": recall_items})
                    elif local_recall:
                        phase = '记忆自动召回'
                        recent = await self.store.call(self.store.recent_context_messages, scene, limit=8)
                        cues = recall_cues(await self.store.call(self.store.recap, scene))
                        recall, selected = await asyncio.gather(
                            self.memory.recall(scene, recent, cues, target_uids=target_uids,
                                               vector_timeout_seconds=RECALL_VECTOR_TIMEOUT_SECONDS),
                            self.select_learned_expressions(turn_id, direct=direct),
                        )
                        if recall["items"]:
                            recalled = encode({"backend": recall["backend"], "items": recall["items"]})
                        recall_items = recall['items']
                except BaseException as error:
                    recall_error = f'{type(error).__name__}: {error}'
                    raise
                finally:
                    self.trace('turn.step', turn_id, kind='recall', phase='end', error=recall_error, items=[
                        {'scope': item['scope'], 'path': item['path'], 'characters': len(item['content'])}
                        for item in recall_items])
                phase = None
                if not local_recall:
                    selected = await self.select_learned_expressions(turn_id, direct=direct)
                learned = None
                if selected:
                    # Ones whose use drew corrections or dislike move behind the rest; their review stays.
                    disliked = await self.store.call(LearningStore(self.store).disliked, scene,
                                                     self.now() - DISLIKED_DAYS * 86400)
                    demoted = [item["id"] for item in selected if disliked.get(item["id"])]
                    selected = sorted(selected, key=lambda item: bool(disliked.get(item["id"])))[:EXPRESSIONS_SHOWN]
                    if demoted:
                        log_event(logger, 'expression_demoted', turn_id=turn_id, demoted=demoted,
                                  counts={id: disliked[id] for id in demoted},
                                  shown=[item["id"] for item in selected])
                    self.expression_ids = [item["id"] for item in selected]
                    learned = Template(read_prompt("next_learned_expressions.md")).substitute(
                        expressions=encode([{"情境": item["situation"], "说法": item["style"]} for item in selected]))
                style = select_style(self.persona)
                expression_style = None if style is None else style_text(style)
                if learned is not None:
                    expression_style = learned if expression_style is None else expression_style + "\n" + learned
                looked_up = False
                self.toolset.looked = []
                self.expression.sticker_candidates = []

                def competition(semantic_target_id: str | None) -> Literal["strong", "weak"] | None:
                    if not regular_can_extend and arbitration_bonus_used:
                        return None
                    target = None if semantic_target_id is None else self.store.find_message(scene, semantic_target_id)
                    return self.causal_competition(scene, read_through, semantic_target_id,
                                                   None if target is None else target.sender.uid, looked_up,
                                                   total_holds, weak_holds, allow_weak=regular_can_extend)

                def hold_expression_sync(semantic_target_id: str | None) -> bool:
                    nonlocal total_holds, weak_holds
                    reason = competition(semantic_target_id)
                    if reason is None:
                        return False
                    total_holds += 1
                    if reason == "weak":
                        weak_holds += 1
                    return True

                async def hold_expression(semantic_target_id: str | None) -> bool:
                    return await self.store.read(hold_expression_sync, semantic_target_id)

                hold_expression.sync = hold_expression_sync
                step = 0
                step_cap = self.config.max_steps
                arbitration_bonus_used = False
                while step < step_cap:
                    self.trace_step = step + 1
                    self._check_stopped()
                    self.check_limits()
                    prepared = await self.prepare_context(turn_id, observed_at=observed_at,
                                                          expression_style=expression_style, recalled=recalled)
                    read_through = await self.store.read(self.store.session_through, scene)
                    messages, tools = prepared.messages, self.toolset.tools
                    if step + 1 == step_cap and looked_up and not expressions:
                        messages, tools = final_step(messages, tools, snapshot_index=prepared.snapshot_index)
                    if self.toolset.looked:
                        messages = with_images(messages, self.toolset.looked, snapshot_index=prepared.snapshot_index)
                    reply = await self.request(turn_id, "mind", messages, tools,
                                               input_estimate=(prepared.input_tokens, prepared.estimate_method),
                                               recall_items=recall_items, quick=False,
                                               history_message_count=prepared.snapshot_index - 1)
                    self._check_stopped()
                    looked_up = looked_up or any(call.name not in QUIET_TOOLS for call in reply.tool_calls)
                    regular_can_extend = step + 1 < step_cap and extensions < self.config.attention.max_extensions
                    end_turn, group_failed, interrupted = False, False, False
                    # Several read-only calls in one reply run together; results are stored in call order.
                    parallel = [call for call in reply.tool_calls if call.name in PARALLEL_TOOLS]
                    prefetched = {call.id: asyncio.create_task(self.toolset.execute(
                        turn_id, call, wait_for_messages, expression_style=expression_style, direct=self.direct_request))
                        for call in parallel} if len(parallel) > 1 else {}
                    try:
                        for call in reply.tool_calls:
                            self.trace('turn.step', turn_id, kind='tool', phase='start', call_id=call.id,
                                       name=call.name, arguments_summary=encode(call.arguments)[:500])
                            tool_status, tool_summary = 'complete', ''
                            try:
                                if interrupted and call.name in EXPRESSION_TOOLS:
                                    tool_status = 'held'
                                    tool_summary = f"{call.name} 未发：前序表达因收到新消息暂停，本条未发。"
                                    await self.store.call(self.store.complete_tool, scene, call.id, tool_summary)
                                    self.notify()
                                    continue
                                if call.name == "memory":
                                    # A tool may have edited or removed the recalled file, even if
                                    # a later index update failed. Do not reattach an old excerpt.
                                    recalled = None
                                    recall_items = []
                                try:
                                    started = prefetched.pop(call.id, None)
                                    content, expression, discovered = await (started if started is not None else self.toolset.execute(
                                        turn_id, call, wait_for_messages, expression_style=expression_style, direct=self.direct_request,
                                        hold_expression=hold_expression,
                                    ))
                                except Exception as error:
                                    tool_status = 'error'
                                    tool_summary = f'{type(error).__name__}: {error}'
                                    group_failed = True
                                    failed_tools += 1
                                    await self.store.call(self.store.complete_tool, scene, call.id,
                                                          f"{call.name} 失败：{type(error).__name__}: {error}")
                                    if isinstance(error, LimitReached):
                                        raise
                                else:
                                    if expression is None:
                                        reaction = call.name == 'message_reaction'
                                        held = reaction and content.startswith('message_reaction 未发：')
                                        await self.store.call(self.store.complete_tool, scene, call.id, content,
                                                              discovered_tools=discovered,
                                                              response_turn_id=turn_id if reaction and not held else None)
                                        if not reaction and self._unseen_tool_seq is None:
                                            page = await self.store.read(
                                                self.store.mind_history_page, scene, before=None, limit=1, active_only=False,
                                            )
                                            if page["entries"]:
                                                self._unseen_tool_seq = page["entries"][-1]["seq"]
                                        if held:
                                            interrupted = True
                                            failed_sends = 0
                                            tool_status = 'held'
                                            self.trace('turn.step', turn_id, kind='expression', phase='end',
                                                       call_id=call.id, status='held', summary=content[:500])
                                        elif reaction:
                                            expressions.append(content)
                                            self.turn_expressions += 1
                                            end_turn = end_turn or call.arguments.get('end_turn', True)
                                            self.trace('turn.step', turn_id, kind='expression', phase='end',
                                                       call_id=call.id, status='complete', summary=content[:500])
                                        elif call.name == 'attention':
                                            end_turn = end_turn or call.arguments.get('end_turn', False)
                                        elif call.name == 'end_turn':
                                            end_turn = True
                                    else:
                                        content, delivery_status = await self.expression.deliver_expression(
                                            call.id, expression, turn_id=turn_id, channels=self.turn_channels,
                                            tool_name=call.name, hold_expression=hold_expression,
                                        )
                                        if delivery_status != "held":
                                            expressions.append(content)
                                            self.turn_expressions += 1
                                        if delivery_status in {"sent", "simulated", "unconfirmed", "partial", "partial_held"}:
                                            self.turn_messages += 1
                                        if delivery_status in {"sent", "simulated"}:
                                            end_turn = end_turn or expression.end_turn
                                            failed_sends = 0
                                        elif delivery_status in {"held", "partial_held"}:
                                            interrupted = True
                                            failed_sends = 0
                                            tool_status = 'held'
                                        else:
                                            group_failed = True
                                            tool_status = 'error'
                                            failed_tools += 1
                                            failed_sends += 1
                                        self.trace('turn.step', turn_id, kind='expression', phase='end',
                                                   call_id=call.id, status=delivery_status, summary=content[:500])
                                    tool_summary = content
                            except BaseException as error:
                                tool_status = 'cancelled' if isinstance(error, asyncio.CancelledError) else 'error'
                                tool_summary = f'{type(error).__name__}: {error}'
                                raise
                            finally:
                                self.trace('turn.step', turn_id, kind='tool', phase='end', call_id=call.id,
                                           name=call.name, status=tool_status, summary=tool_summary[:500])
                            self.notify()
                            if failed_sends >= SEND_FAILURE_LIMIT:
                                break
                    finally:
                        for started in prefetched.values():
                            started.cancel()
                    if failed_sends >= SEND_FAILURE_LIMIT:
                        status, error_text = "send_failed", f"连续 {failed_sends} 次发送没有确认送达"
                        break
                    if interrupted:
                        if regular_can_extend and await append_new(True, turn_id):
                            extensions += 1
                            step += 1
                            continue
                        if not regular_can_extend and not arbitration_bonus_used:
                            arbitration_bonus_used = True
                            step_cap = max(step_cap, step + 2)
                            if await append_new(True, turn_id):
                                step += 1
                                continue
                        status = "settled"
                        break
                    if not reply.tool_calls or (end_turn and not group_failed):
                        # Someone in this conversation kept talking while the step ran: they reach the
                        # model as new input instead of waiting for the next turn. A scene runner decides
                        # who that is; without one, it is anyone in this turn's batch.
                        if (regular_can_extend
                                and (self.followup_arrived(talking) if followup is None else followup())
                                and await append_new(True, turn_id)):
                            extensions += 1
                            step += 1
                            continue
                        status = "settled"
                        break
                    if regular_can_extend and await append_new(bool(reply.tool_calls), turn_id):
                        extensions += 1
                    step += 1
        except asyncio.CancelledError:
            self.store.finish_pending_tools(scene, "当前轮被取消")
            self.store.end_turn(turn_id, "cancelled", "CancelledError")
            self.trace('turn.ended', turn_id, status='cancelled', error='CancelledError')
            raise
        except Exception as error:
            status = "limited" if isinstance(error, LimitReached) else "timeout" if isinstance(error, TimeoutError) else "error"
            limit_until = error.until if isinstance(error, LimitReached) else None
            limit_kind = ("speech" if isinstance(error, SpeechLimitReached) else "tokens"
                          if isinstance(error, LimitReached) else None)
            error_text = f"{type(error).__name__}: {error}"
            if phase is not None:
                error_text = f'{phase}失败：{error_text}'
            if isinstance(error, TimeoutError) and self.turn_stopped:
                status, error_text = "cancelled", "聊天已关闭，当前轮停止"
        finally:
            self._unseen_tool_seq = None
            self.toolset.source_floor = None
            self.turn_deadline = None
        self.store.finish_pending_tools(scene, error_text or status)
        return {"turn_id": turn_id, "status": status, "error": error_text,
                "delivery": "simulated" if self.expression.send_message is None else "live",
                "expressions": expressions, "extensions": extensions,
                "failed_tools": failed_tools, "limit_until": limit_until, "limit_kind": limit_kind,
                "model_replies": self.turn_model_replies,
                "model_failure": self.turn_model_failure if status in {"error", "timeout"} else None}
