from __future__ import annotations

import logging

import httpx
from langchain.embeddings import init_embeddings
from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel

from openbot.config import Settings
from openbot.db.models import BotProfile
from openbot.runtime.cli_agents import adapter_for

log = logging.getLogger(__name__)

AUTO_PROVIDER = "auto"
DEFAULT_BOT_PROVIDER = "openrouter"
DEFAULT_BOT_MODEL = "openai/gpt-4o-mini"
OLLAMA = "ollama"

PROVIDER_MODELS: dict[str, list[str]] = {
    "openai": ["gpt-5.5", "gpt-5.4", "gpt-5.4-mini", "gpt-5-mini"],
    "anthropic": ["claude-sonnet-5", "claude-opus-5", "claude-fable-5-1", "claude-haiku-4-5-20251001"],
    "openrouter": [
        DEFAULT_BOT_MODEL,
        "anthropic/claude-sonnet-5",
        "openai/gpt-5.5",
        "x-ai/grok-4.6",
        "openai/gpt-oss-120b",
    ],
    "xai": ["grok-4.6", "grok-4.5"],
    # Fallback suggestions only; when the Ollama server is reachable the installed models replace these.
    OLLAMA: ["llama3.1", "qwen3", "gpt-oss:20b", "gemma3", "deepseek-r1"],
}
DEFAULT_MODEL = {p: models[0] for p, models in PROVIDER_MODELS.items()}
PROVIDER_ORDER = ["openai", "anthropic", "openrouter", "xai", OLLAMA]
# Order in which providers are listed for the UI/API; "auto" is always first since it is the default.
STATUS_PROVIDER_ORDER = [AUTO_PROVIDER, *PROVIDER_ORDER]
_KEY_ENV = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "xai": "XAI_API_KEY",
    OLLAMA: "OLLAMA_BASE_URL",
}
_BASE_URL = {"openrouter": "https://openrouter.ai/api/v1", "xai": "https://api.x.ai/v1"}
OLLAMA_TAGS_TIMEOUT = 2.0


def api_key_for(settings: Settings, provider: str) -> str | None:
    return getattr(settings, f"{provider}_api_key", None)


def provider_configured(settings: Settings, provider: str) -> bool:
    """Ollama is a local server with no API key: it is configured when OLLAMA_BASE_URL is set."""
    if provider == OLLAMA:
        return bool(settings.ollama_base_url)
    return bool(api_key_for(settings, provider))


def configured_bot_model(settings: Settings) -> str:
    return settings.bot_model or settings.openrouter_model or DEFAULT_BOT_MODEL


def effective_bot_profile(bot: BotProfile, settings: Settings) -> tuple[str, str]:
    """Return the provider/model to use for a bot LLM call.

    A bot with provider "auto" (the default for new bots) always resolves to whichever provider is
    configured (see `default_provider`), so it keeps working as keys are added, removed, or changed
    without ever needing to be edited; with an OpenRouter key that is the Settings bot model.

    A bot with an explicit provider runs on exactly the model it names: an `openrouter` bot on its
    own OpenRouter model (the Settings bot model only when it names none), a local Ollama model
    always. The one exception keeps a bot working when its provider's key is missing: a cloud bot
    whose provider has no key falls back to OpenRouter with the Settings bot model, when OpenRouter
    is configured; otherwise it keeps its provider and fails with a clear "not configured" error.
    """
    if adapter_for(bot.provider) is not None:
        # Runs through a local CLI (runtime/cli_agents); an empty model is the CLI's own default.
        return bot.provider, bot.model
    if bot.provider == AUTO_PROVIDER:
        dp = default_provider(settings)
        if dp is None:
            raise ValueError("no provider is configured: set an API key for at least one provider")
        return prefer_direct_anthropic(dp[0], dp[1], settings)
    if bot.provider == OLLAMA:
        return bot.provider, bot.model
    if bot.provider == DEFAULT_BOT_PROVIDER:
        return prefer_direct_anthropic(DEFAULT_BOT_PROVIDER, bot.model or configured_bot_model(settings), settings)
    if not provider_configured(settings, bot.provider) and api_key_for(settings, DEFAULT_BOT_PROVIDER):
        return prefer_direct_anthropic(DEFAULT_BOT_PROVIDER, configured_bot_model(settings), settings)
    return bot.provider, bot.model


