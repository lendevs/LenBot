"""Scene wake selection, burst timing and persisted pending opportunities."""

import asyncio
import copy
import logging
import math
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from string import Template
from typing import Literal
from zoneinfo import ZoneInfo

from .session import Chat
from .freshness import topic_freshness
from .declarations import AttentionArguments, Declared, Intent, apply_pulse_matches, declare, match_message, next_due, persisted, tick
from .disposition import Disposition, allows
from .pulse import PULSE_BYPASS, PULSE_CHANNELS, PulseModel, PulseVerdict, pulse_prompt, request_pulse, shares_connection
from .recap import estimate_content, estimate_request
from .scene_control import SceneControlArguments, TemporaryQuiet, require_control
from ..models.client import ChatModel
from ..models.limits import BUDGET_CACHE_SECONDS, LimitReached, SpeechLimitReached, speech_quota
from ..configuration.chat import Attention
from ..platform.delivery import report_parts, split_expression
from ..platform.messages import ChatMessage, Segment, plain_text
from ..platform.onebot_messages import parse_message
from ..learning.reply_effect_store import ReplyEffectStore
from .proactive import ProactiveStore, idle_text
from .quiet import next_quiet_start, quiet_period
from .schedule import effective_settings, check_creation, platform_role, wake_text
from ..plugins.store import PluginStore
from ..runtime.logs import log_context, log_event
from .schedule_store import ScheduleStore
from ..prompt_files import read_prompt
from ..persona.profile import Persona
from ..tools.external_tools import ExternalTool
from ..tools.skills import Skill
from ..work.store import TaskStore


logger = logging.getLogger(__name__)

Channel = Literal["direct", "named", "attention", "focus", "ambient", "explore"]
# How the group took the bot's recent interjections stretches the interval before the next one.
EFFECT_VALUES = {"agree": 1.0, "continue": 1.0, "negative": -1.0, "unrelated": -1.0}
EFFECT_SAMPLES = 10
EFFECT_WINDOW_SECONDS = 3 * 86400
EFFECT_HALF_LIFE_SECONDS = 86400
EFFECT_FLOOR = 0.5
# Welcomed interjections shorten the interval by at most a fifth; disliked ones may double it.
EFFECT_CEILING = 1.25
PRIORITY = {"direct": 0, "focus": 1, "named": 2, "attention": 3, "ambient": 4, "explore": 5}
REACTIONS = {"哈哈", "哈哈哈", "草", "6", "笑死", "啊", "哦", "嗯", ""}
# Segments that carry no verbal text on their own; pure sticker/image turns without text do not consume focus.
STICKER_SEGMENTS = frozenset({"image", "face", "mface", "marketface", "sticker", "text"})
# Short meaningless backchannels that should not consume a focus follow-up window when not addressing the bot.
FOCUS_FILLERS = frozenset({"嗯", "哦", "噢", "啊", "呃", "额", "哈", "呵", "哇", "草", "艹", "6", "啧", "哈哈", "哈哈哈", "笑死"})
# After the host was down or chat turns failed at the model, joining in looks only at this much recent chat.
CATCH_UP_SECONDS = 300


def wake_channel(*, scheduled: bool, notices: bool, events: bool, audio: bool, pending: str | None) -> str:
    """The channel a turn is recorded under. An @ that also carries task results, plugin events or
    audio is still a direct turn, so usage stats count it as @ (the other sources stay in channels)."""
    if scheduled:
        return "schedule"
    if pending == "direct":
        return "direct"
    return ("task" if notices else "plugin" if events else "audio" if audio
            else pending if pending else "resume")


@dataclass(frozen=True)
class WakeVerdict:
    woke: bool
    channel: Channel | None
    reason: str
    # Below 1 when recent reactions to interjections stretch the interval before the next one.
    effect_factor: float | None = None


@dataclass
class PendingWake:
    channel: Channel
    first_at: float
    keywords: list[str] = field(default_factory=list)
    # A random exploration draw stays on the wake when a rule later takes over its channel.
    explored: bool = False
    # Who offered it by calling, naming or following up on the bot; answering them opens their next follow-up.
    people: list[str] = field(default_factory=list)


@dataclass
class AttentionState:
    # When the bot last spoke here, and the mind entry of the last expression taken in.
    spoke_at: float | None = None
    spoke_through: int = 0
    # Whose next message wakes the bot without an @, keyed to when the bot answered. Each is used once.
    followups: dict[str, float] = field(default_factory=dict)
    # An interjection still waiting for someone to take it up.
    interjected_at: float | None = None
    ambient_last_at: float | None = None
    pulse_through: int = 0
    pulse_last_at: float | None = None
    # Interjections in a row nobody took up and looks at the chat that ended silent; each doubles the interval.
    silence_level: int = 0
    keyword_last: dict[str, float] = field(default_factory=dict)
    pending: PendingWake | None = None
    quiet_notice_until: float | None = None
    limit_notice_until: float | None = None
    temporary_quiet: TemporaryQuiet | None = None
    # Operator switch from the panel: no turns until turned back on, without an end time.
    paused: bool = False
    # Panel switch closing the scene: no turns, and plugins and commands stay silent; messages are still stored.
    closed: bool = False
    declared: Declared | None = None
    disposition: Disposition | None = None
    # A turn allowed to use the direct reserve (an @, reply, reminder or task result) was cut
    # off by the speech limit; its resume keeps that right instead of queuing as ambient talk.
    resume_reserve: bool = False

    @property
    def off(self) -> bool:
        """No turns: chat paused, or the scene closed."""
        return self.paused or self.closed

    def offer(self, wake: PendingWake) -> None:
        if self.pending is None:
            self.pending = wake
            return
        words = sorted(set(self.pending.keywords + wake.keywords))
        people = list(dict.fromkeys(self.pending.people + wake.people))
        explored = self.pending.explored or wake.explored
        if PRIORITY[wake.channel] < PRIORITY[self.pending.channel]:
            self.pending = wake
        elif wake.channel == self.pending.channel:
            self.pending.first_at = min(self.pending.first_at, wake.first_at)
        self.pending.keywords = words
        self.pending.people = people
        self.pending.explored = explored

    def answered(self) -> None:
        """Someone called or named the bot: joining in is welcome again."""
        self.silence_level = 0
        self.interjected_at = None


ATTENTION_FIELDS = {item.name for item in fields(AttentionState)}
PENDING_FIELDS = {item.name for item in fields(PendingWake)}


@dataclass
class PulseSample:
    mode: Literal['shadow', 'active']
    channel: str | None
    through: int
    message_by_id: dict[str, ChatMessage]
    verdict: PulseVerdict | None


def is_direct(message: ChatMessage) -> bool:
    return not message.is_self and (message.scene.split(":", 2)[1] == "private" or message.mentions_bot)


def addressed_to_others(message: ChatMessage, bot_id: str) -> bool:
    """A message that replies to or @-mentions someone else and not the bot; @all counts as the whole group."""
    if message.mentions_bot:
        return False
    return message.reply_to is not None or any(
        segment.type == "mention" and segment.data["user"] not in {"all", bot_id} for segment in message.segments)


def open_for_ambient(state: AttentionState) -> bool:
    """A random exploration wake still yields to the interjection rule."""
    return state.pending is None or state.pending.channel == 'explore'


def is_focus_noise(message: ChatMessage) -> bool:
    """Pure stickers/images without effective text, or trivial fillers not addressing the bot."""
    if is_direct(message):
        return False
    text = plain_text(message).strip()
    effective = re.sub(r"\[表情\]", "", text).strip(" \t\r\n?？!！。~～….,，、")
    if not effective:
        return all(segment.type in STICKER_SEGMENTS for segment in message.segments)
    return effective in FOCUS_FILLERS


def worth_joining(message: ChatMessage, config: Attention, bot_id: str) -> bool:
    """Something to join in on: text beyond a bare reaction, from a member, not addressed to someone else."""
    return (not message.is_self and message.sender.uid not in config.other_bot_ids
            and not addressed_to_others(message, bot_id)
            and re.sub(r"\[表情\]", "", plain_text(message)).strip().strip(" ?？!！。~") not in REACTIONS)


