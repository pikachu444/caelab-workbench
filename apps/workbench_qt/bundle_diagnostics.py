"""Fixed Qt/VTK smoke check and opt-in packaged project persistence check."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time


DEFAULT_SOFT_TIMEOUT = 10.0
DEFAULT_HARD_TIMEOUT = 120.0
DEFAULT_CALLER_TIMEOUT = 180.0

# Legacy aliases used by external callers and tests
SLOW_SECONDS = DEFAULT_SOFT_TIMEOUT
EVENT_LOOP_TIMEOUT_SECONDS = DEFAULT_HARD_TIMEOUT
CALLER_TIMEOUT_SECONDS = DEFAULT_CALLER_TIMEOUT


def _timeout_from_env(env_name: str, cli_value: float | None, default: float) -> float:
    if cli_value is not None:
        return cli_value
    raw = os.environ.get(env_name)
    if raw is not None:
        try:
            return float(raw)
        except (ValueError, TypeError):
            pass
    return default


def check_project(workspace: Path, expected_sha256: str | None) -> dict:
    """Exercise Workbench services in separate save and reopen processes."""
    from caelab.workbench import Workbench
    from . import theme

    root = workspace / '설치 확인 자료'
    project_file = root / '한글 프로젝트.json'
    source = root / '프로그램 연결.inp'
    settings = root / '작업 환경.ini'
    if (not workspace.is_absolute() or workspace.resolve(strict=True) != workspace
            or not workspace.name.startswith('caelab-ci-')
            or os.environ.get('CAELAB_UI_SETTINGS_PATH') != str(settings)
            or 'CAELAB_THEME_MODE' in os.environ or 'CAELAB_UI_LANGUAGE' in os.environ):
        raise ValueError('An isolated CI workspace and explicit settings file are required.')
    wb = Workbench()
    original = b'*HEADING\nCAELab file handoff check only\n'
    if expected_sha256 is None:
        root.mkdir(exist_ok=False)
        project = wb.new_native_project('설치 확인')
        prep = wb.add_program_node(project, 'preprocessor', 'caelab_prep')
        solver = wb.add_program_node(project, 'analysis', 'calculix')
        source.write_bytes(original)
        wb.set_node_file(project, prep.id, source, role='output', units={'length': 'mm'})
        wb.connect_nodes(project, prep.id, solver.id)
        wb.save_native_project(project, project_file)
        theme.set_theme_mode('light')
        theme.set_ui_language('ko')
    for path in (project_file, source, settings):
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError('Unexpected CI project location.')
    digest = hashlib.sha256(project_file.read_bytes()).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError('Saved project changed before reopening.')
    if (theme.current_theme_mode() != 'light' or theme.current_ui_language(default='en') != 'ko'
            or source.read_bytes() != original):
        raise ValueError('Saved settings or referenced input changed.')
    opened = wb.open_native_project(project_file)
    edge, = opened.connections
    ref = opened.input_file(edge.target_id)
    if (opened.name != '설치 확인' or len(opened.nodes) != 2 or opened.issues
            or opened.nodes[edge.source_id].program_id != 'caelab_prep'
            or opened.nodes[edge.target_id].program_id != 'calculix' or ref is None
            or Path(ref.path) != source or ref.revision != hashlib.sha256(original).hexdigest()
            or ref.units != {'length': 'mm'} or ref.stale):
        raise ValueError('The saved Prep-to-CalculiX file reference was not restored.')
    return {'action': 'reopen' if expected_sha256 is not None else 'save', 'sha256': digest,
            'input_sha256': ref.revision, 'settings_sha256': hashlib.sha256(settings.read_bytes()).hexdigest()}


def _verify_png(path: Path, expected_size: tuple[int, int]) -> dict:
    from PySide6.QtGui import QImage

    payload = path.read_bytes()
    if not payload.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError(f'PNG signature check failed: {path.name}')
    image = QImage(str(path))
    if image.isNull() or (image.width(), image.height()) != expected_size:
        raise ValueError(f'PNG decode/size check failed: {path.name}')
    background = image.pixel(0, 0)
    if not any(image.pixel(x, y) != background for y in range(image.height()) for x in range(image.width())):
        raise ValueError(f'PNG has only one pixel value: {path.name}')
    return {'path': path.name, 'bytes': len(payload), 'sha256': hashlib.sha256(payload).hexdigest(),
            'width': image.width(), 'height': image.height(), 'decoded': True, 'nonuniform': True}


def _close_owned(window, canvas, checks, errors):
    if window is not None:
        try:
            window.Finalize()
            checks['vtk_finalize'] = True
        except Exception as error:
            errors.append(f'VTK cleanup failed: {type(error).__name__}: {error}')
    try:
        canvas.close()
        checks['widget_closed'] = not canvas.isVisible()
    except Exception as error:
        errors.append(f'Qt cleanup failed: {type(error).__name__}: {error}')


def _run(output: Path, report: dict) -> int:
    from PySide6 import QtCore, QtGui
    from PySide6.QtWidgets import QApplication, QWidget

    if QApplication.instance() is not None:
        raise ValueError('Diagnostics require a separate process without an existing QApplication.')
    # Only this explicit diagnostic branch changes its own process environment.
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    app = QApplication([sys.executable])
    report['runtime'].update(qt_version=QtCore.qVersion(), qt_platform=app.platformName(),
                             qt_module=QtCore.__file__, qt_library_paths=app.libraryPaths())
    if app.platformName() != 'offscreen':
        raise ValueError('Qt did not select the required offscreen platform.')

    class Canvas(QWidget):
        painted = False
        def paintEvent(self, event):
            painter = QtGui.QPainter(self)
            painter.fillRect(self.rect(), QtGui.QColor('#20354a'))
            painter.setBrush(QtGui.QColor('#ef9b35'))
            painter.drawEllipse(24, 16, 64, 64)
            painter.end()
            self.painted = True

    canvas = Canvas()
    canvas.resize(128, 96)
    canvas.show()
    errors = report['errors']
    checks = report['checks']

    def perform():
        checks['event_loop_callback'] = True
        window = None
        try:
            qt_path = output / 'qt.png'
            if not canvas.grab().save(str(qt_path), 'PNG') or not canvas.painted:
                raise ValueError('Qt widget paint/PNG save did not complete.')
            report['qt_image'] = _verify_png(qt_path, (128, 96))
            checks['qt_paint_and_png'] = True

            import vtk
            import vtkmodules.vtkCommonCore
            report['runtime'].update(vtk_version=vtk.vtkVersion.GetVTKVersion(),
                                     vtk_module=vtk.__file__, vtk_native_module=vtkmodules.vtkCommonCore.__file__)
            sphere = vtk.vtkSphereSource()
            sphere.SetThetaResolution(12)
            sphere.SetPhiResolution(12)
            mapper = vtk.vtkPolyDataMapper()
            mapper.SetInputConnection(sphere.GetOutputPort())
            actor = vtk.vtkActor()
            actor.SetMapper(mapper)
            actor.GetProperty().SetColor(.9, .25, .1)
            renderer = vtk.vtkRenderer()
            renderer.SetBackground(.1, .2, .3)
            renderer.AddActor(actor)
            window = vtk.vtkRenderWindow()
            window.SetOffScreenRendering(1)
            window.SetMultiSamples(0)
            window.SetSize(128, 96)
            window.AddRenderer(renderer)
            renderer.ResetCamera()
            window.Render()
            if window.GetOffScreenRendering() != 1:
                raise ValueError('VTK offscreen rendering was not enabled.')
            pixels = vtk.vtkWindowToImageFilter()
            pixels.SetInput(window)
            pixels.ReadFrontBufferOff()
            pixels.Update()
            vtk_path = output / 'vtk.png'
            writer = vtk.vtkPNGWriter()
            writer.SetFileName(str(vtk_path))
            writer.SetInputConnection(pixels.GetOutputPort())
            writer.Write()
            if writer.GetErrorCode():
                raise ValueError('VTK PNG writer reported an error.')
            report['vtk_image'] = _verify_png(vtk_path, (128, 96))
            checks['vtk_render_and_png'] = True
        except Exception as error:
            errors.append(f'{type(error).__name__}: {error}')
        finally:
            _close_owned(window, canvas, checks, errors)
            app.exit(1 if errors else 0)

    hard_timeout_ms = int(report.get('hard_timeout_s', DEFAULT_HARD_TIMEOUT) * 1000)

    def timed_out():
        report['timed_out'] = True
        errors.append(f'Qt event loop timed out after {hard_timeout_ms / 1000:.0f} seconds.')
        canvas.close()
        app.exit(1)

    deadline = QtCore.QTimer()
    deadline.setSingleShot(True)
    deadline.timeout.connect(timed_out)
    deadline.start(hard_timeout_ms)
    QtCore.QTimer.singleShot(50, perform)
    code = app.exec()
    deadline.stop()
    report['event_loop_exit_code'] = code
    required = ('event_loop_callback', 'qt_paint_and_png', 'vtk_render_and_png', 'vtk_finalize', 'widget_closed')
    return 0 if code == 0 and not errors and all(checks.get(name) is True for name in required) else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--output', required=True, type=Path, help='New absolute output directory; parent must exist')
    parser.add_argument('--timeout', type=float, default=None,
                        help='Hard hang timeout in seconds (default: 60, env CAELAB_DIAGNOSTICS_TIMEOUT)')
    parser.add_argument('--soft-timeout', type=float, default=None,
                        help='Soft latency warning threshold in seconds (default: 10, env CAELAB_DIAGNOSTICS_SOFT_TIMEOUT)')
    args = parser.parse_args(argv)
    output = args.output
    try:
        if not output.is_absolute() or not output.parent.is_dir():
            raise ValueError('An absolute new directory with an existing parent is required.')
        output.mkdir(exist_ok=False)
    except (OSError, ValueError) as error:
        print(f'Diagnostics output rejected: {error}', file=sys.stderr)
        return 2
    hard_timeout = _timeout_from_env('CAELAB_DIAGNOSTICS_TIMEOUT', args.timeout, DEFAULT_HARD_TIMEOUT)
    soft_timeout = _timeout_from_env('CAELAB_DIAGNOSTICS_SOFT_TIMEOUT', args.soft_timeout, DEFAULT_SOFT_TIMEOUT)
    caller_timeout = max(hard_timeout + 30.0, DEFAULT_CALLER_TIMEOUT)

    report = {'schema_version': 1, 'status': 'starting', 'checks': {}, 'errors': [],
              'runtime': {'frozen': bool(getattr(sys, 'frozen', False)), 'executable': sys.executable,
                          'bundle_root': getattr(sys, '_MEIPASS', None)},
              'scope': 'Fixed Qt paint and VTK primitive smoke only; not product GUI, native results, solver or clean-PC acceptance',
              'timed_out': False, 'slow_threshold_s': soft_timeout, 'hard_timeout_s': hard_timeout,
              'slow_warning': False,
              'external_deadline': f'Caller must enforce {caller_timeout} seconds; a blocked renderer can prevent Qt timers from firing'}
    path = output / 'diagnostics.json'
    path.write_text(json.dumps(report, indent=2), encoding='utf-8')
    started = time.monotonic()
    try:
        code = _run(output, report)
    except Exception as error:
        report['errors'].append(f'{type(error).__name__}: {error}')
        code = 1
    # Commit success only after checks, cleanup and the event loop have returned.
    elapsed = time.monotonic() - started
    report['elapsed_s'] = elapsed
    report['slow'] = elapsed >= soft_timeout
    report['slow_warning'] = elapsed >= soft_timeout and code == 0 and not report['timed_out']
    if report['timed_out']:
        report['status'] = 'timed_out'
    elif code == 0:
        # Functional checks passed: soft-timeout is a warning, not a failure
        report['status'] = 'passed'
    else:
        report['status'] = 'failed'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return code


if __name__ == '__main__':
    raise SystemExit(main())