def prefer_direct_anthropic(provider: str, model: str, settings: Settings) -> tuple[str, str]:
    """Send an OpenRouter `anthropic/...` model straight to Anthropic when a key is configured.

    Prompt caching is what keeps long agent runs affordable, and it only fully works (tool results
    included) on the direct Anthropic API; through OpenRouter's OpenAI-compatible endpoint only the
    system prompt and human turns can carry cache breakpoints. Same list price, no OpenRouter fee.
    Disable with DIRECT_ANTHROPIC=false."""
    if (provider == "openrouter" and model.startswith("anthropic/") and settings.direct_anthropic
            and api_key_for(settings, "anthropic")):
        return "anthropic", openrouter_to_anthropic_model(model)
    return provider, model


def openrouter_to_anthropic_model(model: str) -> str:
    """`anthropic/claude-opus-4.6` -> `claude-opus-4-6` (Anthropic ids use dashes in version numbers)."""
    name = model.split("/", 1)[1]
    return name.replace(".", "-")


def provider_chat_model(
    provider: str,
    model: str,
    settings: Settings,
    model_settings: dict | None = None,
) -> BaseChatModel:
    """Build a chat model for an explicit provider/model without bot-level env overrides."""
    if not provider_configured(settings, provider):
        raise ValueError(f"provider {provider} is not configured: set {_KEY_ENV[provider]}")
    ms = dict(model_settings or {})
    kwargs: dict = {}
    if "temperature" in ms:
        kwargs["temperature"] = ms["temperature"]
    if "max_tokens" in ms:
        kwargs["max_tokens"] = ms["max_tokens"]
    # One bound on every call, applied between streamed chunks too, so a stalled upstream becomes a
    # retryable timeout instead of holding the bot's worker (the SDK default read timeout is 600s).
    timeout = settings.model_call_timeout or None

    if provider == OLLAMA:
        from langchain_ollama import ChatOllama

        if "max_tokens" in kwargs:
            kwargs["num_predict"] = kwargs.pop("max_tokens")
        if timeout is not None:
            kwargs["client_kwargs"] = {"timeout": timeout}
        return ChatOllama(model=model, base_url=settings.ollama_base_url, **kwargs)

    # The SDKs retry silently (two attempts by default) before an error ever reaches us; with them off,
    # ModelRetryMiddleware in the runner is the only retry layer, so each attempt is logged and the worst
    # case for a dead upstream is bounded by model_retry_max_attempts x model_call_timeout. Memory reflection
    # and thread renaming share this factory without the middleware; both are best-effort and log failures.
    kwargs["max_retries"] = 0

    key = api_key_for(settings, provider)
    if provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        kwargs.setdefault("max_tokens", 8192)
        if "reasoning_effort" in ms:
            # Same knob as the OpenAI-compatible path below; ChatAnthropic maps it to output_config.effort.
            kwargs["reasoning_effort"] = ms["reasoning_effort"]
        return ChatAnthropic(model=model, api_key=key, default_request_timeout=timeout, **kwargs)

    from langchain_openai import ChatOpenAI

    if provider in _BASE_URL:
        kwargs["base_url"] = _BASE_URL[provider]
    if provider == "openai" and ms.get("web_search"):
        # OpenAI's hosted web search only exists on the Responses API; the tool itself is added by builtin_tools.
        kwargs["use_responses_api"] = True
    if "reasoning_effort" in ms:
        # Reasoning models spend thousands of output tokens on trivial steps; OpenAI, xAI and OpenRouter all
        # accept the OpenAI-style knob (OpenRouter maps it to each upstream's own setting).
        kwargs["reasoning_effort"] = ms["reasoning_effort"]
    if provider == "openrouter":
        kwargs["default_headers"] = {"HTTP-Referer": "https://github.com/regnull/openbot", "X-Title": "OpenBot"}
        if settings.openrouter_provider_order:
            # Preferred upstreams first (each upstream has its own prompt cache, so staying on one keeps it
            # warm), but fallbacks stay on: a request the preferred upstream cannot serve, e.g. memory
            # extraction's tool_choice=required which Z.AI rejects, must get a cold-cache answer elsewhere
            # rather than "No endpoints found".
            kwargs["extra_body"] = {"provider": {"order": list(settings.openrouter_provider_order), "allow_fallbacks": True}}
        # Records which upstream answered each call, for sticky routing (runtime/upstream.py).
        from openbot.runtime.upstream import OpenRouterChatOpenAI

        return OpenRouterChatOpenAI(model=model, api_key=key, request_timeout=timeout, **kwargs)
    return ChatOpenAI(model=model, api_key=key, request_timeout=timeout, **kwargs)


