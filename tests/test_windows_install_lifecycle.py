"""Non-installing contracts for the hosted Windows per-user lifecycle check."""

import json
from pathlib import Path
import shutil
import subprocess
import sys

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
    with pytest.raises(ValueError, match="hosted Windows"):
        lifecycle._settings(tmp_path, tmp_path / "never.json", seed=True)


def test_explicit_preferences_persist_in_a_new_process_without_user_settings(tmp_path):
    root = tmp_path / "caelab-ci-한글"
    root.mkdir()
    env = lifecycle._isolated_env()
    env.update(QT_QPA_PLATFORM="offscreen", MPLCONFIGDIR=str(tmp_path / "mpl"),
               CAELAB_UI_SETTINGS_PATH=str(root / "설치 확인 자료/작업 환경.ini"),
               CAELAB_EXPERT_SETTINGS_PATH=str(root / "설치 확인 자료/전문가 보기.ini"),
               CAELAB_MDO_SETTINGS_PATH=str(root / "설치 확인 자료/최적화 배치.ini"))
    code = """
import json, sys
from pathlib import Path
from apps.workbench_qt.bundle_diagnostics import check_project
from scripts.verify_windows_settings import _preferences
workspace, seed = Path(sys.argv[1]), sys.argv[2] == 'seed'
if seed:
    check_project(workspace, None)
print(json.dumps(_preferences(workspace, ini=True, seed=seed)))
"""
    def snapshot(mode):
        result = subprocess.run([sys.executable, "-c", code, root, mode], cwd=Path(__file__).resolve().parents[1],
                                env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout.splitlines()[-1])

    initial = snapshot("seed")
    assert initial["expert"]["follow"] is False
    assert set(initial["mdo"]) == {"layout", "splitter"} and len(initial["ini"]) == 3
    assert snapshot("reopen") == initial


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
            "uninstall_arguments": "", "command": f'"{uninstaller}"'}


def _package(identity):
    return {"bundle_id": identity * 64,
            "inventory": [{"path": "CAELabWorkbench.exe", "bytes": 1, "sha256": "a" * 64}]}


def _registration_fixture(tmp_path):
    install = tmp_path / "CAELab 설치 검증 ԱԲ"
    workspace = tmp_path / "Private profile" / lifecycle.WORKSPACE
    workspace.mkdir(parents=True)
    package = _package("b")
    target = install / "payloads" / package["bundle_id"] / "CAELabWorkbench.exe"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"B")
    package["inventory"][0]["sha256"] = archive._sha(target)
    (install / "unins000.exe").write_bytes(b"mock uninstall")
    return install, workspace, package, target


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Shell links and DOS path aliases")
def test_unicode_shell_link_observation_round_trips_without_installing_or_touching_start_menu(tmp_path):
    import ctypes
    from ctypes import wintypes

    install, workspace, package, target = _registration_fixture(tmp_path)
    uninstall = install / "unins000.exe"
    # Both shortcuts are test files in the temporary folder. Only the link
    # reader runs here, never the hosted registry/Start Menu lookup.
    group = tmp_path / "바로가기 ԱԲ"
    group.mkdir()
    script = r"""
    $ErrorActionPreference = 'Stop'
    [Console]::OutputEncoding = [Text.Encoding]::GetEncoding(1252)
    $group = (Get-Location).Path
    $folder = (New-Object -ComObject Shell.Application).NameSpace($group)
    # CLSID_ShellLink and IPersistFile keep the test setup Unicode as well.
    $linkType = [type]::GetTypeFromCLSID([guid]'00021401-0000-0000-C000-000000000046')
    $save = [System.Runtime.InteropServices.ComTypes.IPersistFile].GetMethod('Save')
    foreach ($name in 'CAELab Workbench.lnk', 'Uninstall CAELab Workbench.lnk') {
        $path = [string](Join-Path $group $name)
        $save.Invoke([Activator]::CreateInstance($linkType), @($path, $true))
        $item = $folder.ParseName($name).GetLink
        $item.Path = if ($name.StartsWith('Uninstall')) { $env:MOCK_REMOVE } else { $env:MOCK_APP }
        $item.WorkingDirectory = $env:MOCK_WORKSPACE
        $item.Save($path)
    }
    $registration = @{InstallLocation=$env:MOCK_DIR + '\'; DisplayIcon=$env:MOCK_APP;
                      UninstallString='"' + $env:MOCK_REMOVE + '"'}
    """ + lifecycle._READ_SHORTCUTS
    env = lifecycle._isolated_env()
    env.update(MOCK_APP=str(target), MOCK_REMOVE=str(uninstall), MOCK_DIR=str(install), MOCK_WORKSPACE=str(workspace))
    raw = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
                         env=env, cwd=group, capture_output=True, check=True, timeout=45).stdout
    assert raw.isascii()
    record = json.loads(raw)
    assert lifecycle._active(record, install, workspace, package) == (target, uninstall.resolve(strict=True))
    short = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    short.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    short.restype = wintypes.DWORD
    for field in ("target", "workspace", "uninstall"):
        buffer = ctypes.create_unicode_buffer(32768)
        assert 0 < short(record[field], buffer, len(buffer)) < len(buffer)
        record[field] = buffer.value
    assert lifecycle._active(record, install, workspace, package) == (target, uninstall.resolve(strict=True))


