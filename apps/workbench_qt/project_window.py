"""Project window — the parent screen, modelled on ANSYS Workbench.

The workbench is a launcher/integration shell: independent systems
(geometry in FreeCAD, meshing, a solver run, results in ParaView, an
expert discussion) appear as boxes on a project schematic. Boxes are
connected through selected native files. Double-clicking assigns missing
input or opens the independent program. The CalculiX box opens a separate input and
execution window; recorded runs can be inspected from this project.
"""

from __future__ import annotations

from contextlib import contextmanager
from html import escape
from os.path import normcase
from pathlib import Path
import math
import errno
import heapq
import json
import os
import re
import subprocess
import sys
import tempfile

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QFont, QIcon, QKeySequence, QPainter, QPainterPath, QPainterPathStroker, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QDockWidget,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QTabBar,
    QTextEdit,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from caelab.connections import configured_program_paths, save_program_paths
from caelab.workbench import Workbench

from .cad_connection_editor import CadConnectionEditor
from .desktop_entry import default_install_registry_path
from .icons import icon
from .theme import (
    build_stylesheet, current_theme_mode, current_ui_language, get_palette,
    register_theme_listener, status_badge_style, theme_toggle_label, toggle_theme_mode,
)


@contextmanager
def _child_ui_environment(*, theme_mode: str, language: str):
    """Pass current theme and UI language to child GUI processes without polluting parent os.environ."""
    updates = {
        "CAELAB_THEME_MODE": theme_mode,
        "CAELAB_UI_LANGUAGE": language,
    }
    previous = {key: os.environ.get(key) for key in updates}
    os.environ.update(updates)
    try:
        yield
    finally:
        for key, old_val in previous.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val

_KIND_ICONS = {"geometry": "geometry", "preprocessor": "mesh", "mesh": "mesh", "analysis": "solver",
               "results": "result", "expert": "expert", "research": "material"}

RIBBON_MODES: list[tuple[str, str, str]] = [
    ("project", "프로젝트", "project"),
    ("prep_cad", "전처리·CAD 연결", "cad"),
    ("analysis", "해석 실행·모니터", "run_monitor"),
    ("results", "결과·후처리", "post"),
    ("material", "재료 연구실", "material"),
    ("mdo", "MDO 스튜디오", "mdo"),
    ("expert", "전문가 자문", "expert"),
    ("diagnostics", "시스템 진단", "diagnostics"),
]

SYSTEM_KINDS = [
    ("geometry", "FreeCAD", "CAD 형상 설계·STEP 내보내기"),
    ("preprocessor", "PrePoMax", "CalculiX GUI 전후처리 (.pmx · .inp)"),
    ("preprocessor", "CAELab Prep", "RAD 전처리 · caelab-mesher 메시"),
    ("mesh", "Gmsh", "보조 메시 작성"),
    ("analysis", "CalculiX", "구조 해석 (.inp)"),
    ("analysis", "OpenCourant", "명시적 동해석 (.rad)"),
    ("results", "ParaView", "결과 후처리"),
    ("research", "재료 연구실", "실험 CSV 보정 · 물성 카드/적용"),
    ("expert", "전문가", "근거 기반 공학 논의"),
]
_SYSTEM_PROGRAM_IDS = {
    "CAELab Prep": "caelab_prep",
    "OpenCourant": "opencourant",
    "재료 연구실": "caelab_material_study",
}
_KIND_CATEGORIES = {
    "geometry": "CAD", "preprocessor": "전처리", "mesh": "메시", "analysis": "솔버",
    "results": "후처리", "research": "재료 연구", "expert": "공학 논의",
}
_ROLE_TAG_LABELS = {
    "cad": "형상 · CAD",
    "preprocessor": "전처리기",
    "mesh": "메시",
    "solver": "솔버",
    "postprocessor": "후처리",
}
_CONNECTION_ROLE_SUMMARIES = {
    "freecad": "FreeCAD · CAD 원본(.FCStd) 편집 및 STEP 형상 교환",
    "solidcraft": "SolidCraft · CAD 원본(.sc/.solidcraft) 연결",
    "cadcraft": "CADCraft · 2D 도면(.dxf/.dwg/.dwt) 연결",
    "prepomax": "PrePoMax · CalculiX GUI 전후처리 연결 (WB-09)",
    "caelab_prep": "CAELab Prep · caelab-mesher 통합 RAD 전처리·메시 연결",
    "salome": "Salome · Code_Aster 전처리기 (연결 미구현)",
    "gmsh": "Gmsh · 보조 형상·메시 도구 (솔버 덱 전체 구성은 전처리기 사용)",
    "calculix": "CalculiX · 구조 해석 솔버(.inp) 실행 연결",
    "opencourant": "OpenCourant · 명시적 동해석(.rad) 솔버 실행 연결",
    "paraview": "ParaView · 결과 후처리 뷰어(.pvd/.vtu) 연결",
    "opencourant_rp": "OpenCourantRP · 외부 후처리 연동 슬롯",
    "caelab_material_study": "내장 재료 연구실 · 실험 CSV 보정 및 물성 카드",
    "expert": "내장 전문가 논의 · 해석 근거 검토",
}
STATE_COLORS = {
    "unavailable": "#c9ced4",
    "needs_input": "#c9ced4",
    "ready": "#7fb2e5",
    "running": "#f2b134",
    "done": "#3d9d63",
    "failed": "#d64545",
    "changed": "#c28422",
    "missing": "#d64545",
    "stale": "#c28422",
    "opened": "#7fb2e5",
    "queued": "#f2b134", "preparing": "#f2b134", "completed": "#7fb2e5",
    "cancelled": "#c28422", "interrupted": "#c28422",
}
STATE_LABELS = {
    "unavailable": "연결 미구현",
    "needs_input": "입력 필요",
    "ready": "준비됨",
    "running": "실행 중",
    "done": "최신",
    "failed": "실패",
    "changed": "원본 변경됨",
    "missing": "파일 누락",
    "stale": "파일 갱신 필요",
    "opened": "열기 요청 전달",
    "queued": "대기", "preparing": "입력 보존 중", "completed": "프로세스 종료",
    "cancelled": "취소됨", "interrupted": "중단됨",
}
BOX_W, BOX_H = 210, 98


class SchematicView(QGraphicsView):
    """Notify the fixed view controls whenever the scene transform changes."""

    scaleChanged = Signal()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._layout_scroll = None
        self._window_size = None
        self._resizing = False
        for bar in (self.horizontalScrollBar(), self.verticalScrollBar()):
            bar.valueChanged.connect(self._remember_scroll)

    def _remember_scroll(self, *_):
        if not self._resizing:
            self._layout_scroll = (self.horizontalScrollBar().value(), self.verticalScrollBar().value())

    def drawBackground(self, painter, rect):
        window = getattr(self, "_owner_window", None)
        p = get_palette(getattr(window, "_theme_mode", None))
        painter.fillRect(rect, QColor(str(p["canvas_bg"])))
        scale = max(0.01, painter.worldTransform().m11())
        minor, major = 20, 100
        while major * scale < 24.0:
            major *= 2
            minor *= 2
        draw_minor = (minor * scale) >= 6.0
        major_pen = QPen(QColor(str(p["canvas_grid_major"])), 1)
        minor_pen = QPen(QColor(str(p["canvas_grid_minor"])), 1.5)
        step = minor if draw_minor else major
        for x in range(int(math.floor(rect.left() / step) * step), int(math.ceil(rect.right())), step):
            for y in range(int(math.floor(rect.top() / step) * step), int(math.ceil(rect.bottom())), step):
                if x % major == 0 and y % major == 0:
                    painter.setPen(major_pen)
                    painter.drawLine(x - 3, y, x + 3, y)
                    painter.drawLine(x, y - 3, x, y + 3)
                elif draw_minor:
                    painter.setPen(minor_pen)
                    painter.drawPoint(x, y)

    def drawForeground(self, painter, rect):
        window = getattr(self, "_owner_window", None)
        vp = self.viewport()
        if (window is None or not window.empty_hint.isVisible() or window.boxes
                or vp.width() < 380 or vp.height() < 220):
            return
        # Replace the legacy hint visually without changing its scene geometry or visibility.
        painter.save()
        painter.setClipRect(window.empty_hint.sceneBoundingRect())
        self.drawBackground(painter, window.empty_hint.sceneBoundingRect())
        painter.restore()
        p = get_palette(getattr(window, "_theme_mode", None))
        card_w, card_h = min(460, vp.width() - 48), 146
        x = (vp.width() - card_w) // 2
        y = min(max(96, (vp.height() - card_h) // 2), vp.height() - card_h - 12)
        if hasattr(self, 'controls'):
            y = max(12, min(y, self.controls.geometry().top() - card_h - 12))
        painter.save()
        painter.resetTransform()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor(str(p["card_bg"])))
        painter.setPen(QPen(QColor(str(p["border"])), 1.0))
        painter.drawRoundedRect(QRectF(x, y, card_w, card_h), 2, 2)
        painter.setFont(_box_font(11, bold=True))
        painter.setPen(QColor(str(p["text_primary"])))
        painter.drawText(QRectF(x + 18, y + 12, card_w - 36, 24), Qt.AlignVCenter,
                         "CAELAB 프로젝트 시작하기")
        steps = (
            "'프로그램 추가'로 상자를 만들고 CAD·입력 파일을 지정하세요.",
            "파일의 길이·힘·응력 단위(mm, N, MPa 등)를 확인하세요.",
            "상자를 연결하고 열어 전용 프로그램에서 작업하세요.",
        )
        painter.setFont(_box_font(9.5))
        for idx, text in enumerate(steps):
            row_y = y + 43 + idx * 32
            painter.setPen(QColor(str(p["accent"])))
            painter.drawText(QRectF(x + 18, row_y, 18, 28), Qt.AlignTop, str(idx + 1))
            painter.setPen(QColor(str(p["text_secondary"])))
            painter.drawText(QRectF(x + 40, row_y, card_w - 56, 31), Qt.TextWordWrap, text)
        painter.restore()

    def scale(self, sx, sy):
        self._layout_scroll = None
        super().scale(sx, sy)
        self._remember_scroll()
        self.scaleChanged.emit()

    def resetTransform(self):
        self._layout_scroll = None
        super().resetTransform()
        self._remember_scroll()
        self.scaleChanged.emit()

    def setTransform(self, matrix, combine=False):
        self._layout_scroll = None
        super().setTransform(matrix, combine)
        self._remember_scroll()
        self.scaleChanged.emit()

    def fitInView(self, *args):
        self._layout_scroll = None
        super().fitInView(*args)
        self._remember_scroll()
        self.scaleChanged.emit()

    def place_controls(self):
        if hasattr(self, 'controls'):
            self.controls.adjustSize()
            self.controls.move(max(0, self.viewport().width() - self.controls.width() - 8),
                               max(0, self.viewport().height() - self.controls.height() - 8))

    def resizeEvent(self, event):
        was_resizing = self._resizing
        window_size = self.window().size()
        saved = self._layout_scroll if not was_resizing and window_size == self._window_size else None
        self._window_size = window_size
        self._resizing = True
        try:
            super().resizeEvent(event)
            if saved is not None:
                # A dock can make the scene fit and clamp its scrollbars to zero.
                # Keep the wanted position until the same layout can show it again.
                for bar, position in zip((self.horizontalScrollBar(), self.verticalScrollBar()), saved):
                    bar.setValue(position)
            elif not was_resizing:
                self._layout_scroll = (self.horizontalScrollBar().value(), self.verticalScrollBar().value())
        finally:
            self._resizing = was_resizing
        self.place_controls()


def _fit_icon(color: str | None = None) -> QIcon:
    pixmap = QPixmap(20, 20)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setPen(QPen(QColor(color or str(get_palette()["text_primary"])), 1.6))
    for x, y, dx, dy in ((3, 3, 1, 1), (17, 3, -1, 1), (3, 17, 1, -1), (17, 17, -1, -1)):
        painter.drawLine(x, y, x + 5 * dx, y)
        painter.drawLine(x, y, x, y + 5 * dy)
    painter.end()
    return QIcon(pixmap)


def _selection_changed_input(node, reference) -> bool:
    return (node.kind in {"results", "expert"} and node.state == "stale"
            and node.reason == "선택 실행 또는 결과 출처가 변경되었습니다."
            and reference is not None and not reference.stale)


def _box_font(size: float, bold: bool = False) -> QFont:
    """Pick a font whose metrics are reliable for mixed Korean/Latin
    text in graphics items (the empty default family garbles it)."""
    from PySide6.QtGui import QFontDatabase

    available = set(QFontDatabase.families())
    for family in ("Noto Sans CJK KR", "Malgun Gothic", "Noto Sans", "Sans Serif"):
        if family in available:
            font = QFont(family)
            font.setPointSizeF(size)
            font.setBold(bold)
            return font
    font = QFont()
    font.setPointSizeF(size)
    font.setBold(bold)
    return font


class _ToolboxItemDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(172, 40)

    def paint(self, painter, option, index):
        mode = getattr(option.widget.window(), "_theme_mode", None) if option.widget else None
        p = get_palette(mode)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect).adjusted(3, 1, -3, -1)
        if option.state & (QStyle.State_Selected | QStyle.State_MouseOver):
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(str(p["selection_bg"] if option.state & QStyle.State_Selected else p["hover_bg"])))
            painter.drawRoundedRect(rect, 2, 2)
        item_icon = index.data(Qt.DecorationRole)
        if isinstance(item_icon, QIcon):
            item_icon.paint(painter, int(rect.x() + 6), int(rect.y() + (rect.height() - 16) / 2), 16, 16)
        left, width = rect.x() + 28, rect.width() - 34
        raw_title = str(index.data(Qt.DisplayRole) or "")
        raw_cat = str(index.data(Qt.UserRole + 1) or "")
        painter.setFont(_box_font(7.5))
        cat_metrics = painter.fontMetrics()
        cat_w = cat_metrics.horizontalAdvance(raw_cat) if raw_cat else 0
        painter.setFont(_box_font(9.0, bold=True))
        title_metrics = painter.fontMetrics()
        title_w = title_metrics.horizontalAdvance(raw_title)
        gap = 6 if raw_cat else 0
        title_max_w = min(title_w, max(56, int(width - cat_w - gap))) if title_w + cat_w + gap > width else title_w
        if title_w + cat_w + gap > width and title_w <= int(width * 0.68):
            title_max_w = title_w
        painter.setPen(QColor(str(p["text_primary"])))
        title = title_metrics.elidedText(raw_title, Qt.ElideRight, int(title_max_w))
        painter.drawText(QRectF(left, rect.y() + 3, title_max_w, 16), Qt.AlignVCenter, title)
        avail_cat_w = max(0, int(width - title_max_w - gap))
        if raw_cat and avail_cat_w > 12:
            painter.setFont(_box_font(7.5))
            painter.setPen(QColor(str(p["text_accent"])))
            category = cat_metrics.elidedText(raw_cat, Qt.ElideRight, avail_cat_w)
            painter.drawText(QRectF(left + title_max_w + gap, rect.y() + 3, avail_cat_w, 16),
                             Qt.AlignVCenter | Qt.AlignRight, category)
        painter.setFont(_box_font(8.0))
        painter.setPen(QColor(str(p["text_muted"])))
        subtitle = painter.fontMetrics().elidedText(str(index.data(Qt.UserRole + 2) or ""), Qt.ElideRight, int(width))
        painter.drawText(QRectF(left, rect.y() + 19, width, 16), Qt.AlignVCenter, subtitle)
        if option.state & QStyle.State_HasFocus:
            painter.setPen(QPen(QColor(str(p["accent"])), 1, Qt.DotLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect, 2, 2)
        painter.restore()


class SystemBox(QGraphicsItem):
    def __init__(self, kind: str, title: str, subtitle: str) -> None:
        super().__init__()
        self.kind = kind
        self.node_id = ""
        self.title = title
        self.choice_title = None
        self.subtitle = subtitle
        self.state = "needs_input"
        self.status_label = ""
        self.status_warning = False
        self.status_error = False
        self.detail = ""
        self.file_label = "선택 파일 없음"
        self.cell_code: str = ""
        self.unit_badge: str = ""
        self.unit_warning: bool = False
        self.has_in_edge: bool = False
        self.has_out_edge: bool = False
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self._on_move: list = []

    def boundingRect(self):
        from PySide6.QtCore import QRectF

        return QRectF(0, 0, BOX_W, BOX_H)

    def set_state(self, state: str, detail: str = "") -> None:
        self.state = state
        self.status_label = ""
        self.status_warning = False
        self.status_error = False
        self.detail = detail
        self.update()

    @property
    def has_error(self):
        return self.status_error or self.state in {"failed", "missing"}

    @property
    def has_warning(self):
        return self.status_warning or self.state in {"stale", "changed", "cancelled", "interrupted"}

    def paint(self, painter, option, widget=None) -> None:
        mode = getattr(widget.window(), "_theme_mode", None) if widget is not None else None
        p = get_palette(mode)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        body = QRectF(0.75, 0.75, BOX_W - 1.5, BOX_H - 1.5)
        painter.setBrush(QColor(str(p["box_selected_bg"] if self.isSelected() else p["box_bg"])))
        painter.setPen(QPen(QColor(str(p["box_selected_border"] if self.isSelected() else p["box_border"])),
                            2.2 if self.isSelected() else 1.4))
        painter.drawRoundedRect(body, 2, 2)
        # Clip bands inside the existing bounds so the scene and routing stay stable.
        clip = QPainterPath()
        clip.addRoundedRect(body, 2, 2)
        painter.save()
        painter.setClipPath(clip)
        painter.fillRect(QRectF(1.5, 1.5, BOX_W - 3, 25),
                         QColor(str(p["box_selected_header_bg"] if self.isSelected() else p["box_header_bg"])))
        painter.setPen(QPen(QColor(str(p["border_subtle"])), 1))
        painter.drawLine(QPointF(1.5, 26.5), QPointF(BOX_W - 1.5, 26.5))
        is_err, is_warn = self.has_error, self.has_warning
        is_run = self.state in {"queued", "preparing", "running"}
        is_ok = self.state in {"ready", "completed", "opened"}
        tone, symbol = (("error", "×") if is_err else ("warning", "!") if is_warn else
                        ("running", "↻") if is_run else ("ready", "✓") if is_ok else ("neutral", "·"))
        band = QRectF(1.5, 71, BOX_W - 3, 25.5)
        if is_err:
            painter.fillRect(band, QColor(str(p["status_error_bg"])))
        elif is_warn:
            painter.fillRect(band, QColor(str(p["status_warning_bg"])))
            painter.fillRect(band, QBrush(QColor(str(p["stale_stripe"])), Qt.BDiagPattern))
        painter.setPen(QPen(QColor(str(p["border_subtle"])), 1))
        painter.drawLine(QPointF(1.5, 71), QPointF(BOX_W - 1.5, 71))
        painter.restore()
        if self.cell_code:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(str(p["accent"])))
            painter.drawRoundedRect(QRectF(7, 5, 19, 16), 2, 2)
            painter.setPen(QColor("#ffffff"))
            painter.setFont(_box_font(8, bold=True))
            painter.drawText(QRectF(7, 5, 19, 16), Qt.AlignCenter, self.cell_code)
        title_rect = QRectF(30 if self.cell_code else 10, 4, BOX_W - (57 if self.cell_code else 37), 19)
        painter.setFont(_box_font(10, bold=True))
        painter.setPen(QColor(str(p["text_primary"])))
        painter.drawText(title_rect, Qt.AlignVCenter,
                         painter.fontMetrics().elidedText(self.choice_title or self.title, Qt.ElideRight, int(title_rect.width())))
        badge = QRectF(BOX_W - 23, 5.5, 15, 15)
        painter.setBrush(QColor(str(p[f"status_{tone}_bg"])))
        painter.setPen(QPen(QColor(str(p[f"status_{tone}_fg"])), 1.3))
        painter.drawEllipse(badge)
        painter.setFont(_box_font(8, bold=True))
        painter.drawText(badge, Qt.AlignCenter, symbol)
        painter.setFont(_box_font(9))
        painter.setPen(QColor(str(p["text_primary"])))
        painter.drawText(QRectF(12, 30, BOX_W - 24, 17), Qt.AlignVCenter,
                         painter.fontMetrics().elidedText(self.file_label, Qt.ElideMiddle, BOX_W - 24))
        bw = 0
        if self.unit_badge:
            painter.setFont(_box_font(8, bold=self.unit_warning))
            bw = min(92, painter.fontMetrics().horizontalAdvance(self.unit_badge) + 12)
            unit_rect = QRectF(BOX_W - 10 - bw, 50, bw, 16)
            unit_tone = "warning" if self.unit_warning else "neutral"
            painter.setBrush(QColor(str(p[f"status_{unit_tone}_bg"])))
            painter.setPen(QPen(QColor(str(p[f"status_{unit_tone}_border"])), 1))
            painter.drawRoundedRect(unit_rect, 2, 2)
            painter.setPen(QColor(str(p["status_warning_fg"] if self.unit_warning else p["text_secondary"])))
            painter.drawText(unit_rect.adjusted(6, 0, -6, 0), Qt.AlignCenter,
                             painter.fontMetrics().elidedText(self.unit_badge, Qt.ElideRight, bw - 12))
        role_hint = self.subtitle or {
            "geometry": "CAD",
            "preprocessor": "전처리",
            "mesh": "메시",
            "analysis": "솔버",
            "results": "후처리",
            "research": "재료 연구",
            "expert": "공학 논의",
        }.get(self.kind, "")
        painter.setFont(_box_font(8))
        painter.setPen(QColor(str(p["status_warning_fg"] if self.subtitle else p["text_muted"])))
        subtitle_w = BOX_W - 22 - (bw + 6 if self.unit_badge else 0)
        painter.drawText(QRectF(12, 49, subtitle_w, 18), Qt.AlignVCenter,
                         painter.fontMetrics().elidedText(role_hint, Qt.ElideRight, subtitle_w))
        status_color = p["status_error_fg"] if is_err else p["status_warning_fg"] if is_warn else p["status_ready_fg"] if is_ok else p["text_secondary"]
        painter.setPen(QColor(str(status_color)))
        painter.setFont(_box_font(8, bold=bool(self.status_label or is_warn or is_err)))
        status = self.status_label or STATE_LABELS.get(self.state, "상태 미확인")
        painter.drawText(QRectF(12, 74, BOX_W - 24, 19), Qt.AlignVCenter,
                         painter.fontMetrics().elidedText(status, Qt.ElideRight, BOX_W - 24))
        for visible, connected, x, color in (
                (self.kind != "geometry" or self.has_in_edge, self.has_in_edge, 4.0, "port_in"),
                (self.kind != "expert", self.has_out_edge, BOX_W - 4.0, "port_out")):
            if visible:
                painter.setBrush(QColor(str(p[color] if connected else p["panel_bg"])))
                painter.setPen(QPen(QColor(str(p[color] if connected else p["border_strong"])), 1))
                painter.drawEllipse(QPointF(x, BOX_H / 2), 3.2, 3.2)
        painter.restore()

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemPositionHasChanged:
            for callback in self._on_move:
                callback()
        return super().itemChange(change, value)

    def right_anchor(self) -> QPointF:
        return self.pos() + QPointF(BOX_W, BOX_H / 2)

    def left_anchor(self) -> QPointF:
        return self.pos() + QPointF(0, BOX_H / 2)

    def bottom_anchor(self) -> QPointF:
        return self.pos() + QPointF(BOX_W / 2, BOX_H)

    def top_anchor(self) -> QPointF:
        return self.pos() + QPointF(BOX_W / 2, 0)


