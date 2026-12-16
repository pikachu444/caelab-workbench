"""Installer manifest integrity + engine behavior (no network).

The manifest is the design contract of the install helper: versions,
official URLs, sizes and licenses notes were verified against the
manual installs on the dev machine. These tests pin the parts that
must not silently rot (a missing size, an unmarked Windows entry, a
manual entry that suddenly grows a URL).
"""

from __future__ import annotations

import io
import json
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from caelab.solvers.installer.engine import (
    STATUS_ALREADY,
    STATUS_INSTALLED,
    STATUS_SKIPPED_MANUAL,
    STATUS_NOT_IMPLEMENTED,
    InstallError,
    Installer,
    load_manifest,
)

EXPECTED_IDS = {
    "freecad", "gmsh", "calculix", "paraview",
    "salome", "codeaster", "opencourant", "fenicsx",
}
LINUX_METHODS = {"archive", "appimage", "micromamba", "manual"}


def test_manifest_covers_all_programs():
    manifest = load_manifest()
    ids = {p["id"] for p in manifest["programs"]}
    assert ids == EXPECTED_IDS
    for prog in manifest["programs"]:
        assert prog["env_var"].startswith("CAELAB_")
        assert prog["version"]


def test_manifest_linux_entries_are_actionable():
    manifest = load_manifest()
    for prog in manifest["programs"]:
        entry = prog["platforms"]["linux"]
        assert entry["method"] in LINUX_METHODS, prog["id"]
        assert entry["executable"], prog["id"]
        if entry["method"] in ("archive", "appimage"):
            assert entry["url"].startswith("https://"), prog["id"]
            assert entry["size"] > 0, prog["id"]
        if entry["method"] == "micromamba":
            assert entry["specs"], prog["id"]
        if entry["method"] == "manual":
            # Manual entries must explain themselves and carry no URL
            # the engine could try to fetch behind the user's back.
            assert "url" not in entry, prog["id"]
            assert entry["manual_reason"], prog["id"]


def test_manifest_windows_entries_marked_unverified():
    manifest = load_manifest()
    for prog in manifest["programs"]:
        win = prog["platforms"]["windows"]
        assert win.get("status") == "unverified-windows", prog["id"]


@pytest.fixture
def linux_installer_host(monkeypatch):
    """Exercise Linux package logic with local fixtures on either test host."""
    monkeypatch.setattr("caelab.solvers.installer.engine.host_platform", lambda: "linux")


@pytest.mark.skipif(sys.platform == "win32", reason="Linux-specific installer entry: Code_Aster Apptainer wrapper and manual-skip logic require Linux paths")
def test_manual_entry_skips_with_reason(tmp_path, linux_installer_host):
    installer = Installer(tmp_path)
    results = installer.install(only=["codeaster"])
    assert len(results) == 1
    assert results[0].status == STATUS_SKIPPED_MANUAL
    assert "signed URL" in results[0].detail
    registry = json.loads((tmp_path / "caelab-install-registry.json").read_text(encoding="utf-8"))
    assert registry["programs"]["codeaster"]["status"] == STATUS_SKIPPED_MANUAL
    assert "CAELAB_CODEASTER" not in registry["env"]


@pytest.mark.skipif(sys.platform == "win32", reason="Linux-specific installer entry: Code_Aster SIF placement and Apptainer wrapper script generation require Linux")
def test_manual_entry_registers_placed_file(tmp_path, linux_installer_host):
    entry_file = tmp_path / "codeaster" / "salome_meca-lgpl-2025.1.0-1-20251026-scibian-12.sif"
    entry_file.parent.mkdir(parents=True)
    manifest = load_manifest()
    size = next(p for p in manifest["programs"] if p["id"] == "codeaster")["platforms"]["linux"]["size"]
    with open(entry_file, "wb") as fh:
        fh.truncate(size)  # sparse stand-in with the exact byte count
    installer = Installer(tmp_path)
    results = installer.install(only=["codeaster"])
    assert results[0].status == STATUS_INSTALLED
    wrapper = tmp_path / "codeaster" / "run_aster_sif.sh"
    assert wrapper.exists()
    assert "apptainer exec" in wrapper.read_text(encoding="utf-8")
    registry = json.loads((tmp_path / "caelab-install-registry.json").read_text(encoding="utf-8"))
    assert registry["env"]["CAELAB_CODEASTER"] == str(wrapper)


