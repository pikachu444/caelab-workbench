"""Stage 6/7 Workbench Qt GUI/UX polish regression tests (Refs #152)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import urllib.request
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QLabel,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QSpinBox,
    QWidget,
)
from shiboken6 import isValid

from apps.workbench_qt.cad_connection_editor import CadConnectionEditor
from apps.workbench_qt.main_window import MainWindow
from apps.workbench_qt.project_window import ExternalProgramsDialog, ProjectWindow, SYSTEM_KINDS
from apps.workbench_qt.theme import get_palette, set_theme_mode
from caelab.connections import PROGRAMS, ProgramStatus
from caelab.project import FileReference, ProgramNode
from caelab.workbench import Workbench
from conftest import cantilever_model


def _relative_luminance(hex_color: str) -> float:
    color = QColor(hex_color)
    channels = []
    for c in (color.redF(), color.greenF(), color.blueF()):
        channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast_ratio(fg: str, bg: str) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    assert instance.platformName() == "offscreen"
    if os.name == "nt" and not QFontDatabase.families():
        font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/malgun.ttf"
        if font.is_file():
            QFontDatabase.addApplicationFont(str(font))
    return instance


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(tmp_path / "ui-settings.ini"))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Cancel)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unexpected subprocess"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: pytest.fail("unexpected network"))
    set_theme_mode("dark")
    yield
    set_theme_mode("dark")


def _fake_programs(tmp_path: Path, available_ids: set[str]) -> list[ProgramStatus]:
    exe_dir = tmp_path / "fake_tools"
    exe_dir.mkdir(exist_ok=True)
    result = []
    for spec in PROGRAMS:
        if spec.id in available_ids:
            path = exe_dir / f"{spec.id}.exe"
            path.write_text("stub", encoding="utf-8")
            result.append(ProgramStatus(spec, path=str(path), source="registry"))
        else:
            result.append(ProgramStatus(spec, path=None, reason=f"{spec.name} 실행 파일을 찾지 못했습니다 (PATH)."))
    return result


def test_theme_contrast_ratios_meet_wcag_aa_for_text():
    for mode in ("dark", "light"):
        p = get_palette(mode)
        for surface in ("panel_bg", "card_bg", "surface_bg"):
            assert _contrast_ratio(str(p["text_primary"]), str(p[surface])) >= 7.0
            assert _contrast_ratio(str(p["text_secondary"]), str(p[surface])) >= 5.0
            assert _contrast_ratio(str(p["text_muted"]), str(p[surface])) >= 4.5


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_project_window_narrow_width_has_no_settings_horizontal_overflow(app, tmp_path, monkeypatch, mode):
    set_theme_mode(mode)
    wb = Workbench()
    monkeypatch.setattr(wb, "programs", lambda: _fake_programs(tmp_path, {"freecad", "prepomax", "caelab_prep", "calculix"}))
    window = ProjectWindow(wb)
    try:
        cad = window.add_box("geometry", "freecad")
        prep = window.add_box("preprocessor", "caelab_prep")
        step = tmp_path / "배터리_팩_브라켓_어셈블리.step"
        step.write_text("STEP", encoding="utf-8")
        caeprep = tmp_path / "모듈_충돌_정합메시.caeprep"
        with zipfile.ZipFile(caeprep, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"format": "caelab-prep-project"}))
        rad = tmp_path / "모듈_충돌_어셈블리_0000.rad"
        rad.write_text("/BEGIN\n/END\n", encoding="utf-8")

        assert window.register_file(cad.node_id, step, "output", {"length": "mm"})
        assert window.connect(cad.node_id, prep.node_id, "output")
        assert window.register_file(prep.node_id, caeprep, "document")
        assert window.register_file(prep.node_id, rad, "output", {"length": "mm"})

        window.resize(960, 700)
        window.show()
        window.settings_dock.show()
        window.scene.clearSelection()
        prep.setSelected(True)
        window._selection_changed()
        app.processEvents()

        scroll = window.settings_dock.widget()
        assert isinstance(scroll, QScrollArea)
        assert scroll.horizontalScrollBar().maximum() == 0
        assert window.open_button.isVisible()
        assert window.open_button.width() <= scroll.viewport().width()
        assert window.program_status_badge.text() == "연결됨"
        assert "caelab-mesher" in window.connection_role_label.text()
        assert not window.program_summary.text()
    finally:
        window.run_timer.stop()
        window._dirty = False
        window.close()
        wb.close()
        app.processEvents()


def test_wb09_and_caelab_prep_mesher_status_surfacing(app, tmp_path, monkeypatch):
    wb = Workbench()
    monkeypatch.setattr(wb, "programs", lambda: _fake_programs(tmp_path, {"prepomax", "caelab_prep"}))
    window = ProjectWindow(wb)
    try:
        # 1. Toolbox surfaces both PrePoMax (CalculiX GUI) and CAELab Prep · caelab-mesher
        toolbox_text = "\n".join(f"{t} {s}" for _k, t, s in SYSTEM_KINDS)
        assert "PrePoMax" in toolbox_text and "CalculiX GUI" in toolbox_text
        assert "CAELab Prep" in toolbox_text and "caelab-mesher" in toolbox_text

        # 2. Selecting PrePoMax box surfaces WB-09 role and connected badge
        pre_pmx = window.add_box("preprocessor", "prepomax")
        window.scene.clearSelection()
        pre_pmx.setSelected(True)
        window._selection_changed()
        assert window.program_status_badge.text() == "연결됨"
        assert "WB-09" in window.connection_role_label.text()
        assert "PrePoMax" in window.connection_role_label.text()

        # 3. Selecting CAELab Prep surfaces caelab-mesher integration and keeps document hint
        pre_prep = window.add_box("preprocessor", "caelab_prep")
        window.scene.clearSelection()
        pre_prep.setSelected(True)
        window._selection_changed()
        assert window.program_status_badge.text() == "연결됨"
        assert "caelab-mesher" in window.connection_role_label.text()
        assert "caelab-mesher" in window.document_hint.text()
        assert "따로 등록" in window.document_hint.text()

        # 4. Unconfigured solver shows warning badge
        ccx = window.add_box("analysis", "calculix")
        window.scene.clearSelection()
        ccx.setSelected(True)
        window._selection_changed()
        assert window.program_status_badge.text() == "연결 필요"
        assert "실행 파일" in window.program_summary.text()
    finally:
        window.run_timer.stop()
        window._dirty = False
        window.close()
        wb.close()
        app.processEvents()


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_external_programs_dialog_surfaces_roles_badges_and_env_override(app, tmp_path, monkeypatch, mode):
    set_theme_mode(mode)
    registry = tmp_path / "caelab-install-registry.json"
    registry.write_text(json.dumps({"root": ".", "env": {}, "runtime_env": {}, "programs": {}}), encoding="utf-8")
    statuses = _fake_programs(tmp_path, {"freecad", "prepomax", "caelab_prep"})
    prep_idx = next(i for i, s in enumerate(statuses) if s.spec.id == "caelab_prep")
    statuses[prep_idx] = ProgramStatus(
        statuses[prep_idx].spec,
        path=statuses[prep_idx].path,
        source="environment",
    )
    dlg = ExternalProgramsDialog(registry, statuses)
    try:
        labels = [lbl.text() for lbl in dlg.findChildren(QLabel)]
        joined = "\n".join(labels)
        assert "연결됨 3 /" in joined
        assert "caelab-mesher" in joined
        assert "WB-09" in joined
        assert "시스템 환경변수 우선" in joined
        assert "실행 파일 미지정" in joined
        assert "문제의 원인을 확인하지 못했습니다" not in joined
        assert set(dlg.path_edits) == {spec.id for spec in PROGRAMS if spec.offered()}
    finally:
        dlg.close()
        dlg.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_cad_connection_editor_card_framing_and_semantic_badges(app, mode):
    set_theme_mode(mode)
    editor = CadConnectionEditor()
    try:
        node = ProgramNode("cad-1", "geometry", "freecad")
        node.files["document"] = FileReference("D:/어셈블리/브라켓.FCStd", "rev1")
        statuses = [
            ProgramStatus(spec, path="C:/FreeCAD/FreeCAD.exe" if spec.id == "freecad" else None,
                          reason="" if spec.id == "freecad" else "미설정")
            for spec in PROGRAMS if spec.role == "cad"
        ]
        editor.set_context(node, statuses, document_state="ready", context_epoch=1)
        assert editor.findChild(QFrame, "sectionCard") is not None
        assert editor.document_status.text() == "등록됨"
        assert "실행 파일 확인됨" in editor.program_status.text()
        p = get_palette(mode)
        assert str(p["status_ready_fg"]) in editor.program_status.styleSheet()
        assert str(p["status_ready_fg"]) in editor.document_status.styleSheet()

        editor.set_context(node, statuses, document_state="missing", context_epoch=2)
        assert editor.document_status.text() == "파일 누락"
        assert str(p["status_error_fg"]) in editor.document_status.styleSheet()
    finally:
        if isValid(editor):
            editor.close()
            editor.deleteLater()
        app.processEvents()


def test_main_window_props_card_stays_display_only(app):
    window = MainWindow()
    try:
        window.set_model(cantilever_model())
        assert isinstance(window.props_form_holder, QFrame)
        assert window.props_form_holder.objectName() == "sectionCard"
        assert window.props_title.objectName() == "cardTitle"
        edit_widgets = (QLineEdit, QDoubleSpinBox, QSpinBox, QCheckBox, QComboBox)
        for path in ("model", "materials[0]", "loads[0]", "bcs[0]", "mesh", "steps[0]"):
            assert window.select_path(path)
            assert not [w for w in window.props_panel.findChildren(QWidget) if isinstance(w, edit_widgets)]
        window.theme_action.trigger()
        assert window.theme_action.text() == "다크 모드"
    finally:
        window.close()
        app.processEvents()