class Connector(QGraphicsPathItem):
    def __init__(self, src: SystemBox, dst: SystemBox, boxes=()) -> None:
        super().__init__()
        self.src, self.dst = src, dst
        self.boxes = boxes
        self.setAcceptHoverEvents(True)
        self._hovered = False
        self._apply_style()
        self.setZValue(-1)
        src._on_move.append(self.refresh)
        dst._on_move.append(self.refresh)
        self.refresh()

    def _apply_style(self):
        p = get_palette()
        self.setPen(QPen(QColor(str(p["connector_hover"] if self._hovered else p["connector"])),
                            2.5 if self._hovered else 1.8))
        self.update()

    def hoverEnterEvent(self, event):
        self._hovered = True
        self._apply_style()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self._hovered = False
        self._apply_style()
        super().hoverLeaveEvent(event)

    def paint(self, painter, option, widget=None):
        super().paint(painter, option, widget)
        painter.setBrush(self.pen().color())
        painter.drawPolygon(self._arrow_polygon())

    def _arrow_polygon(self):
        path = self.path()
        end = path.pointAtPercent(1)
        angle = math.radians(-path.angleAtPercent(1))
        back = QPointF(math.cos(angle), math.sin(angle)) * self.arrow_length
        side = QPointF(-math.sin(angle), math.cos(angle)) * (self.arrow_length * 5 / 11)
        return QPolygonF([end, end - back + side, end - back - side])

    def boundingRect(self):
        return super().boundingRect().adjusted(-6, -6, 6, 6)

    @staticmethod
    def _detour(a, b, obstacles):
        # Only box boundaries and endpoints form lanes; no node layout is changed.
        xs = sorted({a.x(), b.x(), *(x for r in obstacles for x in (r.left(), r.right()))})
        ys = sorted({a.y(), b.y(), *(y for r in obstacles for y in (r.top(), r.bottom()))})
        start, end = (xs.index(a.x()), ys.index(a.y()), -1), (xs.index(b.x()), ys.index(b.y()))
        pending, costs, previous = [(0, start)], {start: 0}, {}

        def clear(x1, y1, x2, y2):
            return not any(
                (r.top() < y1 < r.bottom() and max(min(x1, x2), r.left()) < min(max(x1, x2), r.right()))
                if y1 == y2 else
                (r.left() < x1 < r.right() and max(min(y1, y2), r.top()) < min(max(y1, y2), r.bottom()))
                for r in obstacles)

        while pending:
            cost, current = heapq.heappop(pending)
            if cost != costs[current]:
                continue
            x, y, direction = current
            if (x, y) == end:
                points = []
                while current != start:
                    points.append(QPointF(xs[current[0]], ys[current[1]]))
                    current = previous[current]
                path = QPainterPath(a)
                for point in reversed(points):
                    path.lineTo(point)
                return path
            for nx, ny, axis in ((x - 1, y, 0), (x + 1, y, 0), (x, y - 1, 1), (x, y + 1, 1)):
                if not (0 <= nx < len(xs) and 0 <= ny < len(ys)) or not clear(xs[x], ys[y], xs[nx], ys[ny]):
                    continue
                step = abs(xs[nx] - xs[x]) + abs(ys[ny] - ys[y])
                candidate = cost + step + (24 if direction not in (-1, axis) else 0)
                state = nx, ny, axis
                if candidate < costs.get(state, math.inf):
                    costs[state], previous[state] = candidate, current
                    heapq.heappush(pending, (candidate, state))
        return None

    def refresh(self) -> None:
        self._apply_style()
        # Route along the dominant direction between the two boxes.
        # A box placed below its source (e.g. the expert box under the
        # results box) must connect bottom -> top; forcing every link
        # through the right/left anchors drew a loop around the box.
        src_c = self.src.pos() + QPointF(BOX_W / 2, BOX_H / 2)
        dst_c = self.dst.pos() + QPointF(BOX_W / 2, BOX_H / 2)
        dx, dy = dst_c.x() - src_c.x(), dst_c.y() - src_c.y()
        if abs(dx) >= abs(dy):
            if dx >= 0:
                a, b = self.src.right_anchor(), self.dst.left_anchor()
                off = QPointF(max(40.0, abs(b.x() - a.x()) / 2), 0)
            else:
                a, b = self.src.left_anchor(), self.dst.right_anchor()
                off = QPointF(-max(40.0, abs(b.x() - a.x()) / 2), 0)
            path = QPainterPath(a)
            path.cubicTo(a + off, b - off, b)
        else:
            if dy >= 0:
                a, b = self.src.bottom_anchor(), self.dst.top_anchor()
                off = QPointF(0, max(40.0, abs(b.y() - a.y()) / 2))
            else:
                a, b = self.src.top_anchor(), self.dst.bottom_anchor()
                off = QPointF(0, -max(40.0, abs(b.y() - a.y()) / 2))
            path = QPainterPath(a)
            path.cubicTo(a + off, b - off, b)
        self.arrow_length = 11
        others = [box.sceneBoundingRect() for box in self.boxes if box not in (self.src, self.dst)]
        stroker = QPainterPathStroker()
        stroker.setWidth(self.pen().widthF())
        if any(stroker.createStroke(path).intersects(rect.adjusted(-12, -12, 12, 12)) for rect in others):
            def separation(r, s):
                return math.hypot(max(r.left() - s.right(), s.left() - r.right(), 0),
                                  max(r.top() - s.bottom(), s.top() - r.bottom(), 0))
            source_rect, target_rect = (box.sceneBoundingRect() for box in (self.src, self.dst))
            rectangles = others + [source_rect, target_rect]
            gaps = [separation(r, s) for i, r in enumerate(rectangles) for s in rectangles[i + 1:]]
            gap = min((value for value in gaps if value > 0), default=math.inf)
            # Fixed margins can close a real, narrow gap between separate boxes.
            margin = min(14, gap * .4)
            start_stub = min(16, min(separation(source_rect, r) for r in others + [target_rect]) * .48)
            end_stub = min(16, min(separation(target_rect, r) for r in others + [source_rect]) * .48)
            obstacles = [rect.adjusted(-margin, -margin, margin, margin) for rect in rectangles]
            normal = QPointF(math.copysign(1, off.x()), 0) if off.x() else QPointF(0, math.copysign(1, off.y()))
            detour = self._detour(a + normal * start_stub, b - normal * end_stub, obstacles)
            if detour is not None:
                self.arrow_length = min(11, end_stub)
                path = QPainterPath(a)
                path.lineTo(a + normal * start_stub)
                path.connectPath(detour)
                path.lineTo(b)
        self.setPath(path)


_PROGRAM_IDS = {"geometry": "freecad", "preprocessor": "prepomax", "mesh": "gmsh", "analysis": "calculix",
                "results": "paraview", "research": "caelab_material_study", "expert": "expert"}


def _system_program_id(kind: str, title: str) -> str:
    return _SYSTEM_PROGRAM_IDS.get(title, _PROGRAM_IDS[kind])


_FILE_FILTERS = {
    "geometry": "FreeCAD (*.FCStd *.fcstd);;모든 파일 (*)",
    "preprocessor": "CAD 형상 / 해석 입력 (*.step *.stp *.brep *.inp *.med);;모든 파일 (*)",
    "mesh": "Gmsh / MED (*.geo *.msh *.med);;모든 파일 (*)",
    "analysis": "해석 입력 (*.inp *.comm *.rad *.k *.key);;CalculiX (*.inp);;Code_Aster (*.comm);;OpenRadioss (*.rad);;LS-DYNA (*.k *.key);;모든 파일 (*)",
    "results": "결과 파일 (*.vtu *.vtk *.pvd *.frd *.rmed *.med *.d3plot);;모든 파일 (*)",
    "research": "재료 연구 문서 (*.caemat.json calibration.json);;모든 파일 (*)",
}
PROJECT_FILTER = "CAELAB 프로젝트 (*.json);;모든 파일 (*)"
OUTPUT_FILTER = "작성한 출력 (*.step *.stp *.brep *.inp *.export *.comm *.rad *.k *.key *.msh *.med *.frd *.vtu *.vtk *.pvd);;모든 파일 (*)"
_DOCUMENT_FILTERS = {
    "prepomax": "PrePoMax 프로젝트 (*.pmx);;모든 파일 (*)",
    "caelab_prep": "CAELab Prep RAD 작업 문서 (*.caeprep);;모든 파일 (*)",
    "salome": "Salome 프로젝트 (*.hdf);;모든 파일 (*)",
    "freecad": "FreeCAD 편집 문서 (*.FCStd *.fcstd);;모든 파일 (*)",
    "solidcraft": "SolidCraft 편집 문서 (*.sc *.solidcraft);;모든 파일 (*)",
    "cadcraft": "CADCraft 도면 (*.dxf *.dwg *.dwt);;모든 파일 (*)",
    "caelab_material_study": "재료 연구 문서 (*.caemat.json calibration.json);;모든 파일 (*)",
}
_PREPROCESSOR_INPUT_FILTERS = {
    "prepomax": "CAD 형상 / CalculiX 입력 (*.step *.stp *.brep *.inp);;모든 파일 (*)",
    "caelab_prep": "RAD 입력 (*.rad);;모든 파일 (*)",
    "freecad": "FreeCAD FEM 문서 (*.FCStd *.fcstd);;모든 파일 (*)",
    "salome": "CAD 형상 / 메시 (*.step *.stp *.brep *.med);;모든 파일 (*)",
}
UNIT_LABELS = {"length": "길이", "force": "힘", "time": "시간", "temperature": "온도", "stress": "응력"}


def _program_title(program_id: str, kind: str = '') -> str:
    from caelab.connections import PROGRAMS
    if program_id == 'freecad' and kind == 'preprocessor':
        return 'FreeCAD FEM'
    return next((spec.name for spec in PROGRAMS if spec.id == program_id),
                {'expert': '전문가 논의', 'caelab_material_study': '재료 연구실',
                 'radioss': 'OpenRadioss', 'openradioss': 'OpenRadioss', 'lsdyna': 'LS-DYNA'}.get(program_id, program_id))


def _problem_text(error) -> str:
    """Recognize OS failures and actual service messages, never filename keywords."""
    permission = '파일이나 프로그램에 접근할 권한이 없습니다. 접근 가능한 위치와 실행 권한을 확인하세요.'
    missing = '사용할 파일을 찾지 못했습니다. 파일을 다시 선택하거나 연결한 상위 파일을 확인하세요.'
    space = '저장 공간이 부족합니다. 공간을 확보하거나 다른 위치에 저장하세요.'
    # Preserve typed causes even when a project/service boundary wraps an OS error.
    cause, seen, causes = error, set(), []
    while isinstance(cause, BaseException) and id(cause) not in seen:
        seen.add(id(cause))
        causes.append(cause)
        if isinstance(cause, PermissionError) or getattr(cause, 'winerror', None) == 5:
            return permission
        if isinstance(cause, FileNotFoundError) or getattr(cause, 'winerror', None) in {2, 3}:
            return missing
        if isinstance(cause, OSError) and (cause.errno == errno.ENOSPC or getattr(cause, 'winerror', None) == 112):
            return space
        cause = cause.__cause__
    # A project-read wrapper must not replace a known version/configuration cause.
    # Unknown inner causes still fall back to the useful outer service context.
    for source in reversed(causes or [error]):
        message = _problem_message(str(source).strip())
        if message is not None:
            return message
    return '문제의 원인을 확인하지 못했습니다. 선택한 파일과 전용 프로그램의 작업 상태를 확인하세요.'


