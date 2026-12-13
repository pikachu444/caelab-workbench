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
    assert "Qt / PySide6 / Shiboken 6.12.1" in guide and "VTK 9.7.2" in guide
    assert (bundle / "_internal/licenses/Prep/NOTICE").read_bytes() == b"CAELab Prep\nCopyright"


@pytest.mark.parametrize("relative", [
    "LICENSE", "NOTICE", "licenses/Prep/LICENSE", "licenses/Prep/NOTICE", "licenses/VTK/LICENSE",
    "licenses/Gmsh/LICENSE.txt", "licenses/GPL-3.0-only.txt", "licenses/LGPL-3.0-only.txt",
    "PySide6/Qt6Gui.dll", "THIRD_PARTY.md", "gmsh-4.15.dll",
])
def test_extracted_payload_must_be_complete(unified, relative):
    bundle, _ = unified
    (bundle / "_internal" / relative).unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        notices.verify_notices(bundle)


@pytest.mark.parametrize("relative", [
    "licenses/VTK/LICENSE", "licenses/Gmsh/LICENSE.txt", "licenses/Prep/NOTICE",
    "licenses/GPL-3.0-only.txt", "licenses/LGPL-3.0-only.txt", "gmsh-4.15.dll", "THIRD_PARTY.md",
])
def test_extracted_notices_and_gmsh_must_match_build_inputs(unified, relative):
    bundle, _ = unified
    path = bundle / "_internal" / relative
    path.write_bytes(path.read_bytes() + b"changed")
    with pytest.raises(ValueError):
        notices.verify_notices(bundle, compare_installed=True)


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
