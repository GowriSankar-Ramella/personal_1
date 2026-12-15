"""The model gateway (M5): retries, fallbacks, the exhausted error, model changes,
cost, and keeping keys secret. No live model and no network: models are fakes."""
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from assistant import config
from assistant.llm.catalog import Catalog, ModelInfo
from assistant.llm.errors import (ConfirmationNeeded, LLMExhaustedError, LLMRequestError, LLMStreamBroken,
                                  ModelUnavailableError, ProviderError, classify)
from assistant.llm.fake import MidStream
from assistant.llm.usage import usage_report
from assistant.models import LlmCallRow
from tests.conftest import FAKE_KEY

HI = [HumanMessage("hi")]


def calls(ctx) -> list[LlmCallRow]:
    with Session(ctx.engine) as session:
        return list(session.scalars(select(LlmCallRow).order_by(LlmCallRow.id)))


def set_config(ctx, **values):
    for key, value in values.items():
        config.save_config_value(ctx.settings, key, value)
    ctx.settings_manager.reload_if_changed()


# ---- retry and fallback ---------------------------------------------------------

def test_a_failed_call_is_retried_on_the_same_model_with_doubling_waits(llm_ctx, fake):
    set_config(llm_ctx, llm_retry_wait_seconds=1.0)
    fake.script("fake-large", ProviderError("overloaded"), ProviderError("overloaded"), "fine now")
    result = llm_ctx.gateway.invoke(HI)
    assert (result.model, result.message.content) == ("fake-large", "fine now")
    assert llm_ctx.gateway.waits == [1.0, 2.0]
    assert result.reason == "the default model; retry 2 after overloaded"
    assert [c.status for c in calls(llm_ctx)] == ["error", "error", "ok"]


def test_a_retry_after_from_the_provider_is_respected(llm_ctx, fake):
    fake.script("fake-large", ProviderError("rate_limited", "429", retry_after=7), "ok")
    llm_ctx.gateway.invoke(HI)
    assert llm_ctx.gateway.waits == [7]


def test_when_retries_run_out_the_next_model_answers_and_says_why(llm_ctx, fake):
    fake.script("fake-large", *[ProviderError("rate_limited")] * 3)
    result = llm_ctx.gateway.invoke(HI)
    assert result.model == "fake-small"
    assert result.reason == "fallback model #1; used because fake-large failed (rate_limited)"
    rows = calls(llm_ctx)
    assert [(r.model, r.status, r.error_kind) for r in rows] == [
        ("fake-large", "error", "rate_limited")] * 3 + [("fake-small", "ok", None)]
    assert len({r.request_id for r in rows}) == 1          # one request, four attempts


def test_out_of_credit_is_not_retried_but_falls_back_at_once(llm_ctx, fake):
    fake.script("fake-large", ProviderError("credit_exhausted", "credit balance is too low"))
    assert llm_ctx.gateway.invoke(HI).model == "fake-small"
    assert llm_ctx.gateway.waits == []


def test_odd_output_counts_as_a_failure(llm_ctx, fake):
    fake.script("fake-large", "", AIMessage(content="", invalid_tool_calls=[
        {"name": "x", "args": "{oops", "id": "1", "error": "bad json", "type": "invalid_tool_call"}]), "good")
    result = llm_ctx.gateway.invoke(HI)
    assert result.message.content == "good"
    assert [c.error_kind for c in calls(llm_ctx)] == ["bad_output", "bad_output", None]


def test_which_failures_retry_and_fall_back_are_user_settings(llm_ctx, fake):
    set_config(llm_ctx, llm_retry_on=[], llm_fallback_on=["timeout"])
    fake.script("fake-large", ProviderError("server_error", "500"))
    with pytest.raises(LLMRequestError) as caught:
        llm_ctx.gateway.invoke(HI)
    assert caught.value.kind == "server_error"
    assert len(calls(llm_ctx)) == 1                          # no retry, no fallback


def test_an_invalid_request_stops_at_once(llm_ctx, fake):
    fake.script("fake-large", ProviderError("invalid_request", "prompt is too long"))
    with pytest.raises(LLMRequestError, match="not retried"):
        llm_ctx.gateway.invoke(HI)


def test_the_fallback_order_is_a_setting_and_can_cross_providers(llm_ctx, fake):
    from assistant.llm.fake import FakeProvider
    other = FakeProvider("other")
    llm_ctx.gateway.providers["other"] = other
    llm_ctx.gateway.catalog.add(ModelInfo("other-model", "other", "Other", 1.0, 1.0, tier=1))
    set_config(llm_ctx, llm_fallback_models=["other-model", "fake-small"])
    fake.script("fake-large", ProviderError("auth", "invalid key"))
    other.script("other-model", "from the other provider")
    result = llm_ctx.gateway.invoke(HI)
    assert (result.model, result.message.content) == ("other-model", "from the other provider")


# ---- the exhausted error ----------------------------------------------------------