@pytest.mark.skipif(sys.platform != "win32", reason="Hosted Windows PowerShell process query")
def test_running_image_round_trips_outside_the_console_code_page(tmp_path, monkeypatch):
    exe = Path("D:/runner/CAELab 검증 v1.0/CAELabWorkbench.exe")
    run = subprocess.run

    def simulated_process_list(args, **kwargs):
        # Replace the process source only. Preserve the real JSON pipeline
        # and response parser, without issuing a machine-wide WMI query.
        script = args[-1].replace("Get-CimInstance", "Get-FixtureProcess")
        assert "Get-CimInstance" not in script and "Get-FixtureProcess" in script
        fixture = r"""
        [Console]::OutputEncoding = [Text.Encoding]::GetEncoding(1252)
        function Get-FixtureProcess {
            [PSCustomObject]@{ProcessId=1234; ExecutablePath=$env:MOCK_IMAGE}
        }
        """
        env = {**lifecycle._isolated_env(), "MOCK_IMAGE": str(exe)}
        return run([*args[:-1], fixture + script], env=env, cwd=tmp_path, **kwargs)

    monkeypatch.setattr(lifecycle.subprocess, "run", simulated_process_list)
    assert lifecycle._running() == {1234: exe}


def test_registration_checks_each_private_field_and_rejects_ambiguous_values(tmp_path, monkeypatch):
    install, workspace, package, target = _registration_fixture(tmp_path)
    record = _record(install, workspace, target)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Private profile"))
    record["workspace"] = r"%LOCALAPPDATA%\CAELAB\Workbench\Workspace"
    assert lifecycle._active(record, install, workspace, package)[0] == target
    record.update(directory="private-relative", workspace=r"%PRIVATE%\other", target=str(install / "??.exe"),
                  arguments="private-value", icon=f'"{target}",1', command=f'"{install / "unins000.exe"}" /silent',
                  uninstall=str(target), uninstall_arguments=None)
    with pytest.raises(ValueError) as exc:
        lifecycle._active(record, install, workspace, package)
    message = str(exc.value)
    for field in ("HKCU InstallLocation", "HKCU DisplayIcon", "HKCU UninstallString", "Start Menu WorkingDirectory",
                  "Start Menu TargetPath", "Start Menu Arguments", "Start Menu uninstall TargetPath",
                  "Start Menu uninstall Arguments"):
        assert field in message
    assert "private" not in message.casefold() and str(tmp_path) not in message
    assert "lossy path encoding" in message and "unexpected environment token" in message


def test_registration_rejects_redirects_missing_workspaces_and_wrong_uninstaller(tmp_path, monkeypatch):
    install, workspace, package, target = _registration_fixture(tmp_path)
    record = _record(install, workspace, target)
    other = install / "unins001.exe"
    other.write_bytes(b"other")
    with pytest.raises(ValueError, match="UninstallString and Start Menu"):
        lifecycle._active({**record, "command": f'"{other}"'}, install, workspace, package)
    with pytest.raises(ValueError, match="WorkingDirectory: path does not exist"):
        lifecycle._active({**record, "workspace": str(workspace / "missing")}, install, workspace, package)
    original = archive._no_link_parents

    def refuse(path):
        if path == target:
            raise ValueError("secret junction path")
        original(path)

    monkeypatch.setattr(archive, "_no_link_parents", refuse)
    with pytest.raises(ValueError, match="Start Menu TargetPath: link, junction") as exc:
        lifecycle._active(record, install, workspace, package)
    assert "secret" not in str(exc.value)


