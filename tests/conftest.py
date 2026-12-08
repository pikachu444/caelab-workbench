"""Shared builders for a small cantilever model (test fixture, not a
product example: tests may construct any model they need)."""

import sys
from importlib.machinery import PathFinder

import pytest

from caelab.model.schema import (
    BoundaryCondition,
    Load,
    Material,
    MeshData,
    NamedSet,
    Section,
    Step,
    StructuralModel,
)

_QT_WIDGETS = "PySide6.QtWidgets"
_MODAL_DIALOGS = pytest.StashKey[list[tuple[str, str, str]]]()
_TEST_FAILED = pytest.StashKey[bool]()
_CALL_DIALOG_COUNT = pytest.StashKey[int]()


class _QtWidgetsImportGuard:
    """Install the dialog guard after a test's first QtWidgets import."""

    def __init__(self, install):
        self.install = install

    def find_spec(self, fullname, path=None, target=None):
        if fullname != _QT_WIDGETS:
            return None
        spec = PathFinder.find_spec(fullname, path, target)
        if spec is None:
            return None
        loader = spec.loader
        original_exec = loader.exec_module

        def exec_module(module):
            loader.exec_module = original_exec
            original_exec(module)
            self.install(module.QMessageBox)

        loader.exec_module = exec_module
        return spec


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "allow_qmessagebox: exercise real QMessageBox dialogs and arrange for them to close",
    )


def _describe_dialogs(dialogs):
    return "\n".join(f"QMessageBox.{kind}({title!r}): {body}" for kind, title, body in dialogs)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    dialogs = item.stash.get(_MODAL_DIALOGS, ())
    if report.when in ("setup", "call"):
        if report.skipped and dialogs:
            report.outcome = "failed"
            report.longrepr = f"AssertionError: Unexpected modal dialogs:\n{_describe_dialogs(dialogs)}"
            item.stash[_CALL_DIALOG_COUNT] = len(dialogs)
        if report.when == "call":
            item.stash[_CALL_DIALOG_COUNT] = len(dialogs)
    if report.when in ("setup", "call") and report.failed:
        item.stash[_TEST_FAILED] = True
    if report.failed and dialogs:
        report.sections.append(("Unexpected modal dialogs", _describe_dialogs(dialogs)))
    return report


@pytest.fixture(autouse=True)
def _guard_unexpected_qmessagebox(request):
    if request.node.get_closest_marker("allow_qmessagebox") is not None:
        yield
        return

    dialogs = request.node.stash[_MODAL_DIALOGS] = []
    # Keep this patch separate from the test's own monkeypatch fixture.
    with pytest.MonkeyPatch.context() as guard:
        def install(message_box):
            def capture(kind):
                def dialog(parent, title="", text="", *args, **kwargs):
                    dialogs.append((kind, title, text))
                    return message_box.StandardButton.Ok

                return staticmethod(dialog)

            def exec_dialog(box):
                dialogs.append(("exec", box.windowTitle(), box.text()))
                return 0

            for kind in ("warning", "critical", "information", "question", "about", "aboutQt"):
                guard.setattr(message_box, kind, capture(kind))
            guard.setattr(message_box, "exec", exec_dialog)

        widgets = sys.modules.get(_QT_WIDGETS)
        if widgets is not None:
            install(widgets.QMessageBox)
            yield
        else:
            finder = _QtWidgetsImportGuard(install)
            sys.meta_path.insert(0, finder)
            try:
                yield
            finally:
                sys.meta_path.remove(finder)

    call_dialogs = request.node.stash.get(_CALL_DIALOG_COUNT, 0)
    if dialogs and (not request.node.stash.get(_TEST_FAILED, False) or len(dialogs) > call_dialogs):
        raise AssertionError(f"Unexpected modal dialogs:\n{_describe_dialogs(dialogs)}")


def cantilever_model(nx=10, ny=2, nz=2, length=1.0, width=0.1, height=0.1,
                     force_y=-1000.0) -> StructuralModel:
    nodes: dict[int, list[float]] = {}
    nid = 0
    index: dict[tuple[int, int, int], int] = {}
    for i in range(nx + 1):
        for j in range(ny + 1):
            for k in range(nz + 1):
                nid += 1
                index[(i, j, k)] = nid
                nodes[nid] = [length * i / nx, width * j / ny, height * k / nz]
    elements: dict[int, dict] = {}
    eid = 0
    for i in range(nx):
        for j in range(ny):
            for k in range(nz):
                eid += 1
                n = [index[(i + di, j + dj, k + dk)] for di, dj, dk in
                     [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
                      (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]]
                elements[eid] = {"type": "C3D8", "nodes": n}
    fixed = [index[(0, j, k)] for j in range(ny + 1) for k in range(nz + 1)]
    tip = [index[(nx, j, k)] for j in range(ny + 1) for k in range(nz + 1)]
    return StructuralModel(
        name="cantilever",
        sets={
            "FIX": NamedSet("node", fixed),
            "TIP": NamedSet("node", tip),
            "ALL_ELEMS": NamedSet("element", list(elements)),
        },
        mesh=MeshData(nodes=nodes, elements=elements),
        materials=[Material("STEEL", "linear_elastic",
                            {"youngs_modulus": 210e9, "poissons_ratio": 0.3,
                             "density": 7850.0})],
        sections=[Section("SOLID", "solid", "ALL_ELEMS", "STEEL")],
        steps=[Step("STEP1", "linear_static", loads=["TIP_FORCE"], bcs=["FIX_BC"])],
        loads=[Load("TIP_FORCE", "force", "TIP", {"fy": force_y})],
        bcs=[BoundaryCondition("FIX_BC", "FIX", [1, 2, 3])],
    )
