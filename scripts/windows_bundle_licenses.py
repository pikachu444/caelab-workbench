"""Collect notices from the installed distributions and check the final onedir payload."""

from __future__ import annotations

import hashlib
from importlib import metadata
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1]
# Unmodified https://github.com/qt/qtbase/tree/v6.9.1/LICENSES texts.
GNU_TEXTS = {
    "GPL-3.0-only.txt": "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903",
    "LGPL-3.0-only.txt": "da7eabb7bafdf7d3ae5e9f223aa5bdc1eece45ac569dc21b3b037520b4464768",
}
GMSH_VERSION = "4.15.2"
GMSH_SOURCE = f"https://gmsh.info/src/gmsh-{GMSH_VERSION}-source.tgz"
GMSH_SOURCE_SHA256 = "be3f66f225d27ba9fa014f07e83169285da8a051b0e8ab7103d88066b39bdd3e"
# LICENSE.txt in the source archive above, normalizing CRLF in the Windows wheel.
GMSH_LICENSE_SHA256 = "32085d8c954e2e22dc667c089f360049e8f1af955f946fb0a18f29d70390276a"


def _owned_file(name: str, suffix: str) -> Path:
    dist = metadata.distribution(name)
    matches = [Path(dist.locate_file(item)) for item in dist.files or ()
               if item.as_posix().endswith(suffix)]
    if len(matches) != 1 or not matches[0].is_file():
        raise ValueError(f"Expected one installed {name} file ending in {suffix}")
    return matches[0]


def _notices(with_prep: bool) -> dict[str, bytes]:
    qt = metadata.version("PySide6")
    files = {name: (SOURCE / name).read_bytes() for name in ("LICENSE", "NOTICE")}
    for name in GNU_TEXTS:
        files[f"licenses/{name}"] = (SOURCE / "scripts/windows_licenses" / name).read_bytes()
    files["licenses/VTK/LICENSE"] = _owned_file("vtk", ".dist-info/licenses/LICENSE").read_bytes()
    guide = f"""# Third-party notices

Qt / PySide6 / Shiboken {qt} are shared libraries. See licenses/LGPL-3.0-only.txt
and licenses/GPL-3.0-only.txt. With both programs closed, back up the application
directory and replace the DLLs and bindings under PySide6 and shiboken6 next to
this file with ABI-compatible builds of your choice. Restart to load them.
Upstream sources (select the matching version):
https://download.qt.io/archive/qt/{'.'.join(qt.split('.')[:2])}/{qt}/single/
https://code.qt.io/cgit/pyside/pyside-setup.git/?h=v{qt}

VTK {metadata.version("vtk")}: see licenses/VTK/LICENSE for copyright and terms.
"""
    if with_prep:
        if metadata.version("gmsh") != GMSH_VERSION:
            raise ValueError("Review the Gmsh source archive and checksum for this wheel version")
        for name in ("LICENSE", "NOTICE"):
            files[f"licenses/Prep/{name}"] = _owned_file("caelab-prep", f".dist-info/licenses/{name}").read_bytes()
        files["licenses/Gmsh/LICENSE.txt"] = _owned_file("gmsh", "share/doc/gmsh/LICENSE.txt").read_bytes()
        guide += f"""
CAELab Prep: see licenses/Prep/LICENSE and licenses/Prep/NOTICE.
Gmsh {GMSH_VERSION}: GPL version 2 or later with an exception. See
licenses/Gmsh/LICENSE.txt and licenses/GPL-3.0-only.txt for the terms.
Matching upstream source archive: {GMSH_SOURCE}
SHA-256: {GMSH_SOURCE_SHA256}
"""
    files["THIRD_PARTY.md"] = guide.encode("utf-8")
    return files


def collect_notices(directory: Path, with_prep: bool) -> list[tuple[str, str]]:
    """Give PyInstaller exact inputs, without fetching anything at build time."""
    result = []
    for name, data in _notices(with_prep).items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        result.append((str(path), Path(name).parent.as_posix()))
    return result


def verify_notices(bundle: Path, *, compare_installed: bool = False) -> None:
    """The archiver can run without build dependencies. CI also checks wheel bytes."""
    internal = bundle / "_internal"
    files = [path for path in bundle.rglob("*") if path.is_file()]
    if any("virtualkeyboard" in path.relative_to(bundle).as_posix().casefold() for path in files):
        raise ValueError("Qt Virtual Keyboard must not be redistributed in this bundle")
    for dll in ("Qt6Core.dll", "Qt6Gui.dll", "Qt6Widgets.dll"):
        if not (internal / "PySide6" / dll).is_file():
            raise ValueError(f"Missing replaceable PySide6/{dll}")
    for name, digest in GNU_TEXTS.items():
        if hashlib.sha256((internal / "licenses" / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"Incorrect license text: {name}")
    guide = (internal / "THIRD_PARTY.md").read_text(encoding="utf-8")
    if "Qt / PySide6" not in guide or "licenses/VTK/LICENSE" not in guide:
        raise ValueError("Missing library notices")
    vtk = (internal / "licenses/VTK/LICENSE").read_bytes()
    if b"Copyright" not in vtk or b"Redistribution" not in vtk or b"SUCH DAMAGE." not in vtk.upper():
        raise ValueError("Missing VTK copyright or license terms")
    prep = (bundle / "CAELabPrep.exe").is_file()
    for name, location in [("Workbench", internal), ("Prep", internal / "licenses/Prep")]:
        if name == "Prep" and not prep:
            continue
        if (location / "LICENSE").read_text(encoding="utf-8") != (SOURCE / "LICENSE").read_text(encoding="utf-8") or (
                f"CAELab {name}" not in (location / "NOTICE").read_text(encoding="utf-8")):
            raise ValueError(f"Incorrect CAELab {name} license or notice")
    gmsh = [p for p in files if p.name.casefold().startswith("gmsh-") and p.suffix.casefold() == ".dll"]
    if prep or gmsh:
        terms = (internal / "licenses/Gmsh/LICENSE.txt").read_bytes().replace(b"\r\n", b"\n")
        if not gmsh or hashlib.sha256(terms).hexdigest() != GMSH_LICENSE_SHA256:
            raise ValueError("Missing Gmsh DLL or incorrect Gmsh license")
        if GMSH_SOURCE not in guide or GMSH_SOURCE_SHA256 not in guide:
            raise ValueError("Missing Gmsh source location or checksum")
    if compare_installed:
        for name, data in _notices(prep).items():
            if (internal / name).read_bytes() != data:
                raise ValueError(f"Bundled notice differs from build inputs: {name}")
        if gmsh:
            source = _owned_file("gmsh", "/gmsh-4.15.dll")
            def sha256(path):
                with path.open("rb") as stream:
                    return hashlib.file_digest(stream, "sha256").digest()

            expected = sha256(source)
            if any(sha256(path) != expected for path in gmsh):
                raise ValueError("Bundled Gmsh DLL differs from the installed wheel")
