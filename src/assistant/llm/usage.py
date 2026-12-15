"""What the model calls cost, and why: read from the llm_calls table.

    usage_report(engine)                        -> everything
    usage_report(engine, since=..., until=...)  -> e.g. this month

The answer to "why did simple questions cost so much?" is in the numbers:
  - avg_input_tokens per assistant: every question also sends the system
    prompt, memories, the conversation so far and the tool descriptions;
  - failed attempts and retries are listed (a failure usually costs nothing,
    but a retried answer is paid once per successful call);
  - each record's meta says what its context was made of (see llm_calls).
"""
from datetime import datetime

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from assistant.models import LlmCallRow


def _where(query, since: datetime | None, until: datetime | None, assistant: str | None = None):
    if since is not None:
        query = query.where(LlmCallRow.at >= since)
    if until is not None:
        query = query.where(LlmCallRow.at < until)
    if assistant is not None:
        query = query.where(LlmCallRow.assistant == assistant)
    return query


def _group(session, column, since, until, assistant) -> list[dict]:
    query = select(column.label("key"),
                   func.count().label("calls"),
                   func.sum(case((LlmCallRow.status == "ok", 1), else_=0)).label("ok"),
                   func.sum(case((LlmCallRow.status == "error", 1), else_=0)).label("failed"),
                   func.sum(LlmCallRow.input_tokens).label("input_tokens"),
                   func.sum(LlmCallRow.output_tokens).label("output_tokens"),
                   func.sum(LlmCallRow.cost_usd).label("cost_usd")).group_by(column).order_by(column)
    rows = session.execute(_where(query, since, until, assistant)).all()
    return [{"key": r.key, "calls": r.calls, "ok": r.ok or 0, "failed": r.failed or 0,
             "input_tokens": r.input_tokens or 0, "output_tokens": r.output_tokens or 0,
             # per ANSWERED call: failed attempts send nothing billable and would hide the real size
             "avg_input_tokens": round((r.input_tokens or 0) / (r.ok or r.calls)) if r.calls else 0,
             "cost_usd": round(r.cost_usd or 0.0, 6)} for r in rows]


def usage_report(engine, since: datetime | None = None, until: datetime | None = None,
                 assistant: str | None = None) -> dict:
    with Session(engine) as session:
        by_model = _group(session, LlmCallRow.model, since, until, assistant)
        totals = {
            "calls": sum(g["calls"] for g in by_model),
            "ok": sum(g["ok"] for g in by_model),
            "failed": sum(g["failed"] for g in by_model),
            "input_tokens": sum(g["input_tokens"] for g in by_model),
            "output_tokens": sum(g["output_tokens"] for g in by_model),
            "cost_usd": round(sum(g["cost_usd"] for g in by_model), 6),
        }
        estimated = session.scalar(_where(select(func.count()).where(LlmCallRow.estimated.is_(True)),
                                          since, until, assistant)) or 0
        return {
            "since": since, "until": until, "total_cost_usd": totals["cost_usd"], "totals": totals,
            "estimated_calls": estimated,     # stopped streams: tokens guessed, not reported by the provider
            "by_model": by_model,
            "by_assistant": _group(session, LlmCallRow.assistant, since, until, assistant),
            "by_day": _group(session, func.substr(LlmCallRow.at, 1, 10), since, until, assistant),
            "by_prompt_version": _group(session, LlmCallRow.prompt_version, since, until, assistant),
        }


def list_calls(engine, conversation_id: str | None = None, request_id: str | None = None,
               limit: int = 50, offset: int = 0, full: bool = False) -> list[dict]:
    with Session(engine) as session:
        query = select(LlmCallRow).order_by(LlmCallRow.id.desc()).offset(offset).limit(limit)
        if conversation_id:
            query = query.where(LlmCallRow.conversation_id == conversation_id)
        if request_id:
            query = query.where(LlmCallRow.request_id == request_id)
        out = []
        for row in session.scalars(query):
            item = {c.key: getattr(row, c.key) for c in LlmCallRow.__table__.columns}
            if not full:
                item.pop("input_text")
                item.pop("output_text")
            out.append(item)
        return out
