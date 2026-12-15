"""Providers: where models come from. Each one turns a model id into a LangChain chat model.

A provider needs only three things:
    name                       e.g. "anthropic"
    problem(settings)          None if usable, else why not (e.g. "no API key")
    model(model_id, settings)  a LangChain chat model for one call

Only the gateway (gateway.py) calls model(). Retries are switched OFF in the
SDK (max_retries=0) because the gateway does retries itself, with the user's
settings, and records every attempt.

Adding another provider later (e.g. a local model) = one small class here,
plus rows in the catalog. Nothing else changes.
"""
from assistant.config import Settings


class AnthropicProvider:
    name = "anthropic"

    def problem(self, settings: Settings) -> str | None:
        key = settings.anthropic_api_key
        if key is None or not key.get_secret_value().strip():
            return "no Anthropic API key: add DA_ANTHROPIC_API_KEY=<your key> to .env and restart"
        return None

    def model(self, model_id: str, settings: Settings):
        from langchain_anthropic import ChatAnthropic   # imported here: tests never need it
        return ChatAnthropic(
            model=model_id,
            anthropic_api_key=settings.anthropic_api_key,      # stays a SecretStr; never logged
            max_retries=0,                                     # the gateway retries, not the SDK
            default_request_timeout=settings.llm_timeout_seconds,
            stream_chunk_timeout=settings.llm_timeout_seconds,
            max_tokens=settings.llm_max_output_tokens,
            stream_usage=True,                                 # token counts also when streaming
        )


def default_providers() -> dict:
    return {"anthropic": AnthropicProvider()}
