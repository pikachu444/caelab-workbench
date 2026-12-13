"""Hosted-only persistence check for the existing Workbench, Expert and MDO preferences."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from .verify_windows_install import WORKSPACE, _hosted_runner, _read, _require
from .archive_windows_bundle import _no_link_parents, _sha


def _preferences(location, *, ini, seed):
    from PySide6.QtCore import QByteArray, QSettings
    from PySide6.QtWidgets import QApplication
    from apps.workbench_qt import expert_window, theme
    from apps.workbench_qt.mdo_studio import window as studio

    _require(os.environ.get("QT_QPA_PLATFORM") == "offscreen", "Only offscreen settings checks are allowed")
    data = location / "설치 확인 자료"
    paths = (data / "작업 환경.ini", data / "전문가 보기.ini", data / "최적화 배치.ini")
    for name, path in zip(("UI", "EXPERT", "MDO"), paths):
        key = f"CAELAB_{name}_SETTINGS_PATH"
        if ini:
            _no_link_parents(path)
            os.environ[key] = str(path)
        else:
            _hosted_runner()
            _require(key not in os.environ, "Unexpected settings override in native check")

    ui, expert, mdo = theme._settings(), expert_window._view_settings(), studio._layout_settings()
    for store, path in zip((ui, expert, mdo), paths):
        store.setFallbacksEnabled(False)
        if ini:
            _require(store.format() == QSettings.IniFormat and Path(store.fileName()) == path,
                     "Wrong explicit settings file")
        else:
            _require(store.format() == QSettings.NativeFormat and store.scope() == QSettings.UserScope
                     and "HKEY_CURRENT_USER" in store.fileName().upper(), "Not per-user Windows settings")
        if seed and not (ini and store is ui):
            _require(not store.allKeys(), "Refusing to overwrite existing preferences")

    document = data / ("지정 대화.json" if ini else "기본 대화.json")
    _no_link_parents(document)
    prefix = "documents/" + hashlib.sha256(os.path.normcase(str(document.resolve())).encode()).hexdigest()
    if seed:
        app = QApplication.instance() or QApplication([])
        _require(app.platformName() == "offscreen" and not document.exists(), "Unsafe settings seed")
        # The frozen Workbench already saved the light/ko UI INI with the project.
        if not ini:
            theme.set_theme_mode("dark")
            theme.set_ui_language("en")
        window = expert_window.ExpertWindow(document)
        window.show()
        app.processEvents()
        window._save_view_state()
        _require(window.close(), "Expert preferences could not be saved")
        # Keep the two real reading preferences distinguishable even in an empty conversation.
        _require(expert.contains(f"{prefix}/follow"), "Expert did not store a reading position")
        expert.setValue(f"{prefix}/follow", not ini)
        mdo_window = studio.MDOStudioWindow()
        mdo_window.center_splitter.setSizes([200, 500] if ini else [500, 200])
        if ini:
            mdo_window.tree_dock.hide()
        _require(mdo_window.close(), "MDO layout could not be saved")

    for store in (ui, expert, mdo):
        store.sync()
        _require(store.status() == QSettings.NoError, "Cannot read saved preferences")
    values = {}
    for key in ("anchor", "offset", "follow", "block", "column"):
        name = f"{prefix}/{key}"
        _require(expert.contains(name), f"Missing Expert preference {key}")
        values[key] = expert.value(name, type=bool if key == "follow" else int)
    _require(values["follow"] == (not ini), "Changed Expert reading preference")
    layout = {}
    for key in ("layout", "splitter"):
        state = mdo.value(key)
        _require(isinstance(state, QByteArray) and state.size(), f"Missing MDO {key}")
        layout[key] = hashlib.sha256(bytes(state)).hexdigest()
    language, mode = ui.value("ui/language"), ui.value("theme/mode")
    _require((language, mode) == (("ko", "light") if ini else ("en", "dark")), "Changed UI preferences")
    return {"mode": mode, "language": language, "document": _sha(document),
            "expert": values, "mdo": layout, "ini": [_sha(path) for path in paths] if ini else []}


def main():
    runner = _hosted_runner()
    parser = argparse.ArgumentParser()
    parser.add_argument("location", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("--seed", action="store_true")
    args = parser.parse_args()
    for path in (args.location, args.baseline):
        _no_link_parents(path)
    _require(args.location.parent == Path(os.environ["LOCALAPPDATA"]).resolve() / WORKSPACE and
             args.location.name.startswith("caelab-ci-") and args.baseline.parent.parent == runner and
             args.baseline.parent.name.startswith("caelab-ci-"), "Unexpected hosted settings location")
    snapshot = {kind: _preferences(args.location, ini=kind == "ini", seed=args.seed)
                for kind in ("native", "ini")}
    _require(snapshot["native"]["mdo"] != snapshot["ini"]["mdo"], "Indistinguishable MDO layouts")
    if args.seed:
        with args.baseline.open("x", encoding="utf-8") as stream:
            json.dump(snapshot, stream)
    else:
        _require(_read(args.baseline) == snapshot, "Workbench, Expert or MDO preferences changed")
    print("Checked per-user HKCU settings and explicit UI, Expert and MDO INIs")


if __name__ == "__main__":
    main()