def _problem_message(text: str) -> str | None:
    permission = '파일이나 프로그램에 접근할 권한이 없습니다. 접근 가능한 위치와 실행 권한을 확인하세요.'
    missing = '사용할 파일을 찾지 못했습니다. 파일을 다시 선택하거나 연결한 상위 파일을 확인하세요.'
    space = '저장 공간이 부족합니다. 공간을 확보하거나 다른 위치에 저장하세요.'
    # Launch records serialize exceptions. Match the error number at the start,
    # never a path or an incidental token later in the diagnostic.
    serialized = re.match(r'^(?:(?:PermissionError|FileNotFoundError|OSError): )?\[(WinError|Errno) (\d+)\](?: |$)', text)
    if serialized:
        family, code = serialized.group(1), int(serialized.group(2))
        if (family, code) in {('WinError', 5), ('Errno', errno.EACCES), ('Errno', errno.EPERM)}:
            return permission
        if (family, code) in {('WinError', 2), ('WinError', 3), ('Errno', errno.ENOENT)}:
            return missing
        if (family, code) in {('WinError', 112), ('Errno', errno.ENOSPC)}:
            return space
    if text.lower() in {'disk full', 'no space left on device'}:
        return space
    for prefix in ('ValueError: ', 'RuntimeError: '):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    exact = {
        '설치 레지스트리의 runtime_env 형식이 잘못되었습니다.': '프로그램 연결 설정의 형식이 올바르지 않습니다. 연결 설정을 확인하세요.',
        '프로젝트 저장 경로가 원본 파일과 같습니다.': '프로젝트는 원본 입력 파일과 다른 이름으로 저장하세요.',
        '다른 이름 저장에는 기존 실행 저장소와 분리된 경로가 필요합니다.': '기존 계산·대화 기록 폴더 안에는 다른 이름으로 저장할 수 없습니다. 그 폴더 밖의 새 프로젝트 위치를 선택하세요.',
        '실행 저장소 안으로 자기 복사를 할 수 없습니다.': '기존 계산·대화 기록 폴더 안에는 복사할 수 없습니다. 그 폴더 밖의 새 프로젝트 위치를 선택하세요.',
        '다른 이름 저장의 실행 저장소가 이미 있습니다. 기존 기록을 보호하기 위해 다른 이름을 선택하세요.': '선택한 저장 위치에 기존 기록이 있습니다. 다른 이름이나 새 폴더를 선택하세요.',
        '복사 준비 중 대화 목록이 변경되었습니다. 다시 저장하세요.': '저장 준비 중 대화 목록이 바뀌었습니다. 대화 작업을 마친 뒤 다시 저장하세요.',
        '복사 중 실행/대화/자산 파일이 변경되었습니다. 다시 저장하세요.': '저장 중 계산이나 대화 자료가 바뀌었습니다. 관련 작업을 마친 뒤 다시 저장하세요.',
        '대화 질문/저장이 진행 중입니다. 완료 후 다른 이름으로 저장하세요.': '대화 작업이 진행 중입니다. 작업을 마치거나 중단한 뒤 다시 저장하세요.',
        '이 프로젝트의 다른 창/세션에서 계산 중입니다. 해당 계산을 끝내거나 취소하세요.': '다른 해석창에서 계산 중입니다. 해당 계산을 끝내거나 취소하세요.',
        '계산 또는 결과 판독을 끝낸 뒤 프로그램을 제거하세요.': '계산이나 결과 읽기가 진행 중입니다. 해석창에서 완료하거나 중단한 뒤 제거하세요.',
        'connections: 순환 연결은 지원하지 않습니다.': '상자를 순환하게 연결할 수 없습니다. 입력이 한 방향으로 전달되도록 연결하세요.',
        '실행 근거 연결이 순환합니다.': '상자를 순환하게 연결할 수 없습니다. 입력이 한 방향으로 전달되도록 연결하세요.',
        'FreeCAD 문서(.FCStd)를 선택하세요.': 'FreeCAD 문서(.FCStd)를 입력 파일로 선택하세요.',
        'CAELab Prep RAD 입력(.rad) 또는 RAD 작업 문서(.caeprep)를 선택하세요.': 'CAELab Prep에서 편집할 RAD 입력이나 RAD 작업 문서를 선택하세요.',
        'CAELab Prep 작업 문서의 manifest를 읽을 수 없습니다. 올바른 RAD 작업 문서를 선택하세요.': 'CAELab Prep 작업 문서를 읽을 수 없습니다. 올바른 RAD 작업 문서나 보관한 사본을 선택하세요.',
        'CAELab Prep 작업 문서의 manifest가 연결 확인 한도(1 MiB)를 초과했습니다.': '이 작업 문서는 연결 확인 한도를 초과했습니다. CAELab Prep에서 직접 여세요.',
        'CAELab Prep의 RAD 작업 문서(.caeprep)를 선택하세요. 중립 재료·곡선 문서는 이 연결에서 열지 않습니다.': 'RAD 작업 문서를 선택하세요. 중립 재료·곡선 문서는 CAELab Prep의 재료·곡선 화면에서 여세요.',
        '연결된 해석 노드에서 실행을 선택하세요.': '해석 상자를 연결하고 해석창에서 사용할 계산을 선택하세요.',
        '현재 선택 입력이 이 실행의 입력과 다릅니다.': '선택한 계산은 현재 입력과 다른 입력으로 실행되었습니다. 해석창에서 사용할 계산을 확인하세요.',
        '입력 단위 선언/출처가 변경되었습니다.': '입력의 단위 선언이 계산 당시와 다릅니다. 해석창에서 단위와 사용할 계산을 확인하세요.',
        '실행 원본 또는 INCLUDE 파일이 변경/누락되었습니다.': '계산에 사용한 입력이나 포함 파일이 바뀌었거나 없습니다. 해석창에서 입력 파일을 확인하세요.',
        '상위 변경으로 현재 입력 덱이 오래되었습니다.': '입력 파일 갱신이 필요합니다. 사용할 출력을 확인하고 다시 지정하세요.',
        '선택 실행에 사용할 수 있는 최신 결과가 없습니다.': '선택한 계산에 사용할 수 있는 결과가 없습니다. 해석창에서 종료 상태와 결과 읽기 상태를 확인하세요.',
        '선택하거나 연결한 입력 파일이 없습니다. 파일 경로를 확인하세요.': missing,
        '연결된 입력 파일이 없습니다.': missing,
        '선택하거나 연결한 INP 파일이 없습니다.': missing,
        '입력 확인 창을 열기 전에 프로젝트를 저장하세요.': '프로젝트를 먼저 저장한 뒤 프로그램을 여세요.',
        '프로젝트를 저장하고 전문가 상자를 선택하세요.': '프로젝트를 저장하고 전문가 상자를 선택하세요.',
        '재료 연구실 창에서 편집 중인 연구가 있습니다. 창을 닫은 뒤 다른 이름으로 저장하세요. (STUDY_OPEN_FOR_EDIT)': '재료 연구실 창에서 편집 중인 연구가 있습니다. 해당 창을 닫은 뒤 다른 이름으로 저장하세요.',
        '연결된 재료 연구 파일이 없습니다.': '재료 연구 파일을 등록하거나 열기 버튼으로 프로젝트 전용 연구를 만드세요.',
        'FreeCAD GUI에는 freecadcmd를 사용할 수 없습니다. GUI 실행 파일을 지정하세요.': '화면이 있는 FreeCAD 프로그램을 연결하세요. 명령행 도구로는 파일을 표시할 수 없습니다.',
        'ParaView GUI에는 pvpython/pvbatch를 사용할 수 없습니다. paraview 실행 파일을 지정하세요.': '화면이 있는 ParaView 프로그램을 연결하세요. 명령행 도구로는 파일을 표시할 수 없습니다.',
        '선택 실행에 열 수 있는 PVD/VTU 결과 파일이 없습니다.': '선택한 계산에 ParaView에서 열 수 있는 결과 파일이 없습니다. 해석창에서 결과 읽기 상태를 확인하거나 다른 계산을 선택하세요.',
        '교환 파일 무결성을 확인할 수 없습니다. 새로 계산한 실행을 선택하세요.': '결과 파일의 보존 상태를 확인할 수 없습니다. 새로 계산한 실행을 선택하세요.',
    }
    if text in exact:
        return exact[text]
    groups = (
        (('검사 중 저장소 파일이 변경되었습니다: ',), '저장 자료를 확인하는 동안 파일이 바뀌었습니다. 관련 작업을 마친 뒤 다시 저장하세요.'),
        (('기대 실행 저장소가 없습니다: ', '실행 저장소가 폴더가 아닙니다: ', '실행 기록을 온전히 읽을 수 없습니다: ',
          '실행 기록 객체가 필요합니다: ', '잘못된 실행 기록 ID: ', '잘못된 실행 상태: ', '선택한 실행 기록이 없습니다: ',
          '실행 폴더의 기록이 없습니다: ', '실행 기록 읽기 실패: ', '대화 근거 자산이 온전하지 않습니다: '),
         '저장된 계산·대화 기록이 없거나 온전히 읽히지 않습니다. 프로젝트와 함께 보관한 기록 폴더를 확인하세요.'),
        (('재료 연구 무결성 확인 실패 (', '복사한 재료 연구 검증 실패 ('),
         '재료 연구 파일이나 자료 폴더가 누락되었거나 손상되었습니다. 재료 연구실에서 상태를 확인하세요.'),
        (('지원하지 않는 프로젝트 schema_version: ',), '이 프로그램에서 읽을 수 없는 프로젝트 버전입니다. 호환되는 버전에서 다시 여세요.'),
        (('프로젝트 읽기 실패 (',), '프로젝트의 파일·상자·연결 정보를 읽지 못했습니다. 올바른 프로젝트 파일이나 보관한 사본을 선택하세요.'),
        (('입력 파일이 없습니다: ',), missing),
        (('실행 권한이 없습니다: ',), permission),
        (('실행 파일이 없거나 일반 파일이 아닙니다: ',), '프로그램 실행 파일을 찾지 못했거나 사용할 수 없습니다. 설치와 프로그램 연결 설정을 확인하세요.'),
        (('교환 파일이 없습니다: ', '교환 파일 해시가 일치하지 않습니다: ', 'PVD를 읽을 수 없습니다: '),
         '결과 파일이 없거나 온전히 읽히지 않습니다. 해석창에서 다른 보존 실행을 선택하거나 새로 계산하세요.'),
        (('Windows 네이티브 실행 파일이 아닙니다. WSL/스크립트 연결은 미구현입니다: ',), '현재 환경에서 사용할 수 있는 Windows 프로그램을 연결하세요.'),
        (('설치 레지스트리를 읽을 수 없습니다: ', '설치 root가 없어 레지스트리 상대경로를 해석할 수 없습니다: ',
          '설치 root 접두부와 맞지 않는 레지스트리 상대경로입니다: ', '다른 호스트의 설치 레지스트리입니다: '),
         '프로그램 연결 설정을 읽지 못했습니다. 설치와 연결 설정을 확인하세요.'),
    )
    for prefixes, message in groups:
        if text.startswith(prefixes):
            return message
    platform_message = re.fullmatch(r'([^\n]+)의 지원 실행 환경은 ([^\n]+)입니다\. ([^\n]+) 연결은 검증되지 않았습니다\.', text)
    if platform_message:
        names = {'windows': 'Windows', 'linux': 'Linux', 'darwin': 'macOS'}
        program, supported, host = platform_message.groups()
        supported = ', '.join(names.get(item.strip(), item.strip()) for item in supported.split(','))
        return f'{program}는 {supported} 환경에서 연결할 수 있습니다. 현재 {names.get(host, host)} 연결은 지원하지 않습니다.'
    if re.fullmatch(r'PrePoMax 실행 파일(?:을 찾지 못했습니다 \([^\n]*\)|이 없습니다)\.', text):
        return 'PrePoMax 실행 파일을 찾지 못했습니다. 설치한 Windows GUI 프로그램을 연결 설정에서 지정하세요.'
    if re.fullmatch(r'(?:FreeCAD|SolidCraft|CADCraft|Salome|Gmsh|CalculiX|ParaView|Code_Aster|OpenCourant|OpenCourantRP|FEniCSx|CAELab Prep) 실행 파일(?:을 찾지 못했습니다 \([^\n]*\)|이 없습니다)\.', text):
        return '프로그램 실행 파일을 찾지 못했거나 사용할 수 없습니다. 설치와 프로그램 연결 설정을 확인하세요.'
    return None


def _run_text(run) -> str:
    if run.state == 'running':
        stage = next((item.get('name') for item in run.snapshot.get('stages', [])
                      if item.get('state') == 'running' and item.get('name') in {'starter', 'engine'}), None)
        if stage:
            return f'{stage.title()} 계산 중'
    if run.state == 'completed':
        if run.parse_state == 'failed':
            return '계산 종료 · 결과 읽기 실패'
        if run.parse_state in {'missing', 'unsupported'}:
            return '계산 종료 · 결과 없음' if run.parse_state == 'missing' else '계산 종료 · 읽을 수 없는 결과'
        if run.parse_state == 'reading':
            return '결과 읽는 중'
        if run.stale:
            return '이전 입력의 결과'
        return {'readable': '결과 있음', 'partial': '일부 결과'}.get(run.parse_state, '계산 종료 · 결과 미확인')
    return {'queued': '대기', 'preparing': '입력 준비 중', 'running': '계산 중',
            'failed': '계산 실패', 'cancelled': '취소됨', 'interrupted': '중단됨'}.get(run.state, '상태 미확인')




class ExternalProgramsDialog(QDialog):
    def __init__(self, registry_path: Path, statuses, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("외부 프로그램 경로 설정")
        self.resize(860, 740)
        self.registry_path = registry_path
        self.path_edits: dict[str, QLineEdit] = {}
        self._configured = configured_program_paths(registry_path)
        mode = getattr(parent, "_theme_mode", None) if parent is not None else None
        palette = get_palette(mode)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        offered_statuses = [status for status in statuses if status.spec.offered()]
        connected_count = sum(1 for status in offered_statuses if status.available)
        intro_card = QFrame()
        intro_card.setObjectName("sectionCard")
        intro_layout = QVBoxLayout(intro_card)
        intro_layout.setContentsMargins(6, 5, 6, 5)
        intro_layout.setSpacing(4)
        intro_top = QHBoxLayout()
        intro_title = QLabel("프로그램 연결 및 통합 전처리기 구성")
        intro_title.setObjectName("cardTitle")
        intro_badge = QLabel(f"연결됨 {connected_count} / {len(offered_statuses)}")
        intro_badge.setStyleSheet(status_badge_style("ready" if connected_count else "warning", mode))
        intro_top.addWidget(intro_title, 1)
        intro_top.addWidget(intro_badge)
        intro_layout.addLayout(intro_top)
        intro_note = QLabel(
            "PrePoMax는 CalculiX GUI 전후처리기이며(WB-09), "
            "CAELab Prep은 caelab-mesher가 통합된 RAD 전처리·메시 환경입니다."
        )
        intro_note.setObjectName("panelHint")
        intro_note.setWordWrap(True)
        intro_layout.addWidget(intro_note)
        layout.addWidget(intro_card)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        layout.addWidget(scroll, 1)
        contents = QWidget()
        contents.setObjectName("programSettingsContents")
        scroll.setStyleSheet(f"""
            QScrollArea {{ background: {palette['panel_bg']}; border: 1px solid {palette['border']}; border-radius: 2px; }}
            QWidget#programSettingsContents {{ background: {palette['panel_bg']}; border: none; }}
            QScrollBar:vertical {{ background: {palette['window_bg']}; width: 10px; margin: 0; }}
            QScrollBar::handle:vertical {{ background: {palette['border_strong']}; min-height: 20px; border-radius: 2px; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
        """)
        scroll.setWidget(contents)
        rows_layout = QVBoxLayout(contents)
        rows_layout.setContentsMargins(6, 6, 6, 6)
        rows_layout.setSpacing(5)
        for status in offered_statuses:
            spec = status.spec
            label = "OpenCourant / OpenRadioss" if spec.id == "opencourant" else spec.name
            card = QFrame()
            card.setObjectName("sectionCard")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(6, 5, 6, 5)
            card_layout.setSpacing(4)

            header = QHBoxLayout()
            header.setSpacing(8)
            name_lbl = QLabel(label)
            name_lbl.setObjectName("cardTitle")
            role_lbl = QLabel(_ROLE_TAG_LABELS.get(spec.role, spec.role))
            role_lbl.setStyleSheet(status_badge_style("neutral", mode))
            state_badge = QLabel("연결됨" if status.available else "연결 필요")
            state_badge.setStyleSheet(status_badge_style("ready" if status.available else "warning", mode))
            header.addWidget(name_lbl)
            header.addWidget(role_lbl)
            header.addStretch(1)
            header.addWidget(state_badge)
            card_layout.addLayout(header)

            role_desc = _CONNECTION_ROLE_SUMMARIES.get(spec.id, spec.notes)
            if role_desc:
                desc_lbl = QLabel(role_desc)
                desc_lbl.setObjectName("panelHint")
                desc_lbl.setWordWrap(True)
                card_layout.addWidget(desc_lbl)

            controls = QHBoxLayout()
            controls.setSpacing(8)
            edit = QLineEdit(self._configured.get(spec.id, ""))
            edit.setPlaceholderText(status.path or "실행 파일 선택")
            edit.setAccessibleName(f"{label} 실행 파일")
            self.path_edits[spec.id] = edit
            controls.addWidget(edit, 1)
            browse = QPushButton("찾아보기…")
            browse.setAccessibleName(f"{label} 찾아보기")
            browse.clicked.connect(lambda checked=False, edit=edit: self._browse(edit))
            controls.addWidget(browse)
            card_layout.addLayout(controls)

            state = "실행 파일 확인됨" if status.available else "연결 필요"
            if status.source == "environment":
                state += " · 시스템 환경변수 우선"
                if status.path and edit.text() != status.path:
                    state += f" · {status.path}"
            elif not status.available and not status.path:
                state += " · 실행 파일 미지정 (찾아보기에서 선택하세요)"
            elif not status.available and status.reason:
                problem = _problem_text(status.reason)
                if problem:
                    state += f" · {problem}"
            detail = QLabel(state)
            detail.setObjectName("statusNote")
            detail.setTextFormat(Qt.PlainText)
            detail.setWordWrap(True)
            detail.setToolTip(status.reason)
            card_layout.addWidget(detail)
            rows_layout.addWidget(card)
        rows_layout.addStretch(1)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("저장")
        buttons.button(QDialogButtonBox.Cancel).setText("취소")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse(self, edit: QLineEdit) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "실행 파일 선택", edit.text() or edit.placeholderText(),
            "실행 파일 (*.exe *.com);;모든 파일 (*)")
        if path:
            edit.setText(str(Path(path)))

    def accept(self) -> None:
        changes = {program_id: edit.text() for program_id, edit in self.path_edits.items()
                   if edit.text() != self._configured.get(program_id, "")}
        try:
            save_program_paths(self.registry_path, changes)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "경로를 저장하지 못했습니다", str(error))
            return
        super().accept()