def test_when_everything_fails_the_error_says_what_was_tried(llm_ctx, fake):
    fake.script("fake-large", *[ProviderError("timeout")] * 3)
    fake.script("fake-small", ProviderError("credit_exhausted"))
    with pytest.raises(LLMExhaustedError) as caught:
        llm_ctx.gateway.invoke(HI)
    message = str(caught.value)
    assert "fake-large: timeout x3" in message and "fake-small: credit_exhausted" in message
    assert [a["model"] for a in caught.value.attempts] == ["fake-large"] * 3 + ["fake-small"]


def test_offline_gets_a_helpful_hint(llm_ctx, fake):
    fake.script("fake-large", *[ProviderError("connection")] * 3)
    fake.script("fake-small", *[ProviderError("connection")] * 3)
    with pytest.raises(LLMExhaustedError, match="offline"):
        llm_ctx.gateway.invoke(HI)


def test_unusable_models_are_skipped_with_the_reason(llm_ctx, fake):
    llm_ctx.gateway.catalog.update("fake-large", {"enabled": False})
    result = llm_ctx.gateway.invoke(HI)
    assert result.model == "fake-small"
    assert result.attempts[0] == {"model": "fake-large", "status": "skipped", "error_kind": None,
                                  "error": "'fake-large' is disabled in the model catalog",
                                  "reason": "the default model"}


def test_no_api_key_gives_the_clear_missing_key_error(settings):
    from assistant.config import MissingApiKeyError, SettingsManager
    from assistant.db import init_db
    from assistant.services import AppContext
    ctx = AppContext(SettingsManager(env_file=None), init_db(settings))      # real providers, no key
    with pytest.raises(MissingApiKeyError, match="DA_ANTHROPIC_API_KEY"):
        ctx.gateway.invoke(HI)
    ctx.engine.dispose()


# ---- checks when the model changes ------------------------------------------------

def test_switching_to_an_unknown_or_disabled_model_is_refused(llm_ctx):
    with pytest.raises(ModelUnavailableError, match="not in the model catalog"):
        llm_ctx.gateway.set_default("gpt-nothing")
    llm_ctx.gateway.catalog.update("fake-small", {"enabled": False})
    with pytest.raises(ModelUnavailableError, match="disabled"):
        llm_ctx.gateway.set_default("fake-small")
    assert llm_ctx.settings.default_model == "fake-large"


def test_switching_to_a_model_whose_provider_has_no_key_is_refused(llm_ctx):
    with pytest.raises(ModelUnavailableError, match="provider 'anthropic' is not available"):
        llm_ctx.gateway.set_default("claude-sonnet-5-5")


def test_a_stronger_or_dearer_model_needs_confirmation(llm_ctx):
    with pytest.raises(ConfirmationNeeded) as caught:
        llm_ctx.gateway.set_default("fake-huge")
    assert any("stronger" in w for w in caught.value.warnings)
    assert any("2.0x" in w for w in caught.value.warnings)
    assert llm_ctx.settings.default_model == "fake-large"          # nothing changed yet
    result = llm_ctx.gateway.set_default("fake-huge", confirm=True)
    assert llm_ctx.settings.default_model == "fake-huge" and result["warnings"]


def test_a_cheaper_model_needs_no_confirmation_and_is_used_from_then_on(llm_ctx, fake):
    assert llm_ctx.gateway.set_default("fake-small")["warnings"] == []
    assert llm_ctx.gateway.invoke(HI).model == "fake-small"


def test_per_assistant_models_are_checked_too(llm_ctx):
    with pytest.raises(ConfirmationNeeded):
        llm_ctx.gateway.set_assistant_model("tasks", "fake-huge")
    llm_ctx.gateway.set_assistant_model("tasks", "fake-small")
    assert llm_ctx.gateway.effective_model("tasks") == {"model": "fake-small",
                                                        "reason": "set for the tasks assistant"}
    assert llm_ctx.gateway.effective_model("general")["model"] == "fake-large"


def test_an_env_var_hiding_the_change_is_reported(llm_ctx, monkeypatch):
    monkeypatch.setenv("DA_DEFAULT_MODEL", "fake-large")
    llm_ctx.settings_manager._stamp = None         # force a re-read with the env var
    with pytest.raises(ModelUnavailableError, match="DA_DEFAULT_MODEL"):
        llm_ctx.gateway.set_default("fake-small")


# ---- cost ------------------------------------------------------------------------

def test_cost_is_tokens_times_the_catalog_price():
    sonnet = ModelInfo("claude-sonnet-5-5", "anthropic", input_per_mtok=2.0, output_per_mtok=10.0)
    assert Catalog.cost(sonnet, 1000, 500) == pytest.approx(0.007)
    assert Catalog.cost(None, 1000, 500) == 0.0


def test_the_seeded_catalog_has_prices(engine):
    catalog = Catalog(engine)
    assert {m.id for m in catalog.list()} == {"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"}
    assert catalog.get("claude-sonnet-5-5").output_per_mtok == 10.0


