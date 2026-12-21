"""Exclude the unused Qt Virtual Keyboard before PyInstaller follows its DLLs."""

from pathlib import PurePosixPath

from PyInstaller.utils.hooks.qt import add_qt6_dependencies


def _relative_source(src: str) -> str:
    parts = PurePosixPath(src.replace("\\", "/")).parts
    lowered = [part.casefold() for part in parts]
    if "pyside6" in lowered:
        idx = len(lowered) - 1 - lowered[::-1].index("pyside6")
        return "/".join(parts[idx + 1:])
    return parts[-1] if parts else ""


def _is_virtual_keyboard(entry: tuple[str, str]) -> bool:
    src, dst = entry
    dst_norm = dst.replace("\\", "/")
    return "virtualkeyboard" in f"{_relative_source(src)}/{dst_norm}".casefold()


hiddenimports, binaries, datas = add_qt6_dependencies(__file__)
hiddenimports = [name for name in hiddenimports if "virtualkeyboard" not in name.casefold()]
binaries = [entry for entry in binaries if not _is_virtual_keyboard(entry)]
datas = [entry for entry in datas if not _is_virtual_keyboard(entry)]
