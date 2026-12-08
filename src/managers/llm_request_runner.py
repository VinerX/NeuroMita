# src/managers/llm_request_runner.py
from __future__ import annotations
from core.error_utils import format_exception

import concurrent.futures
from hashlib import sha256
import os
import threading
import time
from typing import Any, Callable, Optional

from main_logger import logger
from core.cancellation import CancellationToken, OperationCancelledError
from core.events import Events
from core.executors import PoolSaturated, Pools, executors
from core.performance_trace import get_trace, perf_mark
from handlers.llm_providers.errors import (
    LLMProviderError,
    build_configuration_error,
    build_provider_error,
    coerce_provider_error,
)
from utils import _, save_combined_messages

from managers.api_preset_resolver import ApiPresetResolver, PresetSettings
from handlers.llm_providers.base import LLMResponse, StreamCallback
from handlers.llm_providers.base import RequestCancellation
from handlers.llm_providers.streaming import (
    StreamDeadlineExceeded,
    StreamDeadlinePolicy,
    StreamEventChannel,
    StreamSupervisor,
)
from managers.provider_manager import ProviderManager
from services.provider_readiness import ProviderReadiness


class LLMRequestRunner:
    """
    Отвечает только за:
    - retry loop
    - timeout выполнения provider_manager.generate
    - задержку между попытками
    - ротацию ключей через ApiPresetResolver

    """

    def __init__(
        self,
        settings: Any,
        preset_resolver: ApiPresetResolver,
        event_bus: Any,
    ):
        self.settings = settings
        self.preset_resolver = preset_resolver
        self.event_bus = event_bus
        self._run_state = threading.local()
        self._shutdown_event = threading.Event()
        self.last_error = None
        self._abort_chain = False
        self.provider_manager = ProviderManager()
        self.provider_readiness = ProviderReadiness()
        self._readiness_salt = os.urandom(16)

    @property
    def last_error(self) -> Optional[LLMProviderError]:
        return getattr(self._run_state, "last_error", None)

    @last_error.setter
    def last_error(self, value: Optional[LLMProviderError]) -> None:
        self._run_state.last_error = value

    @property
    def _abort_chain(self) -> bool:
        return bool(getattr(self._run_state, "abort_chain", False))

    @_abort_chain.setter
    def _abort_chain(self, value: bool) -> None:
        self._run_state.abort_chain = bool(value)

    def _configured_provider_revision(self):
        try:
            chain = self.preset_resolver.resolve_chain(None)
        except Exception:
            chain = []
        values = [(item.protocol_id, item.provider_name, item.api_url, item.api_model,
                   item.api_key, tuple(item.reserve_keys or [])) for item in chain]
        revision = sha256(self._readiness_salt + repr(values).encode()).hexdigest()
        configured = any(bool(item.api_url and item.api_model) for item in chain)
        return revision, configured

    def provider_health(self):
        revision, configured = self._configured_provider_revision()
        return self.provider_readiness.status(revision, configured=configured)

    def main_dialogue_health_ticket(self, preset_id, request_id):
        if preset_id is not None and str(preset_id) != str(self.settings.get("LAST_API_PRESET_ID", 0)):
            return None  # Another character-specific preset is not proof of the configured default.
        revision, _ = self._configured_provider_revision()
        return self.provider_readiness.ticket(revision, request_id)

    def _record_provider_health(self, context, outcome):
        ticket = context.get("readiness_ticket") if isinstance(context, dict) else None
        if ticket is not None:
            revision, _ = self._configured_provider_revision()
            self.provider_readiness.record(revision, ticket, outcome)

    @staticmethod
    def _classify_provider_health(error):
        if error is None:
            return "ignore"
        code = str(error.code or "").lower()
        if "timeout" in code or error.status_code == 429:
            return "ambiguous"
        if error.status_code in {401, 403, 502, 503, 504} or code in {
                "network.connection_error", "network.connection", "network.connect",
                "transport.unreachable", "provider.unavailable"}:
            return "terminal"
        return "ignore"  # Invalid prompts, schemas, tool calls and cancellation are not outages.

    def run(
        self,
        *,
        messages: list,
        preset_id: Optional[int],
        stream_callback: Optional[StreamCallback],
        build_request: Callable[[PresetSettings, str], Any],
        max_attempts: int,
        retry_delay: float,
        request_timeout: float,
        suppress_failure_events: bool = False,
        trace_id: str | None = None,
        cancellation: CancellationToken | None = None,
        failure_context: dict[str, Any] | None = None,
    ) -> Optional[LLMResponse]:
        if messages is None:
            messages = []
        self.last_error = None
        self._abort_chain = False
        if cancellation is not None:
            cancellation.raise_if_cancelled()

        try:
            preset_chain = self.preset_resolver.resolve_chain(preset_id)
        except Exception as e:
            logger.error(f"[LLMRequestRunner] Failed to resolve preset chain: {format_exception(e)}", exc_info=True)
            return LLMResponse(text=None, error_message=f"Failed to resolve preset: {format_exception(e)}")

        if not preset_chain:
            self._record_provider_health(failure_context, "configuration")
            logger.error("[LLMRequestRunner] Empty preset chain (no main, no fallbacks).")
            return LLMResponse(text=None, error_message="Empty preset chain (no main, no fallbacks).")

        total_presets = len(preset_chain)
        capacity_targets = [
            (preset.provider_name, preset.api_url.rstrip("/"), preset.api_model)
            for preset in preset_chain
        ] if total_presets > 1 else []
        last_response: Optional[LLMResponse] = None
        stream_channel_holder: list[Optional[StreamEventChannel]] = [None]
        for chain_idx, base_preset in enumerate(preset_chain, start=1):
            if cancellation is not None:
                cancellation.raise_if_cancelled()
            preset_label = base_preset.preset_name or f"preset#{chain_idx}"
            if chain_idx > 1:
                logger.warning(
                    f"[LLMRequestRunner] Switching to fallback {chain_idx}/{total_presets}: "
                    f"'{preset_label}' model='{base_preset.api_model}'"
                )

            response = self._run_on_preset(
                base_preset=base_preset,
                messages=messages,
                build_request=build_request,
                pm=self.provider_manager,
                max_attempts=int(max_attempts),
                retry_delay=float(retry_delay),
                request_timeout=float(request_timeout),
                suppress_failure_events=bool(suppress_failure_events),
                chain_pos=chain_idx,
                chain_total=total_presets,
                capacity_fallback_available=any(
                    target != capacity_targets[chain_idx - 1]
                    for target in capacity_targets[chain_idx:]
                ),
                stream_channel_holder=stream_channel_holder,
                trace_id=trace_id,
                operation_cancellation=cancellation,
            )
            last_response = response
            if response and not response.error_message and (response.text or response.tool_calls):
                self.last_error = None
                if stream_channel_holder[0] is not None:
                    stream_channel_holder[0].complete(response)
                if chain_idx > 1:
                    logger.info(f"[LLMRequestRunner] Fallback preset '{preset_label}' succeeded.")
                self._record_provider_health(failure_context, "ok")
                return response
            if self._abort_chain:
                break

        # Вся цепочка пресетов исчерпана — терминальный отказ генерации.
        terminal_summary = (
            self.last_error.to_console_summary()
            if self.last_error is not None
            else "unknown generation failure"
        )
        logger.error("All generation attempts failed across preset chain: %s", terminal_summary)
        self._record_provider_health(failure_context, self._classify_provider_health(self.last_error))
        if self.last_error and not suppress_failure_events:
            provider_error = self.last_error.to_payload()
            failure_payload = {
                "error": self.last_error.to_user_message(),
                "details": self.last_error.to_console_summary(),
                "provider_error": provider_error,
            }
            context = failure_context if isinstance(failure_context, dict) else {}
            for key in ("message_id", "character_id"):
                value = context.get(key)
                if value:
                    failure_payload[key] = str(value)
            self.event_bus.emit(Events.Model.ON_FAILED_RESPONSE, failure_payload)
        if stream_channel_holder[0] is not None and self.last_error is not None:
            stream_channel_holder[0].fail(self.last_error)
        if last_response is not None:
            return last_response
        return LLMResponse(text=None, error_message="All generation attempts failed.")

    def _run_on_preset(
        self,
        *,
        base_preset: PresetSettings,
        messages: list,
        build_request: Callable[[PresetSettings, str], Any],
        pm: Any,
        max_attempts: int,
        retry_delay: float,
        request_timeout: float,
        suppress_failure_events: bool,
        chain_pos: int,
        chain_total: int,
        stream_channel_holder: list[Optional[StreamEventChannel]],
        capacity_fallback_available: bool = False,
        trace_id: str | None = None,
        operation_cancellation: CancellationToken | None = None,
    ) -> LLMResponse:
        preset_tag = f"[{chain_pos}/{chain_total} {base_preset.preset_name}]"

        last_error_message: Optional[str] = None
        last_provider_name: Optional[str] = None
        last_model_name: Optional[str] = None

        for attempt in range(1, max_attempts + 1):
            if operation_cancellation is not None:
                operation_cancellation.raise_if_cancelled()
            logger.info(f"{preset_tag} Generation attempt {attempt}/{max_attempts}")

            if self._debug_dumps_enabled():
                try:
                    _base = os.environ.get("NEUROMITA_BASE_DIR", "")
                    _log_path = os.path.join(_base, "SavedMessages", "last_attempt_log") if _base else "SavedMessages/last_attempt_log"
                    executors().try_submit(Pools.DEBUG_DUMP, save_combined_messages, list(messages), _log_path)
                except Exception:
                    pass

            preset_attempt = self.preset_resolver.apply_key_rotation(base_preset, attempt)
            effective_model = (preset_attempt.api_model or "").strip()
            last_provider_name = preset_attempt.provider_name
            last_model_name = effective_model

            try:
                req = build_request(preset_attempt, effective_model)
            except Exception as e:
                logger.error(f"{preset_tag} Failed to build request: {format_exception(e)}", exc_info=True)
                last_error_message = f"Failed to build request: {format_exception(e)}"
                self.last_error = build_provider_error(
                    provider=getattr(preset_attempt, "provider_name", "unknown"),
                    provider_message=last_error_message,
                    url=getattr(preset_attempt, "api_url", None),
                )
                req = None

            if req is None:
                if attempt < max_attempts:
                    if not suppress_failure_events:
                        self.event_bus.emit(Events.Model.ON_FAILED_RESPONSE_ATTEMPT)
                    if self._shutdown_event.wait(max(0.0, float(retry_delay))):
                        self._abort_chain = True
                        break
                continue

            req.extra = dict(getattr(req, "extra", None) or {})
            req.extra.setdefault("http_timeout_seconds", float(request_timeout))
            if req.stream:
                req.extra.setdefault("http_read_timeout_seconds", float(request_timeout))
                if stream_channel_holder[0] is None:
                    stream_channel_holder[0] = StreamEventChannel(req)
                else:
                    stream_channel_holder[0].set_provider_display_name(
                        req.provider_display_name or req.provider_name
                    )
                req.extra["_stream_event_channel"] = stream_channel_holder[0]
            cancellation = RequestCancellation(operation_cancellation)
            req.extra["_request_cancellation"] = cancellation

            validation_error = self._validate_request(req)
            if validation_error is not None:
                self.last_error = validation_error
                last_error_message = validation_error.to_user_message()
                logger.error(
                    f"{preset_tag} Generation attempt {attempt} aborted before provider call: "
                    f"{validation_error.to_console_summary()}"
                )
                break

            attempt_trace = get_trace(trace_id)
            attempt_token = attempt_trace.start_span(
                "llm.attempt",
                preset=base_preset.preset_name,
                provider=getattr(req, "provider_name", "unknown"),
                model=getattr(req, "model", ""),
                attempt=attempt,
                attempt_id=f"{chain_pos}:{attempt}",
                fallback=chain_pos > 1,
            ) if attempt_trace is not None else -1

            def finish_attempt(**attrs):
                if attempt_trace is not None:
                    attempt_trace.finish_span(attempt_token, **attrs)

            attempt_error_type = ""
            try:
                response = self._call_with_timeout(
                    pm.generate,
                    args=(req,),
                    timeout=request_timeout,
                    cancellation=cancellation,
                    stream_policy=(StreamDeadlinePolicy.for_request(req) if req.wire_stream else None),
                    trace_id=trace_id,
                    attempt=attempt,
                    attempt_id=f"{chain_pos}:{attempt}",
                    provider=getattr(req, "provider_name", "unknown"),
                    model=getattr(req, "model", ""),
                )
                if operation_cancellation is not None:
                    operation_cancellation.raise_if_cancelled()
                if response and not response.error_message and (response.text or response.tool_calls):
                    finish_attempt(result="success", fallback=chain_pos > 1)
                    self.last_error = None
                    return response

                if response:
                    last_provider_name = response.provider_name or last_provider_name
                    last_model_name = response.model or last_model_name
                    finish_reason = f", finish_reason={response.finish_reason}" if response.finish_reason else ""
                    last_error_message = response.error_message or f"Provider returned empty response{finish_reason}."
                    self.last_error = build_provider_error(
                        provider=last_provider_name or getattr(req, "provider_name", "unknown"),
                        provider_message=last_error_message,
                        url=getattr(req, "api_url", None),
                    )
                    logger.debug(
                        "Generation attempt %s returned no text; delegated to retry policy: "
                        "provider=%s, model=%s%s, error=%s",
                        attempt,
                        last_provider_name,
                        last_model_name,
                        finish_reason,
                        last_error_message,
                    )
                else:
                    last_error_message = "Provider returned no response object."
                    self.last_error = build_provider_error(
                        provider=getattr(req, "provider_name", "unknown"),
                        provider_message=last_error_message,
                        url=getattr(req, "api_url", None),
                    )
                    logger.debug(
                        "Generation attempt %s returned no response object; delegated to retry policy.",
                        attempt,
                    )
            except OperationCancelledError:
                finish_attempt(result="cancelled", error_type="OperationCancelledError")
                raise
            except concurrent.futures.TimeoutError:
                if operation_cancellation is not None and operation_cancellation.cancelled:
                    finish_attempt(result="cancelled", error_type="OperationCancelledError")
                    operation_cancellation.raise_if_cancelled()
                attempt_error_type = "TimeoutError"
                last_error_message = cancellation.reason or f"Attempt {attempt} timed out after {request_timeout}s."
                retryable_before_response = bool(
                    (req.wire_stream and not cancellation.response_body_started)
                    or (
                        not req.wire_stream
                        and not cancellation.response_headers_received
                    )
                )
                self._abort_chain = not retryable_before_response
                logger.debug("%s %s", preset_tag, last_error_message)
                self.last_error = LLMProviderError(
                    provider=getattr(req, "provider_name", "unknown"),
                    friendly_message=_("Ошибка сети - Сервер не ответил вовремя.", "Network error - The server did not respond in time."),
                    provider_message=last_error_message,
                    retryable=retryable_before_response,
                    code=(
                        "stream.timeout_before_body"
                        if req.wire_stream and retryable_before_response
                        else "request.timeout_before_response"
                        if retryable_before_response
                        else "timeout.attempt"
                    ),
                    phase="stream" if req.wire_stream else "request",
                    url=getattr(req, "api_url", None),
                )
            except Exception as e:
                if operation_cancellation is not None and operation_cancellation.cancelled:
                    finish_attempt(result="cancelled", error_type="OperationCancelledError")
                    operation_cancellation.raise_if_cancelled()
                attempt_error_type = type(e).__name__
                last_error_message = f"Error during generation attempt {attempt}: {format_exception(e)}"
                self.last_error = coerce_provider_error(
                    getattr(req, "provider_name", "unknown"),
                    e,
                    url=getattr(req, "api_url", None),
                )

            if req.wire_stream and cancellation.response_body_started and self.last_error is not None:
                self._abort_chain = True
                self.last_error.retryable = False
                self.last_error.code = self.last_error.code or (
                    "stream.interrupted_after_output"
                    if cancellation.has_meaningful_stream_event
                    else "stream.interrupted_after_body_started"
                )
                self.last_error.phase = self.last_error.phase or "stream"

            if (
                capacity_fallback_available
                and not self._abort_chain
                and self.last_error is not None
                and self.last_error.retryable
                and self.last_error.status_code == 503
            ):
                finish_attempt(result="fallback", error_type=attempt_error_type or type(self.last_error).__name__)
                logger.warning("%s Service unavailable (503); advancing to fallback without another attempt.", preset_tag)
                break

            should_retry = bool(
                attempt < max_attempts and (
                    self.last_error is None or bool(getattr(self.last_error, "retryable", False))
                )
            )
            if should_retry:
                finish_attempt(
                    result="retry",
                    error_type=attempt_error_type
                    or (type(self.last_error).__name__ if self.last_error is not None else ""),
                )
                logger.warning(
                    "%s Generation attempt %s/%s failed; retrying: %s",
                    preset_tag,
                    attempt,
                    max_attempts,
                    self.last_error.to_console_summary() if self.last_error else last_error_message,
                )
                if not suppress_failure_events:
                    error_payload = self.last_error.to_payload() if self.last_error else None
                    self.event_bus.emit(Events.Model.ON_FAILED_RESPONSE_ATTEMPT, {
                        "attempt": attempt,
                        "max_attempts": max_attempts,
                        "provider_error": error_payload,
                    })
                retry_wait = self._resolve_retry_delay(retry_delay, self.last_error)
                if self._wait_before_retry(retry_wait, operation_cancellation):
                    self._abort_chain = True
                    break
            elif attempt < max_attempts and self.last_error is not None:
                finish_attempt(
                    result="error",
                    error_type=attempt_error_type or type(self.last_error).__name__,
                )
                logger.debug(
                    f"{preset_tag} Stopping retries after non-retryable failure: "
                    f"{self.last_error.to_console_summary()}"
                )
                break
            else:
                finish_attempt(
                    result="error",
                    error_type=attempt_error_type
                    or (type(self.last_error).__name__ if self.last_error is not None else ""),
                )

        logger.debug("%s Preset attempts exhausted: %s", preset_tag, last_error_message or "unknown failure")
        return LLMResponse(
            text=None,
            model=last_model_name,
            provider_name=last_provider_name,
            error_message=(
                self.last_error.to_user_message()
                if self.last_error
                else last_error_message or "All generation attempts failed."
            ),
            error_details=(self.last_error.to_payload() if self.last_error else None),
        )

    def _call_with_timeout(
        self,
        func,
        args=(),
        kwargs=None,
        timeout: float = 30.0,
        cancellation: RequestCancellation | None = None,
        stream_policy: StreamDeadlinePolicy | None = None,
        trace_id: str | None = None,
        attempt: int | None = None,
        attempt_id: str | None = None,
        provider: str = "",
        model: str = "",
    ):
        """Вызвать func с ограничением по времени.

        Раньше здесь был `with ThreadPoolExecutor(...)`: его __exit__ делает
        shutdown(wait=True), поэтому после TimeoutError вызывающий всё равно
        досиживал до конца HTTP-запроса — таймаут был декоративным. Плюс на
        каждую попытку создавался новый пул.
        """
        if kwargs is None:
            kwargs = {}
        pool = executors().pool(Pools.LLM_HTTP)
        perf_mark(
            trace_id,
            "llm.http_enqueued",
            attempt=attempt,
            attempt_id=attempt_id,
            provider=provider,
            model=model,
        )

        def provider_call():
            perf_mark(
                trace_id,
                "llm.http_started",
                attempt=attempt,
                attempt_id=attempt_id,
                provider=provider,
                model=model,
            )
            return func(*args, **kwargs)

        try:
            future = pool.try_submit(provider_call)
        except PoolSaturated as exc:
            raise RuntimeError(
                "LLM HTTP pool is saturated by unfinished provider requests"
            ) from exc
        if stream_policy is None:
            deadline = time.monotonic() + max(0.0, float(timeout))
            while True:
                if cancellation is not None and cancellation.cancelled:
                    self._cancel_future(future, pool)
                    cancellation.raise_if_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._abort_future(
                        future,
                        pool,
                        cancellation,
                        reason=f"Provider attempt exceeded {timeout:.1f}s.",
                        grace_timeout=timeout,
                    )
                try:
                    return future.result(timeout=min(0.1, remaining))
                except concurrent.futures.TimeoutError:
                    continue

        supervisor = StreamSupervisor(cancellation, stream_policy)
        while True:
            if cancellation is not None and cancellation.cancelled:
                self._cancel_future(future, pool)
                cancellation.raise_if_cancelled()
            try:
                supervisor.raise_if_expired()
            except StreamDeadlineExceeded as exc:
                self._abort_future(
                    future,
                    pool,
                    cancellation,
                    reason=format_exception(exc),
                    grace_timeout=supervisor.poll_interval,
                )
            try:
                return future.result(timeout=supervisor.poll_interval)
            except concurrent.futures.TimeoutError:
                if future.done():
                    return future.result()

    @staticmethod
    def _cancel_future(future, pool) -> None:
        future.cancel()
        if not future.done():
            pool.abandon(future)

    @staticmethod
    def _abort_future(future, pool, cancellation, *, reason: str, grace_timeout: float):
        if cancellation is not None:
            cancellation.cancel(reason)
        future.cancel()
        try:
            future.result(timeout=min(1.0, max(0.1, float(grace_timeout) * 0.05)))
        except concurrent.futures.TimeoutError:
            if not future.done():
                abandoned = pool.abandon(future)
                if abandoned:
                    logger.warning(
                        "LLM provider did not stop within the cancellation grace period; "
                        "the detached daemon worker will be ignored and its pool slot was replaced "
                        "| retired_workers=%s/%s",
                        pool.retired_workers,
                        pool.max_retired_workers,
                    )
                else:
                    retired_workers = pool.retired_workers
                    retired_limit = pool.max_retired_workers
                    replacement_reason = (
                        "retired-worker limit reached"
                        if retired_limit is not None and retired_workers >= retired_limit
                        else "replacement worker could not be started"
                    )
                    logger.error(
                        "LLM provider did not stop and its worker could not be replaced (%s); "
                        "the occupied pool slot will not be replaced until the provider returns "
                        "| retired_workers=%s/%s",
                        replacement_reason,
                        retired_workers,
                        retired_limit,
                    )
        except Exception:
            pass
        raise concurrent.futures.TimeoutError(reason)

    def _debug_dumps_enabled(self) -> bool:
        env_value = str(os.environ.get("NEUROMITA_DEBUG_DUMPS", "")).strip().lower()
        if env_value in {"1", "true", "yes", "on"}:
            return True
        try:
            return bool(self.settings.get("DEBUG_SAVE_LLM_DUMPS", False))
        except Exception:
            return False

    def _resolve_retry_delay(
        self,
        retry_delay: float,
        error: Optional[LLMProviderError],
    ) -> float:
        try:
            maximum = max(0.0, float(self.settings.get("LLM_MAX_RETRY_DELAY_SECONDS", 120.0)))
        except Exception:
            maximum = 120.0
        provider_delay = float(getattr(error, "retry_after_seconds", 0.0) or 0.0)
        return min(maximum, max(0.0, float(retry_delay), provider_delay))

    def _wait_before_retry(
        self,
        delay: float,
        cancellation: CancellationToken | None,
    ) -> bool:
        timeout = max(0.0, float(delay))
        if cancellation is None:
            return self._shutdown_event.wait(timeout)

        deadline = time.monotonic() + timeout
        while True:
            cancellation.raise_if_cancelled()
            if self._shutdown_event.is_set():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if cancellation.wait(min(0.1, remaining)):
                cancellation.raise_if_cancelled()

    def close(self) -> None:
        self._shutdown_event.set()
        self.provider_manager.close()

    def _validate_request(self, req) -> Optional[LLMProviderError]:
        provider = getattr(req, "provider_name", "unknown") or "unknown"
        url = getattr(req, "api_url", None)
        model = str(getattr(req, "model", "") or "").strip()

        if not str(provider).strip():
            return build_configuration_error(
                "unknown",
                "API provider not configured",
                url=url,
            )
        if not str(url or "").strip():
            return build_configuration_error(
                provider,
                "API preset not configured: missing API URL",
                url=url,
            )
        if not model:
            return build_configuration_error(
                provider,
                "API preset not configured: missing API model",
                url=url,
            )
        # Ключ требуем только у официальных облачных провайдеров (openai/gemini).
        # 'common' — это произвольный OpenAI-совместимый эндпоинт: помимо
        # localhost-серверов (LM Studio / Ollama) бывают и безключевые шлюзы,
        # self-hosted и LAN/туннели, поэтому ключ для него не обязателен.
        if (
            provider in {"openai", "gemini"}
            and str(url or "").startswith(("http://", "https://"))
            and "localhost" not in str(url or "").lower()
            and "127.0.0.1" not in str(url or "").lower()
            and not str(getattr(req, "api_key", "") or "").strip()
        ):
            return build_configuration_error(
                provider,
                "API preset not configured: missing API key",
                url=url,
            )
        return None
