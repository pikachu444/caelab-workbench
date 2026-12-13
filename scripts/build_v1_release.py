"""Orchestrate Stage 2 unified Windows v1.0 release packaging (Portable ZIP + Setup EXE)."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

if __package__:
    from . import archive_windows_bundle as archive
    from . import build_windows_bundle as builder
    from . import build_windows_installer as installer
else:
    import archive_windows_bundle as archive
    import build_windows_bundle as builder
    import build_windows_installer as installer

PORTABLE_FILENAME = "CAELab_v1.0_Portable.zip"
SETUP_FILENAME = "CAELab_v1.0_Setup.exe"
PREP_CHECKS = ("prep_executable", "install_registry", "v3_kernel_dll", "openmp_dll", "gmsh_dll")


def _write_sha256(target: Path) -> Path:
    digest = hashlib.sha256()
    with target.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    checksum = digest.hexdigest()
    sha_file = target.with_name(f"{target.name}.sha256")
    sha_file.write_text(f"{checksum}  {target.name}\n", encoding="ascii")
    return sha_file


def _find_iscc(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit if explicit.is_file() else None
    found = shutil.which("ISCC.exe")
    if found:
        return Path(found)
    for base in (Path(r"C:\Program Files (x86)\Inno Setup 6"), Path(r"C:\Program Files\Inno Setup 6")):
        cand = base / "ISCC.exe"
        if cand.is_file():
            return cand
    return None


def build_v1_release(
    *,
    output: Path,
    base_revision: str,
    source_revision: str,
    compiler: Path | None = None,
    require_prep: bool = True,
    require_installer: bool = False,
) -> dict:
    output = Path(output).expanduser().resolve()
    if output.is_relative_to(builder.SOURCE) or output.exists():
        raise ValueError("--output must be a new directory outside source.")

    candidate_dir = output / "candidate"
    archive_dir = output / "archive"
    installer_dir = output / "installer"
    dist_dir = output / "release"
    output.mkdir(parents=True, exist_ok=False)

    exit_code = builder.main(
        [
            "--output",
            str(candidate_dir),
            "--base-revision",
            base_revision,
            "--source-revision",
            source_revision,
        ]
    )
    if exit_code != 0:
        raise RuntimeError(f"build_windows_bundle failed with exit code {exit_code}")

    manifest_path = candidate_dir / "build-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    app_version = (manifest.get("project") or {}).get("version")
    if not isinstance(app_version, str) or not app_version.startswith("1.0."):
        raise RuntimeError(f"Expected CAELab v1.0.x project version in manifest, got {app_version!r}")
    prep_checks = manifest.get("unified_prep_checks")
    if require_prep and (not isinstance(prep_checks, dict) or
                         any(prep_checks.get(name) is not True for name in PREP_CHECKS) or
                         not all(prep_checks.values())):
        raise RuntimeError(f"Unified Prep packaging checks failed: {prep_checks!r}")

    verified_zip = archive.archive_candidate(manifest_path, archive_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)
    portable_out = dist_dir / PORTABLE_FILENAME
    shutil.copy2(verified_zip, portable_out)
    portable_sha = _write_sha256(portable_out)

    result: dict = {
        "app_version": app_version,
        "manifest": str(manifest_path),
        "portable_zip": str(portable_out),
        "portable_sha256_file": str(portable_sha),
        "unified_prep_checks": prep_checks,
        "setup_exe": None,
        "setup_sha256_file": None,
    }

    iscc = _find_iscc(compiler)
    if iscc is None:
        if require_installer:
            raise RuntimeError("Inno Setup 6 compiler (ISCC.exe) not found for --require-installer.")
        installer.build_installer(manifest_path, installer_dir, prepare_only=True)
        result["installer_prepared_dir"] = str(installer_dir)
    else:
        installer.build_installer(manifest_path, installer_dir, compiler=iscc, prepare_only=False)
        compiled = installer_dir / installer.INSTALLER
        setup_out = dist_dir / SETUP_FILENAME
        shutil.copy2(compiled, setup_out)
        setup_sha = _write_sha256(setup_out)
        result["setup_exe"] = str(setup_out)
        result["setup_sha256_file"] = str(setup_sha)

    setup_iss = installer_dir / "setup.iss"
    iss_text = setup_iss.read_text(encoding="utf-8-sig")
    if f"AppVersion={app_version}" not in iss_text:
        raise RuntimeError(f"setup.iss does not declare expected AppVersion={app_version}")

    # The local return value locates private build records. Only portable names,
    # digests and validated scalar values belong in the downloadable directory.
    public = {
        "schema_version": 1,
        "app_version": app_version,
        "source_revision": manifest["source_revision"],
        "base_revision": manifest["base_revision"],
        "original_build_manifest_sha256": archive._sha(manifest_path),
        "portable_zip": portable_out.name,
        "portable_sha256_file": portable_sha.name,
        "portable_sha256": portable_sha.read_text(encoding="ascii").split()[0],
        "unified_prep_checks": {name: prep_checks.get(name) is True for name in PREP_CHECKS}
        if isinstance(prep_checks, dict) else None,
        "setup_exe": None,
        "setup_sha256_file": None,
        "setup_sha256": None,
    }
    if iscc is not None:
        public.update(setup_exe=setup_out.name, setup_sha256_file=setup_sha.name,
                      setup_sha256=setup_sha.read_text(encoding="ascii").split()[0])
    (dist_dir / "release-summary.json").write_text(json.dumps(public, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--base-revision", required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--compiler", type=Path, default=None)
    parser.add_argument("--no-require-prep", action="store_true")
    parser.add_argument("--require-installer", action="store_true")
    args = parser.parse_args(argv)
    try:
        res = build_v1_release(
            output=args.output,
            base_revision=args.base_revision,
            source_revision=args.source_revision,
            compiler=args.compiler,
            require_prep=not args.no_require_prep,
            require_installer=args.require_installer,
        )
    except Exception as exc:
        print(f"Release build failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
