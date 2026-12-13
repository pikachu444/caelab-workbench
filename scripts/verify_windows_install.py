"""Exercise the real per-user installer only on a fresh, GitHub-hosted Windows runner.

A is a test-only repack of B, not a previous release. Nothing is uploaded.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from . import archive_windows_bundle as archive
from . import build_v1_release as release
from . import build_windows_bundle as builder
from . import build_windows_installer as installer
from .windows_bundle_licenses import verify_notices


REGISTRY = "caelab-install-registry.json"
FIXTURE = "CI-ONLY-installation-A.txt"
WORKSPACE = Path("CAELAB/Workbench/Workspace")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=archive._unique_object)


def _isolated_env():
    env = {k: v for k, v in os.environ.items() if k.upper() not in {
        "PYTHONPATH", "PYTHONHOME", "CAELAB_PREP", "CAELAB_INSTALL_REGISTRY",
        "CAELAB_UI_SETTINGS_PATH", "CAELAB_UI_LANGUAGE", "CAELAB_THEME_MODE",
        "CAELAB_EXPERT_SETTINGS_PATH", "CAELAB_MDO_SETTINGS_PATH", "CAELAB_CI_PROBE_DIR",
    }}
    env["PYTHONNOUSERSITE"] = "1"
    return env


def _frozen(exe, args, cwd, timeout, *, settings=None):
    env = _isolated_env()
    if settings is not None:
        env["CAELAB_UI_SETTINGS_PATH"] = str(settings)
    result = subprocess.run([exe, *args], cwd=cwd, env=env, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    _require(result.returncode == 0, f"{exe.name} {args}: {result.returncode} {result.stdout} {result.stderr}")
    return result.stdout


def verify_runtime(app_dir: Path, tag: str, temp_root: Path):
    """Portable and installed binaries run without checkout paths or site packages."""
    wb = app_dir / "CAELabWorkbench.exe"
    prep = app_dir / "CAELabPrep.exe"
    verify_notices(app_dir, compare_installed=True)
    unrelated = temp_root / ("unrelated_" + tag)
    unrelated.mkdir()
    for args in (["--help"], ["-m", "caelab_prep.adapters.gmsh_worker", "--help"]):
        _require("usage:" in _frozen(prep, args, unrelated, 60).lower(), f"{tag}: missing Prep worker help")
    msh = unrelated / "tri.msh"
    msh.write_text("$MeshFormat\n2.2 0 8\n$EndMeshFormat\n$Nodes\n3\n1 0 0 0\n2 1 0 0\n3 0 1 0\n"
                   "$EndNodes\n$Elements\n1\n1 2 2 1 1 1 2 3\n$EndElements\n", encoding="utf-8")
    result = _frozen(prep, ["-m", "caelab_prep.adapters.msh_worker", msh], unrelated, 60)
    _require(json.loads(result)["ok"] is True, "MSH worker failed")
    for name, exe, flag, filename, timeout in (
        ("prep", prep, "--caelab-prep-diagnostics", "prep-diagnostics.json", 120),
        ("reg", wb, "--caelab-registry-check", "registry-check.json", 60),
        ("wb", wb, "--caelab-diagnostics", "diagnostics.json", 180),
    ):
        output = temp_root / f"diag_{name}_{tag}"
        shim = app_dir / "opengl32.dll"
        mesa = app_dir / "_internal/PySide6/opengl32sw.dll"
        placed = name == "wb" and not shim.exists() and mesa.is_file()
        if placed:
            print(f"[{tag}] Using CI-only Mesa opengl32sw.dll for offscreen WGL rendering")
            shutil.copy2(mesa, shim)
        try:
            _frozen(exe, [flag, "--output", output], unrelated, timeout)
        finally:
            if placed:
                if shim.is_symlink() or archive._sha(shim) != archive._sha(mesa):
                    raise ValueError("CI-only Mesa copy changed during diagnostics")
                shim.unlink()
        report = _read(output / filename)
        _require(report["status"] == "passed", report)
        runtime = report if name == "reg" else report["runtime"]
        _require(runtime["frozen"] and Path(runtime["executable"]) == exe, "Unexpected diagnostic executable")
        if name == "reg":
            _require(report["matches_sibling"] and report["adjacent_registry_matched"], report)
        print(f"[{tag}] {name}: {json.dumps(report, ensure_ascii=True)}")


def _fixture_candidate(original: Path, portable: Path, destination: Path) -> Path:
    """Use the verified Portable files, adding exactly one documented, non-executable marker."""
    info = _read(original)
    bundle_id = archive._sha(original)
    public = _read(portable / archive.PUBLIC_MANIFEST)
    _require(public["original_build_manifest_sha256"] == bundle_id and
             public["inventory"] == info["inventory"], "Portable does not match the original candidate")
    payload = destination / "dist" / builder.APP_NAME
    payload.mkdir(parents=True)
    for name in archive._records(public["inventory"]):
        target = payload / name
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(portable / name, target)
    marker = payload / FIXTURE
    with marker.open("x", encoding="ascii") as stream:
        stream.write(f"CI only. Same application as B. Original build manifest SHA-256: {bundle_id}\n")
    record = builder._file_record(marker, payload)
    info["inventory"].append(record)
    info.update(bundle_root=str(payload), bundle_file_count=len(info["inventory"]),
                bundle_bytes=sum(item["bytes"] for item in info["inventory"]),
                ci_fixture={"original_build_manifest_sha256": bundle_id, "added": record})
    manifest = destination / "build-manifest.json"
    manifest.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"CI-only A marker {record['sha256']} derived from B {bundle_id}")
    return manifest


# WScript.Shell can lose characters outside the Windows ANSI code page inside
# COM, before PowerShell encodes stdout. Read Unicode Shell links and serialize
# an ASCII-only envelope so the console code page cannot lose them either.
_READ_SHORTCUTS = r"""
    $folder = (New-Object -ComObject Shell.Application).NameSpace($group)
    $link = $folder.ParseName('CAELab Workbench.lnk').GetLink
    $removal = $folder.ParseName('Uninstall CAELab Workbench.lnk').GetLink
    @{directory=$registration.InstallLocation; icon=$registration.DisplayIcon; command=$registration.UninstallString;
      uninstall=$removal.Path; uninstall_arguments=$removal.Arguments;
      target=$link.Path; arguments=$link.Arguments;
      workspace=$link.WorkingDirectory} | ConvertTo-Json -Compress -EscapeHandling EscapeNonAscii
    """


def _observe():
    # Read the system's current per-user registration and both actual shortcuts.
    script = r"""
    $ErrorActionPreference = 'Stop'
    $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\CAELabWorkbench.User_is1'
    $group = Join-Path ([Environment]::GetFolderPath('Programs')) 'CAELab Workbench'
    $app = Join-Path $group 'CAELab Workbench.lnk'
    $remove = Join-Path $group 'Uninstall CAELab Workbench.lnk'
    if (-not ((Test-Path -LiteralPath $key) -or (Test-Path -LiteralPath $app) -or (Test-Path -LiteralPath $remove))) {
        Write-Output 'null'
        exit 0
    }
    $registration = Get-ItemProperty -LiteralPath $key
    if (-not (Test-Path -LiteralPath $app -PathType Leaf) -or -not (Test-Path -LiteralPath $remove -PathType Leaf)) {
        throw 'The active Start Menu shortcuts are missing'
    }
    """ + _READ_SHORTCUTS
    result = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, encoding="utf-8", timeout=45, check=True)
    return json.loads(result.stdout)


def _registration_path(value, field):
    """Accept an existing, link-free path, including its real Windows 8.3 spelling."""
    _require(isinstance(value, str) and value, "missing or non-string path")
    if field in ("command", "icon") and value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    _require('"' not in value and "\0" not in value, "unexpected quotes or command arguments")
    _require("?" not in value and "\ufffd" not in value, "invalid or lossy path encoding")
    if field == "workspace" and value.casefold() == r"%LOCALAPPDATA%\CAELAB\Workbench\Workspace".casefold():
        base = os.environ.get("LOCALAPPDATA")
        _require(base, "missing LOCALAPPDATA")
        value = str(Path(base) / WORKSPACE)
    _require("%" not in value, "unexpected environment token")
    path = Path(value)
    _require(path.is_absolute() and not path.drive.startswith("\\\\") and ".." not in path.parts,
             "not an absolute local path")
    _require(not any(part.endswith((" ", ".")) or ":" in part for part in path.parts[1:]),
             "ambiguous Windows path")
    try:
        archive._no_link_parents(path)
        resolved = path.resolve(strict=True)
        archive._no_link_parents(resolved)
        is_valid = resolved.is_dir() if field in ("directory", "workspace") else resolved.is_file()
    except FileNotFoundError:
        raise ValueError("path does not exist") from None
    except ValueError:
        raise ValueError("link, junction or invalid path") from None
    except (OSError, RuntimeError):
        raise ValueError("cannot verify path") from None
    _require(is_valid, "wrong file type")
    return resolved


def _active(record, install: Path, workspace: Path, package):
    """Never select the first EXE from potentially several side-by-side payloads."""
    _require(isinstance(record, dict) and record, "Missing active per-user installation")
    bundle = install / "payloads" / archive._digest(package["bundle_id"])
    target = bundle / "CAELabWorkbench.exe"
    # Report exactly which fields differ without logging user paths or arguments.
    problems = []
    paths = {}
    expected = {"directory": install, "workspace": workspace, "target": target, "icon": target}
    labels = {"directory": "HKCU InstallLocation", "icon": "HKCU DisplayIcon", "command": "HKCU UninstallString",
              "workspace": "Start Menu WorkingDirectory", "target": "Start Menu TargetPath",
              "uninstall": "Start Menu uninstall TargetPath"}
    for field, label in labels.items():
        try:
            path = _registration_path(record.get(field), field)
            if field in expected:
                wanted = _registration_path(str(expected[field]), field)
                _require(path == wanted and path.samefile(wanted), "different active path")
            else:
                parent = _registration_path(str(install), "directory")
                _require(path.parent == parent and re.fullmatch(r"unins[0-9]+\.exe", path.name, re.I),
                         "wrong uninstaller location or name")
            paths[field] = path
        except ValueError as error:
            problems.append(f"{label}: {error}")
        except OSError:
            problems.append(f"{label}: cannot verify file identity")
    for field, label in (("arguments", "Start Menu Arguments"), ("uninstall_arguments", "Start Menu uninstall Arguments")):
        if record.get(field) != "":
            problems.append(f"{label}: missing or unexpected arguments")
    if paths.get("uninstall") and paths.get("command") and paths["uninstall"] != paths["command"]:
        problems.append("HKCU UninstallString and Start Menu uninstall TargetPath disagree")
    _require(not problems, "Invalid installation registration: " + "; ".join(problems))
    installer._check_snapshot(bundle, archive._records(package["inventory"]))
    return target, paths["uninstall"]


def _run_setup(setup, root, log, *, fail=False, uninstall=False, timeout=600):
    # No side effects on developer machines, even when invoking this helper directly.
    runner = _hosted_runner()
    for path in (setup, root, log):
        archive._no_link_parents(path)
        _require(path.is_absolute() and path.resolve().is_relative_to(runner), "Not a runner-owned path")
    args = [setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/LOG={log}"]
    if not uninstall:
        args.append(f"/DIR={root}")
    code = subprocess.run(args, cwd=runner, timeout=timeout).returncode
    print(f"{log.stem} exit code {code}")
    _require(code != 0 if fail else code == 0, f"Unexpected installer exit {code} for {log.name}")


def _hosted_runner():
    _require(sys.platform == "win32" and os.environ.get("GITHUB_ACTIONS") == "true" and
             os.environ.get("CAELAB_CI_RUNNER") == "github-hosted", "Fresh GitHub-hosted Windows CI only")
    root = Path(os.environ["RUNNER_TEMP"])
    _require(root.is_absolute() and root.is_dir(), "Invalid RUNNER_TEMP")
    archive._no_link_parents(root)
    return root.resolve()


def _running():
    script = """
    $ErrorActionPreference = 'Stop'
    $active = @(Get-CimInstance Win32_Process -Filter "Name='CAELabWorkbench.exe' OR Name='CAELabPrep.exe'" |
                  Select-Object ProcessId, ExecutablePath)
    ConvertTo-Json -InputObject $active -Compress -EscapeHandling EscapeNonAscii
    """
    result = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, encoding="utf-8", timeout=15, check=True)
    return {row["ProcessId"]: Path(row["ExecutablePath"]) for row in json.loads(result.stdout)}


def _busy_probe(root, portable, install, setup, remove, label):
    """One real, cooperative Portable diagnostic stays alive across both refusal checks."""
    runner = _hosted_runner()
    _require(root.parent == runner and not _running(), "Unexpected existing Workbench or Prep process")
    program, flag = {"wb": ("CAELabWorkbench.exe", "--caelab-registry-check"),
                     "prep": ("CAELabPrep.exe", "--caelab-prep-diagnostics")}[label]
    exe = portable / program
    out = root / ("busy-" + label)
    env = {**_isolated_env(), "CAELAB_CI_PROBE_DIR": str(out)}
    with out.with_suffix(".log").open("xb") as log:
        child = subprocess.Popen([exe, flag, "--output", out], cwd=root, env=env,
                                 stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 120
            while not (out / "ready").is_file():
                _require(child.poll() is None and time.monotonic() < deadline, f"{program} failed to signal readiness")
                time.sleep(0.2)
            for action, tool in (("install", setup), ("uninstall", remove)):
                _require(_running() == {child.pid: exe}, f"Unexpected {program} PID or image")
                receipt = root / f"refused-{label}-{action}.log"
                _run_setup(tool, install, receipt, fail=True, uninstall=action == "uninstall", timeout=45)
                _require(child.poll() is None, f"{program} exited before {action} refusal")
                evidence = f"CAELab active process: {program}".encode("ascii").lower()
                _require(evidence in receipt.read_bytes().replace(b"\0", b"").lower(),
                         f"{action} did not report the running {program}")
        finally:
            out.with_suffix(".done").touch(exist_ok=False)
            _require(child.wait(timeout=190) == 0, f"{program} did not exit normally")
    _require(not _running(), "Unexpected processes after installer refusal")


def _settings(location, baseline, *, seed=False):
    """Use a fresh Qt process to exclude in-memory QSettings caches."""
    _hosted_runner()
    args = [sys.executable, "-m", "scripts.verify_windows_settings", str(location), str(baseline)]
    if seed:
        args.append("--seed")
    subprocess.run(args, env={**_isolated_env(), "QT_QPA_PLATFORM": "offscreen"}, timeout=120, check=True)


def _project(exe, location, tag, saved=None):
    out = location / tag
    settings = location / "설치 확인 자료" / "작업 환경.ini"
    options = ["--save-project"] if saved is None else ["--reopen-project", saved["sha256"]]
    _frozen(exe, ["--caelab-registry-check", "--output", out, *options],
            location.parent, 90, settings=settings)
    record = _read(out / "registry-check.json")
    _require(record["status"] == "passed" and record["frozen"] and Path(record["executable"]) == exe
             and Path(record["cwd"]) == location.parent and record["matches_sibling"]
             and record["adjacent_registry_matched"], "Wrong frozen service or Prep registration")
    result = record["project"]
    if saved is not None:
        _require(result == {**saved, "action": "reopen"}, "Project or explicit settings changed")
    print(tag, result)
    return result


def _checked_artifacts(output):
    root = output / "release"
    portable = root / release.PORTABLE_FILENAME
    setup = root / release.SETUP_FILENAME
    package = _read(output / "installer/installer-manifest.json")
    summary = _read(root / "release-summary.json")
    for path, label in ((portable, "portable"), (setup, "setup")):
        digest = archive._sha(path)
        receipt = path.with_name(path.name + ".sha256")
        _require(receipt.read_text(encoding="ascii").strip() == f"{digest}  {path.name}"
                 and summary[label + "_sha256"] == digest, f"SHA-256 mismatch for {path.name}")
    with setup.open("rb") as stream:
        _require(stream.read(2) == b"MZ", "Setup lacks MZ header")
    _require(package["installer"]["sha256"] == summary["setup_sha256"] and
             package["bundle_id"] == summary["original_build_manifest_sha256"] and
             package["bundle_source_revision"] == summary["source_revision"], "Inconsistent installer identity")
    return portable, setup, package


def _exercise(root, workspace, first, second, portable):
    setup_a, a = first
    setup_b, b = second
    install = root / "CAELab 설치 검증"
    _require(a["bundle_id"] != b["bundle_id"], "Fixture and release must have different payload IDs")
    _require(not install.exists() and not workspace.exists() and _observe() is None, "Runner is not clean")
    _run_setup(setup_a, install, root / "install-a.log")
    exe_a, remove_a = _active(_observe(), install, workspace, a)
    archive._no_link_parents(workspace)
    location = Path(tempfile.mkdtemp(prefix="caelab-ci-", dir=workspace))
    saved = _project(exe_a, location, "save")
    baseline = root / "initial-settings.json"
    _settings(location, baseline, seed=True)
    data = location / "설치 확인 자료"
    protected = {data / "한글 프로젝트.json": saved["sha256"], data / "프로그램 연결.inp": saved["input_sha256"],
                 data / "작업 환경.ini": saved["settings_sha256"]}

    def preserved():
        for path, digest in protected.items():
            archive._no_link_parents(path)
            _require(archive._sha(path) == digest, f"User data changed: {path.name}")
        _settings(location, baseline)

    for label in ("wb", "prep"):
        _busy_probe(root, portable, install, setup_b, remove_a, label)
        exe_a, remove_a = _active(_observe(), install, workspace, a)
        preserved()
        _project(exe_a, location, "after-" + label + "-refusal", saved)

    # A regular file obstructs the new payload directory, without touching A.
    blocked = install / "payloads" / archive._digest(b["bundle_id"])
    marker = b"CI-only upgrade obstruction"
    with blocked.open("xb") as stream:
        stream.write(marker)
    failed_log = root / "blocked-b.log"
    _run_setup(setup_b, install, failed_log, fail=True)
    archive._no_link_parents(blocked)
    _require(blocked.read_bytes() == marker and b["bundle_id"].encode("ascii") in failed_log.read_bytes().replace(b"\0", b""),
             "The failed install did not reach the obstructed B payload")
    exe_a, _ = _active(_observe(), install, workspace, a)
    preserved()
    _project(exe_a, location, "after-failed-upgrade", saved)
    blocked.rename(root / "ci-obstruction.txt")

    _run_setup(setup_b, install, root / "install-b.log")
    exe_b, _ = _active(_observe(), install, workspace, b)
    installer._check_snapshot(exe_a.parent, archive._records(a["inventory"]))
    preserved()
    _project(exe_b, location, "after-upgrade", saved)
    # Simulate a missing file in this runner's B only. Preserve the original as evidence.
    registry = exe_b.parent / REGISTRY
    archive._no_link_parents(registry)
    backup = root / "B-registry-before-repair.json"
    registry.rename(backup)
    _require(not registry.exists(), "B repair precondition failed")
    _run_setup(setup_b, install, root / "repair-b.log")
    exe_b, remove = _active(_observe(), install, workspace, b)
    _require(registry.read_bytes() == backup.read_bytes(), "B registry was not restored")
    preserved()
    _project(exe_b, location, "after-repair", saved)
    verify_runtime(exe_b.parent, "installed", root)
    _active(_observe(), install, workspace, b)

    def uninstall(tool, name):
        _run_setup(tool, install, root / name, uninstall=True)
        _require(_observe() is None and not exe_a.exists() and not exe_b.exists(),
                 "Per-user registration, shortcuts or executables survived uninstall")
        preserved()

    uninstall(remove, "uninstall.log")
    _run_setup(setup_b, install, root / "reinstall-b.log")
    exe_b, remove = _active(_observe(), install, workspace, b)
    preserved()
    _project(exe_b, location, "after-reinstall", saved)
    uninstall(remove, "final-uninstall.log")
    print("Busy-app refusals, failed upgrade, repair, reinstall and uninstall preserved project and settings")


def main():
    runner = _hosted_runner()
    output = runner / "caelab_v1_out"
    workspace = Path(os.environ["LOCALAPPDATA"]).resolve(strict=True) / WORKSPACE
    archive._no_link_parents(workspace)
    _require(not workspace.exists() and _observe() is None, "Refusing to modify an existing installation")
    root = Path(tempfile.mkdtemp(prefix="caelab-ci-", dir=runner))
    portable, setup, package = _checked_artifacts(output)
    unpacked = root / "CAELab 검증 v1.0" / builder.APP_NAME
    _, inventory = installer._extract(portable, unpacked)
    _require(inventory == archive._records(package["inventory"]), "Portable and Setup inventories differ")
    verify_runtime(unpacked, "portable", root)
    installer._check_snapshot(unpacked, inventory)
    manifest = _fixture_candidate(output / "candidate/build-manifest.json", unpacked, root / "fixture")
    compiler = release._find_iscc()
    _require(compiler and archive._sha(compiler) == package["compiler"]["sha256"], "Different Inno compiler")
    built = installer.build_installer(manifest, root / "setup-a", compiler=compiler)
    first = _read(built / "installer-manifest.json")
    setup_a = built / installer.INSTALLER
    _require(first["installer"]["sha256"] == archive._sha(setup_a), "Fixture setup changed")
    _exercise(root, workspace, (setup_a, first), (setup, package), unpacked)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
