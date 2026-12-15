"""Uploads that survive a flaky connection, and are checked before they land.

The protocol (any HTTP client can do it):
  1. POST   /api/v2/uploads  {"workspace", "folder", "filename", "size", "sha256"?}
            -> {"id", "received": 0, ...}       (destination and type checked here)
  2. PUT    /api/v2/uploads/{id}   header Upload-Offset: <bytes already sent>, body: the next piece
            (each piece at most max_request_bytes). A wrong offset gets 409 with the right one.
  3. Connection dropped? GET /api/v2/uploads/{id} says how much arrived ("received"):
            continue from there. Nothing is sent twice, nothing is lost.
  4. When the last byte arrives, an "upload.check" job checks the file in the
     background (the user keeps working) and, if it is safe, moves it into the
     workspace folder. The feed and GET /uploads/{id} show the outcome.

"Checked for safety" means (see inspect_file):
  - the destination is inside the access boundary (M3), checked at the start AND
    again before storing (the user may have narrowed the boundary meanwhile);
  - the file name is plain: no folders, no hidden files, no Windows device names;
  - only known document/image types are accepted, and the CONTENT must match the
    name: a ".pdf" must really be a PDF, a ".txt" must really be UTF-8 text;
  - programs (Windows .exe/.dll, Linux, macOS) are refused whatever their name;
  - zip-based documents (.docx, .xlsx, .pptx) must look like real Office files
    and must not unpack to something enormous (a "zip bomb");
  - if the client sent a sha256, the content must match it (no corruption in transit).
An existing file is never overwritten: "report.pdf" becomes "report (2).pdf".
Unfinished uploads are removed after a day (retention).
"""
from __future__ import annotations

import codecs
import hashlib
import os
import re
import shutil
import threading
import uuid
import zipfile
from pathlib import Path

from sqlalchemy.orm import Session

from assistant.boundary import Boundary, OutsideBoundaryError
from assistant.domain import utc_now
from assistant.hooks import Change, enqueue_hook_jobs
from assistant.jobs import JobStateError, after_commit
from assistant.models import UploadRow
from assistant.observability import obs
from assistant.repository import DataError, NotFoundError

TEXT_TYPES = {".txt", ".md", ".csv", ".json", ".ics"}
SIGNATURES = {
    ".pdf": [b"%PDF-"],
    ".png": [b"\x89PNG\r\n\x1a\n"],
    ".jpg": [b"\xff\xd8\xff"], ".jpeg": [b"\xff\xd8\xff"],
    ".gif": [b"GIF87a", b"GIF89a"],
    ".docx": [b"PK\x03\x04"], ".xlsx": [b"PK\x03\x04"], ".pptx": [b"PK\x03\x04"],
}
OFFICE_TYPES = {".docx", ".xlsx", ".pptx"}
ALLOWED_TYPES = TEXT_TYPES | set(SIGNATURES)
PROGRAM_SIGNATURES = [b"MZ", b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe"]
WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)(\..*)?$", re.IGNORECASE)
BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MAX_UNZIPPED_RATIO = 100            # a document never unpacks to 100x its size; a zip bomb does

_store_lock = threading.Lock()      # choosing a free name + moving the file is one step


class OffsetMismatch(DataError):
    """The client's idea of how much arrived is wrong; `offset` is the truth."""

    def __init__(self, offset: int):
        super().__init__(f"this piece must start at byte {offset}")
        self.offset = offset


def safe_filename(name: str) -> str:
    """Check a file name sent by a client. Returns it, or raises DataError saying what is wrong."""
    name = (name or "").strip()
    if not name or name != os.path.basename(name.replace("\\", "/")) or BAD_CHARS.search(name):
        raise DataError("give a plain file name (no folders or special characters)")
    if name.startswith(".") or name.endswith((".", " ")) or WINDOWS_RESERVED.match(name):
        raise DataError("this file name is not allowed (hidden, or reserved by Windows)")
    if len(name) > 150:
        raise DataError("file name is too long (max 150 characters)")
    if Path(name).suffix.lower() not in ALLOWED_TYPES:
        raise DataError(f"files of this type are not accepted; allowed: {', '.join(sorted(ALLOWED_TYPES))}")
    return name


