"""Tables from spreadsheets and CSV files, for the tables assistant.

    list_tables(kb, assistant)            which tables this assistant may see
    describe(kb, table_id, assistant)     columns (with a SQL-safe name and a type), samples,
                                          blank rows dropped, warnings (e.g. a mislabelled column)
    query(kb, table_id, sql, assistant)   a read-only SELECT over that one table

Why SQL? "How many hours did Ana log on Beacon in 2024?" needs exact sums and
filters; a model reading rows as text gets those wrong. The query runs on a
private in-memory SQLite copy of the table, and an "authorizer" lets it only
read: no writing, no attaching files, no PRAGMAs. It is also stopped after
TIME_LIMIT seconds and returns at most MAX_ROWS rows.
"""
import re
import sqlite3
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from assistant.knowledge.loaders import column_types
from assistant.models import KbDocumentRow, KbTableRow
from assistant.repository import DataError, NotFoundError

MAX_ROWS = 200
TIME_LIMIT = 2.0


def sql_names(columns: list[str]) -> list[str]:
    """'Start Date' -> start_date; unique; never empty or starting with a digit."""
    out = []
    for i, c in enumerate(columns):
        name = re.sub(r"[^0-9a-zA-Z]+", "_", str(c)).strip("_").lower() or f"column_{i + 1}"
        if name[0].isdigit():
            name = f"c_{name}"
        base, n = name, 2
        while name in out:
            name, n = f"{base}_{n}", n + 1
        out.append(name)
    return out


def _allowed_documents(kb, assistant: str | None) -> dict[str, KbDocumentRow]:
    from assistant.knowledge.retrieval import Retriever
    sources = Retriever(kb).allowed_sources(assistant)
    with Session(kb.engine) as session:
        docs = list(session.scalars(select(KbDocumentRow).where(KbDocumentRow.source_id.in_(list(sources)),
                                                               KbDocumentRow.status == "indexed")))
        for d in docs:
            session.expunge(d)
    boundary = kb.boundary()
    visible = {}
    for d in docs:
        try:
            if boundary.resolve(d.workspace, d.path).exists():
                visible[d.id] = d
        except Exception:
            continue
    return visible


def list_tables(kb, assistant: str | None = None) -> list[dict]:
    docs = _allowed_documents(kb, assistant)
    with Session(kb.engine) as session:
        rows = session.scalars(select(KbTableRow).where(KbTableRow.document_id.in_(list(docs)))
                               .order_by(KbTableRow.id)).all()
        return [{"id": t.id, "name": t.name, "path": docs[t.document_id].path, "workspace": docs[t.document_id].workspace,
                 "columns": len(t.columns), "rows": len(t.rows), "notes": len(t.notes)} for t in rows]


def _table(kb, table_id: str, assistant: str | None) -> tuple[KbTableRow, KbDocumentRow]:
    docs = _allowed_documents(kb, assistant)
    with Session(kb.engine) as session:
        table = session.get(KbTableRow, table_id)
        if table is None or table.document_id not in docs:
            raise NotFoundError(f"no table {table_id} (or it is outside what this assistant may read)")
        session.expunge(table)
    return table, docs[table.document_id]


def describe(kb, table_id: str, assistant: str | None = None) -> dict:
    table, doc = _table(kb, table_id, assistant)
    types = column_types(table.columns, table.rows)
    names = sql_names(table.columns)
    columns = []
    for i, (heading, name, kind) in enumerate(zip(table.columns, names, types)):
        samples = []
        for r in table.rows:
            if i < len(r) and r[i] is not None and r[i] not in samples:
                samples.append(r[i])
            if len(samples) == 3:
                break
        columns.append({"heading": heading, "sql_name": name, "type": kind, "samples": samples})
    return {"id": table.id, "name": table.name, "path": doc.path, "workspace": doc.workspace,
            "rows": len(table.rows), "blank_rows_dropped": table.blank_rows, "columns": columns,
            "warnings": table.notes, "sql_table": "t",
            "how_to_query": "SELECT ... FROM t WHERE ...  (use the sql_name of each column)"}


def _authorizer(action, arg1, arg2, db, source):
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
               getattr(sqlite3, "SQLITE_RECURSIVE", 33)}           # WITH RECURSIVE (the time limit applies)
    return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY


def query(kb, table_id: str, sql: str, assistant: str | None = None) -> dict:
    table, doc = _table(kb, table_id, assistant)
    statement = sql.strip().rstrip(";")
    if ";" in statement:
        raise DataError("one SELECT statement only")
    if not re.match(r"(?is)^\s*(select|with)\b", statement):
        raise DataError("only SELECT queries are allowed")
    names = sql_names(table.columns)
    con = sqlite3.connect(":memory:")
    try:
        con.execute(f"CREATE TABLE t ({', '.join(f'"{n}"' for n in names)})")
        con.executemany(f"INSERT INTO t VALUES ({', '.join('?' for _ in names)})",
                        [[_plain(v) for v in r] for r in table.rows])
        con.set_authorizer(_authorizer)                       # from here on: read only
        started = time.monotonic()
        con.set_progress_handler(lambda: 1 if time.monotonic() - started > TIME_LIMIT else 0, 10_000)
        try:
            cursor = con.execute(statement)
            rows = cursor.fetchmany(MAX_ROWS + 1)
        except sqlite3.DatabaseError as err:
            message = str(err)
            if "interrupted" in message:
                message = f"the query took longer than {TIME_LIMIT:g} seconds"
            raise DataError(f"query failed: {message}") from None
        columns = [d[0] for d in cursor.description or []]
    finally:
        con.close()
    return {"table": table.id, "path": doc.path, "columns": columns, "rows": rows[:MAX_ROWS],
            "truncated": len(rows) > MAX_ROWS, "warnings": table.notes}


def _plain(value):
    if isinstance(value, (int, float, str)) or value is None:
        if isinstance(value, str) and re.fullmatch(r"-?\d+(\.\d+)?", value):
            return float(value) if "." in value else int(value)
        return value
    return str(value)