class SystemDiagnosticsDialog(QDialog):
    """Display bundle/runtime environment status and run bundle_diagnostics smoke check."""

    def __init__(self, owner: "ProjectWindow", statuses) -> None:
        super().__init__(owner)
        self._owner = owner
        self.setWindowTitle("시스템 · 번들 진단")
        self.setObjectName("systemDiagnosticsDialog")
        self.resize(680, 480)
        mode = getattr(owner, "_theme_mode", None)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        offered = [s for s in statuses if s.spec.offered()]
        connected = sum(1 for s in offered if s.available)
        summary_card = QFrame()
        summary_card.setObjectName("sectionCard")
        summary_layout = QVBoxLayout(summary_card)
        summary_layout.setContentsMargins(8, 6, 8, 6)
        summary_layout.setSpacing(4)
        top = QHBoxLayout()
        title = QLabel("CAELAB Workbench 환경 · 번들 상태")
        title.setObjectName("cardTitle")
        self.status_badge = QLabel(f"외부 프로그램 {connected} / {len(offered)} 연결됨")
        self.status_badge.setStyleSheet(status_badge_style("ready" if connected else "warning", mode))
        top.addWidget(title, 1)
        top.addWidget(self.status_badge)
        summary_layout.addLayout(top)

        env_checks = self._collect_env_checks(owner)
        for label_text, ok, detail_text in env_checks:
            row = QHBoxLayout()
            row.setSpacing(6)
            name_lbl = QLabel(label_text)
            name_lbl.setObjectName("sectionHeading")
            badge = QLabel("확인됨" if ok else "미확인")
            badge.setStyleSheet(status_badge_style("ready" if ok else "neutral", mode))
            detail_lbl = QLabel(detail_text)
            detail_lbl.setObjectName("panelHint")
            detail_lbl.setWordWrap(True)
            row.addWidget(name_lbl)
            row.addWidget(badge)
            row.addWidget(detail_lbl, 1)
            summary_layout.addLayout(row)
        layout.addWidget(summary_card)

        runner_bar = QHBoxLayout()
        runner_bar.setSpacing(6)
        self.run_smoke_button = QPushButton("Qt/VTK 스모크 진단 실행")
        self.run_smoke_button.setObjectName("primary")
        self.run_smoke_button.setIcon(icon("diagnostics", mode))
        self.run_smoke_button.clicked.connect(self._run_smoke)
        runner_hint = QLabel("apps.workbench_qt.bundle_diagnostics 오프스크린 Qt/VTK 검증을 실행합니다.")
        runner_hint.setObjectName("panelHint")
        runner_hint.setWordWrap(True)
        runner_bar.addWidget(self.run_smoke_button)
        runner_bar.addWidget(runner_hint, 1)
        layout.addLayout(runner_bar)

        self.report_view = QTextEdit()
        self.report_view.setObjectName("logView")
        self.report_view.setReadOnly(True)
        self.report_view.setPlaceholderText("진단 실행 결과가 여기에 표시됩니다.")
        layout.addWidget(self.report_view, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("닫기")
        buttons.rejected.connect(self.close)
        layout.addWidget(buttons)

    @staticmethod
    def _collect_env_checks(owner: "ProjectWindow") -> list[tuple[str, bool, str]]:
        import importlib.util

        checks = []
        for label_text, mod_name in (
            ("PySide6", "PySide6"),
            ("VTK", "vtk"),
            ("caelab-mesher", "caelab_mesher"),
            ("caelab-prep", "caelab_prep"),
        ):
            found = importlib.util.find_spec(mod_name) is not None
            checks.append((label_text, found, "모듈 사용 가능" if found else "선택 모듈 미설치"))
        reg = owner.workbench.registry_path or os.environ.get("CAELAB_INSTALL_REGISTRY") or ""
        reg_ok = bool(reg and Path(reg).is_file())
        checks.append(("설치 레지스트리", reg_ok, str(reg) if reg else "기본 탐색 경로 사용"))
        return checks

    def _run_smoke(self) -> None:
        self.run_smoke_button.setEnabled(False)
        try:
            report = self._owner.run_bundle_diagnostics()
            self.report_view.setPlainText(json.dumps(report, ensure_ascii=False, indent=2))
            status = str(report.get("status", "unknown"))
            mode = getattr(self._owner, "_theme_mode", None)
            self.status_badge.setText(f"스모크 진단: {status}")
            self.status_badge.setStyleSheet(
                status_badge_style("ready" if status == "passed" else "warning", mode)
            )
        except Exception as error:
            self.report_view.setPlainText(f"진단 실행 실패: {error}")
        finally:
            self.run_smoke_button.setEnabled(True)


class ProjectWindow(QMainWindow):
    def __init__(self, workbench: Workbench | None = None,
                 project_path: str | Path | None = None) -> None:
        super().__init__()
        self.workbench = workbench or Workbench()
        if self.workbench.registry_path is None and not os.environ.get("CAELAB_INSTALL_REGISTRY"):
            default_registry = default_install_registry_path()
            if default_registry.is_file():
                self.workbench.registry_path = default_registry
        self.project = self.workbench.new_native_project()
        self._project_revision = None
        self.boxes: dict[str, SystemBox] = {}
        self.connectors: list[Connector] = []
        self._dirty = False
        self._loading = False
        self.resize(1280, 820)
        self._build_ui()
        self.apply_theme()
        register_theme_listener(self.apply_theme)
        self._show_project()
        if project_path is not None:
            self.open_project(project_path, confirm=False)
        self.run_timer = QTimer(self)
        self.run_timer.setInterval(1500)
        self.run_timer.timeout.connect(self._poll_runs)
        self.run_timer.start()

    def _build_ui(self) -> None:
        file_menu = self.menuBar().addMenu("파일(&F)")
        self.file_actions = {}
        for key, text, shortcut, icon_name, callback in (
            ("new", "새 프로젝트", QKeySequence.New, "new", self.new_project),
            ("open", "프로젝트 열기…", QKeySequence.Open, "open", self.open_project),
            ("save", "저장", QKeySequence.Save, "save", self.save_project),
            ("save_as", "다른 이름으로 저장…", QKeySequence.SaveAs, "save_as", self.save_project_as),
        ):
            action = QAction(icon(icon_name), text, self)
            action.setShortcut(shortcut)
            action.triggered.connect(lambda checked=False, fn=callback: fn())
            file_menu.addAction(action)
            self.file_actions[key] = action
        file_menu.addSeparator()
        close_action = file_menu.addAction("종료")
        close_action.triggered.connect(self.close)

        self.add_program_menu = QMenu('프로그램 추가', self)
        self.add_program_actions = {}
        for kind, title, _ in SYSTEM_KINDS:
            program_id = _system_program_id(kind, title)
            action = self.add_program_menu.addAction(icon(_KIND_ICONS[kind]), title)
            action.setData((kind, program_id))
            action.triggered.connect(lambda checked=False, action=action: self.add_box(*action.data()))
            self.add_program_actions[program_id] = action
        self.add_program_button = QToolButton(self)
        self.add_program_button.setObjectName('addProgramButton')
        self.add_program_button.setText('프로그램 추가')
        self.add_program_button.setIcon(icon('add_program'))
        self.add_program_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.add_program_button.setPopupMode(QToolButton.InstantPopup)
        self.add_program_button.setMenu(self.add_program_menu)

        self.edit_menu = self.menuBar().addMenu('편집(&E)')
        self.edit_menu.addMenu(self.add_program_menu)
        self.connect_action = QAction(icon('connect'), "연결…", self)
        self.connect_action.setToolTip("프로그램을 선택하고 보내는 파일과 받는 프로그램을 지정합니다")
        self.connect_action.triggered.connect(self.connect_selected)
        self.edit_menu.addAction(self.connect_action)
        self.disconnect_action = QAction(icon('disconnect'), '입력 연결 해제', self)
        self.disconnect_action.triggered.connect(self.disconnect_selected)
        self.edit_menu.addAction(self.disconnect_action)
        self.remove_action = QAction(icon('remove'), '프로젝트에서 제거', self)
        self.remove_action.setShortcut(QKeySequence.Delete)
        self.remove_action.setShortcutContext(Qt.WidgetWithChildrenShortcut)
        self.remove_action.triggered.connect(self.remove_selected)
        self.edit_menu.addAction(self.remove_action)
        self.restore_action = QAction(icon('restore'), '제거한 프로그램 복원…', self)
        self.restore_action.triggered.connect(self.restore_program)
        self.edit_menu.addAction(self.restore_action)

        self.refresh_action = QAction(icon('refresh'), "파일 상태 새로고침", self)
        self.refresh_action.setShortcut(QKeySequence.Refresh)
        self.refresh_action.setToolTip("프로젝트 연결 파일 및 실행 상태를 새로고침합니다")
        self.refresh_action.triggered.connect(self.refresh_files)

        view_menu = self.view_menu = self.menuBar().addMenu("보기(&V)")
        tools_menu = self.tools_menu = self.menuBar().addMenu("도구(&T)")
        self.tools_menu_action = tools_menu.menuAction()
        self.optimization_action = QAction(icon('mdo'), "MDO Studio 열기…", self)
        self.optimization_action.setIconText("MDO 스튜디오")
        self.optimization_action.setToolTip("독립 MDO Studio(최적화·대리모델)를 엽니다")
        self.optimization_action.triggered.connect(self.open_optimization_panel)
        tools_menu.addAction(self.optimization_action)
        self.model_viewer_action = QAction(icon('viewer'), "보조 결과 뷰어 열기", self)
        self.model_viewer_action.setIconText("보조 결과 뷰어")
        self.model_viewer_action.setToolTip("보조 모델 / C3D10 결과 뷰어 창을 엽니다")
        self.model_viewer_action.triggered.connect(self.open_model_viewer)
        tools_menu.addAction(self.model_viewer_action)
        self.material_study_action = QAction(icon('material'), "재료 연구실 열기…", self)
        self.material_study_action.setIconText("재료 연구실")
        self.material_study_action.setToolTip("재료 연구실 (Material Study) 독립 창을 엽니다")
        self.material_study_action.triggered.connect(self.open_material_study)
        tools_menu.addAction(self.material_study_action)
        self.program_settings_action = QAction(icon('settings'), "외부 프로그램 경로 설정…", self)
        self.program_settings_action.setIconText("경로 설정")
        self.program_settings_action.setToolTip("외부 CAD·전처리기·솔버·후처리기 실행 경로를 설정합니다")
        self.program_settings_action.triggered.connect(self.open_program_settings)
        tools_menu.addAction(self.program_settings_action)
        self.diagnostics_action = QAction(icon('diagnostics'), "시스템/번들 진단 실행…", self)
        self.diagnostics_action.setIconText("시스템 진단")
        self.diagnostics_action.setToolTip("환경 상태 확인 및 bundle_diagnostics Qt/VTK 스모크 진단을 실행합니다")
        self.diagnostics_action.triggered.connect(self.open_system_diagnostics)
        tools_menu.addAction(self.diagnostics_action)
        self._model_viewers = []
        self._material_study_windows = []
        self._diagnostics_windows = []

        # Mode-specific ribbon helper actions (every button has a crisp 24-unit icon)
        self.ribbon_add_cad_action = QAction(icon("geometry"), "FreeCAD 추가", self)
        self.ribbon_add_cad_action.triggered.connect(lambda: self.add_box("geometry", "freecad"))
        self.ribbon_add_prep_action = QAction(icon("mesh"), "CAELab Prep 추가", self)
        self.ribbon_add_prep_action.triggered.connect(lambda: self.add_box("preprocessor", "caelab_prep"))
        self.ribbon_add_prepomax_action = QAction(icon("mesh"), "PrePoMax 추가", self)
        self.ribbon_add_prepomax_action.triggered.connect(lambda: self.add_box("preprocessor", "prepomax"))
        self.ribbon_add_gmsh_action = QAction(icon("mesh"), "Gmsh 추가", self)
        self.ribbon_add_gmsh_action.triggered.connect(lambda: self.add_box("mesh", "gmsh"))
        self.ribbon_add_calculix_action = QAction(icon("solver"), "CalculiX 추가", self)
        self.ribbon_add_calculix_action.triggered.connect(lambda: self.add_box("analysis", "calculix"))
        self.ribbon_add_opencourant_action = QAction(icon("solver"), "OpenCourant 추가", self)
        self.ribbon_add_opencourant_action.triggered.connect(lambda: self.add_box("analysis", "opencourant"))
        self.ribbon_add_paraview_action = QAction(icon("result"), "ParaView 추가", self)
        self.ribbon_add_paraview_action.triggered.connect(lambda: self.add_box("results", "paraview"))
        self.ribbon_add_material_action = QAction(icon("material"), "재료 연구 상자 추가", self)
        self.ribbon_add_material_action.triggered.connect(lambda: self.add_box("research", "caelab_material_study"))
        self.ribbon_add_expert_action = QAction(icon("expert"), "전문가 상자 추가", self)
        self.ribbon_add_expert_action.triggered.connect(lambda: self.add_box("expert", "expert"))
        self.ribbon_assign_file_action = QAction(icon("open"), "파일·문서 지정…", self)
        self.ribbon_assign_file_action.triggered.connect(self._ribbon_assign_selected)
        self.ribbon_units_action = QAction(icon("units"), "단위 지정…", self)
        self.ribbon_units_action.triggered.connect(lambda: self.edit_units("input"))
        self.ribbon_import_action = QAction(icon("import"), "형상 가져오기", self)
        self.ribbon_import_action.triggered.connect(self.import_selected_input)
        self.ribbon_open_selected_action = QAction(icon("open_external"), "선택 프로그램 열기", self)
        self.ribbon_open_selected_action.triggered.connect(self.open_selected)
        self.ribbon_history_action = QAction(icon("history"), "작업 기록", self)
        self.ribbon_history_action.triggered.connect(lambda: self.history_toggle.toggle())

        # Tier 1: Quick-access strip + 8-mode Workbench Hub ribbon tabs + right theme/history pills
        top_bar = self.top_ribbon_bar = QToolBar("허브 탐색", self)
        top_bar.setObjectName("workbenchTopBar")
        top_bar.setMovable(False)
        top_bar.setFloatable(False)
        top_bar.setIconSize(QSize(16, 16))
        top_bar.setToolButtonStyle(Qt.ToolButtonIconOnly)
        top_bar.setFixedHeight(30)
        if top_bar.layout() is not None:
            top_bar.layout().setContentsMargins(4, 1, 4, 1)
        self.addToolBar(top_bar)
        top_bar.addAction(self.file_actions["new"])
        top_bar.addAction(self.file_actions["open"])
        top_bar.addAction(self.file_actions["save"])
        top_bar.addAction(self.refresh_action)
        top_bar.addSeparator()

        self.ribbon_tabs = QTabBar(self)
        self.ribbon_tabs.setObjectName("workbenchRibbonTabs")
        self.ribbon_tabs.setDrawBase(False)
        self.ribbon_tabs.setExpanding(False)
        self.ribbon_tabs.setUsesScrollButtons(True)
        self.ribbon_tabs.setMinimumWidth(120)
        self.ribbon_tabs.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        for mode_key, label, _icon_name in RIBBON_MODES:
            idx = self.ribbon_tabs.addTab(label)
            self.ribbon_tabs.setTabData(idx, mode_key)
        self.ribbon_tabs.currentChanged.connect(self._on_ribbon_tab_changed)
        top_bar.addWidget(self.ribbon_tabs)

        self.theme_toggle_button = QToolButton(self)
        self.theme_toggle_button.setObjectName("themeToggle")
        self.theme_toggle_button.setIcon(icon("theme"))
        self.theme_toggle_button.setText(theme_toggle_label())
        self.theme_toggle_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.theme_toggle_button.setToolTip("다크/라이트 테마 전환")
        self.theme_toggle_button.clicked.connect(toggle_theme_mode)
        top_bar.addWidget(self.theme_toggle_button)

        self.history_toggle = QToolButton(self)
        self.history_toggle.setObjectName("historyToggle")
        self.history_toggle.setIcon(icon("history"))
        self.history_toggle.setText("작업 기록")
        self.history_toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.history_toggle.setCheckable(True)
        self.history_toggle.toggled.connect(self._show_history)
        top_bar.addWidget(self.history_toggle)

        # Tier 2: Contextual single-row Workbench command ribbon
        self.context_ribbon_bar = QToolBar("프로젝트", self)
        self.context_ribbon_bar.setObjectName("workbenchContextBar")
        self.context_ribbon_bar.setMovable(False)
        self.context_ribbon_bar.setFloatable(False)
        self.context_ribbon_bar.setIconSize(QSize(16, 16))
        self.context_ribbon_bar.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.context_ribbon_bar.setFixedHeight(31)
        if self.context_ribbon_bar.layout() is not None:
            self.context_ribbon_bar.layout().setContentsMargins(4, 1, 4, 1)
        self.addToolBarBreak()
        self.addToolBar(self.context_ribbon_bar)
        self._current_ribbon_mode = "project"

        self.toolbox = QListWidget()
        self.theme_action = view_menu.addAction(icon("theme"), theme_toggle_label(), toggle_theme_mode)
        view_menu.addSeparator()
        self.toolbox.setObjectName("toolbox")
        self.toolbox.setMouseTracking(True)
        self.toolbox.setItemDelegate(_ToolboxItemDelegate(self.toolbox))
        from PySide6.QtWidgets import QListWidgetItem
        for kind, title, sub in SYSTEM_KINDS:
            item = QListWidgetItem(icon(_KIND_ICONS[kind]), title)
            item.setData(Qt.UserRole + 1, _KIND_CATEGORIES.get(kind, ""))
            item.setData(Qt.UserRole + 2, sub)
            item.setData(Qt.UserRole, (kind, _system_program_id(kind, title)))
            self.toolbox.addItem(item)
        self.toolbox.itemClicked.connect(lambda item: self.add_box(*item.data(Qt.UserRole)))
        tools = self.toolbox_dock = QDockWidget("프로그램", self)
        tools.setMinimumWidth(236)
        tools.setWidget(self.toolbox)
        self.addDockWidget(Qt.LeftDockWidgetArea, tools)
        view_menu.addAction(tools.toggleViewAction())

        self.scene = QGraphicsScene(self)
        self.view = SchematicView(self.scene)
        self.view._owner_window = self
        self.view.addAction(self.remove_action)
        self.view.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.view.setViewportMargins(24, 24, 8, 8)
        self.view.setResizeAnchor(QGraphicsView.NoAnchor)
        self.view.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)
        self.setCentralWidget(self.view)
        self.zoom_in_action = view_menu.addAction('확대')
        self.zoom_in_action.setShortcut(QKeySequence.ZoomIn)
        self.zoom_in_action.triggered.connect(lambda: self.view.scale(1.2, 1.2))
        self.zoom_out_action = view_menu.addAction('축소')
        self.zoom_out_action.setShortcut(QKeySequence.ZoomOut)
        self.zoom_out_action.triggered.connect(lambda: self.view.scale(1 / 1.2, 1 / 1.2))
        self.fit_action = view_menu.addAction(icon('fit'), '화면에 맞추기')
        self.fit_action.triggered.connect(self.fit_schematic)
        self.reset_view_action = view_menu.addAction(icon('zoom_in'), '100%로 보기')
        self.reset_view_action.triggered.connect(self.reset_view)
        self._populate_context_ribbon("project")
        view_menu.addSeparator()
        controls = self.view.controls = QWidget(self.view.viewport())
        controls.setObjectName('canvasControls')
        control_row = QHBoxLayout(controls)
        control_row.setContentsMargins(3, 3, 3, 3)
        control_row.setSpacing(2)
        self.zoom_out_button = QToolButton()
        self.zoom_out_button.setDefaultAction(self.zoom_out_action)
        self.zoom_out_button.setText('-')
        self.zoom_percent = QToolButton()
        self.zoom_percent.setObjectName('zoomPercentage')
        self.zoom_percent.setFixedWidth(56)
        self.zoom_percent.setToolTip('100%로 보기')
        self.zoom_percent.setAccessibleName('현재 배율, 누르면 100%로 보기')
        self.zoom_percent.clicked.connect(self.reset_view)
        self.zoom_in_button = QToolButton()
        self.zoom_in_button.setDefaultAction(self.zoom_in_action)
        self.zoom_in_button.setText('+')
        self.fit_button = QToolButton()
        self.fit_button.setDefaultAction(self.fit_action)
        self.fit_button.setIcon(_fit_icon())
        self.fit_button.setToolButtonStyle(Qt.ToolButtonIconOnly)
        for button, label in ((self.zoom_out_button, '축소'), (self.zoom_in_button, '확대'),
                              (self.fit_button, '화면에 맞추기')):
            button.setMinimumSize(26, 26)
            button.setToolTip(label)
            button.setAccessibleName(label)
        for button in (self.zoom_out_button, self.zoom_percent, self.zoom_in_button, self.fit_button):
            button.setFocusPolicy(Qt.StrongFocus)
            control_row.addWidget(button)
        self.view.scaleChanged.connect(self._update_zoom_display)
        self._update_zoom_display()
        self.scene.mouseDoubleClickEvent = self._scene_double_click
        self.scene.selectionChanged.connect(self._selection_changed)
        self.empty_hint = self.scene.addText(
            "프로그램 추가로 작업을 시작하세요",
            _box_font(12))
        self.empty_hint.setDefaultTextColor(QColor("#5a6672"))
        self.empty_hint.setPos(40, 40)

        props_widget = QWidget()
        props_widget.setObjectName('selectionSettings')
        props_layout = QVBoxLayout(props_widget)
        props_layout.setSpacing(4)
        props_layout.setContentsMargins(6, 6, 6, 6)
        self.project_brief_card = QFrame()
        self.project_brief_card.setObjectName("sectionCard")
        brief = QVBoxLayout(self.project_brief_card)
        brief.setContentsMargins(6, 5, 6, 5)
        brief.setSpacing(3)
        self.project_brief_title = QLabel()
        self.project_brief_title.setObjectName("cardTitle")
        self.project_brief_body = QLabel()
        self.project_brief_body.setObjectName("panelHint")
        for label in (self.project_brief_title, self.project_brief_body):
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            brief.addWidget(label)
        props_layout.addWidget(self.project_brief_card)
        self.selection_name = QLabel()
        title_font = self.selection_name.font()
        title_font.setBold(True)
        title_font.setPointSize(title_font.pointSize() + 1)
        self.selection_name.setFont(title_font)
        self.selection_name.setWordWrap(True)
        self.program_status_badge = QLabel()
        self.program_status_badge.setObjectName('program_status_badge')
        self.program_status_badge.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.program_status_badge.hide()
        header = QHBoxLayout()
        header.setSpacing(4)
        header.addWidget(self.selection_name, 1)
        header.addWidget(self.program_status_badge, 0, Qt.AlignTop)
        props_layout.addLayout(header)
        self.connection_role_label = QLabel()
        self.connection_role_label.setObjectName('panelHint')
        self.connection_role_label.setWordWrap(True)
        self.connection_role_label.setTextFormat(Qt.PlainText)
        self.connection_role_label.hide()
        props_layout.addWidget(self.connection_role_label)
        self.open_button = QPushButton('열기')
        self.open_button.setObjectName('primary')
        self.open_button.setMinimumWidth(0)
        self.open_button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.open_button.clicked.connect(self.open_selected)
        props_layout.addWidget(self.open_button)
        self.program_summary = QLabel()
        self.program_summary.setWordWrap(True)
        self.program_summary.setTextFormat(Qt.PlainText)
        props_layout.addWidget(self.program_summary)
        self.selection_connect_button = QPushButton('연결…')
        self.selection_connect_button.setMinimumWidth(0)
        self.selection_connect_button.clicked.connect(self.connect_selected)
        props_layout.addWidget(self.selection_connect_button)
        self.settings_body = QWidget()
        fields = QVBoxLayout(self.settings_body)
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setSpacing(4)
        self.program_choice_row = QWidget()
        program_row = QHBoxLayout(self.program_choice_row)
        program_row.setContentsMargins(0, 0, 0, 0)
        program_row.setSpacing(6)
        program_row_label = QLabel('프로그램')
        program_row_label.setObjectName('sectionHeading')
        program_row.addWidget(program_row_label)
        self.program_choice = QComboBox()
        self.program_choice.setObjectName('program_choice')
        self.program_choice.setAccessibleName('전처리기 또는 솔버 선택')
        self.program_choice.setMinimumWidth(0)
        self.program_choice.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.program_choice.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.program_choice.setMinimumContentsLength(10)
        self.program_choice.currentIndexChanged.connect(self.change_selected_program)
        program_row.addWidget(self.program_choice, 1)
        fields.addWidget(self.program_choice_row)
        self._cad_context_epoch: int = 0
        self._cad_context_project = None
        self._last_selected_cad_node: str | None = None
        self._last_selected_cad_program: str | None = None
        self.cad_editor = CadConnectionEditor(self.settings_body)
        self.cad_editor.program_change_requested.connect(self._on_cad_program_change_requested, Qt.DirectConnection)
        self.cad_editor.document_registration_requested.connect(self._on_cad_document_registration_requested, Qt.DirectConnection)
        fields.addWidget(self.cad_editor)
        self.input_summary = QLabel()
        self.input_value = QLineEdit()
        self.input_value.setReadOnly(True)
        self.input_value.setMinimumWidth(0)
        self.input_button = QPushButton('파일 선택…')
        self.input_button.setAccessibleName('입력 파일 지정')
        self.input_button.clicked.connect(lambda: self.choose_file('input'))
        self.input_units_button = QPushButton('단위…')
        self.input_units_button.clicked.connect(lambda: self.edit_units('input'))
        self.owner_button = QPushButton()
        self.owner_button.setMinimumWidth(0)
        self.owner_button.clicked.connect(self.select_input_owner)
        self.output_summary = QLabel()
        self.output_value = QLineEdit()
        self.output_value.setReadOnly(True)
        self.output_value.setMinimumWidth(0)
        self.output_button = QPushButton('파일 등록…')
        self.output_button.setAccessibleName('작성 출력 지정')
        self.output_button.clicked.connect(lambda: self.choose_file('output'))
        self.output_units_button = QPushButton('단위…')
        self.output_units_button.clicked.connect(lambda: self.edit_units('output'))
        self.document_summary = QLabel('편집 문서')
        self.document_value = QLineEdit()
        self.document_value.setReadOnly(True)
        self.document_value.setMinimumWidth(0)
        self.document_button = QPushButton('등록…')
        self.document_button.setAccessibleName('전처리 편집 문서 지정')
        self.document_button.clicked.connect(lambda: self.choose_file('document'))
        self.import_input_button = QPushButton('형상 가져오기')
        self.import_input_button.setMinimumWidth(0)
        self.import_input_button.setAccessibleName('연결한 입력을 전처리기로 가져오기')
        self.import_input_button.clicked.connect(self.import_selected_input)
        self.input_units_value = QLabel()
        self.output_units_value = QLabel()
        self.input_more_button = QToolButton()
        self.input_more_button.setObjectName('inputMoreButton')
        self.input_more_button.setText('연결')
        self.input_more_button.setIcon(icon('connect'))
        self.input_more_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.input_more_button.setAccessibleName('입력 파일과 연결 명령')
        self.input_more_button.setToolTip('입력 파일과 연결 명령')
        self.input_more_button.setPopupMode(QToolButton.InstantPopup)
        input_menu = QMenu(self)
        self.replace_input_action = input_menu.addAction('직접 파일로 바꾸기…')
        self.replace_input_action.triggered.connect(lambda: self.choose_file('input'))
        input_menu.addAction(self.disconnect_action)
        self.input_more_button.setMenu(input_menu)
        for summary, value, button, units in (
                (self.input_summary, self.input_value, self.input_button, self.input_units_button),
                (self.document_summary, self.document_value, self.document_button, None),
                (self.output_summary, self.output_value, self.output_button, self.output_units_button)):
            summary.setObjectName('sectionHeading')
            summary.setTextFormat(Qt.PlainText)
            summary.setWordWrap(True)
            section_widget = QFrame()
            section_widget.setObjectName("sectionCard")
            section = QVBoxLayout(section_widget)
            section.setContentsMargins(6, 5, 6, 5)
            section.setSpacing(4)
            if summary is self.input_summary:
                self.input_section = section_widget
            elif summary is self.document_summary:
                self.document_section = section_widget
            else:
                self.output_section = section_widget
            heading = QHBoxLayout()
            heading.setSpacing(4)
            heading.addWidget(summary, 1)
            heading.addWidget(button)
            if summary is self.input_summary:
                heading.addWidget(self.input_more_button)
            section.addLayout(heading)
            if summary is self.document_summary:
                section.addWidget(value)
                self.document_hint = QLabel('전처리 프로그램에서 저장한 프로젝트를 등록하면 이어서 편집할 수 있습니다.')
                self.document_hint.setObjectName('panelHint')
                self.document_hint.setWordWrap(True)
                section.addWidget(self.document_hint)
                section.addWidget(self.import_input_button)
                fields.addWidget(section_widget)
                continue
            file_row = QHBoxLayout()
            file_row.setContentsMargins(0, 0, 0, 0)
            file_row.setSpacing(4)
            file_row.addWidget(value, 1)
            units_widget = QWidget()
            row = QHBoxLayout(units_widget)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(4)
            if summary is self.input_summary:
                self.input_units_row = units_widget
            else:
                self.output_units_row = units_widget
            unit_value = self.input_units_value if summary is self.input_summary else self.output_units_value
            unit_value.setProperty('class', 'chip')
            unit_value.setWordWrap(False)
            unit_value.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            unit_value.setMaximumWidth(84)
            row.addWidget(unit_value, 0)
            row.addWidget(units, 0)
            file_row.addWidget(units_widget, 0)
            section.addLayout(file_row)
            if summary is self.input_summary:
                section.addWidget(self.owner_button, 0, Qt.AlignLeft)
            fields.addWidget(section_widget)
        self.exec_metrics_card = QFrame()
        self.exec_metrics_card.setObjectName("sectionCard")
        metrics = QVBoxLayout(self.exec_metrics_card)
        metrics.setContentsMargins(6, 5, 6, 5)
        metrics.setSpacing(3)
        self.exec_metrics_title = QLabel()
        self.exec_metrics_body = QLabel()
        for label in (self.exec_metrics_title, self.exec_metrics_body):
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            metrics.addWidget(label)
        fields.addWidget(self.exec_metrics_card)
        self.run_summary = QLabel()
        self.run_summary.setWordWrap(True)
        self.run_summary.setTextFormat(Qt.PlainText)
        fields.addWidget(self.run_summary)
        props_layout.addWidget(self.settings_body)
        props_layout.addStretch()
        props_scroll = QScrollArea()
        props_scroll.setWidgetResizable(True)
        props_scroll.setFrameShape(QScrollArea.NoFrame)
        props_scroll.setWidget(props_widget)
        props_scroll.setMinimumWidth(250)
        self.settings_dock = QDockWidget('선택 설정', self)
        self.settings_dock.setWidget(props_scroll)
        self.addDockWidget(Qt.RightDockWidgetArea, self.settings_dock)
        view_menu.addAction(self.settings_dock.toggleViewAction())
        self.resizeDocks([tools, self.settings_dock], [190, 290], Qt.Horizontal)
        self._first_settings = True
        self.settings_dock.hide()
        self.settings_dock.toggleViewAction().triggered.connect(self._settings_view_chosen)

        bottom = QWidget()
        layout = QVBoxLayout(bottom)
        layout.setContentsMargins(0, 0, 0, 0)
        self.status = QLabel()
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.statusBar().addWidget(self.status, 1)
        self.log = QTextEdit()
        self.log.setObjectName("logView")
        self.log.setReadOnly(True)
        layout.addWidget(self.log)
        messages = QDockWidget("작업 기록", self)
        self.history_dock = messages
        messages.setWidget(bottom)
        self.addDockWidget(Qt.BottomDockWidgetArea, messages)
        view_menu.addAction(messages.toggleViewAction())
        messages.visibilityChanged.connect(self.history_toggle.setChecked)
        messages.hide()
        self._message_timer = QTimer(self)
        self._message_timer.setSingleShot(True)
        self._message_timer.timeout.connect(self._clear_message)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._context_menu)
        self._selection_changed()

    def _on_ribbon_tab_changed(self, index: int) -> None:
        mode_key = self.ribbon_tabs.tabData(index) if index >= 0 else "project"
        if not mode_key:
            mode_key = "project"
        self.set_ribbon_mode(str(mode_key))

    def set_ribbon_mode(self, mode_key: str) -> None:
        self._current_ribbon_mode = mode_key
        for idx in range(self.ribbon_tabs.count()):
            if self.ribbon_tabs.tabData(idx) == mode_key:
                if self.ribbon_tabs.currentIndex() != idx:
                    self.ribbon_tabs.setCurrentIndex(idx)
                break
        self._populate_context_ribbon(mode_key)

    def _populate_context_ribbon(self, mode_key: str) -> None:
        bar = self.context_ribbon_bar
        for act in list(bar.actions()):
            bar.removeAction(act)
        self.add_program_button.setParent(self)
        self.add_program_button.hide()

        if mode_key == "project":
            self.add_program_button.show()
            bar.addWidget(self.add_program_button)
            bar.addAction(self.connect_action)
            bar.addSeparator()
            bar.addAction(self.material_study_action)
            bar.addAction(self.optimization_action)
            bar.addAction(self.model_viewer_action)
            bar.addAction(self.program_settings_action)
            bar.addAction(self.diagnostics_action)
        elif mode_key == "prep_cad":
            bar.addAction(self.ribbon_add_cad_action)
            bar.addAction(self.ribbon_add_prep_action)
            bar.addAction(self.ribbon_add_prepomax_action)
            bar.addAction(self.ribbon_add_gmsh_action)
            bar.addSeparator()
            bar.addAction(self.ribbon_assign_file_action)
            bar.addAction(self.ribbon_units_action)
            bar.addAction(self.ribbon_import_action)
            bar.addAction(self.connect_action)
        elif mode_key == "analysis":
            bar.addAction(self.ribbon_add_calculix_action)
            bar.addAction(self.ribbon_add_opencourant_action)
            bar.addSeparator()
            bar.addAction(self.ribbon_open_selected_action)
            bar.addAction(self.refresh_action)
            bar.addAction(self.ribbon_history_action)
        elif mode_key == "results":
            bar.addAction(self.ribbon_add_paraview_action)
            bar.addAction(self.model_viewer_action)
            bar.addSeparator()
            bar.addAction(self.ribbon_open_selected_action)
            bar.addAction(self.fit_action)
            bar.addAction(self.reset_view_action)
        elif mode_key == "material":
            bar.addAction(self.material_study_action)
            bar.addAction(self.ribbon_add_material_action)
            bar.addSeparator()
            bar.addAction(self.ribbon_open_selected_action)
        elif mode_key == "mdo":
            bar.addAction(self.optimization_action)
            bar.addSeparator()
            bar.addAction(self.connect_action)
            bar.addAction(self.refresh_action)
        elif mode_key == "expert":
            bar.addAction(self.ribbon_add_expert_action)
            bar.addSeparator()
            bar.addAction(self.ribbon_open_selected_action)
            bar.addAction(self.connect_action)
        elif mode_key == "diagnostics":
            bar.addAction(self.diagnostics_action)
            bar.addAction(self.program_settings_action)
            bar.addSeparator()
            bar.addAction(self.refresh_action)
            bar.addAction(self.ribbon_history_action)
        for act in bar.actions():
            if act.isSeparator():
                sep_w = bar.widgetForAction(act)
                if sep_w is not None:
                    sep_w.setMaximumHeight(18)

    def _ribbon_assign_selected(self) -> None:
        selected = self._selected_boxes()
        if len(selected) != 1:
            self._message("파일이나 문서를 지정할 프로그램 상자 하나를 선택하세요.")
            return
        box = selected[0]
        if box.kind == "geometry":
            self.cad_editor.document_button.click()
        elif box.kind == "preprocessor":
            self.choose_file("document" if self.project.nodes[box.node_id].files.get("document") else "input")
        else:
            self.choose_file("input")

    def apply_theme(self, mode: str | None = None) -> None:
        resolved = mode if mode in ("dark", "light") else current_theme_mode()
        self._theme_mode = resolved
        p = get_palette(resolved)
        self.setStyleSheet(build_stylesheet(resolved))
        for bar in (self.top_ribbon_bar, self.context_ribbon_bar):
            if bar.layout() is not None:
                bar.layout().setContentsMargins(4, 1, 4, 1)
        self.theme_action.setText(theme_toggle_label(resolved))
        self.theme_action.setIcon(icon("theme", resolved))
        self.theme_toggle_button.setText(theme_toggle_label(resolved))
        self.theme_toggle_button.setIcon(icon("theme", resolved))
        self.history_toggle.setIcon(icon("history", resolved))
        self.add_program_button.setIcon(icon("add_program", resolved))
        self.input_more_button.setIcon(icon("connect", resolved))
        for action, icon_name in (
            (self.file_actions["new"], "new"),
            (self.file_actions["open"], "open"),
            (self.file_actions["save"], "save"),
            (self.file_actions["save_as"], "save_as"),
            (self.connect_action, "connect"),
            (self.disconnect_action, "disconnect"),
            (self.remove_action, "remove"),
            (self.restore_action, "restore"),
            (self.refresh_action, "refresh"),
            (self.optimization_action, "mdo"),
            (self.model_viewer_action, "viewer"),
            (self.material_study_action, "material"),
            (self.program_settings_action, "settings"),
            (self.diagnostics_action, "diagnostics"),
            (self.fit_action, "fit"),
            (self.reset_view_action, "zoom_in"),
            (self.ribbon_add_cad_action, "geometry"),
            (self.ribbon_add_prep_action, "mesh"),
            (self.ribbon_add_prepomax_action, "mesh"),
            (self.ribbon_add_gmsh_action, "mesh"),
            (self.ribbon_add_calculix_action, "solver"),
            (self.ribbon_add_opencourant_action, "solver"),
            (self.ribbon_add_paraview_action, "result"),
            (self.ribbon_add_material_action, "material"),
            (self.ribbon_add_expert_action, "expert"),
            (self.ribbon_assign_file_action, "open"),
            (self.ribbon_units_action, "units"),
            (self.ribbon_import_action, "import"),
            (self.ribbon_open_selected_action, "open_external"),
            (self.ribbon_history_action, "history"),
        ):
            action.setIcon(icon(icon_name, resolved))
        for idx, (kind, title, _sub) in enumerate(SYSTEM_KINDS):
            system_icon = icon(_KIND_ICONS[kind], resolved)
            self.add_program_actions[_system_program_id(kind, title)].setIcon(system_icon)
            self.toolbox.item(idx).setIcon(system_icon)
        self.fit_button.setIcon(_fit_icon(str(p["text_primary"])))
        self.empty_hint.setDefaultTextColor(QColor(str(p["text_muted"])))
        self.view.setBackgroundBrush(QBrush(QColor(str(p["canvas_bg"]))))
        palette = self.view.palette()
        palette.setColor(QPalette.Base, QColor(str(p["canvas_bg"])))
        palette.setColor(QPalette.Window, QColor(str(p["canvas_bg"])))
        self.view.setPalette(palette)
        for box in self.boxes.values():
            box.update()
        for connector in self.connectors:
            connector.refresh()
        self.view.viewport().update()
        self.toolbox.viewport().update()
        if hasattr(self, "selection_name"):
            self._selection_changed()

    def _show_history(self, shown: bool) -> None:
        self.history_dock.setVisible(shown)
        if shown:
            self.resizeDocks([self.history_dock], [130], Qt.Vertical)

    def _settings_view_chosen(self, *_):
        self._first_settings = False

    def _show_first_settings(self):
        if self._first_settings:
            self.settings_dock.show()
            self._first_settings = False

    def _title(self) -> None:
        self.setWindowTitle(f"{self.project.name}{' *' if self._dirty else ''} — CAELAB Workbench")

    def _mark_dirty(self) -> None:
        if not self._loading:
            self._dirty = True
            self._title()

    def _message(self, text: str, *, persistent: bool = False) -> None:
        # Only compose user-facing action text here; service diagnostics are translated at their boundary.
        first, *following = text.splitlines()
        self._current_message = first + (' — ' + following[0] if following else '')
        self._render_current_message()
        self._message_timer.stop()
        if not persistent:
            self._message_timer.start(7000)
        self.status.setToolTip(text)
        self.log.moveCursor(self.log.textCursor().MoveOperation.End)
        if self.log.toPlainText():
            self.log.insertPlainText('\n')
        self.log.insertPlainText(text)

    def _render_current_message(self) -> None:
        text = getattr(self, "_current_message", "")
        self.status.setText(self.status.fontMetrics().elidedText(
            text, Qt.ElideRight, max(50, self.status.width())) if self.isVisible() else text)

    def _clear_message(self):
        self._current_message = ''
        self.status.clear()
        self.status.setToolTip('')

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "status"):
            QTimer.singleShot(0, self._render_current_message)

    def _short_path(self, path: str) -> str:
        base = (self.project.path.parent if self.project.path else Path.cwd()).resolve()
        selected = Path(path).resolve()
        if selected.is_relative_to(base):
            return selected.relative_to(base).as_posix()
        root = self.project.run_store
        references = {Path(ref.path).resolve() for node in self.project.nodes.values()
                      for ref in node.files.values()
                      if root is None or not Path(ref.path).resolve().is_relative_to(root.resolve())}
        # Past receipt inputs may no longer be registered. Do not invent a short
        # context for them; the exact source remains more useful than ambiguity.
        if selected not in references:
            return str(selected)
        internal_names = {normcase(other.relative_to(base).as_posix())
                          for other in references if other.is_relative_to(base)}
        for count in range(2, len(selected.parts) + 1):
            candidate = Path(*selected.parts[-count:]).as_posix()
            other_names = {normcase(Path(*other.parts[-count:]).as_posix())
                           for other in references if other != selected and not other.is_relative_to(base)}
            if normcase(candidate) not in internal_names | other_names:
                return candidate
        return str(selected)

    def _is_run_file(self, path) -> bool:
        root = self.project.run_store
        return root is not None and Path(path).resolve().is_relative_to(root.resolve())

    def _summary_file_name(self, path: str) -> tuple[str, str]:
        return (Path(path).name if self._is_run_file(path) else self._short_path(path)), ''

    def _file_tooltip(self, path: str) -> str:
        return Path(path).name if self._is_run_file(path) else str(Path(path).resolve())

    def _error(self, text: str, error: Exception) -> None:
        message = f"{text}. {_problem_text(error)}"
        self._message(message, persistent=True)
        QMessageBox.warning(self, text, message)

    def _confirm_transition(self) -> bool:
        if not self._dirty:
            return True
        answer = QMessageBox.question(
            self, "저장하지 않은 변경", "현재 프로젝트의 변경을 저장하시겠습니까?",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save)
        if answer == QMessageBox.Cancel:
            return False
        return self.save_project() if answer == QMessageBox.Save else True

    def new_project(self) -> bool:
        if not self._confirm_transition():
            return False
        self._cad_context_epoch += 1
        self._cad_context_project = None
        self._last_selected_cad_node = None
        self._last_selected_cad_program = None
        self.project = self.workbench.new_native_project()
        self._project_revision = None
        self._dirty = False
        self._show_project()
        return True

    def open_project(self, path: str | Path | None = None, *, confirm: bool = True) -> bool:
        if path is None:
            path, _filter = QFileDialog.getOpenFileName(self, "프로젝트 열기", "", PROJECT_FILTER)
        if not path or (confirm and not self._confirm_transition()):
            return False
        try:
            project = self.workbench.open_native_project(path)
        except Exception as error:
            self._error("프로젝트를 열지 못했습니다", error)
            return False
        self._cad_context_epoch += 1
        self._cad_context_project = None
        self._last_selected_cad_node = None
        self._last_selected_cad_program = None
        self.project = project
        from caelab.project import file_revision
        self._project_revision = file_revision(project.path)
        self._dirty = False
        self._show_project()
        self._message(f"프로젝트를 열었습니다: {self._short_path(self.project.path)}" +
                      ('\n' + '\n'.join(self._project_notes()) if project.issues else ''))
        return True

    def save_project(self, path: str | Path | None = None) -> bool:
        if path is None and self.project.path is None:
            return self.save_project_as()
        previous_path = self.project.path
        try:
            self.workbench.save_native_project(self.project, path, expected_revision=self._project_revision)
        except Exception as error:
            self._error("프로젝트를 저장하지 못했습니다", error)
            return False
        self._dirty = False
        from caelab.project import file_revision
        self._project_revision = file_revision(self.project.path)
        self._title()
        message = f"프로젝트를 저장했습니다: {self._short_path(self.project.path)}"
        if previous_path and previous_path != self.project.path:
            message += "\n실행 기록과 대화는 복사했습니다. CAD·INP 원본은 기존 파일을 계속 참조합니다."
        self._message(message)
        return True

    def save_project_as(self) -> bool:
        path, _filter = QFileDialog.getSaveFileName(
            self, "다른 이름으로 저장", str(self.project.path or "project.json"), PROJECT_FILTER)
        return self.save_project(path) if path else False

    def open_model_viewer(self) -> None:
        from .main_window import MainWindow

        viewer = MainWindow(self.workbench)
        viewer.setAttribute(Qt.WA_DeleteOnClose)
        self._model_viewers.append(viewer)
        viewer.destroyed.connect(lambda: self._model_viewers.remove(viewer))
        viewer.show()

    def open_material_study(self) -> None:
        try:
            from .material_study import MaterialStudyWindow

            window = MaterialStudyWindow(parent=self)
        except Exception as error:
            self._error("재료 연구실을 열지 못했습니다", error)
            return
        window.setWindowFlag(Qt.Window)
        window.setAttribute(Qt.WA_DeleteOnClose)
        self._material_study_windows.append(window)
        window.destroyed.connect(lambda: self._material_study_windows.remove(window))
        window.show()

    def open_program_settings(self) -> None:
        registry_path = Path(self.workbench.registry_path or os.environ.get("CAELAB_INSTALL_REGISTRY")
                             or default_install_registry_path()).expanduser().resolve()
        try:
            dialog = ExternalProgramsDialog(registry_path, self.workbench.programs(), self)
        except (OSError, ValueError) as error:
            self._error("외부 프로그램 경로를 읽지 못했습니다", error)
            return
        if dialog.exec() == QDialog.Accepted:
            self.workbench.registry_path = registry_path
            os.environ["CAELAB_INSTALL_REGISTRY"] = str(registry_path)
            self._reflect_programs()
            self._selection_changed()
            self._message("외부 프로그램 경로를 저장했습니다.")

    def _invoke_bundle_diagnostics(self, output_dir: Path) -> int:
        completed = subprocess.run(
            [sys.executable, "-m", "apps.workbench_qt.bundle_diagnostics", "--output", str(output_dir)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return int(completed.returncode)

    def run_bundle_diagnostics(self, output_dir: Path | None = None) -> dict:
        if output_dir is None:
            base = Path(tempfile.mkdtemp(prefix="caelab-diag-"))
            output_dir = base / "run"
        code = self._invoke_bundle_diagnostics(output_dir)
        report_file = output_dir / "diagnostics.json"
        if report_file.is_file():
            return json.loads(report_file.read_text(encoding="utf-8"))
        return {"status": "passed" if code == 0 else "failed", "returncode": code}

    def open_system_diagnostics(self) -> SystemDiagnosticsDialog:
        dialog = SystemDiagnosticsDialog(self, self.workbench.programs())
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        self._diagnostics_windows.append(dialog)
        dialog.destroyed.connect(lambda: self._diagnostics_windows.remove(dialog) if dialog in self._diagnostics_windows else None)
        dialog.show()
        return dialog

    def open_optimization_panel(self) -> None:
        selected = self._selected_boxes()
        node_id = selected[0].node_id if len(selected) == 1 else None
        if node_id is not None and (self._dirty or self.project.path is None):
            if not self.save_project():
                return
        try:
            with _child_ui_environment(
                theme_mode=current_theme_mode(),
                language=current_ui_language("ko"),
            ):
                record = self.workbench.launch_mdo_studio(
                    project=self.project if node_id is not None else None, node_id=node_id)
            if record.state == "failed":
                raise ValueError(record.error)
        except Exception as error:
            self._error("MDO Studio를 열지 못했습니다", error)
            return
        self._message("독립 MDO Studio를 열었습니다.")

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._confirm_transition():
            self.run_timer.stop()
            event.accept()
        else:
            event.ignore()

    def _show_project(self) -> None:
        self._display_runs = {}
        self._run_signature = None
        self._loading = True
        self.scene.clearSelection()
        self.connectors.clear()
        self.boxes.clear()
        # Keep the empty-state item alive when replacing only the schematic.
        for item in list(self.scene.items()):
            if item is not self.empty_hint:
                self.scene.removeItem(item)
        for node in self.project.nodes.values():
            self._add_node_box(node)
        for connection in self.project.connections:
            self._draw_connection(connection.source_id, connection.target_id, connection.source_role)
        self._loading = False
        self.log.clear()
        self.empty_hint.setVisible(not self.boxes)
        self._reflect_programs()
        self._selection_changed()
        self._title()
        if self.boxes:
            self._show_first_settings()
        self._message("프로그램을 추가하고 입력 파일을 지정하세요." if not self.boxes
                      else "프로젝트를 열었습니다.")
        self.reset_view()
        self.view.centerOn(self.scene.itemsBoundingRect().center())
        self._pending_initial_project = self.project if self.boxes else None
        if self.boxes:
            project = self.project
            QTimer.singleShot(0, lambda: self._initial_view(project))

    def _initial_view(self, project):
        if self.project is not project or self._pending_initial_project is not project or not self.isVisible():
            return
        self._pending_initial_project = None
        # Only opening a project establishes a new view. Later resize/selection
        # and dock changes retain the user's view, including clamped scroll.
        rect = self.scene.itemsBoundingRect().adjusted(-12, -12, 12, 12)
        viewport = self.view.viewport()
        if rect.isEmpty():
            return
        scale = min(1.0, viewport.width() / rect.width(), viewport.height() / rect.height())
        if 0.0 < scale < 1.0:
            self.view.scale(scale, scale)
        for bar in (self.view.horizontalScrollBar(), self.view.verticalScrollBar()):
            bar.setValue(bar.minimum())

    def showEvent(self, event):
        super().showEvent(event)
        project = getattr(self, '_pending_initial_project', None)
        if project is not None:
            QTimer.singleShot(0, lambda: self._initial_view(project))

    def _add_node_box(self, node) -> SystemBox:
        candidates = [(title, sub) for kind, title, sub in SYSTEM_KINDS if kind == node.kind]
        title, sub = next(((title, sub) for title, sub in candidates
                           if _system_program_id(node.kind, title) == node.program_id),
                          candidates[0] if candidates else (node.kind, node.program_id))
        box = SystemBox(node.kind, title, sub)
        box.node_id = node.id
        box.setPos(*node.position)
        box._on_move.append(lambda: self._position_changed(box))
        self.boxes[node.id] = box
        self.scene.addItem(box)
        for connector in self.connectors:
            connector.refresh()
        return box

    def add_box(self, kind: str, program_id: str | None = None) -> SystemBox:
        node = self.workbench.add_program_node(self.project, kind, program_id or _PROGRAM_IDS[kind], position=None)
        box = self._add_node_box(node)
        self.empty_hint.setVisible(False)
        self.scene.clearSelection()
        box.setSelected(True)
        self._show_first_settings()
        self._mark_dirty()
        self._reflect_programs()
        self.view.centerOn(box)
        return box

    def _position_changed(self, box: SystemBox) -> None:
        self.project.nodes[box.node_id].position = (box.pos().x(), box.pos().y())
        for connector in self.connectors:
            if box not in (connector.src, connector.dst):
                connector.refresh()
        self._mark_dirty()

    def _selected_boxes(self) -> list[SystemBox]:
        return [item for item in self.scene.selectedItems() if isinstance(item, SystemBox)]

    def _file_owner(self, node_id, role='input'):
        seen = set()
        while role == 'input' and node_id not in seen:
            seen.add(node_id)
            edge = next((edge for edge in self.project.connections if edge.target_id == node_id), None)
            if edge is None:
                break
            node_id, role = edge.source_id, edge.source_role
        return node_id, role

    def _display_input(self, node_id):
        reference = self.workbench.input_file(self.project, node_id)
        node = self.project.nodes[node_id]
        if node.kind != 'results' or node.program_id not in {'paraview', 'prepomax'}:
            return reference
        owner, role = self._file_owner(node_id)
        run = self._display_runs.get(owner) if role == 'output' else None
        if run is None:
            # A broken or removed selection must not fall back to the previous solver output.
            if role == 'output' and reference and self._is_run_file(reference.path):
                return None
            return reference
        if not run.finished_at:
            return reference
        from caelab.native.evidence import recorded_result_reference

        try:
            return recorded_result_reference(run, native_format='frd' if node.program_id == 'prepomax' else None)
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
            return None

    def _box_name(self, box):
        reference = self._display_input(box.node_id) or self.project.nodes[box.node_id].files.get('output')
        return f'{box.title} · {self._summary_file_name(reference.path)[0]}' if reference else box.title

    @staticmethod
    def _distinct_choices(pairs):
        counts = {}
        for _, label in pairs:
            counts[label] = counts.get(label, 0) + 1
        seen, result = {}, {}
        for node_id, label in pairs:
            seen[label] = seen.get(label, 0) + 1
            result[node_id] = label if counts[label] == 1 else f'{label} ({seen[label]})'
        return result

    def _calculation_result(self, node_id, role, reference):
        owner_id, owner_role = self._file_owner(node_id, role)
        return bool(reference and owner_role == 'output'
                    and self.project.nodes[owner_id].kind == 'analysis'
                    and self._is_run_file(reference.path))

    def _selection_changed(self) -> None:
        selected = self._selected_boxes()
        mode = getattr(self, "_theme_mode", None)
        p = get_palette(mode)
        self.exec_metrics_title.clear()
        self.exec_metrics_body.clear()
        self.exec_metrics_card.hide()
        if not selected:
            self.project_brief_title.setText(f"프로젝트 개요 — {self.project.name}")
            problems = sum(1 for box in self.boxes.values() if box.has_warning or box.has_error)
            self.project_brief_body.setText(
                f"프로그램 {len(self.boxes)}개 · 연결 {len(self.project.connections)}개 · 확인 필요 {problems}개\n"
                "프로그램 상자를 선택하면 입력과 출력을 확인하고 전용 프로그램을 열 수 있습니다.")
            self.project_brief_card.show()
        else:
            self.project_brief_title.clear()
            self.project_brief_body.clear()
            self.project_brief_card.hide()
        self.connect_action.setEnabled(bool(selected) and len(self.boxes) > 1)
        self.selection_connect_button.setVisible(len(selected) == 2)
        self.remove_action.setEnabled(len(selected) == 1)
        self.disconnect_action.setEnabled(len(selected) == 1 and any(
            edge.target_id == selected[0].node_id for edge in self.project.connections))
        self.restore_action.setEnabled(bool(self.project.removed_nodes))
        self.settings_body.setVisible(len(selected) == 1)
        self.open_button.setVisible(len(selected) == 1)
        self.program_summary.clear()
        self.program_summary.hide()
        self.program_status_badge.clear()
        self.program_status_badge.hide()
        self.connection_role_label.clear()
        self.connection_role_label.hide()
        self.run_summary.clear()
        self.run_summary.hide()
        self.program_choice_row.hide()
        self.document_section.hide()
        if len(selected) != 1:
            if self._last_selected_cad_node is not None:
                self._cad_context_epoch += 1
                self._cad_context_project = None
                self._last_selected_cad_node = None
                self._last_selected_cad_program = None
            self.cad_editor.clear_context()
            self.cad_editor.hide()
            for value in (self.input_value, self.output_value):
                value.clear()
                value.setToolTip('')
            self.selection_name.setText('상자 연결' if len(selected) == 2 else '프로그램 선택')
            if len(selected) == 2:
                self.program_summary.setText(' ↔ '.join(self._box_name(box) for box in selected))
                self.program_summary.show()
            return
        box = selected[0]
        node = self.project.nodes[box.node_id]
        if node.kind == 'geometry':
            if (self._cad_context_project is not self.project
                    or node.id != self._last_selected_cad_node
                    or node.program_id != self._last_selected_cad_program):
                self._cad_context_epoch += 1
                self._cad_context_project = self.project
                self._last_selected_cad_node = node.id
                self._last_selected_cad_program = node.program_id
            self.cad_editor.show()
            document = node.files.get('document')
            doc_state = self._file_status(document) if document else 'needs_input'
            from caelab.connections import ProgramStatus
            sanitized_statuses = [
                ProgramStatus(
                    spec=s.spec,
                    path=getattr(s, "path", None),
                    reason=_problem_text(getattr(s, "reason", "")) if getattr(s, "reason", "") else "",
                    source=getattr(s, "source", ""),
                    runtime_env=getattr(s, "runtime_env", {}),
                    host_os=getattr(s, "host_os", ""),
                    execution_environment=getattr(s, "execution_environment", "native"),
                )
                for s in self.workbench.programs()
            ]
            self.cad_editor.set_context(
                node, sanitized_statuses,
                document_state=doc_state,
                context_epoch=self._cad_context_epoch,
            )
        else:
            if self._last_selected_cad_node is not None:
                self._cad_context_epoch += 1
                self._cad_context_project = None
                self._last_selected_cad_node = None
                self._last_selected_cad_program = None
            self.cad_editor.clear_context()
            self.cad_editor.hide()
        statuses = {status.spec.id: status for status in self.workbench.programs()}
        program = statuses.get(node.program_id)
        if node.kind in {'preprocessor', 'analysis', 'mesh', 'results'}:
            from caelab.connections import PROGRAMS
            role = {'preprocessor': 'preprocessor', 'analysis': 'solver', 'mesh': 'mesh', 'results': 'postprocessor'}[node.kind]
            # Hidden programs stay selected for projects that already use them.
            choices = [spec for spec in PROGRAMS
                       if (spec.offered() or spec.id == node.program_id)
                       and (spec.role == role or (node.kind == 'preprocessor' and spec.id == 'freecad')
                            or (node.kind == 'results' and spec.id == 'prepomax'))]
            self.program_choice.blockSignals(True)
            self.program_choice.clear()
            for spec in choices:
                label = 'FreeCAD FEM (기존 경로)' if node.kind == 'preprocessor' and spec.id == 'freecad' else spec.name
                self.program_choice.addItem(label, spec.id)
            if self.program_choice.findData(node.program_id) < 0:
                self.program_choice.addItem(node.program_id, node.program_id)
            self.program_choice.setCurrentIndex(self.program_choice.findData(node.program_id))
            self.program_choice.blockSignals(False)
            self.program_choice_row.show()
        self.selection_name.setText(_program_title(node.program_id, node.kind))
        if node.kind in {'research', 'expert'}:
            self.program_status_badge.setText('내장 모듈')
            self.program_status_badge.setStyleSheet(status_badge_style('ready', mode))
            self.program_status_badge.show()
        elif program is not None:
            self.program_status_badge.setText('연결됨' if program.available else '연결 필요')
            self.program_status_badge.setStyleSheet(status_badge_style('ready' if program.available else 'warning', mode))
            self.program_status_badge.show()
        role_summary = _CONNECTION_ROLE_SUMMARIES.get(node.program_id, '')
        if role_summary:
            self.connection_role_label.setText(role_summary)
            self.connection_role_label.show()
        reference = self._display_input(node.id)
        if node.kind == 'preprocessor':
            document = node.files.get('document')
            self.document_section.show()
            self.document_hint.setText(
                'CAELab Prep · caelab-mesher 통합 작업 문서(.caeprep)를 등록하세요. 내보낸 RAD는 솔버 입력 파일에 따로 등록합니다.'
                if node.program_id == 'caelab_prep' else
                '전처리 프로그램에서 저장한 프로젝트를 등록하면 이어서 편집할 수 있습니다.')
            self.document_value.setText(self._summary_file_name(document.path)[0] if document else '')
            self.document_value.setCursorPosition(0)
            self.document_value.setToolTip(self._file_tooltip(document.path) if document else '')
            self.document_value.setPlaceholderText('편집 문서 지정 안 됨')
            document_status = self._file_status(document) if document else 'needs_input'
            document_note = {'needs_input': '미지정', 'changed': '변경됨', 'stale': '갱신 필요', 'missing': '누락'}.get(document_status, '')
            self.document_summary.setText(('편집 문서 ' + document_note).rstrip())
            self.document_button.setText('문서 변경…' if document else '등록…')
            self.document_summary.setStyleSheet(
                f"color: {p['status_error_fg']}; font-weight: 600;" if document_status == 'missing' else
                f"color: {p['status_warning_fg']}; font-weight: 600;" if document_status in {'changed', 'stale'} else '')
            self.import_input_button.setVisible(document is not None)
            self.import_input_button.setText('형상·입력 가져오기' if node.program_id == 'prepomax' else '연결 입력 열기')
            self.import_input_button.setEnabled(reference is not None and self._file_status(reference) != 'missing'
                                                and bool(program and program.available))
        elif node.kind == 'research':
            mat_ref = node.files.get('material_study') or node.files.get('document')
            self.document_section.show()
            self.document_hint.setText(
                '실험 CSV 보정과 물성 카드·전처리 적용을 관리하는 재료 연구(.caemat.json)입니다. '
                '지정하지 않고 열면 프로젝트 전용 연구를 자동으로 생성합니다.')
            self.document_value.setText(self._summary_file_name(mat_ref.path)[0] if mat_ref else '')
            self.document_value.setCursorPosition(0)
            self.document_value.setToolTip(self._file_tooltip(mat_ref.path) if mat_ref else '')
            self.document_value.setPlaceholderText('열기 시 프로젝트 전용 연구 자동 생성')
            mat_status = self._file_status(mat_ref) if mat_ref else 'needs_input'
            mat_note = {'needs_input': '자동 생성 예정', 'changed': '변경됨', 'stale': '갱신 필요', 'missing': '누락'}.get(mat_status, '')
            self.document_summary.setText(('재료 연구 문서 ' + mat_note).rstrip())
            self.document_button.setText('문서 변경…' if mat_ref else '기존 연구 등록…')
            self.document_summary.setStyleSheet(
                f"color: {p['status_error_fg']}; font-weight: 600;" if mat_status == 'missing' else
                f"color: {p['status_warning_fg']}; font-weight: 600;" if mat_status in {'changed', 'stale'} else '')
            self.import_input_button.setVisible(False)
        direct = self._file_owner(node.id) == (node.id, 'input')
        editable = node.kind != 'expert'
        self.output_section.setVisible(editable)
        if node.kind in {'geometry', 'research'}:
            self.input_section.setVisible(reference is not None)
        else:
            self.input_section.setVisible(True)
        self.input_button.setText('파일 변경…' if reference else '파일 선택…')
        self.input_button.setVisible(editable and direct)
        self.input_more_button.setVisible(editable and not direct)
        self.owner_button.setVisible(not direct and editable and not self._needs_upstream(box))
        if not direct:
            owner_id, owner_role = self._file_owner(node.id)
            owner = self.boxes[owner_id]
            role_name = '입력' if owner_role == 'input' else '출력'
            self.owner_button.setText(f'{owner.title} {role_name}으로 이동')
        for summary, value, button, unit_button, role, ref in (
                (self.input_summary, self.input_value, self.input_button, self.input_units_button, 'input', reference),
                (self.output_summary, self.output_value, self.output_button, self.output_units_button, 'output', node.files.get('output'))):
            title = ('전처리 입력' if role == 'input' else '솔버 입력 파일') if node.kind == 'preprocessor' else ('입력 파일' if role == 'input' else '출력 파일')
            if node.kind == 'geometry' and role == 'output':
                if node.program_id == 'cadcraft':
                    title = '2D 교환 출력 (DXF / SVG)'
                elif ref is None or Path(ref.path).suffix.lower() in {'.step', '.stp', '.brep'}:
                    title = '교환 형상 출력 (STEP 등)'
            saved_result = bool(role == 'output' and node.kind == 'analysis' and ref and self._is_run_file(ref.path))
            if saved_result:
                title = '선택 계산 결과'
            status = self._file_status(ref) if ref else 'needs_input'
            if status == 'stale':
                note = '이전 입력의 결과' if self._calculation_result(node.id, role, ref) else '갱신 필요'
            else:
                note = {'ready': '', 'needs_input': '미지정', 'changed': '변경됨', 'missing': '누락'}.get(status, '상태 미확인')
            summary.setText(f'{title} {note}'.rstrip())
            summary.setStyleSheet(
                f"color: {p['status_error_fg']}; font-weight: 600;" if status == 'missing' else
                f"color: {p['status_warning_fg']}; font-weight: 600;" if status in {'stale', 'changed'} else
                f"color: {p['text_primary']}; font-weight: 600;")
            value.setText(self._summary_file_name(ref.path)[0] if ref else '')
            value.setCursorPosition(0)
            value.setPlaceholderText('파일 지정 안 됨')
            value.setToolTip(self._file_tooltip(ref.path) if ref else '')
            summary.setToolTip('')
            unit_button.setText('단위…' if ref and ref.units else '단위 지정…')
            unit_button.setEnabled(bool(ref and not self._is_run_file(ref.path)))
            unit_button.setToolTip('')
            unit_value = self.input_units_value if role == 'input' else self.output_units_value
            unit_row = self.input_units_row if role == 'input' else self.output_units_row
            unit_row.setVisible(ref is not None)
            unit_value.setText(', '.join(ref.units.values()) if ref and ref.units else '미확인')
            unit_value.setToolTip(', '.join(f'{UNIT_LABELS.get(key, key)}: {value}' for key, value in ref.units.items())
                                  if ref and ref.units else '')
            unit_button.setText('변경…' if ref and ref.units else '지정…')
            unit_button.setAccessibleName(f'{title} 단위 ' + ('변경' if ref and ref.units else '지정'))
            unit_button.setVisible(bool(editable and ref and not self._is_run_file(ref.path)))
            if role == 'output':
                button.setText('파일 등록…' if ref is None else '파일 변경…')
                button.setToolTip('전용 프로그램에서 작성한 출력 파일 등록' if ref is None else '등록한 출력 파일 변경')
                button.setEnabled(not saved_result)
            if role == 'output':
                for widget in (summary, value, unit_value):
                    widget.setVisible(editable)
                button.setVisible(editable and not saved_result)
                unit_button.setVisible(editable and bool(ref) and not saved_result)
        if program and not program.available:
            self.program_summary.setText(_problem_text(program.reason))
        if getattr(reference, 'warning', '') and self._file_status(reference) in {'ready', 'stale'}:
            self.program_summary.setText('\n'.join(filter(None, (self.program_summary.text(), reference.warning))))
        if node.kind == 'analysis' and self.project.path is not None:
            try:
                run = self.workbench.selected_native_run(self.project, node.id)
                if (run is not None and run.state == 'completed' and run.parse_state in {'readable', 'partial'}
                        and isinstance(run.result, dict) and bool(run.result)):
                    self.exec_metrics_title.setText('계산 결과 요약 — 이전 입력의 결과' if run.stale else '계산 결과 요약')
                    self.exec_metrics_title.setStyleSheet(status_badge_style('warning' if run.stale else 'ready', mode))
                    summary = run.result.get('summary') or {}
                    max_disp = summary.get('max_displacement')
                    len_unit = (run.units or {}).get('length') or '(단위 미확인)'
                    disp_line = f"최대 변위: {max_disp:.4g} {len_unit}" if isinstance(max_disp, (int, float)) else '최대 변위: 미확인'
                    lines = [disp_line]
                    d_nodes, m_nodes = summary.get('displacement_node_count'), summary.get('mesh_node_count')
                    if isinstance(d_nodes, int) and isinstance(m_nodes, int) and m_nodes > 0:
                        lines.append(f"변위 절점: {d_nodes:,} / {m_nodes:,}")
                    finished = getattr(run, 'finished_at', None)
                    if isinstance(finished, str) and finished.strip():
                        lines.append(f"완료 시각: {finished[:19].replace('T', ' ')}")
                    self.exec_metrics_body.setText('\n'.join(lines))
                    self.exec_metrics_card.show()
                if run:
                    self.output_summary.setText('선택 계산 결과 — ' + _run_text(run))
                    self.output_value.setPlaceholderText('결과 파일 없음')
                    self.output_button.setEnabled(False)
                    self.output_units_button.setEnabled(False)
                    self.output_button.hide()
                    self.output_units_button.hide()
            except (OSError, ValueError, RuntimeError) as error:
                self.run_summary.setText(_problem_text(error))
        elif node.state == 'failed' and node.reason:
            problems = [self.program_summary.text(), _problem_text(node.reason)]
            self.program_summary.setText('\n'.join(dict.fromkeys(filter(None, problems))))
        self.open_button.setText(self._default_label(box))
        self.open_button.setEnabled(not (program and not program.available and not self._needs_file(box))
                                    or node.kind in {'analysis', 'expert', 'research'} or self._needs_upstream(box))
        self.program_summary.setVisible(bool(self.program_summary.text()) and self.cad_editor.isHidden())
        self.run_summary.setVisible(bool(self.run_summary.text()))

    def _needs_file(self, box):
        if box.kind == 'research':
            mat_ref = self.project.nodes[box.node_id].files.get('material_study') or self.project.nodes[box.node_id].files.get('document')
            return mat_ref is not None and self._file_status(mat_ref) == 'missing'
        if box.kind in {'preprocessor', 'geometry'}:
            document = self.project.nodes[box.node_id].files.get('document')
            if document is not None:
                return self._file_status(document) == 'missing'
        reference = self._display_input(box.node_id)
        direct = self._file_owner(box.node_id) == (box.node_id, 'input')
        return direct and box.kind in {'geometry', 'preprocessor', 'mesh', 'results'} and (reference is None or self._file_status(reference) == 'missing')

    def _needs_upstream(self, box):
        if box.kind in {'preprocessor', 'geometry'} and self.project.nodes[box.node_id].files.get('document') is not None:
            return False
        reference = self._display_input(box.node_id)
        return (box.kind in {'geometry', 'preprocessor', 'mesh', 'results'}
                and self._file_owner(box.node_id) != (box.node_id, 'input')
                and (reference is None or self._file_status(reference) == 'missing'))

    def _default_label(self, box):
        if self._needs_upstream(box):
            return self._owner_label(box.node_id)
        if self._needs_file(box):
            if box.kind == 'research':
                return '연구 문서 다시 지정…'
            if (box.kind in {'preprocessor', 'geometry'}
                    and self.project.nodes[box.node_id].files.get('document')):
                return '편집 문서 다시 지정…'
            if box.kind == 'geometry' and self.project.nodes[box.node_id].program_id in {'solidcraft', 'cadcraft'}:
                return '편집 문서 등록…'
            return '입력 파일 지정…' if box.kind != 'results' else '결과 파일 지정…'
        if box.kind == 'preprocessor':
            name = box.title
            if self.project.nodes[box.node_id].files.get('document'):
                return f'{name} 편집 문서 열기'
            return f'{name}로 입력 가져오기' if self.project.nodes[box.node_id].program_id == 'prepomax' else f'{name} 열기'
        if box.kind == 'geometry':
            node = self.project.nodes[box.node_id]
            title = _program_title(node.program_id, node.kind)
            return f'{title} 열기'
        return {'mesh': 'Gmsh 열기', 'analysis': '해석창 열기',
                'results': f'{box.title} 열기', 'research': '재료 연구실 열기',
                'expert': '전문가 대화 열기'}.get(box.kind, '프로그램 열기')

    def _owner_label(self, node_id):
        owner_id, role = self._file_owner(node_id)
        return f"{self.boxes[owner_id].title} {'입력' if role == 'input' else '출력'}으로 이동"

    def _cad_request_node(self, node_id: str):
        selected = self._selected_boxes()
        if (self._cad_context_project is not self.project or len(selected) != 1
                or selected[0].node_id != node_id or node_id != self._last_selected_cad_node):
            return None
        node = self.project.nodes.get(node_id)
        if node is None or node.kind != 'geometry' or node.program_id != self._last_selected_cad_program:
            return None
        return node

    def _on_cad_program_change_requested(self, node_id: str, requested_program_id: str) -> bool:
        node = self._cad_request_node(node_id)
        if node is None or node.program_id == requested_program_id:
            return False
        failure = None
        try:
            self.workbench.set_node_program(self.project, node_id, requested_program_id)
        except Exception as exc:
            failure = exc
        finally:
            # A backend error can follow a retained model change; rebind that state.
            self._mark_dirty()
            self._reflect_programs()
            self._selection_changed()
        if failure is not None:
            self._error('CAD 프로그램을 변경하지 못했습니다', failure)
            return False
        return True

    def _on_cad_document_registration_requested(self, node_id: str, chosen_path: str) -> bool:
        node = self._cad_request_node(node_id)
        if not chosen_path or node is None:
            return False
        previous_document = node.files.get('document')
        failure = None
        try:
            self.workbench.set_node_file(self.project, node_id, chosen_path, role='document')
        except Exception as exc:
            failure = exc
            retained = node.files.get('document')
            if isinstance(exc, OSError) and retained is not None and retained is not previous_document:
                getattr(self, '_file_status_cache', {}).pop(retained.path, None)
        finally:
            self._mark_dirty()
            self._reflect_programs()
            self._selection_changed()
        if failure is not None:
            self._error('CAD 편집 문서를 등록하지 못했습니다', failure)
            return False
        return True

    def change_selected_program(self, _index=None) -> bool:
        selected = self._selected_boxes()
        if len(selected) != 1:
            return False
        program_id = self.program_choice.currentData()
        node = self.project.nodes[selected[0].node_id]
        if not program_id or program_id == node.program_id:
            return False
        try:
            self.workbench.set_node_program(self.project, node.id, program_id)
        except Exception as error:
            self._error('프로그램을 변경하지 못했습니다', error)
            self._selection_changed()
            return False
        self._mark_dirty()
        self._reflect_programs()
        self._selection_changed()
        self._message('프로그램을 변경했습니다. 편집 문서와 출력 파일이 새 프로그램에 맞는지 확인하세요.')
        return True

    def import_selected_input(self) -> None:
        selected = self._selected_boxes()
        if len(selected) == 1 and selected[0].kind == 'preprocessor':
            self.open_box(selected[0], use_input=True)

    def _node_note(self, node, reference) -> str:
        if getattr(reference, 'warning', '') and self._file_status(reference) in {'ready', 'stale'}:
            return reference.warning
        return _problem_text(node.reason) if node.state == 'failed' and node.reason else ''

    def select_input_owner(self):
        selected = self._selected_boxes()
        if len(selected) != 1:
            return
        node_id, role = self._file_owner(selected[0].node_id)
        self.scene.clearSelection()
        self.boxes[node_id].setSelected(True)
        self.settings_dock.show()
        (self.input_button if role == 'input' else self.output_button).setFocus()

    def edit_units(self, role='input'):
        selected = self._selected_boxes()
        if len(selected) != 1:
            return False
        node_id, role = self._file_owner(selected[0].node_id, role)
        reference = self.project.nodes[node_id].files.get(role)
        if reference is None or self._is_run_file(reference.path):
            return False
        units = self._ask_file_units(reference.path, reference.units)
        if units is None:
            return False
        if units == reference.units:
            return True
        try:
            self.workbench.set_node_file_units(self.project, node_id, units, role=role)
        except Exception as error:
            self._error('단위를 변경하지 못했습니다', error)
            return False
        self._mark_dirty()
        self._reflect_programs()
        self._selection_changed()
        self._message(f'파일 단위를 변경했습니다: {self._summary_file_name(reference.path)[0]}')
        return True

    def choose_file(self, role: str = "input") -> bool:
        selected = self._selected_boxes()
        if len(selected) != 1:
            return False
        box = selected[0]
        node = self.project.nodes[box.node_id]
        project, program_id, context_epoch = self.project, node.program_id, self._cad_context_epoch
        if role == 'output' and not self.output_button.isEnabled():
            return False
        if role in {'document', 'material_study'}:
            if box.kind == 'research':
                role = 'material_study'
                title = '재료 연구 문서 지정'
                file_filter = _DOCUMENT_FILTERS['caelab_material_study']
            else:
                title = 'CAD 편집 문서 지정' if box.kind == 'geometry' else '전처리 편집 문서 지정'
                file_filter = _DOCUMENT_FILTERS.get(node.program_id, '편집 문서 (*);;모든 파일 (*)')
        elif role == 'output':
            title = '작성한 솔버 입력 지정' if box.kind == 'preprocessor' else '작성한 출력 지정'
            file_filter = ('RAD 솔버 입력 (*.rad);;모든 파일 (*)' if node.program_id == 'caelab_prep' else
                           'CalculiX 입력 (*.inp);;모든 파일 (*)' if node.program_id == 'prepomax' else OUTPUT_FILTER)
            if box.kind == 'geometry':
                if node.program_id == 'cadcraft':
                    title, file_filter = '작성한 2D 교환 출력 지정', '2D 교환 출력 (*.dxf *.svg);;모든 파일 (*)'
                else:
                    title, file_filter = '작성한 교환 형상 지정', 'CAD 교환 형상 (*.step *.stp *.brep);;모든 파일 (*)'
        else:
            title = '상위 연결 대신 사용할 입력 파일' if self._file_owner(box.node_id) != (box.node_id, 'input') else '입력 파일 선택'
            file_filter = _FILE_FILTERS.get(box.kind, '모든 파일 (*)')
            if box.kind == 'preprocessor':
                file_filter = _PREPROCESSOR_INPUT_FILTERS.get(node.program_id, _FILE_FILTERS['preprocessor'])
            elif box.kind == 'geometry':
                file_filter = _DOCUMENT_FILTERS.get(node.program_id, file_filter)
        path, _filter = QFileDialog.getOpenFileName(
            self, title, '', file_filter)
        if not path:
            return False
        if role == 'document' and box.kind == 'geometry':
            if (self.project is not project or self.project.nodes.get(node.id) is not node
                    or node.program_id != program_id or self._cad_context_epoch != context_epoch):
                return False
            return self._on_cad_document_registration_requested(node.id, path)
        units = {} if role in {'document', 'material_study'} else self._ask_file_units(path)
        if units is None:
            return False
        return self.register_file(box.node_id, path, role, units)

    def _ask_file_units(self, path: str, current: dict | None = None) -> dict | None:
        dialog = QDialog(self)
        dialog.setWindowTitle("파일 단위 선언")
        layout = QFormLayout(dialog)
        selected_file = QLabel(path)
        selected_file.setWordWrap(True)
        layout.addRow("선택 파일", selected_file)
        layout.addRow(QLabel("사용한 단위를 입력하세요. 공란은 미확인으로 보존합니다."))
        fields = {}
        for name, label in UNIT_LABELS.items():
            field = QLineEdit()
            field.setObjectName(f"unit_{name}")
            field.setPlaceholderText("미확인")
            field.setText((current or {}).get(name, ""))
            layout.addRow(label, field)
            fields[name] = field
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec() != QDialog.Accepted:
            return None
        return {name: field.text().strip() for name, field in fields.items() if field.text().strip()}

    def register_file(self, node_id: str, path: str | Path, role: str = "input",
                      units: dict | None = None) -> bool:
        try:
            self.workbench.set_node_file(self.project, node_id, path, role=role,
                                         units=units, unit_source="user" if units else "unknown")
        except Exception as error:
            self._error(f"파일을 등록하지 못했습니다 ({self._summary_file_name(str(path))[0]})", error)
            return False
        self._mark_dirty()
        self._sync_connections()
        self._reflect_programs()
        self._selection_changed()
        role_name = {'input': '입력', 'output': '출력', 'document': '편집 문서', 'material_study': '재료 연구'}.get(role, role)
        self._message(f"{role_name} 파일을 등록했습니다: {self._summary_file_name(str(path))[0]}")
        return True

    def _sync_connections(self) -> None:
        for connector in self.connectors:
            connector.src._on_move.remove(connector.refresh)
            connector.dst._on_move.remove(connector.refresh)
            self.scene.removeItem(connector)
        self.connectors.clear()
        for connection in self.project.connections:
            self._draw_connection(connection.source_id, connection.target_id, connection.source_role)
        in_targets = {edge.target_id for edge in self.project.connections}
        out_sources = {edge.source_id for edge in self.project.connections}
        for idx, box in enumerate(self.boxes.values()):
            box.cell_code = chr(ord('A') + idx) if idx < 26 else f'S{idx + 1}'
            box.has_in_edge = box.node_id in in_targets
            box.has_out_edge = box.node_id in out_sources
            box.update()

    def _draw_connection(self, source_id: str, target_id: str, role: str) -> None:
        connector = Connector(self.boxes[source_id], self.boxes[target_id], self.boxes.values())
        connector.setToolTip(f"{self.boxes[source_id].title}의 {'입력' if role == 'input' else '출력'} 파일"
                             f" → {self.boxes[target_id].title} 입력")
        self.scene.addItem(connector)
        self.connectors.append(connector)

    def connect(self, source_id: str, target_id: str, source_role: str = "output") -> bool:
        try:
            self.workbench.connect_nodes(self.project, source_id, target_id, source_role=source_role)
        except Exception as error:
            self._error("상자를 연결하지 못했습니다", error)
            return False
        self._sync_connections()
        self._mark_dirty()
        self._reflect_programs()
        self._selection_changed()
        self._message(f"{self.boxes[source_id].title}의 {'입력' if source_role == 'input' else '출력'} 파일을 "
                      f"{self.boxes[target_id].title} 입력에 연결했습니다.")
        return True

    def connect_selected(self) -> None:
        boxes = self._selected_boxes()
        if not boxes or len(self.boxes) < 2:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("프로그램 연결")
        layout = QFormLayout(dialog)
        base_names = [(box.node_id, self._box_name(box)) for box in self.boxes.values()]
        names = self._distinct_choices(base_names)
        source = QComboBox()
        source.setObjectName('connection_source')
        for box in self.boxes.values():
            source.addItem(names[box.node_id], box.node_id)
        source.setCurrentIndex(source.findData(boxes[0].node_id))
        role = QComboBox()
        role.setObjectName('connection_role')
        role.addItem("등록한 출력 파일", "output")
        role.addItem("현재 사용하는 입력 파일", "input")
        target = QComboBox()
        target.setObjectName('connection_target')
        for box in self.boxes.values():
            target.addItem(names[box.node_id], box.node_id)
        target_id = boxes[1].node_id if len(boxes) == 2 else next(box.node_id for box in self.boxes.values() if box is not boxes[0])
        target.setCurrentIndex(target.findData(target_id))
        file_path = QLabel()
        file_path.setWordWrap(True)
        replacing = QLabel()
        replacing.setWordWrap(True)
        def describe():
            reference = (self.workbench.input_file(self.project, source.currentData())
                         if role.currentData() == "input" else
                         self.project.nodes[source.currentData()].files.get("output"))
            file_path.setText(self._summary_file_name(reference.path)[0] if reference else "파일 미지정")
            file_path.setToolTip(self._file_tooltip(reference.path) if reference else '')
            current = self.workbench.input_file(self.project, target.currentData())
            replacing.setText('기존 입력 대신 이 파일을 사용합니다.' if current or any(
                edge.target_id == target.currentData() for edge in self.project.connections) else '')
            buttons.button(QDialogButtonBox.Ok).setEnabled(source.currentData() != target.currentData())
        source.currentIndexChanged.connect(describe)
        role.currentIndexChanged.connect(describe)
        target.currentIndexChanged.connect(describe)
        layout.addRow("보내는 상자", source)
        layout.addRow("전달할 파일", role)
        layout.addRow("받는 상자", target)
        layout.addRow("실제 파일", file_path)
        layout.addRow(replacing)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        describe()
        for node_id, label in base_names:
            if names[node_id] != label:
                self.boxes[node_id].choice_title = self.boxes[node_id].title + names[node_id][len(label):]
                self.boxes[node_id].update()
        try:
            accepted = dialog.exec() == QDialog.Accepted
        finally:
            for box in self.boxes.values():
                box.choice_title = None
                box.update()
        if accepted:
            self.connect(source.currentData(), target.currentData(), role.currentData())

    def disconnect_selected(self):
        selected = self._selected_boxes()
        if len(selected) != 1:
            return False
        node_id = selected[0].node_id
        if not any(edge.target_id == node_id for edge in self.project.connections):
            return False
        try:
            self.workbench.disconnect_node_input(self.project, node_id)
        except Exception as error:
            self._error('연결을 해제하지 못했습니다', error)
            return False
        self._sync_connections()
        self._mark_dirty()
        self._reflect_programs()
        self._selection_changed()
        self._message('입력 연결을 해제했습니다. 사용할 입력을 지정하세요.')
        return True

    def remove_selected(self):
        selected = self._selected_boxes()
        if len(selected) != 1:
            return False
        box = selected[0]
        node = self.project.nodes[box.node_id]
        if node.files or any(edge.source_id == node.id or edge.target_id == node.id for edge in self.project.connections):
            answer = QMessageBox.question(self, '프로젝트에서 제거',
                f'{self._box_name(box)}을 프로젝트에서 제거하시겠습니까?\n파일과 계산·대화 기록은 지우지 않으며 편집 메뉴에서 복원할 수 있습니다.',
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
            if answer != QMessageBox.Yes:
                return False
        try:
            self.workbench.remove_program_node(self.project, node.id)
        except Exception as error:
            self._error('프로그램을 제거하지 못했습니다', error)
            return False
        self.boxes.pop(node.id)
        self.scene.removeItem(box)
        self._sync_connections()
        self.empty_hint.setVisible(not self.boxes)
        self._mark_dirty()
        self._reflect_programs()
        self._selection_changed()
        self._message(f'{box.title}을 프로젝트에서 제거했습니다.')
        return True

    def restore_program(self):
        if not self.project.removed_nodes:
            return False
        dialog = QDialog(self)
        dialog.setWindowTitle('제거한 프로그램 복원')
        layout = QFormLayout(dialog)
        choices = QComboBox()
        pairs = []
        for node in self.project.removed_nodes.values():
            title = _program_title(node.program_id, node.kind)
            reference = (
                node.files.get('material_study')
                or node.files.get('document')
                or node.files.get('input')
                or node.files.get('output')
            )
            label = f'{title} — {self._summary_file_name(reference.path)[0]}' if reference else title
            if node.kind == 'analysis' and self.project.path:
                try:
                    runs = self.workbench.native_runs(self.project, node.id)
                    matched = next((run for run in runs if reference and
                                    Path(reference.path).is_relative_to(run.workdir)), None)
                    run = matched or (runs[-1] if runs else None)
                    if run and run.input_path:
                        label = f'{title} — {self._summary_file_name(run.input_path)[0]}'
                except (OSError, ValueError, RuntimeError):
                    pass  # Existing file name/number remains usable when records cannot be read.
            pairs.append((node.id, label))
        for node_id, label in self._distinct_choices(pairs).items():
            choices.addItem(label, node_id)
        layout.addRow('프로그램', choices)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec() != QDialog.Accepted:
            return False
        try:
            node = self.workbench.restore_program_node(self.project, choices.currentData())
        except Exception as error:
            self._error('프로그램을 복원하지 못했습니다', error)
            return False
        box = self._add_node_box(node)
        self.empty_hint.hide()
        self.scene.clearSelection()
        box.setSelected(True)
        self._show_first_settings()
        self._mark_dirty()
        self._reflect_programs()
        self._selection_changed()
        self._message(f'{box.title}을 복원했습니다. 연결은 복원되지 않습니다.')
        return True

    def _context_menu(self, position):
        item = self.view.itemAt(position)
        if isinstance(item, SystemBox) and not item.isSelected():
            self.scene.clearSelection()
            item.setSelected(True)
        menu = QMenu(self)
        if self._selected_boxes():
            action = menu.addAction(self.open_button.text())
            action.setEnabled(len(self._selected_boxes()) == 1 and self.open_button.isEnabled())
            action.triggered.connect(self.open_selected)
            menu.addAction(self.connect_action)
            menu.addAction(self.disconnect_action)
            menu.addSeparator()
            menu.addAction(self.remove_action)
        else:
            menu.addMenu(self.add_program_menu)
        menu.exec(self.view.viewport().mapToGlobal(position))

    def refresh_files(self) -> None:
        before = [(node.state, node.reason) for node in self.project.nodes.values()]
        issues = self.workbench.refresh_native_project(self.project)
        if before != [(node.state, node.reason) for node in self.project.nodes.values()]:
            self._mark_dirty()
        self._reflect_programs()
        self._selection_changed()
        self._message("파일 상태를 확인했습니다." +
                      ('\n' + '\n'.join(self._project_notes()) if issues else ''))

    def _reflect_programs(self) -> None:
        statuses = {status.spec.id: status for status in self.workbench.programs()}
        in_targets = {edge.target_id for edge in self.project.connections}
        out_sources = {edge.source_id for edge in self.project.connections}
        for idx, (node_id, box) in enumerate(self.boxes.items()):
            box.cell_code = chr(ord('A') + idx) if idx < 26 else f'S{idx + 1}'
            box.has_in_edge = node_id in in_targets
            box.has_out_edge = node_id in out_sources
            node = self.project.nodes[node_id]
            program = statuses.get(node.program_id)
            box.subtitle = "프로그램 연결 필요" if program and not program.available else ""
            self._reflect_node(node_id)
            box.update()
        self._poll_runs()

    def _reflect_node(self, node_id: str) -> None:
        node, box = self.project.nodes[node_id], self.boxes[node_id]
        reference = self._display_input(node_id)
        unit_ref = reference or node.files.get('output')
        if unit_ref is not None and unit_ref.units:
            vals = [str(v).strip() for v in unit_ref.units.values() if str(v).strip()]
            box.unit_badge = '·'.join(vals[:3])
            box.unit_warning = False
        elif (unit_ref is not None and not unit_ref.units and node.kind in {'geometry', 'mesh', 'analysis'}
              and not self._is_run_file(unit_ref.path)):
            box.unit_badge = '단위 미확인'
            box.unit_warning = True
        else:
            box.unit_badge = ''
            box.unit_warning = False
        box.title = _program_title(node.program_id, node.kind)
        if node.kind == 'research':
            display_reference = node.files.get('material_study') or node.files.get('document')
        elif node.kind in {'preprocessor', 'geometry'}:
            display_reference = node.files.get('document')
        else:
            display_reference = None
        display_reference = display_reference or reference
        box.file_label = self._summary_file_name(display_reference.path)[0] if display_reference else "선택 파일 없음"
        box.set_state(node.state, self._node_note(node, reference))
        execution_state = node.state in {'queued', 'preparing', 'running', 'failed', 'cancelled', 'interrupted'}
        if display_reference is None and not execution_state:
            box.status_label = (
                '새 연구 준비됨'
                if node.kind == 'research'
                else ('결과 없음' if node.kind in {'results', 'expert'} else '입력 파일 미지정')
            )
        if reference and not execution_state:
            status = self._file_status(reference)
            if status in {'stale', 'changed', 'missing'}:
                box.status_error = status == 'missing'
                box.status_warning = status in {'stale', 'changed'}
                box.status_label = {'stale': '입력 파일 갱신 필요', 'changed': '입력 파일 변경됨',
                                    'missing': '입력 파일 누락'}[status]
                if status == 'stale' and self._calculation_result(node_id, 'input', reference):
                    box.status_label = '이전 입력의 결과'
        if _selection_changed_input(node, reference):
            # The connected file changed; this does not establish that a viewer
            # displayed it or that a discussion adopted it. Keep the stored state.
            status = self._file_status(reference)
            if status == "ready":
                box.status_label = "선택 자료 변경"
            else:
                box.set_state(status, self._node_note(node, reference))
                box.status_label = {'stale': '입력 파일 갱신 필요', 'changed': '입력 파일 변경됨',
                                    'missing': '입력 파일 누락'}.get(status, '')
                if status == 'stale' and self._calculation_result(node_id, 'input', reference):
                    box.status_label = '이전 입력의 결과'
        if (not execution_state and display_reference and self._file_status(display_reference) == 'ready'
                and (reference is None or self._file_status(reference) == 'ready')
                and node.kind in {'geometry', 'preprocessor', 'mesh'}):
            output = node.files.get('output')
            if output:
                output_status = self._file_status(output)
                box.status_label = {'stale': '출력 파일 갱신 필요', 'changed': '출력 파일 변경됨',
                                    'missing': '출력 파일 누락'}.get(output_status, '')
                box.status_warning = output_status in {'stale', 'changed', 'missing'}
                box.status_error = output_status == 'missing'
        if not execution_state and node.kind in {'preprocessor', 'geometry'} and node.files.get('document'):
            document_status = self._file_status(node.files['document'])
            if document_status in {'stale', 'changed', 'missing', 'unknown'}:
                box.status_label = {'stale': '편집 문서 갱신 필요', 'changed': '편집 문서 변경됨',
                                    'missing': '편집 문서 누락', 'unknown': '편집 문서 확인 불가'}[document_status]
                box.status_warning = document_status in {'stale', 'changed'}
                box.status_error = document_status in {'missing', 'unknown'}
        if not execution_state and node.kind == 'research' and node.files.get('material_study'):
            study_status = self._file_status(node.files['material_study'])
            if study_status in {'stale', 'changed', 'missing', 'unknown'}:
                box.status_label = {'stale': '연구 문서 갱신 필요', 'changed': '연구 문서 변경됨',
                                    'missing': '연구 문서 누락', 'unknown': '연구 문서 확인 불가'}[study_status]
                box.status_warning = study_status in {'stale', 'changed'}
                box.status_error = study_status in {'missing', 'unknown'}
        if getattr(reference, 'warning', ''):
            box.status_warning = True
        file_label = self._file_tooltip(display_reference.path) if display_reference else "입력 파일 없음"
        box.setToolTip(f"{box.title}\n{box.subtitle}\n{file_label}\n{self._node_note(node, reference)}")

    def _file_status(self, reference) -> str:
        # Polling should not hash an unchanged large result every second.
        try:
            stat = Path(reference.path).stat()
            metadata = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)
        except OSError:
            metadata = None
        key = (reference.path, reference.revision, reference.stale, metadata)
        cache = getattr(self, "_file_status_cache", {})
        if cache.get(reference.path, (None,))[0] != key:
            try:
                status = reference.status
            except OSError:
                # Retry after access recovers, even when file metadata is unchanged.
                cache.pop(reference.path, None)
                return 'unknown'
            cache[reference.path] = (key, status)
            self._file_status_cache = cache
        return cache[reference.path][1]

    def _poll_runs(self) -> None:
        if self.project.path is None:
            self._display_runs = {}
            return
        signature = []
        run_states = {}
        run_objects = {}
        for node_id, box in self.boxes.items():
            if box.kind != "analysis":
                continue
            try:
                run = self.workbench.selected_native_run(self.project, node_id)
                if run is None:
                    continue
                run_objects[node_id] = run
                state = "stale" if run.stale and run.state == "completed" else run.state
                run_states[node_id] = (state, _run_text(run))
                signature.append((node_id, run.id, run.state, run.parse_state, run.stale, run.error,
                                  tuple((stage.get('name'), stage.get('state')) for stage in run.snapshot.get('stages', []))))
            except (OSError, ValueError, RuntimeError) as error:
                run_states[node_id] = ("failed", _problem_text(error))
                signature.append((node_id, str(error)))
        # Selecting a run can replace/remove outputs and invalidate downstream nodes.
        self._display_runs = run_objects
        for node_id in self.boxes:
            self._reflect_node(node_id)
        for node_id, (state, reason) in run_states.items():
            box = self.boxes[node_id]
            box.set_state(state, reason)
            run = run_objects.get(node_id)
            if run is not None:
                box.status_label = _run_text(run)
                box.status_error = run.state == 'completed' and run.parse_state == 'failed'
                box.status_warning = bool(run.stale or run.parse_state in {'missing', 'partial', 'unsupported'})
        signature.extend((box.node_id, box.file_label, box.state, box.status_label,
                          box.status_warning, box.status_error) for box in self.boxes.values())
        signature = tuple(signature)
        if signature != getattr(self, "_run_signature", None):
            self._run_signature = signature
            self._selection_changed()

    def _project_notes(self) -> list[str]:
        notes = []
        for issue in self.project.issues:
            matched = False
            for node in self.project.nodes.values():
                for role, reference in node.files.items():
                    if issue.startswith(f'{node.id}.files.{role}:'):
                        label = self._summary_file_name(reference.path)[0]
                        state = STATE_LABELS.get(self._file_status(reference), '상태 미확인')
                        notes.append(f'{label}: {state}. 사용할 파일을 다시 확인하세요.')
                        matched = True
            if not matched:
                notes.append(_problem_text(issue))
        return list(dict.fromkeys(notes))

    def _scene_double_click(self, event) -> None:
        item = self.scene.itemAt(event.scenePos(), self.view.transform())
        if isinstance(item, SystemBox):
            self.scene.clearSelection()
            item.setSelected(True)
            self.open_selected()

    def open_selected(self) -> None:
        selected = self._selected_boxes()
        if len(selected) == 1:
            if self._needs_upstream(selected[0]):
                self.select_input_owner()
            elif self._needs_file(selected[0]):
                node = self.project.nodes[selected[0].node_id]
                if selected[0].kind == 'research':
                    role = 'material_study'
                else:
                    role = ('document' if (selected[0].kind in {'preprocessor', 'geometry'} and node.files.get('document'))
                            or (node.kind == 'geometry' and node.program_id in {'solidcraft', 'cadcraft'}) else 'input')
                self.choose_file(role)
            else:
                self.open_box(selected[0])

    def _open_native_material_study(self, node_id: str):
        from caelab.connections import LaunchRequest
        from caelab.materials.service import CalibrationStudyService
        from caelab.process_entry import desktop_environment, module_command

        if self.project.path is None or self.project.run_store is None:
            raise ValueError("프로젝트를 저장하고 재료 연구실 상자를 선택하세요.")
        node = self.project.nodes[node_id]
        mat_ref = node.files.get("material_study")
        if mat_ref is None:
            study_path = (self.project.run_store / "materials" / node_id / "study.caemat.json").resolve()
            if not study_path.exists():
                from .material_study import choose_new_study

                selected = choose_new_study(self, project_name=self.project.name)
                if selected is None:
                    return None
                name, model = selected
                study_path.parent.mkdir(parents=True, exist_ok=True)
                with CalibrationStudyService.create(study_path, name=name, model=model):
                    pass
            self.workbench.set_node_file(self.project, node_id, study_path, role="material_study")
            if not self.save_project():
                raise RuntimeError("프로젝트에 재료 연구 연결을 저장하지 못했습니다.")

        repo_root = Path(__file__).resolve().parents[2]
        with _child_ui_environment(
            theme_mode=current_theme_mode(),
            language=current_ui_language("ko"),
        ):
            request = LaunchRequest(
                module_command("apps.workbench_qt.material_study", "--project", str(self.project.path), "--node", node_id),
                repo_root,
                desktop_environment(),
                "caelab_material_study",
            )
            launch = self.workbench.jobs.launch(request)
        if launch.state == "failed":
            node.state = "failed"
            node.reason = launch.error or "재료 연구실 프로세스 실행 실패"
        else:
            node.state = "opened"
            node.reason = ""
        return launch

    def open_box(self, box: SystemBox, *, use_input: bool = False) -> None:
        if box.kind in {"analysis", "expert", "research"} and (self._dirty or self.project.path is None):
            answer = QMessageBox.question(
                self, "별도 프로그램 열기", "프로젝트를 저장한 뒤 별도 프로그램을 엽니다.",
                QMessageBox.Save | QMessageBox.Cancel, QMessageBox.Save)
            if answer != QMessageBox.Save or not self.save_project():
                return
        try:
            if box.kind == "analysis":
                launch = self.workbench.open_native_analysis(self.project, box.node_id)
            elif box.kind == "expert":
                launch = self.workbench.open_native_expert(self.project, box.node_id)
            elif box.kind == "research":
                launch = self._open_native_material_study(box.node_id)
                if launch is None:
                    return
            elif box.kind == "results" and self.workbench.resolve_evidence_run(self.project, box.node_id):
                launch = self.workbench.open_native_results(self.project, box.node_id)
            else:
                node = self.project.nodes.get(box.node_id)
                if node is not None and node.program_id == "caelab_prep":
                    with _child_ui_environment(
                        theme_mode=current_theme_mode(),
                        language=current_ui_language("ko"),
                    ):
                        launch = (self.workbench.open_program(self.project, box.node_id, use_input=True) if use_input
                                  else self.workbench.open_program(self.project, box.node_id))
                else:
                    launch = (self.workbench.open_program(self.project, box.node_id, use_input=True) if use_input
                              else self.workbench.open_program(self.project, box.node_id))
        except Exception as error:
            self._mark_dirty()
            self._reflect_programs()
            self._selection_changed()
            self._error("프로그램을 열지 못했습니다", error)
            return
        if box.kind != "analysis" or launch.state == "failed":
            self._mark_dirty()
        if launch.state == "failed":
            self._error("프로그램을 열지 못했습니다", launch.error)
        else:
            self._message(f"{box.title} 열기 요청을 보냈습니다. 실제 파일 표시는 전용 프로그램에서 확인하세요.")
        self._reflect_programs()
        self._selection_changed()

    def run_chain(self) -> None:
        boxes = self._selected_boxes()
        if len(boxes) != 1 or boxes[0].kind != "analysis":
            self._message("해석 상자를 하나 선택하세요. 별도 해석창에서 입력을 확인하고 계산합니다.")
            return
        self.open_box(boxes[0])

    def fit_schematic(self) -> None:
        rect = self.scene.itemsBoundingRect().adjusted(-30, -30, 30, 30)
        if not rect.isEmpty():
            self.view.fitInView(rect, Qt.KeepAspectRatio)
            if self.view.transform().m11() > 1.0:
                self.view.resetTransform()

    def reset_view(self) -> None:
        viewport = self.view.viewport()
        center = self.view.viewportTransform().inverted()[0].map(QPointF(viewport.width() / 2, viewport.height() / 2))
        self.view.resetTransform()
        self.view.centerOn(center)

    def _update_zoom_display(self) -> None:
        percent = f'{self.view.transform().m11() * 100:.1f}'.rstrip('0').rstrip('.')
        self.zoom_percent.setText(percent + '%')
        self.zoom_percent.setAccessibleName(f'현재 배율 {percent}%, 100%로 보기')
        self.view.place_controls()
