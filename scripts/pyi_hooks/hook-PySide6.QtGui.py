"""Exclude the unused Qt Virtual Keyboard before PyInstaller follows its DLLs."""

from pathlib import Path

from PyInstaller.utils.hooks.qt import add_qt6_dependencies


hiddenimports, binaries, datas = add_qt6_dependencies(__file__)
binaries = [(src, dst) for src, dst in binaries
            if Path(src).name.casefold() != "qtvirtualkeyboardplugin.dll"]
