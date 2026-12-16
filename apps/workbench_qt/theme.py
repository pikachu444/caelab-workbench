"""Shared Dark/Light engineering theme tokens and Qt stylesheet builder.

Default mode is 'dark' (Engineering Dark Slate), persisted in QSettings
('CAELAB', 'WorkbenchUI') so all CAELAB windows share a consistent look
and can switch between Dark and Light modes immediately.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import weakref
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QSettings


def _asset_svg_url(kind: str, color: str) -> str:
    """Return a forward-slash filesystem path to a cached UI SVG for QSS url(...)."""
    cache_dir = Path(tempfile.gettempdir()) / "caelab-ui-theme-assets"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.md5(f"{kind}:{color}".encode("utf-8")).hexdigest()[:10]
        svg_path = cache_dir / f"{kind}-{digest}.svg"
        if not svg_path.exists():
            if kind == "check":
                svg = (
                    '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
                    f'<path d="M2.4 6.3 4.9 8.8 9.6 3.2" fill="none" stroke="{color}" '
                    'stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>'
                    "</svg>"
                )
            elif kind == "dock_close":
                svg = (
                    '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
                    f'<path d="M2.5 2.5 7.5 7.5M7.5 2.5 2.5 7.5" fill="none" stroke="{color}" '
                    'stroke-width="1.5" stroke-linecap="round"/>'
                    "</svg>"
                )
            elif kind == "dock_float":
                svg = (
                    '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
                    f'<rect x="2" y="3.5" width="5.5" height="4.5" fill="none" stroke="{color}" stroke-width="1.2"/>'
                    f'<path d="M3.5 2h4.5v4.5" fill="none" stroke="{color}" stroke-width="1.2"/>'
                    "</svg>"
                )
            else:
                pts = "2,6 5,3 8,6" if kind == "up" else "2,3 5,6 8,3"
                svg = (
                    '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="9" viewBox="0 0 10 9">'
                    f'<polyline points="{pts}" fill="none" stroke="{color}" '
                    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>'
                    "</svg>"
                )
            svg_path.write_text(svg, encoding="utf-8")
        return svg_path.as_posix()
    except OSError:
        return ""


def _arrow_svg_url(direction: str, color: str) -> str:
    return _asset_svg_url(direction, color)

UI_FONT_STACK = '"Segoe UI", "Malgun Gothic", "Apple SD Gothic Neo", "Noto Sans KR", sans-serif'
MONO_FONT_STACK = '"Cascadia Mono", "Consolas", "D2Coding", "Malgun Gothic", monospace'

DARK_PALETTE: dict[str, object] = {
    "mode": "dark",
    # Base surfaces (aligned with caelab-prep engineering dark tokens)
    "window_bg": "#141920",
    "canvas_bg": "#0f141b",
    "canvas_grid_minor": "#1d2532",
    "canvas_grid_major": "#283446",
    "surface_bg": "#18202a",
    "panel_bg": "#1d242e",
    "card_bg": "#232d3a",
    "card_alt_bg": "#212a36",
    "header_bg": "#232d3a",
    "input_bg": "#151b23",
    "code_bg": "#11161d",
    # Borders & interactive accents
    "border": "#344254",
    "border_subtle": "#2a3644",
    "border_strong": "#495970",
    "accent": "#4ea1f3",
    "accent_hover": "#6bb3f8",
    # Primary action button keeps deep engineering blue vs lighter slate disabled
    # so enabled vs waiting/disabled state is high-contrast in both themes.
    "primary_btn_bg": "#1668b4",
    "primary_btn_hover": "#1d76c9",
    "primary_btn_fg": "#ffffff",
    "primary_btn_disabled_bg": "#94a3b8",
    "primary_btn_disabled_border": "#7c8ba1",
    "primary_btn_disabled_fg": "#1e293b",
    "selection_bg": "#1f3d5c",
    "selection_border": "#4ea1f3",
    "hover_bg": "#2a3848",
    # Typography
    "text_primary": "#e6edf5",
    "text_secondary": "#b8c7d9",
    "text_muted": "#9bb0c6",
    "text_accent": "#60a5fa",
    # Semantic statuses
    "status_ready_fg": "#4ade80",
    "status_ready_bg": "#132e21",
    "status_ready_border": "#22643d",
    "status_running_fg": "#60a5fa",
    "status_running_bg": "#152a47",
    "status_running_border": "#2563eb",
    "status_warning_fg": "#fbbf24",
    "status_warning_bg": "#36260f",
    "status_warning_border": "#9a5b13",
    "status_error_fg": "#f87171",
    "status_error_bg": "#3a181c",
    "status_error_border": "#991b1b",
    "status_neutral_fg": "#94a3b8",
    "status_neutral_bg": "#222b38",
    "status_neutral_border": "#384659",
    # Schematic SystemBox & Connector
    "box_bg": "#1e2633",
    "box_selected_bg": "#21334d",
    "box_header_bg": "#283345",
    "box_selected_header_bg": "#1e406b",
    "box_border": "#3d4d63",
    "box_selected_border": "#60a5fa",
    "connector": "#6d8db0",
    "connector_hover": "#60a5fa",
    "port_in": "#38bdf8",
    "port_out": "#4ade80",
    "stale_stripe": "#523914",
    # Code / deck viewer & syntax highlighting
    "gutter_bg": "#151b24",
    "gutter_fg": "#64748b",
    "syn_keyword": "#60a5fa",
    "syn_section": "#c084fc",
    "syn_param": "#38bdf8",
    "syn_comment": "#6b7c93",
    "syn_number": "#fbbf24",
    "syn_error": "#f87171",
    "syn_warning": "#fbbf24",
    # Expert discussion HTML cards
    "chat_root_bg": "#141922",
    "chat_user_bg": "#1e2b3c",
    "chat_user_border": "#2e4666",
    "chat_assistant_bg": "#1b222d",
    "chat_proposal_bg": "#1f2735",
    "chat_proposal_border": "#3b5275",
    "chat_before_bg": "#2d1d22",
    "chat_after_bg": "#162d24",
    "chat_citation_bg": "#1c3352",
    "chat_citation_fg": "#93c5fd",
    "chat_table_header_bg": "#253041",
    # Auxiliary 3D viewport & optimization table
    # Note: best_row_bg keeps green > 200 in both themes (test_optimization_panel.py:84).
    "vtk_bg_bottom": (0.08, 0.10, 0.14),
    "vtk_bg_top": (0.15, 0.19, 0.25),
    "vtk_text_rgb": (0.88, 0.91, 0.95),
    "vtk_edge_rgb": (0.58, 0.66, 0.78),
    "best_row_bg": "#22d37e",
    "best_row_fg": "#0b1f15",
}

LIGHT_PALETTE: dict[str, object] = {
    "mode": "light",
    # Base surfaces (aligned with caelab-prep engineering light tokens)
    "window_bg": "#dbe1e7",
    "canvas_bg": "#f4f6f9",
    "canvas_grid_minor": "#e1e7ef",
    "canvas_grid_major": "#cfd8e3",
    "surface_bg": "#f4f6f8",
    "panel_bg": "#ffffff",
    "card_bg": "#ffffff",
    "card_alt_bg": "#f7f9fb",
    "header_bg": "#e9eef3",
    "input_bg": "#ffffff",
    "code_bg": "#f6f8fb",
    # Borders & interactive accents
    "border": "#b7c2cd",
    "border_subtle": "#ccd5de",
    "border_strong": "#94a3b8",
    "accent": "#1668b4",
    "accent_hover": "#1c7ad1",
    "primary_btn_bg": "#1668b4",
    "primary_btn_hover": "#1c7ad1",
    "primary_btn_fg": "#ffffff",
    "primary_btn_disabled_bg": "#dde3ea",
    "primary_btn_disabled_border": "#cfd7e0",
    "primary_btn_disabled_fg": "#5d6b78",
    "selection_bg": "#dcebf7",
    "selection_border": "#1668b4",
    "hover_bg": "#e6f0fa",
    # Typography
    "text_primary": "#102033",
    "text_secondary": "#3c4d61",
    "text_muted": "#536378",
    "text_accent": "#1668b4",
    # Semantic statuses
    "status_ready_fg": "#156f3d",
    "status_ready_bg": "#e6f6ed",
    "status_ready_border": "#86efac",
    "status_running_fg": "#155799",
    "status_running_bg": "#e3effb",
    "status_running_border": "#93c5fd",
    "status_warning_fg": "#8a460d",
    "status_warning_bg": "#fef3c7",
    "status_warning_border": "#f59e0b",
    "status_error_fg": "#991b1b",
    "status_error_bg": "#fee2e2",
    "status_error_border": "#ef4444",
    "status_neutral_fg": "#475569",
    "status_neutral_bg": "#eaeff5",
    "status_neutral_border": "#cbd5e1",
    # Schematic SystemBox & Connector
    "box_bg": "#ffffff",
    "box_selected_bg": "#e6f1fb",
    "box_header_bg": "#e8eef5",
    "box_selected_header_bg": "#d2e5f8",
    "box_border": "#8a99a8",
    "box_selected_border": "#1668b4",
    "connector": "#557494",
    "connector_hover": "#1668b4",
    "port_in": "#0284c7",
    "port_out": "#16a34a",
    "stale_stripe": "#fde68a",
    # Code / deck viewer & syntax highlighting
    "gutter_bg": "#edf1f6",
    "gutter_fg": "#64748b",
    "syn_keyword": "#1668b4",
    "syn_section": "#6d28d9",
    "syn_param": "#0369a1",
    "syn_comment": "#64748b",
    "syn_number": "#b45309",
    "syn_error": "#dc2626",
    "syn_warning": "#d97706",
    # Expert discussion HTML cards
    "chat_root_bg": "#f6f8fa",
    "chat_user_bg": "#e8f0f8",
    "chat_user_border": "#bfd5ec",
    "chat_assistant_bg": "#ffffff",
    "chat_proposal_bg": "#f2f6fb",
    "chat_proposal_border": "#9ec0e6",
    "chat_before_bg": "#fef2f2",
    "chat_after_bg": "#ecfdf5",
    "chat_citation_bg": "#e0eefb",
    "chat_citation_fg": "#155799",
    "chat_table_header_bg": "#e6ecf3",
    # Auxiliary 3D viewport & optimization table
    "vtk_bg_bottom": (0.87, 0.90, 0.93),
    "vtk_bg_top": (0.97, 0.98, 0.99),
    "vtk_text_rgb": (0.14, 0.19, 0.25),
    "vtk_edge_rgb": (0.15, 0.20, 0.28),
    "best_row_bg": "#dcfce7",
    "best_row_fg": "#102033",
}

_LISTENERS: list[object] = []


def _settings() -> QSettings:
    override = os.environ.get("CAELAB_UI_SETTINGS_PATH", "").strip()
    if override:
        return QSettings(override, QSettings.IniFormat)
    return QSettings(QSettings.defaultFormat(), QSettings.UserScope, "CAELAB", "WorkbenchUI")


def current_theme_mode() -> str:
    env_mode = os.environ.get("CAELAB_THEME_MODE", "").strip().lower()
    if env_mode in ("dark", "light"):
        return env_mode
    try:
        settings = _settings()
        if settings.contains("theme/mode"):
            raw = str(settings.value("theme/mode", "dark") or "dark").strip().lower()
            if raw in ("dark", "light"):
                return raw
    except Exception:
        pass
    return "dark"


def resolved_ui_language(
    explicit: str | None = None,
    *,
    default_when_unset: str = "en",
) -> str:
    """Resolve UI language ('ko' or 'en') with deterministic precedence.

    Precedence:
      1. explicit argument ('ko' / 'en')
      2. CAELAB_UI_LANGUAGE environment variable
      3. stored _settings().value('ui/language') when present
      4. default_when_unset ('en' for direct MDOStudioWindow calls, 'ko' for Workbench launcher)
    """
    if explicit is not None:
        norm_explicit = str(explicit).strip().lower()
        if norm_explicit in ("ko", "en"):
            return norm_explicit
    env_lang = os.environ.get("CAELAB_UI_LANGUAGE", "").strip().lower()
    if env_lang in ("ko", "en"):
        return env_lang
    try:
        settings = _settings()
        if settings.contains("ui/language"):
            stored = str(settings.value("ui/language", "") or "").strip().lower()
            if stored in ("ko", "en"):
                return stored
    except Exception:
        pass
    fallback = str(default_when_unset).strip().lower()
    return fallback if fallback in ("ko", "en") else "en"


def current_ui_language(default: str = "ko") -> str:
    """Return active UI language, defaulting to Korean ('ko') for Workbench windows."""
    return resolved_ui_language(None, default_when_unset=default)


def set_ui_language(lang: str) -> str:
    """Persist UI language ('ko' or 'en') in shared UI settings and sync active process env if set."""
    resolved = "ko" if str(lang).strip().lower() == "ko" else "en"
    if "CAELAB_UI_LANGUAGE" in os.environ:
        os.environ["CAELAB_UI_LANGUAGE"] = resolved
    try:
        settings = _settings()
        settings.setValue("ui/language", resolved)
        settings.sync()
    except Exception:
        pass
    return resolved


def get_palette(mode: str | None = None) -> dict[str, object]:
    resolved = mode if mode in ("dark", "light") else current_theme_mode()
    return DARK_PALETTE if resolved == "dark" else LIGHT_PALETTE


def set_theme_mode(mode: str) -> str:
    resolved = "light" if str(mode).strip().lower() == "light" else "dark"
    if "CAELAB_THEME_MODE" in os.environ:
        os.environ["CAELAB_THEME_MODE"] = resolved
    try:
        settings = _settings()
        settings.setValue("theme/mode", resolved)
        settings.sync()
    except Exception:
        pass
    _notify_listeners(resolved)
    return resolved


def toggle_theme_mode() -> str:
    next_mode = "light" if current_theme_mode() == "dark" else "dark"
    return set_theme_mode(next_mode)


def theme_toggle_label(mode: str | None = None, *, language: str = "ko") -> str:
    resolved = mode if mode in ("dark", "light") else current_theme_mode()
    if str(language).strip().lower() == "en":
        return "Light Mode" if resolved == "dark" else "Dark Mode"
    return "라이트 모드" if resolved == "dark" else "다크 모드"


def register_theme_listener(callback: Callable[[str], None]) -> None:
    ref: object
    if hasattr(callback, "__self__") and callback.__self__ is not None:
        ref = weakref.WeakMethod(callback)
    else:
        ref = weakref.ref(callback)
    _LISTENERS.append(ref)


def _notify_listeners(mode: str) -> None:
    alive: list[object] = []
    for ref in list(_LISTENERS):
        target = ref() if callable(ref) else None
        if target is None:
            continue
        alive.append(ref)
        try:
            target(mode)
        except RuntimeError:
            # Underlying C++ QObject was deleted.
            alive.pop()
    _LISTENERS[:] = alive


def status_badge_style(tone: str, mode: str | None = None) -> str:
    p = get_palette(mode)
    key = tone if tone in ("ready", "running", "warning", "error", "neutral") else "neutral"
    fg = p[f"status_{key}_fg"]
    bg = p[f"status_{key}_bg"]
    border = p[f"status_{key}_border"]
    return (
        f"color: {fg}; background: {bg}; border: 1px solid {border}; "
        f"border-radius: 2px; padding: 1px 6px; font-size: 11px; font-weight: 600;"
    )


def build_stylesheet(mode: str | None = None) -> str:
    p = get_palette(mode)
    up_arrow = _asset_svg_url("up", str(p["text_secondary"]))
    down_arrow = _asset_svg_url("down", str(p["text_secondary"]))
    check_icon = _asset_svg_url("check", str(p["primary_btn_fg"]))
    check_icon_disabled = _asset_svg_url("check", str(p["text_muted"]))
    dock_close = _asset_svg_url("dock_close", str(p["text_primary"]))
    dock_float = _asset_svg_url("dock_float", str(p["text_primary"]))
    return f"""