def _tiny_manifest(archive: Path, size: int) -> dict:
    return {
        "schema": 1,
        "bootstrap": {"micromamba": {"linux": {
            "url": "https://example.invalid/mm.tar.bz2",
            "executable": "bin/micromamba"}}},
        "programs": [{
            "id": "tiny", "name": "Tiny", "version": "1.0",
            "env_var": "CAELAB_TINY", "role": "solver",
            "platforms": {"linux": {
                "method": "archive", "url": archive.as_uri(),
                "size": size, "target_dir": "tinydir",
                "executable": "tinydir/bin/tool"}},
        }],
    }


@pytest.mark.skipif(sys.platform == "win32", reason="Linux-specific installer entry: archive extraction with chmod +x and registry env registration require Linux paths")
def test_archive_install_and_idempotency(tmp_path, linux_installer_host):
    tmp_path = tmp_path / "설치 경로"
    tmp_path.mkdir()
    tarball = tmp_path / "tiny.tar.gz"
    with tarfile.open(tarball, "w:gz") as tf:
        data = b"#!/bin/sh\necho tiny 1.0\n"
        info = tarfile.TarInfo("bin/tool")
        info.size = len(data)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(data))
    installer = Installer(tmp_path / "root", manifest=_tiny_manifest(tarball, tarball.stat().st_size))
    first = installer.install()
    assert first[0].status == STATUS_INSTALLED
    tool = tmp_path / "root" / "tinydir" / "bin" / "tool"
    assert tool.exists()
    registry = json.loads((tmp_path / "root" / "caelab-install-registry.json").read_text(encoding="utf-8"))
    assert registry["env"]["CAELAB_TINY"] == str(tool)
    second = Installer(tmp_path / "root", manifest=_tiny_manifest(tarball, tarball.stat().st_size)).install()
    assert second[0].status == STATUS_ALREADY


def test_windows_unpack_uses_unicode_paths_and_filters_entries(tmp_path, monkeypatch):
    from caelab.solvers.installer import engine

    monkeypatch.setattr(engine, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(engine.shutil, "which", lambda name: pytest.fail("system tar on Windows"))
    archive = tmp_path / "해석 프로그램.tar"
    destination = tmp_path / "설치 경로"
    installer = Installer(tmp_path)
    with tarfile.open(archive, "w") as tf:
        tf.addfile(tarfile.TarInfo("도구/예제.inp"))
    installer._unpack(archive, destination)
    assert (destination / "도구/예제.inp").is_file()

    with tarfile.open(archive, "w") as tf:
        tf.addfile(tarfile.TarInfo("../outside"))
    with pytest.raises(tarfile.FilterError):
        installer._unpack(archive, destination)
    assert not (tmp_path / "outside").exists()
    monkeypatch.delattr(tarfile, "data_filter")
    with pytest.raises(InstallError, match="data_filter"):
        installer._unpack(archive, destination)


def test_windows_request_is_not_install_success(tmp_path, monkeypatch, capsys):
    from caelab.solvers.installer import cli

    def forbidden(*args, **kwargs):
        pytest.fail("a Windows metadata entry must not start installation")

    monkeypatch.setattr("caelab.solvers.installer.engine.subprocess.run", forbidden)
    monkeypatch.setattr(Installer, "download", forbidden)
    root = tmp_path / "not-created"
    results = Installer(root, platform="windows").install()
    assert results and all(r.status == STATUS_NOT_IMPLEMENTED for r in results)
    assert not root.exists()
    assert cli.main(["install", "--platform", "windows", "--root", str(root)]) == 1
    output = capsys.readouterr().out
    assert "not-implemented" in output
    assert "registry:" not in output


def test_windows_host_does_not_default_to_linux_packages(tmp_path, monkeypatch):
    from caelab.solvers.installer import cli

    monkeypatch.setattr("caelab.solvers.installer.engine.sys.platform", "win32")
    root = tmp_path / "not-created"
    assert Installer(root).platform == "windows"
    assert cli.main(["install", "--root", str(root)]) == 1
    assert cli.main(["install", "--platform", "linux", "--root", str(root)]) == 1
    assert cli.main(["verify", "--root", str(root)]) == 1
    assert not root.exists()


def test_manual_install_and_empty_verify_are_incomplete(tmp_path):
    from caelab.solvers.installer import cli

    assert cli.main(["install", "--root", str(tmp_path), "--only", "codeaster"]) == 1
    assert cli.main(["verify", "--root", str(tmp_path)]) == 1


def test_windows_listing_explains_runtime_and_installation(capsys):
    from caelab.solvers.installer import cli

    assert cli.main(["list", "--platform", "windows"]) == 0
    output = capsys.readouterr().out
    assert "installer_support: not-implemented" in output
    assert "execution_environment: wsl2" in output
