"""Repository: the only code that reads and writes record tables.

One generic Repository class serves every kind of record. It takes and returns
the pydantic records from domain.py, so callers never see SQL or ORM rows.

Every change:
  - bumps the record's `version` (its edit counter),
  - writes a line to record_history with a full copy of the record,
  - keeps the full-text index in step,
all inside the caller's transaction (so either all of it happens, or none).
"""
# Annotations are read lazily, so `list[...]` below still means the built-in
# list even though this class has a method called `list`.
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError

from assistant.domain import Record, load_record, utc_now
from assistant.models import HistoryRow
from assistant.observability import obs

# Fields callers may never set directly; the repository manages them.
PROTECTED = {"id", "schema_version", "version", "created_at", "updated_at", "deleted_at", "deleted_with"}


class DataError(Exception):
    """Base class for data-layer problems the caller should handle."""


class NotFoundError(DataError):
    pass


class InvalidReferenceError(DataError):
    """A link points to a record that does not exist or is in the trash."""


class ConflictError(DataError):
    """Someone else changed the same fields since the caller last read the record."""

    def __init__(self, kind: str, entity_id: str, fields: set[str], current_version: int):
        self.fields = fields
        self.current_version = current_version
        super().__init__(f"{kind} {entity_id} was changed by someone else "
                         f"(now at version {current_version}); conflicting fields: {', '.join(sorted(fields))}")


@dataclass(frozen=True)
class HistoryEntry:
    version: int
    action: str
    changed_fields: list[str]
    actor: str
    at: datetime


