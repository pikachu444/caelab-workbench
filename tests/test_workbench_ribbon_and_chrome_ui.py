"""Phase UI-1 & UI-2 Workbench engineering chrome & 8-mode hub ribbon tests (Refs #154)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace
import urllib.request

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTabBar,
    QToolBar,
    QToolButton,
)
from shiboken6 import isValid

from apps.workbench_qt.cad_connection_editor import CadConnectionEditor
from apps.workbench_qt.icons import icon
from apps.workbench_qt.project_window import (
    ExternalProgramsDialog,
    ProjectWindow,
    RIBBON_MODES,
    SystemDiagnosticsDialog,
)
from apps.workbench_qt.theme import build_stylesheet, current_theme_mode, get_palette, set_theme_mode, status_badge_style
from caelab.connections import PROGRAMS, ProgramStatus
from caelab.project import FileReference, ProgramNode
from caelab.workbench import Workbench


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


def test_engineering_chrome_tokens_use_2px_radius_and_theme_reactive_icons(app):
    for mode in ("dark", "light"):
        qss = build_stylesheet(mode)
        assert "font-size: 12px;" in qss
        assert "border-radius: 2px;" in qss
        assert "border-radius: 0px;" in qss
        assert "QCheckBox::indicator:checked" in qss
        assert "QComboBox::down-arrow" in qss
        assert "1.5px solid" not in qss
        radii = [int(m) for m in re.findall(r"border-radius:\s*(\d+)px", qss)]
        assert radii and max(radii) <= 2
        badge = status_badge_style("ready", mode)
        assert "border-radius: 2px;" in badge

    for name in (
        "new", "open", "save", "save_as", "connect", "disconnect", "remove", "restore",
        "refresh", "mdo", "diagnostics", "units", "import", "viewer", "settings", "theme", "history",
    ):
        dark_icon = icon(name, "dark")
        light_icon = icon(name, "light")
        assert not dark_icon.isNull() and not light_icon.isNull()
        assert dark_icon.pixmap(QSize(16, 16)).toImage() != light_icon.pixmap(QSize(16, 16)).toImage()


def test_cad_connection_editor_starts_at_cursor_zero_with_full_tooltip(app):
    editor = CadConnectionEditor()
    try:
        long_path = "D:/엔지니어링_프로젝트/2026_배터리팩_해석/CAD_원본/배터리_팩_브라켓_최종_어셈블리.FCStd"
        node = ProgramNode("cad-1", "geometry", "freecad")
        node.files["document"] = FileReference(long_path, "rev-1")
        statuses = [
            ProgramStatus(spec, path="C:/FreeCAD/FreeCAD.exe" if spec.id == "freecad" else None,
                          reason="" if spec.id == "freecad" else "미설정")
            for spec in PROGRAMS if spec.role == "cad"
        ]
        editor.resize(260, 340)
        editor.show()
        editor.set_context(node, statuses, document_state="ready", context_epoch=1)
        app.processEvents()

        assert editor.document_path.text() == long_path
        assert editor.document_path.toolTip() == long_path
        assert editor.document_path.cursorPosition() == 0
        assert "배터리_팩_브라켓" in editor.document_filename.text() or editor.document_filename.toolTip() == long_path
    finally:
        if isValid(editor):
            editor.close()
            editor.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_project_window_ribbon_compact_chrome_and_narrow_fit(app, tmp_path, monkeypatch, mode):
    set_theme_mode(mode)
    wb = Workbench()
    monkeypatch.setattr(wb, "programs", lambda: _fake_programs(tmp_path, {"freecad", "caelab_prep", "calculix"}))
    window = ProjectWindow(wb)
    try:
        assert current_theme_mode() == mode
        cad = window.add_box("geometry", "freecad")
        prep = window.add_box("preprocessor", "caelab_prep")
        step = tmp_path / "배터리_팩_브라켓.step"
        step.write_text("STEP", encoding="utf-8")
        rad = tmp_path / "모듈_0000.rad"
        rad.write_text("/BEGIN\n/END\n", encoding="utf-8")
        assert window.register_file(cad.node_id, step, "output", {"length": "mm"})
        assert window.connect(cad.node_id, prep.node_id, "output")
        assert window.register_file(prep.node_id, rad, "output", {"length": "mm"})

        window.resize(960, 700)
        window.show()
        window.settings_dock.show()
        window.scene.clearSelection()
        prep.setSelected(True)
        window._selection_changed()
        app.processEvents()

        # Header height below menuBar stays <= 62px
        top_bar = window.findChild(QToolBar, "workbenchTopBar")
        ctx_bar = window.findChild(QToolBar, "workbenchContextBar")
        ribbon_tabs = window.findChild(QTabBar, "workbenchRibbonTabs")
        assert top_bar is not None and ctx_bar is not None and ribbon_tabs is not None
        assert top_bar.height() + ctx_bar.height() <= 62

        # All 8 ribbon modes expose non-empty, icon-equipped actions
        assert ribbon_tabs.count() == 8
        assert [ribbon_tabs.tabText(i) for i in range(8)] == [label for _k, label, _ic in RIBBON_MODES]
        for idx in range(ribbon_tabs.count()):
            ribbon_tabs.setCurrentIndex(idx)
            app.processEvents()
            visible_actions = [a for a in ctx_bar.actions() if not a.isSeparator()]
            assert visible_actions, f"Ribbon mode {idx} has no actions"
            for act in visible_actions:
                btn = ctx_bar.widgetForAction(act)
                assert isinstance(btn, QToolButton)
                assert not btn.icon().isNull(), f"Missing icon on {btn.text()} in tab {idx}"
                assert btn.height() <= 28

        # Switch back to project tab and inspect control heights + narrow dock fit
        ribbon_tabs.setCurrentIndex(0)
        app.processEvents()
        for btn in window.settings_body.findChildren(QPushButton):
            if btn.isVisible():
                assert btn.height() <= 28
        for edit in window.settings_body.findChildren(QLineEdit):
            if edit.isVisible():
                assert edit.height() <= 28
        assert window.input_more_button.objectName() == "inputMoreButton"
        assert not window.input_more_button.icon().isNull()
        assert window.output_button.text() == "파일 변경…"
        assert window.output_units_button.text() == "변경…"

        scroll = window.settings_dock.widget()
        assert isinstance(scroll, QScrollArea)
        assert scroll.horizontalScrollBar().maximum() == 0

        # Theme toggle button switches mode live
        expected_next = "light" if mode == "dark" else "dark"
        window.theme_toggle_button.click()
        app.processEvents()
        assert current_theme_mode() == expected_next
    finally:
        window.run_timer.stop()
        window._dirty = False
        window.close()
        wb.close()
        app.processEvents()


def test_ribbon_promotes_hub_launchers_and_diagnostics_hook(app, tmp_path, monkeypatch):
    registry_path = tmp_path / "caelab-install-registry.json"
    monkeypatch.setenv("CAELAB_INSTALL_REGISTRY", str(registry_path))
    wb = Workbench(registry_path=registry_path)
    monkeypatch.setattr(wb, "programs", lambda: _fake_programs(tmp_path, {"freecad", "caelab_prep", "calculix"}))
    window = ProjectWindow(wb)
    try:
        window.resize(1440, 900)
        window.show()
        app.processEvents()

        ctx_bar = window.findChild(QToolBar, "workbenchContextBar")
        assert ctx_bar is not None
        bar_actions = set(ctx_bar.actions())
        for promoted in (
            window.material_study_action,
            window.optimization_action,
            window.model_viewer_action,
            window.program_settings_action,
            window.diagnostics_action,
        ):
            assert promoted in bar_actions
            assert not promoted.icon().isNull()

        # 1. Material Study directly from ribbon action
        pytest.importorskip("pyvisco")
        window.material_study_action.trigger()
        app.processEvents()
        assert len(window._material_study_windows) == 1
        window._material_study_windows[0].close()
        app.processEvents()

        # 2. MDO Studio launch hook directly from ribbon action
        mdo_calls = []
        monkeypatch.setattr(
            wb,
            "launch_mdo_studio",
            lambda **kwargs: mdo_calls.append(kwargs) or SimpleNamespace(state="opened", error=""),
        )
        window.optimization_action.trigger()
        assert len(mdo_calls) == 1

        # 3. Auxiliary ModelViewer directly from ribbon action
        window.model_viewer_action.trigger()
        app.processEvents()
        assert len(window._model_viewers) == 1
        window._model_viewers[0].close()
        app.processEvents()

        # 4. ExternalProgramsDialog directly from ribbon action
        seen_dialogs = []
        critical_errors = []
        monkeypatch.setattr(
            QMessageBox,
            "critical",
            lambda _parent, title, text, *args, **kwargs: critical_errors.append((title, text)),
        )
        monkeypatch.setattr(
            ExternalProgramsDialog,
            "exec",
            lambda self: seen_dialogs.append(type(self).__name__) or QDialog.Rejected,
        )
        window.program_settings_action.trigger()
        assert critical_errors == []
        assert "ExternalProgramsDialog" in seen_dialogs

        # 5. SystemDiagnosticsDialog + bundle_diagnostics runner hook directly from ribbon action
        diag_calls = []

        def fake_invoke(output_dir: Path) -> int:
            diag_calls.append(output_dir)
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "diagnostics.json").write_text(
                json.dumps({"status": "passed", "elapsed_s": 0.42, "checks": {"qt_paint_and_png": True}}),
                encoding="utf-8",
            )
            return 0

        monkeypatch.setattr(window, "_invoke_bundle_diagnostics", fake_invoke)
        window.diagnostics_action.trigger()
        app.processEvents()
        assert len(window._diagnostics_windows) == 1
        dlg = window._diagnostics_windows[0]
        assert isinstance(dlg, SystemDiagnosticsDialog)
        dlg.run_smoke_button.click()
        app.processEvents()
        assert len(diag_calls) == 1
        assert "passed" in dlg.report_view.toPlainText()
        assert "스모크 진단: passed" in dlg.status_badge.text()
        dlg.close()
        app.processEvents()
    finally:
        window.run_timer.stop()
        window._dirty = False
        window.close()
        wb.close()
        app.processEvents()
