"""Drive real Qt events while a modal trace reader verifies the selected turn."""
import time

from PySide6.QtWidgets import QApplication

from timeout_helpers import scaled_timeout


def wait_for_trace(dialog):
    deadline = time.monotonic() + scaled_timeout(5)
    while dialog.property("trace_loading") and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    assert not dialog.property("trace_loading"), "Trace verification did not complete"


def dispose_closed_window(window):
    """Deliver just this owner's deferred delete, leaving other windows alone."""
    from PySide6.QtCore import QEvent
    from shiboken6 import isValid

    assert window._closed and not window.timer.isActive()
    window.deleteLater()
    QApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
    assert not isValid(window)