def side_task_profile(bot: BotProfile, settings: Settings) -> tuple[str, str, dict | None]:
    """Provider, model and model settings for a model call OpenBot makes itself. A CLI bot's own turns
    run in its CLI and never get here, but the side tasks done on its behalf (thread title, memory
    extraction) need a chat model, and the CLI is not one: they use the default provider, like an auto
    bot, and fail like an unconfigured auto bot when there is none."""
    if adapter_for(bot.provider) is None:
        return (*effective_bot_profile(bot, settings), bot.model_settings)
    dp = default_provider(settings)
    if dp is None:
        raise ValueError("no provider is configured: set an API key for at least one provider")
    return (*prefer_direct_anthropic(dp[0], dp[1], settings), None)


def chat_model(bot: BotProfile, settings: Settings) -> BaseChatModel:
    provider, model, model_settings = side_task_profile(bot, settings)
    return provider_chat_model(provider, model, settings, model_settings)


def small_model_name(settings: Settings, provider: str, main_model: str) -> str:
    # Adapted from OpenCode's getSmallModel (MIT-licensed): choose a provider-local cheap model,
    # while preserving an explicit setting and the bot's model as the final fallback.
    if settings.small_model:
        return settings.small_model
    if provider == "openai":
        return "gpt-5-mini"
    if provider == "anthropic":
        return "claude-haiku-4-5-20251001"
    if provider == "openrouter":
        return "openai/gpt-4o-mini"
    if provider == OLLAMA:
        return settings.ollama_model
    if provider == "xai":
        return "grok-4.5"
    return main_model


def small_chat_model(bot: BotProfile, settings: Settings) -> BaseChatModel:
    provider, main_model, model_settings = side_task_profile(bot, settings)
    model = small_model_name(settings, provider, main_model)
    try:
        small = provider_chat_model(provider, model, settings)
        if model == main_model or not hasattr(small, "with_fallbacks"):
            return small
        main = provider_chat_model(provider, main_model, settings, model_settings)
        return small.with_fallbacks([main])
    except (ValueError, RuntimeError):
        return provider_chat_model(provider, main_model, settings, model_settings)


_WEB_SEARCH_TOOL = {
    "openai": {"type": "web_search_preview"},
    "anthropic": {"type": "web_search_20250305", "name": "web_search"},
    # The model decides when to search. OpenRouter's older `web` plugin searches on every request and
    # injects the results into the prompt, so no upstream could cache it (measured 2026-12-24: 0% of
    # prompt tokens cached with the plugin, ~95% with this tool), and each call paid a search fee.
    "openrouter": {"type": "openrouter:web_search"},
}


def builtin_tools(bot: BotProfile, settings: Settings) -> list[dict]:
    """Provider-hosted tools (as the provider's tool dicts) for the agent's tool list.

    These go to create_agent alongside the bot's own tools rather than being bound on the model: the
    agent binds its tools onto the model itself, which replaces anything pre-bound, and the model
    factory also serves memory extraction and thread renaming, which must not search the web.
    OpenRouter runs its own server tool for any model (OpenRouterChatOpenAI passes it through); xAI and
    Ollama have none.
    """
    if not (bot.model_settings or {}).get("web_search"):
        return []
    try:
        provider, _ = effective_bot_profile(bot, settings)
    except ValueError:
        # No provider configured: the run itself reports the missing key when it builds the model.
        return []
    tool = _WEB_SEARCH_TOOL.get(provider)
    return [dict(tool)] if tool else []


