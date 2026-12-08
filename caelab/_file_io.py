"""Filesystem paths and atomic writes for persisted Workbench artifacts."""

import base64
import os
import tempfile
import time
from pathlib import Path


def io_path(path: str | Path, *, recursive: bool = False) -> Path:
    """Use the Win32 extended namespace for deep paths or recursive I/O."""
    path = Path(path)
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    if not recursive and len(absolute.encode("utf-16-le", "surrogatepass")) < 480:
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def resolve_path(path: Path) -> Path:
    """Resolve a filesystem path while keeping ordinary paths in saved records."""
    resolved = io_path(path).resolve()
    if os.name == "nt" and not str(path).startswith("\\\\?\\"):
        name = str(resolved)
        if name.startswith("\\\\?\\UNC\\"):
            return Path("\\\\" + name[8:])
        if name.startswith("\\\\?\\"):
            return Path(name[4:])
    return resolved


def compact_hex(value: str) -> str:
    """Encode all digest or UUID bits in a case-insensitive filename component."""
    return base64.b32encode(bytes.fromhex(value)).decode("ascii").rstrip("=").lower()


def atomic_write_bytes(target: Path, data: bytes, *, replace_timeout: float = 0) -> None:
    target = io_path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            "wb", dir=target.parent, prefix=".", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        deadline = time.monotonic() + replace_timeout
        while True:
            try:
                os.replace(temporary, target)
                break
            except PermissionError:
                # Readers and virus scanners can briefly deny replacement on Windows.
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.01)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