class SceneRunner:
    def __init__(self, chat: Chat, emit: Callable[[dict], None], *,
                 ready_for_turn: Callable[[bool], Awaitable[bool]] | None = None,
                 connected_since: Callable[[], float | None] = lambda: None):
        self.execution = asyncio.Lock()
        self.chat = chat
        self.connected_since = connected_since
        self.started_at = chat.now()
        self.now = chat.now
        self.store, self.config = chat.store, chat.config
        self.settings = self.config.attention
        self.emit = emit
        self.random = random.Random()
        self.changed = asyncio.Event()
        self.closing = False
        self.ready_for_turn = ready_for_turn
        self.own_ids = self.store.own_ids(self.config.scene)
        self.proactive = None if self.config.proactive is None else ProactiveStore(self.store)
        self.keywords = self.wake_words()
        self.turn_people: list[str] = []
        self.pulse_model: ChatModel | None = None
        saved = self.store.load_attention(self.config.scene)
        if saved is None:
            self.state = AttentionState()
        else:
            # A saved state may still hold fields that are no longer kept.
            saved = {key: value for key, value in saved.items() if key in ATTENTION_FIELDS}
            if saved.get("pending") is not None:
                saved["pending"] = PendingWake(**{key: value for key, value in saved["pending"].items()
                                                  if key in PENDING_FIELDS})
            if saved.get("temporary_quiet") is not None:
                saved["temporary_quiet"] = TemporaryQuiet(**saved["temporary_quiet"])
            if saved.get('declared') is not None:
                saved['declared'] = Declared.load(saved['declared'])
            if saved.get('disposition') is not None:
                saved['disposition'] = Disposition(**saved['disposition'])
            self.state = AttentionState(**saved)
        restored = copy.deepcopy(self.state)
        restored.followups.pop("*", None)
        attention_enabled = self.attention_enabled(chat.persona)
        self.enforcing = attention_enabled and self.settings.declarations.mode == 'enforce'
        restored.declared = restored.declared or Declared() if attention_enabled else None
        if self.settings.disposition is None:
            restored.disposition = None
        self.expire_attention(restored, self.now())
        if restored.pending is not None:
            channel = restored.pending.channel
            disabled = (self.settings.only_direct and channel != "direct"
                        or channel == 'explore' and self.settings.explore_probability == 0
                        or channel == "focus" and self.settings.focus_seconds == 0
                        or channel == 'attention' and not self.enforcing)
            eligible = (channel == 'attention' and bool(restored.declared and restored.declared.matches)
                        or self.store.last_pending_arrival(self.config.scene, self.settings.other_bot_ids) is not None)
            if disabled or not eligible:
                restored.pending = None
        if restored.spoke_through == 0:
            # Expressions from before this state was kept open no follow-ups.
            last = self.store.last_expression(self.config.scene)
            if last is not None:
                restored.spoke_through, restored.spoke_at = last
        if saved is None:
            for _, message, at in self.store.pending_messages(self.config.scene):
                self.offer_message(restored, message, at)
            # An empty state also records that older input was already considered.
            self.store.save_attention(self.config.scene, persisted(restored))
            self.state = restored
        else:
            self.save_state(restored)
        if self.state.paused or self.state.closed:
            PluginStore(self.store).clear_pending_events(self.config.scene)

        self.chat.toolset.scene_control = self.control
        self.chat.quiet_state = self.quiet_state
        if self.state.declared is not None:
            self.chat.toolset.attention = self.declare
        self.chat.set_external_tools(list(self.chat.toolset.external.values()))
        self.resume = self.chat.restore()
        # Since when the scene is behind: input left from before this start, or a turn that failed at the
        # model. Until a turn gets a model reply, joining in looks only at the last CATCH_UP_SECONDS.
        left = [at for _, _, at in self.store.pending_messages(self.config.scene)
                if at is not None and at < self.started_at]
        self.behind_since: float | None = min(left, default=None)

    def wake_words(self) -> tuple[str, ...]:
        persona = self.chat.persona
        return tuple(dict.fromkeys(word.strip().casefold() for word in
            [persona.name, *persona.aliases, *self.config.persona_aliases, *self.settings.keywords]))

    def apply_attention_settings(self) -> None:
        state = copy.deepcopy(self.state)
        wake = state.pending
        if wake is not None and (
            self.settings.only_direct and wake.channel != 'direct'
            or wake.channel == 'focus' and self.settings.focus_seconds == 0
            or wake.channel == 'explore' and self.settings.explore_probability == 0
        ):
            state.pending = None
        now = self.now()
        self.clear_quiet_wake(state, now, self.quiet_period(now))
        self.save_state(state)
        self.changed.set()

    def attention_enabled(self, persona: Persona) -> bool:
        return (self.settings.declarations is not None
                and (persona.tools == 'all' or 'attention' in persona.tools))

    def adopt_persona(self, persona: Persona, skills: tuple[Skill, ...], external_tools: list[ExternalTool]) -> None:
        """Run the next turn as ``persona``; caller owns ``execution`` and has updated the scene config."""
        attention_enabled = self.attention_enabled(persona)
        previous = self.chat.toolset.attention
        self.chat.toolset.attention = self.declare if attention_enabled else None
        try:
            self.chat.adopt_persona(persona, skills, external_tools)
        except Exception:
            self.chat.toolset.attention = previous
            raise
        self.enforcing = attention_enabled and self.settings.declarations.mode == 'enforce'
        state = copy.deepcopy(self.state)
        state.declared = (state.declared or Declared()) if attention_enabled else None
        if state.pending is not None and state.pending.channel == 'attention' and not self.enforcing:
            state.pending = None
        self.save_state(state)
        self.keywords = self.wake_words()
        self.changed.set()

    def quiet_period(self, now: float) -> tuple[float, float] | None:
        if self.state.off:
            return now, math.inf
        configured = quiet_period(self.settings.quiet_hours, self.config.timezone, now)
        temporary = self.state.temporary_quiet
        if temporary is None or not temporary.started <= now < temporary.until:
            return configured
        if configured is None:
            return temporary.started, temporary.until
        return min(configured[0], temporary.started), max(configured[1], temporary.until)

    def quiet_direct(self, now: float) -> str:
        if self.state.off:
            return 'defer'
        configured = quiet_period(self.settings.quiet_hours, self.config.timezone, now)
        mode = 'allow' if configured is None else self.settings.quiet_hours.direct
        temporary = self.state.temporary_quiet
        if temporary is not None and temporary.started <= now < temporary.until and temporary.direct == 'defer':
            return 'defer'
        return mode

    def quiet_state(self) -> dict:
        """Live temporary quiet and configured daily quiet_hours state for the model's turn context."""
        now = self.now()
        state: dict = {}
        temporary = self.state.temporary_quiet
        if temporary is not None and temporary.started <= now < temporary.until:
            state['temporary_quiet'] = {
                'until': temporary.until,
                'remaining_seconds': max(0, int(temporary.until - now)),
                'direct': temporary.direct,
                'requester': temporary.requester,
            }
        configured = quiet_period(self.settings.quiet_hours, self.config.timezone, now)
        if configured is not None:
            state['quiet_hours'] = {
                'start': self.settings.quiet_hours.start.strftime('%H:%M'),
                'end': self.settings.quiet_hours.end.strftime('%H:%M'),
                'until': configured[1],
                'direct': self.settings.quiet_hours.direct,
            }
        return state

    def control_state(self) -> dict:
        now = self.now()
        period = self.quiet_period(now)
        return {'scene': self.config.scene, 'timezone': self.config.timezone,
                'attention': self.settings.model_dump(mode='json'),
                'temporary_quiet': None if self.state.temporary_quiet is None else asdict(self.state.temporary_quiet),
                'paused': self.state.paused,
                'closed': self.state.closed,
                'quiet_until': None if period is None or self.state.off else period[1],
                'direct': self.quiet_direct(now),
                'scope': Template(read_prompt('next_scene_control.md')).substitute(scene=self.config.scene).strip()}

    def focus_state(self) -> dict:
        """Persistent intents and the wrap-up state in effect now, for the panel."""
        now = self.now()
        persona = self.chat.persona
        declared, disposition = self.state.declared, self.state.disposition
        return {'scene': self.config.scene,
                'declarations': None if self.settings.declarations is None else self.settings.declarations.mode,
                'disposition': None if self.settings.disposition is None else self.settings.disposition.mode,
                'persona_allows': persona.tools == 'all' or 'attention' in persona.tools,
                'persona': persona.id,
                'intents': [] if declared is None else [
                    {'id': intent.id, 'reason': intent.reason, 'match': intent.match,
                     'created': intent.created, 'until': intent.until,
                     'when': [{key: value for key, value in condition.items() if key != 'chain'}
                              for condition in intent.conditions]}
                    for intent in declared.intents if intent.until > now],
                'wrap_up': (None if disposition is None or disposition.until <= now
                            else {'state': disposition.state, 'people': disposition.people,
                                  'until': disposition.until})}

    def drop_intent(self, identifier: str) -> dict:
        """Cancel one intent from the panel, as the attention tool's drop would."""
        state, now = copy.deepcopy(self.state), self.now()
        self.expire_attention(state, now)
        if state.declared is None:
            raise ValueError('本群没有开启持续关注')
        intent = state.declared.find(identifier)
        state.declared.intents.remove(intent)
        state.declared.matches = [match for match in state.declared.matches if match['intent'] != intent.id]
        self.expire_attention(state, now)
        self.save_state(state)
        self.changed.set()
        self.chat.notify()
        log_event(logger, 'attention_intent', action='drop', id=intent.id, source='panel', at=now)
        return self.focus_state()

    def chat_status(self) -> dict:
        """Whether the Bot may speak here unprompted now, and when that next changes without an event."""
        now = self.now()
        if self.state.closed:
            return {'status': 'closed', 'changes_at': None}
        if self.state.paused:
            return {'status': 'paused', 'changes_at': None}
        period = self.quiet_period(now)
        if period is not None and period[0] <= now < period[1]:
            return {'status': 'quiet', 'changes_at': period[1]}
        held = speech_quota(self.store, self.config).until(direct=False)
        if held is not None:
            return {'status': 'limited', 'changes_at': held}
        return {'status': 'chatting',
                'changes_at': next_quiet_start(self.settings.quiet_hours, self.config.timezone, now)}

    def set_temporary_quiet(self, seconds: float | None, direct: Literal["allow", "defer"], requester: str | None) -> dict:
        now = self.now()
        state = copy.deepcopy(self.state)
        state.temporary_quiet = (None if seconds is None else
                                 TemporaryQuiet(now, now + seconds, direct, requester))
        self.clear_quiet_wake(state, now, None if seconds is None else (now, now + seconds))
        self.save_state(state)
        self.changed.set()
        self.chat.notify()
        return self.control_state()

    def hold_quiet(self, requester: str, seconds: float | None, direct: Literal["allow", "defer"]) -> dict:
        """A temporary quiet its holder renews while something lasts: it replaces its own, one already over or
        a shorter one, keeps a longer one set by someone else, and lifting clears only its own."""
        now = self.now()
        current = self.state.temporary_quiet
        held = current is not None and current.requester == requester
        if seconds is None:
            return self.set_temporary_quiet(None, 'allow', None) if held else self.control_state()
        if current is not None and not held and current.until >= now + seconds:
            return self.control_state()
        return self.set_temporary_quiet(seconds, direct, requester)

    def _save_control_state(self, state: dict | None) -> None:
        if state is not None:
            self.store.save_attention(self.config.scene, state)
        PluginStore(self.store).clear_pending_events(self.config.scene)

    async def set_closed(self, closed: bool) -> dict:
        """Close or reopen this scene; the chat switch keeps its value for when it reopens.
        Closing ends a running turn at the step it is in."""
        state = copy.deepcopy(self.state)
        state.closed = closed
        # Reopening does not answer what was said while closed; it stays as context, and joining in counts from now.
        state.pending = None
        if not closed:
            state.ambient_last_at = self.now()
        changed = state != self.state
        self.state = state
        if closed:
            self.chat.stop_turn()
        try:
            await self.store.call(self._save_control_state, persisted(state) if changed else None)
        finally:
            self.changed.set()
            self.chat.notify()
        return self.control_state()

    async def set_paused(self, paused: bool) -> dict:
        """Turn chat off or on for this scene; messages are still stored while off.
        Turning off ends a running turn at the step it is in."""
        state = copy.deepcopy(self.state)
        state.paused = paused
        # Turning back on does not answer what was said while off; it stays as context, and joining in counts from now.
        state.pending = None
        if not paused:
            state.ambient_last_at = self.now()
        changed = state != self.state
        self.state = state
        if paused:
            self.chat.stop_turn()
        try:
            await self.store.call(self._save_control_state, persisted(state) if changed else None)
        finally:
            self.changed.set()
            self.chat.notify()
        return self.control_state()

    def control(self, args: SceneControlArguments) -> dict:
        if args.action == 'status':
            return self.control_state()
        require_control(self.store, self.config, args.requester)
        return self.set_temporary_quiet(args.seconds if args.action == 'quiet' else None,
                                        'allow' if args.direct is None else args.direct, args.requester)

    def save_state(self, state: AttentionState) -> None:
        if state != self.state:
            self.store.save_attention(self.config.scene, persisted(state))
            self.state = state

    def expire_attention(self, state: AttentionState, now: float) -> None:
        if state.declared is not None:
            for identifier in state.declared.expire(now):
                log_event(logger, 'attention_intent', action='expired', id=identifier, at=now)
            if state.pending is not None and state.pending.channel == 'attention' and not state.declared.matches:
                state.pending = None
        if state.disposition is not None and state.disposition.until <= now:
            state.disposition = None

    def declare(self, args: AttentionArguments, turn_id: str, call_id: str) -> dict:
        state, now = copy.deepcopy(self.state), self.now()
        self.expire_attention(state, now)
        result = declare(state.declared, args, self.settings.declarations, now,
                         lambda identifier: self.store.find_message(self.config.scene, identifier),
                         source_turn=turn_id, source_call=call_id)
        self.expire_attention(state, now)
        self.save_state(state)
        self.changed.set()
        mode = self.settings.declarations.mode
        log_event(logger, 'attention_intent', **result, mode=mode, turn_id=turn_id, tool_call_id=call_id, at=now)
        return result if mode == 'context' else {**result, 'intents': state.declared.view(now)}

    def local_allows(self, state: AttentionState, channel: str, message: ChatMessage, at: float) -> bool:
        settings = self.settings.disposition
        if settings is None:
            return True
        allowed = allows(state.disposition, channel, message.sender.uid, at)
        log_event(logger, 'attention_local', channel=channel, allowed=allowed, mode=settings.mode,
                  message_id=message.platform_message_id)
        return allowed or settings.mode == 'record'

    def attention_tick(self, state: AttentionState, now: float) -> None:
        self.expire_attention(state, now)
        settings = self.settings.declarations
        if state.declared is None or settings.mode == 'context' or self.settings.only_direct:
            return
        matches = tick(state.declared, now)
        for match in matches:
            log_event(logger, 'attention_candidate', **match, mode=settings.mode)
        if matches and self.enforcing:
            state.offer(PendingWake('attention', now))

    def clear_quiet_wake(self, state: AttentionState, now: float, period: tuple[float, float] | None) -> None:
        wake = state.pending
        if wake is not None and wake.channel != "direct":
            start = next_quiet_start(self.settings.quiet_hours, self.config.timezone, wake.first_at)
            if period is not None or (start is not None and start <= now):
                state.pending = None

    def silence_cap(self) -> int:
        return math.ceil(math.log2(self.settings.ambient_max_interval_seconds)
                         - math.log2(self.settings.ambient_min_interval_seconds))

    def note_own(self, state: AttentionState) -> None:
        """Take in new expressions and open a follow-up for the person each one answered."""
        for entry, message in self.store.own_expressions_after(self.config.scene, state.spoke_through):
            state.spoke_through = entry
            state.spoke_at = message.time if state.spoke_at is None else max(state.spoke_at, message.time)
            if self.settings.focus_seconds <= 0:
                continue
            target_id = message.semantic_reply_to or message.reply_to
            if target_id:
                replied = self.store.find_message(self.config.scene, target_id)
                if replied is not None and not replied.is_self:
                    state.followups[replied.sender.uid] = message.time
            elif self.chat.turn_channels & {'direct', 'focus'} and len(self.turn_people) == 1:
                state.followups[self.turn_people[0]] = message.time

    def settle_followups(self, state: AttentionState, now: float) -> None:
        """Close follow-ups past their window; an interjection nobody took up doubles the next interval."""
        window = self.settings.focus_seconds
        state.followups = {key: at for key, at in state.followups.items() if now <= at + window}
        if state.interjected_at is not None and now > state.interjected_at + window:
            state.interjected_at = None
            state.silence_level = min(state.silence_level + 1, self.silence_cap())

    def followup_of(self, state: AttentionState, message: ChatMessage, at: float) -> str | None:
        """The open follow-up for this sender, if the message can take it up."""
        if (self.settings.focus_seconds <= 0 or addressed_to_others(message, self.config.bot_id)
                or is_focus_noise(message)):
            return None
        opened = state.followups.get(message.sender.uid)
        if opened is not None and opened <= at <= opened + self.settings.focus_seconds:
            return message.sender.uid
        return None

    def catch_followups(self, state: AttentionState) -> None:
        """Messages that arrived after the bot answered, before its answer was taken in, still follow up on it."""
        if not state.followups or self.settings.only_direct or self.quiet_period(self.now()) is not None:
            return
        for _, message, at in self.store.pending_messages(self.config.scene):
            if message.is_self or message.sender.uid in self.settings.other_bot_ids:
                continue
            key = self.followup_of(state, message, at)
            if key is not None and self.local_allows(state, 'focus', message, at):
                del state.followups[key]
                state.interjected_at = None
                state.offer(PendingWake('focus', at, people=[message.sender.uid]))

    def pace_until(self) -> float | None:
        """When the speech pace lets the next message out: up to speech_burst in a row, then one more each
        speech_interval_seconds. None when one may go out now."""
        interval, burst = self.settings.speech_interval_seconds, self.settings.speech_burst
        if interval <= 0:
            return None
        tokens, last = float(burst), None
        for at in speech_quota(self.store, self.config).times:
            if last is not None:
                tokens = min(burst, tokens + (at - last) / interval)
            tokens, last = tokens - 1, at
        if last is None or min(burst, tokens + (self.now() - last) / interval) >= 1:
            return None
        return last + (1 - tokens) * interval

    def offer_message(self, state: AttentionState, message: ChatMessage, at: float) -> WakeVerdict:
        self.expire_attention(state, at)
        self.settle_followups(state, at)
        matches = []
        settings = self.settings.declarations
        if (state.declared is not None and settings.mode != 'context' and not message.is_self
                and message.sender.uid not in self.settings.other_bot_ids and not self.settings.only_direct
                and self.quiet_period(at) is None):
            matches = match_message(state.declared, message, at, pulse_active=self.pulse_active())
            for match in matches:
                log_event(logger, 'attention_candidate', **match, mode=settings.mode)

        def offered(wake: PendingWake, reason: str, factor: float | None = None) -> WakeVerdict:
            previous = None if state.pending is None else state.pending.channel
            state.offer(wake)
            if state.off:
                return WakeVerdict(False, None, '群聊已关闭' if state.closed else '群聊已暂停', factor)
            if self.quiet_period(at) is not None and self.quiet_direct(at) != 'allow':
                return WakeVerdict(False, None, '安静时段，不开启对话回合', factor)
            if previous is not None and PRIORITY[previous] <= PRIORITY[wake.channel]:
                return WakeVerdict(False, None, '本轮已有待处理唤醒', factor)
            return WakeVerdict(True, wake.channel, reason, factor)

        if is_direct(message):
            state.followups.pop(message.sender.uid, None)
            state.answered()
            return offered(PendingWake('direct', at, people=[message.sender.uid]), '直接联系')
        if message.is_self:
            return WakeVerdict(False, None, '自己的消息')
        reply_to_own = message.reply_to is not None and message.reply_to in self.own_ids
        if self.settings.only_direct:
            if (reply_to_own and message.sender.uid not in self.settings.other_bot_ids
                    and not state.off and self.quiet_period(at) is None
                    and not is_focus_noise(message)
                    and TaskStore(self.store).has_waiting_input(self.config.scene)):
                state.followups.pop(message.sender.uid, None)
                state.interjected_at = None
                return offered(PendingWake('focus', at, people=[message.sender.uid]), '回答等待中的任务提问')
            return WakeVerdict(False, None, '只回应直接联系')
        if message.sender.uid in self.settings.other_bot_ids:
            return WakeVerdict(False, None, '来自其他 Bot')
        if self.quiet_period(at) is not None:
            return WakeVerdict(False, None, '群聊已关闭' if state.closed else '群聊已暂停' if state.paused else '安静时段')
        local_blocked = False
        followup = self.followup_of(state, message, at)
        if followup is not None:
            if self.local_allows(state, 'focus', message, at):
                del state.followups[followup]
                state.interjected_at = None
                return offered(PendingWake('focus', at, people=[message.sender.uid]), '接着说')
            local_blocked = True
        text = plain_text(message).casefold()
        words = [word for word in self.keywords if word in text and
                 (word not in state.keyword_last or at >= state.keyword_last[word] + self.settings.keyword_cooldown_seconds)]
        if words:
            state.followups.pop(message.sender.uid, None)
            state.answered()
            return offered(PendingWake('named', at, words, people=[message.sender.uid]), '点名：' + '、'.join(words))
        if matches and self.enforcing:
            if any(state.declared.may_wake(match, at) for match in matches):
                return offered(PendingWake('attention', at), '持续关注条件命中')
            # Held until the intent's rewake window ends; attention_tick then wakes on it.
            log_event(logger, 'attention_candidate_held', intents=[match['intent'] for match in matches],
                      message_id=message.platform_message_id)
        if not state.off and not is_focus_noise(message):
            tasks = TaskStore(self.store)
            if ((reply_to_own and tasks.has_waiting_input(self.config.scene))
                    or (not addressed_to_others(message, self.config.bot_id)
                        and message.sender.uid in tasks.waiting_requesters(self.config.scene))):
                state.followups.pop(message.sender.uid, None)
                state.interjected_at = None
                return offered(PendingWake('focus', at, people=[message.sender.uid]), '回答等待中的任务提问')
        factor = None
        if open_for_ambient(state):
            if worth_joining(message, self.settings, self.config.bot_id):
                factor = self.effect_factor()
                if self.local_allows(state, 'ambient', message, at):
                    log_event(logger, 'attention_ambient', effect_factor=factor, message_id=message.platform_message_id)
                    return offered(PendingWake('ambient', at), '群里有可接的话', factor)
                local_blocked = True
            if state.pending is None and self.settings.explore_probability > 0:
                woke = self.random.random() < self.settings.explore_probability
                log_event(logger, 'attention_explore', woke=woke, probability=self.settings.explore_probability,
                          message_id=message.platform_message_id)
                if woke:
                    return offered(PendingWake('explore', at, explored=True), '随机探索命中', factor)
        if local_blocked:
            reason = '局部收尾不允许'
        elif not open_for_ambient(state):
            reason = '本轮已有待处理唤醒'
        elif addressed_to_others(message, self.config.bot_id):
            reason = '发给别人的消息'
        else:
            reason = '没有可接的话'
        return WakeVerdict(False, None, reason, factor)

    def receive(self, raw: dict, *, ignore_other_scenes: bool = False) -> dict:
        message = parse_message(raw, own_message_ids=set())
        return self.receive_message(message, raw, ignore_other_scenes=ignore_other_scenes)

    def receive_message(self, message: ChatMessage, raw: dict, *, ignore_other_scenes: bool = False,
                        wake: bool = True, plugin_claim: tuple[str, str] | None = None) -> dict:
        """Accept an already parsed message; own replies remain scoped to this scene.

        ``wake=False`` stores a plugin command without offering a wake; it still
        reaches the mind with the next batch.
        """
        if message.bot_id != self.config.bot_id:
            raise ValueError("输入场景或 Bot 账号与隔离实例配置不同")
        if message.scene != self.config.scene:
            if ignore_other_scenes:
                return {"status": "ignored", "scene": message.scene,
                        "platform_message_id": message.platform_message_id}
            raise ValueError("输入场景或 Bot 账号与隔离实例配置不同")
        if message.reply_to is not None:
            if message.reply_to in self.own_ids:
                message.mentions_bot = True
            else:
                # A send receipt may arrive without an own-message event.
                replied = self.store.find_message(message.scene, message.reply_to)
                if replied is not None and replied.is_self:
                    self.own_ids.add(message.reply_to)
                    message.mentions_bot = True
        existing = self.store.find_message(message.scene, message.platform_message_id)
        if existing is not None:
            if existing.is_self and existing.send_status == "sent":
                self.store.attach_echo(message, raw, self.now())
            return {"status": "duplicate", "platform_message_id": message.platform_message_id}
        blocked = message.sender.uid in self.config.permissions.blacklist
        wake = wake and not blocked
        now = self.now()
        state = copy.deepcopy(self.state)
        period = self.quiet_period(now)
        self.clear_quiet_wake(state, now, period)
        if blocked:
            verdict = WakeVerdict(False, None, '黑名单')
        elif not wake:
            verdict = WakeVerdict(False, None, '宿主命令' if plugin_claim is not None and plugin_claim[0].startswith('/')
                                  else '插件接管' if plugin_claim is not None else '本条消息不参与唤醒')
        else:
            verdict = self.offer_message(state, message, now)
        snapshot = persisted(state) if state != self.state else None
        seq = self.store.enqueue(
            message, raw, now, attention_state=snapshot, wake_verdict=asdict(verdict),
            plugin_claim=plugin_claim,
            plugin_claim_delivered=state.paused or state.closed,
            collect_stickers=(not blocked and self.config.learning is not None and self.config.learning.collect_stickers
                              and not message.is_self and message.sender.uid != self.config.bot_id
                              and message.sender.uid not in self.settings.other_bot_ids),
            transcribe_audio=(not blocked and self.config.transcribe_audio and not message.is_self
                              and message.sender.uid not in self.settings.other_bot_ids),
        )
        self.state = state
        if message.is_self:
            self.own_ids.add(message.platform_message_id)
        self.changed.set()
        receipt = {"status": "queued" if state.pending else "stored", "message_seq": seq,
                   "platform_message_id": message.platform_message_id,
                   "wake_channel": state.pending.channel if state.pending else None, "wake_verdict": asdict(verdict)}
        if not message.is_self and addressed_to_others(message, self.config.bot_id):
            receipt["addressed_to_others"] = True
        if blocked:
            receipt['reason'] = 'blacklisted: saved without wake or automatic media processing'
        if state.closed:
            receipt["closed"] = True
        elif state.paused:
            receipt["paused"] = True
        elif period is not None:
            receipt["quiet_until"] = datetime.fromtimestamp(period[1], ZoneInfo(self.config.timezone)).isoformat()
        return receipt

    def close_input(self) -> None:
        self.closing = True
        self.changed.set()

    async def wait_for_messages(self, seconds: float) -> str:
        started = time.monotonic()
        deadline = started + seconds
        while True:
            self.changed.clear()
            now = self.now()
            period = self.quiet_period(now)
            if period is None:
                available = self.store.last_pending_arrival(self.config.scene, self.settings.other_bot_ids) is not None
            else:
                available = (self.quiet_direct(now) == "allow" and self.state.pending is not None
                             and self.state.pending.channel == "direct")
            if available:
                reason = "收到新消息"
                break
            if period is None and self.audio_ready():
                reason = "此前语音的识别结果已就绪，完整工具组结束后处理"
                break
            due_at = ScheduleStore(self.store).next_schedule_at(self.config.scene)
            if period is None and due_at is not None and due_at <= now:
                reason = "当前场景有到期安排，完整工具组结束后处理"
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = "已到等待时间"
                break
            delay = remaining if period is None else min(remaining, period[1] - now)
            if period is None and due_at is not None:
                delay = min(delay, due_at - now)
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=delay)
            except TimeoutError:
                pass  # Recheck the wait deadline and any quiet interval that just ended.
        observed = datetime.fromtimestamp(self.now(), ZoneInfo(self.config.timezone)).isoformat(timespec="seconds")
        return f"等待结束 {observed}：实际等待 {time.monotonic() - started:.3f} 秒；{reason}。"

    def effect_factor(self) -> float:
        """Up to EFFECT_SAMPLES judged reactions to this group's interjections in the window, each weighted by
        age: ignored or disliked ones lower the factor toward EFFECT_FLOOR and welcomed ones raise it toward
        EFFECT_CEILING; the interval before the next interjection is divided by it. The same balance moves the
        factor down twice as far as up, so the bot holds back faster than it opens up. With no reactions it is 1."""
        now = self.now()
        reactions = ReplyEffectStore(self.store).reactions(
            self.config.scene, ("ambient", "explore"), now - EFFECT_WINDOW_SECONDS, EFFECT_SAMPLES)
        weights = [(0.5 ** (max(0.0, now - at) / EFFECT_HALF_LIFE_SECONDS), EFFECT_VALUES.get(reaction, 0.0))
                   for at, reaction in reactions]
        # Two neutral samples' worth of prior keeps one bad reaction from doubling the interval.
        balance = sum(weight * value for weight, value in weights) / (sum(weight for weight, _ in weights) + 2)
        return 1 + (balance * (1 - EFFECT_FLOOR) if balance < 0 else balance * (EFFECT_CEILING - 1))

    def ambient_interval(self) -> float:
        """How long after the bot last spoke, or last looked in unprompted, it may join in again."""
        base, maximum = self.settings.ambient_min_interval_seconds, self.settings.ambient_max_interval_seconds
        level = self.state.silence_level
        interval = maximum if level >= self.silence_cap() else math.ldexp(base, level)
        return min(maximum, interval / self.effect_factor())

    def deadline(self) -> float | None:
        wake = self.state.pending
        if wake is None:
            return None
        if wake.channel == "ambient":
            since = [at for at in (self.state.ambient_last_at, self.state.spoke_at) if at is not None]
            return wake.first_at if not since else max(wake.first_at, max(since) + self.ambient_interval())
        timing = 'focus' if wake.channel in {'attention', 'explore'} else wake.channel
        idle = getattr(self.settings, timing + "_idle_seconds")
        maximum = getattr(self.settings, timing + "_max_seconds")
        pending = [(message, at) for _, message, at in self.store.pending_messages(self.config.scene, since=wake.first_at)
                   if not message.is_self
                   and (is_direct(message) or message.sender.uid not in self.settings.other_bot_ids)]
        if not pending:
            latest = self.store.last_pending_arrival(self.config.scene, self.settings.other_bot_ids)
        else:
            # A sender already in this batch extends the idle wait; a new voice keeps the current one.
            speakers, latest = set(), pending[0][1]
            for message, at in pending:
                if message.sender.uid in speakers:
                    latest = at
                speakers.add(message.sender.uid)
            last, last_at = pending[-1]
            if (last_at == latest and any(segment.type == 'image' for segment in last.segments)
                    and not plain_text(last).strip()
                    and all(segment.type in {'image', 'mention', 'reply', 'text'} for segment in last.segments)):
                idle = min(maximum, idle * 2)
        return min((wake.first_at if latest is None else latest) + idle, wake.first_at + maximum)

    def due_schedules(self, now: float) -> list[tuple[int, str]]:
        scheduled = []
        for item in ScheduleStore(self.store).due_schedules(self.config.scene, now):
            try:
                if "schedule" not in self.chat.toolset.allowed_tool_names:
                    raise PermissionError("当前角色或场景未开放 schedule，安排未交付")
                if item.requester in self.config.permissions.blacklist:
                    raise PermissionError('安排请求人已在黑名单中')
                check_creation(effective_settings(self.config), requester=item.requester, target=item.target,
                               bot_id=self.config.bot_id, root_owners=self.config.owners,
                               group_role=platform_role(self.store, self.config, item.requester))
            except PermissionError as error:
                reason = f"{type(error).__name__}: {error}"
                ScheduleStore(self.store).block_schedule(self.config.scene, item.id, reason)
                self.emit({"type": "schedule", "id": item.id, "status": "blocked", "error": reason})
            else:
                scheduled.append((item.id, wake_text(item, now)))
        return scheduled

    def schedule_deadline(self, now: float) -> float | None:
        due_at = ScheduleStore(self.store).next_schedule_at(self.config.scene)
        if self.state.declared is not None and not self.settings.only_direct:
            attention_at = (min((intent.until for intent in self.state.declared.intents), default=None)
                            if self.settings.declarations.mode == 'context' else next_due(self.state.declared))
            if attention_at is not None:
                due_at = attention_at if due_at is None else min(due_at, attention_at)
        if ((self.chat.tasks is not None and self.chat.tasks.records.pending_notices(self.config.scene))
                or PluginStore(self.store).plugin_wake_pending(self.config.scene) or self.audio_ready()):
            due_at = now if due_at is None else min(now, due_at)
        if due_at is None:
            return None
        period = self.quiet_period(max(now, due_at))
        return due_at if period is None else period[1]

    def audio_ready(self) -> bool:
        return self.chat.audio is not None and self.chat.audio.records.results_pending(self.config.scene)

    async def wait_audio(self, *, wait: bool = True) -> bool:
        if self.closing or self.chat.audio is None:
            return False
        remaining = self.chat.audio.wait_remaining(self.config.scene, self.now())
        if remaining <= 0:
            return False
        if not wait:
            return True
        try:
            await asyncio.wait_for(self.changed.wait(), timeout=remaining)
        except TimeoutError:
            pass  # Stop holding the input batch at its configured media deadline.
        return True

    def pulse_active(self) -> bool:
        return self.settings.pulse.mode == 'active' and self.chat.mind is not None

    def pulse_enabled(self) -> bool:
        return self.settings.pulse.mode != 'off' and self.chat.mind is not None

    def pulse_next_at(self, now: float) -> float:
        last = self.state.pulse_last_at
        return now if last is None else max(now, last + self.settings.pulse.sample_interval_seconds)

    def live_watches(self, now: float) -> list[Intent]:
        declared = self.state.declared
        return [] if declared is None else [
            intent for intent in declared.intents
            if intent.until > now and any(condition.get('watch') for condition in intent.conditions)
        ]

    def pulse_humans(self, pending: list[tuple[int, ChatMessage, float]]) -> list[tuple[int, ChatMessage, float]]:
        excluded = set(self.settings.other_bot_ids) | set(self.config.permissions.blacklist)
        return [item for item in pending if not item[1].is_self and item[1].sender.uid not in excluded]

    def watch_sample_at(self, now: float) -> float | None:
        if not self.enforcing or not self.pulse_enabled() or self.settings.only_direct:
            return None
        watches = self.live_watches(now)
        if not watches:
            return None
        created = min(intent.created for intent in watches)
        pending = self.store.pending_messages(self.config.scene, since=created)
        if not any(seq > self.state.pulse_through for seq, _, _ in self.pulse_humans(pending)):
            return None
        return self.pulse_next_at(now)

    def pulse_bypassed(self, scheduled: list[tuple[int, str]], *, baseline: bool) -> bool:
        wake = self.state.pending
        if (self.resume or scheduled or (wake is not None and wake.channel in PULSE_BYPASS)
                or (self.chat.tasks is not None and self.chat.tasks.records.pending_notices(self.config.scene))
                or self.audio_ready()):
            return True
        plugins = PluginStore(self.store)
        return (bool(plugins.pending_plugin_events(self.config.scene)) if baseline
                else plugins.plugin_wake_pending(self.config.scene))

    async def sample_pulse(self, pending: list[tuple[int, ChatMessage, float]], notice_until: float | None,
                           scheduled: list[tuple[int, str]]) -> PulseSample | None:
        mode = self.settings.pulse.mode
        mind = self.chat.mind
        wake = self.state.pending
        channel = None if wake is None else wake.channel
        now = self.now()
        if (mode == 'off' or mind is None or notice_until is not None or self.settings.only_direct
                or self.quiet_period(now) is not None
                or (channel is not None and channel not in PULSE_CHANNELS)):
            return None
        if not self.closing and now < self.pulse_next_at(now):
            return None
        baseline = wake is not None and (self.closing or self.deadline() <= now)
        if self.pulse_bypassed(scheduled, baseline=baseline):
            return None
        humans = self.pulse_humans(pending)
        if not humans:
            return None
        fresh = [item for item in humans if item[0] > self.state.pulse_through]
        channels = set() if channel is None else {channel}
        if wake is not None and wake.explored:
            channels.add('explore')
        watches = self.live_watches(now)
        if watches and fresh:
            channels.add('watch')
        messages, message_by_id = pulse_prompt(self.chat, fresh or humans, watches, channels)
        settings = self.config.model_settings('pulse')
        if settings == mind.settings:
            model = mind
        elif shares_connection(mind.settings, settings):
            model = PulseModel(mind, settings)
        else:
            if self.pulse_model is None:
                self.pulse_model = ChatModel(settings)
            else:
                await self.pulse_model.rebind(settings)
            model = self.pulse_model
        verdict = await request_pulse(self.chat, model, messages)
        return PulseSample(mode, channel, humans[-1][0], message_by_id, verdict)

    def settle_pulse(self, sample: PulseSample, *, baseline: bool) -> tuple[bool, str | None]:
        now = self.now()
        state = copy.deepcopy(self.state)
        state.pulse_through = max(state.pulse_through, sample.through)
        state.pulse_last_at = now
        verdict = sample.verdict
        log_event(logger, 'semantic_pulse', mode=sample.mode, channel=sample.channel or 'watch',
                  decision='error' if verdict is None else verdict.decision,
                  matched_watch_ids=[] if verdict is None else verdict.matched_watch_ids,
                  target_msg_id=None if verdict is None else verdict.target_msg_id)
        if sample.mode == 'shadow' or verdict is None:
            self.save_state(state)
            return baseline, None

        declared = state.declared
        matches = []
        if (verdict.decision == 'wake' and declared is not None and self.enforcing
                and sample.through > self.state.pulse_through):
            matches = apply_pulse_matches(declared, verdict.matched_watch_ids, verdict.target_msg_id,
                                          sample.message_by_id, now)
            for match in matches:
                log_event(logger, 'attention_candidate', **match, mode=self.settings.declarations.mode)
        due = self.enforcing and declared is not None and any(declared.may_wake(match, now) for match in declared.matches)
        # A semantic match still needs to satisfy the intent's other conditions and rewake window.
        silent = verdict.decision == 'silent' or (self.enforcing and bool(verdict.matched_watch_ids) and not due)
        if not baseline or silent:
            if state.pending is not None and state.pending.channel in PULSE_CHANNELS and (silent or due):
                if silent and not due and state.pending.channel == 'ambient':
                    state.ambient_last_at = now
                state.pending = None
                if silent and not due and not self.settings.only_direct:
                    for seq, message, at in self.pulse_humans(self.store.pending_messages(self.config.scene)):
                        if seq <= sample.through or self.quiet_period(at) is not None:
                            continue
                        body = plain_text(message).casefold()
                        words = [word for word in self.keywords if word in body and
                                 (word not in state.keyword_last
                                  or at >= state.keyword_last[word] + self.settings.keyword_cooldown_seconds)]
                        if words:
                            state.offer(PendingWake('named', at, words, people=[message.sender.uid]))
                        elif (open_for_ambient(state) and worth_joining(message, self.settings, self.config.bot_id)
                              and self.local_allows(state, 'ambient', message, at)):
                            state.offer(PendingWake('ambient', at))
            if due:
                state.offer(PendingWake('attention', now))
        elif matches:
            wakeable = [match for match in matches if declared.may_wake(match, now)]
            if wakeable:
                state.offer(PendingWake('attention', now))
                if state.pending.channel == 'named':
                    for match in wakeable:
                        declared.find(match['intent']).woke_at = now
        self.save_state(state)
        target = sample.message_by_id.get(verdict.target_msg_id)
        return due or (baseline and not silent), None if silent or target is None else target.sender.uid

    async def ready_messages(self, *, continuing: bool = False, in_turn: bool = False, wait: bool = True,
                             sample_watch: bool = False
                             ) -> tuple[list[tuple[int, ChatMessage, float]], float | None,
                                        list[tuple[int, str]]] | None:
        """Select current work; wait=False rechecks admission without burst/media waits."""
        while True:
            self.changed.clear()
            now = self.now()
            try:
                # Only the direct reserve stops every wake; other wakes are held below at the normal limit.
                # Re-run on every wake-up and, after a settings save, by every runner at once:
                # recent token totals are shared instead of re-aggregated each time.
                self.chat.check_limits(model=True, direct=True, max_age=BUDGET_CACHE_SECONDS)
            except LimitReached as error:
                if in_turn or self.closing or not wait:
                    return None
                quiet = self.quiet_period(now)
                if (self.state.pending is not None and self.state.pending.channel == "direct"
                        and (quiet is None or self.quiet_direct(now) != "defer")):
                    async with self.execution:
                        await self.limit_notice(error)
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=max(0, min(error.until, quiet[1] if quiet is not None else error.until) - self.now()))
                except TimeoutError:
                    pass  # The configured allowance window ended; no failed request is retried.
                continue
            period = self.quiet_period(now)
            state = copy.deepcopy(self.state)
            self.clear_quiet_wake(state, now, period)
            self.settle_followups(state, now)
            if period is None:
                self.attention_tick(state, now)
            self.save_state(state)
            scheduled = self.due_schedules(now) if period is None else []
            task_notice = (period is None and self.chat.tasks is not None
                           and self.chat.tasks.records.pending_notices(self.config.scene))
            plugin_event = period is None and PluginStore(self.store).plugin_wake_pending(self.config.scene)
            if scheduled or task_notice:
                return self.store.pending_messages(self.config.scene), None, scheduled
            if plugin_event or (period is None and self.audio_ready()):
                # Audio transcripts and plugin events are not direct: they wait for the normal limit.
                held = None if in_turn else self.speech_hold()
                if held is None:
                    return self.store.pending_messages(self.config.scene), None, scheduled
                if self.closing or not wait:
                    return None
                await self.wait_speech(held, now)
                continue
            notice_until = None
            resuming = self.resume and not in_turn
            if period is not None:
                direct = self.state.pending is not None
                mode = self.quiet_direct(now)
                if direct and mode in {"allow", "notice"}:
                    if mode == "notice":
                        if in_turn:
                            return None
                        notice_until = period[1]
                elif direct or resuming:
                    if in_turn or self.closing or not wait:
                        return None
                    try:
                        await asyncio.wait_for(self.changed.wait(), timeout=period[1] - now)
                    except TimeoutError:
                        pass  # Recheck the configured quiet boundary, not a model retry.
                    continue
                else:
                    return None
            if (continuing or resuming) and notice_until is None:
                if await self.wait_audio(wait=wait):
                    if not wait:
                        return None
                    continue
                held = None if in_turn else self.speech_hold()
                if held is not None:
                    if self.closing or not wait:
                        return None
                    await self.wait_speech(held, now)
                    continue
                pending = self.store.pending_messages(self.config.scene)
                return (pending, None, []) if pending or resuming else None
            wake = self.state.pending
            deadline = self.deadline()
            if sample_watch and period is None and (wake is None or wake.channel in PULSE_CHANNELS):
                watch_at = self.watch_sample_at(now)
                if watch_at is not None:
                    deadline = watch_at if deadline is None else min(deadline, watch_at)
                if not self.closing and self.pulse_active() and wake is not None:
                    deadline = max(deadline, self.pulse_next_at(now))
            if deadline is None:
                return None
            if wake is not None and wake.channel != "direct":
                quiet_start = next_quiet_start(self.settings.quiet_hours, self.config.timezone,
                                               wake.first_at)
                if quiet_start is not None:
                    deadline = min(deadline, quiet_start)
            schedule_at = self.schedule_deadline(now)
            if schedule_at is not None:
                deadline = min(deadline, schedule_at)
            delay = deadline - now
            if delay <= 0:
                held = None if in_turn else self.speech_hold()
                if held is not None:
                    if self.closing or not wait:
                        return None
                    await self.wait_speech(held, now)
                    continue
                if notice_until is None and await self.wait_audio(wait=wait):
                    if not wait:
                        return None
                    continue
                return self.store.pending_messages(self.config.scene), notice_until, []
            if self.closing and wake is not None:
                # EOF drains accepted input without waiting for another arrival;
                # a stopped network host rejects new turns at admission.
                return self.store.pending_messages(self.config.scene), notice_until, []
            if self.closing or not wait:
                return None
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=delay)
            except TimeoutError:
                pass  # The known burst/cooldown deadline has arrived.

    def speech_hold(self) -> float | None:
        """Until when a wake waits to speak: the speech pace holds every one, direct included, and a wake that
        is not direct also waits for the normal hourly limit. Reminders and task results start without it."""
        pace = self.pace_until()
        if (self.state.pending is not None and self.state.pending.channel == "direct"
                or self.resume and self.state.resume_reserve):
            return pace  # The admission check above already waits for the reserve.
        limit = speech_quota(self.store, self.config).until(direct=False)
        return limit if pace is None else pace if limit is None else max(pace, limit)

    async def wait_speech(self, until: float, now: float) -> None:
        schedule_at = self.schedule_deadline(now)
        if schedule_at is not None:
            until = min(until, schedule_at)
        try:
            await asyncio.wait_for(self.changed.wait(), timeout=max(0, until - self.now()))
        except TimeoutError:
            pass  # An old expression left the window, or a reminder is due.

    def batch(self, pending: list[tuple[int, ChatMessage, float]], reason: str) -> tuple[int, list[str]]:
        available = (self.config.compaction.input_tokens
                     - estimate_request([{"role": "system", "content": self.chat.context.system}],
                                        self.chat.toolset.tools, 0)
                     - self.config.recap_output_tokens)
        target = max(1, min(self.config.compaction.keep_recent_tokens, available))
        context = self.chat.context
        items = context.batch_items([message for _, message, _ in pending])
        contents, start = [], 0
        while start < len(items):
            heading = reason if not contents else None

            def fits(end: int) -> bool:
                return estimate_content(context.render_items(items[start:end], reason=heading)) <= target
            # Each part is the longest run within the target, and holds at least one message.
            # Doubling then bisection renders a part O(log n) times instead of once per message.
            good, step = start + 1, 1
            while good + step <= len(items) and fits(good + step):
                good, step = good + step, step * 2
            bad = min(good + step, len(items) + 1)
            while bad - good > 1:
                middle = (good + bad) // 2
                good, bad = (middle, bad) if fits(middle) else (good, middle)
            contents.append(context.render_items(items[start:good], reason=heading))
            start = good
        return pending[-1][0], contents

    def catch_up_batch(self, pending: list[tuple[int, ChatMessage, float]], reason: str) -> tuple[int, list[str]]:
        """A batch while the scene is behind: older input under its own heading, the recent part under the wake's."""
        since = datetime.fromtimestamp(self.behind_since, ZoneInfo(self.config.timezone)).isoformat(timespec="seconds")
        note = (f"{since} 起 Bot 停机或模型请求失败，期间的消息当时没有回应；按各条原时间理解，不逐条补回，"
                "@ 你的可以按原时间简短回应")
        fresh_from = self.now() - CATCH_UP_SECONDS
        split = next((index for index, (_, _, at) in enumerate(pending) if at is not None and at >= fresh_from),
                     len(pending))
        old, fresh = pending[:split], pending[split:]
        if not old:
            return self.batch(fresh, reason[:-1] + "；" + note + "]")
        if not fresh:
            return self.batch(old, reason[:-1] + "；较早的消息：" + note + "]")
        _, earlier = self.batch(old, "[较早的消息：" + note + "]")
        through, recent = self.batch(fresh, reason)
        return through, earlier + recent

    def fresh_to_join(self, pending: list[tuple[int, ChatMessage, float]]) -> bool:
        """While behind, something from the last CATCH_UP_SECONDS that is worth joining in on."""
        fresh_from = self.now() - CATCH_UP_SECONDS
        return any(at is not None and at >= fresh_from and worth_joining(message, self.settings, self.config.bot_id)
                   for _, message, at in pending)

    def with_freshness(self, batch: tuple[int, list[str]],
                       pending: list[tuple[int, ChatMessage, float]]) -> tuple[int, list[str]]:
        """An unprompted wake's batch, ending with how fresh the talk that woke it is."""
        woke_at = self.state.pending.first_at
        if self.state.pending.channel == 'attention' and self.state.declared is not None:
            # A held message match wakes at the end of its rewake window, after it was received.
            woke_at = min([woke_at, *(match['at'] for match in self.state.declared.matches
                                      if match['message_id'] is not None)])
        freshness = topic_freshness(pending, woke_at=woke_at, now=self.now(),
                                    timezone=self.config.timezone,
                                    excluded=(self.config.bot_id, *self.settings.other_bot_ids))
        through, contents = batch
        return through, contents if freshness is None else [*contents[:-1], contents[-1] + "\n" + freshness]

    def consumed_state(self, *, new_turn: bool = False) -> AttentionState:
        state = copy.deepcopy(self.state)
        if state.declared is not None:
            if state.pending is not None and state.pending.channel == 'attention':
                state.declared.woke(self.now())
            state.declared.consume(new_turn=new_turn)
        if state.pending is not None:
            if state.pending.keywords:
                state.keyword_last.update(dict.fromkeys(state.pending.keywords, self.now()))
            # A turn the model asked for by an intent is a look at the chat too: the interjection
            # interval, the fallback when nothing is declared, starts again from it.
            if state.pending.channel in {"ambient", "attention"}:
                state.ambient_last_at = self.now()
            state.pending = None
        if new_turn:
            state.resume_reserve = False
        return state

    def wake_reason(self) -> str:
        wake = self.state.pending
        if wake is None:
            return "[对话中收到新消息]"
        if wake.channel == "named":
            return "[点名：" + "、".join(wake.keywords) + "]"
        if wake.channel == "focus":
            return "[对话继续：仅当对方仍在接着你的话跟你聊时回应；已转去和群友聊别的事就直接结束本轮继续旁听]"
        if wake.channel in {'ambient', 'explore'}:
            return '[群里在聊]'
        if wake.channel == 'attention':
            return '[持续关注条件命中：请判断是否已完成，未完成则继续保留]'
        return "[直接唤醒：被 @、被回复或私聊]"

    async def append_during_turn(self, continuing: bool, turn_id: str) -> bool:
        if self.ready_for_turn is not None and not await self.ready_for_turn(False):
            return False
        state = copy.deepcopy(self.state)
        self.note_own(state)
        self.save_state(state)
        ready = await self.ready_messages(continuing=continuing, in_turn=True)
        if ready is None:
            return False
        if self.ready_for_turn is not None and not await self.ready_for_turn(False):
            return False
        pending, _, scheduled = ready
        state = self.consumed_state()
        if pending:
            if self.state.pending is not None:
                self.turn_people = list(dict.fromkeys(self.turn_people + self.state.pending.people))
            if self.state.pending is not None and self.state.pending.channel == "direct":
                self.chat.reserve_revoked = False
                self.chat.turn_messages = 0
            else:
                # A reaction alone is not an answer. The turn already answered what woke it; ordinary follow-ups use the normal limit.
                self.revoke_after_answer()
            self.chat.turn_channels.add(self.state.pending.channel if self.state.pending is not None else "in_turn")
            if self.state.pending is not None and self.state.pending.explored:
                self.chat.turn_channels.add('explore')
            through, contents = self.batch(pending, "[这一轮进行中收到；" + self.wake_reason()[1:])
            self.store.append_batch(self.config.scene, through, contents, turn_id=turn_id,
                                    attention_state=persisted(state))
            if self.state.pending is not None and self.state.pending.channel == "direct":
                self.chat.direct_request = True
        # A reminder or task result joining now is owed an answer from the reserve; audio and plugin
        # events joining after the turn answered follow the normal limit, like chat follow-ups.
        granted = False
        if scheduled:
            granted = True
            self.grant_reserve()
            self.chat.turn_channels.add("schedule")
            self.store.append_schedules(self.config.scene, scheduled, turn_id=turn_id)
        if self.chat.tasks is not None and self.quiet_period(self.now()) is None:
            notices = self.chat.tasks.records.pending_notices(self.config.scene)
            if notices:
                granted = True
                self.grant_reserve()
                self.chat.turn_channels.add("task")
                self.store.append_task_notices(self.config.scene, notices, turn_id=turn_id)
        if self.quiet_period(self.now()) is None:
            if self.audio_ready():
                if not granted:
                    self.revoke_after_answer()
                self.chat.turn_channels.add("audio")
        events = PluginStore(self.store).pending_plugin_events(
            self.config.scene, include_events=self.quiet_period(self.now()) is None)
        if events:
            if not granted:
                self.revoke_after_answer()
            self.chat.turn_channels.add("plugin")
            self.store.append_plugin_events(self.config.scene, events, turn_id=turn_id)
        self.save_state(state)
        return True

    def followup_waiting(self) -> bool:
        """After a step that ended the turn: someone calling, naming or following up on the bot keeps it going,
        unless the turn has already spoken and the pace holds the next message."""
        state = copy.deepcopy(self.state)
        self.note_own(state)
        self.settle_followups(state, self.now())
        self.catch_followups(state)
        self.save_state(state)
        if self.state.pending is None or self.state.pending.channel not in {'direct', 'named', 'focus'}:
            return False
        return not (self.chat.turn_messages and self.pace_until() is not None)

    def grant_reserve(self) -> None:
        self.chat.reserve_request = True
        self.chat.reserve_revoked = False
        self.chat.turn_messages = 0  # Not answered yet, like a new direct input.

    def revoke_after_answer(self) -> None:
        if self.chat.turn_messages:
            self.chat.reserve_revoked = True
            self.chat.reserve_request = False

    async def limit_notice(self, error: LimitReached) -> None:
        """At most one host explanation per blocked window, persisted before delivery."""
        quiet = self.quiet_period(self.now())
        if quiet is not None and self.quiet_direct(self.now()) == "defer":
            return
        if self.state.limit_notice_until is not None and self.state.limit_notice_until >= error.until:
            return
        if isinstance(error, SpeechLimitReached):
            # The operator's own words, or nothing.
            text = self.config.limits.speech_notice_text
            if text is None:
                return
        else:
            until = datetime.fromtimestamp(error.until, ZoneInfo(self.config.timezone)).isoformat(timespec="seconds")
            text = f"[宿主额度说明] {error} 本时段截至 {until}，未读消息保留。"
        state = copy.deepcopy(self.state)
        state.limit_notice_until = error.until
        parts = [self.chat.expression.simulated_message([Segment("text", {"text": text})])]
        entry = self.store.prepare_limit_notice(self.config.scene, persisted(state), text + "（尚未发送）")
        self.state = state
        try:
            async with asyncio.timeout(self.config.turn_timeout_seconds):
                await self.chat.expression.send_prepared_expression(entry, parts, channels={"limit_notice"}, fixed_notice=True)
        except Exception as failure:
            self.store.expression_error(entry, f"{type(failure).__name__}: {failure}")
            self.emit({"type": "limit_notice", "status": "failed", "error": f"{type(failure).__name__}: {failure}"})

    async def _quiet_notice(self, pending: list[tuple[int, ChatMessage, float]], until: float) -> None:
        self.turn_people = []
        state = self.consumed_state()
        parts, note = None, None
        expressions = []
        prefix = ("[宿主安静时段固定表达；模拟表达]\n" if self.chat.expression.send_message is None
                  else "[宿主安静时段固定表达]\n")
        if state.quiet_notice_until != until:
            expression = self.chat.expression.simulated_message([
                Segment("text", {"text": self.settings.quiet_hours.notice_text})])
            parts = split_expression(expression, self.config.text_delivery.max_chars)
            note = prefix + report_parts(parts, [], self.chat.context.render)
            state.quiet_notice_until = until
        entry_seq = self.store.append_quiet(
            self.config.scene, self.batch(pending, "[安静时段直接消息；本批未调用模型]"),
            attention_state=persisted(state), note=note,
        )
        self.state = state
        status, error_text = "stored", None
        if parts is not None:
            try:
                async with asyncio.timeout(self.config.turn_timeout_seconds):
                    content, status = await self.chat.expression.send_prepared_expression(
                        entry_seq, parts, prefix=prefix, channels={"quiet_notice"}, fixed_notice=True)
            except LimitReached as error:
                status, error_text = "limited", f"{type(error).__name__}: {error}"
            except TimeoutError as error:
                status, error_text = "timeout", f"{type(error).__name__}: fixed notice time limit"
                content = self.store.expression_error(entry_seq, error_text)
                expressions.append(content)
            else:
                expressions.append(content)
            # Receipt callbacks may have persisted newer attention while sending.
            state = copy.deepcopy(self.state)
            self.note_own(state)
            self.save_state(state)
        delivery = "none" if parts is None else "simulated" if self.chat.expression.send_message is None else "live"
        self.emit({"type": "notice", "status": status, "error": error_text,
                   "delivery": delivery, "expressions": expressions,
                   "quiet_until": datetime.fromtimestamp(until, ZoneInfo(self.config.timezone)).isoformat()})

    async def _turn(self, channel: str, *, pulse_target: str | None = None, **turn) -> None:
        self.turn_people = [] if self.state.pending is None else self.state.pending.people.copy()
        target_uids = (tuple(self.turn_people) if pulse_target is None
                       else tuple(dict.fromkeys([pulse_target, *self.turn_people])))
        state = self.consumed_state(new_turn=True)
        through = state.spoke_through
        self.state, self.resume = state, False
        self.chat.toolset.turn_disposition = None
        # The turn adds its own ID inside; this block drops it again once the turn ends.
        with log_context(scene=self.config.scene):
            result = await self.chat.run_turn(append_new=self.append_during_turn, followup=self.followup_waiting,
                                              wait_for_messages=self.wait_for_messages,
                                              attention_state=persisted(state), channel=channel, target_uids=target_uids, **turn)
        state = copy.deepcopy(self.state)
        self.note_own(state)
        channels = set(self.chat.turn_channels)
        if state.spoke_through > through:
            if channels & {'direct', 'named', 'focus'}:
                state.silence_level = 0  # An exchange: joining in is welcome again.
            elif channels & {'ambient', 'explore'} and self.settings.focus_seconds > 0:
                state.interjected_at = state.spoke_at
        elif (not result["expressions"] and channel in {"named", "focus", "ambient"} and result["status"] == "settled"
              and result["failed_tools"] == 0 and 'direct' not in channels):
            state.silence_level = min(state.silence_level + 1, self.silence_cap())
        self.catch_followups(state)
        if self.settings.disposition is not None and result['status'] == 'settled':
            state.disposition = self.chat.toolset.turn_disposition
            log_event(logger, 'attention_disposition', turn_id=result['turn_id'],
                      mode=self.settings.disposition.mode,
                      value=None if state.disposition is None else asdict(state.disposition))
            # A final expression may have received follow-ups before its disposition was adopted.
            if (self.settings.disposition.mode == 'enforce' and state.pending is not None
                    and state.pending.channel in {'focus', 'ambient'}):
                channel_pending = state.pending.channel
                pending_messages = self.store.pending_attention_sample(self.config.scene, self.settings.other_bot_ids)
                if not any(allows(state.disposition, channel_pending, message.sender.uid, self.now())
                           for message, _ in pending_messages):
                    state.pending = None
        # Only an unanswered reserve request resumes from the reserve; an answered one goes on at the normal limit.
        state.resume_reserve = (result["status"] == "limited" and self.chat.speech_reserve
                                and self.chat.turn_messages == 0)
        # Preserve restart eligibility without treating a timeout as new input.
        self.state = state
        try:
            pending_wake = await self.store.call(self.store.end_turn, result["turn_id"], result["status"], result["error"],
                                                attention_state=persisted(state))
        finally:
            # The panel rereads the turn on this event, so it follows the row's update.
            self.chat.trace('turn.ended', result["turn_id"], status=result["status"], error=result["error"],
                            expressions=len(result["expressions"]), steps=self.chat.trace_step or 0)
        if result["status"] == "limited":
            self.resume = True
        if result.get("model_failure") is not None:
            self.behind_since = result["model_failure"]["at"] if self.behind_since is None else self.behind_since
        elif result.get("model_replies"):
            self.behind_since = None
        result["pending_wake"] = pending_wake
        result["channel"] = channel
        result["silence_level"] = state.silence_level
        self.emit(result)
        if result["status"] == "limited" and channel == "direct":
            await self.limit_notice(SpeechLimitReached(result["error"], result["limit_until"], direct=True)
                                    if result["limit_kind"] == "speech" else
                                    LimitReached(result["error"], result["limit_until"]))
        if self.chat.toolset.pause_after_turn:
            self.chat.toolset.pause_after_turn = False
            await self.set_paused(True)
        if self.chat.toolset.restart_after_turn:
            self.chat.toolset.restart_after_turn = False
            await self.chat.toolset.host_management.finish_turn()

    def observed_since(self) -> float | None:
        return self.started_at if self.config.delivery == "simulated" else self.connected_since()

    def proactive_times(self) -> tuple[float | None, float | None]:
        """Close finished observations; return the next allowed wake and the next observation end."""
        now = self.now()
        exclude = tuple(self.settings.other_bot_ids)
        if self.observed_since() is None:
            return None, None
        observe_until = self.proactive.settle(self.config.scene, now)
        wake_at, _ = self.proactive.next_at(self.config.scene, self.config.proactive, self.config.timezone,
                                            self.settings.quiet_hours, now, exclude,
                                            observed_since=self.observed_since())
        if self.state.off:
            return None, observe_until
        temporary = self.state.temporary_quiet
        if wake_at is not None and temporary is not None and now < temporary.until:
            wake_at = max(wake_at, temporary.until)
        held = speech_quota(self.store, self.config).until(direct=False)
        if wake_at is not None and held is not None:
            wake_at = max(wake_at, held)
        if wake_at is not None and wake_at <= now:
            # Use the ordinary interruptible wait and recheck the active hours before claiming a wake.
            wake_at = now + self.chat.mind.recovery_delay()
        return wake_at, observe_until

    async def proactive_turn(self) -> None:
        async with self.execution:
            if self.ready_for_turn is not None and not await self.ready_for_turn(False):
                return
            if await self.ready_messages(wait=False) is not None:
                return
            wake_at, _ = self.proactive_times()
            now = self.now()
            if wake_at is None or wake_at > now:
                return
            idle_since = max(self.observed_since(),
                             self.proactive.last_activity(self.config.scene, tuple(self.settings.other_bot_ids)))
            zone = ZoneInfo(self.config.timezone)
            local = datetime.fromtimestamp(now, zone)
            text = Template(read_prompt("next_proactive.md")).substitute(
                idle=idle_text(now - idle_since), timezone=self.config.timezone,
                since=datetime.fromtimestamp(idle_since, zone).isoformat(timespec="minutes"),
                now=local.isoformat(timespec="minutes"),
            ).strip()
            pending = self.store.pending_messages(self.config.scene)
            batch = self.batch(pending, "[安静前未触发唤醒的消息]") if pending else None
            events = PluginStore(self.store).pending_plugin_events(self.config.scene)
            await self._turn("proactive", batch=batch, channels={"proactive", "plugin"} if events else {"proactive"},
                            plugin_events=events or None,
                            proactive=(text, local.date().isoformat(), idle_since))

    async def run(self) -> None:
        with log_context(scene=self.config.scene):
            try:
                await self._run()
            finally:
                if self.pulse_model is not None:
                    await self.pulse_model.__aexit__()
                    self.pulse_model = None

    async def sample_until_bypassed(self, pending: list[tuple[int, ChatMessage, float]],
                                    notice_until: float | None, scheduled: list[tuple[int, str]]) -> PulseSample | None:
        # EOF may already have queued a final batch to drain.
        draining = self.closing
        pulse = asyncio.create_task(self.sample_pulse(pending, notice_until, scheduled))
        try:
            while not pulse.done():
                self.changed.clear()
                now = self.now()
                if ((self.closing and not draining) or not self.pulse_enabled() or self.settings.only_direct
                        or self.pulse_bypassed(self.due_schedules(now), baseline=False)):
                    return None
                schedule_at = ScheduleStore(self.store).next_schedule_at(self.config.scene)
                timeout = None if schedule_at is None else max(0, schedule_at - now)
                changed = asyncio.create_task(self.changed.wait())
                try:
                    await asyncio.wait((pulse, changed), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    changed.cancel()
            return pulse.result()
        finally:
            if not pulse.done():
                pulse.cancel()
                await asyncio.wait((pulse,))
                try:
                    pulse.result()
                except asyncio.CancelledError:
                    pass

    async def _run(self) -> None:
        while True:
            if self.ready_for_turn is not None and not await self.ready_for_turn(True):
                return
            ready = await self.ready_messages(sample_watch=True)
            if ready is not None:
                pulse = await self.sample_until_bypassed(*ready) if self.pulse_enabled() else None
                async with self.execution:
                    # Merging and lock acquisition may both await beyond a disconnect.
                    if self.ready_for_turn is not None and not await self.ready_for_turn(False):
                        continue
                    # Re-read after acquisition: a lock handoff can suspend even when unlocked.
                    ready = await self.ready_messages(wait=False)
                    baseline = ready is not None
                    if ready is None and pulse is not None:
                        ready = await self.ready_messages(wait=False, sample_watch=True)
                    if ready is None:
                        continue
                    pending, notice_until, scheduled = ready
                    if notice_until is not None:
                        await self._quiet_notice(pending, notice_until)
                        continue
                    pulse_target = None
                    if pulse is not None and pulse.mode != self.settings.pulse.mode:
                        pulse = None
                    needs_pulse = self.pulse_active() and not self.closing
                    bypassed = (pulse is not None or needs_pulse) and self.pulse_bypassed(scheduled, baseline=baseline)
                    if pulse is not None and not bypassed:
                        current = None if self.state.pending is None else self.state.pending.channel
                        if current in PULSE_CHANNELS and current != pulse.channel:
                            continue
                        proceed, pulse_target = self.settle_pulse(pulse, baseline=baseline)
                        if not proceed:
                            continue
                    elif not baseline or (needs_pulse and not bypassed):
                        continue
                    quiet = self.quiet_period(self.now()) is not None
                    notices = (self.chat.tasks.records.pending_notices(self.config.scene)
                               if self.chat.tasks is not None and not quiet else [])
                    events = PluginStore(self.store).pending_plugin_events(self.config.scene, include_events=not quiet)
                    audio = not quiet and self.audio_ready()
                    channel = wake_channel(scheduled=bool(scheduled), notices=bool(notices), events=bool(events),
                                           audio=bool(audio), pending=self.state.pending.channel if self.state.pending else None)
                    channels = {name for name, present in (
                        ("schedule", scheduled), ("task", notices), ("plugin", events), ("audio", audio), ("resume", self.resume))
                        if present}
                    if self.state.pending is not None:
                        channels.add(self.state.pending.channel)
                        if self.state.pending.explored:
                            channels.add('explore')
                    catching_up = self.behind_since is not None and not self.resume
                    if catching_up and channel in {"ambient", "explore"} and not self.fresh_to_join(pending):
                        # Old chat alone does not open an interjection; it reaches the model with the next turn.
                        state = copy.deepcopy(self.state)
                        state.pending = None
                        self.save_state(state)
                        log_event(logger, 'attention_catch_up', status='skipped', channel=channel,
                                  behind_since=self.behind_since, messages=len(pending))
                        continue
                    reason = ("[恢复未结束的对话]" if self.resume
                              else "[此前未触发唤醒的消息]" if channel in {"schedule", "task", "plugin", "audio"} and self.state.pending is None
                              else self.wake_reason())
                    batch = (None if not pending else self.catch_up_batch(pending, reason) if catching_up
                             else self.batch(pending, reason))
                    if batch is not None and channel in {"ambient", "explore", "attention"}:
                        batch = self.with_freshness(batch, pending)
                    direct = ((self.state.pending is not None and self.state.pending.channel == "direct")
                              or (self.resume and self.state.resume_reserve))
                    wake_received_at = (self.state.pending.first_at
                                        if not scheduled and self.state.pending is not None else None)
                    await self._turn(channel, batch=batch, scheduled=scheduled, task_notices=notices,
                                    plugin_events=events or None,
                                    direct=direct, wake_received_at=wake_received_at, channels=channels,
                                    pulse_target=pulse_target)
                continue
            if self.closing:
                return
            deadline = self.schedule_deadline(self.now())
            if self.proactive is not None:
                wake_at, observe_until = self.proactive_times()
                if wake_at is not None and wake_at <= self.now():
                    # Re-enter admission if the platform dropped while idle.
                    if self.ready_for_turn is not None and not await self.ready_for_turn(False):
                        continue
                    await self.proactive_turn()
                    continue
                for at in (wake_at, observe_until):
                    if at is not None:
                        deadline = at if deadline is None else min(deadline, at)
            if deadline is None:
                await self.changed.wait()
            else:
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=max(0, deadline - self.now()))
                except TimeoutError:
                    pass  # Recheck the actual due time and quiet interval.