class Repository:
    def __init__(self, store, kind: str, row_cls, model_cls: type[Record],
                 title_field: str | None = None, body_fields: tuple[str, ...] = ()):
        self.store = store
        self.session = store.session
        self.kind = kind                    # e.g. "notes"
        self.row_cls = row_cls              # e.g. NoteRow
        self.model_cls = model_cls          # e.g. Note
        self.title_field = title_field      # what the search index uses as title...
        self.body_fields = body_fields      # ...and as body (neither = not searchable)

    # ---- converting between rows and records -----------------------------

    def _to_model(self, row) -> Record:
        data = {col.key: getattr(row, col.key) for col in row.__table__.columns}
        return self.model_cls.model_validate(data)

    @staticmethod
    def _columns(model: Record) -> dict:
        data = model.model_dump(exclude={"schema_version"})
        as_json = model.model_dump(mode="json")      # JSON columns need plain text, not datetimes
        return {k: (as_json[k] if isinstance(v, (list, dict)) else v.value if isinstance(v, Enum) else v)
                for k, v in data.items()}

    def _row(self, entity_id: str, include_deleted: bool = False):
        row = self.session.get(self.row_cls, entity_id)
        if row is None or (row.deleted_at is not None and not include_deleted):
            raise NotFoundError(f"{self.kind} {entity_id} not found")
        return row

    # ---- reading ---------------------------------------------------------

    def get(self, entity_id: str, include_deleted: bool = False) -> Record:
        return self._to_model(self._row(entity_id, include_deleted))

    def list(self, include_deleted: bool = False, only_deleted: bool = False,
             limit: int | None = 100, offset: int = 0, **filters) -> list[Record]:
        query = select(self.row_cls)
        for name, value in filters.items():
            query = query.where(getattr(self.row_cls, name) == (value.value if isinstance(value, Enum) else value))
        if only_deleted:
            query = query.where(self.row_cls.deleted_at.is_not(None))
        elif not include_deleted:
            query = query.where(self.row_cls.deleted_at.is_(None))
        query = query.order_by(self.row_cls.updated_at.desc(), self.row_cls.id).offset(offset)
        if limit is not None:
            query = query.limit(limit)
        return [self._to_model(row) for row in self.session.scalars(query)]

    # ---- creating and changing ------------------------------------------

    def add(self, model: Record, actor: str = "user") -> Record:
        if not isinstance(model, self.model_cls):
            raise TypeError(f"{self.kind} repository stores {self.model_cls.__name__}, got {type(model).__name__}")
        self._check_links(model)
        self._flush(lambda: self.session.add(self.row_cls(**self._columns(model))))
        self._log(model, "create", sorted(set(type(model).model_fields) - PROTECTED), actor)
        self._index(model)
        return model

    def update(self, entity_id: str, changes: dict, expected_version: int, actor: str = "user") -> Record:
        """Change some fields. `expected_version` is the version the caller read.

        If others changed the record since then, the change still goes through
        when they touched DIFFERENT fields (merge); if they touched the SAME
        fields, ConflictError is raised and nothing is written.
        """
        bad = (set(changes) & PROTECTED) | (set(changes) - set(self.model_cls.model_fields))
        if bad:
            raise ValueError(f"cannot set field(s) {', '.join(sorted(bad))} on {self.kind}")
        row = self._row(entity_id)
        current = self._to_model(row)
        if expected_version != current.version:
            self._check_mergeable(entity_id, expected_version, current.version, set(changes))
        return self._apply(row, current, changes, "update", actor)

    def _check_mergeable(self, entity_id, expected: int, current: int, fields: set[str]) -> None:
        if not 1 <= expected < current:
            raise ConflictError(self.kind, entity_id, fields, current)
        newer = self.session.scalars(select(HistoryRow).where(
            HistoryRow.kind == self.kind, HistoryRow.entity_id == entity_id,
            HistoryRow.version > expected)).all()
        if len(newer) != current - expected:      # history was pruned: we cannot tell, so refuse
            raise ConflictError(self.kind, entity_id, fields, current)
        touched_by_others = {f for entry in newer for f in entry.changed_fields}
        overlap = touched_by_others & fields
        if overlap:
            obs.record("data.conflict", status="rejected", details={"kind": self.kind, "fields": sorted(overlap)})
            raise ConflictError(self.kind, entity_id, overlap, current)
        obs.record("data.merge", details={"kind": self.kind, "from_version": expected, "to_version": current})

    def _apply(self, row, current: Record, changes: dict, action: str, actor: str) -> Record:
        """Validate the whole changed record, write it, and record history."""
        new = self.model_cls.model_validate(
            current.model_dump() | changes | {"version": current.version + 1, "updated_at": utc_now()})
        changed = sorted(k for k in changes if getattr(new, k) != getattr(current, k))
        if not changed:
            return current                      # nothing really changed: no new version
        self._check_links(new)

        def write():
            for key, value in self._columns(new).items():
                setattr(row, key, value)
        self._flush(write)
        self._log(new, action, changed, actor)
        self._index(new)
        return new

    # ---- trash (soft delete) ------------------------------------------------

    def delete(self, entity_id: str, actor: str = "user", _with: str | None = None) -> Record:
        """Move to the trash. Children marked 'cascade' go with it, labelled with who took them."""
        row = self._row(entity_id)
        new = self._set_deleted(row, utc_now(), _with, "delete", actor)
        for relation in self.store.relations_from(self.kind, "cascade"):
            child_repo = self.store.repo(relation.child)
            for child in child_repo.list(limit=None, **{relation.fk: entity_id}):
                child_repo.delete(child.id, actor, _with=f"{self.kind}/{entity_id}")
        return new

    def undelete(self, entity_id: str, actor: str = "user") -> Record:
        """Bring back from the trash, with the children that were deleted together with it."""
        row = self._row(entity_id, include_deleted=True)
        if row.deleted_at is None:
            return self._to_model(row)
        new = self._set_deleted(row, None, None, "undelete", actor)
        me = f"{self.kind}/{entity_id}"
        for relation in self.store.relations_from(self.kind, "cascade"):
            child_repo = self.store.repo(relation.child)
            for child in child_repo.list(only_deleted=True, limit=None, **{relation.fk: entity_id}):
                if child.deleted_with == me:      # deleted together, so restored together
                    child_repo.undelete(child.id, actor)
        return new

    def _set_deleted(self, row, at: datetime | None, with_: str | None, action: str, actor: str) -> Record:
        current = self._to_model(row)
        new = self.model_cls.model_validate(current.model_dump() | {
            "deleted_at": at, "deleted_with": with_, "version": current.version + 1, "updated_at": utc_now()})
        if at is None:
            self._check_links(new)          # e.g. cannot restore a task whose project is in the trash
        row.deleted_at, row.deleted_with = new.deleted_at, new.deleted_with
        row.version, row.updated_at = new.version, new.updated_at
        self._flush(lambda: None)
        self._log(new, action, ["deleted_at"], actor)
        self._index(new)
        return new

    def purge(self, entity_id: str, actor: str = "retention") -> None:
        """Remove for good: the record, its history and its search entry."""
        row = self._row(entity_id, include_deleted=True)
        for relation in self.store.relations_from(self.kind):
            child_repo = self.store.repo(relation.child)
            for child in child_repo.list(include_deleted=True, limit=None, **{relation.fk: entity_id}):
                if relation.on_delete == "cascade":
                    child_repo.purge(child.id, actor)
                else:  # "keep": the child stays, only the link is cleared
                    child_row = child_repo._row(child.id, include_deleted=True)
                    child_repo._apply(child_row, child, {relation.fk: None}, "unlink", actor)
        self.session.execute(delete(HistoryRow).where(
            HistoryRow.kind == self.kind, HistoryRow.entity_id == entity_id))
        self._unindex(entity_id)
        self.session.delete(row)
        self.session.flush()

    # ---- history ---------------------------------------------------------

    def history(self, entity_id: str) -> list[HistoryEntry]:
        rows = self.session.scalars(select(HistoryRow).where(
            HistoryRow.kind == self.kind, HistoryRow.entity_id == entity_id).order_by(HistoryRow.version))
        return [HistoryEntry(r.version, r.action, r.changed_fields, r.actor, r.at) for r in rows]

    def get_version(self, entity_id: str, version: int) -> Record:
        """The record exactly as it was at `version` (upgraded to today's shape)."""
        row = self.session.scalars(select(HistoryRow).where(
            HistoryRow.kind == self.kind, HistoryRow.entity_id == entity_id,
            HistoryRow.version == version)).first()
        if row is None:
            raise NotFoundError(f"{self.kind} {entity_id} has no version {version} in its history")
        return load_record(self.model_cls, row.snapshot)

    def restore_version(self, entity_id: str, version: int, expected_version: int,
                        actor: str = "user") -> Record:
        """Make an old version current again. This adds a NEW version; nothing is lost."""
        old = self.get_version(entity_id, version)
        row = self._row(entity_id)
        current = self._to_model(row)
        if expected_version != current.version:   # restoring is all-or-nothing: no merging
            raise ConflictError(self.kind, entity_id, {"*"}, current.version)
        content_fields = set(self.model_cls.model_fields) - PROTECTED
        changes = {f: getattr(old, f) for f in content_fields if getattr(old, f) != getattr(current, f)}
        return self._apply(row, current, changes, f"restore:v{version}", actor)

    # ---- helpers ---------------------------------------------------------

    def _check_links(self, model: Record) -> None:
        """Links must point to records that exist and are not in the trash."""
        for relation in self.store.relations_to(self.kind):
            parent_id = getattr(model, relation.fk)
            if parent_id is None:
                continue
            parent = self.session.get(self.store.repo(relation.parent).row_cls, parent_id)
            if parent is None:
                raise InvalidReferenceError(f"{relation.fk} '{parent_id}' does not exist")
            if parent.deleted_at is not None and model.deleted_at is None:
                raise InvalidReferenceError(f"{relation.fk} '{parent_id}' is in the trash; restore it first")

    def _flush(self, action) -> None:
        """Run a write in a savepoint, so a failure undoes only this write."""
        try:
            with self.session.begin_nested():
                action()
                self.session.flush()
        except IntegrityError as err:
            message = str(err.orig)
            if "UNIQUE" in message:
                raise DataError(f"a {self.kind} record with this id already exists") from None
            raise InvalidReferenceError(f"{self.kind}: {message}") from None

    def _log(self, model: Record, action: str, changed: list[str], actor: str) -> None:
        self.session.add(HistoryRow(
            kind=self.kind, entity_id=model.id, version=model.version, action=action,
            changed_fields=changed, snapshot=model.model_dump(mode="json"), actor=actor, at=utc_now()))

    def _index(self, model: Record) -> None:
        self._unindex(model.id)
        if model.deleted_at is not None or not (self.title_field or self.body_fields):
            return
        title = str(getattr(model, self.title_field)) if self.title_field else ""
        parts = [getattr(model, f) for f in self.body_fields]
        body = " ".join(" ".join(p) if isinstance(p, list) else str(p) for p in parts)
        self.session.execute(
            text("INSERT INTO search_index (kind, entity_id, title, body) VALUES (:k, :i, :t, :b)"),
            {"k": self.kind, "i": model.id, "t": title, "b": body})

    def _unindex(self, entity_id: str) -> None:
        self.session.execute(text("DELETE FROM search_index WHERE kind = :k AND entity_id = :i"),
                             {"k": self.kind, "i": entity_id})
