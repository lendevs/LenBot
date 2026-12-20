"""One model request, shared by chat turns and explicit plugin generation."""

from collections.abc import Awaitable, Callable
import logging
import time
from contextlib import nullcontext
from typing import Literal, Protocol

from ..config import SharedConfig
from ..chat.recap import CompactionPlan, ContextBudgetError, estimate_text_request
from .client import ChatModel, ModelHTTPError, ModelOutputLimitError, ModelProtocolError, ModelReply, parse_token_usage
from .slots import ModelSlots
from .projection import project_messages
from hashlib import sha256
from .tokens import token_record
from ..storage.store import Store
from ..plugins.store import PluginStore
from ..runtime.logs import log_event

logger = logging.getLogger(__name__)
# Panel names of request roles; recap names its own setting.
ROLE_NAMES = {"mind": "聊天", "upkeep": "整理回合", "vision": "看图", "memory": "记忆摘要",
              "worker": "后台任务", "learner": "插件生成", "pulse": "语义脉冲"}


class ChatRequest(Protocol):
    """The scene request callback used by expression and image tools."""

    def __call__(self, turn_id: str, role: Literal["mind", "recap", "vision"],
                 messages: list[dict], tools: list[dict], *,
                 recap_target: CompactionPlan | None = None,
                 expression_ids: list[int] | None = None,
                 input_estimate: tuple[int, str] | None = None) -> Awaitable[ModelReply]: ...


def request_estimate(config: SharedConfig, store: Store, model: ChatModel, *, scene: str, role: str,
                     messages: list[dict], tools: list[dict], output_tokens: int,
                     plugin: str | None = None) -> tuple[int, str]:
    """Actual prior input plus changed-material estimates, never cached-token discounts."""
    binding = config.binding(role)
    messages = project_messages(messages, binding.history_policy)
    estimated = estimate_text_request(messages, tools, output_tokens)
    images = any(isinstance(message.get('content'), list) and any(
        block['type'] == 'image_url' for block in message['content']) for message in messages)
    if images:
        return estimated, 'text_estimate_images_unknown'
    # The usage anchor is the scene's last chat call. A plugin prompt never extends the chat session's
    # prefix, so a plugin request, whatever role it uses, skips the lookup.
    previous = store.last_mind_usage(scene) if role == 'mind' and plugin is None else None
    if previous is not None:
        request, usage = previous
        tokens = parse_token_usage(usage)
        prior = project_messages(request['messages'], binding.history_policy)
        settings = request['settings']
        same_binding = (request['provider'] == binding.provider
                        and settings.get('api') == model.settings.api
                        and settings.get('base_url') == model.settings.base_url
                        and settings.get('model') == model.settings.model
                        and request.get('history_policy') == binding.history_policy)
        previous_images = any(isinstance(message.get('content'), list) and any(
            block['type'] == 'image_url' for block in message['content']) for message in request['messages'])
        if (tokens is not None and tokens.prompt_tokens is not None and same_binding
                and not previous_images and request['tools'] == tools):
            shared_len = 0
            for message, previous_message in zip(messages, prior):
                if message != previous_message:
                    break
                shared_len += 1
            if shared_len >= 2 or (shared_len == 1 and shared_len >= len(prior) - 1):
                old_estimate = estimate_text_request(prior, tools, 0)
                return tokens.prompt_tokens + estimated - old_estimate, 'usage_assisted'
    return estimated, 'utf8_bytes_estimate'


