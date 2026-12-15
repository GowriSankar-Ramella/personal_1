"""The model catalog: which models exist, from which provider, and their prices.

Kept in the database (table llm_models, seeded by migration 0005), so adding
a model or changing a price is a data change, not a code change:

    catalog = Catalog(engine)
    catalog.add(ModelInfo("claude-opus-5-5", "anthropic", "Claude Opus 5.5", 4.0, 20.0, tier=3))
    catalog.update("claude-opus-5-5", {"output_per_mtok": 18.0})
    catalog.cost(catalog.get("claude-sonnet-5-5"), input_tokens=1000, output_tokens=500)  # 0.007
"""
import re
from dataclasses import asdict, dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from assistant.domain import utc_now
from assistant.models import LlmModelRow
from assistant.repository import DataError, NotFoundError

TIERS = {1: "small", 2: "medium", 3: "large"}
EDITABLE = {"label", "input_per_mtok", "output_per_mtok", "tier", "context_window", "enabled"}


@dataclass(frozen=True)
class ModelInfo:
    id: str
    provider: str
    label: str = ""
    input_per_mtok: float = 0.0
    output_per_mtok: float = 0.0
    tier: int = 2
    context_window: int = 200_000
    enabled: bool = True

    def as_dict(self) -> dict:
        return asdict(self) | {"tier_name": TIERS.get(self.tier, str(self.tier))}


def _info(row: LlmModelRow) -> ModelInfo:
    return ModelInfo(row.id, row.provider, row.label, row.input_per_mtok, row.output_per_mtok,
                     row.tier, row.context_window, row.enabled)


def _check(values: dict) -> None:
    if "id" in values and not re.fullmatch(r"[A-Za-z0-9._:\-/]{1,100}", values["id"]):
        raise DataError("model id may use letters, digits and . _ : - / (at most 100 characters)")
    for price in ("input_per_mtok", "output_per_mtok"):
        if price in values and not (0 <= values[price] <= 10_000):
            raise DataError(f"{price} must be between 0 and 10000 (US$ per million tokens)")
    if "tier" in values and values["tier"] not in TIERS:
        raise DataError("tier must be 1 (small), 2 (medium) or 3 (large)")
    if "context_window" in values and not (1_000 <= values["context_window"] <= 100_000_000):
        raise DataError("context_window must be between 1000 and 100000000 tokens")


class Catalog:
    def __init__(self, engine):
        self.engine = engine

    def list(self) -> list[ModelInfo]:
        with Session(self.engine) as session:
            rows = session.scalars(select(LlmModelRow).order_by(LlmModelRow.provider, LlmModelRow.tier.desc(),
                                                                LlmModelRow.id))
            return [_info(r) for r in rows]

    def get(self, model_id: str) -> ModelInfo | None:
        with Session(self.engine) as session:
            row = session.get(LlmModelRow, model_id)
            return _info(row) if row else None

    def add(self, info: ModelInfo) -> ModelInfo:
        _check(asdict(info))
        with Session(self.engine) as session, session.begin():
            if session.get(LlmModelRow, info.id) is not None:
                raise DataError(f"model '{info.id}' is already in the catalog; change it with PATCH")
            now = utc_now()
            session.add(LlmModelRow(**asdict(info), created_at=now, updated_at=now))
        return info

    def update(self, model_id: str, changes: dict) -> ModelInfo:
        bad = set(changes) - EDITABLE
        if bad:
            raise DataError(f"cannot change {', '.join(sorted(bad))}; changeable: {', '.join(sorted(EDITABLE))}")
        _check(changes)
        with Session(self.engine) as session, session.begin():
            row = session.get(LlmModelRow, model_id)
            if row is None:
                raise NotFoundError(f"model '{model_id}' is not in the catalog")
            for name, value in changes.items():
                setattr(row, name, value)
            row.updated_at = utc_now()
            return _info(row)

    @staticmethod
    def cost(info: ModelInfo | None, input_tokens: int, output_tokens: int) -> float:
        """US$ for one call. Unknown model -> 0 (and the record says so)."""
        if info is None:
            return 0.0
        return round(input_tokens * info.input_per_mtok / 1_000_000
                     + output_tokens * info.output_per_mtok / 1_000_000, 8)
