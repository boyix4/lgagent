"""Checked file access rooted in one caller-selected directory."""

from contextlib import contextmanager
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
from threading import Lock, RLock
from typing import Annotated, BinaryIO, Iterator, TextIO
from weakref import WeakValueDictionary

from pydantic import Field


MAX_TEXT_BYTES = 65536
REPARSE_POINT = 0x400  # Windows FILE_ATTRIBUTE_REPARSE_POINT
WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
}
Offset = Annotated[int, Field(ge=0)]
Limit = Annotated[int, Field(ge=1, le=1000)]
_FILE_LOCKS: WeakValueDictionary = WeakValueDictionary()
_LOCKS_LOCK = Lock()


def _file_lock(path: Path):
    """Share locks across Workspace instances without retaining unused paths."""
    with _LOCKS_LOCK:
        lock = _FILE_LOCKS.get(path)
        if lock is None:
            lock = RLock()
            _FILE_LOCKS[path] = lock
        return lock


def _version(info: os.stat_result) -> str:
    """A metadata stamp, not a content hash or an atomic compare-and-swap."""
    # Windows stat/fstat can disagree on ctime; POSIX ctime also detects metadata changes.
    change_time = info.st_ctime_ns if os.name != "nt" else 0
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{change_time}"


def _read_line(source: TextIO) -> str:
    # readline's bound is in characters; enforce the UTF-8 byte limit separately.
    line = source.readline(MAX_TEXT_BYTES + 1)
    if "\0" in line:
        raise WorkspaceError("unsupported_file_type", "File contains binary data")
    if len(line.encode("utf-8")) > MAX_TEXT_BYTES:
        raise WorkspaceError("content_too_large", "One line exceeds the text read limit")
    return line


