"""On-demand local check of the run attached to a verified conversation turn."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget


class DisplacementLookup(QWidget):
    requested = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        layout.addLayout(row)
        self.node = QLineEdit()
        self.node.setObjectName("trace_displacement_node")
        self.node.setAccessibleName("절점 번호")
        self.node.setPlaceholderText("절점 번호")
        self.node.setValidator(QIntValidator(1, 2_147_483_647, self.node))
        self.axis = QComboBox()
        self.axis.setObjectName("trace_displacement_axis")
        self.axis.setAccessibleName("전역축")
        self.axis.setPlaceholderText("전역축 선택")
        for index, axis in enumerate("XYZ", 1):
            self.axis.addItem(f"{axis} (D{index})", f"D{index}")
        self.button = QPushButton("변위 확인")
        self.button.setObjectName("trace_displacement_lookup")
        self.button.setAutoDefault(False)
        self.button.clicked.connect(self.requested)
        row.addWidget(QLabel("현재 실행 원본에서 직접 조회"))
        row.addWidget(self.node, 1)
        row.addWidget(self.axis)
        row.addWidget(self.button)
        self.output = QLabel()
        self.output.setObjectName("trace_displacement_result")
        self.output.setTextFormat(Qt.PlainText)
        self.output.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.output.setWordWrap(True)
        layout.addWidget(self.output)
        self.node.textChanged.connect(self._changed)
        self.axis.currentIndexChanged.connect(self._changed)
        self.reset()

    def reset(self):
        self.hide()
        self.node.clear()
        self.axis.setCurrentIndex(-1)
        self._changed()

    def _changed(self):
        raw = self.node.text()
        self.output.clear()
        self.button.setEnabled(raw.isascii() and raw.isdecimal() and self.node.hasAcceptableInput()
                               and self.axis.currentIndex() >= 0)

    def start(self):
        self.setEnabled(False)
        self.output.setText("첨부한 계산의 원본 파일을 확인하는 중입니다…")
        return int(self.node.text()), self.axis.currentData()

    def finish(self, numeric):
        self.setEnabled(True)
        if numeric is None:
            self.output.setText("해당 절점의 변위를 확인할 수 없습니다. 원본 실행 폴더, 첨부, 절점 번호와 단위를 확인하세요.")
            return
        ref = numeric.ref
        audit = numeric.operator_provenance
        self.output.setText(
            f"직접 조회 · 절점 {ref.selection['ids'][0]} · {ref.component} = {numeric.values[0]} {ref.units['symbol']}"
            f" · {audit['step']}단계 · {audit['increment']}증분 · 프레임 {audit['frame_index'] + 1}"
            "\n이 값은 AI에 보내거나 대화에 저장하지 않습니다."
        )
