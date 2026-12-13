"""Read-only arithmetic on three explicitly chosen, rechecked DAT output rows."""
from __future__ import annotations

from decimal import Decimal, DecimalException, Inexact, localcontext

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QGroupBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout


def _difference(rows, selection, unit):
    a, b, c, axis = selection
    if axis not in ("X", "Y", "Z") or len({a, b, c}) != 3 or not unit:
        raise ValueError("invalid selection")

    def component(name):
        raw = rows[name]["tokens"][axis.lower()]
        if len(raw) > 128:
            raise ValueError("invalid DAT token")
        value = Decimal(raw.replace("D", "E").replace("d", "e"))
        if not value.is_finite() or abs(value.as_tuple().exponent) > 512:
            raise ValueError("invalid DAT exponent")
        return value

    def show(value):
        if not value:
            return "0"
        value = value.normalize()
        return str(value) if not -5 <= value.adjusted() <= 12 else format(value, "f")

    # Use the original printed tokens, never the rounded view or binary floats.
    with localcontext() as ctx:
        ctx.prec = 1200
        ctx.traps[Inexact] = True
        total = component(a) + component(b)
        reference = component(c)
        return (f"전역 {axis} · {a} + {b} = {show(total)} {unit}   |   {c} = {show(reference)} {unit}"
                f"   |   (A+B)−C = {show(total - reference)} {unit}")


class DatComparison(QGroupBox):
    requested = Signal()

    def __init__(self, parent):
        super().__init__("DAT 최종 프레임 · 절점력 합계 비교", parent)
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        layout.addLayout(controls)
        self.boxes = []
        for role in ("A", "B", "C", "축"):
            box = QComboBox(self)
            box.setObjectName("dat_compare_" + ("axis" if role == "축" else role))
            box.setAccessibleName("전역축" if role == "축" else f"절점 집합 {role}")
            box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            box.setMinimumContentsLength(2 if role == "축" else 7)
            box.setPlaceholderText("선택")
            box.currentIndexChanged.connect(self._changed)
            controls.addWidget(QLabel(role))
            controls.addWidget(box, 1 if role == "축" else 2)
            self.boxes.append(box)
        self.button = QPushButton("합계 비교")
        self.button.setObjectName("dat_compare_run")
        self.button.clicked.connect(self.requested)
        controls.addWidget(self.button)
        self.output = QLabel()
        self.output.setObjectName("dat_compare_result")
        self.output.setWordWrap(True)
        self.output.setTextFormat(Qt.PlainText)
        self.output.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.output)
        note = QLabel("집합에 같은 절점이 있을 수 있습니다. 출력값의 차이만 계산하며 반력이나 평형 여부는 판정하지 않습니다.")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.reset()

    def reset(self):
        self.hide()
        self.setEnabled(False)
        self.output.clear()
        self.button.setEnabled(False)

    def selection(self):
        return tuple(box.currentText() if box.currentIndex() >= 0 else "" for box in self.boxes)

    def _changed(self):
        a, b, c, axis = self.selection()
        if not all((a, b, c, axis)):
            reason = "비교할 세 집합과 전역축을 선택하세요."
        elif len({a, b, c}) != 3:
            reason = "서로 다른 집합을 선택하세요."
        else:
            reason = ""
        self.output.setText(reason)
        self.button.setEnabled(not reason)

    def populate(self, rows, unit, selection):
        if not rows or len(rows) < 3 or not unit:
            self.reset()
            return
        self.setEnabled(True)
        self.show()
        for i, box in enumerate(self.boxes):
            box.blockSignals(True)
            box.clear()
            box.addItems(list(rows) if i < 3 else ["X", "Y", "Z"])
            box.setCurrentIndex(box.findText(selection[i]) if selection else -1)
            box.blockSignals(False)
        self._changed()
        if selection and self.button.isEnabled() and selection == self.selection():
            try:
                self.output.setText(_difference(rows, selection, unit))
            except (DecimalException, KeyError, ValueError):
                self.output.setText("선택한 DAT 원문 수치로 차이를 계산할 수 없습니다.")
