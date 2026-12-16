"""Reading documents: each kind of file becomes sections of text (and tables).

    doc = load(Path("paper.pdf"))
    doc.status    "ok" | "needs_ocr" | "skipped" | "failed"
    doc.sections  [Section("page 1", "..."), ...]       -> split into passages for search
    doc.tables    [Table(...)]                            -> spreadsheets / CSV, for the tables assistant

Supported: .txt .md .pdf .docx .csv .xlsx
A scanned PDF (no text layer) is reported as "needs_ocr", not silently
indexed as empty: there is no OCR engine in this project (see the gap log).
"""
import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

KINDS = {".txt": "text", ".text": "text", ".md": "markdown", ".markdown": "markdown", ".pdf": "pdf",
         ".docx": "docx", ".csv": "csv", ".xlsx": "xlsx", ".xlsm": "xlsx"}
MAX_TABLE_ROWS = 50_000
ROWS_PER_PASSAGE = 20


@dataclass
class Section:
    location: str                      # where in the file: "page 3", "## Methods", "Sheet1 rows 2-21"
    text: str


@dataclass
class Table:
    name: str
    columns: list[str]
    rows: list[list]
    blank_rows: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass
class LoadedDoc:
    kind: str
    title: str = ""
    sections: list[Section] = field(default_factory=list)
    tables: list[Table] = field(default_factory=list)
    status: str = "ok"
    detail: str = ""


def kind_of(path: Path) -> str:
    return KINDS.get(path.suffix.lower(), "other")


def load(path: Path, data: bytes | None = None) -> LoadedDoc:
    """data: the file's bytes, if already read (the indexer reads once, hashes and parses the same bytes)."""
    kind = kind_of(path)
    if kind == "other":
        return LoadedDoc(kind, path.stem, status="skipped", detail=f"file type '{path.suffix or '(none)'}' is not supported")
    data = path.read_bytes() if data is None else data
    try:
        doc = _LOADERS[kind](path, data)
    except Exception as err:                         # a damaged file must not stop the whole folder
        return LoadedDoc(kind, path.stem, status="failed", detail=f"could not read it: {type(err).__name__}: {err}"[:300])
    doc.title = doc.title or path.stem
    if doc.status == "ok" and not any(s.text.strip() for s in doc.sections):
        doc.status, doc.detail = "skipped", doc.detail or "no text in the file"
    return doc


# ---- text ---------------------------------------------------------------------------

def _decode(data: bytes) -> tuple[str, str]:
    for encoding in ("utf-8-sig", "utf-8"):
        try:
            return data.decode(encoding), ""
        except UnicodeDecodeError:
            continue
    return data.decode("cp1252", errors="replace"), "not UTF-8: read as Windows-1252"


def _load_text(path: Path, data: bytes) -> LoadedDoc:
    text, note = _decode(data)
    return LoadedDoc("text", path.stem, [Section("", text)], detail=note)


_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def _load_markdown(path: Path, data: bytes) -> LoadedDoc:
    text, note = _decode(data)
    sections, heading, lines, title = [], "", [], ""
    for line in text.splitlines():
        match = _HEADING.match(line)
        if match:
            if any(l.strip() for l in lines):
                sections.append(Section(heading, "\n".join(lines)))
            heading, lines = f"{match.group(1)} {match.group(2)}", [line]
            title = title or match.group(2)
        else:
            lines.append(line)
    if any(l.strip() for l in lines):
        sections.append(Section(heading, "\n".join(lines)))
    return LoadedDoc("markdown", title, sections, detail=note)


# ---- PDF ---------------------------------------------------------------------------------

def _load_pdf(path: Path, data: bytes) -> LoadedDoc:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    sections, empty = [], []
    for number, page in enumerate(reader.pages, 1):
        text = (page.extract_text() or "").strip()
        if len(text) < 20:
            empty.append(number)
        else:
            sections.append(Section(f"page {number}", text))
    title = ""
    try:
        title = (reader.metadata.title or "") if reader.metadata else ""
    except Exception:
        pass
    pages = len(reader.pages)
    if pages and not sections:
        return LoadedDoc("pdf", title, status="needs_ocr",
                         detail=f"no text layer on any of its {pages} page(s): looks scanned; OCR is not available")
    detail = (f"page(s) {_ranges(empty)} have no text (scanned images?) and were not indexed" if empty else "")
    return LoadedDoc("pdf", title, sections, detail=detail)


def _ranges(numbers: list[int]) -> str:
    out, start = [], None
    for i, n in enumerate(numbers):
        start = n if start is None else start
        if i + 1 == len(numbers) or numbers[i + 1] != n + 1:
            out.append(str(start) if start == n else f"{start}-{n}")
            start = None
    return ", ".join(out)


# ---- Word ------------------------------------------------------------------------------------

def _load_docx(path: Path, data: bytes) -> LoadedDoc:
    import docx
    document = docx.Document(io.BytesIO(data))
    sections, heading, lines = [], "", []
    for paragraph in document.paragraphs:
        style = (paragraph.style.name or "") if paragraph.style is not None else ""
        if style.lower().startswith(("heading", "title")) and paragraph.text.strip():
            if any(l.strip() for l in lines):
                sections.append(Section(heading, "\n".join(lines)))
            heading, lines = paragraph.text.strip(), [paragraph.text]
        else:
            lines.append(paragraph.text)
    if any(l.strip() for l in lines):
        sections.append(Section(heading, "\n".join(lines)))
    for n, table in enumerate(document.tables, 1):
        rows = [" | ".join(cell.text.strip() for cell in row.cells) for row in table.rows]
        sections.append(Section(f"table {n}", "\n".join(rows)))
    title = document.core_properties.title or ""
    return LoadedDoc("docx", title, sections)