QWidget {{
    color: {p['text_primary']};
    font-family: {UI_FONT_STACK};
    font-size: 12px;
}}
QMainWindow, QDialog {{
    background: {p['window_bg']};
}}
QMenuBar {{
    background: {p['surface_bg']};
    color: {p['text_primary']};
    border-bottom: 1px solid {p['border_subtle']};
    padding: 1px 4px;
}}
QMenuBar::item {{
    padding: 3px 8px;
    border-radius: 2px;
    background: transparent;
}}
QMenuBar::item:selected {{
    background: {p['hover_bg']};
}}
QMenu {{
    background: {p['panel_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border']};
    padding: 3px;
}}
QMenu::item {{
    padding: 4px 20px 4px 12px;
    border-radius: 2px;
}}
QMenu::item:selected {{
    background: {p['selection_bg']};
    color: {p['text_primary']};
}}
QMenu::item:disabled {{
    color: {p['text_muted']};
}}
QToolBar {{
    background: {p['surface_bg']};
    border: none;
    border-bottom: 1px solid {p['border_subtle']};
    padding: 1px 6px;
    spacing: 3px;
}}
QToolBar#workbenchTopBar {{
    background: {p['surface_bg']};
    border-bottom: 1px solid {p['border_subtle']};
    padding: 0px 4px;
    spacing: 2px;
    min-height: 29px;
    max-height: 30px;
}}
QToolBar#workbenchTopBar QToolButton {{
    min-height: 18px;
    max-height: 22px;
    padding: 1px 4px;
    border-radius: 2px;
}}
QToolBar#workbenchContextBar {{
    background: {p['header_bg']};
    border-bottom: 1px solid {p['border']};
    padding: 0px 4px;
    spacing: 2px;
    min-height: 30px;
    max-height: 31px;
}}
QToolBar#workbenchContextBar QToolButton {{
    min-height: 18px;
    max-height: 22px;
    padding: 1px 5px;
    border: 1px solid transparent;
    border-radius: 2px;
    font-size: 11px;
}}
QToolBar#workbenchContextBar QToolButton:hover {{
    background: {p['hover_bg']};
    border-color: {p['border_strong']};
}}
QToolBar#workbenchContextBar QToolButton:checked {{
    background: {p['selection_bg']};
    border-color: {p['accent']};
    color: {p['text_primary']};
    font-weight: 600;
}}
QToolBar#workbenchContextBar QToolButton[popupMode="1"] {{
    padding-right: 16px;
}}
QTabBar#workbenchRibbonTabs {{
    background: transparent;
    border: none;
}}
QTabBar#workbenchRibbonTabs::tab {{
    padding: 3px 9px;
    margin-right: 1px;
    border: 1px solid transparent;
    border-bottom: 2px solid transparent;
    border-top-left-radius: 2px;
    border-top-right-radius: 2px;
    background: transparent;
    color: {p['text_secondary']};
    font-size: 11px;
}}
QTabBar#workbenchRibbonTabs::tab:hover {{
    color: {p['text_primary']};
    background: {p['hover_bg']};
}}
QTabBar#workbenchRibbonTabs::tab:selected {{
    background: {p['header_bg']};
    color: {p['text_primary']};
    border-color: {p['border_subtle']};
    border-bottom: 2px solid {p['accent']};
    font-weight: 600;
}}
QToolBar::separator {{
    background: {p['border']};
    width: 1px;
    margin: 4px 4px;
    max-height: 18px;
}}
QToolButton {{
    color: {p['text_primary']};
    background: transparent;
    padding: 2px 7px;
    border: 1px solid transparent;
    border-radius: 2px;
    min-height: 20px;
}}
QToolButton:hover {{
    background: {p['hover_bg']};
    border-color: {p['border']};
}}
QToolButton:disabled {{
    color: {p['text_muted']};
}}
QToolButton:checked {{
    background: {p['primary_btn_bg']};
    color: {p['primary_btn_fg']};
    font-weight: 600;
}}
QToolButton#inputMoreButton {{
    background: {p['card_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border_strong']};
    border-radius: 2px;
    padding: 2px 18px 2px 7px;
    min-height: 22px;
    max-height: 24px;
    font-size: 11px;
}}
QToolButton#inputMoreButton:hover {{
    background: {p['hover_bg']};
    border-color: {p['accent']};
}}
QToolButton#inputMoreButton::menu-indicator {{
    image: url("{down_arrow}");
    width: 9px;
    height: 7px;
    subcontrol-origin: padding;
    subcontrol-position: right center;
    right: 5px;
}}
QDockWidget {{
    background: {p['window_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border']};
    titlebar-close-icon: url("{dock_close}");
    titlebar-normal-icon: url("{dock_float}");
}}
QDockWidget::title {{
    background: {p['header_bg']};
    color: {p['text_primary']};
    padding: 3px 8px;
    font-size: 11px;
    font-weight: 600;
    border-bottom: 1px solid {p['border']};
}}
QDockWidget::close-button, QDockWidget::float-button {{
    border: 1px solid transparent;
    border-radius: 2px;
    background: transparent;
    padding: 1px;
}}
QDockWidget::close-button:hover, QDockWidget::float-button:hover {{
    background: {p['hover_bg']};
    border-color: {p['border_strong']};
}}
QTreeWidget, QTableWidget, QTableView {{
    background: {p['panel_bg']};
    alternate-background-color: {p['card_alt_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border']};
    border-radius: 0px;
    gridline-color: {p['border_subtle']};
    outline: 0;
}}
QListWidget {{
    background: {p['panel_bg']};
    alternate-background-color: {p['card_alt_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border']};
    border-radius: 2px;
    outline: 0;
}}
QTreeWidget::item, QListWidget::item {{
    padding: 3px 5px;
    border-radius: 0px;
}}
QTreeWidget::item:hover, QListWidget::item:hover {{
    background: {p['hover_bg']};
}}
QTreeWidget::item:selected, QListWidget::item:selected, QTableWidget::item:selected, QTableView::item:selected {{
    background: {p['selection_bg']};
    color: {p['text_primary']};
}}
QHeaderView::section {{
    background: {p['header_bg']};
    color: {p['text_primary']};
    border: none;
    border-right: 1px solid {p['border']};
    border-bottom: 1px solid {p['border']};
    padding: 3px 6px;
    font-size: 11px;
    font-weight: 600;
}}
QHeaderView {{
    background: {p['header_bg']};
}}
QTableCornerButton::section {{
    background: {p['header_bg']};
    border: none;
    border-right: 1px solid {p['border']};
    border-bottom: 1px solid {p['border']};
}}
QScrollBar:vertical {{
    background: {p['surface_bg']};
    width: 10px;
    margin: 0px;
    border-left: 1px solid {p['border_subtle']};
}}
QScrollBar:horizontal {{
    background: {p['surface_bg']};
    height: 10px;
    margin: 0px;
    border-top: 1px solid {p['border_subtle']};
}}
QScrollBar::handle:vertical {{
    background: {p['border_strong']};
    min-height: 20px;
    border-radius: 2px;
    margin: 2px;
}}
QScrollBar::handle:horizontal {{
    background: {p['border_strong']};
    min-width: 20px;
    border-radius: 2px;
    margin: 2px;
}}
QScrollBar::handle:vertical:hover, QScrollBar::handle:horizontal:hover {{
    background: {p['accent_hover']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0px;
    height: 0px;
    background: none;
    border: none;
}}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: {p['surface_bg']};
}}
QTabWidget::pane {{
    border: 1px solid {p['border']};
    background: {p['panel_bg']};
    border-radius: 0px;
    top: -1px;
}}
QTabBar::tab {{
    background: {p['surface_bg']};
    color: {p['text_secondary']};
    border: 1px solid {p['border']};
    border-bottom: none;
    border-top-left-radius: 2px;
    border-top-right-radius: 2px;
    padding: 4px 10px;
    margin-right: 2px;
    font-size: 11px;
}}
QTabBar::tab:selected {{
    background: {p['panel_bg']};
    color: {p['text_primary']};
    font-weight: 600;
}}
QTabBar::tab:hover:!selected {{
    background: {p['hover_bg']};
}}
QScrollArea {{
    background: transparent;
    border: none;
}}
QFrame#sectionCard, QWidget#sectionCard {{
    background: {p['card_bg']};
    border: 1px solid {p['border']};
    border-radius: 2px;
}}
QGroupBox {{
    background: {p['card_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border']};
    border-radius: 2px;
    margin-top: 8px;
    padding: 10px 8px 8px 8px;
    font-size: 11px;
    font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 8px;
    padding: 0 4px;
    color: {p['text_primary']};
    background: {p['card_bg']};
}}
QFrame#kpiCard, QWidget#kpiCard {{
    background: {p['card_bg']};
    border: 1px solid {p['border']};
    border-radius: 2px;
}}
QWidget#propsPanel, QWidget#selectionSettings {{
    background: {p['surface_bg']};
}}
QWidget#canvasControls {{
    background: {p['card_bg']};
    border: 1px solid {p['border']};
    border-radius: 2px;
}}
QLabel {{
    background: transparent;
}}
QLabel#panelHint, QLabel#mutedLabel {{
    color: {p['text_secondary']};
    font-size: 11px;
}}
QLabel#cardTitle {{
    color: {p['text_primary']};
    font-weight: 600;
    font-size: 12px;
}}
QLabel#sectionHeading {{
    color: {p['text_primary']};
    font-weight: 600;
    font-size: 11px;
}}
QLabel#statusNote {{
    color: {p['text_secondary']};
    font-size: 11px;
}}
QToolButton#historyToggle, QToolButton#themeToggle {{
    color: {p['text_primary']};
    background: {p['card_bg']};
    border: 1px solid {p['border']};
    border-radius: 2px;
    padding: 1px 7px;
    min-height: 18px;
    max-height: 22px;
    font-size: 11px;
}}
QToolButton#historyToggle:hover, QToolButton#themeToggle:hover {{
    background: {p['hover_bg']};
    border-color: {p['accent']};
}}
QToolButton#historyToggle:checked {{
    background: {p['selection_bg']};
    border-color: {p['selection_border']};
    color: {p['text_primary']};
    font-weight: 600;
}}
QPushButton {{
    background: {p['card_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border_strong']};
    border-radius: 2px;
    padding: 2px 9px;
    min-height: 22px;
}}
QPushButton:hover {{
    background: {p['hover_bg']};
    border-color: {p['accent']};
}}
QPushButton:disabled {{
    color: {p['text_muted']};
    background: {p['surface_bg']};
    border-color: {p['border_subtle']};
}}
QPushButton#primary, QToolButton#primary {{
    background: {p['primary_btn_bg']};
    border: 1px solid {p['primary_btn_bg']};
    color: {p['primary_btn_fg']};
    font-weight: 600;
    border-radius: 2px;
    padding: 2px 12px;
    min-height: 24px;
}}
QPushButton#primary:hover, QToolButton#primary:hover {{
    background: {p['primary_btn_hover']};
    border-color: {p['primary_btn_hover']};
}}
QPushButton#primary:disabled, QPushButton#primary:disabled:hover {{
    background: {p['primary_btn_disabled_bg']};
    border-color: {p['primary_btn_disabled_border']};
    color: {p['primary_btn_disabled_fg']};
}}
QPushButton:focus, QToolButton:focus, QComboBox:focus, QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border: 1px solid {p['accent']};
}}
QComboBox, QLineEdit {{
    background: {p['input_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border_strong']};
    border-radius: 2px;
    padding: 1px 6px;
    min-height: 22px;
    max-height: 26px;
}}
QSpinBox, QDoubleSpinBox {{
    background: {p['input_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border_strong']};
    border-radius: 2px;
    padding: 1px 22px 1px 6px;
    min-height: 22px;
    max-height: 26px;
}}
QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 18px;
    background: {p['header_bg']};
    border-left: 1px solid {p['border']};
    border-bottom: 1px solid {p['border']};
    border-top-right-radius: 2px;
}}
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 18px;
    background: {p['header_bg']};
    border-left: 1px solid {p['border']};
    border-bottom-right-radius: 2px;
}}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{
    background: {p['hover_bg']};
}}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    image: url("{up_arrow}");
    width: 9px;
    height: 7px;
}}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow, QComboBox::down-arrow {{
    image: url("{down_arrow}");
    width: 9px;
    height: 7px;
}}
QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    border-left: 1px solid {p['border']};
    width: 20px;
}}
QComboBox QAbstractItemView {{
    background: {p['panel_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border']};
    selection-background-color: {p['selection_bg']};
    selection-color: {p['text_primary']};
}}
QCheckBox {{
    spacing: 5px;
    padding: 2px 0;
}}
QCheckBox::indicator {{
    width: 13px;
    height: 13px;
    border: 1px solid {p['border_strong']};
    border-radius: 2px;
    background: {p['input_bg']};
}}
QCheckBox::indicator:hover {{
    border-color: {p['accent']};
}}
QCheckBox::indicator:checked {{
    background: {p['accent']};
    border-color: {p['accent']};
    image: url("{check_icon}");
}}
QCheckBox::indicator:disabled {{
    background: {p['surface_bg']};
    border-color: {p['border_subtle']};
}}
QCheckBox::indicator:checked:disabled {{
    background: {p['primary_btn_disabled_bg']};
    border-color: {p['primary_btn_disabled_border']};
    image: url("{check_icon_disabled}");
}}
QPlainTextEdit, QTextEdit {{
    background: {p['code_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border']};
    border-radius: 2px;
    selection-background-color: {p['selection_bg']};
    selection-color: {p['text_primary']};
}}
QTextEdit#logView, QPlainTextEdit#monoView {{
    background: {p['code_bg']};
    color: {p['text_primary']};
    border: none;
    font-family: {MONO_FONT_STACK};
    font-size: 11px;
}}
QLabel.chip {{
    background: {p['status_neutral_bg']};
    color: {p['status_neutral_fg']};
    border: 1px solid {p['status_neutral_border']};
    border-radius: 2px;
    padding: 1px 6px;
    font-size: 11px;
}}
QLabel.chip[active="true"] {{
    background: {p['primary_btn_bg']};
    border-color: {p['primary_btn_bg']};
    color: {p['primary_btn_fg']};
}}
QMainWindow::separator, QSplitter::handle {{
    background: {p['window_bg']};
}}
QSplitter::handle:vertical {{
    height: 3px;
}}
QSplitter::handle:horizontal {{
    width: 3px;
}}
QStatusBar {{
    background: {p['surface_bg']};
    color: {p['text_secondary']};
    border-top: 1px solid {p['border']};
    font-size: 11px;
}}
QToolTip {{
    background: {p['card_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border_strong']};
    border-radius: 2px;
    padding: 4px 7px;
    font-size: 11px;
}}
"""


# Backwards-compatible default constant for callers importing THEME directly.
THEME = build_stylesheet("dark")
