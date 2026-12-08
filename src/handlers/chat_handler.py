from core.error_utils import format_exception
# src/handlers/chat_handler.py
import re
import threading
import uuid
from typing import List, Dict, Any, Optional

from main_logger import logger
from utils import _, mask_sensitive, redact_image_payloads

from characters.character import Character

from managers.api_preset_resolver import ApiPresetResolver
from managers.llm_request_runner import LLMRequestRunner
from managers.model_config_loader import ModelConfigLoader
from managers.tools.tool_manager import ToolManager

from handlers.llm_providers.base import LLMRequest, LLMResponse
from schemas.structured_response import StructuredResponse
from services.native_tool_calls import (
    NativeToolCallRejected,
    bridge_native_tool_response,
    configure_native_tools,
    describe_rejection,
)
from utils.openrouter_routing import (
    build_openrouter_session_id,
    normalize_openrouter_routing,
)
from handlers.llm_providers.param_mapper import build_unified_generation_params

from core.events import get_event_bus
from core.cancellation import OperationCancelledError
from core.executors import Pools, executors
from core.services import use
from services.contracts import GameLinkService


def _debug_dumps_enabled(settings: Any) -> bool:
    import os

    env_value = str(os.environ.get("NEUROMITA_DEBUG_DUMPS", "")).strip().lower()
    if env_value in {"1", "true", "yes", "on"}:
        return True
    try:
        return bool(settings.get("DEBUG_SAVE_LLM_DUMPS", False))
    except Exception:
        return False


from utils.context_token_stats import compute_token_usage as _compute_token_usage


_CONTEXT_SNAPSHOT_ID_RE = re.compile(r"^ctx_[0-9a-f]{32}$", re.IGNORECASE)


def _context_snapshot_paths(context_snapshot_id: str = "") -> list[str]:
    """Return the global fallback plus an immutable per-request snapshot path."""
    import os

    base = os.environ.get("NEUROMITA_BASE_DIR", "")
    saved = os.path.join(base, "SavedMessages") if base else "SavedMessages"
    paths = [os.path.join(saved, "last_request_context.json")]
    snapshot_id = str(context_snapshot_id or "").strip()
    if _CONTEXT_SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        paths.append(os.path.join(saved, "request_contexts", f"{snapshot_id}.json"))
    return paths


def _write_context_record(record: Dict[str, Any], context_snapshot_id: str = "") -> None:
    import json
    import os

    for path in _context_snapshot_paths(context_snapshot_id):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, indent=2)


def _save_last_request_context(req, character_name: str = "") -> None:
    """Save both the latest diagnostic context and its immutable request snapshot."""
    from datetime import datetime, timezone

    _KEEP = {
        "temperature", "max_tokens", "max_response_tokens", "top_p", "top_k",
        "presence_penalty", "frequency_penalty", "openrouter_routing",
        "openrouter_session_id",
    }
    try:
        extra_raw = getattr(req, "extra", {}) or {}
        context_snapshot_id = str(extra_raw.get("context_snapshot_id") or "").strip()
        messages = redact_image_payloads(getattr(req, "messages", []))
        record = {
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "context_snapshot_id": context_snapshot_id,
            "model": getattr(req, "model", None),
            "provider_name": getattr(req, "provider_name", None),
            "provider_display_name": getattr(req, "provider_display_name", None) or getattr(req, "provider_name", None),
            "protocol_id": getattr(req, "protocol_id", None),
            "dialect_id": getattr(req, "dialect_id", None),
            "character_name": character_name or "",
            "extra": {k: v for k, v in extra_raw.items() if k in _KEEP},
            "token_usage": _compute_token_usage(messages),
            "messages": messages,
        }
        _write_context_record(record, context_snapshot_id)
    except Exception as _e:
        logger.debug(f"[ContextSave] {format_exception(_e)}")

