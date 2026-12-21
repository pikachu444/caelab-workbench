"""Test the notice collector and extracted payload checks without native dependencies."""

import hashlib
from pathlib import Path, PurePosixPath
import shutil
from types import SimpleNamespace

import pytest

from scripts import windows_bundle_licenses as notices


def add_notices(bundle, monkeypatch, *, prep=False):
    """Simulate installed wheel records. Do not require a local Prep checkout."""
    wheel = bundle.parent / "wheel-fixtures"
    records = {
        "vtk": {"vtk-9.dist-info/licenses/LICENSE": b"Copyright VTK. Redistribution. SUCH DAMAGE."},
        "caelab-prep": {
            "caelab_prep-1.dist-info/licenses/LICENSE": (notices.SOURCE / "LICENSE").read_bytes(),
            "caelab_prep-1.dist-info/licenses/NOTICE": b"CAELab Prep\nCopyright",
        },
        "gmsh": {"share/doc/gmsh/LICENSE.txt": b"fixture exception and terms", "lib/gmsh-4.15.dll": b"MZ"},
    }
    for files in records.values():
        for relative, data in files.items():
            path = wheel / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    versions = {"PySide6": "6.12.1", "vtk": "9.7.2", "gmsh": "4.15.2"}
    monkeypatch.setattr(notices, "metadata", SimpleNamespace(
        version=versions.__getitem__,
        distribution=lambda name: SimpleNamespace(
            files=[PurePosixPath(item) for item in records[name]], locate_file=wheel.joinpath),
    ))
    monkeypatch.setattr(notices, "GMSH_LICENSE_SHA256", hashlib.sha256(b"fixture exception and terms").hexdigest())
    internal = bundle / "_internal"
    for relative in ("PySide6/Qt6Core.dll", "PySide6/Qt6Gui.dll", "PySide6/Qt6Widgets.dll"):
        dll = internal / relative
        dll.parent.mkdir(exist_ok=True, parents=True)
        if not dll.exists():
            dll.write_bytes(b"MZ")
    for src, dest in notices.collect_notices(wheel / "staged", prep):
        (internal / dest).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, internal / dest / Path(src).name)
    return versions


@pytest.fixture
def unified(tmp_path, monkeypatch):
    bundle = tmp_path / "한글 경로" / "CAELabWorkbench"
    versions = add_notices(bundle, monkeypatch, prep=True)
    (bundle / "CAELabPrep.exe").write_bytes(b"MZ")
    (bundle / "_internal/gmsh-4.15.dll").write_bytes(b"MZ")
    return bundle, versions


def test_unified_keeps_notices_and_version_specific_source(unified):
    bundle, _ = unified
    notices.verify_notices(bundle, compare_installed=True)
    guide = (bundle / "_internal/THIRD_PARTY.md").read_text(encoding="utf-8")
    assert "https://gmsh.info/src/gmsh-4.15.2-source.tgz" in guide
    assert "be3f66f225d27ba9fa014f07e83169285da8a051b0e8ab7103d88066b39bdd3e" in guide
    assert "GPL-3.0" in guide and notices.GMSH_SOURCE_OFFER_PATH in guide
    assert "Qt / PySide6 / Shiboken 6.12.1" in guide and "VTK 9.7.2" in guide
    assert (bundle / "_internal/licenses/Prep/NOTICE").read_bytes() == b"CAELab Prep\nCopyright"
    offer = (bundle / "_internal" / notices.GMSH_SOURCE_OFFER_PATH).read_text(encoding="utf-8")
    assert "4.15.2" in offer
    assert "GPL-3.0" in offer
    assert "Apache License, Version 2.0" in offer
    assert "three years" in offer
    assert notices.GMSH_SOURCE in offer and notices.GMSH_SOURCE_SHA256 in offer


@pytest.mark.parametrize("relative", [
    "LICENSE", "NOTICE", "licenses/Prep/LICENSE", "licenses/Prep/NOTICE", "licenses/VTK/LICENSE",
    "licenses/Gmsh/LICENSE.txt", "licenses/Gmsh/SOURCE_OFFER.txt", "licenses/GPL-3.0-only.txt",
    "licenses/LGPL-3.0-only.txt", "PySide6/Qt6Gui.dll", "THIRD_PARTY.md", "gmsh-4.15.dll",
])
def test_extracted_payload_must_be_complete(unified, relative):
    bundle, _ = unified
    (bundle / "_internal" / relative).unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        notices.verify_notices(bundle)


@pytest.mark.parametrize("relative", [
    "licenses/VTK/LICENSE", "licenses/Gmsh/LICENSE.txt", "licenses/Gmsh/SOURCE_OFFER.txt",
    "licenses/Prep/NOTICE", "licenses/GPL-3.0-only.txt", "licenses/LGPL-3.0-only.txt",
    "gmsh-4.15.dll", "THIRD_PARTY.md",
])
def test_extracted_notices_and_gmsh_must_match_build_inputs(unified, relative):
    bundle, _ = unified
    path = bundle / "_internal" / relative
    path.write_bytes(path.read_bytes() + b"changed")
    with pytest.raises(ValueError):
        notices.verify_notices(bundle, compare_installed=True)


