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


def _write_zip_from_bundle(bundle: Path, archive: Path, *, drop: set[str] | None = None,
                           overrides: dict[str, bytes] | None = None) -> None:
    import zipfile

    drop = drop or set()
    overrides = overrides or {}
    with zipfile.ZipFile(archive, "w") as zf:
        for item in sorted(bundle.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(bundle).as_posix()
            if rel in drop:
                continue
            zf.writestr(f"CAELabWorkbench/{rel}", overrides.get(rel, item.read_bytes()))
        for rel, data in overrides.items():
            if rel not in drop and not (bundle / rel).is_file():
                zf.writestr(f"CAELabWorkbench/{rel}", data)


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
    # Tampering body text while keeping all 6 required tokens must still fail.
    offer.write_text(original + "\nAdditional restriction: no redistribution.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="differs from the expected text"):
        notices.verify_notices(bundle)


def test_virtual_keyboard_directory_is_forbidden(unified):
    bundle, _ = unified
    (bundle / "_internal/PySide6/qml/QtQuick/VirtualKeyboard").mkdir(parents=True)
    with pytest.raises(ValueError, match="Virtual Keyboard"):
        notices.verify_notices(bundle)


def test_verify_archive_notices_stages_offer_and_rejects_gaps(unified, tmp_path):
    bundle, _ = unified
    archive = tmp_path / "CAELab_v1.0_Portable.zip"
    _write_zip_from_bundle(bundle, archive)
    offer_out = tmp_path / "release/GMSH_SOURCE_OFFER.txt"
    summary = tmp_path / "step_summary.md"
    data = notices.verify_archive_notices(archive, offer_out=offer_out, summary_path=summary)
    assert offer_out.read_bytes() == data
    summary_text = summary.read_text(encoding="utf-8")
    assert "Third-Party License & Gmsh Source Offer Check" in summary_text
    assert "\n```\n" in summary_text
    assert "GPL-3.0" in data.decode("utf-8")

    # Virtual Keyboard entry inside archive fails closed.
    bad_vk = tmp_path / "bad_vk.zip"
    _write_zip_from_bundle(bundle, bad_vk, overrides={"_internal/PySide6/Qt6VirtualKeyboard.dll": b"MZ"})
    with pytest.raises(ValueError, match="Virtual Keyboard"):
        notices.verify_archive_notices(bad_vk)

    # Missing SOURCE_OFFER.txt fails closed.
    missing_offer = tmp_path / "missing_offer.zip"
    _write_zip_from_bundle(bundle, missing_offer, drop={f"_internal/{notices.GMSH_SOURCE_OFFER_PATH}"})
    with pytest.raises(ValueError, match="SOURCE_OFFER.txt"):
        notices.verify_archive_notices(missing_offer)


@pytest.mark.parametrize("rel,override,pattern", [
    ("_internal/licenses/GPL-3.0-only.txt", b"", "Incorrect license text: GPL-3.0-only.txt"),
    ("_internal/licenses/LGPL-3.0-only.txt", b"empty", "Incorrect license text: LGPL-3.0-only.txt"),
    ("_internal/licenses/Gmsh/LICENSE.txt", b"", "incorrect Gmsh license"),
    ("_internal/licenses/VTK/LICENSE", b"", "VTK copyright"),
    ("_internal/LICENSE", b"", "CAELab Workbench license"),
    ("_internal/NOTICE", b"wrong", "CAELab Workbench license or notice"),
    ("_internal/licenses/Prep/LICENSE", b"", "CAELab Prep license"),
    ("_internal/licenses/Prep/NOTICE", b"wrong", "CAELab Prep license or notice"),
    ("_internal/THIRD_PARTY.md", f"{notices.GMSH_SOURCE_OFFER_PATH} GPL-3.0".encode("utf-8"), "Missing library notices"),
    ("_internal/THIRD_PARTY.md", f"Qt / PySide6 licenses/VTK/LICENSE {notices.GMSH_SOURCE_OFFER_PATH} GPL-3.0".encode("utf-8"), "Gmsh source location"),
    (f"_internal/{notices.GMSH_SOURCE_OFFER_PATH}", (notices.gmsh_source_offer() + "tampered\n").encode("utf-8"), "differs from the expected text"),
])
def test_verify_archive_notices_rejects_empty_or_tampered_content(unified, tmp_path, rel, override, pattern):
    bundle, _ = unified
    archive = tmp_path / "tampered.zip"
    _write_zip_from_bundle(bundle, archive, overrides={rel: override})
    with pytest.raises(ValueError, match=pattern):
        notices.verify_archive_notices(archive)


@pytest.mark.parametrize("drop_rel,pattern", [
    ("_internal/PySide6/Qt6Core.dll", "Qt6Core.dll"),
    ("_internal/PySide6/Qt6Gui.dll", "Qt6Gui.dll"),
    ("_internal/PySide6/Qt6Widgets.dll", "Qt6Widgets.dll"),
    ("_internal/gmsh-4.15.dll", "Missing Gmsh DLL"),
    ("CAELabPrep.exe", "CAELabPrep.exe"),
])
def test_verify_archive_notices_rejects_missing_binaries(unified, tmp_path, drop_rel, pattern):
    bundle, _ = unified
    archive = tmp_path / "missing_bin.zip"
    _write_zip_from_bundle(bundle, archive, drop={drop_rel})
    with pytest.raises(ValueError, match=pattern):
        notices.verify_archive_notices(archive)


def test_qtgui_hook_filters_all_virtual_keyboard_binaries_and_datas(monkeypatch):
    import importlib.util
    import sys
    import types

    fake_qt = types.ModuleType("PyInstaller.utils.hooks.qt")
    fake_qt.add_qt6_dependencies = lambda _file: (
        ["PySide6.QtGui", "PySide6.QtVirtualKeyboard"],
        [
            ("C:/users/virtualkeyboard/venv/Lib/site-packages/PySide6/plugins/platforms/qwindows.dll", "PySide6/plugins/platforms"),
            ("C:/Qt/PySide6/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll", "PySide6/plugins/platforminputcontexts"),
            ("C:/Qt/PySide6/Qt6VirtualKeyboard.dll", "PySide6"),
            ("C:/Qt/PySide6/qml/QtQuick/VirtualKeyboard/Core/virtualkeyboardplugin.dll", "PySide6/qml/QtQuick/VirtualKeyboard/Core"),
        ],
        [
            ("C:/users/virtualkeyboard/venv/Lib/site-packages/PySide6/translations/qt_ko.qm", "PySide6/translations"),
            ("C:/Qt/PySide6/qml/QtQuick/VirtualKeyboard/qmldir", "PySide6/qml/QtQuick/VirtualKeyboard"),
            ("C:/Qt/PySide6/metatypes/qt6virtualkeyboard_metatypes.json", "PySide6/metatypes"),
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
    assert mod.hiddenimports == ["PySide6.QtGui"]
    assert mod.binaries == [
        ("C:/users/virtualkeyboard/venv/Lib/site-packages/PySide6/plugins/platforms/qwindows.dll", "PySide6/plugins/platforms")
    ]
    assert mod.datas == [
        ("C:/users/virtualkeyboard/venv/Lib/site-packages/PySide6/translations/qt_ko.qm", "PySide6/translations")
    ]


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