def _save_last_response_context(req, response: LLMResponse, *, raw_response_text: str = "", cleaned_response_text: str = "") -> None:
    """Attach response data to the exact request snapshot and update the fallback."""
    import json
    import os
    from datetime import datetime, timezone

    try:
        extra_raw = getattr(req, "extra", {}) or {}
        context_snapshot_id = str(extra_raw.get("context_snapshot_id") or "").strip()
        paths = _context_snapshot_paths(context_snapshot_id)
        record: Dict[str, Any] = {}
        # Prefer the immutable request snapshot; it cannot be overwritten by a
        # concurrently finishing response from another Mita.
        preferred = paths[-1] if len(paths) > 1 else paths[0]
        if os.path.isfile(preferred):
            with open(preferred, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                record = loaded
        if not record:
            record = {
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "context_snapshot_id": context_snapshot_id,
                "model": getattr(req, "model", None),
                "provider_name": getattr(req, "provider_name", None),
                "provider_display_name": getattr(req, "provider_display_name", None) or getattr(req, "provider_name", None),
                "protocol_id": getattr(req, "protocol_id", None),
                "dialect_id": getattr(req, "dialect_id", None),
                "character_name": "",
                "extra": {},
                "messages": redact_image_payloads(getattr(req, "messages", [])),
            }
        usage = getattr(response, "usage", None)
        record.update({
            "response_timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "response": cleaned_response_text or getattr(response, "text", "") or "",
            "response_raw": raw_response_text or getattr(response, "text", "") or "",
            "response_model": getattr(response, "model", None) or getattr(req, "model", None),
            "response_provider_name": getattr(response, "provider_name", None) or getattr(req, "provider_name", None),
            "response_provider_display_name": (
                getattr(response, "provider_display_name", None)
                or getattr(req, "provider_display_name", None)
                or getattr(response, "provider_name", None)
                or getattr(req, "provider_name", None)
            ),
            "finish_reason": getattr(response, "finish_reason", None),
            "usage": usage.to_payload() if usage is not None else None,
        })
        _write_context_record(record, context_snapshot_id)
    except Exception as _e:
        logger.debug(f"[ContextSaveResponse] {format_exception(_e)}")


class ChatModel:
    def __init__(self, settings):
        self._error_state = threading.local()
        self._last_error_global = None
        self._last_error_lock = threading.Lock()
        self.last_key = 0
        self.settings = settings
        self.event_bus = get_event_bus()

        self.preset_resolver = ApiPresetResolver(settings=self.settings, event_bus=self.event_bus)

        preset_settings = self.preset_resolver.resolve()
        logger.info(f"Initializing ChatModel with preset: {preset_settings.preset_name}")

        self.api_model = preset_settings.api_model
        self.gpt4free_model = str(self.settings.get("gpt4free_model", "") or "")

        self.cfg_loader = ModelConfigLoader(self.settings)
        self.cfg = self.cfg_loader.load()

        self.tool_manager = ToolManager()

        self.request_runner = LLMRequestRunner(
            settings=self.settings,
            preset_resolver=self.preset_resolver,
            event_bus=self.event_bus
        )

        self.current_character: Character = None
        self.GameMaster: Character = None
        self.characters = {}

        self._model_token_limits: Dict[str, int] = {
            "gpt-4o-mini": 128000,
            "gpt-4o": 128000,
            "gpt-4-turbo": 128000,
            "gpt-4": 8192,
            "gpt-3.5-turbo": 16385,
            "gemini-1.5-flash": 1000000,
            "gemini-1.5-pro": 1000000,
            "gemini-pro": 32768,
        }

        self.HideAiData = True
        self.last_error = None

    @property
    def last_error(self):
        if hasattr(self._error_state, "last_error"):
            return self._error_state.last_error
        with self._last_error_lock:
            return self._last_error_global

    @last_error.setter
    def last_error(self, value) -> None:
        self._error_state.last_error = value
        with self._last_error_lock:
            self._last_error_global = value

    def close(self) -> None:
        self.request_runner.close()

    def generate(
        self,
        messages: List[Dict[str, Any]],
        stream_callback: callable = None,
        stream_event_callback: callable = None,
        preset_id: Optional[int] = None,
        *,
        request_id: str = "",
        capabilities_override: Optional[Dict[str, Any]] = None,
        request_options_override: Optional[Dict[str, Any]] = None,
        structured_model: Optional[type] = None,
        context_character_id: str = "",
        context_character_name: str = "",
    ) -> Optional[LLMResponse]:
        if messages is None:
            messages = []
        response, success = self._generate_chat_response(
            combined_messages=messages,
            stream_callback=stream_callback,
            stream_event_callback=stream_event_callback,
            preset_id=preset_id,
            request_id=request_id,
            capabilities_override=capabilities_override,
            request_options_override=request_options_override,
            structured_model=structured_model,
            context_character_id=context_character_id,
            context_character_name=context_character_name,
        )
        if not success:
            return None
        return response

    def _generate_chat_response(
        self,
        combined_messages,
        stream_callback: callable = None,
        stream_event_callback: callable = None,
        preset_id: Optional[int] = None,
        *,
        request_id: str = "",
        capabilities_override: Optional[Dict[str, Any]] = None,
        request_options_override: Optional[Dict[str, Any]] = None,
        structured_model: Optional[type] = None,
        context_character_id: str = "",
        context_character_name: str = "",
    ):
        request_options = dict(request_options_override or {})
        trace_id = str(request_options.get("trace_id") or "").strip() or None
        max_attempts = int(request_options.get("max_attempts", self.cfg.max_request_attempts) or 1)
        retry_delay = float(request_options.get("retry_delay", self.cfg.request_delay) or 0.0)
        request_timeout = float(request_options.get("request_timeout", 240) or 240)
        suppress_failure_events = bool(request_options.get("suppress_failure_events", False))
        cancellation = request_options.get("cancellation")
        suppress_capture = request_options.get("suppress_context_capture") is True
        preflight = request_options.get("provider_preflight")

        self._log_generation_start(preset_id)

        _last_req: list = [None]

        def build_request(preset_settings, effective_model: str) -> LLMRequest:
            if callable(preflight):
                preflight()
            cfg = self.cfg_loader.effective_for_preset(self.cfg, preset_settings, effective_model)

            native_parameters = getattr(preset_settings, "native_parameters", None)
            if native_parameters is not None:
                params = {}
            else:
                params = build_unified_generation_params(
                    settings=self.settings,
                    temperature=cfg.temperature,
                    max_response_tokens=cfg.max_response_tokens,
                    presence_penalty=cfg.presence_penalty,
                    frequency_penalty=cfg.frequency_penalty,
                    log_probability=cfg.log_probability,
                    top_k=cfg.top_k,
                    top_p=cfg.top_p,
                    thinking_budget=cfg.thinking_budget,
                    enable_thinking=cfg.enable_thinking,
                    reasoning_effort=getattr(cfg, "reasoning_effort", None),
                    gemini_thinking_budget=getattr(cfg, "gemini_thinking_budget", None),
                    force_params=getattr(cfg, "preset_forced_params", frozenset()),
                )
            if request_id:
                params["request_id"] = str(request_id)

            caps = dict(preset_settings.capabilities or {})
            if isinstance(capabilities_override, dict):
                caps.update(capabilities_override)
            caps['tools_native'] = bool((preset_settings.capabilities or {}).get('tools_native', False))

            req = LLMRequest(
                model=effective_model,
                messages=combined_messages,
                api_key=preset_settings.api_key,
                api_url=preset_settings.api_url,

                protocol_id=preset_settings.protocol_id,
                dialect_id=preset_settings.dialect_id,
                provider_name=preset_settings.provider_name,
                provider_display_name=preset_settings.provider_display_name,
                headers=dict(preset_settings.headers or {}),
                transforms=list(preset_settings.transforms or []),
                capabilities=caps,

                stream=(
                    bool(self.settings.get("ENABLE_STREAMING", False))
                    and (stream_callback is not None or stream_event_callback is not None)
                ),
                stream_cb=stream_callback,
                stream_event_cb=stream_event_callback,
                extra=params,
                native_parameters=native_parameters,
                tool_manager=self.tool_manager,
                settings=self.settings,
                structured_model=(structured_model or StructuredResponse) if caps.get("structured_output") else structured_model,
            )

            tool_decision = configure_native_tools(req, self.settings, self.tool_manager)
            if tool_decision["reason"] == "native_protocol_unsupported":
                logger.info("Native tools unavailable for %s; using schema tools", req.dialect_id)
            elif tool_decision["reason"] == "native_tools_with_structured_output_unsupported":
                logger.info("Native tools cannot be combined with structured output for %s; using schema tools", req.protocol_id)
            req.extra["tool_manager"] = self.tool_manager
            # UI context inspection must identify this exact request even when
            # finetune collection is disabled or several Mitas answer at once.
            if not suppress_capture:
                req.extra["context_snapshot_id"] = f"ctx_{uuid.uuid4().hex}"
            req.extra["http_timeout_seconds"] = float(request_timeout)
            if preset_settings.protocol_id == "openrouter_default":
                routing = normalize_openrouter_routing(preset_settings.openrouter_routing)
                if routing:
                    req.extra["openrouter_routing"] = routing
                req.extra["openrouter_tail_system_to_user"] = bool(
                    (preset_settings.openrouter_routing or {}).get("tail_system_to_user", True)
                )
                session_id = build_openrouter_session_id(
                    str(context_character_id or ""),
                    str(context_character_name or ""),
                )
                if session_id:
                    req.extra["openrouter_session_id"] = session_id
            _last_req[0] = req
            if str(preset_settings.protocol_id or '').startswith('opencode_go_'):
                from utils.opencode_session import session_id as opencode_session_id
                req.headers['x-opencode-session'] = opencode_session_id(
                    str(context_character_id or ''), str(context_character_name or ''),
                )
            _char = None
            # The Sandbox context viewer is a normal user-facing diagnostic,
            # not a debug-only feature. Its fallback file must therefore be
            # captured for every request.
            try:
                # This is executed on a generation worker, not the UI thread.
                # Save synchronously so a response cannot race ahead and replace
                # the immutable request snapshot before it is written.
                if not suppress_capture:
                    _save_last_request_context(
                        req,
                        character_name=str(context_character_name or ""),
                    )
            except Exception:
                pass
            return req

        try:
            response_text = self.request_runner.run(
                messages=combined_messages,
                preset_id=preset_id,
                stream_callback=stream_callback,
                build_request=build_request,
                max_attempts=max_attempts,
                retry_delay=retry_delay,
                request_timeout=request_timeout,
                suppress_failure_events=suppress_failure_events,
                trace_id=trace_id,
                cancellation=cancellation,
                failure_context=request_options.get("failure_context"),
            )
        except OperationCancelledError:
            raise
        except Exception as e:
            logger.error(f"Runner failed unexpectedly: {format_exception(e)}", exc_info=True)
            self.last_error = None
            return None, False

        self.last_error = self.request_runner.last_error

        if response_text and _last_req[0] and not suppress_capture:
            if not isinstance(response_text.raw, dict):
                response_text.raw = {}
            response_text.raw["context_snapshot_id"] = str(
                (_last_req[0].extra or {}).get("context_snapshot_id") or ""
            )
            try:
                from managers.finetune_collector import FineTuneCollector
                fc = FineTuneCollector.instance
                if fc and fc.is_enabled():
                    game_connected = bool(use(GameLinkService).is_connected())
                    sample_id = fc.save_sample(
                        req=_last_req[0],
                        response_text=response_text.text,
                        character_id=str(context_character_id or "unknown"),
                        character_name=str(context_character_name or "unknown"),
                        game_connected=game_connected,
                        usage=response_text.usage,
                    )
                    if sample_id:
                        if not isinstance(response_text.raw, dict):
                            response_text.raw = {}
                        response_text.raw["finetune_sample_id"] = sample_id
            except Exception as _ft_err:
                logger.debug(f"[FinetuneCollector] save_sample skipped: {format_exception(_ft_err)}")

        if response_text:
            raw_response_text = response_text.text or ""
            cleaned_response = self._clean_response(response_text.text)
            response_text.text = cleaned_response
            try:
                bridge_native_tool_response(
                    response_text, _last_req[0], model_cls=structured_model or StructuredResponse,
                )
            except NativeToolCallRejected as rejected:
                logger.warning(
                    "[NativeToolCall] Rejected native tool response: reason=%s detail=%s",
                    rejected.reason, rejected.detail,
                )
                response_text.text = None
                response_text.error_message = 'The model returned an invalid native tool response.'
                response_text.error_details = {
                    "code": "native_tool_call_invalid", "stage": "tools",
                    "reason": rejected.reason, "detail": rejected.detail,
                }
                from handlers.llm_providers.errors import LLMProviderError
                self.last_error = LLMProviderError(
                    provider=_last_req[0].provider_name or '', friendly_message=response_text.error_message,
                    provider_message=describe_rejection(rejected), code='native_tool_call_invalid',
                    retryable=False, phase='response',
                )
                return response_text, False
            except (ValueError, TypeError) as bridge_error:
                logger.warning(
                    "[NativeToolCall] Bridging failed: %s", format_exception(bridge_error),
                )
                response_text.text = None
                response_text.error_message = 'The model returned an invalid native tool response.'
                response_text.error_details = {"code": "native_tool_call_invalid", "stage": "tools"}
                from handlers.llm_providers.errors import LLMProviderError
                self.last_error = LLMProviderError(
                    provider=_last_req[0].provider_name or '', friendly_message=response_text.error_message,
                    provider_message=f'Native tool validation failed: {type(bridge_error).__name__}',
                    code='native_tool_call_invalid',
                    retryable=False, phase='response',
                )
                return response_text, False
            cleaned_response = response_text.text
            if cleaned_response:
                response_text.text = cleaned_response
                if _last_req[0] and not suppress_capture:
                    try:
                        _save_last_response_context(
                            _last_req[0],
                            response_text,
                            raw_response_text=raw_response_text,
                            cleaned_response_text=cleaned_response,
                        )
                    except Exception:
                        pass
                return response_text, True
            logger.warning("Response became empty after cleaning.")
            response_text.text = None
            response_text.error_message = response_text.error_message or "Response became empty after cleaning."
            return response_text, False

        return response_text, False

    def get_last_error_message(self) -> str:
        if self.last_error:
            try:
                return self.last_error.to_user_message()
            except Exception:
                return str(self.last_error)
        return _("Не удалось получить ответ.", "Failed to get a response.")

    def _log_generation_start(self, preset_id: Optional[int] = None):
        logger.info("Preparing to generate LLM response.")
        preset_settings = self.preset_resolver.resolve(preset_id)

        logger.info(f"Using preset: {preset_settings.preset_name}")
        logger.info(
            f"Protocol: {preset_settings.protocol_id} | Dialect: {preset_settings.dialect_id} "
            f"| Provider: {preset_settings.provider_display_name} "
            f"| Transport: {preset_settings.provider_name}"
        )
        logger.info(f"Capabilities: {preset_settings.capabilities}")
        logger.info(f"Max Response Tokens: {self.cfg.max_response_tokens}, Temperature: {self.cfg.temperature} (base; preset overrides applied separately)")
        logger.info(
            f"Presence Penalty: {self.cfg.presence_penalty} (Used: {bool(self.settings.get('USE_MODEL_PRESENCE_PENALTY'))})"
        )
        logger.info(f"API URL: {mask_sensitive(preset_settings.api_url)}, API Model: {preset_settings.api_model}")

    def try_print_error(self, completion_or_error):
        logger.warning("Attempting to print error details from API response/error object.")
        if not completion_or_error:
            logger.warning("No error object or completion data to parse.")
            return

        if hasattr(completion_or_error, 'error') and completion_or_error.error:
            error_data = completion_or_error.error
            logger.warning(
                f"API Error: Code={getattr(error_data, 'code', 'N/A')}, Message='{getattr(error_data, 'message', 'N/A')}', Type='{getattr(error_data, 'type', 'N/A')}'")
            if hasattr(error_data, 'param') and error_data.param:
                logger.warning(f"  Param: {error_data.param}")
        elif isinstance(completion_or_error, dict) and 'error' in completion_or_error:
            error_data = completion_or_error['error']
            logger.warning(f"API Error (from dict): {error_data}")
        elif hasattr(completion_or_error, 'message'):
            logger.warning(f"API Error: {completion_or_error.message}")
        else:
            logger.warning(f"Could not parse detailed error. Raw object: {str(completion_or_error)[:500]}")

    def _clean_response(self, response_text: str) -> str:
        if not isinstance(response_text, str):
            logger.warning(f"Clean response expected string, got {type(response_text)}. Returning as is.")
            return response_text

        cleaned = response_text
        if cleaned.startswith("```json\n") and cleaned.endswith("\n```"):
            cleaned = cleaned[len("```json\n"):-len("\n```")]
        elif cleaned.startswith("```\n") and cleaned.endswith("\n```"):
            cleaned = cleaned[len("```\n"):-len("\n```")]
        elif cleaned.startswith("```") and cleaned.endswith("```"):
            cleaned = cleaned[3:-3]

        return cleaned.strip()

    def reload_promts(self):
        logger.info("Reloading current character data.")
        if self.current_character:
            self.current_character.reload_character_data()
            logger.info(f"Character {self.current_character.display_name} data reloaded.")
        else:
            logger.warning("No current character selected to reload.")