def embeddings(settings: Settings) -> Embeddings | None:
    """None when semantic memory search is off (empty model) or the model's provider is not configured."""
    if not (settings.embedding_model or "").strip():
        return None
    provider, _, model = settings.embedding_model.partition(":")
    if not provider_configured(settings, provider):
        return None
    if provider == OLLAMA:
        from langchain_ollama import OllamaEmbeddings

        return OllamaEmbeddings(model=model, base_url=settings.ollama_base_url)
    if provider == "openrouter":
        # OpenRouter serves embeddings at /api/v1/embeddings in the OpenAI wire format, so one key can power
        # chat and memory search. Its model names (openai/text-embedding-3-small) are unknown to tiktoken, so
        # the client must not tokenize inputs locally to check their length.
        from langchain_openai import OpenAIEmbeddings

        return OpenAIEmbeddings(model=model, api_key=api_key_for(settings, provider), base_url=_BASE_URL["openrouter"],
                                default_headers={"X-Title": "OpenBot"}, check_embedding_ctx_length=False)
    return init_embeddings(settings.embedding_model, api_key=api_key_for(settings, provider))


async def list_ollama_models(settings: Settings, client: httpx.AsyncClient | None) -> list[str] | None:
    """Names of the models installed on the configured Ollama server (GET /api/tags), sorted.

    Returns None when Ollama is not configured, no HTTP client is available, or the server cannot be
    reached in time, so callers can fall back to the static suggestions rather than fail the request."""
    if not settings.ollama_base_url or client is None:
        return None
    url = settings.ollama_base_url.rstrip("/") + "/api/tags"
    try:
        r = await client.get(url, timeout=OLLAMA_TAGS_TIMEOUT)
        r.raise_for_status()
        names = [m["name"] for m in r.json().get("models", []) if isinstance(m, dict) and m.get("name")]
    except Exception as e:  # noqa: BLE001 - any failure here must degrade to the static list
        log.warning("could not list Ollama models from %s: %s", url, e)
        return None
    return sorted(names)


def provider_models(settings: Settings, provider: str, ollama_models: list[str] | None = None) -> list[str]:
    if provider == OLLAMA:
        if ollama_models:
            return list(ollama_models)
        models = PROVIDER_MODELS[OLLAMA]
        return models if settings.ollama_model in models else [settings.ollama_model, *models]
    models = PROVIDER_MODELS[provider]
    if provider != DEFAULT_BOT_PROVIDER:
        return models
    model = configured_bot_model(settings)
    if model in models:
        return models
    return [model, *models]


def provider_default_model(settings: Settings, provider: str, ollama_models: list[str] | None = None) -> str:
    if provider == DEFAULT_BOT_PROVIDER:
        return configured_bot_model(settings)
    if provider == OLLAMA:
        # Prefer a model the server actually has (bare name or name:tag) over an uninstalled default.
        if ollama_models and not any(m == settings.ollama_model or m.split(":", 1)[0] == settings.ollama_model for m in ollama_models):
            return ollama_models[0]
        return settings.ollama_model
    return DEFAULT_MODEL[provider]


def provider_status(settings: Settings, ollama_models: list[str] | None = None) -> list[dict]:
    dp = default_provider(settings)
    auto = {
        "id": AUTO_PROVIDER,
        "configured": dp is not None,
        "models": [],
        "default_model": f"{dp[0]}/{dp[1]}" if dp else "",
    }
    rest = [
        {
            "id": p,
            "configured": provider_configured(settings, p),
            "models": provider_models(settings, p, ollama_models),
            "default_model": provider_default_model(settings, p, ollama_models),
        }
        for p in PROVIDER_ORDER
    ]
    return [auto, *rest]


def default_provider(settings: Settings) -> tuple[str, str] | None:
    if api_key_for(settings, DEFAULT_BOT_PROVIDER):
        return DEFAULT_BOT_PROVIDER, configured_bot_model(settings)
    for p in PROVIDER_ORDER:
        if provider_configured(settings, p):
            return p, provider_default_model(settings, p)
    return None