def inspect_file(path: Path, filename: str, max_bytes: int) -> str | None:
    """None if the file is what its name says and is safe; otherwise the reason, in plain words."""
    ext = Path(filename).suffix.lower()
    with path.open("rb") as f:
        head = f.read(8192)
    if any(head.startswith(sig) for sig in PROGRAM_SIGNATURES):
        return "this is a program (executable); programs are never accepted"
    if ext in TEXT_TYPES:
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            with path.open("rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    if b"\x00" in block:
                        return f"the name says {ext} (text) but the content is binary"
                    decoder.decode(block)
                decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return f"the name says {ext} but the content is not UTF-8 text"
        return None
    if not any(head.startswith(sig) for sig in SIGNATURES[ext]):
        return f"the name says {ext} but the content is something else"
    if ext in OFFICE_TYPES:
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                unpacked = sum(info.file_size for info in z.infolist())
        except zipfile.BadZipFile:
            return f"the name says {ext} but the file is damaged or not a real document"
        if "[Content_Types].xml" not in names:
            return f"the name says {ext} but it is not an Office document"
        if unpacked > max(path.stat().st_size, 1) * MAX_UNZIPPED_RATIO or unpacked > max_bytes * 10:
            return "the document unpacks to a suspiciously large size (possible zip bomb)"
    return None


def upload_dict(row: UploadRow) -> dict:
    return {"id": row.id, "workspace": row.workspace, "folder": row.folder, "filename": row.filename,
            "size": row.size, "received": row.received, "status": row.status, "detail": row.detail,
            "stored_path": row.stored_path, "job_id": row.job_id, "created_at": row.created_at,
            "updated_at": row.updated_at}


class UploadService:
    def __init__(self, app):
        self.app = app

    @property
    def settings(self):
        return self.app.settings

    def _boundary(self) -> Boundary:
        return Boundary(self.settings.workspaces, self.settings.include_hidden_files)

    def _part(self, upload_id: str) -> Path:
        return self.settings.uploads_dir / f"{upload_id}.part"

    def _publish(self, session: Session, row: UploadRow) -> None:
        data = {"id": row.id, "filename": row.filename, "received": row.received, "size": row.size,
                "status": row.status, "detail": row.detail}
        after_commit(session, lambda: self.app.feed.publish("uploads", data))

    @staticmethod
    def _get(session: Session, upload_id: str) -> UploadRow:
        row = session.get(UploadRow, upload_id)
        if row is None:
            raise NotFoundError(f"no upload {upload_id}")
        return row

    # ---- the client's side -------------------------------------------------

    def start(self, workspace: str, folder: str, filename: str, size: int, sha256: str | None = None) -> dict:
        filename = safe_filename(filename)
        if size <= 0:
            raise DataError("size must be at least 1 byte")
        if size > self.settings.max_upload_bytes:
            raise DataError(f"file is larger than the upload limit ({self.settings.max_upload_bytes} bytes)")
        if sha256 is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
            raise DataError("sha256 must be 64 hexadecimal characters")
        if not self._boundary().resolve(workspace, folder).is_dir():
            raise OutsideBoundaryError()
        now = utc_now()
        row = UploadRow(id=uuid.uuid4().hex, workspace=workspace, folder=folder, filename=filename, size=size,
                        sha256=sha256.lower() if sha256 else None, received=0, status="receiving", detail="",
                        created_at=now, updated_at=now)
        with Session(self.app.engine) as session, session.begin():
            session.add(row)
            self._publish(session, row)
            result = upload_dict(row)
        obs.record("upload.start", details={"upload_id": result["id"], "size": size, "type": Path(filename).suffix})
        return result

    def status(self, upload_id: str) -> dict:
        with Session(self.app.engine) as session:
            return upload_dict(self._get(session, upload_id))

    def receive(self, upload_id: str, offset: int, data: bytes) -> dict:
        """Store one piece. The database row is locked meanwhile (BEGIN IMMEDIATE), so pieces never mix."""
        if not data:
            raise DataError("the piece is empty")
        with Session(self.app.engine) as session, session.begin():
            row = self._get(session, upload_id)
            if row.status != "receiving":
                raise JobStateError(f"upload is {row.status}; it does not accept more data")
            if offset != row.received:
                raise OffsetMismatch(row.received)
            if row.received + len(data) > row.size:
                raise DataError(f"that is more than the {row.size} bytes announced")
            part = self._part(upload_id)
            part.parent.mkdir(parents=True, exist_ok=True)
            with part.open("r+b" if part.exists() else "wb") as f:
                f.seek(offset)               # write where the database says we are (a crash may have left extra bytes)
                f.write(data)
                f.truncate()
                f.flush()
                os.fsync(f.fileno())
            row.received += len(data)
            row.updated_at = utc_now()
            if row.received == row.size:
                row.status, row.detail = "checking", "all data received; checking the file"
                row.job_id = self.app.queue.enqueue(session, "upload.check", {"upload_id": upload_id}).id
            self._publish(session, row)
            return upload_dict(row)

    def abort(self, upload_id: str) -> dict:
        with Session(self.app.engine) as session, session.begin():
            row = self._get(session, upload_id)
            if row.status != "receiving":
                raise JobStateError(f"upload is {row.status}; only unfinished uploads can be aborted")
            row.status, row.detail, row.updated_at = "aborted", "stopped by the user", utc_now()
            self._part(upload_id).unlink(missing_ok=True)
            self._publish(session, row)
            return upload_dict(row)

    # ---- the background check (job "upload.check") --------------------------

    def check_and_store(self, job) -> dict:
        upload_id = job.payload["upload_id"]
        with Session(self.app.engine) as session:
            row = self._get(session, upload_id)
            info, expected = upload_dict(row), row.sha256
        if info["status"] != "checking":
            return {"status": info["status"], "why": "nothing to do"}
        part = self._part(upload_id)
        if not part.exists() or part.stat().st_size != info["size"]:
            return self._finish(upload_id, "rejected", "the received data is incomplete; please upload again")
        job.progress(0, 3, "checking content")
        problem = None
        if expected and _sha256(part) != expected:
            problem = "the content does not match the checksum you sent (damaged on the way?)"
        problem = problem or inspect_file(part, info["filename"], self.settings.max_upload_bytes)
        if problem:
            part.unlink(missing_ok=True)
            return self._finish(upload_id, "rejected", problem)
        job.progress(1, 3, "storing")
        try:
            boundary = self._boundary()
            folder = boundary.resolve(info["workspace"], info["folder"])
            if not folder.is_dir():
                raise OutsideBoundaryError()
        except OutsideBoundaryError:
            part.unlink(missing_ok=True)
            return self._finish(upload_id, "rejected", "the destination folder is no longer available")
        with _store_lock:
            target = _free_name(folder, info["filename"])
            temp = folder / f".{target.name}.{uuid.uuid4().hex[:8]}.tmp"
            shutil.copyfile(part, temp)                 # the part file may be on another drive
            os.replace(temp, target)                    # appears all at once, never half-written
        part.unlink(missing_ok=True)
        relative = boundary.relative(info["workspace"], target)
        return self._finish(upload_id, "stored", "stored safely", relative)

    def _finish(self, upload_id: str, status: str, detail: str, stored_path: str | None = None) -> dict:
        with Session(self.app.engine) as session, session.begin():
            row = self._get(session, upload_id)
            row.status, row.detail, row.stored_path, row.updated_at = status, detail, stored_path, utc_now()
            self._publish(session, row)
            if status == "stored":
                enqueue_hook_jobs(self.app.queue, session, [Change("upload.stored", upload_dict(row) | {
                    "created_at": row.created_at.isoformat(), "updated_at": row.updated_at.isoformat()})])
            result = upload_dict(row)
        obs.record(f"upload.{status}", status="ok" if status == "stored" else "error",
                   details={"upload_id": upload_id, "detail": detail})
        return {k: v for k, v in result.items() if k in ("id", "status", "detail", "stored_path")}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _free_name(folder: Path, filename: str) -> Path:
    target = folder / filename
    stem, suffix = Path(filename).stem, Path(filename).suffix
    n = 2
    while target.exists():
        target = folder / f"{stem} ({n}){suffix}"
        n += 1
    return target
