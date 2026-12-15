"""The access boundary: the folders the user allows the assistant to touch.

THE rule for everything that reads or writes files (API now, indexing in M6,
assistants and plug-ins later):

  1. Callers never pass full paths. They pass a workspace NAME and a path
     RELATIVE to it, e.g. ("work", "drafts/report.md").
  2. Boundary.resolve() turns that into a real path, following symlinks and
     junctions, and refuses anything that ends up outside the workspace.
  3. Refusals all look the same ("path not available"), whether or not the
     thing exists, so the assistant cannot even learn what lies outside.
  4. Hidden names (starting with ".") are refused unless the user allows them.
  5. Listings simply leave out anything outside or hidden.
"""
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

_DRIVE = re.compile(r"^[A-Za-z]:")


class OutsideBoundaryError(Exception):
    """Deliberately vague: never says whether the path exists."""

    def __init__(self):
        super().__init__("path not available")


def is_within(path, folder) -> bool:
    """True if `path` is `folder` or inside it. Safe across drives and letter case."""
    p = os.path.normcase(os.path.abspath(path))
    f = os.path.normcase(os.path.abspath(folder))
    try:
        return os.path.commonpath([p, f]) == f     # "workspace-old" is NOT inside "workspace"
    except ValueError:                             # different drives on Windows
        return False


@dataclass(frozen=True)
class Entry:
    name: str
    path: str          # relative to the workspace, with "/" separators
    is_dir: bool
    size: int | None


class Boundary:
    def __init__(self, workspaces: dict[str, Path], include_hidden: bool = False):
        self.workspaces = workspaces
        self.include_hidden = include_hidden

    def names(self) -> list[str]:
        return sorted(self.workspaces)

    def root(self, workspace: str) -> Path:
        if workspace not in self.workspaces:
            raise OutsideBoundaryError()
        return Path(self.workspaces[workspace]).resolve()

    def resolve(self, workspace: str, relative: str = "") -> Path:
        """Workspace name + relative path -> real path inside the workspace (or refuse)."""
        root = self.root(workspace)
        text = (relative or "").replace("\\", "/")
        if text.startswith("/") or _DRIVE.match(text) or ":" in text or "\x00" in text:
            raise OutsideBoundaryError()           # absolute, other drive, or Windows stream names
        parts = PurePosixPath(text).parts if text else ()
        if ".." in parts:
            raise OutsideBoundaryError()
        if not self.include_hidden and any(p.startswith(".") for p in parts):
            raise OutsideBoundaryError()
        candidate = root.joinpath(*parts).resolve()     # follows symlinks/junctions
        if not is_within(candidate, root):
            raise OutsideBoundaryError()
        return candidate

    def relative(self, workspace: str, path: Path) -> str:
        return path.relative_to(self.root(workspace)).as_posix()

    def list(self, workspace: str, relative: str = "") -> list[Entry]:
        folder = self.resolve(workspace, relative)
        if not folder.is_dir():
            raise OutsideBoundaryError()
        root = self.root(workspace)
        entries = []
        for child in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
            if child.name.startswith(".") and not self.include_hidden:
                continue
            real = child.resolve()
            if not is_within(real, root):
                continue                             # a link pointing outside: not shown at all
            is_dir = real.is_dir()
            entries.append(Entry(child.name, child.relative_to(root).as_posix(), is_dir,
                                 None if is_dir else real.stat().st_size))
        return entries

    def contains(self, path) -> bool:
        """Is an already-known real path inside any workspace? (used by later milestones)"""
        real = Path(path).resolve()
        return any(is_within(real, self.root(name)) for name in self.workspaces)