def test_every_call_is_costed_and_the_total_adds_up(llm_ctx, fake):
    usage = {"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500}
    fake.script("fake-large", AIMessage(content="a", usage_metadata=usage), ProviderError("rate_limited"),
                AIMessage(content="b", usage_metadata=usage))
    llm_ctx.gateway.invoke(HI, assistant="tasks")
    llm_ctx.gateway.invoke(HI, assistant="general")
    report = usage_report(llm_ctx.engine)
    assert report["total_cost_usd"] == pytest.approx(0.014)             # 2 x (1000x$2 + 500x$10)/1M
    assert report["totals"]["calls"] == 3 and report["totals"]["failed"] == 1
    assert {g["key"]: g["cost_usd"] for g in report["by_assistant"]} == {"general": 0.007, "tasks": 0.007}
    assert report["by_model"][0]["avg_input_tokens"] == 1000          # per answered call


def test_a_price_change_applies_to_later_calls(llm_ctx, fake):
    usage = {"input_tokens": 1_000_000, "output_tokens": 0, "total_tokens": 1_000_000}
    fake.script("fake-large", AIMessage(content="a", usage_metadata=usage), AIMessage(content="b", usage_metadata=usage))
    llm_ctx.gateway.invoke(HI)
    llm_ctx.gateway.catalog.update("fake-large", {"input_per_mtok": 3.0})
    llm_ctx.gateway.invoke(HI)
    assert [c.cost_usd for c in calls(llm_ctx)] == [2.0, 3.0]


# ---- streaming ---------------------------------------------------------------------

def test_streaming_falls_back_only_before_anything_was_shown(llm_ctx, fake):
    fake.script("fake-large", *[ProviderError("overloaded")] * 3)
    fake.script("fake-small", "small model answer")
    pieces = [c.content for c in llm_ctx.gateway.stream(HI)]
    assert "".join(pieces) == "small model answer"


def test_a_stream_that_breaks_halfway_is_not_silently_switched(llm_ctx, fake):
    fake.script("fake-large", MidStream("half an", ProviderError("server_error")))
    shown = []
    with pytest.raises(LLMStreamBroken, match="broke off"):
        for chunk in llm_ctx.gateway.stream(HI):
            shown.append(chunk.content)
    assert "".join(shown) == "half an"
    assert [c.model for c in calls(llm_ctx)] == ["fake-large"]


def test_a_stopped_stream_is_recorded_with_estimated_tokens(llm_ctx, fake):
    fake.script("fake-large", "one two three four five")
    stream = llm_ctx.gateway.stream(HI)
    next(stream)
    stream.close()                                             # the user pressed stop
    [row] = calls(llm_ctx)
    assert (row.status, row.estimated) == ("stopped", True) and row.cost_usd > 0


# ---- keys never leak ------------------------------------------------------------------

def test_the_key_never_reaches_records_logs_or_errors(llm_ctx, fake, isolated):
    from assistant.logging_setup import setup_logging
    setup_logging(llm_ctx.settings.logs_dir, "DEBUG")
    fake.script("fake-large", *[ProviderError("auth", f"invalid x-api-key {FAKE_KEY}")] * 3)
    fake.script("fake-small", *[ProviderError("auth", f"invalid x-api-key {FAKE_KEY}")] * 3)
    with pytest.raises(LLMExhaustedError) as caught:
        llm_ctx.gateway.invoke([HumanMessage(f"my key is {FAKE_KEY}")])
    assert FAKE_KEY not in str(caught.value) and FAKE_KEY not in json.dumps(caught.value.attempts)
    with llm_ctx.engine.connect() as conn:
        dump = json.dumps([list(r) for r in conn.execute(text("SELECT * FROM llm_calls"))], default=str)
    assert "[REDACTED]" in dump and FAKE_KEY not in dump
    for path in isolated.rglob("*"):
        if path.is_file() and path.suffix in (".jsonl", ".log", ".json"):
            assert FAKE_KEY not in path.read_text(encoding="utf-8", errors="ignore"), path


# ---- recognising real provider errors ---------------------------------------------------

def _anthropic_error(cls, status, message="boom", headers=None):
    import httpx2
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(message, response=httpx2.Response(status, request=request, headers=headers or {}), body=None)


def test_anthropic_errors_are_classified():
    import anthropic
    import httpx2
    assert classify(_anthropic_error(anthropic.RateLimitError, 429, headers={"retry-after": "3"})).retry_after == 3
    assert classify(_anthropic_error(anthropic.OverloadedError, 529)).kind == "overloaded"
    assert classify(_anthropic_error(anthropic.InternalServerError, 500)).kind == "server_error"
    assert classify(_anthropic_error(anthropic.AuthenticationError, 401)).kind == "auth"
    assert classify(_anthropic_error(anthropic.NotFoundError, 404)).kind == "model_not_found"
    assert classify(_anthropic_error(anthropic.BadRequestError, 400,
                                     "Your credit balance is too low")).kind == "credit_exhausted"
    assert classify(_anthropic_error(anthropic.BadRequestError, 400)).kind == "invalid_request"
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    assert classify(anthropic.APITimeoutError(request=request)).kind == "timeout"
    assert classify(anthropic.APIConnectionError(request=request)).kind == "connection"
