"""Contract tests for Stage 2 unified packaging, Prep entrypoint, and Korean-space relative registry."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from apps.workbench_qt import desktop_entry, prep_entry
from caelab import connections
from scripts import build_v1_release as releaser
from scripts import build_windows_bundle as builder


def test_prep_entry_defaults_to_gui_and_loads_registry(monkeypatch):
    seen = {}

    def fake_prep_main(args):
        seen["args"] = list(args)
        seen["registry"] = os.environ.get("CAELAB_INSTALL_REGISTRY")
        return 0

    import types, sys

    fake_cli = types.ModuleType("caelab_prep.cli")
    fake_cli.main = fake_prep_main
    fake_pkg = types.ModuleType("caelab_prep")
    monkeypatch.setitem(sys.modules, "caelab_prep", fake_pkg)
    monkeypatch.setitem(sys.modules, "caelab_prep.cli", fake_cli)
    monkeypatch.setenv("CAELAB_INSTALL_REGISTRY", "")
    monkeypatch.delenv("CAELAB_INSTALL_REGISTRY")
    monkeypatch.setattr(desktop_entry, "_registry_candidates", lambda: (Path("/nonexistent/reg.json"), Path("/nonexistent/reg2.json")))

    assert prep_entry.main([]) == 0
    assert seen["args"] == ["gui"]


def test_unified_install_registry_resolves_prep_from_korean_space_directory(tmp_path, monkeypatch):
    install_dir = tmp_path / "CAELab 검증 v1.0" / "CAELabWorkbench"
    install_dir.mkdir(parents=True)
    prep_exe = install_dir / "CAELabPrep.exe"
    prep_exe.write_bytes(b"MZstub")
    if os.name != "nt":
        prep_exe.chmod(0o755)
    reg_path = builder.write_unified_install_registry(install_dir)
    assert reg_path.is_file()

    # Create dummy DLLs so unified_prep_checks passes
    internal = install_dir / "_internal"
    (internal / "caelab_prep/adapters/mesher_v3").mkdir(parents=True)
    (internal / "caelab_prep/adapters/mesher_v3/caelab_v3_kernel.dll").write_bytes(b"MZ")
    (internal / "vcomp140.dll").write_bytes(b"MZ")
    (internal / "gmsh-4.15.dll").write_bytes(b"MZ")
    checks = builder.unified_prep_checks(install_dir)
    assert all(checks.values()), checks

    other_cwd = tmp_path / "다른 작업폴더"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    monkeypatch.delenv("CAELAB_PREP", raising=False)
    monkeypatch.setenv("CAELAB_INSTALL_REGISTRY", "")
    monkeypatch.delenv("CAELAB_INSTALL_REGISTRY")
    monkeypatch.setattr(connections.shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(connections, "host_platform", lambda: "windows")
    fake_wb = install_dir / ("CAELabWorkbench.exe" if os.name == "nt" else "CAELabWorkbench")
    fake_wb.write_bytes(b"MZ")
    monkeypatch.setattr(desktop_entry.sys, "executable", str(fake_wb))

    reg_out = tmp_path / "reg_check"
    rc = desktop_entry.main(["--caelab-registry-check", "--output", str(reg_out)])
    report = json.loads((reg_out / "registry-check.json").read_text(encoding="utf-8"))
    assert rc == 0, report
    assert report["status"] == "passed", report
    assert report["caelab_prep_available"] is True
    assert Path(report["caelab_prep_path"]).resolve() == prep_exe.resolve()
    assert "project" not in report and not (tmp_path / "설치 확인 자료").exists()

    workspace = tmp_path / "caelab-ci-재시작 확인"
    workspace.mkdir()
    user_data = workspace / "설치 확인 자료"
    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(user_data / "작업 환경.ini"))
    monkeypatch.delenv("CAELAB_THEME_MODE", raising=False)
    monkeypatch.delenv("CAELAB_UI_LANGUAGE", raising=False)

    def check(tag, *options, expected_code=0):
        target = workspace / tag
        code = desktop_entry.main(["--caelab-registry-check", "--output", str(target), *options])
        result = json.loads((target / "registry-check.json").read_text(encoding="utf-8"))
        assert code == expected_code, result
        return result

    saved = check("save", "--save-project")["project"]
    assert saved["action"] == "save"
    reopened = check("restart", "--reopen-project", saved["sha256"])["project"]
    assert reopened == {**saved, "action": "reopen"}
    check("overwrite", "--save-project", expected_code=1)
    check("wrong-hash", "--reopen-project", "0" * 64, expected_code=1)
    source = user_data / "프로그램 연결.inp"
    source.write_bytes(b"changed")
    check("tampered-source", "--reopen-project", saved["sha256"], expected_code=1)
    assert source.read_bytes() == b"changed"


def test_build_windows_bundle_gates_on_prep_checks():
    static_ok = {"a": True, "b": True}
    assert builder._bundle_checks_ok(static_ok, None) is True
    assert builder._bundle_checks_ok(static_ok, {"prep_executable": True, "v3_kernel_dll": False}) is False
    assert builder._bundle_checks_ok(static_ok, {"prep_executable": True, "v3_kernel_dll": True}) is True


def test_workbench_bundle_spec_keeps_workbench_gui_and_prep_console():
    spec_text = (builder.SOURCE / "scripts" / "workbench_bundle.spec").read_text(encoding="utf-8")
    assert 'name="CAELabWorkbench"' in spec_text
    prep_block = spec_text.split('name="CAELabPrep"', 1)[1].split(")", 1)[0]
    assert "console=True" in prep_block


def test_pyproject_declares_v1_and_release_rejects_old_version(tmp_path, monkeypatch):
    import tomllib

    pyproject = tomllib.loads((builder.SOURCE / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == "1.0.0"

    out_dir = tmp_path / "bad_ver_out"

    def fake_old_version_build(argv):
        out_arg = Path(argv[argv.index("--output") + 1])
        out_arg.mkdir(parents=True, exist_ok=True)
        (out_arg / "build-manifest.json").write_text(
            json.dumps({"project": {"name": "caelab-workbench", "version": "0.1.0"}, "unified_prep_checks": {}}),
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(builder, "main", fake_old_version_build)
    with pytest.raises(RuntimeError, match="v1.0.x"):
        releaser.build_v1_release(
            output=out_dir,
            base_revision="b" * 40,
            source_revision="a" * 40,
            require_prep=False,
            require_installer=False,
        )


@pytest.mark.parametrize("compiled", [False, True])
def test_build_v1_release_orchestration_with_mocked_bundle_and_compiler(tmp_path, monkeypatch, compiled):
    import hashlib
    from test_windows_installer import fake_compiler
    out_dir = tmp_path / "out_v1"
    from test_windows_bundle_licenses import add_notices
    # Prepare minimal static bundle tree via fake builder.main
    def fake_build_main(argv):
        out_arg = Path(argv[argv.index("--output") + 1])
        bundle = out_arg / "dist" / builder.APP_NAME
        files = [
            "CAELabWorkbench.exe",
            "CAELabPrep.exe",
            "_internal/python313.dll",
            "_internal/PySide6/Qt6Core.dll",
            "_internal/PySide6/Qt6Svg.dll",
            "_internal/PySide6/plugins/platforms/qwindows.dll",
            "_internal/PySide6/plugins/iconengines/qsvgicon.dll",
            "_internal/PySide6/plugins/imageformats/qsvg.dll",
            "_internal/vtkmodules/vtkCommonCore.pyd",
            "_internal/vtkmodules/vtkRenderingOpenGL2.pyd",
            "_internal/caelab/solvers/installer/manifest.json",
            "_internal/caelab_prep/adapters/mesher_v3/caelab_v3_kernel.dll",
            "_internal/vcomp140.dll",
            "_internal/gmsh-4.15.dll",
        ]
        files += [
            "_internal/apps/workbench_qt/icons/" + p.name
            for p in (builder.SOURCE / "apps/workbench_qt/icons").glob("*.svg")
        ]
        for rel in files:
            p = bundle / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"MZ" if rel.endswith((".exe", ".dll")) else b"data")
        builder.write_unified_install_registry(bundle)
        add_notices(bundle, monkeypatch, prep=True)
        source_files = [
            {"path": n, "bytes": 1, "sha256": "c" * 64}
            for n in (
                "pyproject.toml",
                "scripts/build_windows_bundle.py",
                "scripts/workbench_bundle.spec",
                "scripts/pyi_runtime_hook.py",
                "scripts/bundled_optional_metadata.py",
                "caelab/solvers/installer/manifest.json",
            )
        ]
        import hashlib
        source_files += [
            {
                "path": p.relative_to(bundle / "_internal").as_posix(),
                "bytes": p.stat().st_size,
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            }
            for p in sorted((bundle / "_internal/apps/workbench_qt/icons").glob("*.svg"))
        ]
        inv = [builder._file_record(p, bundle) for p in sorted(bundle.rglob("*")) if p.is_file()]
        manifest = {
            "schema_version": 1,
            "status": "built_static_only",
            "build_exit_code": 0,
            "source_revision": "a" * 40,
            "base_revision": "b" * 40,
            "source_files": source_files,
            "project": {"name": "caelab-workbench", "version": "1.0.0"},
            "builder": {
                "executable": "python.exe",
                "distributions": {n: "1.0" for n in builder.DISTRIBUTIONS},
                "optional_build_inputs": {"torch": None, "torchvision": None},
            },
            "static_checks": {**builder._static_checks(bundle), "optional_package_metadata": True},
            "unified_prep_checks": {**builder.unified_prep_checks(bundle), "local_detail": str(out_arg)},
            "bundled_optional_packages": {"schema_version": 1, "scope": "torch_and_torchvision_only", "distributions": []},
            "inventory": inv,
            "bundle_file_count": len(inv),
            "bundle_bytes": sum(r["bytes"] for r in inv),
        }
        out_arg.mkdir(parents=True, exist_ok=True)
        (out_arg / "build-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return 0

    monkeypatch.setattr(builder, "main", fake_build_main)
    compiler = fake_compiler(tmp_path, monkeypatch) if compiled else None
    monkeypatch.setattr(releaser, "_find_iscc", lambda _c=None: compiler)
    summary = releaser.build_v1_release(
        output=out_dir,
        base_revision="b" * 40,
        source_revision="a" * 40,
        require_prep=True,
        require_installer=False,
    )
    zip_path = Path(summary["portable_zip"])
    assert zip_path.name == releaser.PORTABLE_FILENAME and zip_path.is_file()
    assert Path(summary["portable_sha256_file"]).is_file()
    release = out_dir / "release"
    public = json.loads((release / "release-summary.json").read_text(encoding="utf-8"))
    assert Path(summary["manifest"]).is_absolute()
    assert "manifest" not in public and "installer_prepared_dir" not in public
    assert "local_detail" not in public["unified_prep_checks"]
    assert public["source_revision"] == "a" * 40
    assert public["original_build_manifest_sha256"] == hashlib.sha256(Path(summary["manifest"]).read_bytes()).hexdigest()
    assert public["portable_zip"] == zip_path.name
    assert public["portable_sha256"] == hashlib.sha256(zip_path.read_bytes()).hexdigest()
    assert public["portable_sha256_file"] == zip_path.name + ".sha256"
    assert not set("/\\:").intersection("".join(v for v in public.values() if isinstance(v, str)))
    if compiled:
        from scripts.verify_windows_install import _checked_artifacts
        setup = Path(summary["setup_exe"])
        assert setup.is_absolute() and public["setup_exe"] == setup.name
        assert public["setup_sha256"] == hashlib.sha256(setup.read_bytes()).hexdigest()
        assert public["setup_sha256_file"] == setup.name + ".sha256"
        assert _checked_artifacts(out_dir)[:2] == (zip_path, setup)
        setup.write_bytes(b"MZdifferent")
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            _checked_artifacts(out_dir)
    else:
        assert summary["setup_exe"] is public["setup_exe"] is None
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        assert "CAELabWorkbench/CAELabPrep.exe" in names
        assert "CAELabWorkbench/caelab-install-registry.json" in names
        for name in ("Prep/NOTICE", "Prep/LICENSE", "Gmsh/LICENSE.txt", "Gmsh/SOURCE_OFFER.txt",
                     "GPL-3.0-only.txt", "LGPL-3.0-only.txt", "VTK/LICENSE"):
            payload = "_internal/licenses/" + name
            source = "candidate/dist/CAELabWorkbench" if compiled else "installer/payload"
            assert zf.read("CAELabWorkbench/" + payload) == (out_dir / source / payload).read_bytes()


def test_prep_entry_diagnostics_runs_mesher_v3_and_adopts(tmp_path):
    try:
        from caelab_prep.adapters.mesher_v3 import kernel_bridge
    except ImportError:
        pytest.skip("caelab_prep not installed in this environment")
    if not kernel_bridge.is_native_loaded():
        pytest.skip("caelab_v3_kernel DLL not built in this environment")

    out_dir = tmp_path / "prep_diag_out"
    code = prep_entry.main(["--caelab-prep-diagnostics", "--output", str(out_dir)])
    report = json.loads((out_dir / "prep-diagnostics.json").read_text(encoding="utf-8"))
    assert code == 0, report
    assert report["status"] == "passed", report
    for key in (
        "vtk_import",
        "native_loaded",
        "native_quad_smooth",
        "gmsh_step_export",
        "mesher_v3_generate",
        "prep_session_adopt",
    ):
        assert report["checks"].get(key) is True, report


def test_registry_check_fails_when_sibling_prep_missing(tmp_path, monkeypatch):
    from caelab import connections

    install_dir = tmp_path / "CAELab 검증 v1.0" / "CAELabWorkbench"
    install_dir.mkdir(parents=True)
    # Create dummy exe only for target, omit sibling CAELabPrep.exe in install_dir!
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    other_prep = elsewhere / "CAELabPrep.exe"
    other_prep.write_bytes(b"MZstub")
    reg_path = install_dir / "caelab-install-registry.json"
    reg_path.write_text(json.dumps({"schema": 1, "programs": {"caelab_prep": {"path": str(other_prep)}}}), encoding="utf-8")

    fake_wb = install_dir / ("CAELabWorkbench.exe" if os.name == "nt" else "CAELabWorkbench")
    fake_wb.write_bytes(b"MZ")
    monkeypatch.setattr(desktop_entry.sys, "executable", str(fake_wb))
    monkeypatch.setenv("CAELAB_INSTALL_REGISTRY", "")
    monkeypatch.delenv("CAELAB_INSTALL_REGISTRY")
    monkeypatch.delenv("CAELAB_PREP", raising=False)
    monkeypatch.setattr(connections, "host_platform", lambda: "windows")

    out_dir = tmp_path / "reg_missing_sibling"
    rc = desktop_entry.main(["--caelab-registry-check", "--output", str(out_dir)])
    report = json.loads((out_dir / "registry-check.json").read_text(encoding="utf-8"))
    assert rc == 1
    assert report["status"] == "failed"
    assert report["expected_sibling_prep"] is None
    assert report["matches_sibling"] is False


def test_prep_entry_dispatches_worker_module_and_rejects_arbitrary_modules(tmp_path, capsys):
    import importlib.util

    rc_bad = prep_entry.main(["-m", "os"])
    assert rc_bad == 2

    if (
        importlib.util.find_spec("caelab_prep") is None
        or importlib.util.find_spec("caelab_prep.adapters.gmsh_worker") is None
    ):
        pytest.skip("caelab_prep not installed in this environment")
    assert {
        "caelab_prep.adapters.gmsh_worker",
        "caelab_prep.adapters.msh_worker",
        "caelab_prep.adapters.hybrid_hex_core_worker",
        "caelab_prep.adapters.mesher_v3.quality_audit",
        "caelab_prep.application.mesh_candidates",
        "caelab_prep.application.structured_mesh_worker",
    }.issubset(prep_entry._WORKER_MODULES)

    rc_ok = prep_entry.main(["-B", "-m", "caelab_prep.adapters.gmsh_worker", "--help"])
    captured = capsys.readouterr()
    assert rc_ok == 0
    assert "usage:" in captured.out.lower()

    msh_file = tmp_path / "tri.msh"
    msh_file.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n3\n1 0 0 0\n2 1 0 0\n3 0 1 0\n$EndNodes\n"
        "$Elements\n1\n1 2 2 1 1 1 2 3\n$EndElements\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    rc_msh = prep_entry.main(["-m", "caelab_prep.adapters.msh_worker", str(msh_file)])
    out_msh = capsys.readouterr().out
    assert rc_msh == 0
    assert json.loads(out_msh)["ok"] is True
