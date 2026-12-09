"""Lazy singleton factory for the LLM client, built from settings.

Moved from `intelligence/llm/factory.py` in Phase 1
(`docs/specs/SPEC-001-model-provider.md`). With the default configuration
(`llm_provider="gemini"`), behavior is byte-identical to the pre-Phase-1
factory: a bare `GeminiClient` unless `GROQ_API_KEY` is configured, in which
case a `FallbackLLMClient` wraps Gemini (primary) and Groq (secondary).

`llm_provider="groq"` is new: it returns a bare `GroqClient`, not a client
wrapping the other way around — there's no acceptance criterion requiring
"Gemini as Groq's fallback." `describe_image`/`describe_image_stream` fall
through Gemini -> Groq too, but only when `groq_vision_model` is explicitly
set (opt-in, off by default — see config.py and GroqClient's docstrings on
why vision fallback stays best-effort rather than always-on).

`llm_provider="split"` composes two *local* Ollama clients (chat + vision),
with Groq as a chat-only fallback — no Gemini object is constructed for
`"ollama"` or `"split"` at all, even when `GEMINI_API_KEY` is set (see
`docs/specs`/the local-only isolation spec).
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Union

from core.config import settings

from .fallback import FallbackLLMClient
from .gemini import GeminiClient
from .groq import GroqClient
from .ollama import OllamaClient
from .vision_split import VisionChatSplitClient

_client: Optional[Union[GeminiClient, GroqClient, OllamaClient, FallbackLLMClient, VisionChatSplitClient]] = (
    None
)

#: One extra `OllamaClient` per distinct `AgentCapability.model_hint` in use,
#: keyed by model name. Local-only by design (`llm_provider in {"ollama",
#: "split"}`): a hint names an Ollama model tag (e.g.
#: `llama3-groq-tool-use:8b`, fine-tuned specifically for reliable
#: tool-calling), not a Gemini/Groq model, so it is meaningless against
#: those providers and silently ignored there — see `get_llm_client`.
_hinted_clients: Dict[str, OllamaClient] = {}


def get_llm_client(model_hint: Optional[str] = None) -> Any:
    global _client
    if model_hint and settings.llm_provider in ("ollama", "split"):
        if model_hint not in _hinted_clients:
            _hinted_clients[model_hint] = OllamaClient(
                model=model_hint,
                vision_model=settings.ollama_vision_model,
                base_url=settings.ollama_base_url,
                api_key=settings.ollama_api_key,
                max_output_tokens=settings.ollama_max_output_tokens,
                timeout_seconds=settings.ollama_timeout_seconds,
                max_retries=settings.ollama_max_retries,
                max_tool_rounds=settings.llm_max_tool_rounds,
                rpm_limit=settings.ollama_rpm_limit,
            )
        return _hinted_clients[model_hint]

    if _client is None:
        if settings.llm_provider == "split":
            vision_client = OllamaClient(
                model=settings.ollama_vision_model or settings.ollama_model,
                vision_model=settings.ollama_vision_model,
                base_url=settings.ollama_base_url,
                api_key=settings.ollama_api_key,
                max_output_tokens=settings.ollama_max_output_tokens,
                timeout_seconds=settings.ollama_timeout_seconds,
                max_retries=settings.ollama_max_retries,
                max_tool_rounds=settings.llm_max_tool_rounds,
                rpm_limit=settings.ollama_rpm_limit,
            )
            chat_primary = OllamaClient(
                model=settings.ollama_model,
                base_url=settings.ollama_base_url,
                api_key=settings.ollama_api_key,
                max_output_tokens=settings.ollama_max_output_tokens,
                timeout_seconds=settings.ollama_timeout_seconds,
                max_retries=settings.ollama_max_retries,
                max_tool_rounds=settings.llm_max_tool_rounds,
                rpm_limit=settings.ollama_rpm_limit,
            )
            chat_client: Any = chat_primary
            if settings.groq_api_key:
                chat_secondary = GroqClient(
                    api_key=settings.groq_api_key,
                    model=settings.groq_model,
                    max_output_tokens=settings.groq_max_output_tokens,
                    timeout_seconds=settings.groq_timeout_seconds,
                    max_retries=settings.groq_max_retries,
                    max_tool_rounds=settings.llm_max_tool_rounds,
                    rpm_limit=settings.groq_rpm_limit,
                )
                chat_client = FallbackLLMClient(primary=chat_primary, secondary=chat_secondary)
            _client = VisionChatSplitClient(chat_client=chat_client, vision_client=vision_client)
            return _client

        if settings.llm_provider == "ollama":
            _client = OllamaClient(
                model=settings.ollama_model,
                vision_model=settings.ollama_vision_model,
                base_url=settings.ollama_base_url,
                api_key=settings.ollama_api_key,
                max_output_tokens=settings.ollama_max_output_tokens,
                timeout_seconds=settings.ollama_timeout_seconds,
                max_retries=settings.ollama_max_retries,
                max_tool_rounds=settings.llm_max_tool_rounds,
                rpm_limit=settings.ollama_rpm_limit,
            )
            return _client

        if settings.llm_provider == "meta":
            # Same OpenAI-compatible client as Ollama, pointed at Meta's hosted API.
            # Chat and image description. `describe()` reports it as remote, so
            # the PHI egress gate (`ai_allow_phi`) applies.
            _client = OllamaClient(
                model=settings.meta_model,
                vision_model=settings.meta_vision_model,
                base_url=settings.meta_base_url,
                api_key=settings.meta_api_key,
                max_output_tokens=settings.meta_max_output_tokens,
                timeout_seconds=settings.meta_timeout_seconds,
                max_retries=settings.meta_max_retries,
                max_tool_rounds=settings.llm_max_tool_rounds,
                rpm_limit=settings.meta_rpm_limit,
                provider_name="meta",
            )
            return _client

        if settings.llm_provider == "groq":
            _client = GroqClient(
                api_key=settings.groq_api_key,
                model=settings.groq_model,
                vision_model=settings.groq_vision_model,
                max_output_tokens=settings.groq_max_output_tokens,
                timeout_seconds=settings.groq_timeout_seconds,
                max_retries=settings.groq_max_retries,
                max_tool_rounds=settings.llm_max_tool_rounds,
                rpm_limit=settings.groq_rpm_limit,
            )
            return _client

        primary = GeminiClient(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            vision_model=settings.gemini_vision_model,
            max_output_tokens=settings.gemini_max_output_tokens,
            timeout_seconds=settings.gemini_timeout_seconds,
            max_retries=settings.gemini_max_retries,
            rpm_limit=settings.gemini_rpm_limit,
            max_tool_rounds=settings.llm_max_tool_rounds,
        )
        if settings.llm_enable_fallback and settings.groq_api_key:
            secondary = GroqClient(
                api_key=settings.groq_api_key,
                model=settings.groq_model,
                vision_model=settings.groq_vision_model,
                max_output_tokens=settings.groq_max_output_tokens,
                timeout_seconds=settings.groq_timeout_seconds,
                max_retries=settings.groq_max_retries,
                max_tool_rounds=settings.llm_max_tool_rounds,
                rpm_limit=settings.groq_rpm_limit,
            )
            _client = FallbackLLMClient(primary=primary, secondary=secondary)
        else:
            _client = primary
    return _client


def reset_llm_client() -> None:
    """Test-only: drop the cached client(s) so the next call rebuilds them."""
    global _client
    _client = None
    _hinted_clients.clear()


def build_grader_client() -> Optional[Any]:
    """The leaf client that grades consultations (AB#17), or None when grading
    is not configured.

    A single provider, never a `FallbackLLMClient`: a grade has to say which
    model produced it, and a silent fallback to another model would make the
    stored provider and model wrong. Built per call, not cached -- grading is
    occasional, and the settings it reads can change between runs.
    """
    provider, model = settings.auto_grading_provider, settings.auto_grading_model
    if not provider or not model:
        return None
    if provider == "gemini":
        return GeminiClient(
            api_key=settings.gemini_api_key,
            model=model,
            vision_model=settings.gemini_vision_model,
            max_output_tokens=settings.gemini_max_output_tokens,
            timeout_seconds=settings.gemini_timeout_seconds,
            max_retries=settings.gemini_max_retries,
            rpm_limit=settings.gemini_rpm_limit,
            max_tool_rounds=settings.llm_max_tool_rounds,
        )
    if provider == "groq":
        return GroqClient(
            api_key=settings.groq_api_key,
            model=model,
            max_output_tokens=settings.groq_max_output_tokens,
            timeout_seconds=settings.groq_timeout_seconds,
            max_retries=settings.groq_max_retries,
            max_tool_rounds=settings.llm_max_tool_rounds,
            rpm_limit=settings.groq_rpm_limit,
        )
    return OllamaClient(
        model=model,
        base_url=settings.ollama_base_url,
        api_key=settings.ollama_api_key,
        max_output_tokens=settings.ollama_max_output_tokens,
        timeout_seconds=settings.ollama_timeout_seconds,
        max_retries=settings.ollama_max_retries,
        max_tool_rounds=settings.llm_max_tool_rounds,
        rpm_limit=settings.ollama_rpm_limit,
    )


__all__ = ["build_grader_client", "get_llm_client", "reset_llm_client"]
