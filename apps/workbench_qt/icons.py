"""Purpose-drawn SVG icon set for the workbench, with Dark/Light tinting.

Mature CAE programs ship a dedicated icon per tool and object type;
Qt's stock icons read as placeholders. These icons follow one visual
language and adapt stroke/fill contrast cleanly to Dark and Light modes.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from .theme import current_theme_mode

_DIR = Path(__file__).parent / "icons"

GROUP_ICONS = {
    "재료·단면": "material",
    "메시": "mesh",
    "해석 단계": "step",
    "하중·구속": "force",
    "접촉·연결": "contact",
    "작업": "solver",
    "결과": "result",
}
LEAF_ICONS = {
    "materials": "material",
    "sections": "section",
    "mesh": "mesh",
    "steps": "step",
    "loads": "force",
    "bcs": "fixed",
    "interactions": "contact",
    "job": "solver",
    "result": "result",
    "model": "geometry",
}

_DARK_SVG_REMAP = (
    ("#33414f", "#cbd5e1"),
    ("#10243a", "#e2e8f0"),
    ("#dcebf7", "#1e3a5f"),
    ("#bcd6ef", "#274c77"),
    ("#7fb2e5", "#60a5fa"),
    ("#1668b4", "#3b82f6"),
    ("#8a97a5", "#94a3b8"),
)

# Original 24-unit stroke glyphs aligned with caelab-prep's engineering icon grammar.
_STROKE_GLYPHS: dict[str, str] = {
    "new": '<path d="M5 3h9l5 5v13H5zM14 3v5h5M12 11v6M9 14h6"/>',
    "open": '<path d="M3 8V5h6l2 3h10l-3 12H3V8h15M3 20l4-9h13"/>',
    "save": '<path d="M4 3h14l3 3v15H3V3h1M7 3v6h9V3M7 21v-7h10v7M13 4v3"/>',
    "save_as": '<path d="M4 3h12l4 4v14H4zM7 3v5h8V3M8 21v-6h8v6"/>',
    "connect": '<rect x="3" y="6" width="6" height="12" rx="1"/><rect x="15" y="6" width="6" height="12" rx="1"/><path d="M9 12h6M13 9l3 3-3 3"/>',
    "disconnect": '<path d="M3 7h5v10H3M16 7h5v10h-5M9 12h2M13 12h2M10 8l4 8"/>',
    "remove": '<path d="M4 6h16M9 6V4h6v2M7 6l1 14h8l1-14M10 10v7M14 10v7"/>',
    "restore": '<path d="m8 4-5 5 5 5M3 9h10a6 6 0 0 1 0 12H9"/>',
    "refresh": '<path d="M20 11a8 8 0 0 0-14.5-4.5M4 4v4h4M4 13a8 8 0 0 0 14.5 4.5M20 20v-4h-4"/>',
    "mdo": '<path d="M4 4v16h16M7 15c2-4 5-7 10-8"/><circle cx="8" cy="14" r="1.4"/><circle cx="12" cy="10" r="1.4"/><circle cx="17" cy="7" r="1.4"/>',
    "diagnostics": '<path d="M12 3 20 6v6c0 5-3.5 8.2-8 9.5C7.5 20.2 4 17 4 12V6z"/><path d="M7.5 12h2.2l1.6-3 2 6 1.5-3H17"/>',
    "units": '<path d="M3 8h18v8H3zM7 8v4M11 8v3M15 8v4M19 8v3"/>',
    "import": '<path d="M12 3v11m-4-4 4 4 4-4M4 15v5h16v-5"/>',
    "viewer": '<path d="m12 3 8 4.5v9L12 21l-8-4.5v-9zM4 7.5l8 4.5 8-4.5M12 12v9"/>',
    "settings": '<path d="M4 7h10M18 7h2M4 12h4M12 12h8M4 17h12M18 17h2"/><circle cx="16" cy="7" r="1.8"/><circle cx="10" cy="12" r="1.8"/><circle cx="16" cy="17" r="1.8"/>',
    "theme": '<circle cx="12" cy="12" r="7"/><path d="M12 5v14M12 8l4 4M12 12l4 4"/>',
    "history": '<rect x="3" y="4" width="18" height="16" rx="1"/><path d="M7 9l3 3-3 3M12 15h5"/>',
    "zoom_in": '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.5 15.5 5 5M10.5 7.5v6M7.5 10.5h6"/>',
    "zoom_out": '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.5 15.5 5 5M7.5 10.5h6"/>',
    "fit": '<path d="M3 8V3h5M16 3h5v5M21 16v5h-5M8 21H3v-5M8 8h8v8H8z"/>',
    "add_program": '<rect x="3" y="4" width="14" height="14" rx="1"/><path d="M10 8v6M7 11h6M19 9v10H9"/>',
    "project": '<rect x="3" y="5" width="7" height="6" rx="1"/><rect x="14" y="5" width="7" height="6" rx="1"/><rect x="9" y="14" width="7" height="6" rx="1"/><path d="M10 8h4M17.5 11v6H16"/>',
    "cad": '<path d="m12 3 8 4.5v9L12 21l-8-4.5v-9zM4 7.5l8 4.5 8-4.5M12 12v9"/>',
    "run_monitor": '<rect x="3" y="4" width="18" height="14" rx="1"/><path d="M8 20h8M12 18v2M10 8l5 3-5 3z"/>',
    "post": '<path d="M3 3v18h18M7 17v-4h3v4M12 17V9h3v8M17 17V5h3v12"/>',
    "open_external": '<path d="M10 5H4v15h15v-6M13 4h7v7M11 13 20 4"/>',
}

_CACHE: dict[tuple[str, str], QIcon] = {}


def _render_stroke_glyph(glyph: str, mode: str) -> QIcon:
    stroke = "#d3e0ee" if mode == "dark" else "#33414f"
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<g fill="none" stroke="{stroke}" stroke-width="1.65" '
        'stroke-linecap="round" stroke-linejoin="round">'
        + glyph
        + "</g></svg>"
    )
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    result = QIcon()
    for size in (16, 20, 24, 32, 48):
        canvas = QPixmap(size, size)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        renderer.render(painter)
        painter.end()
        result.addPixmap(canvas)
    return result


def _load_svg_icon(path: Path, mode: str) -> QIcon:
    if mode != "dark":
        return QIcon(str(path))
    try:
        svg_text = path.read_text(encoding="utf-8")
    except OSError:
        return QIcon(str(path))
    for src, dst in _DARK_SVG_REMAP:
        svg_text = svg_text.replace(src, dst).replace(src.upper(), dst)
    pixmap = QPixmap()
    if pixmap.loadFromData(svg_text.encode("utf-8"), "SVG") and not pixmap.isNull():
        return QIcon(pixmap)
    return QIcon(str(path))


def icon(name: str, mode: str | None = None) -> QIcon:
    resolved = mode if mode in ("dark", "light") else current_theme_mode()
    key = (name, resolved)
    cached = _CACHE.get(key)
    if cached is not None and not cached.isNull():
        return cached
    glyph = _STROKE_GLYPHS.get(name)
    if glyph is not None:
        built = _render_stroke_glyph(glyph, resolved)
        _CACHE[key] = built
        return built
    path = _DIR / f"{name}.svg"
    if not path.exists():
        # A mistyped name must not leave a blank gap in the tree or the
        # toolbox: fall back to the folder icon so the spot stays visible.
        path = _DIR / "folder.svg"
        if not path.exists():
            return QIcon()
    built = _load_svg_icon(path, resolved)
    _CACHE[key] = built
    return built
