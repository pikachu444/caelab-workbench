"""Collect notices from the installed distributions and check the final onedir payload."""

from __future__ import annotations

import argparse
import hashlib
from importlib import metadata
from pathlib import Path
import zipfile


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
GMSH_SOURCE_OFFER_PATH = "licenses/Gmsh/SOURCE_OFFER.txt"
WORKBENCH_REPO = "https://github.com/pikachu444/caelab-workbench"
PREP_REPO = "https://github.com/pikachu444/caelab-prep"


def gmsh_source_offer() -> str:
    """Return the written GPLv3 source offer for the Gmsh-combined Windows bundle."""
    return f"""Written Offer for Corresponding Source Code (Gmsh / Combined Work)

This Windows bundle distributes CAELab Workbench and CAELab Prep together with
Gmsh {GMSH_VERSION} (gmsh-4.15.dll).

Licensing of the combined distributable work:
- CAELab Workbench and CAELab Prep source code are independently licensed under
  the Apache License, Version 2.0 (see LICENSE and licenses/Prep/LICENSE).
- Gmsh {GMSH_VERSION} is licensed under the GNU General Public License,
  version 2 or later, with an exception (see licenses/Gmsh/LICENSE.txt).
- Because this bundle combines GPL-2.0-or-later Gmsh with Apache License,
  Version 2.0 code, the combined distributable work incorporating Gmsh is
  conveyed under the terms of the GNU General Public License, version 3
  (GPL-3.0; see licenses/GPL-3.0-only.txt) for the Gmsh-combined part.

Written offer (GPL-3.0 Section 6(b)):
For at least three years from the date you received this binary distribution,
and for as long as spare parts or customer support are offered for this version,
the distributors offer to provide any third party who possesses the object code
with a machine-readable copy of the Corresponding Source code (including Gmsh
{GMSH_VERSION} source code and the corresponding CAELab build and packaging
scripts) either:
1. On a durable physical medium customarily used for software interchange, for a
   charge no more than the reasonable cost of physically performing this
   conveyance of source; or
2. At no charge via network download from the locations below:
   - Gmsh {GMSH_VERSION} source archive: {GMSH_SOURCE}
     SHA-256: {GMSH_SOURCE_SHA256}
   - CAELab Workbench source: {WORKBENCH_REPO}
   - CAELab Prep source: {PREP_REPO}

To request source code under this written offer, open a request at:
{WORKBENCH_REPO}/issues
"""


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
        files[GMSH_SOURCE_OFFER_PATH] = gmsh_source_offer().encode("utf-8")
        guide += f"""
CAELab Prep: see licenses/Prep/LICENSE and licenses/Prep/NOTICE.
Gmsh {GMSH_VERSION}: GPL version 2 or later with an exception. See
licenses/Gmsh/LICENSE.txt and licenses/GPL-3.0-only.txt for the terms.
When combined with Apache License, Version 2.0 CAELab Workbench / Prep code,
the combined distributable work incorporating Gmsh is conveyed under GPL-3.0
terms for the Gmsh-combined part. See {GMSH_SOURCE_OFFER_PATH} for the written
source offer (valid for at least three years under GPL-3.0 Section 6(b)).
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


def _verify_payload_notices(
    all_entries: list[str],
    file_entries: set[str],
    read_bytes,
    *,
    require_prep: bool = False,
) -> tuple[list[str], bytes | None]:
    """Enforce identical third-party notice invariants for directories and ZIP archives."""
    if any("virtualkeyboard" in entry.casefold() for entry in all_entries):
        raise ValueError("Qt Virtual Keyboard must not be redistributed in this bundle")
    for dll in ("Qt6Core.dll", "Qt6Gui.dll", "Qt6Widgets.dll"):
        if f"_internal/PySide6/{dll}" not in file_entries:
            raise ValueError(f"Missing replaceable PySide6/{dll}")

    def _read_required(rel: str) -> bytes:
        if rel not in file_entries:
            raise ValueError(f"Missing required bundle notice artifact: {rel}")
        return read_bytes(rel)

    for name, digest in GNU_TEXTS.items():
        if hashlib.sha256(_read_required(f"_internal/licenses/{name}")).hexdigest() != digest:
            raise ValueError(f"Incorrect license text: {name}")
    guide = _read_required("_internal/THIRD_PARTY.md").decode("utf-8")
    if "Qt / PySide6" not in guide or "licenses/VTK/LICENSE" not in guide:
        raise ValueError("Missing library notices")
    vtk = _read_required("_internal/licenses/VTK/LICENSE")
    if b"Copyright" not in vtk or b"Redistribution" not in vtk or b"SUCH DAMAGE." not in vtk.upper():
        raise ValueError("Missing VTK copyright or license terms")
    prep = require_prep or ("CAELabPrep.exe" in file_entries)
    if require_prep and "CAELabPrep.exe" not in file_entries:
        raise ValueError("Missing CAELabPrep.exe in unified bundle")
    expected_license = (SOURCE / "LICENSE").read_text(encoding="utf-8").replace("\r\n", "\n")
    for name, prefix in [("Workbench", "_internal"), ("Prep", "_internal/licenses/Prep")]:
        if name == "Prep" and not prep:
            continue
        if (_read_required(f"{prefix}/LICENSE").decode("utf-8").replace("\r\n", "\n") != expected_license or
                f"CAELab {name}" not in _read_required(f"{prefix}/NOTICE").decode("utf-8")):
            raise ValueError(f"Incorrect CAELab {name} license or notice")
    gmsh = [
        entry for entry in file_entries
        if Path(entry).name.casefold().startswith("gmsh-") and Path(entry).suffix.casefold() == ".dll"
    ]
    offer_bytes: bytes | None = None
    if prep or gmsh:
        terms = _read_required("_internal/licenses/Gmsh/LICENSE.txt").replace(b"\r\n", b"\n")
        if not gmsh or hashlib.sha256(terms).hexdigest() != GMSH_LICENSE_SHA256:
            raise ValueError("Missing Gmsh DLL or incorrect Gmsh license")
        if GMSH_SOURCE not in guide or GMSH_SOURCE_SHA256 not in guide:
            raise ValueError("Missing Gmsh source location or checksum")
        if GMSH_SOURCE_OFFER_PATH not in guide or "GPL-3.0" not in guide:
            raise ValueError("Missing Gmsh GPL-3.0 combined-work notice or source offer reference")
        offer_bytes = _read_required(f"_internal/{GMSH_SOURCE_OFFER_PATH}")
        offer_text = offer_bytes.decode("utf-8")
        for required in (GMSH_VERSION, GMSH_SOURCE, GMSH_SOURCE_SHA256, "GPL-3.0",
                         "Apache License, Version 2.0", "three years"):
            if required not in offer_text:
                raise ValueError(f"Incomplete Gmsh written source offer: missing {required}")
        if offer_text.replace("\r\n", "\n") != gmsh_source_offer():
            raise ValueError("Gmsh written source offer differs from the expected text")
    return gmsh, offer_bytes


def verify_notices(bundle: Path, *, compare_installed: bool = False) -> None:
    """The archiver can run without build dependencies. CI also checks wheel bytes."""
    internal = bundle / "_internal"
    all_paths = list(bundle.rglob("*"))
    all_entries = [path.relative_to(bundle).as_posix() for path in all_paths]
    file_entries = {path.relative_to(bundle).as_posix() for path in all_paths if path.is_file()}
    gmsh, _ = _verify_payload_notices(
        all_entries,
        file_entries,
        lambda rel: (bundle / rel).read_bytes(),
    )
    prep = (bundle / "CAELabPrep.exe").is_file()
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
            if any(sha256(bundle / rel) != expected for rel in gmsh):
                raise ValueError("Bundled Gmsh DLL differs from the installed wheel")


def verify_archive_notices(
    archive_path: Path,
    *,
    offer_out: Path | None = None,
    summary_path: Path | None = None,
) -> bytes:
    """Verify the same third-party notice invariants directly inside a release ZIP."""
    bundle_prefix = "CAELabWorkbench/"
    with zipfile.ZipFile(archive_path) as zipped:
        infos = zipped.infolist()
        all_entries = [info.filename.replace("\\", "/") for info in infos]
        file_entries: set[str] = set()
        zip_map: dict[str, str] = {}
        for info in infos:
            norm = info.filename.replace("\\", "/")
            if not info.is_dir() and norm.startswith(bundle_prefix):
                rel = norm[len(bundle_prefix):]
                file_entries.add(rel)
                zip_map[rel] = info.filename
        _, offer_bytes = _verify_payload_notices(
            all_entries,
            file_entries,
            lambda rel: zipped.read(zip_map[rel]),
            require_prep=True,
        )
        assert offer_bytes is not None
        offer_text = offer_bytes.decode("utf-8")
    if offer_out is not None:
        offer_out.parent.mkdir(parents=True, exist_ok=True)
        offer_out.write_bytes(offer_bytes)
    if summary_path is not None:
        with summary_path.open("a", encoding="utf-8") as out:
            out.write("## Third-Party License & Gmsh Source Offer Check\n\n")
            out.write(f"Verified required license notices and excluded Qt Virtual Keyboard in `{archive_path.name}`.\n\n")
            out.write("```text\n" + offer_text.rstrip("\n") + "\n```\n")
    return offer_bytes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify bundled third-party licenses in a release ZIP.")
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--offer-out", type=Path, default=None)
    parser.add_argument("--summary", type=Path, default=None)
    args = parser.parse_args(argv)
    verify_archive_notices(args.archive, offer_out=args.offer_out, summary_path=args.summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