class WorkspaceError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Workspace:
    def __init__(self, root: str | Path, *, max_file_bytes: int = 1024 * 1024) -> None:
        if not isinstance(root, (str, Path)) or not str(root).strip():
            raise ValueError("workspace must be a non-empty directory path")
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("workspace must be an existing directory")
        if type(max_file_bytes) is not int or max_file_bytes <= 0:
            raise ValueError("max_file_bytes must be a positive integer")
        self.max_file_bytes = max_file_bytes

    def resolve(self, path: str | Path, *, allow_absolute: bool = False) -> Path:
        """Check every existing component, including links, before returning a path."""
        if not isinstance(path, (str, Path)) or not str(path).strip():
            raise WorkspaceError("invalid_path", "A non-empty relative path is required")
        value = str(path)
        if "\0" in value:
            raise WorkspaceError("invalid_path", "NUL is not allowed in a path")
        requested = Path(value)
        if requested.is_absolute() and allow_absolute:
            try:
                requested = requested.relative_to(self.root)
            except ValueError:
                raise WorkspaceError("outside_workspace", "Path is outside workspace") from None
        elif requested.is_absolute() or requested.drive or requested.root:
            raise WorkspaceError("invalid_path", "Tool paths must be workspace-relative")

        target = self.root
        for part in (".", *requested.parts):
            if part == "..":
                target = target.parent
            elif part != ".":
                device = part.split(".", 1)[0].upper()
                if os.name == "nt" and (
                    ":" in part or part.endswith((" ", "."))
                    or device in WINDOWS_DEVICES
                ):
                    raise WorkspaceError("invalid_path", "Windows device and special paths are not allowed")
                target /= part
            if not target.is_relative_to(self.root):
                raise WorkspaceError("outside_workspace", "Path is outside workspace")
            try:
                info = target.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & REPARSE_POINT:
                raise WorkspaceError("unsupported_path", "Symbolic links and reparse points are not supported")
        if target.resolve() != target:
            raise WorkspaceError("path_changed", "Path changed while being checked")
        return target

    @contextmanager
    def _open_file(self, path: str | Path, *, binary: bool) -> Iterator[BinaryIO | TextIO]:
        with _file_lock(self.resolve(path)):
            target = self.resolve(path)
            before = target.lstat()
            if not stat.S_ISREG(before.st_mode):
                raise WorkspaceError("invalid_file", "A regular file is required")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            mode = "rb" if binary else "r"
            options = {} if binary else {"encoding": "utf-8", "newline": ""}
            with os.fdopen(os.open(target, flags), mode, **options) as source:
                if self.resolve(path) != target or not os.path.samestat(before, os.fstat(source.fileno())):
                    raise WorkspaceError("path_changed", "File changed while being opened")
                try:
                    yield source
                    if _version(before) != _version(os.fstat(source.fileno())):
                        raise WorkspaceError("file_changed", "File changed while being read; read it again")
                    self._check_version(self.resolve(path), _version(before))
                except UnicodeError as error:
                    raise WorkspaceError("unsupported_file_type", "File is not UTF-8 text") from error

    def open_text(self, path: str | Path):
        return self._open_file(path, binary=False)

    def read_bytes(self, path: str, *, limit: int) -> bytes:
        """Read a checked regular file without exceeding the caller's transfer budget."""
        with self._open_file(path, binary=True) as source:
            data = source.read(limit + 1)
        if len(data) > limit:
            raise WorkspaceError("content_too_large", "Input exceeds the file transfer limit")
        return data

    def list_directory(self, path: str = ".", offset: Offset = 0, limit: Limit = 100) -> dict:
        """List one workspace directory by name. Use next_offset to continue without following links."""
        with _file_lock(self.resolve(path)):
            target = self.resolve(path)
            paths = sorted(target.iterdir(), key=lambda item: item.name)
            entries = []
            for item in paths[offset:offset + limit]:
                info = item.lstat()
                linked = stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & REPARSE_POINT
                kind = "link" if linked else "directory" if stat.S_ISDIR(info.st_mode) else "file"
                entries.append({"path": item.relative_to(self.root).as_posix(), "type": kind})
            has_more = offset + len(entries) < len(paths)
            return {
                "entries": entries, "has_more": has_more,
                "next_offset": offset + len(entries) if has_more else None,
            }

    def read_file(
        self, path: str, offset: Offset = 0, limit: Limit = 200,
        *, expected_version: str | None = None,
    ) -> dict:
        """Read UTF-8 lines. Reuse version as expected_version for later pages and edits."""
        lines = []
        size = 0
        has_more = False
        with self.open_text(path) as source:
            version = _version(os.fstat(source.fileno()))
            if expected_version is not None and version != expected_version:
                raise WorkspaceError("file_changed", "File changed; read it again before continuing")

            # Skipped lines follow the same text and line-size rules as returned lines.
            for _ in range(offset):
                if not _read_line(source):
                    break

            for _ in range(limit):
                line = _read_line(source)
                if not line:
                    break
                line_size = len(line.encode("utf-8"))
                if size + line_size > MAX_TEXT_BYTES:
                    has_more = True
                    break
                lines.append(line)
                size += line_size
            else:
                # Probe one character only when the page reached its line limit.
                has_more = bool(source.read(1))
        return {
            "path": str(path), "content": "".join(lines), "has_more": has_more,
            "next_offset": offset + len(lines) if has_more else None,
            "version": version,
        }

    def file_version(self, path: str | Path) -> str | None:
        target = self.resolve(path)
        try:
            info = target.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & REPARSE_POINT:
            raise WorkspaceError("invalid_file", "A regular file is required")
        return _version(info)

    def _check_version(self, target: Path, expected_version: str | None) -> None:
        if expected_version is None:
            raise WorkspaceError("file_not_read", "Read the file and pass its version as expected_version")
        if self.file_version(target.relative_to(self.root)) != expected_version:
            raise WorkspaceError("file_changed", "File changed; read it again before modifying it")

    def _write(
        self, path: str, data: bytes, overwrite: bool, expected_version: str | None,
    ) -> dict:
        target = self.resolve(path)
        if len(data) > self.max_file_bytes:
            raise WorkspaceError("content_too_large", "Content exceeds the file write limit")
        replace_existing = overwrite and target.exists()
        if overwrite and (replace_existing or expected_version is not None):
            self._check_version(target, expected_version)
        for parent in reversed(target.parents):
            if parent.is_relative_to(self.root):
                self.resolve(parent.relative_to(self.root)).mkdir(exist_ok=True)
        target = self.resolve(path)
        if not replace_existing:
            try:
                with target.open("xb") as destination:
                    destination.write(data)
            except FileExistsError as error:
                raise WorkspaceError("file_exists", "File exists; set overwrite=true to replace it") from error
        else:
            temporary = None
            try:
                with NamedTemporaryFile(dir=target.parent, delete=False) as destination:
                    temporary = Path(destination.name)
                    destination.write(data)
                self.resolve(temporary.relative_to(self.root))
                self.resolve(path)
                self._check_version(target, expected_version)
                os.replace(temporary, target)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return {"path": target.relative_to(self.root).as_posix(), "bytes_written": len(data),
                "version": _version(target.stat())}

    def write_file(
        self, path: str, content: str, overwrite: bool = False,
        *, expected_version: str | None = None,
    ) -> dict:
        """Write bounded UTF-8 text. Existing files require overwrite=true and expected_version from read_file."""
        with _file_lock(self.resolve(path)):
            return self._write(path, content.encode("utf-8"), overwrite, expected_version)

    def write_artifact(self, path: str, data: bytes, *, expected_version: str | None) -> dict:
        """Import a remote artifact, preserving files changed since dispatch."""
        with _file_lock(self.resolve(path)):
            return self._write(path, data, expected_version is not None, expected_version)

    def edit_file(
        self, path: str, old_text: Annotated[str, Field(min_length=1)], new_text: str,
        *, expected_version: str,
    ) -> dict:
        """Replace one exact unique match. Pass expected_version from read_file; reread on file_changed."""
        with _file_lock(self.resolve(path)):
            self._check_version(self.resolve(path), expected_version)
            with self.open_text(path) as source:
                if os.fstat(source.fileno()).st_size > self.max_file_bytes:
                    raise WorkspaceError("content_too_large", "File exceeds the edit limit")
                content = source.read(self.max_file_bytes + 1)
                if len(content.encode("utf-8")) > self.max_file_bytes:
                    raise WorkspaceError("content_too_large", "File exceeds the edit limit")
            if "\0" in content:
                raise WorkspaceError("unsupported_file_type", "File contains binary data")
            start = content.find(old_text)
            if not old_text or start < 0 or content.find(old_text, start + 1) >= 0:
                raise WorkspaceError("edit_not_unique", "old_text must occur exactly once")
            updated = content[:start] + new_text + content[start + len(old_text):]
            return self._write(path, updated.encode("utf-8"), True, expected_version)