def test_source_offer_must_state_gplv3_terms_and_duration(unified):
    bundle, _ = unified
    offer = bundle / "_internal" / notices.GMSH_SOURCE_OFFER_PATH
    original = offer.read_text(encoding="utf-8")
    offer.write_text(original.replace("three years", "one week"), encoding="utf-8")
    with pytest.raises(ValueError, match="three years"):
        notices.verify_notices(bundle)
    offer.write_text(original.replace("GPL-3.0", "MIT"), encoding="utf-8")
    with pytest.raises(ValueError, match="GPL-3.0"):
        notices.verify_notices(bundle)


def test_verify_archive_notices_stages_offer_and_rejects_gaps(unified, tmp_path):
    import zipfile

    bundle, _ = unified
    archive = tmp_path / "CAELab_v1.0_Portable.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for item in sorted(bundle.rglob("*")):
            if item.is_file():
                zf.write(item, f"CAELabWorkbench/{item.relative_to(bundle).as_posix()}")
    offer_out = tmp_path / "release/GMSH_SOURCE_OFFER.txt"
    summary = tmp_path / "step_summary.md"
    data = notices.verify_archive_notices(archive, offer_out=offer_out, summary_path=summary)
    assert offer_out.read_bytes() == data
    assert "Third-Party License & Gmsh Source Offer Check" in summary.read_text(encoding="utf-8")
    assert "GPL-3.0" in data.decode("utf-8")

    bad_vk = tmp_path / "bad_vk.zip"
    with zipfile.ZipFile(bad_vk, "w") as zf:
        for item in sorted(bundle.rglob("*")):
            if item.is_file():
                zf.write(item, f"CAELabWorkbench/{item.relative_to(bundle).as_posix()}")
        zf.writestr("CAELabWorkbench/_internal/PySide6/Qt6VirtualKeyboard.dll", b"MZ")
    with pytest.raises(ValueError, match="Virtual Keyboard"):
        notices.verify_archive_notices(bad_vk)

    missing_offer = tmp_path / "missing_offer.zip"
    with zipfile.ZipFile(missing_offer, "w") as zf:
        for item in sorted(bundle.rglob("*")):
            rel = item.relative_to(bundle).as_posix()
            if item.is_file() and rel != f"_internal/{notices.GMSH_SOURCE_OFFER_PATH}":
                zf.write(item, f"CAELabWorkbench/{rel}")
    with pytest.raises(ValueError, match="SOURCE_OFFER.txt"):
        notices.verify_archive_notices(missing_offer)


def test_qtgui_hook_filters_all_virtual_keyboard_binaries_and_datas(monkeypatch):
    import importlib.util
    import sys
    import types

    fake_qt = types.ModuleType("PyInstaller.utils.hooks.qt")
    fake_qt.add_qt6_dependencies = lambda _file: (
        [],
        [
            ("C:/Qt/plugins/platforms/qwindows.dll", "PySide6/plugins/platforms"),
            ("C:/Qt/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll", "PySide6/plugins/platforminputcontexts"),
            ("C:/Qt/bin/Qt6VirtualKeyboard.dll", "PySide6"),
            ("C:/Qt/qml/QtQuick/VirtualKeyboard/Core/virtualkeyboardplugin.dll", "PySide6/qml/QtQuick/VirtualKeyboard/Core"),
        ],
        [
            ("C:/Qt/translations/qt_ko.qm", "PySide6/translations"),
            ("C:/Qt/qml/QtQuick/VirtualKeyboard/qmldir", "PySide6/qml/QtQuick/VirtualKeyboard"),
            ("C:/Qt/metatypes/qt6virtualkeyboard_metatypes.json", "PySide6/metatypes"),
        ],
    )
    fake_pkg = types.ModuleType("PyInstaller")
    fake_utils = types.ModuleType("PyInstaller.utils")
    fake_hooks = types.ModuleType("PyInstaller.utils.hooks")
    monkeypatch.setitem(sys.modules, "PyInstaller", fake_pkg)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils", fake_utils)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks", fake_hooks)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks.qt", fake_qt)

    hook_path = notices.SOURCE / "scripts/pyi_hooks/hook-PySide6.QtGui.py"
    spec = importlib.util.spec_from_file_location("test_hook_qtgui", hook_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.binaries == [("C:/Qt/plugins/platforms/qwindows.dll", "PySide6/plugins/platforms")]
    assert mod.datas == [("C:/Qt/translations/qt_ko.qm", "PySide6/translations")]


def test_do_not_silently_offer_the_wrong_source(unified):
    bundle, versions = unified
    versions["gmsh"] = "4.15.3"
    with pytest.raises(ValueError, match="Gmsh source"):
        notices.collect_notices(bundle.parent / "other", True)
    guide = bundle / "_internal/THIRD_PARTY.md"
    guide.write_bytes(guide.read_bytes().replace(b"4.15.2", b"4.15.3"))
    with pytest.raises(ValueError, match="Gmsh source"):
        notices.verify_notices(bundle)


@pytest.mark.parametrize("name", ["QtVirtualKeyboardPlugin.DLL", "Qt6VirtualKeyboard.dll"])
def test_both_plugin_and_dependency_are_forbidden(unified, name):
    bundle, _ = unified
    (bundle / "_internal/PySide6" / name).write_bytes(b"MZ")
    with pytest.raises(ValueError, match="Virtual Keyboard"):
        notices.verify_notices(bundle)
