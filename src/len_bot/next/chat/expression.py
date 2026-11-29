"""Scene expression and ordered delivery shared by chat, plugins and fixed notices."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from random import choice
import re
from string import Template
from typing import Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from .context import ChatContext
from .tools import STICKER_CANDIDATES, ReactArguments, SayArguments
from ...image_assets import sticker_sheet
from ..config import LabConfig
from ..platform.delivery import Expression, part_length, report_parts, split_expression
from ..models.limits import LimitReached, check_speech, record_speech
from ..platform.messages import ChatMessage, Segment, Sender, SendResult, plain_text, render_body
from ..persona.profile import Persona
from ..persona.stickers import PersonaSticker
from ...plugin import Content, Sent
from ..plugins.delivery import prepare_parts
from ..learning.reply_effect_store import ReplyEffectStore
from ..learning.sticker_assets import CollectedSticker
from ..learning.sticker_store import StickerStore
from ..storage.store import Store, encode
from ..plugins.store import PluginStore
from ..runtime.logs import log_event
from ..prompt_files import read_prompt

logger = logging.getLogger(__name__)
_STICKER_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9]+")
_STICKER_NOISE_WORDS = frozenset({"表情包", "表情", "图片", "动图", "静态", "一张", "一个", "有点", "非常", "特别"})


def _sticker_query_terms(raw: str, *, ignore: Sequence[str] = ()) -> tuple[list[str], list[str]]:
    """Extract full tokens and 2-char CJK bigrams for tolerant sticker fallback matching."""
    noise = _STICKER_NOISE_WORDS | {item.strip().casefold() for item in ignore if item and item.strip()}
    chunks: list[str] = []
    bigrams: list[str] = []
    for match in _STICKER_TOKEN_RE.finditer(raw.casefold()):
        piece = match.group(0)
        if piece in noise:
            continue
        if len(piece) >= 2:
            chunks.append(piece)
        elif piece.isascii():
            continue
        if "\u4e00" <= piece[0] <= "\u9fff" and len(piece) >= 3:
            for idx in range(len(piece) - 1):
                bg = piece[idx:idx + 2]
                if bg not in noise and bg not in bigrams:
                    bigrams.append(bg)
    return chunks, bigrams


def _sticker_fuzzy_score(
    needle: str,
    emotions: Sequence[str],
    tags: Sequence[str],
    description: str,
    *,
    ignore: Sequence[str] = (),
) -> int:
    folded = needle.strip().casefold()
    if not folded:
        return 0
    emo_list = [e.casefold() for e in emotions]
    tag_list = [t.casefold() for t in tags]
    desc_folded = description.casefold()
    score = 0
    for emo in emo_list:
        if folded in emo or (len(emo) >= 2 and emo in folded):
            score += 20
    for tag in tag_list:
        if tag not in _STICKER_NOISE_WORDS and (folded in tag or (len(tag) >= 2 and tag in folded)):
            score += 14
    if folded in desc_folded:
        score += 12
    chunks, bigrams = _sticker_query_terms(folded, ignore=ignore)
    for chunk in chunks:
        if any(chunk in emo for emo in emo_list):
            score += 10
        if any(chunk in tag for tag in tag_list):
            score += 7
        if chunk in desc_folded:
            score += 5
    for bg in bigrams:
        if any(bg in emo for emo in emo_list):
            score += 4
        elif any(bg in tag for tag in tag_list):
            score += 3
        elif bg in desc_folded:
            score += 2
    return score


def log_sent(seq: int, part: ChatMessage, error: str | None, *, index: int, parts: int, plugin: str | None = None) -> None:
    """One outbound part: stored seq, platform result and ID; the turn or plugin comes from the log context."""
    log_event(logger, 'message_sent', level=logging.INFO if part.send_status in {'sent', 'simulated'} else logging.WARNING,
              message_seq=seq, send_status=part.send_status, platform_message_id=part.platform_message_id,
              part=index + 1, parts=parts, error=error, **({} if plugin is None else {'plugin': plugin}))


def simulate(part: ChatMessage, simulated: bool) -> None:
    """Mark a part about to be sent. A simulated part gets a local message ID, so a later message can quote it
    the way it quotes a delivered one; a real part waits for the platform's ID."""
    if simulated:
        part.send_status, part.platform_message_id = "simulated", f"simulated:{uuid4()}"
    else:
        part.send_status = "unconfirmed"


