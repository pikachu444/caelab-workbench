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


def finish_install_probe(output: Path) -> None:
    """Keep a successful frozen diagnostic alive for the hosted installer's WMI check."""
    if (sys.platform != "win32" or not getattr(sys, "frozen", False)
            or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("CAELAB_CI_RUNNER") != "github-hosted"
            or os.environ.get("CAELAB_CI_PROBE_DIR") != str(output)):
        return
    import time

    runner = Path(os.environ["RUNNER_TEMP"])
    if (not runner.is_absolute() or not output.is_absolute() or output.resolve(strict=True) != output
            or output.parent.parent != runner.resolve(strict=True)
            or not output.parent.name.startswith("caelab-ci-") or output.name not in ("busy-wb", "busy-prep")):
        raise ValueError("Invalid hosted installer probe directory")
    release = output.with_suffix(".done")
    deadline = time.monotonic() + 180
    (output / "ready").touch(exist_ok=False)
    while not release.is_file():
        if time.monotonic() >= deadline:
            raise TimeoutError("Installer did not release the CI probe")
        time.sleep(0.2)


def _run_registry_check(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="CAELabWorkbench --caelab-registry-check", allow_abbrev=False)
    parser.add_argument("--output", required=True, type=Path, help="New absolute output directory")
    project = parser.add_mutually_exclusive_group()
    project.add_argument("--save-project", action="store_true", help="Create an isolated CI project")
    project.add_argument("--reopen-project", metavar="SHA256", help="Verify the previously saved CI project")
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
    exe_dir = Path(sys.executable).resolve().parent
    expected_registry = exe_dir / "caelab-install-registry.json"
    prep_names = ("CAELabPrep.exe",) if os.name == "nt" else ("CAELabPrep.exe", "CAELabPrep")
    sibling_prep = next((exe_dir / name for name in prep_names if (exe_dir / name).is_file()), None)
    adjacent_registry_matched = bool(
        reg_env
        and expected_registry.is_file()
        and Path(reg_env).is_file()
        and Path(reg_env).resolve() == expected_registry.resolve()
    )
    from caelab import connections

    statuses = {status.spec.id: status for status in connections.program_statuses()}
    prep_status = statuses.get("caelab_prep")
    prep_available = bool(prep_status and prep_status.available)
    prep_source = prep_status.source if prep_status else None
    prep_path = prep_status.path if prep_status else None
    resolved_prep = Path(prep_path).resolve() if prep_path else None
    matches_sibling = bool(
        sibling_prep is not None
        and resolved_prep is not None
        and resolved_prep == sibling_prep.resolve()
    )
    ok = bool(
        adjacent_registry_matched
        and prep_available
        and prep_source == "registry"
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
        "expected_adjacent_registry": str(expected_registry) if expected_registry.is_file() else None,
        "adjacent_registry_matched": adjacent_registry_matched,
        "caelab_prep_available": prep_available,
        "caelab_prep_source": prep_source,
        "caelab_prep_path": prep_path,
        "expected_sibling_prep": str(sibling_prep) if sibling_prep is not None else None,
        "matches_sibling": matches_sibling,
    }
    if ok and (args.save_project or args.reopen_project is not None):
        from apps.workbench_qt.bundle_diagnostics import check_project

        try:
            report["project"] = check_project(output.parent, args.reopen_project)
        except Exception as error:
            ok = False
            report.update(status="failed", project_error=str(error))
    (output / "registry-check.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if ok:
        finish_install_probe(output)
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
