"""Session upkeep extracts memory and learning from current or archived chat messages."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from string import Template
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from ..config import LabConfig, SceneSettings
from ..learning.expression_match import overlap
from ..learning.jargon_store import JargonStore, contains
from ..learning.reply_effect_store import REACTIONS, ReplyEffectStore
from ..learning.store import LearningStore
from ..memory.role_paths import require_bot_path
from ..memory.sections import evidence, excerpt
from ..memory.service import (MEMORY_ARGUMENTS, BrowseMemory, DeleteMemory, ForgetMemory, ReadMemory,
                              SearchMemory, WriteMemory)
from .recap import estimate_content, estimate_text_request
from ..models.client import ChatModel, ModelConnectionError, ModelHTTPError, ModelReply
from ..models.request import request_model
from ..models.slots import ModelSlots
from ..platform.messages import ChatMessage, plain_text, render_text
from ..prompt_files import read_prompt
from ..work.materials import finish_file_operation
from ..runtime.logs import log_context
from ..storage.store import Store, encode

if TYPE_CHECKING:
    from ..config import SharedConfig
    from ..learning.expression_selection import ExpressionService
    from ..memory.service import MemoryService


LOG = logging.getLogger(__name__)
WAKE_INTERVAL_SECONDS = 30
# A failed or interrupted pass runs again by itself this many times in a row, this long after failing.
AUTO_RETRIES = 3
RETRY_DELAY_SECONDS = 60
# After an unexpected worker error the scene waits this long before trying again.
ERROR_BACKOFF_SECONDS = 60
MEMORY_PASS_SIZE = 50
MEMORY_PREFIX_TOKENS = 12_000
MEMORY_LOOKUP_TOKENS = 12_000
MEMORY_LOOKUP_ROUNDS = 2
EFFECT_BATCH = 10
MEANING_BATCH = 20
MAX_ITEMS = 20
PARTS = ("memory", "expressions", "jargon", "effects")
# A new expression this close to an adopted one with the same wording joins it instead.
SAME_SITUATION = 0.6
SAME_SITUATION_VECTOR = 0.9

Fork = Callable[[str], Awaitable[tuple[list[dict], list[dict]] | None]]


def _error_text(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


@dataclass
class Plan:
    rows: list[tuple[int, ChatMessage, float, str | None]] = field(default_factory=list)
    memory_after: int | None = None
    expressions_after: int | None = None
    jargon_after: int | None = None
    meanings: list[dict] = field(default_factory=list)
    effects: list[int] = field(default_factory=list)
    effect_retry: int | None = None

    @property
    def through(self) -> int | None:
        return self.rows[-1][0] if self.rows else None


@dataclass
class Begun:
    """Records opened for one pass; each is completed or failed together."""
    memory_job: dict | None = None
    batch: int | None = None
    discovery: int | None = None
    effect_call: int | None = None
    request: dict = field(default_factory=dict)


class MemoryDraft:
    """Ordered edits and the file view visible to this pass until its final reply is accepted."""

    def __init__(self, memory: MemoryService, scene: str):
        self.memory, self.scene = memory, scene
        self.operations: list[dict] = []
        self.files: dict[str, str | None] = {}
        self.baselines: dict[str, str | None] = {}
        self.full_reads: set[str] = set()
        self.pending_reads: set[str] = set()
        self.unresolved: set[str] = set()
        self.lookups: set[tuple[str, int]] = set()
        self.lookup_tokens = 0
        self.lookup_rounds = 0
        self.looked_up = False
        self.lookup_closed = False

    def end_round(self, short_on_time: bool) -> None:
        # Parallel calls in one reply cannot have seen each other's results.
        self.full_reads.update(self.pending_reads)
        self.pending_reads.clear()
        if self.looked_up:
            self.lookup_rounds += 1
            self.looked_up = False
        if short_on_time or self.lookup_rounds >= MEMORY_LOOKUP_ROUNDS or self.lookup_tokens >= MEMORY_LOOKUP_TOKENS:
            self.lookup_closed = True

    async def _record_baseline(self, path: str) -> str | None:
        if path not in self.baselines:
            try:
                page = await self.memory.backend.read(self.scene, path)
            except FileNotFoundError:
                self.baselines[path] = None
            else:
                self.baselines[path] = page.content
        return self.baselines[path]

    async def execute(self, arguments: dict) -> str:
        item = MEMORY_ARGUMENTS.validate_python(arguments)
        if not isinstance(item, SearchMemory):
            self.memory.own_bot_path(self.scene, item.path)
        if isinstance(item, (WriteMemory, DeleteMemory, ForgetMemory)):
            if not item.reason.strip():
                raise ValueError(f"memory {item.action} reason must not be blank")
            if isinstance(item, WriteMemory):
                require_bot_path(item.path, self.memory.known_persona_ids(self.scene))
            if isinstance(item, ForgetMemory):
                self.memory.store.check_message_records(self.scene, item.exclude_records)
            # A search can cache a baseline for conflict detection without disclosing its full text.
            baseline = await self._record_baseline(item.path)
            if isinstance(item, WriteMemory) and baseline is not None and item.path not in self.full_reads:
                self.unresolved.add(item.path)
                raise ValueError("未完整读取本群原文件，不能覆盖。请等 read 返回原文后再 write。")
            if isinstance(item, DeleteMemory) and self.files.get(item.path, baseline) is None:
                raise FileNotFoundError(item.path)
            if any(path.startswith(item.path + "/") for path, content in self.files.items() if content is not None):
                raise IsADirectoryError(item.path)
            if any(item.path.startswith(path + "/") for path, content in self.files.items() if content is not None):
                raise NotADirectoryError(item.path)
            self.files[item.path] = item.content if isinstance(item, WriteMemory) else None
            self.operations.append(arguments)
            if isinstance(item, WriteMemory):
                self.unresolved.discard(item.path)
            return encode({"action": item.action, "path": item.path, "staged": True})

        if self.lookup_closed:
            return "本批查档已结束，请只整理已确认的内容。"
        self.looked_up = True
        # A file read depends only on edits to that file. A search can depend on any edit.
        revision = len(self.operations)
        if isinstance(item, ReadMemory):
            revision = sum(op["path"] == item.path for op in self.operations) if item.scope == "scene" else 0
        key = (item.model_dump_json(), revision)
        if key in self.lookups:
            return "本批已返回相同查询结果，请使用前面的内容。"
        result = await self._lookup(item, arguments)
        cost = estimate_content(result)
        if self.lookup_tokens + cost > MEMORY_LOOKUP_TOKENS:
            self.lookup_closed = True
            return "查档额度不足，未返回该结果。请勿用片段覆盖原文。"
        self.lookup_tokens += cost
        self.lookups.add(key)
        if isinstance(item, ReadMemory) and item.scope == "scene":
            self.pending_reads.add(item.path)
        return result

    async def _lookup(self, item, arguments: dict) -> str:
        if isinstance(item, ReadMemory) and item.scope == "scene":
            if item.path in self.files:
                content = self.files[item.path]
                if content is None:
                    raise FileNotFoundError(item.path)
                return encode({"path": item.path, "content": content})
            baseline = await self._record_baseline(item.path)
            if baseline is None:
                raise FileNotFoundError(item.path)
            return encode({"path": item.path, "content": baseline})
        if isinstance(item, BrowseMemory) and item.scope == "scene" and self.files:
            return await self.browse(item)
        if isinstance(item, SearchMemory):
            current = json.loads(await self.memory.execute(self.scene, arguments))["hits"]
            hits = [{"scope": "scene", "path": path, "preview": excerpt(content, item.query, 500),
                     "total_chars": len(content), "sections": [], "score": None}
                    for path, content in self.files.items() if content is not None and
                    (item.query.casefold() in (path + " " + content).casefold() or evidence(content, item.query))]
            for hit in current:
                if hit["scope"] != "scene":
                    hits.append(hit)
                elif hit["path"] not in self.files:
                    baseline = await self._record_baseline(hit["path"])
                    if baseline is None:
                        continue
                    if len(baseline) == hit["total_chars"] and hit["preview"] in baseline:
                        hits.append(hit)
                    elif item.query.casefold() in (hit["path"] + " " + baseline).casefold() or evidence(baseline, item.query):
                        hits.append({
                            **hit,
                            "preview": excerpt(baseline, item.query, 500),
                            "total_chars": len(baseline),
                            "sections": [],
                        })
            return encode({"hits": hits[:item.limit]})
        return await self.memory.execute(self.scene, arguments)

    async def commit(self) -> list[tuple[dict, dict]]:
        if not self.operations:
            return []
        target_paths = list(dict.fromkeys(operation["path"] for operation in self.operations))
        committed: list[tuple[dict, dict]] = []
        async with self.memory.write_lock(self.scene):
            for path in target_paths:
                expected = self.baselines[path]
                try:
                    current: str | None = (await self.memory.backend.read(self.scene, path)).content
                except FileNotFoundError:
                    current = None
                if current != expected:
                    raise RuntimeError(f"记忆文件 {path} 在整理期间已被修改，放弃旧草稿等待重整")
            for operation in self.operations:
                item = MEMORY_ARGUMENTS.validate_python(operation)
                self.memory.own_bot_path(self.scene, item.path)
                if isinstance(item, WriteMemory):
                    require_bot_path(item.path, self.memory.known_persona_ids(self.scene))
                    result = asdict(await self.memory.backend.write(self.scene, item.path, item.content, item.reason))
                elif isinstance(item, DeleteMemory):
                    result = asdict(await self.memory.backend.delete(self.scene, item.path, item.reason))
                elif isinstance(item, ForgetMemory):
                    selected = sorted(set(item.exclude_records))
                    self.memory.store.check_message_records(self.scene, selected)
                    added = self.memory.jobs.exclude_records(self.scene, selected)
                    try:
                        forgotten = await self.memory.backend.forget(self.scene, item.path)
                    except Exception as error:
                        raise RuntimeError(
                            f"已保存 {len(selected)} 条原话的抽取排除；记忆遗忘未完成：{type(error).__name__}: {error}"
                        ) from error
                    result = {**asdict(forgotten), "excluded_records": selected, "new_exclusions": added}
                else:
                    raise ValueError(f"Unsupported staged memory operation: {item.action}")
                committed.append((operation, result))
        return committed

    async def browse(self, item: BrowseMemory) -> str:
        prefix = item.path + "/" if item.path else ""
        nodes = {}
        offset = 0
        try:
            while True:
                page = await self.memory.backend.browse(self.scene, item.path, offset=offset, limit=100,
                                                        bot_persona=self.memory.active_personas.get(self.scene))
                nodes.update((node.name, asdict(node)) for node in page.nodes)
                if not page.has_more:
                    break
                offset += len(page.nodes)
        except FileNotFoundError:
            if not any(path.startswith(prefix) and value is not None for path, value in self.files.items()):
                raise
        for path, content in self.files.items():
            if path.startswith(prefix):
                name, slash, _ = path[len(prefix):].partition("/")
                if content is not None:
                    nodes[name] = {"path": prefix + name, "name": name, "is_dir": bool(slash)}
                elif not slash:
                    nodes.pop(name, None)
        ordered = sorted(nodes.values(), key=lambda node: (not node["is_dir"], node["name"]))
        end = item.offset + item.limit
        return encode({"nodes": ordered[item.offset:end], "has_more": end < len(ordered)})


def _present_ids(plan: Plan, history: list[dict]) -> set[str]:
    text = "\n".join(content if isinstance(content, str) else "\n".join(block.get("text", "") for block in content)
                     for message in history if (content := message.get("content")))
    return {key for _, message, _, _ in plan.rows if (key := message.platform_message_id) is not None
            and f"id={json.dumps(key, ensure_ascii=False)}" in text}


class SessionUpkeep:
    """One worker per scene with any upkeep part enabled; a failed pass waits for an explicit retry."""

    def __init__(self, config: SharedConfig, store: Store, mind: ChatModel, *,
                 memory: MemoryService | None = None, expression_service: ExpressionService | None = None,
                 slots: ModelSlots | None = None):
        self.config = config
        self.store = store
        self.mind = mind
        self.memory = memory
        self.expression_service = expression_service
        self.slots = slots
        self._concurrency = asyncio.Semaphore(2)
        # Set by the network runtime.
        self.fork: Fork | None = None
        self.connected_since: Callable[[], float | None] = lambda: None
        self.on_update: Callable[[], None] | None = None
        self.learning = LearningStore(store)
        self.jargon = JargonStore(store)
        self.effects = ReplyEffectStore(store)
        self.parts: dict[str, set[str]] = {part: set() for part in PARTS}
        self._wake: dict[str, asyncio.Event] = {}
        self._force: dict[str, object] = {}
        # A due range may span several passes. Progress still comes only from committed jobs.
        self._memory_slices: dict[str, tuple[int, int]] = {}  # end sequence and pass size
        self._retry: set[str] = set()
        self._effect_retry: dict[str, int] = {}
        self._failures: dict[str, int] = {}
        self._failed_at: dict[str, float] = {}
        # Scenes whose automatic retries ran out on provider failures; the chat model's recovery gives them back once.
        self._model_stuck: set[str] = set()
        self._workers: dict[str, asyncio.Task[None]] = {}
        self.started = False
        self.errors: dict[str, BaseException] = {}
        for scene, settings in self.scenes.items():
            if self.memory_enabled and settings.memory_plugin is not None:
                self.memory.jobs.release(scene, f"记忆改由插件 {settings.memory_plugin} 处理")
            elif self.memory_enabled:
                self.enable(scene, "memory")
            learning = settings.learning
            for part, flag in (("expressions", "extract"), ("jargon", "jargon_extract"), ("effects", "reply_effects")):
                if learning is not None and getattr(learning, flag):
                    self.enable(scene, part)

    @property
    def scenes(self) -> dict[str, SceneSettings]:
        """Live scene settings; a single-scene lab config is its own scene."""
        if isinstance(self.config, LabConfig):
            return {self.config.scene: self.config}
        return self.config.scenes

    @property
    def memory_enabled(self) -> bool:
        return self.memory is not None and self.config.memory is not None and self.config.memory.ingest is not None

    # Lifecycle

    def enable(self, scene: str, part: str) -> None:
        if part == "memory":
            self.memory.jobs.initialize(scene, self.store.max_message_seq(scene))
        elif part == "expressions":
            self.learning.initialize(scene, self.store.max_message_seq(scene))
            self.learning.recover(scene)
        elif part == "jargon":
            self.jargon.initialize(scene, self.store.max_message_seq(scene))
            self.jargon.recover(scene)
        else:
            self.effects.recover(scene)
        self.parts[part].add(scene)
        if scene not in self._wake:
            self._wake[scene] = asyncio.Event()
            if self.started:
                self._start_scene(scene)
        else:
            self._wake[scene].set()

    async def disable(self, scene: str, part: str) -> None:
        self.parts[part].discard(scene)
        if part == "memory":
            self._memory_slices.pop(scene, None)
        if any(scene in scenes for scenes in self.parts.values()):
            return
        worker = self._workers.pop(scene, None)
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self._wake.pop(scene, None)
        self.errors.pop(scene, None)
        self._force.pop(scene, None)
        self._retry.discard(scene)
        self._effect_retry.pop(scene, None)
        self._failures.pop(scene, None)
        self._failed_at.pop(scene, None)
        self._model_stuck.discard(scene)

    async def set_memory_ingest(self, enabled: bool) -> None:
        """Apply a live memory.ingest toggle across configured scenes without restarting."""
        for scene, settings in self.scenes.items():
            if enabled and self.memory_enabled and settings.memory_plugin is None:
                if scene not in self.parts["memory"]:
                    self.enable(scene, "memory")
            elif scene in self.parts["memory"]:
                await self.disable(scene, "memory")

    def _start_scene(self, scene: str) -> None:
        with log_context(scene=scene, job="session_upkeep"):
            self._workers[scene] = asyncio.create_task(self._worker(scene), name=f"session-upkeep:{scene}")

    def start(self) -> None:
        if self.started:
            return
        self.started = True
        for scene in self._wake:
            self._start_scene(scene)

    async def close(self) -> None:
        self.started = False
        for worker in self._workers.values():
            worker.cancel()
        if self._workers:
            results = await asyncio.gather(*self._workers.values(), return_exceptions=True)
            for scene, result in zip(self._workers, results, strict=True):
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    self.errors[scene] = result
        self._workers.clear()

    def running(self, scene: str) -> bool:
        worker = self._workers.get(scene)
        return worker is not None and not worker.done()

    def _check(self, scene: str, part: str) -> None:
        if scene not in self.parts[part]:
            raise ValueError(f"{part} upkeep is not configured for scene {scene!r}")

    def wake(self, scene: str) -> None:
        if scene in self._wake:
            self._wake[scene].set()

    def request(self, scene: str, part: str) -> None:
        """Run the current range now, below the usual thresholds; a failed range needs retry."""
        self._check(scene, part)
        if self._blocked(scene):
            raise ValueError(f"上次整理失败（{scene}），请先重试")
        self._force[scene] = object()
        self._wake[scene].set()

    def retry(self, scene: str, part: str, effect_call: int | None = None) -> None:
        self._check(scene, part)
        if effect_call is not None:
            self.effects.retryable(scene, effect_call)
            self._effect_retry[scene] = effect_call
        elif not self._blocked(scene):
            raise ValueError(f"{scene} 没有失败或中断的整理")
        self._retry.add(scene)
        self._wake[scene].set()

    def model_recovered(self) -> None:
        """The chat model answered again after failing: passes stopped only by provider failures start over.

        This adds no attempts of its own; it resets the usual automatic retries once per recovery, so a backlog
        left by an outage does not wait for a retry from the panel.
        """
        for scene in list(self._model_stuck):
            self._model_stuck.discard(scene)
            self._failures.pop(scene, None)
            self._failed_at.pop(scene, None)
            if scene in self._wake:
                self._wake[scene].set()

    def model_rebound(self) -> None:
        """Model settings changed live: clear failure counters and wake scenes stopped by old model errors."""
        stuck = set(self._model_stuck) | set(self._failures)
        self._model_stuck.clear()
        self._failures.clear()
        self._failed_at.clear()
        for scene in stuck:
            if scene in self._wake:
                self._wake[scene].set()

    def compacted(self, scene: str) -> None:
        """Older history just left the session: take its range now, below the usual thresholds."""
        if scene in self._wake and not self._blocked(scene):
            self._force[scene] = object()
            self._wake[scene].set()

    # Planning

    def _exclude_uids(self, scene: str) -> tuple[str, ...]:
        return (self.config.bot_id, *self.scenes[scene].attention.other_bot_ids)

    def _blocked(self, scene: str) -> bool:
        if scene in self.parts["memory"]:
            latest = self.memory.jobs.latest(scene)
            if latest is not None and latest["status"] in {"failed", "interrupted", "running", "queued"}:
                return True
        if scene in self.parts["expressions"]:
            latest = self.learning.latest(scene)
            if latest is not None and latest["status"] in {"failed", "interrupted", "running"}:
                return True
        if scene in self.parts["jargon"]:
            latest = self.jargon.latest(scene)
            if latest is not None and latest["status"] in {"failed", "interrupted", "running"}:
                term = None if latest["purpose"] != "meaning" else self.jargon.item(scene, latest["term_id"])
                if latest["purpose"] == "discovery" or (term is not None and term["status"] != "rejected"):
                    return True
        if scene in self.parts["effects"]:
            latest = self.effects.latest_call(scene)
            if latest is not None and latest["status"] in {"failed", "interrupted", "running"}:
                return True
        return False

    async def _plan(self, scene: str) -> Plan | None:
        requested, retrying = self._force.get(scene), scene in self._retry
        if self._blocked(scene) and not retrying:
            return None
        force = requested is not None or retrying
        plan = Plan()
        now = self.store.now()
        afters = {}
        if scene in self.parts["memory"]:
            afters["memory"] = self.memory.jobs.after(scene)
        if scene in self.parts["expressions"]:
            afters["expressions"] = (await self.store.read(self.learning.state, scene))["after_seq"]
        if scene in self.parts["jargon"]:
            afters["jargon"] = (await self.store.read(self.jargon.state, scene))["after_seq"]
        if afters:
            start = min(afters.values())
            excluded = (self.memory.jobs.excluded_records(scene, after=start)
                        if scene in self.parts["memory"] else [])
            # Memory and learning keep their own thresholds; either one being due runs the pass.
            thresholds = []
            if "memory" in afters:
                thresholds.append(self.config.memory.ingest)
            if "expressions" in afters or "jargon" in afters:
                thresholds.append(self.scenes[scene].learning)
            batch = max(settings.batch_size for settings in thresholds)
            rows = await self.store.read(self.store.memory_messages, scene, start, limit=batch, exclude_records=excluded)
            if rows:
                last = (await self.store.read(self.store.last_memory_input_at, scene, start,
                                              exclude_records=excluded)) or rows[-1][2]
                due = force or any(
                    now - rows[0][2] >= settings.max_age_seconds
                    or (len(rows) >= settings.min_messages and now - last >= settings.idle_seconds)
                    for settings in thresholds)
                # Test the configured trigger on the full candidate set before slicing.
                # Otherwise an 80-message trigger could never fire on 50-message slices.
                if "memory" in afters:
                    first = rows[0][0]
                    limit = MEMORY_PASS_SIZE
                    pending = self._memory_slices.get(scene)
                    if pending is not None:
                        if first <= pending[0]:
                            boundary, limit = pending
                            rows = [row for row in rows if row[0] <= boundary]
                            due = True
                        else:
                            del self._memory_slices[scene]
                    if retrying and self.memory.jobs.timed_out_twice(scene, first):
                        limit = MEMORY_PASS_SIZE // 2
                    if due and len(rows) > limit:
                        self._memory_slices[scene] = (rows[-1][0], limit)
                        rows = rows[:limit]
                if due:
                    plan.rows = rows
                    plan.memory_after = afters.get("memory")
                    if plan.memory_after is not None and rows[-1][0] <= plan.memory_after:
                        # A learning cursor behind memory must not move memory backwards.
                        plan.memory_after = None
                    plan.expressions_after = afters.get("expressions")
                    plan.jargon_after = afters.get("jargon")
        # Judging known terms rides on a due pass, or one asked for; it never starts a pass by itself.
        if scene in self.parts["jargon"] and (plan.rows or force):
            jargon_rows = [row for row in plan.rows if row[0] > afters['jargon']]
            recent_texts = [plain_text(message) for _, message, _, _ in jargon_rows]
            if jargon_rows:
                context = await self.store.read(self.jargon.context, scene, jargon_rows[0][0], self._exclude_uids(scene))
                before = [message for seq, message, _ in context if seq < jargon_rows[0][0]]
                recent_texts.extend(plain_text(message) for message in before[-1:])
            recent = await self.store.read(self.jargon.for_messages, scene, recent_texts)
            pending = await self.store.read(self.jargon.pending, scene)
            waiting = {item['id']: item for item in [*recent, *pending]}
            excluded = set(self._exclude_uids(scene))
            human_texts = [(seq, plain_text(message)) for seq, message, _, _ in jargon_rows
                           if not message.is_self and message.send_status == "received" and message.sender.uid not in excluded]
            for term in waiting.values():
                if term["classification"] == "ordinary":
                    evaluated = term["last_evaluated_seq"]
                    samples = {seq for seq in term["sample_seqs"] if seq > evaluated}
                    samples.update(seq for seq, text in human_texts if seq > evaluated
                                   and any(contains(form, text) for form in self.jargon.forms(term)))
                    if len(samples) < 5:
                        continue
                plan.meanings.append(term)
                if len(plan.meanings) == MEANING_BATCH:
                    break
        if scene in self.parts["effects"]:
            retry_of = self._effect_retry.get(scene)
            if retry_of is not None:
                plan.effects = await self.store.read(self.effects.retryable, scene, retry_of)
                plan.effect_retry = retry_of
            else:
                waiting = await self.store.read(self.effects.waiting, scene)
                learning = self.scenes[scene].learning
                if waiting and (force or plan.rows or len(waiting) >= EFFECT_BATCH
                                or now - waiting[0]["closed_at"] >= learning.max_age_seconds):
                    plan.effects = [item["id"] for item in waiting[:EFFECT_BATCH]]
        if not (plan.rows or plan.meanings or plan.effects):
            if self._force.get(scene) is requested:
                self._force.pop(scene, None)
            if retrying:
                self._retry.discard(scene)
            return None
        return plan

    async def _close_windows(self, scene: str) -> float:
        """Freeze complete follow-up windows; return the wait until the next known deadline."""
        now = self.store.now()
        delay = float(WAKE_INTERVAL_SECONDS)
        closed = False
        for effect in await self.store.read(self.effects.open_effects, scene):
            observed = await self.store.read(self.effects.followups, scene, effect["first_sent_at"], effect["deadline"],
                                             exclude_uids=self._exclude_uids(scene))
            if len(observed) >= 5 or now >= effect["deadline"]:
                since = self.connected_since()
                await self.store.call(self.effects.close, effect["id"], observed,
                                      input_gap=since is None or since > effect["first_sent_at"])
                closed = True
            else:
                delay = min(delay, max(0.0, effect["deadline"] - now))
        if closed and self.on_update is not None:
            self.on_update()
        return delay

    # Worker

    async def _worker(self, scene: str) -> None:
        """Runs until cancelled; an unexpected error is shown in the panel and retried after a pause."""
        while True:
            wake = self._wake[scene]
            wake.clear()
            try:
                delay = await self._close_windows(scene) if scene in self.parts["effects"] else WAKE_INTERVAL_SECONDS
                progressed = await self._step(scene)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.errors[scene] = error
                LOG.exception("session upkeep step failed for %s", scene)
                if self.on_update is not None:
                    self.on_update()
                progressed, delay = False, ERROR_BACKOFF_SECONDS
            else:
                if self.errors.pop(scene, None) is not None and self.on_update is not None:
                    self.on_update()
            if progressed:
                await asyncio.sleep(0)
                continue
            try:
                await asyncio.wait_for(wake.wait(), timeout=delay)
            except TimeoutError:
                pass

    def _auto_retry(self, scene: str) -> bool:
        """Queue a failed or interrupted pass again, a few times in a row and after a pause."""
        failures = self._failures.get(scene, 0)
        if (failures >= AUTO_RETRIES
                or self.store.now() - self._failed_at.get(scene, 0.0) < RETRY_DELAY_SECONDS * max(1, failures)):
            return False
        if scene in self.parts["effects"]:
            latest = self.effects.latest_call(scene)
            if latest is not None and latest["status"] in {"failed", "interrupted"}:
                self._effect_retry[scene] = latest["id"]
        self._retry.add(scene)
        return True

    async def _step(self, scene: str) -> bool:
        requested = self._force.get(scene)
        plan = await self._plan(scene)
        if plan is None and scene not in self._retry and self._blocked(scene) and self._auto_retry(scene):
            requested = self._force.get(scene)
            plan = await self._plan(scene)
        if plan is None or self.fork is None or self.mind.recovery_delay():
            return False
        async with self._concurrency:
            fork = await self.fork(scene)
            if fork is None or self.mind.recovery_delay():
                # Admission and the fork can span a pause. Keep this pass pending until the next wake.
                return False
            # A request received during planning or the history fork belongs to the next pass.
            if self._force.get(scene) is requested:
                self._force.pop(scene, None)
            self._retry.discard(scene)
            self._effect_retry.pop(scene, None)
            await self._run(scene, plan, *fork)
        return True

    # One pass

    def _key(self, message: ChatMessage, seq: int) -> str:
        return message.platform_message_id if message.platform_message_id is not None else f"r{seq}"

    def _line(self, scene: str, seq: int, message: ChatMessage) -> dict:
        timezone = ZoneInfo(self.config.scene_timezone(scene))
        quote = None if message.reply_to is None else self.store.find_message(scene, message.reply_to)
        return {"id": self._key(message, seq), "qq": message.sender.uid,
                "name": "我" if message.is_self else message.sender.card or message.sender.nickname,
                "time": datetime.fromtimestamp(message.time, timezone).isoformat(timespec="seconds"),
                "text": render_text(message, reply=quote)}

    def _effect_sample(self, scene: str, effect: dict) -> dict:
        def lines(seqs):
            result = []
            for seq in seqs:
                message = self.store.read_message(scene, seq)
                if message is None:
                    raise ValueError(f"Reply effect {effect['id']} message {seq} is missing in {scene}")
                result.append(self._line(scene, seq, message))
            return result
        return {"entry_seq": effect["entry_seq"], "partial": effect["partial"],
                "你说的话": lines(effect["message_seqs"]),
                "之前": [self._line(scene, seq, message)
                       for seq, message in self.effects.before(scene, min(effect["message_seqs"]))],
                "之后": lines(effect["observed_seqs"])}

    def _meaning_rows(self, scene: str, term: dict) -> list[tuple[int, ChatMessage, float]]:
        examples = {}
        evidence_seqs = ([] if term['judgment'] is None else
                         [seq for e in term['judgment']['evidence'] for seq in (e['seq'], e['term_seq'])])
        for seq in dict.fromkeys([*term['sample_seqs'][-5:], *evidence_seqs]):
            for row_seq, message, received in self.jargon.context(scene, seq, self._exclude_uids(scene)):
                examples[row_seq] = (row_seq, message, received)
        return [examples[seq] for seq in sorted(examples)]

    async def _instruction(self, scene: str, plan: Plan, history: list[dict], tools: list[dict],
                           present: set[str] | None = None) -> tuple[str, dict[str, int], set[str], bool]:
        """Returns the instruction, message keys, human message keys and whether memory is in it."""
        tasks, formats = [], {}
        memory = plan.memory_after is not None and plan.rows and any(
            tool["function"]["name"] == "memory" for tool in tools)
        keys: dict[str, int] = {}
        humans: set[str] = set()
        excluded = set(self._exclude_uids(scene))
        for seq, message, _, _ in plan.rows:
            key = self._key(message, seq)
            keys[key] = seq
            if (not message.is_self and message.send_status == "received" and message.sender.uid not in excluded
                    and plain_text(message).strip()):
                humans.add(key)
        if memory:
            tree = await self.memory.backend.tree(scene)
            tasks.append(Template(read_prompt("next_upkeep_memory.md")).substitute(files=encode(tree)))
        if plan.expressions_after is not None and plan.rows:
            tasks.append(read_prompt("next_upkeep_expressions.md").strip())
            formats["expressions"] = [{"situation": "情境", "style": "说法", "sources": ["消息id"]}]
        if (plan.jargon_after is not None and plan.rows) or plan.meanings:
            tasks.append(read_prompt("next_upkeep_jargon.md").strip())
            previous, examples_by_seq = [], {}
            for term in plan.meanings:
                examples = self._meaning_rows(scene, term)
                for seq, message, _ in examples:
                    key = self._key(message, seq)
                    keys[key] = seq
                    humans.add(key)
                    examples_by_seq[seq] = self._line(scene, seq, message)
                previous.append({'term': term['term'], '人工控制': term['status'],
                                 '已有解释': term['latest_meaning'], '已有判断': term['judgment'],
                                 '上次评估位置': term['last_evaluated_seq'], '出现次数': term['count'],
                                 '例句及相邻上下文id': [self._key(message, seq) for seq, message, _ in examples]})
            tasks.append("需要结合新增用例重新判断的已有词条（逐条返回 terms）：\n" + encode(previous)
                         + "\n已有词条的原话及相邻上下文：\n"
                         + encode([examples_by_seq[seq] for seq in sorted(examples_by_seq)]))
            formats['terms'] = [{'term': '原话中的词', 'classification': 'special | ordinary | uncertain',
                                 'group_meaning': '群内含义，未确定时为 null', 'ordinary_meaning': '通常含义或 null',
                                 'difference': '语义差异或 null', 'usage_condition': '适用语境或 null',
                                 'aliases': [], 'evidence': [{'message_id': '消息id', 'quote': '原话片段',
                                                            'kind': 'definition | correction | usage',
                                                            'term_message_id': '包含词条的本条或相邻消息id',
                                                            'episode': '独立对话片段的标识'}]}]
        if plan.effects:
            samples = [self._effect_sample(scene, item) for item in self.effects.effects(scene, plan.effects)]
            tasks.append(Template(read_prompt("next_upkeep_effects.md")).substitute(samples=encode(samples)).strip())
            formats["effects"] = [{"entry_seq": 1, "reaction": "agree", "reason": "一句依据"}]
        if plan.rows:
            present = _present_ids(plan, history) if present is None else present
            missing = [self._line(scene, seq, message) for seq, message, _, _ in plan.rows
                       if self._key(message, seq) not in present]
            parts = []
            if present:
                parts.append("整理范围包括上面对话里 id 为 " + "、".join(key for key in keys if key in present) + " 的消息。")
            if missing:
                parts.append("下面这些消息也在整理范围里，它们不在上面的对话中：\n" + encode(missing))
            messages = "\n".join(parts)
        else:
            messages = ""
        timezone = ZoneInfo(self.config.scene_timezone(scene))
        instruction = Template(read_prompt("next_upkeep.md")).substitute(
            now=datetime.fromtimestamp(self.store.now(), timezone).isoformat(timespec="minutes"), scene=scene,
            tasks="\n\n".join(tasks), messages=messages, format=encode(formats))
        return instruction, keys, humans, memory

    def _begin(self, scene: str, plan: Plan, request: dict, memory: bool) -> Begun:
        begun = Begun(request=request)
        through = plan.through
        if memory:
            job = self.memory.jobs.create(scene, self.memory.settings.backend, plan.rows[0][0], through)
            job["details"].update(message_count=len(plan.rows), upkeep=True,
                                  source_personas=[{"record": seq, "message_id": message.id, "persona_id": persona}
                                                   for seq, message, _, persona in plan.rows])
            self.memory.jobs.status(job, "running")
            begun.memory_job = job
        if plan.expressions_after is not None and through is not None and through > plan.expressions_after:
            begun.batch = self.learning.begin(scene, plan.expressions_after, through, request)
        if (plan.jargon_after is not None and through is not None) or plan.meanings:
            after = self.jargon.state(scene)['after_seq']
            begun.discovery = self.jargon.begin_discovery(scene, after, max(after, through or after), request)
        if plan.effects:
            begun.effect_call = self.effects.begin_call(scene, plan.effects, request, retry_of=plan.effect_retry)
        return begun

    def _fail(self, begun: Begun, status: str, error: str) -> None:
        if begun.memory_job is not None and begun.memory_job["status"] == "running":
            self.memory.jobs.status(begun.memory_job, status, error)
        if begun.batch is not None:
            self.learning.fail(begun.batch, status, error)
        if begun.discovery is not None:
            self.jargon.fail(begun.discovery, status, error)
        if begun.effect_call is not None:
            self.effects.fail(begun.effect_call, status, error)

    @asynccontextmanager
    async def _model_slot(self, scene: str, deadline: asyncio.Timeout):
        if self.slots is None:
            yield
            return
        # Only admitted work consumes the pass budget. Release the slot between tool rounds.
        loop = asyncio.get_running_loop()
        remaining = None if deadline.when() is None else deadline.when() - loop.time()
        deadline.reschedule(None)
        async with self.slots.slot(scene=scene, background=True):
            if remaining is not None:
                deadline.reschedule(loop.time() + remaining)
            yield

    async def _run(self, scene: str, plan: Plan, history: list[dict], tools: list[dict]) -> None:
        ingest = self.config.memory.ingest if self.memory_enabled else None
        if ingest is None or scene not in self.parts["memory"]:
            plan.memory_after = None
        present = _present_ids(plan, history)
        session_through = await self.store.read(self.store.session_through, scene)
        archived = bool(plan.rows) and not present and plan.rows[0][0] <= session_through
        history_limit = self.config.compaction.input_tokens
        if plan.memory_after is not None:
            # Reuse the standalone archival prompt for large histories or repeated failures.
            history_limit = min(history_limit, MEMORY_PREFIX_TOKENS)
        if (archived or (plan.memory_after is not None and self._failures.get(scene, 0) >= 2)
                or estimate_text_request(history, [], 0) > history_limit):
            history = [{"role": "system", "content": "按整理指令处理给出的群聊记录，最后返回 JSON 对象。"}]
            tools = [tool for tool in tools if plan.memory_after is not None and tool["function"]["name"] == "memory"]
            present = set()
        instruction, keys, humans, memory = await self._instruction(scene, plan, history, tools, present)
        if plan.memory_after is not None and plan.rows and not memory:
            raise ValueError(f"{scene} 的角色没有开放 memory 工具，整理不能写记忆；开放后重启或在面板关闭记忆整理")
        conversation = [*history, {"role": "user", "content": instruction}]
        summary = {"upkeep": True, "messages": [{"role": "user", "content": instruction}],
                   "history_messages": len(history), "tools": [tool["function"]["name"] for tool in tools]}
        begun = self._begin(scene, plan, summary, memory)
        if self.on_update is not None:
            self.on_update()
        steps = ingest.max_steps if memory else 2
        texts = {key: plain_text(message) for key, seq in keys.items()
                 if key in humans and (message := self.store.read_message(scene, seq)) is not None}
        # A message removed by retention since the instruction was built can no longer be cited.
        humans = {key for key in humans if key in texts}
        batch_seqs = {row[0] for row in plan.rows}
        batch_humans = {key for key in humans if keys[key] in batch_seqs}
        entries = {item["entry_seq"] for item in self.effects.effects(scene, plan.effects)} if plan.effects else set()
        def adjacent(first: str, second: str) -> bool:
            low, high = sorted((keys[first], keys[second]))
            return next((seq for seq, _, _ in self.jargon.context(scene, low, self._exclude_uids(scene))
                         if seq > low), None) == high

        draft = MemoryDraft(self.memory, scene) if memory else None
        failed_tools = 0
        # One reminder each when the tool rounds run out and when the final JSON cannot be read.
        out_of_steps = corrected = False
        cancelled = None
        try:
            async with asyncio.timeout(ingest.timeout_seconds if memory else None) as deadline:
                rounds = 0
                reserve = min(45.0, ingest.timeout_seconds / 4) if memory else 0
                while True:
                    finishing = draft is not None and (out_of_steps or corrected)
                    async with self._model_slot(scene, deadline):
                        # Slot waits move the deadline. Only bound tool work after admission.
                        cutoff = deadline.when() - reserve if memory and not finishing else None
                        async with asyncio.timeout_at(cutoff):
                            reply = await request_model(self.config, self.store, self.mind, conversation,
                                                        [] if finishing else tools, scene=scene,
                                                        role="upkeep", quick=True, notify=self.on_update)
                    conversation.append(reply.message)
                    if reply.tool_calls:
                        if finishing:
                            raise ValueError("整理收尾仍请求工具，不提交本批次")
                        was_closed = draft is not None and draft.lookup_closed
                        rounds += 1
                        if rounds >= steps and out_of_steps:
                            raise RuntimeError(f"upkeep kept calling tools after {steps} rounds")
                        for call in reply.tool_calls:
                            if rounds >= steps:
                                content = "整理的工具次数用完了，这次没有执行。"
                            else:
                                content, failed = await self._tool(call.name, call.arguments, begun, draft)
                                failed_tools += failed
                            conversation.append({"role": "tool", "tool_call_id": call.id, "content": content})
                        if draft is not None:
                            remaining = deadline.when() - asyncio.get_running_loop().time()
                            draft.end_round(short_on_time=remaining <= 2 * reserve)
                            begun.memory_job["details"].update(lookup_rounds=draft.lookup_rounds,
                                                               lookup_tokens_estimate=draft.lookup_tokens)
                            # Leave a write opportunity after the last lookup, then request only the result.
                            if draft.lookup_closed and not was_closed and rounds + 1 < steps and remaining > reserve:
                                conversation.append({"role": "user", "content":
                                    "停止查档。只根据完整读过的原文或新事实完成必要写入，无需修改就直接返回 JSON。"})
                            elif draft.lookup_closed:
                                out_of_steps = True
                        if rounds >= steps or out_of_steps:
                            out_of_steps = True
                            conversation.append({"role": "user", "content": "工具次数用完了，现在只输出整理结果的 JSON 对象。"})
                        continue
                    if draft is not None and draft.unresolved:
                        raise ValueError("存在未完整读取原文的覆盖请求，不提交本批次")
                    try:
                        results, dropped = parse_results(reply, batch_humans,
                                                         texts, entries, jargon_humans=humans, positions=keys,
                                                         known_terms={term['term'] for term in plan.meanings}, adjacent=adjacent)
                        covered = {form for item in results['terms'] for form in [item['term'], *item['aliases']]}
                        missing = {term['term'] for term in plan.meanings} - covered
                        if missing and not corrected:
                            raise ValueError(f"terms 缺少已有词条的判断：{sorted(missing)}；证据不足时返回 uncertain")
                        # A known term still without a usable judgment stays pending for a later pass.
                        dropped.extend(f"terms: no judgment for {term!r}" for term in sorted(missing))
                        break
                    except ValueError as error:
                        if corrected:
                            raise
                        corrected = True
                        conversation.append({"role": "user", "content": f"上一条回复没法解析：{error}\n只输出整理结果的 JSON 对象。"})
            if dropped:
                LOG.warning("session upkeep dropped %d result item(s) for %s: %s", len(dropped), scene, dropped)
            # Once validated, finish the commit before a worker shutdown can release its resources.
            commit = asyncio.create_task(self._complete(scene, plan, begun, results, dropped, keys, reply, draft, failed_tools))
            while not commit.done():
                try:
                    await asyncio.shield(commit)
                except asyncio.CancelledError as error:
                    cancelled = error
            commit.result()
        except asyncio.CancelledError as error:
            self._fail(begun, "interrupted", _error_text(error))
            self._failed(scene)
            if self.on_update is not None:
                self.on_update()
            raise
        except Exception as error:
            self._fail(begun, "failed", _error_text(error))
            self._failed(scene)
            if isinstance(error, ModelHTTPError | ModelConnectionError | TimeoutError):
                if self._failures[scene] >= AUTO_RETRIES:
                    self._model_stuck.add(scene)
            else:
                self._model_stuck.discard(scene)
            LOG.exception("session upkeep failed for %s", scene)
        else:
            self._failures.pop(scene, None)
            self._model_stuck.discard(scene)
        if self.on_update is not None:
            self.on_update()

        if cancelled is not None:
            raise cancelled

    def _failed(self, scene: str) -> None:
        self._failures[scene] = self._failures.get(scene, 0) + 1
        self._failed_at[scene] = self.store.now()

    async def _tool(self, name: str, arguments: dict, begun: Begun, draft: MemoryDraft | None) -> tuple[str, int]:
        if name != "memory" or draft is None:
            return f"整理时只能用 memory 工具，{name} 没有执行。", 0
        details = arguments
        if arguments.get("action") == "write":
            details = {key: arguments.get(key) for key in ("action", "path", "reason")}
            content = arguments.get("content")
            details["content_chars"] = len(content) if isinstance(content, str) else None
        error_text = None
        try:
            content = await draft.execute(arguments)
        except Exception as error:
            error_text = _error_text(error)[:500]
            content = f"memory 失败：{error_text}"
        job = begun.memory_job
        job["details"]["tools"].append({"name": name, "arguments": details, "result": content[:500], "error": error_text})
        self.memory.jobs.details(job)
        return content, int(error_text is not None)

    async def _complete(self, scene: str, plan: Plan, begun: Begun, results: dict, dropped: list[str],
                        keys: dict[str, int], reply: ModelReply, draft: MemoryDraft | None, failed_tools: int) -> None:
        response = {"message": reply.message, "finish_reason": reply.finish_reason, "dropped": dropped}
        job = begun.memory_job
        written = []
        if draft is not None:
            for operation, result in await draft.commit():
                written.append(result["path"])
                job["details"]["writes"].append({
                    "path": result["path"], "action": operation["action"], "changed_at": result.get("changed_at"),
                    "reason": operation["reason"],
                    "before_chars": None if result.get("before") is None else len(result["before"]),
                    "after_chars": None if result.get("after") is None else len(result["after"])})
            # Failed memory calls went back to the model as results; the pass still completes.
            job["details"]["result"] = {"summary": reply.text[:2000], "write_count": len(written),
                                        "failed_tools": failed_tools}
            self.memory.jobs.status(job, "complete")
        if begun.batch is not None:
            self.learning.response(begun.batch, response, None, None)
            # Learning switched off while the pass ran keeps what it found for review.
            settings = self.scenes[scene].learning
            auto_adopt = settings is not None and settings.auto_adopt
            candidates = []
            vectors = self.expression_service is not None and scene in self.expression_service.clients
            existing = (self.learning.expressions(scene, status=None, limit=500, offset=0)["items"]
                        if results["expressions"] and not vectors else [])
            for item in results["expressions"]:
                seqs = [keys[key] for key in item["sources"]]
                situation = next((old["situation"] for old in existing if old["status"] != "rejected"
                                  and old["style"] == item["style"]
                                  and overlap(old["situation"], item["situation"]) >= SAME_SITUATION), item["situation"])
                candidates.append((situation, item["style"], seqs))
            if self.expression_service is None:
                self.learning.complete(begun.batch, candidates, auto_adopt=auto_adopt)
            else:
                await self.expression_service.complete(scene, begun.batch, candidates, auto_adopt=auto_adopt,
                                                       same_situation=SAME_SITUATION_VECTOR)
        if begun.discovery is not None:
            self.jargon.response(begun.discovery, response, None, None)
            proposals = []
            existing = {term['term']: term for term in plan.meanings}
            for item in results['terms']:
                term = existing.get(item['term'])
                evaluated = max([plan.through or 0, term['last_evaluated_seq'] if term else 0,
                                 *(term['sample_seqs'] if term else []),
                                 *(keys[e[key]] for e in item['evidence'] for key in ('message_id', 'term_message_id'))])
                evidence = [{**e, 'seq': keys[e['message_id']], 'term_seq': keys[e['term_message_id']]}
                            for e in item['evidence']]
                proposals.append({**item, 'evidence': evidence, 'evaluated_seq': evaluated})
            excluded = self._exclude_uids(scene)
            call_id = begun.discovery

            def discover():
                with Store(self.config.database, now=self.store.now) as store:
                    JargonStore(store).complete_discovery(call_id, proposals, exclude_uids=excluded)
            await finish_file_operation(discover)
        if begun.effect_call is not None:
            self.effects.response(begun.effect_call, response, None, None)
            # Samples the reply left out stay unjudged on this call.
            self.effects.complete(begun.effect_call, results["effects"])
        if written and self.memory.summarizer is not None:
            async with self.memory.write_lock(scene):
                job["details"]["summaries"] = await self.memory.summarizer.refresh_after_writes(scene, written)
            self.memory.jobs.details(job)


_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.S)


def parse_results(reply: ModelReply, humans: set[str], texts: dict[str, str],
                  entries: set[int], *, positions: dict[str, int] | None = None,
                  known_terms: set[str] | None = None,
                  jargon_humans: set[str] | None = None,
                  adjacent: Callable[[str, str], bool] | None = None) -> tuple[dict, list[str]]:
    """The final upkeep reply and the reasons for each item dropped from it.

    Only a reply that is not a JSON object raises; an item failing a check is dropped and the rest kept.
    Sources must be group members' messages of this pass; ``entries`` are the reply samples asked for.
    """
    text = reply.text.strip()
    fenced = _FENCE.match(text)
    try:
        value = json.loads(fenced.group(1) if fenced else text, parse_constant=_reject_constant)
    except (json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"Invalid upkeep result: {error}; response fragment: {reply.text[:500]!r}") from error
    if not isinstance(value, dict):
        raise ValueError(f"Invalid upkeep result: expected a JSON object; response fragment: {reply.text[:500]!r}")
    dropped: list[str] = []
    checks = {"expressions": lambda item: _expression(item, humans),
              "terms": lambda item: _term(item, humans if jargon_humans is None else jargon_humans, texts, positions or {key: i for i, key in enumerate(texts)},
                                           known_terms or set(), adjacent),
              "effects": lambda item: _effect(item, entries)}
    results: dict = {}
    for name, check in checks.items():
        items = value.get(name, [])
        if not isinstance(items, list):
            dropped.append(f"{name}: not an array")
            items = []
        if len(items) > MAX_ITEMS:
            dropped.append(f"{name}: kept the first {MAX_ITEMS} of {len(items)}")
            items = items[:MAX_ITEMS]
        kept = []
        for index, item in enumerate(items):
            try:
                if not isinstance(item, dict):
                    raise ValueError("not an object")
                kept.append(check(item))
            except ValueError as error:
                dropped.append(f"{name}[{index}]: {error}")
        if name == 'terms':
            unique, forms = {}, set()
            for item in sorted(kept, key=lambda item: -len(item['aliases'])):
                if forms.intersection([item['term'], *item['aliases']]):
                    dropped.append(f"terms: duplicate term {item['term']!r}, kept the first")
                else:
                    unique[item['term']] = item
                    forms.update([item['term'], *item['aliases']])
            kept = list(unique.values())
        results[name] = kept
    effects: dict[int, tuple[str, str]] = {}
    for entry, reaction, reason in results["effects"]:
        if entry in effects:
            dropped.append(f"effects: entry_seq {entry} given twice, kept the first")
        else:
            effects[entry] = (reaction, reason)
    results["effects"] = effects
    return results, dropped


def _sources(item: dict, allowed: set[str]) -> list[str]:
    sources = item.get("sources")
    if not isinstance(sources, list):
        raise ValueError("sources must be a list")
    keys = [key for key in dict.fromkeys(map(str, sources)) if key in allowed]
    if not keys:
        raise ValueError(f"no source is a group member's message of this pass: {sources!r}")
    return keys


def _expression(item: dict, humans: set[str]) -> dict:
    for name in ("situation", "style"):
        if not isinstance(item.get(name), str) or not item[name].strip():
            raise ValueError(f"{name} must be nonblank text")
    return {"situation": item["situation"], "style": item["style"], "sources": _sources(item, humans)}


def _term(item: dict, humans: set[str], texts: dict[str, str], positions: dict[str, int],
          known_terms: set[str], adjacent: Callable[[str, str], bool] | None) -> dict:
    term = item.get('term')
    if not isinstance(term, str) or not term.strip():
        raise ValueError('term must be nonblank text')
    term = term.strip()
    classification = item.get('classification')
    if not isinstance(classification, str) or classification not in {'special', 'ordinary', 'uncertain'}:
        raise ValueError('classification must be special, ordinary or uncertain')
    result = {'term': term, 'classification': classification}
    for name in ('group_meaning', 'ordinary_meaning', 'difference', 'usage_condition'):
        value = item.get(name)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f'{name} must be nonblank text or null')
        result[name] = value
    if classification == 'special' and any(result[key] is None for key in ('group_meaning', 'difference', 'usage_condition')):
        raise ValueError('special usage needs group_meaning, difference and usage_condition')
    aliases = item.get('aliases', [])
    if not isinstance(aliases, list) or any(not isinstance(alias, str) or not alias.strip() for alias in aliases):
        raise ValueError('aliases must be nonblank strings')
    aliases = list(dict.fromkeys(alias.strip() for alias in aliases if alias.strip() != term))
    raw = item.get('evidence')
    if not isinstance(raw, list):
        raise ValueError('evidence must be a list')
    evidence, seen = [], set()
    ordered = sorted(humans, key=positions.__getitem__)
    for source in raw:
        if not isinstance(source, dict):
            raise ValueError('evidence must contain objects')
        key, quote, kind = source.get('message_id'), source.get('quote'), source.get('kind')
        anchor = source.get('term_message_id', key)
        episode = source.get('episode')
        if not isinstance(key, str) or not isinstance(anchor, str) or key not in humans or anchor not in humans:
            raise ValueError('evidence must cite supplied human messages of this scene')
        if not isinstance(quote, str) or not quote.strip() or quote not in texts[key]:
            raise ValueError('evidence quote must occur verbatim in its source')
        if not isinstance(kind, str) or kind not in {'definition', 'correction', 'usage'}:
            raise ValueError('evidence kind must be definition, correction or usage')
        if not isinstance(episode, str) or not episode.strip():
            raise ValueError('evidence needs an episode identifying its independent conversation')
        if kind == 'usage':
            if anchor != key or not any(contains(form, quote) for form in [term, *aliases]):
                raise ValueError('usage quote must contain the term or an evidenced alias')
        elif not (contains(term, texts[anchor]) and (key == anchor or
                  (adjacent(key, anchor) if adjacent is not None else abs(ordered.index(key) - ordered.index(anchor)) <= 1))):
            raise ValueError('definition/correction must explain a term in this or an adjacent human message')
        if key not in seen:
            evidence.append({'message_id': key, 'quote': quote, 'kind': kind,
                             'term_message_id': anchor, 'episode': episode})
            seen.add(key)
    if term not in known_terms and not any(contains(term, texts[key]) for key in humans):
        raise ValueError('term must occur in a supplied human message')
    if classification == 'special' and not (
            any(e['kind'] in {'definition', 'correction'} for e in evidence)
            or len({e['episode'] for e in evidence}) >= 2):
        raise ValueError('special usage needs an explicit explanation or two independent episodes')
    for alias in aliases:
        if not any(e['kind'] in {'definition', 'correction'} and contains(alias, e['quote'])
                   and contains(term, texts[e['term_message_id']]) for e in evidence):
            raise ValueError(f'alias {alias!r} needs an explicit shared-reference explanation')
    result.update(aliases=aliases, evidence=evidence)
    return result


def _effect(item: dict, entries: set[int]) -> tuple[int, str, str]:
    entry, reaction, reason = item.get("entry_seq"), item.get("reaction"), item.get("reason")
    if type(entry) is not int or entry not in entries:
        raise ValueError(f"entry_seq is not a sample of this pass: {entry!r}")
    if reaction not in REACTIONS:
        raise ValueError(f"reaction is not one of {list(REACTIONS)}: {reaction!r}")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be nonblank text")
    return entry, reaction, reason


def runner_fork(runner, store: Store) -> Fork:
    """Snapshots of one runner's chat request, taken only while no turn is open."""
    async def fork(scene: str) -> tuple[list[dict], list[dict]] | None:
        if runner.execution.locked():
            return None
        async with runner.execution:
            if await store.call(store.has_open_turn, scene):
                return None
            return await runner.chat.upkeep_fork()
    return fork


