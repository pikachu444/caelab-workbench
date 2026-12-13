import os
from pathlib import Path

import pytest

from timeout_helpers import scaled_timeout

pytest_plugins = ("pytester",)
ROOT = Path(__file__).resolve().parents[1]


def test_modal_guard(pytester, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    pythonpath = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", str(ROOT), prepend=os.pathsep if pythonpath else None)
    pytester.makeconftest((ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
    pytester.makepyfile(
        '''
        import sys

        import pytest


        def test_first_qt_import_and_modal_returns():
            assert "PySide6.QtWidgets" not in sys.modules
            from PySide6.QtWidgets import QApplication, QMessageBox

            app = QApplication([])
            for kind in ("warning", "critical", "information", "question", "about"):
                assert getattr(QMessageBox, kind)(None, kind + " title", kind + " text") == QMessageBox.Ok
            QMessageBox.aboutQt(None, "aboutQt title")

            box = QMessageBox()
            box.setWindowTitle("exec title")
            box.setText("exec text")
            assert box.exec() == 0


        def test_modal_before_skip_fails():
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.warning(None, "skip title", "skip text")
            pytest.skip("masked by modal")


        @pytest.fixture
        def skip_in_setup_after_modal():
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.warning(None, "setup skip title", "setup skip text")
            pytest.skip("masked in fixture setup")


        def test_modal_before_setup_skip_fails(skip_in_setup_after_modal):
            pass


        def test_teardown_modal_preserves_details(request):
            from PySide6.QtWidgets import QMessageBox

            request.addfinalizer(lambda: QMessageBox.critical(None, "teardown title", "teardown text"))
            assert False, "teardown caller failure"


        def test_mock_takes_precedence(monkeypatch):
            from PySide6.QtWidgets import QMessageBox

            calls = []

            def answer(parent, title, text):
                calls.append((parent, title, text))
                return QMessageBox.Yes

            monkeypatch.setattr(QMessageBox, "warning", answer)
            assert QMessageBox.warning(None, "expected title", "expected text") == QMessageBox.Yes
            assert calls == [(None, "expected title", "expected text")]


        def test_polling_save_failure(monkeypatch):
            from PySide6.QtWidgets import QApplication
            from apps.workbench_qt.material_study import MaterialStudyWindow

            app = QApplication.instance() or QApplication([])
            window = MaterialStudyWindow()

            def fail_to_save(*args, **kwargs):
                raise OSError("confirmation save failed")

            monkeypatch.setattr(window.service, "evaluate", fail_to_save)
            try:
                window.on_confirm_holdout()
                assert window.wait_for_idle(timeout=3)
                assert "confirmation save failed" in window.status_bar.currentMessage()
            finally:
                window.close()


        def test_original_assertion_is_preserved():
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.warning(None, "secondary title", "secondary text")
            assert False, "original failure"


        @pytest.mark.allow_qmessagebox
        def test_explicitly_allowed_dialog():
            from PySide6.QtCore import QTimer
            from PySide6.QtWidgets import QApplication, QMessageBox

            app = QApplication.instance() or QApplication([])
            closed = []

            def close_dialog():
                box = app.activeModalWidget()
                if isinstance(box, QMessageBox):
                    closed.append(box.text())
                    box.accept()

            QTimer.singleShot(0, close_dialog)
            QMessageBox.information(None, "allowed", "real dialog")
            assert closed == ["real dialog"]
        '''
    )

    result = pytester.runpytest_subprocess("-q", "--basetemp", pytester.path / "tmp", timeout=scaled_timeout(60))

    result.assert_outcomes(passed=4, failed=3, errors=4)
    output = result.stdout.str()
    for kind in ("warning", "critical", "information", "question", "about", "exec"):
        assert f"QMessageBox.{kind}('{kind} title'): {kind} text" in output
    assert "QMessageBox.aboutQt('aboutQt title'): " in output
    assert "QMessageBox.warning('skip title'): skip text" in output
    assert "QMessageBox.warning('setup skip title'): setup skip text" in output
    assert "AssertionError: teardown caller failure" in output
    assert "QMessageBox.critical('teardown title'): teardown text" in output
    assert "QMessageBox.warning('보류 시험 최종 확인'): confirmation save failed" in output
    assert "AssertionError: original failure" in output
    assert "QMessageBox.warning('secondary title'): secondary text" in output