class MessageSender(Protocol):
    def __call__(self, message: ChatMessage, *, image_bytes: bytes | None = None,
                 audio_bytes: bytes | None = None) -> Awaitable[SendResult]: ...


type HoldExpression = Callable[[str | None], Awaitable[bool]]


class ChatExpression:
    """Build and deliver speech without owning the scene's model loop."""

    def __init__(self, config: LabConfig, persona: Persona, store: Store, *, context: ChatContext,
                 send_message: MessageSender | None, notify: Callable[[], None],
                 on_reply_sample: Callable[[], None] | None, now: Callable[[], float],
                 exclude_from_memory: Callable[[int], None] | None = None,
                 on_sent: Callable[[dict], None] | None = None):
        self.config, self.persona, self.store = config, persona, store
        self.on_sent = on_sent
        # Plugin output (pushes, cards, summaries) is not something that happened in the group.
        self.exclude_from_memory = exclude_from_memory
        self.context = context
        self.send_message = send_message
        self.notify, self.on_reply_sample, self.now = notify, on_reply_sample, now
        # Plugin sends never interleave with a multi-part expression.
        self.outlet = asyncio.Lock()
        # Whether the current turn may use the direct reserve of the hourly speech limit.
        self.reserve: Callable[[], bool] = lambda: False
        # The current turn's numbered react preview: role stickers, or ids of this group's adopted ones.
        self.sticker_candidates: list[PersonaSticker | int] = []
        self._sheets: dict[tuple, bytes] = {}

    def sent(self, seq: int, part: ChatMessage, error: str | None, *, turn_id: str | None = None,
             plugin: str | None = None) -> None:
        if self.on_sent is not None:
            self.on_sent({'type': 'message.sent', 'message_seq': seq, 'turn_id': turn_id,
                          'status': part.send_status, 'summary': plain_text(part)[:500], 'error': error, 'plugin': plugin})

    def check_send_available(self) -> None:
        until = self.store.bot_muted_until(self.config.scene, self.config.bot_id)
        if until is not None:
            raise ValueError(f"平台 group_ban 通知：当前 Bot 禁言至 {until}，未发送")

    def check_speech(self) -> None:
        check_speech(self.store, self.config, direct=self.reserve())

    async def express(self, turn_id: str, arguments: SayArguments, *,
                      expression_style: str | None = None, direct: bool = False) -> Expression:
        self.check_send_available()
        self.check_speech()
        quote = None
        if arguments.reply_to is not None:
            quote = self.store.find_message(self.config.scene, arguments.reply_to)
            if quote is None:
                raise ValueError(f"当前场景没有平台消息 {arguments.reply_to}")
        text = arguments.content
        segments = []
        platform_reply = (arguments.reply_to if quote is not None and (
            self.now() - quote.time > 120 or self.store.messages_after(self.config.scene, arguments.reply_to) > 3
        ) else None)
        if platform_reply is not None:
            segments.append(Segment("reply", {"id": platform_reply}))
        if arguments.mention is not None:
            if arguments.mention.partition(':')[0] != self.config.scene.partition(':')[0]:
                raise ValueError(f"提及账号与当前场景平台不同：{arguments.mention!r}")
            segments.append(Segment("mention", {"user": arguments.mention}))
        segments.append(Segment("text", {"text": text}))
        sticker = None
        if arguments.sticker is not None:
            selected = self.react(ReactArguments(**arguments.sticker.model_dump()))
            segments.extend(selected.message.segments)
            sticker = selected.sticker
        return Expression(self.simulated_message(segments, reply_to=platform_reply,
                                                 semantic_reply_to=arguments.reply_to), sticker,
                          end_turn=arguments.end_turn)

    async def preview_stickers(self, arguments: ReactArguments) -> tuple[list[dict], bytes, bool | None]:
        """Number up to STICKER_CANDIDATES of the role's stickers and this group's adopted ones as this
        turn's candidates: those matching ``emotion`` or ``query`` first, then the less used. Returns
        their entries, a numbered sheet of first frames and whether anything matched the filter."""
        ignore_names = (self.persona.name, *self.persona.aliases)

        def match_tier(emotions: Sequence[str], tags: Sequence[str], description: str) -> tuple[int, int]:
            values = (description, *emotions, *tags)
            if arguments.emotion is not None:
                if arguments.emotion.casefold() in {value.casefold() for value in emotions}:
                    return (0, 0)
                fuzzy = _sticker_fuzzy_score(arguments.emotion, emotions, tags, description, ignore=ignore_names)
                return (1, -fuzzy) if fuzzy > 0 else (2, 0)
            if arguments.query is not None:
                if any(arguments.query.casefold() in value.casefold() for value in values):
                    return (0, 0)
                fuzzy = _sticker_fuzzy_score(arguments.query, emotions, tags, description, ignore=ignore_names)
                return (1, -fuzzy) if fuzzy > 0 else (2, 0)
            return (2, 0)

        usage = self.store.sticker_usage(self.config.scene, self.persona.id)
        ranked: list[tuple[tuple, PersonaSticker | int]] = [
            ((*match_tier(sticker.emotions, sticker.tags, sticker.description),
              usage.get(sticker.file, 0), 0, sticker.file), sticker)
            for sticker in self.persona.stickers.values()]
        records = StickerStore(self.store)
        if self.config.learning is not None and self.config.learning.collect_stickers:
            ranked += [((*match_tier(item["emotions"], item["tags"], item["description"]),
                         item["uses"], 1, item["id"]), item["id"])
                       for item in records.matches(self.config.scene, emotion=None, query=None)]
        if not ranked:
            raise ValueError("当前角色和本群都没有可用的表情")
        ranked.sort(key=lambda pair: pair[0])
        chosen = ranked[:STICKER_CANDIDATES]
        entries, images, key = [], [], []
        for number, (_, candidate) in enumerate(chosen, start=1):
            if isinstance(candidate, PersonaSticker):
                entries.append({"number": number, "kind": "persona", "file": candidate.file,
                                "description": candidate.description})
                data = candidate.data
                key.append(("persona", candidate.file, hashlib.blake2b(data, digest_size=8).digest()))
            else:
                asset = records.asset(self.config.scene, candidate)
                entries.append({"number": number, "kind": "group", "id": candidate, "description": asset.description})
                data = asset.data
                key.append(("group", candidate, asset.media_id))
            images.append(data)
        self.sticker_candidates = [candidate for _, candidate in chosen]
        sheet = self._sheets.get(tuple(key))
        if sheet is None:
            sheet = await asyncio.to_thread(sticker_sheet, images)
            # A few recent candidate sets; previews in a turn usually repeat the same one.
            self._sheets = {**dict(list(self._sheets.items())[-7:]), tuple(key): sheet}
        filtered = arguments.emotion is not None or arguments.query is not None
        return entries, sheet, (chosen[0][0][0] < 2) if filtered else None

    def react(self, arguments: ReactArguments) -> Expression:
        self.check_send_available()
        if arguments.reply_to is not None and self.store.find_message(self.config.scene, arguments.reply_to) is None:
            raise ValueError(f"当前场景没有平台消息 {arguments.reply_to}")
        collected_id = None
        needle_for_fuzzy: str | None = None
        if arguments.candidate is not None:
            if arguments.candidate > len(self.sticker_candidates):
                raise ValueError(f"本轮预览的表情候选中没有编号 {arguments.candidate}")
            chosen = self.sticker_candidates[arguments.candidate - 1]
            if isinstance(chosen, int):
                collected_id, matches = chosen, []
            else:
                matches = [chosen]
        elif arguments.file is not None:
            sticker = self.persona.stickers.get(arguments.file)
            if sticker is None:
                raise ValueError(f"当前角色没有表情文件：{arguments.file}")
            matches = [sticker]
        elif arguments.emotion is not None:
            needle_for_fuzzy = arguments.emotion
            matches = [sticker for sticker in self.persona.stickers.values()
                       if arguments.emotion.casefold() in {value.casefold() for value in sticker.emotions}]
        else:
            needle_for_fuzzy = arguments.query
            query = arguments.query.casefold()
            matches = [sticker for sticker in self.persona.stickers.values()
                       if any(query in value.casefold() for value in
                              (sticker.description, *sticker.emotions, *sticker.tags))]
        collect_enabled = self.config.learning is not None and self.config.learning.collect_stickers
        records = StickerStore(self.store) if (collected_id is not None or collect_enabled) else None
        exact_collected = (records.matches(self.config.scene, emotion=arguments.emotion, query=arguments.query)
                           if not matches and collected_id is None and records is not None else [])
        # Tolerant fallback when literal emotion/query missed both role and collected stickers.
        if not matches and collected_id is None and not exact_collected and needle_for_fuzzy is not None:
            ignore_names = (self.persona.name, *self.persona.aliases)
            scored_role = [
                (_sticker_fuzzy_score(needle_for_fuzzy, st.emotions, st.tags, st.description, ignore=ignore_names), st)
                for st in self.persona.stickers.values()
            ]
            best_role = max((sc for sc, _ in scored_role), default=0)
            if best_role > 0:
                matches = [st for sc, st in scored_role if sc == best_role]
            elif records is not None:
                all_collected = records.matches(self.config.scene, emotion=None, query=None)
                scored_col = [
                    (_sticker_fuzzy_score(needle_for_fuzzy, item["emotions"], item["tags"], item["description"],
                                          ignore=ignore_names), item)
                    for item in all_collected
                ]
                best_col = max((sc for sc, _ in scored_col), default=0)
                if best_col > 0:
                    exact_collected = [item for sc, item in scored_col if sc == best_col]
        if matches:
            usage = self.store.sticker_usage(self.config.scene, self.persona.id)
            least = min(usage.get(sticker.file, 0) for sticker in matches)
            sticker = choice([sticker for sticker in matches if usage.get(sticker.file, 0) == least])
            summary = f"角色表情 {sticker.file}：{sticker.description}"
        elif collected_id is not None or records is not None:
            if collected_id is None:
                if not exact_collected:
                    raise ValueError(f"角色及本群已采用表情无匹配：{encode(arguments.model_dump(exclude_none=True))}")
                least = min(item["uses"] for item in exact_collected)
                collected_id = choice([item for item in exact_collected if item["uses"] == least])["id"]
            sticker = records.asset(self.config.scene, collected_id)
            source = self.store.read_message(self.config.scene, sticker.source_message_seq)
            summary = (f"本群表情，来源平台消息 {source.platform_message_id} 第{sticker.source_image_index}张："
                       f"{sticker.description}")
        else:
            raise ValueError(f"角色表情无匹配：{encode(arguments.model_dump(exclude_none=True))}")
        segments = []
        if arguments.reply_to is not None:
            segments.append(Segment("reply", {"id": arguments.reply_to}))
        segments.append(Segment("image", {"summary": summary, "sub_type": 1}))
        return Expression(self.simulated_message(segments, reply_to=arguments.reply_to,
                                                 semantic_reply_to=arguments.reply_to), sticker, end_turn=arguments.end_turn)

    async def deliver_expression(self, call_id: str, expression: Expression, *,
                                 turn_id: str, channels: set[str], tool_name: str = "say",
                                 hold_expression: HoldExpression | None = None) -> tuple[str, str]:
        parts = ([expression.message] if expression.sticker is not None else
                 split_expression(expression.message, self.config.text_delivery.max_chars))
        entry_seq = await self.store.call(
            self.store.prepare_expression,
            self.config.scene, call_id, report_parts(parts, [], self.context.render),
        )
        prefix = "模拟表达：" if self.send_message is None else ""
        return await self.send_prepared_expression(entry_seq, parts, prefix=prefix, turn_id=turn_id,
                                                   sticker=expression.sticker, channels=channels,
                                                   tool_name=tool_name, hold_expression=hold_expression)

    async def send_prepared_expression(self, entry_seq: int, parts: list[ChatMessage],
                                       *, prefix: str = "", turn_id: str | None = None,
                                       sticker: PersonaSticker | CollectedSticker | None = None,
                                       channels: set[str], fixed_notice: bool = False,
                                       tool_name: str = "say", hold_expression: HoldExpression | None = None) -> tuple[str, str]:
        """A fixed host notice is neither limited by nor counted toward the hourly speech limit."""
        async with self.outlet:
            self.check_send_available()
            return await self._send_prepared(entry_seq, parts, prefix=prefix, turn_id=turn_id,
                                             sticker=sticker, channels=channels, fixed_notice=fixed_notice,
                                             tool_name=tool_name, hold_expression=hold_expression)

    def _save_held_result(self, entry_seq: int, content: str) -> None:
        with self.store.db:
            self.store.db.execute("UPDATE mind_entries SET message=json_set(message,'$.content',?) WHERE seq=?",
                                  (content, entry_seq))

    async def _send_prepared(self, entry_seq: int, parts: list[ChatMessage], *, prefix: str,
                             turn_id: str | None, sticker: PersonaSticker | CollectedSticker | None,
                             channels: set[str], fixed_notice: bool, tool_name: str,
                             hold_expression: HoldExpression | None) -> tuple[str, str]:
        errors: list[str | None] = []
        settings = self.config.text_delivery
        # Snapshot now: a later append in this turn does not change why this was said.
        seen = set(channels)
        confirmed: list[tuple[int, float]] = []
        hold_sync = None if fixed_notice else getattr(hold_expression, "sync", None)
        hold_async = None if fixed_notice or callable(hold_sync) else hold_expression
        stored_sticker = (self.persona.id, sticker) if isinstance(sticker, PersonaSticker) else sticker

        def save_held(index: int) -> tuple[str, str]:
            if index == 0:
                content = f"{tool_name} 未发：发送前收到新消息，本条共 {len(parts)} 段均未发出（0/{len(parts)}）。"
                status = "held"
            else:
                sent = report_parts(parts[:index], errors, self.context.render)
                remaining_text = "\n".join(render_body(rest.segments) for rest in parts[index:])
                content = (f"{prefix}{sent}\n共 {len(parts)} 段，第 1..{index} 段已发出；"
                           f"余段因收到新消息未发：\n{remaining_text}")
                status = "partial_held"
            self._save_held_result(entry_seq, content)
            return content, status

        def start_part(index: int, part: ChatMessage, content: str) -> int | tuple[str, str]:
            if callable(hold_sync) and hold_sync(part.semantic_reply_to):
                return save_held(index)
            # Commit the send intent under the same write lock as the arbitration.
            return self.store.start_expression_part(
                entry_seq, part, prefix + content, persona_id=self.persona.id, turn_id=turn_id, sticker=stored_sticker)

        try:
            for index, part in enumerate(parts):
                if index:
                    delay = min(settings.max_interval_seconds,
                                max(settings.min_interval_seconds, part_length(part) / settings.chars_per_second))
                    await asyncio.sleep(delay)
                if hold_async is not None and await hold_async(part.semantic_reply_to):
                    return await self.store.call(save_held, index)
                self.check_send_available()
                if index == 0 and not fixed_notice:
                    try:
                        self.check_speech()
                    except LimitReached as error:
                        await self.store.call(self.store.expression_error, entry_seq, str(error))
                        raise
                part.time = self.now()
                simulate(part, self.send_message is None)
                content = report_parts(parts, [*errors, None], self.context.render)
                message_seq = await self.store.call(start_part, index, part, content)
                if isinstance(message_seq, tuple):
                    return message_seq
                errors.append(None)
                self.notify()
                if self.send_message is None:
                    log_sent(message_seq, part, None, index=index, parts=len(parts))
                    self.sent(message_seq, part, None, turn_id=turn_id)
                    if index == 0 and not fixed_notice:
                        await self.store.call(record_speech, self.store, self.config.scene)
                if self.send_message is not None:
                    result = await self.send_message(part, image_bytes=None if sticker is None else sticker.data)
                    part.send_status, part.platform_message_id = result.status, result.platform_message_id
                    errors[-1] = result.error
                    log_sent(message_seq, part, result.error, index=index, parts=len(parts))
                    content = report_parts(parts, errors, self.context.render)
                    kept = await self.store.call(self.store.finish_expression, (message_seq, entry_seq), part,
                                                 prefix + content, turn_id=turn_id)
                    self.sent(kept, part, result.error, turn_id=turn_id)
                    if result.status == "sent":
                        confirmed.append((kept, self.now()))
                    # The host send hold returns simulated; speech still counts so limits behave as when sending.
                    if index == 0 and not fixed_notice and result.status in {"sent", "unconfirmed", "simulated"}:
                        await self.store.call(record_speech, self.store, self.config.scene)
                    self.notify()
                    if result.status not in {"sent", "simulated"}:
                        break
        finally:
            if (confirmed and self.config.learning is not None and self.config.learning.reply_effects):
                ReplyEffectStore(self.store).record(
                    self.config.scene, entry_seq, turn_id=turn_id, channels=sorted(seen),
                    sent=confirmed, planned_parts=len(parts),
                )
                if self.on_reply_sample is not None:
                    self.on_reply_sample()
        states = {part.send_status for part in parts[:len(errors)]}
        status = "partial" if len(states) > 1 else parts[len(errors) - 1].send_status
        return content, status

    async def send_plugin_content(self, plugin: str, content: Sequence[Content], *, reply_to: str | None,
                                  reply_prompt: str = "next_plugin_reply.md", report_to_mind: bool = True) -> Sent:
        """Send ordered plugin content through one scene outlet and retain actual results.

        Host commands use the same outlet with their own ``reply_prompt``; ``plugin`` is then the command.
        A command whose effect the mind learns from host state passes ``report_to_mind=False``.
        """
        self.check_send_available()
        prepared = await prepare_parts(plugin, content, self.config.text_delivery.max_chars, reply_to)
        quote = reply_to if prepared[0].audio_bytes is None else None
        if quote is not None and self.store.find_message(self.config.scene, quote) is None:
            raise ValueError(f"当前场景没有平台消息 {quote}")
        parts = [self.simulated_message(part.segments, reply_to=quote if index == 0 else None)
                 for index, part in enumerate(prepared)]
        settings = self.config.text_delivery
        errors: list[str | None] = []
        interruption: str | None = None
        async with self.outlet:
            try:
                for index, part in enumerate(parts):
                    if index:
                        await asyncio.sleep(min(settings.max_interval_seconds, max(
                            settings.min_interval_seconds, part_length(part) / settings.chars_per_second)))
                    self.check_send_available()
                    part.time = self.now()
                    simulate(part, self.send_message is None)
                    errors.append(None)
                    image = prepared[index].image
                    seq = await self.store.call(self.store.start_outgoing, part, persona_id=self.persona.id,
                                                image=(None if image is None else (image, prepared[index].description)))
                    if self.exclude_from_memory is not None:
                        self.exclude_from_memory(seq)
                    self.notify()
                    if self.send_message is None:
                        log_sent(seq, part, None, index=index, parts=len(parts), plugin=plugin)
                        self.sent(seq, part, None, plugin=plugin)
                        continue
                    audio_bytes = prepared[index].audio_bytes
                    if audio_bytes is not None:
                        result = await self.send_message(part, audio_bytes=audio_bytes)
                    else:
                        result = await self.send_message(part, image_bytes=None if image is None else image.data)
                    part.send_status, part.platform_message_id = result.status, result.platform_message_id
                    errors[-1] = result.error
                    log_sent(seq, part, result.error, index=index, parts=len(parts), plugin=plugin)
                    kept = await self.store.call(self.store.finish_expression, (seq, None), part, "")
                    self.sent(kept, part, result.error, plugin=plugin)
                    self.notify()
                    if result.status not in {"sent", "simulated"}:
                        break
            except BaseException as error:
                interruption = f"{type(error).__name__}: {error}"
                raise
            finally:
                if errors:
                    report = report_parts(parts, errors, self.context.render)
                    if interruption is not None:
                        report += "\n" + interruption
                if errors and report_to_mind:
                    moment = datetime.fromtimestamp(self.now(), ZoneInfo(self.config.timezone)).isoformat(timespec="seconds")
                    PluginStore(self.store).add_plugin_event(self.config.scene, plugin, "reply", Template(
                        read_prompt(reply_prompt)).substitute(
                        plugin=plugin, time=moment,
                        report=("模拟表达：" if self.send_message is None else "") + report).strip())
                    self.notify()
        states = {part.send_status for part in parts[:len(errors)]}
        status = "partial" if len(states) > 1 else parts[len(errors) - 1].send_status
        return Sent(status, report, tuple(part.platform_message_id for part in parts[:len(errors)]
                                         if part.send_status in {"sent", "simulated"}))

    def simulated_message(self, segments: list[Segment], *, reply_to: str | None = None,
                          semantic_reply_to: str | None = None) -> ChatMessage:
        return ChatMessage(
            id=str(uuid4()), platform=self.config.bot_id.split(":", 1)[0], bot_id=self.config.bot_id, scene=self.config.scene, platform_message_id=None,
            sender=Sender(self.config.bot_id, self.persona.name, None, None), time=self.now(),
            segments=segments, reply_to=reply_to, mentions_bot=False, semantic_reply_to=semantic_reply_to,
            is_self=True, send_status="simulated",
        )