@pytest.mark.parametrize("field", ["directory", "workspace", "target", "icon", "arguments",
                                   "uninstall", "uninstall_arguments", "command", "bytes"])
def test_active_payload_requires_matching_hkcu_shortcuts_and_exact_bytes(tmp_path, field):
    install = tmp_path / "설치 시험"
    workspace = tmp_path / "작업 경로"
    workspace.mkdir()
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


@pytest.mark.parametrize("damage", [None, "failed-upgrade", "stale-link", "repair", "uninstall", "reinstall"])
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
            if previous.exists():
                previous.unlink()
            (current / "CAELabWorkbench.exe").unlink()
            (current / lifecycle.REGISTRY).unlink()
            current.rmdir()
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
        if log.stem == "reinstall-b" and damage == "reinstall":
            next(workspace.glob("*/설치 확인 자료/한글 프로젝트.json")).write_bytes(b"changed")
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
    monkeypatch.setattr(lifecycle, "_busy_probe", lambda *args: calls.append("busy-" + args[-1]))
    monkeypatch.setattr(lifecycle, "_settings", lambda *args, **kwargs: None)
    monkeypatch.setattr(lifecycle, "_observe", lambda: active)
    monkeypatch.setattr(lifecycle, "_frozen", frozen)
    monkeypatch.setattr(lifecycle, "verify_runtime", lambda folder, tag, directory: None)
    args = root, workspace, (tmp_path / "a.exe", first), (tmp_path / "b.exe", second), original
    if damage:
        with pytest.raises(ValueError, match={"failed-upgrade": "snapshot changed", "stale-link": "Start Menu",
                                             "repair": "missing or extra", "uninstall": "User data",
                                             "reinstall": "User data"}[damage]):
            lifecycle._exercise(*args)
    else:
        lifecycle._exercise(*args)
        assert calls == ["install-a", "busy-wb", "busy-prep", "blocked-b", "install-b", "repair-b",
                         "uninstall", "reinstall-b", "final-uninstall"]


@pytest.mark.parametrize("label", ["wb", "prep"])
@pytest.mark.parametrize("fault", [None, "wrong-image", "wrong-reason", "early-exit", "setup-error"])
def test_busy_check_requires_matching_live_process_refusal_and_cleanup(tmp_path, monkeypatch, label, fault):
    root = tmp_path / "caelab-ci-owned"
    portable = root / "portable"
    portable.mkdir(parents=True)
    name = "CAELabWorkbench.exe" if label == "wb" else "CAELabPrep.exe"
    output = root / ("busy-" + label)
    active = {}
    calls = []

    class Child:
        pid = 1742

        def __init__(self, args, **kwargs):
            assert args[0] == portable / name and args[-1] == output
            assert kwargs["env"]["CAELAB_CI_PROBE_DIR"] == str(output)
            output.mkdir()
            (output / "ready").touch()
            active[self.pid] = (root if fault == "wrong-image" else portable) / name

        def poll(self):
            return 0 if fault == "early-exit" else None

        def wait(self, timeout):
            assert output.with_suffix(".done").is_file()
            active.clear()
            calls.append("wait")
            return 0

    def challenge(tool, install, log, *, fail, uninstall, timeout):
        assert fail and timeout < 90
        calls.append("uninstall" if uninstall else "install")
        if fault == "setup-error":
            raise ValueError("Setup error")
        cause = "WMI query failed" if fault == "wrong-reason" else f"CAELab active process: {name}"
        log.write_text(cause, encoding="utf-16")

    monkeypatch.setattr(lifecycle, "_hosted_runner", lambda: tmp_path)
    monkeypatch.setattr(lifecycle, "_running", lambda: active)
    monkeypatch.setattr(lifecycle, "_run_setup", challenge)
    monkeypatch.setattr(lifecycle.subprocess, "Popen", Child)
    args = root, portable, root / "install", root / "setup", root / "remove", label
    if fault:
        with pytest.raises(ValueError):
            lifecycle._busy_probe(*args)
    else:
        lifecycle._busy_probe(*args)
        assert calls == ["install", "uninstall", "wait"]
    assert calls[-1] == "wait" and not active
