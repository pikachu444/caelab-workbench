"""Dispatch desktop tools and the Windows solver gate from one executable."""

from __future__ import annotations

from importlib import import_module
import argparse
import json
import os
from pathlib import Path
import sys


_MODULES = {
    "apps.workbench_qt": "apps.workbench_qt.__main__",
    "apps.workbench_qt.native_analysis": "apps.workbench_qt.native_analysis",
    "apps.workbench_qt.expert_window": "apps.workbench_qt.expert_window",
    "apps.workbench_qt.material_study": "apps.workbench_qt.material_study",
    "apps.workbench_qt.mdo_studio": "apps.workbench_qt.mdo_studio.__main__",
}


def _registry_candidates() -> tuple[Path, Path]:
    name = "caelab-install-registry.json"
    return Path(sys.executable).resolve().parent / name, Path(__file__).resolve().parents[2] / name


def default_install_registry_path() -> Path:
    executable, repository = _registry_candidates()
    return executable if getattr(sys, "frozen", False) else repository


def configure_install_registry() -> None:
    if not os.environ.get("CAELAB_INSTALL_REGISTRY"):
        for candidate in _registry_candidates():
            if candidate.is_file():
                os.environ["CAELAB_INSTALL_REGISTRY"] = str(candidate)
                break


def _run_registry_check(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="CAELabWorkbench --caelab-registry-check", allow_abbrev=False)
    parser.add_argument("--output", required=True, type=Path, help="New absolute output directory")
    args = parser.parse_args(argv)
    output = args.output
    try:
        if not output.is_absolute() or not output.parent.is_dir():
            raise ValueError("An absolute new directory with an existing parent is required.")
        output.mkdir(exist_ok=False)
    except (OSError, ValueError) as exc:
        print(f"Registry check output rejected: {exc}", file=sys.stderr)
        return 2

    reg_env = os.environ.get("CAELAB_INSTALL_REGISTRY")
    sibling_prep = Path(sys.executable).resolve().parent / ("CAELabPrep.exe" if os.name == "nt" else "CAELabPrep")
    from caelab import connections

    statuses = {status.spec.id: status for status in connections.program_statuses()}
    prep_status = statuses.get("caelab_prep")
    prep_available = bool(prep_status and prep_status.available)
    prep_path = prep_status.path if prep_status else None
    resolved_prep = Path(prep_path).resolve() if prep_path else None
    matches_sibling = (
        resolved_prep == sibling_prep.resolve()
        if sibling_prep.is_file() and resolved_prep is not None
        else True
    )
    ok = bool(
        reg_env
        and Path(reg_env).is_file()
        and prep_available
        and resolved_prep is not None
        and resolved_prep.is_file()
        and matches_sibling
    )
    report = {
        "schema_version": 1,
        "status": "passed" if ok else "failed",
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": sys.executable,
        "cwd": os.getcwd(),
        "install_registry_env": reg_env,
        "caelab_prep_available": prep_available,
        "caelab_prep_path": prep_path,
        "expected_sibling_prep": str(sibling_prep) if sibling_prep.is_file() else None,
        "matches_sibling": matches_sibling,
    }
    (output / "registry-check.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    configure_install_registry()
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--caelab-diagnostics":
        return import_module("apps.workbench_qt.bundle_diagnostics").main(args[1:])
    if args and args[0] == "--caelab-registry-check":
        return _run_registry_check(args[1:])
    if args and args[0] == "--caelab-solver-gate":
        return import_module("caelab.native.windows_gate").main(args[1:])

    module = "apps.workbench_qt.__main__"
    if args and args[0] == "--caelab-module":
        if len(args) < 2:
            print("CAELab: --caelab-module requires a desktop module name.", file=sys.stderr)
            return 2
        module = _MODULES.get(args[1])
        if module is None:
            print(f"CAELab: unsupported desktop module: {args[1]}", file=sys.stderr)
            return 2
        args = args[2:]
    return import_module(module).main(args)


if __name__ == "__main__":
    raise SystemExit(main())