# ---- tables ----------------------------------------------------------------------------------

def _cell(value):
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == datetime.min.time() else value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def _value_type(value) -> str:
    if value is None:
        return "empty"
    if isinstance(value, bool):
        return "text"
    if isinstance(value, (int, float)):
        return "number"
    text = str(value)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}([ T].*)?|\d{1,2}[/.]\d{1,2}[/.]\d{2,4}", text):
        return "date"
    if re.fullmatch(r"-?[\d,]+(\.\d+)?", text):
        return "number"
    return "text"


_EXPECT = [
    (re.compile(r"(?i)\b(date|when|day|month|year|deadline|start|end|due)\b"), "date",
     {"date", "number"}),                 # years are numbers; still date-like
    (re.compile(r"(?i)\b(amount|count|total|number|qty|quantity|hours|cost|price|sum|budget|age)\b"), "number",
     {"number"}),
    (re.compile(r"(?i)\b(name|person|author|who|title|project|role|email|team)\b"), "text", {"text"}),
]


def column_types(columns: list[str], rows: list[list]) -> list[str]:
    out = []
    for i in range(len(columns)):
        kinds = [_value_type(r[i]) for r in rows if i < len(r) and r[i] is not None]
        out.append(max(set(kinds), key=kinds.count) if kinds else "empty")
    return out


def table_notes(columns: list[str], rows: list[list]) -> list[str]:
    """Things a person should know before trusting the table (e.g. a mislabelled column)."""
    notes = []
    seen = {}
    for i, name in enumerate(columns):
        values = [r[i] for r in rows if i < len(r)]
        filled = [v for v in values if v is not None]
        if not name or name.startswith("column_"):
            notes.append(f"column {i + 1} has no heading")
        if name in seen:
            notes.append(f"heading '{name}' is used twice (columns {seen[name] + 1} and {i + 1})")
        seen.setdefault(name, i)
        if values and len(filled) < 0.2 * len(values):
            notes.append(f"column '{name}' is mostly empty ({len(values) - len(filled)} of {len(values)} blank)")
        if not filled:
            continue
        kinds = [_value_type(v) for v in filled]
        for pattern, expected, accepted in _EXPECT:
            if pattern.search(name or ""):
                matching = sum(k in accepted for k in kinds)
                if matching < 0.5 * len(kinds):
                    actual = max(set(kinds), key=kinds.count)
                    notes.append(f"column '{name}' is named like {expected} values but mostly holds {actual} "
                                 f"values (e.g. {filled[0]!r}): it may be mislabelled")
                break
    return notes


def make_table(name: str, raw_rows: list[list]) -> Table:
    rows = [[_cell(v) for v in r] for r in raw_rows]
    blank = 0
    while rows and all(v is None for v in rows[0]):
        rows.pop(0)
        blank += 1
    if not rows:
        return Table(name, [], [], blank)
    header, body = rows[0], []
    width = max(len(r) for r in rows)
    columns = []
    for i in range(width):
        value = header[i] if i < len(header) else None
        columns.append(str(value) if value is not None else f"column_{i + 1}")
    for r in rows[1:]:
        if all(v is None for v in r):
            blank += 1
            continue
        body.append((list(r) + [None] * width)[:width])
    body = body[:MAX_TABLE_ROWS]
    return Table(name, columns, body, blank, table_notes(columns, body))


def table_sections(table: Table) -> list[Section]:
    """Rows as text, so ordinary search finds them too ("Ana | Beacon | 2024")."""
    sections = []
    for start in range(0, len(table.rows), ROWS_PER_PASSAGE):
        chunk = table.rows[start:start + ROWS_PER_PASSAGE]
        lines = ["; ".join(f"{c}: {v}" for c, v in zip(table.columns, row) if v is not None) for row in chunk]
        location = f"{table.name} rows {start + 2}-{start + 1 + len(chunk)}"     # +2: row 1 is the heading
        sections.append(Section(location, f"Table {table.name} ({', '.join(table.columns)})\n" + "\n".join(lines)))
    return sections


def _load_csv(path: Path, data: bytes) -> LoadedDoc:
    text, note = _decode(data)
    # The separator is the one the heading line uses most (",", ";" in many European
    # spreadsheets, tab, "|"). csv.Sniffer guesses wrong on short files with blank lines.
    header = next((line for line in text.splitlines() if line.strip()), "")
    delimiter = max(",;\t|", key=header.count) if any(d in header for d in ",;\t|") else ","
    table = make_table(path.name, list(csv.reader(io.StringIO(text), delimiter=delimiter)))
    return LoadedDoc("csv", path.stem, table_sections(table), [table], detail=note)


def _load_xlsx(path: Path, data: bytes) -> LoadedDoc:
    import openpyxl
    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    tables, sections = [], []
    for sheet in book.worksheets:
        table = make_table(sheet.title, [list(r) for r in sheet.iter_rows(values_only=True)])
        if table.columns:
            tables.append(table)
            sections += table_sections(table)
    book.close()
    return LoadedDoc("xlsx", path.stem, sections, tables)


_LOADERS = {"text": _load_text, "markdown": _load_markdown, "pdf": _load_pdf, "docx": _load_docx,
            "csv": _load_csv, "xlsx": _load_xlsx}
