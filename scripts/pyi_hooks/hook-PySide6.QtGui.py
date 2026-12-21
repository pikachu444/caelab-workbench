"""Exclude the unused Qt Virtual Keyboard before PyInstaller follows its DLLs."""

from PyInstaller.utils.hooks.qt import add_qt6_dependencies


def _is_virtual_keyboard(entry: tuple[str, str]) -> bool:
    src, dst = entry
    return "virtualkeyboard" in f"{src}/{dst}".replace("\\", "/").casefold()


hiddenimports, binaries, datas = add_qt6_dependencies(__file__)
binaries = [entry for entry in binaries if not _is_virtual_keyboard(entry)]
datas = [entry for entry in datas if not _is_virtual_keyboard(entry)]