async def request_model(config: SharedConfig, store: Store, model: ChatModel,
                        messages: list[dict], tools: list[dict], *, scene: str, role: str,
                        turn_id: str | None = None, plugin: str | None = None,
                        slots: ModelSlots | None = None, direct: bool = False,
                        output_tokens: int | None = None,
                        validate: Callable[[ModelReply], None] | None = None,
                        append_to_scene: bool = False,
                        expression_ids: list[int] | None = None,
                        input_estimate: tuple[int, str] | None = None,
                        notify: Callable[[], None] | None = None,
                        trace: Callable[[dict], None] | None = None,
                        recall_items: list[dict] | None = None, quick: bool = False,
                        history_message_count: int | None = None) -> ModelReply:
    binding = config.binding(role)
    messages = project_messages(messages, binding.history_policy)
    tokens = binding.max_output_tokens if output_tokens is None else output_tokens
    session_id = None
    if binding.history_policy == "omit-reasoning":
        # Upkeep and recap continue the mind session, so they share the mind's cache affinity.
        session_id = sha256(f"{config.database.resolve()}:{scene}:{'mind' if role in {'upkeep', 'recap'} else role}"
                            .encode()).hexdigest()
    if input_estimate is None:
        estimated, method = request_estimate(config, store, model, scene=scene, role=role,
                                             messages=messages, tools=tools, output_tokens=tokens, plugin=plugin)
    else:
        input_tokens, method = input_estimate
        estimated = input_tokens + tokens
    if estimated > binding.context_window_tokens:
        scope = "文本部分" if role == "vision" else "请求"
        raise ContextBudgetError(
            f"{role} {scope}含预留输出估算 {estimated} token，超过配置窗口 {binding.context_window_tokens}，请调大窗口或调小输出上限")
    effective = model.settings
    effort = (config.recap_reasoning_effort if role == "recap"
              else getattr(binding, "quick_reasoning_effort", None) if quick else None)
    if effort is not None:
        effective = effective.with_effort(effort)
    # Only the original binding distinguishes the default from an explicit 60-second limit.
    if role == "upkeep" and effective.timeout_seconds == 60 and "timeout_seconds" not in binding.model_fields_set:
        effective = effective.model_copy(update={"timeout_seconds": 90.0})
    settings = {**effective.model_dump(exclude={"api_key"}), "max_output_tokens": tokens}
    admission = slots.slot(direct=direct, background=role == 'upkeep' and not direct,
                           scene=scene) if slots is not None else nullcontext()
    async with admission:
        request = {"settings": settings, "messages": messages, "tools": tools, "provider": binding.provider,
                   **({"recall_items": recall_items} if recall_items is not None else {}),
                   "estimate_method": method,
                   **({"expression_ids": expression_ids} if expression_ids is not None else {}),
                   **({"estimated_text_tokens": estimated, "estimated_total_tokens": None} if role == "vision"
                      else {"estimated_total_tokens": estimated}),
                   "context_window_tokens": binding.context_window_tokens,
                   "history_policy": binding.history_policy, "session_id": session_id}
        call_id = None

        def begin() -> None:
            nonlocal call_id
            # Keep the committed ID even if cancellation arrives while the database call is awaited.
            call_id = (PluginStore(store).start_plugin_call(scene, plugin, role, request) if plugin is not None
                       else store.start_scene_call(scene, role, request) if turn_id is None
                       else store.start_call(turn_id, role, request))

        started = time.monotonic()
        reply = None
        retries = 0

        def retried() -> None:
            nonlocal retries
            retries += 1

        try:
            await store.call(begin)
            if trace is not None:
                trace({'kind': 'model', 'phase': 'start', 'call_id': call_id, 'role': role})
            if notify is not None:
                notify()
            reply = await model.complete(messages, tools, max_output_tokens=tokens, session_id=session_id,
                                         settings=None if effective is model.settings else effective,
                                         on_retry=retried,
                                         **({"history_message_count": history_message_count}
                                            if history_message_count is not None else {}))
            if validate is not None:
                validate(reply)
        except BaseException as error:
            if call_id is None:
                raise
            if isinstance(error, ModelOutputLimitError):
                if role == "recap":
                    error.describe(tokens, "回想", "系统 → 设置 → 高级 → 上下文压缩 → 回想最大长度")
                else:
                    page = ROLE_NAMES["mind"] if binding is config.models.roles.mind else ROLE_NAMES.get(role, role)
                    error.describe(tokens, ROLE_NAMES.get(role, role), f"模型 → {page} → 最长输出")
            response = None if reply is None else {"message": reply.message, "finish_reason": reply.finish_reason, "raw": reply.response}
            usage = None if reply is None else reply.usage
            token_usage = None if reply is None else reply.token_usage
            if isinstance(error, ModelHTTPError):
                response = error.response
            if isinstance(error, ModelProtocolError):
                response, usage, token_usage = error.response, error.usage, error.token_usage
            await store.call(store.end_call, call_id, response, usage, f"{type(error).__name__}: {error}",
                             tokens=token_record(token_usage), model=(binding.provider, binding.model), retries=retries)
            log_event(logger, 'model_call', level=logging.WARNING, call_id=call_id, role=role, model=binding.model,
                      provider=binding.provider, **({'plugin': plugin} if plugin else {}), status='failed', tokens=token_record(token_usage),
                      retries=retries,
                      error=error if isinstance(error, Exception) else None)
            if notify is not None:
                notify()
            if trace is not None:
                trace({'kind': 'model', 'phase': 'end', 'call_id': call_id, 'role': role,
                       'elapsed_seconds': time.monotonic() - started, 'tokens': token_record(token_usage),
                       'error': f'{type(error).__name__}: {error}'})
            raise
        # The reply is saved on the database thread; a cancellation here still leaves the call recorded as ended.
        await store.call(store.end_call, call_id,
                         {"message": reply.message, "finish_reason": reply.finish_reason, "raw": reply.response},
                         reply.usage, tokens=token_record(reply.token_usage), model=(binding.provider, binding.model),
                         append_to_scene=scene if append_to_scene else None, retries=retries)
        log_event(logger, 'model_call', call_id=call_id, role=role, model=binding.model, provider=binding.provider,
                  **({'plugin': plugin} if plugin else {}), status='ok', finish_reason=reply.finish_reason, tokens=token_record(reply.token_usage),
                  retries=retries)
        if notify is not None:
            notify()
        if trace is not None:
            trace({'kind': 'model', 'phase': 'end', 'call_id': call_id, 'role': role,
                   'elapsed_seconds': time.monotonic() - started, 'tokens': token_record(reply.token_usage), 'error': None})
        return reply
