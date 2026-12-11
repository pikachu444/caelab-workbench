"""WB-13: programs that cannot run are not offered, saved projects still open."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import subprocess
import urllib.request

import pytest
pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox
from shiboken6 import isValid

from apps.workbench_qt.project_window import ExternalProgramsDialog, ProjectWindow
from caelab.connections import PROGRAMS, host_platform


def _spec(program_id):
    return next(spec for spec in PROGRAMS if spec.id == program_id)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, monkeypatch, tmp_path):
    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(tmp_path / "ui-settings.ini"))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Cancel)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unexpected launch"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: pytest.fail("unexpected network"))
    instance = ProjectWindow()
    yield instance
    if isValid(instance):
        instance._dirty = False
        instance.close()


def _choices(window, box):
    window.scene.clearSelection()
    box.setSelected(True)
    combo = window.program_choice
    return [combo.itemData(index) for index in range(combo.count())]


def test_offer_policy_per_host():
    for program_id in ("salome", "fenicsx"):
        assert not _spec(program_id).offered("windows") and not _spec(program_id).offered("linux")
    assert _spec("codeaster").offered("linux") and not _spec("codeaster").offered("windows")
    for program_id in ("calculix", "opencourant", "prepomax", "paraview", "gmsh", "caelab_prep"):
        assert _spec(program_id).offered("windows") and _spec(program_id).offered("linux")
    # LS-DYNA has an adapter but no verified executable, so it is not a program.
    assert all(spec.id != "lsdyna" for spec in PROGRAMS)


def test_new_boxes_offer_only_runnable_programs(window):
    solvers = _choices(window, window.add_box("analysis"))
    assert "calculix" in solvers and "opencourant" in solvers
    assert "fenicsx" not in solvers
    assert ("codeaster" in solvers) == (host_platform() == "linux")
    preprocessors = _choices(window, window.add_box("preprocessor"))
    assert "prepomax" in preprocessors and "caelab_prep" in preprocessors
    assert "salome" not in preprocessors


@pytest.mark.parametrize("kind,program_id,label", [
    ("preprocessor", "salome", "Salome"),
    ("analysis", "fenicsx", "FEniCSx"),
    ("analysis", "codeaster", "Code_Aster"),
])
def test_saved_project_keeps_hidden_program(window, tmp_path, kind, program_id, label):
    box = window.add_box(kind, program_id)
    saved = tmp_path / "project.json"
    assert window.save_project(saved)
    assert window.open_project(saved)
    box = window.boxes[box.node_id]
    choices = _choices(window, box)
    assert window.project.nodes[box.node_id].program_id == program_id
    assert window.program_choice.currentData() == program_id
    assert window.program_choice.currentText() == label
    assert choices.count(program_id) == 1


def test_path_dialog_hides_unrunnable_programs_unless_configured(app, tmp_path):
    from caelab.connections import ProgramStatus

    registry = tmp_path / "programs.json"
    statuses = [ProgramStatus(spec) for spec in PROGRAMS]
    dialog = ExternalProgramsDialog(registry, statuses)
    try:
        assert "salome" not in dialog.path_edits and "fenicsx" not in dialog.path_edits
        assert ("codeaster" in dialog.path_edits) == (host_platform() == "linux")
        assert "calculix" in dialog.path_edits and "opencourant" in dialog.path_edits
    finally:
        dialog.deleteLater()
    registry.write_text('{"programs": {"salome": {"path": "C:/SALOME/run_salome.bat"}, '
                        '"calculix": {"path": "C:/ccx/ccx.exe"}}}', encoding="utf-8")
    dialog = ExternalProgramsDialog(registry, statuses)
    try:
        assert "salome" not in dialog.path_edits
        dialog.path_edits["calculix"].setText("C:/ccx2/ccx.exe")
        dialog.accept()
    finally:
        dialog.deleteLater()
    stored = json.loads(registry.read_text(encoding="utf-8"))
    # The hidden program's stored path survives a save of the visible rows.
    assert stored["programs"]["salome"]["path"] == "C:/SALOME/run_salome.bat"
