"""Non-installing contracts for the hosted Windows per-user lifecycle check."""

import json
from pathlib import Path
import shutil

import pytest

from scripts import archive_windows_bundle as archive
from scripts import build_windows_installer as installer
from scripts import verify_windows_install as lifecycle
from test_windows_bundle_archive import candidate
from test_windows_installer import fake_compiler


def test_never_run_setup_or_query_registration_on_non_hosted_machine(tmp_path, monkeypatch):
    monkeypatch.setenv("CAELAB_CI_RUNNER", "self-hosted")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(lifecycle.subprocess, "run", lambda *a, **kw: pytest.fail("process started"))
    with pytest.raises(ValueError, match="hosted Windows"):
        lifecycle.main()
    with pytest.raises(ValueError, match="hosted Windows"):
        lifecycle._run_setup(tmp_path / "never.exe", tmp_path, tmp_path / "never.log")


def test_fixture_reuses_verified_portable_and_adds_one_hashed_non_executable(candidate, tmp_path, monkeypatch):
    original, _, _, _ = candidate
    unchanged = original.read_bytes()
    portable = tmp_path / "한글 확인"
    archive_path = archive.archive_candidate(original, tmp_path / "zip")
    installer._extract(archive_path, portable)
    first = lifecycle._fixture_candidate(original, portable, tmp_path / "a")
    compiler = fake_compiler(tmp_path, monkeypatch)
    pair = []
    for manifest, folder in ((first, "installer-a"), (original, "installer-b")):
        built = installer.build_installer(manifest, tmp_path / folder, compiler=compiler)
        pair.append(lifecycle._read(built / "installer-manifest.json"))
    a, b = pair
    assert a["bundle_id"] != b["bundle_id"]
    assert original.read_bytes() == unchanged and not (portable / lifecycle.FIXTURE).exists()
    assert a["bundle_source_revision"] == b["bundle_source_revision"]
    contents = archive._records(a["inventory"])
    marker = contents.pop(lifecycle.FIXTURE)
    assert marker == lifecycle._read(first)["ci_fixture"]["added"]
    assert lifecycle.FIXTURE.endswith(".txt")
    assert contents.pop(archive.PUBLIC_MANIFEST) != archive._records(b["inventory"])[archive.PUBLIC_MANIFEST]
    assert contents == {f["path"]: f for f in b["inventory"] if f["path"] != archive.PUBLIC_MANIFEST}


def _record(install, workspace, target):
    uninstaller = install / "unins000.exe"
    return {"directory": str(install), "workspace": str(workspace), "target": str(target),
            "icon": str(target), "arguments": "", "uninstall": str(uninstaller),
            "command": f'"{uninstaller}"'}


def _package(identity):
    return {"bundle_id": identity * 64,
            "inventory": [{"path": "CAELabWorkbench.exe", "bytes": 1, "sha256": "a" * 64}]}


@pytest.mark.parametrize("field", ["directory", "workspace", "target", "icon", "arguments",
                                   "uninstall", "command", "bytes"])
def test_active_payload_requires_matching_hkcu_shortcuts_and_exact_bytes(tmp_path, field):
    install = tmp_path / "설치 시험"
    workspace = tmp_path / "작업 경로"
    package = _package("b")
    stale = install / "payloads" / ("a" * 64) / "CAELabWorkbench.exe"
    target = install / "payloads" / package["bundle_id"] / stale.name
    for exe in (stale, target):
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"B")
    package["inventory"][0]["sha256"] = archive._sha(target)
    uninstaller = install / "unins000.exe"
    uninstaller.write_bytes(b"uninstall")
    record = _record(install, workspace, target)
    assert lifecycle._active(record, install, workspace, package) == (target, uninstaller)
    if field == "bytes":
        target.write_bytes(b"A")
    else:
        record[field] = str(stale)
    with pytest.raises(ValueError):
        lifecycle._active(record, install, workspace, package)


@pytest.mark.parametrize("damage", [None, "failed-upgrade", "stale-link", "repair", "uninstall"])
def test_install_sequence_detects_failed_preservation_and_stale_active_target(tmp_path, monkeypatch, damage):
    """Simulate installer side effects only. Use real snapshots and project save/reopen."""
    root = tmp_path / "runner"
    root.mkdir()
    install = root / "CAELab 설치 검증"
    workspace = tmp_path / "Workspace"
    first, second = _package("a"), _package("b")
    original = tmp_path / "original"
    original.mkdir()
    (original / "CAELabWorkbench.exe").write_bytes(b"B")
    (original / lifecycle.REGISTRY).write_bytes(b"registry")
    for package in (first, second):
        package["inventory"] = [lifecycle.builder._file_record(f, original) for f in original.iterdir()]
    active = None
    calls = []
    previous = install / "payloads" / first["bundle_id"] / "CAELabWorkbench.exe"

    def run_setup(setup, dest, log, *, fail=False, uninstall=False):
        nonlocal active
        assert dest == install
        calls.append(log.stem)
        current = install / "payloads" / second["bundle_id"]
        if fail:
            assert current.is_file() and setup.name == "b.exe"
            log.write_bytes(second["bundle_id"].encode("utf-16le"))
            if damage == "failed-upgrade":
                previous.write_bytes(b"X")
            return
        if uninstall:
            assert setup == install / "unins000.exe"
            previous.unlink()
            (current / "CAELabWorkbench.exe").unlink()
            active = None
            if damage == "uninstall":
                next(workspace.glob("*/설치 확인 자료/작업 환경.ini")).write_bytes(b"lost")
            return
        if log.stem == "repair-b":
            assert not (current / lifecycle.REGISTRY).exists()
            if damage != "repair":
                shutil.copyfile(original / lifecycle.REGISTRY, current / lifecycle.REGISTRY)
            return
        workspace.mkdir(exist_ok=True)
        target = previous if setup.name == "a.exe" else current / previous.name
        shutil.copytree(original, target.parent)
        (install / "unins000.exe").write_bytes(b"MZ")
        active = _record(install, workspace, previous if damage == "stale-link" else target)

    def frozen(exe, args, cwd, timeout, *, settings):
        from apps.workbench_qt.bundle_diagnostics import check_project
        with monkeypatch.context() as env:
            env.setenv("CAELAB_UI_SETTINGS_PATH", str(settings))
            env.delenv("CAELAB_THEME_MODE", raising=False)
            env.delenv("CAELAB_UI_LANGUAGE", raising=False)
            out = args[2]
            out.mkdir()
            _hash = None if args[3] == "--save-project" else args[4]
            info = check_project(out.parent, _hash)
            report = {"status": "passed", "frozen": True, "executable": str(exe), "cwd": str(cwd),
                      "matches_sibling": True, "adjacent_registry_matched": True, "project": info}
            (out / "registry-check.json").write_text(json.dumps(report), encoding="utf-8")

    monkeypatch.setattr(lifecycle, "_run_setup", run_setup)
    monkeypatch.setattr(lifecycle, "_observe", lambda: active)
    monkeypatch.setattr(lifecycle, "_frozen", frozen)
    monkeypatch.setattr(lifecycle, "verify_runtime", lambda folder, tag, directory: None)
    args = root, workspace, (tmp_path / "a.exe", first), (tmp_path / "b.exe", second)
    if damage:
        with pytest.raises(ValueError, match={"failed-upgrade": "snapshot changed", "stale-link": "Start Menu",
                                             "repair": "missing or extra", "uninstall": "User data"}[damage]):
            lifecycle._exercise(*args)
    else:
        lifecycle._exercise(*args)
        assert calls == ["install-a", "blocked-b", "install-b", "repair-b", "uninstall"]
