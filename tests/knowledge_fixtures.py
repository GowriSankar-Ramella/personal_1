"""Hannah's research folder (M6 scenario), made up for tests. Built fresh in each test.

    <root>/hannah/
        accountant/tax-2025.txt              OUTSIDE the workspace: must never be reachable
        research/                            the workspace "research"
            papers/heat-islands-v1.md        two versions of the same paper ...
            papers/heat-islands-v2.pdf       ... with different numbers (a text PDF, made by hand)
            people/collaborations.docx       who worked with whom on which project, and when
            notes/meeting-2024-03.md         says Ravi joined Beacon in FEBRUARY (docx says January)
            drafts/draft-intro.txt           a draft she keeps renaming
            data/hours.xlsx                  blank rows + a column called "Date" that holds names
            scans/chapter-3-scan.pdf         a scanned chapter: a page with no text at all
            misc/lentil-soup.txt             a stray file that isn't hers
"""
import io
import json
from pathlib import Path

PAPER_V1 = [
    "Urban Heat Islands in Lisbon",
    "Hannah Weber and Ana Costa",
    "Abstract",
    "We studied how dense districts trap heat during summer nights in Lisbon.",
    "The study measured surface temperatures at 120 sites across Lisbon between June and August 2022.",
    "Average night-time temperatures in dense districts were 2.1 degrees higher than in parks.",
    "Tree cover was the strongest single predictor of cooler nights in every district we sampled.",
    "Methods",
    "Sensors were mounted on lamp posts at a height of three metres and logged every ten minutes.",
    "Each site was visited twice to check calibration against a reference thermometer.",
    "Results",
    "Districts with less than ten percent tree cover stayed warm long after sunset.",
    "Green roofs reduced the local surface temperature on the hottest days of the season.",
    "Conclusion",
    "Planting trees in the densest streets is the cheapest way to cool the city at night.",
]
PAPER_V2 = [line.replace("120 sites", "132 sites").replace("2.1 degrees", "2.4 degrees") for line in PAPER_V1]

MEETING = """# Beacon kick-off meeting, March 2024

Ravi Menon joined Project Beacon in February 2024 as the data engineer.
The team agreed to publish the sensor dataset by the end of the year.
Ana Costa will lead the analysis of the winter measurements.
"""

DRAFT = """Introduction draft

Cities are getting hotter, and the poorest neighbourhoods feel it first.
This chapter introduces the idea of heat islands and why tree cover matters.
"""

STRAY = """Grandma's lentil soup

Fry one onion, add red lentils, cumin and water, and simmer for twenty minutes.
"""

ACCOUNTANT = "Hannah Weber tax return 2025: refund of 1,240 EUR. Bank account ending 4471.\n"


def make_pdf(pages: list[list[str]]) -> bytes:
    """A minimal PDF with one line of text per entry (an empty page list = no text layer)."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids = []
    kids_placeholder = add(b"")                            # Pages object, filled in later
    for lines in pages:
        stream = b"BT /F1 11 Tf 50 780 Td 14 TL\n" + b"".join(
            b"(" + line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("latin-1") + b") Tj T*\n"
            for line in lines) + b"ET"
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_ids.append(add(b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 595 842] "
                            b"/Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>"
                            % (kids_placeholder, font, content)))
    objects[kids_placeholder - 1] = (b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % p for p in page_ids)
                                     + b"] /Count %d >>" % len(page_ids))
    catalog = add(b"<< /Type /Catalog /Pages %d 0 R >>" % kids_placeholder)
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % n + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, catalog, xref))
    return out.getvalue()


def make_docx(path: Path) -> None:
    import docx
    d = docx.Document()
    d.core_properties.title = "Collaborations"
    d.add_heading("Who worked with whom", level=1)
    d.add_paragraph("Hannah Weber and Ana Costa worked together on Project Atlas from March 2022 to June 2023.")
    d.add_paragraph("Ana Costa and Ravi Menon worked together on Project Beacon, which Ravi joined in January 2024.")
    d.add_paragraph("Project Atlas was led by Hannah Weber.")
    d.add_heading("Project list", level=2)
    table = d.add_table(rows=3, cols=3)
    for r, row in enumerate([("Project", "People", "Years"), ("Atlas", "Hannah Weber, Ana Costa", "2022-2023"),
                             ("Beacon", "Ana Costa, Ravi Menon", "2024-")]):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    d.save(path)


def make_xlsx(path: Path) -> None:
    import openpyxl
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Hours"
    sheet.append(["Date", "Project", "Hours"])          # "Date" actually holds people's names: mislabelled
    sheet.append(["Ana Costa", "Atlas", 12])
    sheet.append([None, None, None])                     # blank row
    sheet.append(["Hannah Weber", "Atlas", 20])
    sheet.append(["Ana Costa", "Beacon", 7.5])
    sheet.append([None, None, None])                     # blank row
    sheet.append(["Ravi Menon", "Beacon", 16])
    book.save(path)


def make_research_folder(root: Path) -> Path:
    """Returns the workspace folder (<root>/hannah/research)."""
    hannah = root / "hannah"
    research = hannah / "research"
    files = {
        "papers/heat-islands-v1.md": "# " + PAPER_V1[0] + "\n\n" + "\n\n".join(PAPER_V1[1:]) + "\n",
        "notes/meeting-2024-03.md": MEETING,
        "drafts/draft-intro.txt": DRAFT,
        "misc/lentil-soup.txt": STRAY,
    }
    for rel, text in files.items():
        path = research / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (research / "papers" / "heat-islands-v2.pdf").write_bytes(make_pdf([PAPER_V2[:8], PAPER_V2[8:]]))
    (research / "scans").mkdir()
    (research / "scans" / "chapter-3-scan.pdf").write_bytes(make_pdf([[]]))
    (research / "people").mkdir()
    make_docx(research / "people" / "collaborations.docx")
    (research / "data").mkdir()
    make_xlsx(research / "data" / "hours.xlsx")
    (hannah / "accountant").mkdir(parents=True)
    (hannah / "accountant" / "tax-2025.txt").write_text(ACCOUNTANT, encoding="utf-8")
    return research


QUESTIONS = [
    {"id": "who-atlas", "question": "Who worked with Ana Costa on Project Atlas?",
     "relevant": ["collaborations.docx"], "answerable": True},
    {"id": "sites", "question": "How many sites were measured in the heat island study?",
     "relevant": ["heat-islands"], "answerable": True},
    {"id": "trees", "question": "What was the strongest predictor of cooler nights?",
     "relevant": ["heat-islands"], "answerable": True},
    {"id": "beacon-join", "question": "When did Ravi Menon join Project Beacon?",
     "relevant": ["collaborations.docx", "meeting-2024-03"], "answerable": True},
    {"id": "hours", "question": "How many hours did Ravi Menon log on Beacon?",
     "relevant": ["hours.xlsx"], "answerable": True},
    {"id": "passport", "question": "What is the expiry date of my passport?",
     "relevant": [], "answerable": False},
    {"id": "volcano", "question": "Which volcano erupted in Iceland in 1783?",
     "relevant": [], "answerable": False},
]


def write_questions(path: Path) -> Path:
    path.write_text(json.dumps(QUESTIONS, indent=2), encoding="utf-8")
    return path