@asynccontextmanager
async def open_session_upkeep(config: SharedConfig, store: Store, mind: ChatModel, *,
                              memory: MemoryService | None = None,
                              expression_service: ExpressionService | None = None,
                              slots: ModelSlots | None = None) -> AsyncIterator[SessionUpkeep]:
    upkeep = SessionUpkeep(config, store, mind, memory=memory, expression_service=expression_service, slots=slots)
    try:
        yield upkeep
    finally:
        await upkeep.close()


def upkeep_parts(upkeep: SessionUpkeep) -> dict[str, UpkeepPart | None]:
    """The runtime's ingestor, learning, jargon and reply_effects views of one upkeep."""
    return {"ingestor": UpkeepPart(upkeep, "memory") if upkeep.memory_enabled else None,
            "learning": UpkeepPart(upkeep, "expressions"), "jargon": UpkeepPart(upkeep, "jargon"),
            "reply_effects": UpkeepPart(upkeep, "effects")}


class UpkeepPart:
    """The per-part view the panel and runtime use: scenes, state, request and retry."""

    def __init__(self, upkeep: SessionUpkeep, part: str):
        self.upkeep = upkeep
        self.part = part

    @property
    def scenes(self) -> tuple[str, ...]:
        return tuple(sorted(self.upkeep.parts[self.part]))

    @property
    def errors(self) -> dict[str, BaseException]:
        return self.upkeep.errors

    @property
    def jobs(self):
        return self.upkeep.memory.jobs

    @property
    def on_update(self) -> Callable[[], None] | None:
        return self.upkeep.on_update

    @on_update.setter
    def on_update(self, value: Callable[[], None] | None) -> None:
        self.upkeep.on_update = value

    @property
    def connected_since(self) -> Callable[[], float | None]:
        return self.upkeep.connected_since

    @connected_since.setter
    def connected_since(self, value: Callable[[], float | None]) -> None:
        self.upkeep.connected_since = value

    def add_scene(self, scene: str) -> None:
        self.upkeep.enable(scene, self.part)

    async def remove_scene(self, scene: str) -> None:
        await self.upkeep.disable(scene, self.part)

    def start(self) -> None:
        self.upkeep.start()

    async def close(self) -> None:
        await self.upkeep.close()

    def wake(self, scene: str) -> None:
        self.upkeep.wake(scene)

    def request(self, scene: str) -> None:
        self.upkeep.request(scene, self.part)

    def retry(self, scene: str, call_id: int | None = None):
        self.upkeep.retry(scene, self.part, call_id)
        if self.part == "memory":
            return self.upkeep.memory.jobs.latest(scene)
        return None

    def state(self, scene: str) -> dict:
        upkeep = self.upkeep
        if scene not in upkeep.parts[self.part]:
            raise ValueError(f"{self.part} upkeep is not configured for scene {scene!r}")
        error = upkeep.errors.get(scene)
        common = {"scene": scene, "running": upkeep.running(scene),
                  "worker_error": None if error is None else _error_text(error)}
        if self.part == "expressions":
            return {**common, "after_seq": upkeep.learning.state(scene)["after_seq"],
                    "latest": upkeep.learning.latest(scene)}
        if self.part == "jargon":
            cursor = upkeep.jargon.state(scene)
            return {**common, "start_seq": cursor["start_seq"], "after_seq": cursor["after_seq"],
                    "latest": upkeep.jargon.latest(scene)}
        if self.part == "effects":
            return {**common, "open": len(upkeep.effects.open_effects(scene)),
                    "waiting": len(upkeep.effects.waiting(scene)), "latest": upkeep.effects.latest_call(scene),
                    "requested_retry": upkeep._effect_retry.get(scene)}
        return {**common, **upkeep.memory.jobs.view(scene)}
