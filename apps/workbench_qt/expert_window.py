"""Independent, file-based expert discussion. Opening never calls a model."""
from __future__ import annotations

import argparse
import copy
import html
import hashlib
import inspect
import os
import queue
import re
import sys
import threading
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer, QSettings
from PySide6.QtGui import QFont, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)

from caelab.assist import discussions, experts, provider_steps
from caelab.workbench import Workbench
from .theme import (UI_FONT_STACK, MONO_FONT_STACK, build_stylesheet, current_theme_mode, get_palette,
                    register_theme_listener, status_badge_style, theme_toggle_label, toggle_theme_mode)
from . import expert_reviews
from .expert_chat import ChatBrowser, QuestionEdit, evidence_name, human_text, markdown_body, proposal_text, source_name, evidence_cautions, proposal_brief, user_error


def _evidence_name(evidence):
    label = evidence_name(evidence)
    frame_index = evidence.get('frame_index') if isinstance(evidence, dict) else None
    if isinstance(frame_index, int) and not isinstance(frame_index, bool):
        return f"{label} · 프레임 {frame_index + 1}"
    return label


def _unit_summary_tag(evidence) -> str:
    units = (evidence.get('units') or {}) if isinstance(evidence, dict) else {}
    if not units:
        return ' · 단위 미확인'
    origin = ' (사용자 선언)' if evidence.get('unit_source') == 'user' else ' (출처 미확인)'
    return ' · 단위: ' + ' / '.join(str(v) for v in list(units.values())[:3]) + origin


def _run_time_text(value) -> str:
    text = str(value or '')
    if not text:
        return ''
    try:
        from datetime import datetime
        return datetime.fromisoformat(text.replace('Z', '+00:00')).astimezone().strftime('%m/%d %H:%M:%S')
    except (ValueError, TypeError):
        return text[:16]


def _view_settings(settings=None):
    if settings is not None:
        return settings
    override = os.environ.get('CAELAB_EXPERT_SETTINGS_PATH', '').strip()
    if override:
        return QSettings(override, QSettings.IniFormat)
    return QSettings(QSettings.defaultFormat(), QSettings.UserScope, 'CAELAB', 'ExpertChat')


_QUESTION_SCOPE_LABELS = (
    ('결과·사례 분석', 'case_analysis'),
    ('이론·문헌 자문 (첨부 없이)', 'theory'),
)


def _normalize_question_scope(value) -> str:
    return 'theory' if str(value or '').strip() == 'theory' else 'case_analysis'


class ExpertWindow(QMainWindow):
    def __init__(self, discussion_path=None, *, project_path=None, node_id=None,
                 run_id=None, requested_frame_index: int | None = None,
                 workbench=None, view_settings=None):
        if requested_frame_index is not None and (
                isinstance(requested_frame_index, bool)
                or not isinstance(requested_frame_index, int)
                or requested_frame_index < 0):
            raise ValueError('요청한 프레임 번호는 0 이상의 정수여야 합니다.')
        super().__init__()
        self._owns_workbench = workbench is None
        self.workbench = workbench or Workbench()
        self.view_settings = _view_settings(view_settings)
        self._pending_view = None
        self.path = None
        self.document = {}
        self._loaded_draft = None
        self._native_analysis_framing = None
        self.project_path, self.node_id, self.run_id = project_path, node_id, run_id
        self.requested_frame_index = requested_frame_index
        self.frame_context_state = 'none' if requested_frame_index is None else 'requested'
        self._operation = None
        self._op_token = None
        self._closed = False
        self._mailbox = queue.Queue()
        self._stage_mailbox = queue.Queue()
        self._stage_token = None
        self._cancel = threading.Event()
        self._close_after = False
        self._pending_message = None
        self._asset_issues = []
        self._asset_mailbox = queue.Queue()
        self._asset_token = None
        self._asset_verifying = False
        self._asset_verify_failed = False
        self._asset_warning_tone = 'warning'
        self._handoff_notice_active = False
        self._last_case_role = 'convergence'
        self.setWindowTitle('전문가 논의')
        self.resize(1100, 850)
        self.setMinimumSize(680, 580)
        self._edit_actions = []
        menu = self.menuBar().addMenu('대화')
        for label, slot, shortcut in (
            ('새 대화', self.new_document, QKeySequence.New),
            ('열기…', self.open_document, QKeySequence.Open),
            ('저장', self.save_document, QKeySequence.Save),
            ('다시 읽기', self.reload_document, QKeySequence.Refresh),
            ('제약과 실패 기록…', self.edit_context, None),
        ):
            action = menu.addAction(label)
            action.triggered.connect(slot)
            if shortcut:
                action.setShortcut(shortcut)
            self._edit_actions.append(action)
        self.view_menu = self.menuBar().addMenu('보기(&V)')
        self.theme_action = self.view_menu.addAction(theme_toggle_label(), toggle_theme_mode)
        root = QWidget()
        root.setObjectName('chatRoot')
        self._root = root
        outer = QHBoxLayout(root)
        outer.setContentsMargins(10, 6, 10, 6)
        outer.addStretch()
        column = QWidget()
        column.setMaximumWidth(1280)
        self._column = column
        layout = QVBoxLayout(column)
        self._column_layout = layout
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        top = QHBoxLayout()
        self.heading = QLabel('새 대화')
        self.heading.setWordWrap(True)
        self.heading.setObjectName('heading')
        heading_font = QFont()
        heading_font.setPointSize(13)
        heading_font.setBold(True)
        self.heading.setFont(heading_font)
        top.addWidget(self.heading, 1)
        self.trace_button = QPushButton('도구·근거 추적')
        self.trace_button.setObjectName('trace_drawer_button')
        self.trace_button.setToolTip('요청별 도구 호출, 인용 출처, 검증 수준(실공급자 검증 vs 계약 검증)을 확인합니다.')
        self.trace_button.clicked.connect(self.show_trace_drawer)
        top.addWidget(self.trace_button)
        self.settings = QPushButton('연결 설정')
        self.settings.clicked.connect(self.configure_provider)
        top.addWidget(self.settings)
        layout.addLayout(top)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.hide()
        layout.addWidget(self.status)
        asset_row = QHBoxLayout()
        self.asset_warning = QLabel()
        self.asset_warning.setWordWrap(True)
        self.asset_warning.setStyleSheet(status_badge_style('warning'))
        self.asset_warning.hide()
        asset_row.addWidget(self.asset_warning, 1)
        self.reverify_assets_button = QPushButton('다시 확인')
        self.reverify_assets_button.setObjectName('reverify_assets_button')
        self.reverify_assets_button.clicked.connect(self._start_asset_verification)
        self.reverify_assets_button.hide()
        asset_row.addWidget(self.reverify_assets_button)
        layout.addLayout(asset_row)
        self.transcript = ChatBrowser()
        self.transcript.setObjectName('conversation')
        layout.addWidget(self.transcript, 1)
        composer_card = QFrame()
        composer_card.setObjectName('sectionCard')
        self.composer_card = composer_card
        composer_layout = QVBoxLayout(composer_card)
        self._composer_layout = composer_layout
        composer_layout.setContentsMargins(8, 6, 8, 6)
        composer_layout.setSpacing(4)
        attachment_line = QHBoxLayout()
        self.basis = QLabel('이번 질문의 첨부: 선택하지 않음')
        self.basis.setObjectName('basis')
        self.basis.setWordWrap(True)
        attachment_line.addWidget(self.basis, 1)
        self.attachments_button = QPushButton('첨부 자료')
        self.attachments_button.clicked.connect(self.show_attachments)
        attachment_line.addWidget(self.attachments_button)
        self.proposals_button = QPushButton('제안 검토')
        self.proposals_button.clicked.connect(self.show_proposals)
        attachment_line.addWidget(self.proposals_button)
        composer_layout.addLayout(attachment_line)
        options_line = QHBoxLayout()
        options_line.addWidget(QLabel('질문 범위'))
        self.scope_combo = QComboBox()
        self.scope_combo.setObjectName('scope_combo')
        self.scope_combo.setAccessibleName('이번 질문의 범위')
        self.scope_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.scope_combo.setToolTip('결과·사례 분석은 첨부 자료와 함께 질문하고, 이론·문헌 자문은 첨부 없이 일반 이론·문헌을 질문합니다.')
        for label, value in _QUESTION_SCOPE_LABELS:
            self.scope_combo.addItem(label, value)
        self.scope_combo.currentIndexChanged.connect(self._on_scope_changed)
        options_line.addWidget(self.scope_combo)
        options_line.addWidget(QLabel('다음 역할'))
        self.role = QComboBox()
        self.role.setAccessibleName('이번 질문의 전문가 역할')
        self.role.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.role.setMinimumContentsLength(9)
        self.role.setToolTip('지금 작성하는 다음 질문에 적용됩니다. 이전 답변의 역할은 바뀌지 않습니다.')
        for template in self.workbench.expert_templates():
            self.role.addItem(template.name, template.id)
        self.role.currentIndexChanged.connect(self._on_role_changed)
        options_line.addWidget(self.role)
        options_line.addStretch(1)
        composer_layout.addLayout(options_line)
        # Keep the evidence profile on its own row so Korean labels do not force
        # the composer wider than a half-screen FHD window on Windows fonts.
        options_line = QHBoxLayout()
        options_line.addWidget(QLabel('관련성 판정'))
        self.retrieval_profile_combo = QComboBox()
        self.retrieval_profile_combo.setObjectName('retrieval_profile_combo')
        self.retrieval_profile_combo.setAccessibleName('근거 관련성 판정 프로필')
        self.retrieval_profile_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.retrieval_profile_combo.setMinimumContentsLength(14)
        self.retrieval_profile_combo.setToolTip('문헌 검색 후보의 관련성을 판정할 방법을 선택합니다.')
        for idx, entry in enumerate(provider_steps.list_retrieval_profiles()):
            self.retrieval_profile_combo.addItem(entry['label'], entry['ref'])
            if entry.get('tooltip'):
                self.retrieval_profile_combo.setItemData(idx, entry['tooltip'], Qt.ToolTipRole)
        self.retrieval_profile_combo.currentIndexChanged.connect(self._on_retrieval_profile_changed)
        options_line.addWidget(self.retrieval_profile_combo)
        options_line.addStretch(1)
        composer_layout.addLayout(options_line)
        self.question = QuestionEdit()
        self.question.setObjectName('composer')
        self.question.setPlaceholderText('질문을 적으세요… Enter 보내기 · Shift+Enter 줄바꿈')
        self.question.setToolTip('Enter 또는 Ctrl+Enter로 보내기 · Shift+Enter로 줄바꿈. 한글 조합 중에는 보내지 않습니다.')
        self.question.submitted.connect(self.ask)
        composer_layout.addWidget(self.question)
        send_line = QHBoxLayout()
        send_line.addStretch(1)
        self.wait_label = QLabel('')
        self.wait_label.setWordWrap(False)
        send_line.addWidget(self.wait_label)
        self.stop = QPushButton('중단')
        self.stop.clicked.connect(self.cancel_request)
        self.stop.setEnabled(False)
        send_line.addWidget(self.stop)
        self.ask_button = QPushButton('보내기')
        self.ask_button.setObjectName('primary')
        self.ask_button.clicked.connect(self.ask)
        send_line.addWidget(self.ask_button)
        composer_layout.addLayout(send_line)
        layout.addWidget(composer_card)
        outer.addWidget(column, 1)
        outer.addStretch()
        self.setCentralWidget(root)

        self.attachments_dialog = QDialog(self)
        self.attachments_dialog.setWindowTitle('대화의 첨부 자료')
        self.attachments_dialog.resize(680, 520)
        attachment_layout = QVBoxLayout(self.attachments_dialog)
        attachment_layout.addWidget(QLabel('목록 선택은 미리보기입니다. 이번 질문에 쓸 자료는 아래에서 선택하세요.'))
        self.sources = QListWidget()
        self.sources.setWordWrap(True)
        self.sources.currentItemChanged.connect(self.preview_evidence)
        attachment_layout.addWidget(self.sources, 1)
        self.attachment_preview = QPlainTextEdit()
        self.attachment_preview.setReadOnly(True)
        attachment_layout.addWidget(self.attachment_preview, 1)
        attachment_actions = QHBoxLayout()
        self.use_source = QPushButton('이번 질문에 첨부')
        self.use_source.clicked.connect(self.select_evidence)
        attachment_actions.addWidget(self.use_source)
        self.capture = QPushButton('계산 결과 가져오기…')
        self.capture.setVisible(bool(project_path))
        self.capture.clicked.connect(self.capture_run)
        attachment_actions.addWidget(self.capture)
        self.import_button = QPushButton('파일 첨부…')
        self.import_button.clicked.connect(self.import_files)
        attachment_actions.addWidget(self.import_button)
        attachment_layout.addLayout(attachment_actions)
        self.proposals_dialog = QDialog(self)
        self.proposals_dialog.setWindowTitle('미적용 제안 검토')
        self.proposals_dialog.resize(680, 570)
        proposal_layout = QVBoxLayout(self.proposals_dialog)
        self.proposal_choice = QComboBox()
        self.proposal_choice.setAccessibleName('검토할 제안')
        self.proposal_choice.currentIndexChanged.connect(self.preview_proposal)
        proposal_layout.addWidget(self.proposal_choice)
        self.proposals = QPlainTextEdit()
        self.proposals.setReadOnly(True)
        proposal_layout.addWidget(self.proposals, 1)
        proposal_actions = QHBoxLayout()
        self.check_proposal = QPushButton('원본 변경 여부 확인')
        self.check_proposal.clicked.connect(self.check_selected_proposal)
        proposal_actions.addWidget(self.check_proposal)
        self.reject_proposal = QPushButton('제안 거절')
        self.reject_proposal.clicked.connect(self.reject_selected_proposal)
        proposal_actions.addWidget(self.reject_proposal)
        proposal_layout.addLayout(proposal_actions)
        # Configuration remains available; lengthy transport diagnostics are not conversation content.
        self.provider = QLabel(self)
        self.provider.hide()
        self.recheck = QPushButton('설정 다시 확인', self)
        self.recheck.hide()
        self.recheck.clicked.connect(self.refresh_provider)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)
        self.timer.start(50)
        self.apply_theme()
        register_theme_listener(self.apply_theme)
        if discussion_path:
            self._load(Path(discussion_path), create=True)
            if run_id and not (self.document.get('evidences') or self.document.get('turns')):
                self._notice('프로젝트의 계산 결과가 전달되었습니다. 첨부 자료에서 가져올 결과를 확인하세요.')
                self._handoff_notice_active = True
        else:
            self.render()

    def apply_theme(self, mode: str | None = None):
        if getattr(self, '_closed', False):
            return
        resolved = mode if mode in ('dark', 'light') else current_theme_mode()
        self._theme_mode = resolved
        p = get_palette(resolved)
        self.setStyleSheet(build_stylesheet(resolved))
        self.theme_action.setText(theme_toggle_label(resolved))
        self.asset_warning.setStyleSheet(
            status_badge_style(getattr(self, '_asset_warning_tone', 'warning'), resolved)
        )
        self.status.setStyleSheet(status_badge_style('neutral', resolved))
        self.transcript.document().setDefaultStyleSheet(
            f'body, p, li, td, th {{ font-family: {UI_FONT_STACK}; color: {p["text_primary"]}; }} '
            'p { margin-top: 8px; margin-bottom: 12px; line-height: 150%; } '
            f'pre, code {{ font-family: {MONO_FONT_STACK}; background-color: {p["code_bg"]}; white-space: pre-wrap; }} '
            f'th {{ background-color: {p["header_bg"]}; }} td, th {{ padding: 6px; }}')
        if hasattr(self, 'document'):
            self.render()

    @property
    def assets(self):
        return self.path.parent / 'assets'

    def _notice(self, text):
        self._handoff_notice_active = False
        self.status.setText(human_text(text))
        self.status.setVisible(bool(text))

    def _error(self, error):
        self._notice(user_error(error))

    def show_attachments(self):
        self.attachments_dialog.show()

    def show_proposals(self):
        self.proposals_dialog.show()

    def _start_asset_verification(self, _checked=False):
        token = object()
        self._asset_token = token
        self._asset_issues = []
        self._asset_verify_failed = False
        target_assets = self._asset_state()
        has_assets = any(target_assets)
        if not has_assets or not self.path:
            self._asset_verifying = False
            self._asset_warning_tone = 'warning'
            self.asset_warning.setStyleSheet(
                status_badge_style('warning', getattr(self, '_theme_mode', None))
            )
            self.asset_warning.setText('')
            self.asset_warning.setVisible(False)
            self._set_busy(bool(self._operation))
            return

        self._asset_verifying = True
        self._asset_warning_tone = 'running'
        self.asset_warning.setStyleSheet(
            status_badge_style('running', getattr(self, '_theme_mode', None))
        )
        self.asset_warning.setText('첨부 자료와 보존된 요청 기록의 무결성을 확인하는 중입니다…')
        self.asset_warning.setVisible(True)
        self._set_busy(bool(self._operation))

        target_path = Path(self.path).resolve()
        target_document = copy.deepcopy(self.document)
        target_revision = target_document.get('revision')
        target_assets = copy.deepcopy(target_assets)
        workbench = self.workbench
        asset_mailbox = self._asset_mailbox

        def worker():
            try:
                issues = workbench.expert_discussion_issues(target_path, target_document)
                asset_mailbox.put((token, target_path, target_revision, target_assets, True, issues))
            except Exception as exc:
                asset_mailbox.put((token, target_path, target_revision, target_assets, False, [f'무결성 검증 실패: {exc}']))

        threading.Thread(target=worker, daemon=True).start()

    def _asset_state(self):
        keys = ('request_context_ref', 'request_artifact_ref', 'request_artifact_sha256',
                'tool_trace_ref', 'retrieval_trace_ref')
        request_refs = [
            (turn.get('id'), *(turn.get(key) for key in keys))
            for turn in self.document.get('turns', [])
            if any(turn.get(key) is not None for key in keys)
            or (turn.get('status') == 'completed'
                and (turn.get('question_scope') == 'theory' or turn.get('schema_version') == 2))
        ]
        return (self.document.get('evidences'), self.document.get('proposals'), request_refs,
                self.document.get('review_requests'), self.document.get('review_resolution_events'))

    def wait_for_asset_verification(self, timeout=5.0):
        start = time.monotonic()
        while getattr(self, '_asset_verifying', False):
            self._poll()
            if not getattr(self, '_asset_verifying', False):
                break
            if time.monotonic() - start > timeout:
                break
            QApplication.processEvents()
            time.sleep(0.01)
        self._poll()

    def _current_scope(self) -> str:
        combo = getattr(self, 'scope_combo', None)
        return _normalize_question_scope(combo.currentData() if combo is not None else 'case_analysis')

    def _selected_template(self):
        role_id = self.role.currentData() if hasattr(self, 'role') else None
        for template in self.workbench.expert_templates():
            if template.id == role_id:
                return template
        return None

    def _current_retrieval_profile_ref(self):
        data = self.retrieval_profile_combo.currentData() if hasattr(self, 'retrieval_profile_combo') else None
        return copy.deepcopy(data) if isinstance(data, dict) else None

    def _sync_retrieval_profile_widget(self, profile_ref):
        if not hasattr(self, 'retrieval_profile_combo'):
            return
        combo = self.retrieval_profile_combo
        combo.blockSignals(True)
        try:
            target = None
            if isinstance(profile_ref, dict) and 'profile_id' in profile_ref and 'content_sha256' in profile_ref:
                target = {'profile_id': profile_ref['profile_id'], 'content_sha256': profile_ref['content_sha256']}
            found = -1
            for idx in range(combo.count()):
                if combo.itemData(idx) == target:
                    found = idx
                    break
            if found < 0 and target is not None:
                combo.addItem(f"사용자 지정 ({target['profile_id']})", target)
                found = combo.count() - 1
            combo.setCurrentIndex(max(0, found))
        finally:
            combo.blockSignals(False)

    def _on_retrieval_profile_changed(self, _index=None):
        self._sync_draft_context_in_document()

    def _sync_draft_context_in_document(self):
        if not isinstance(self.document, dict):
            return
        scope = self._current_scope()
        role_id = self.role.currentData() or ('theory' if scope == 'theory' else 'convergence')
        profile_ref = self._current_retrieval_profile_ref()
        if (self.document.get('schema_version') == 2 or 'question_scope' in self.document
                or scope == 'theory' or profile_ref is not None):
            self.document['question_scope'] = scope
            draft_ctx = dict(self.document.get('draft_context') or {})
            draft_ctx['question_scope'] = scope
            draft_ctx['template_id'] = role_id
            draft_ctx['retrieval_assessment_profile_ref'] = profile_ref
            self.document['draft_context'] = draft_ctx

    def _sync_scope_and_role_widgets(self, scope: str, template_id: str | None = None):
        scope = _normalize_question_scope(scope)
        scope_idx = self.scope_combo.findData(scope)
        if scope_idx >= 0:
            self.scope_combo.blockSignals(True)
            self.scope_combo.setCurrentIndex(scope_idx)
            self.scope_combo.blockSignals(False)
        target_role = template_id or ('theory' if scope == 'theory' else None)
        if target_role:
            role_idx = self.role.findData(target_role)
            if role_idx >= 0:
                self.role.blockSignals(True)
                self.role.setCurrentIndex(role_idx)
                self.role.blockSignals(False)
                if target_role != 'theory':
                    self._last_case_role = target_role

    def set_native_analysis_draft(self, text):
        if self._current_scope() != 'case_analysis' or self.question.toPlainText().strip():
            return
        self._native_analysis_framing = text
        self.question.setPlainText(text)

    def _remove_native_analysis_framing(self):
        draft_context = self.document.get('draft_context') or {}
        saved_framing = draft_context.pop('native_analysis_framing', None)
        framing = self._native_analysis_framing or saved_framing
        self._native_analysis_framing = None
        if isinstance(framing, str) and framing:
            self.question.clear()
            if self.path:
                self.document['draft_question'] = ''
            self._notice('계산 결과와 로그가 담긴 자동 초안을 제외했습니다. 이론 질문을 입력하세요.')

    def _on_scope_changed(self, _index=None):
        scope = self._current_scope()
        current_role = self.role.currentData()
        if scope == 'theory':
            self._remove_native_analysis_framing()
            if current_role and current_role != 'theory':
                self._last_case_role = current_role
            theory_idx = self.role.findData('theory')
            if theory_idx >= 0 and current_role != 'theory':
                self.role.blockSignals(True)
                self.role.setCurrentIndex(theory_idx)
                self.role.blockSignals(False)
        elif current_role == 'theory':
            restore_idx = self.role.findData(getattr(self, '_last_case_role', 'convergence'))
            if restore_idx < 0:
                restore_idx = 0
            self.role.blockSignals(True)
            self.role.setCurrentIndex(restore_idx)
            self.role.blockSignals(False)
        self._sync_draft_context_in_document()
        if hasattr(self, 'document'):
            self.render()

    def _on_role_changed(self, _index=None):
        current_role = self.role.currentData()
        if current_role and current_role != 'theory':
            self._last_case_role = current_role
        self._sync_draft_context_in_document()
        if hasattr(self, 'document'):
            self.render()

    def _load(self, path, *, create=False):
        self._save_view_state()
        document = self.workbench.open_expert_discussion(path, create=create)
        self.path, self.document = Path(path).resolve(), document
        self._op_token = None
        self._pending_message = None
        draft_ctx = document.get('draft_context') or {}
        self._native_analysis_framing = draft_ctx.get('native_analysis_framing')
        scope = _normalize_question_scope(
            draft_ctx.get('question_scope')
            if isinstance(draft_ctx, dict) and 'question_scope' in draft_ctx
            else document.get('question_scope')
        )
        template_id = draft_ctx.get('template_id') if isinstance(draft_ctx, dict) else None
        self._sync_scope_and_role_widgets(scope, template_id=template_id)
        profile_ref = draft_ctx.get('retrieval_assessment_profile_ref') if isinstance(draft_ctx, dict) else None
        self._sync_retrieval_profile_widget(profile_ref)
        self.question.setPlainText(document.get('draft_question', ''))
        self._loaded_draft = self._editable_draft()
        self._start_asset_verification()
        self.render()
        self._notice('')
        self._read_view_state()

    def _ensure_document(self):
        if self.path:
            return True
        draft = self.question.toPlainText()
        scope = self._current_scope()
        role_id = self.role.currentData()
        profile_ref = self._current_retrieval_profile_ref()
        framing = self._native_analysis_framing
        self.new_document()
        if self.path is not None:
            self._native_analysis_framing = framing
            if draft and not self.question.toPlainText():
                self.question.setPlainText(draft)
            self._sync_scope_and_role_widgets(scope, template_id=role_id)
            self._sync_retrieval_profile_widget(profile_ref)
            self._sync_draft_context_in_document()
            self.render()
        return self.path is not None

    def new_document(self):
        if not self._save_before_leaving():
            return
        name, _ = QFileDialog.getSaveFileName(self, '새 대화 파일', 'discussion.json', '대화 (*.json)')
        if not name:
            return
        try:
            path = Path(name)
            if path.exists():
                self._notice('이미 있는 대화는 열기를 사용하세요. 새 대화로 덮어쓰지 않습니다.')
                return
            self._load(path, create=True)
        except Exception as error:
            self._error(error)

    def open_document(self):
        if not self._save_before_leaving():
            return
        name, _ = QFileDialog.getOpenFileName(self, '대화 열기', '', '대화 (*.json)')
        if name:
            try:
                self._load(Path(name))
            except Exception as error:
                self._error(error)

    def reload_document(self):
        if self.path:
            # A conflict must not discard the unsaved question draft.
            draft = self.question.toPlainText()
            try:
                self._load(self.path)
                if draft:
                    self.question.setPlainText(draft)
            except Exception as error:
                self._error(error)

    def _editable_draft(self):
        return (
            self.document.get('revision'), self._native_analysis_framing,
            self.question.toPlainText(), self.document.get('title'),
            copy.deepcopy(self.document.get('constraints')), self.document.get('selected_evidence_id'),
            copy.deepcopy(self.document.get('failures')),
            self.document.get('provider_id'), self._current_scope(), self.role.currentData(),
            self._current_retrieval_profile_ref(),
        )

    def _save_before_leaving(self):
        if self._loaded_draft is not None and self._editable_draft() == self._loaded_draft:
            self._save_view_state()
            return True
        return self.save_document()

    def save_document(self):
        if not self.path:
            return True
        if self._operation:
            return False
        try:
            candidate = copy.deepcopy(self.document)
            candidate['draft_question'] = self.question.toPlainText()
            scope = self._current_scope()
            profile_ref = self._current_retrieval_profile_ref()
            if (candidate.get('schema_version') == 2 or 'question_scope' in candidate
                    or scope == 'theory' or profile_ref is not None):
                candidate['question_scope'] = scope
                draft_ctx = dict(candidate.get('draft_context') or {})
                draft_ctx['question_scope'] = scope
                role_id = self.role.currentData()
                if role_id:
                    draft_ctx['template_id'] = role_id
                draft_ctx['retrieval_assessment_profile_ref'] = profile_ref
                if self._native_analysis_framing and scope == 'case_analysis':
                    draft_ctx['native_analysis_framing'] = self._native_analysis_framing
                candidate['draft_context'] = draft_ctx
            self.document = self.workbench.save_expert_discussion(
                self.path, candidate, expected_revision=self.document['revision'])
            self._loaded_draft = self._editable_draft()
            self._save_view_state()
            self.statusBar().showMessage('대화를 저장했습니다.', 3000)
            return True
        except Exception as error:
            self._error(error)
            return False

    def render(self):
        mode = getattr(self, '_theme_mode', None)
        p = get_palette(mode)
        bar = self.transcript.verticalScrollBar()
        # Until the reader scrolls, a reopened document stays on its saved text, not
        # its old pixel offset: late status updates can change the layout height.
        anchor, self.transcript.restored_anchor = self.transcript.restored_anchor, None
        mark = self.transcript.text_mark(anchor[0]) if anchor is not None else None
        old_position, follow = bar.value(), anchor is None and bar.maximum() - bar.value() <= 32
        self.transcript.follow_tail = follow
        preview = self.sources.currentItem()
        preview_id = preview.data(Qt.UserRole) if preview else None
        selected = self.document.get('selected_evidence_id')
        if preview_id not in self.document.get('evidences', {}):
            preview_id = selected
        self.sources.blockSignals(True)
        self.sources.clear()
        for evidence_id, evidence in self.document.get('evidences', {}).items():
            label = _evidence_name(evidence)
            cautions = self._cautions(evidence)
            if cautions:
                label += '\n' + ' · '.join(cautions)
            item = QListWidgetItem(label + (' · 이번 질문에 첨부' if evidence_id == selected else ''))
            item.setData(Qt.UserRole, evidence_id)
            self.sources.addItem(item)
            if evidence_id == (preview_id or selected):
                self.sources.setCurrentItem(item)
        self.sources.blockSignals(False)
        self.preview_evidence()
        if getattr(self, '_handoff_notice_active', False) and (
                bool(self.document.get('evidences'))
                or bool(self.document.get('turns'))
                or getattr(self, '_asset_verify_failed', False)):
            self._notice('')
        evidence = self.document.get('evidences', {}).get(selected)
        scope = self._current_scope()
        basis_lines = []
        if scope == 'theory':
            basis_lines.append('이번 질문 범위: 이론·문헌 자문 (결과·모델 첨부 없이 질문)')
            template = self._selected_template()
            tools = tuple(getattr(template, 'allowed_tools', ()) or ()) if template is not None else ()
            if template is not None and 'knowledge' not in tools:
                basis_lines.append('선택한 역할은 문헌 검색 도구를 사용하지 않습니다. 문헌 근거가 필요하면 일반 CAE 이론·문헌 자문 역할을 선택하세요.')
            if evidence is not None:
                basis_lines.append('참고: 이론·문헌 자문 범위에서는 선택한 첨부 자료를 모델에 전달하지 않습니다.')
        else:
            if self.role.currentData() == 'theory':
                basis_lines.append('계산 결과 분석에는 실행 근거를 읽는 역할을 선택하세요. 첨부 없이 질문하려면 이론·문헌 자문 범위로 바꾸세요.')
            if self.requested_frame_index is not None:
                draft_line = f'초안 기준: 전달받은 계산 · 프레임 {self.requested_frame_index + 1}'
                if self.frame_context_state == 'missing':
                    draft_line += ' (기록 없음)'
                if evidence is not None:
                    same_run = self.run_id is None or evidence.get('run_id') == self.run_id
                    same_frame = evidence.get('frame_index') == self.requested_frame_index
                    is_manual = evidence.get('source_kind') == 'manual'
                    if not same_run and same_frame:
                        draft_line += ' · 선택한 첨부는 수동 파일' if is_manual else ' · 선택한 첨부와 다른 실행'
                    elif same_run and not same_frame:
                        draft_line += ' · 선택한 첨부와 다른 프레임'
                    elif not same_run and not same_frame:
                        draft_line += ' · 선택한 첨부는 수동 파일·다른 프레임' if is_manual else ' · 선택한 첨부와 다른 실행·프레임'
                basis_lines.append(draft_line)
            elif self.run_id is not None and evidence is not None and evidence.get('run_id') != self.run_id:
                is_manual = evidence.get('source_kind') == 'manual'
                basis_lines.append(
                    '초안 기준: 전달받은 계산 · 선택한 첨부는 수동 파일'
                    if is_manual else
                    '초안 기준: 전달받은 계산 · 선택한 첨부와 다른 실행'
                )
            attach_line = '이번 질문의 첨부: ' + (_evidence_name(evidence) if evidence else '선택하지 않음')
            if evidence and evidence.get('units'):
                attach_line += _unit_summary_tag(evidence)
            basis_lines.append(attach_line)
            if evidence and self._cautions(evidence):
                basis_lines.append(' · '.join(self._cautions(evidence)))
        self.basis.setText('\n'.join(basis_lines))
        self._sync_composer_layout()
        self.attachments_button.setText(f"첨부 자료 ({self.sources.count()})")
        fragments = []
        labels = {'completed': '', 'pending': '답변을 기다리고 있습니다…', 'failed': '답변을 받지 못했습니다.',
                  'unavailable': '연결 설정을 확인해 주세요.', 'timed_out': '응답 시간이 초과되었습니다.',
                  'cancelled': '응답 대기를 중단했습니다.', 'interrupted': '이전 질문의 응답이 중단되었습니다.'}
        turns = list(self.document.get('turns', []))
        if self._pending_message:
            turns.append(self._pending_message)
        for turn in turns:
            source = self.document.get('evidences', {}).get(turn.get('evidence_id'), {})
            question = html.escape(human_text(turn.get('question', ''))).replace('\n', '<br>')
            turn_scope = _normalize_question_scope(turn.get('question_scope'))
            if turn_scope == 'theory':
                source_header = f"<p style='color:{p['text_secondary']}; margin-top:26px'>나 · 이론·문헌 자문 (첨부 없음)</p>"
            else:
                cautions = self._cautions(source)
                source_label = _evidence_name(source)
                turn_frame_index = source.get('frame_index')
                frame_tag = (
                    f" · 프레임 {turn_frame_index + 1}"
                    if isinstance(turn_frame_index, int)
                    and not isinstance(turn_frame_index, bool)
                    and ' · 프레임 ' not in source_label
                    else ''
                )
                units = source.get('units') or {}
                if not units:
                    cautions = [note for note in cautions if note != '단위 미확인']
                unit_tag = _unit_summary_tag(source)
                source_header = (
                    f"<p style='color:{p['text_secondary']}; margin-top:26px'>나 · {html.escape(source_label + frame_tag)}"
                    f"<span style='color:{p['text_secondary'] if units else p['status_warning_fg']};'>{html.escape(unit_tag)}</span>"
                    + (f"<span style='color:{p['status_warning_fg']};'> · {html.escape(' · '.join(cautions))}</span>" if cautions else '') + '</p>'
                )
            fragments += [source_header,
                          f"<table width='100%' cellspacing='0' cellpadding='12' style='background-color:{p['chat_user_bg']}; border:1px solid {p['chat_user_border']}; margin-top:4px;'><tr><td style='color:{p['text_primary']};'>{question}</td></tr></table>",
                          f"<p style='color:{p['text_accent']}; margin-top:18px; margin-bottom:4px;'><b>{html.escape(human_text(turn.get('role') or '전문가'))}</b></p>"]
            proposals = [p for p in self.document.get('proposals', []) if isinstance(p, dict) and
                         p.get('request_id') == turn.get('id') and turn.get('id')]
            reply, malformed = markdown_body(turn.get('reply') or '', accepted_proposals=proposals, mode=mode)
            if reply:
                fragments.append(f"<table width='100%' cellspacing='0' cellpadding='12' style='background-color:{p['chat_assistant_bg']}; border:1px solid {p['border_subtle']};'><tr><td style='color:{p['text_primary']};'>{reply}</td></tr></table>")
            if turn.get('answer_review_ids') and not (
                    self._asset_verifying or self._asset_verify_failed or self._asset_issues):
                for review in self.document.get('review_requests', []):
                    if review.get('source_turn_id') == turn.get('id'):
                        text = expert_reviews.summary(review)
                        fragments.append(f"<p><b>{html.escape(text)}</b> · 도구·근거 추적에서 확인</p>")
            status = labels.get(turn.get('status'), '응답 상태를 확인할 수 없습니다.')
            if status:
                fragments.append(f"<p style='color:{p['status_warning_fg']}'>{status}</p>")
            if turn.get('error'):
                fragments.append(f"<p style='color:{p['status_error_fg']}'>{html.escape(user_error(turn['error']))}</p>")
            proposals = [p for p in self.document.get('proposals', []) if isinstance(p, dict) and
                         p.get('request_id') == turn.get('id') and turn.get('id')]
            if proposals:
                for proposal in proposals:
                    brief = proposal_brief(proposal)
                    if brief.startswith('제안 내용을 확인할 수 없습니다'):
                        fragments.append(f"<p style='color:{p['status_warning_fg']}'><b>제안</b><br>{html.escape(brief)}</p>")
                        continue
                    status_line, _, content = brief.partition('\n')
                    reason_line, _, target_line = content.rpartition('\n')
                    fragments.append(f"<table width='100%' bgcolor='{p['chat_proposal_bg']}' cellspacing='0' cellpadding='10' style='border:1px solid {p['chat_proposal_border']}; margin-top:10px;'><tr><td>"
                                     f"<b>변경 제안</b> · <span style='color:{p['status_warning_fg']}; font-weight:600;'>{html.escape(status_line)}</span><br>"
                                     f"<span style='color:{p['text_secondary']};'>{html.escape(target_line)}</span><br>{html.escape(reason_line).replace(chr(10), '<br>')}")
                    before = html.escape(human_text(proposal.get('before')))
                    if proposal.get('after') is not None:
                        after = html.escape(human_text(proposal.get('after')))
                        fragments.append(f"<table width='100%' cellspacing='6' cellpadding='8'><tr><td width='50%' bgcolor='{p['chat_before_bg']}'><b>변경 전 (Before)</b><pre>{before}</pre></td>"
                                         f"<td width='50%' bgcolor='{p['chat_after_bg']}'><b>변경 후 (After)</b><pre>{after}</pre></td></tr></table>")
                    else:
                        fragments.append(f"<table width='100%' cellspacing='4' cellpadding='8'><tr><td bgcolor='{p['chat_before_bg']}'><b>현재 확인 내용</b><pre>{before}</pre></td></tr></table>")
                    fragments.append('</td></tr></table>')
            if malformed:
                fragments.append(f'<p style="color:{p["status_warning_fg"]}">제안 형식을 읽지 못했습니다. 원문은 보존되어 있습니다. 대상과 내용을 다시 질문해 주세요.</p>')
        empty_prompt = (
            '첨부 자료 없이 연속체·유한요소 이론, 재료 모델, 접촉·수렴 원리를 질문해 보세요.'
            if scope == 'theory'
            else '입력이나 계산 결과를 첨부하고 질문을 적어 주세요.'
        )
        self.transcript.setHtml(''.join(fragments) or f'<h2 style="color:{p["text_primary"]}">어떤 점을 함께 살펴볼까요?</h2><p style="color:{p["text_secondary"]}">{empty_prompt}</p>')
        if anchor is not None:
            self.transcript.restore_anchor(self.transcript.find_mark(mark, anchor[0]), anchor[1], False)
        else:
            bar.setValue(bar.maximum() if follow else old_position)
        proposal_id = self.proposal_choice.currentData()
        self.proposal_choice.blockSignals(True)
        self.proposal_choice.clear()
        for index, item in enumerate(self.document.get('proposals', [])):
            if isinstance(item, dict) and isinstance(item.get('id'), str):
                self.proposal_choice.addItem(f"제안 {index + 1} · {source_name(item.get('target_file'))}", item['id'])
        self.proposal_choice.setCurrentIndex(max(0, self.proposal_choice.findData(proposal_id)))
        self.proposal_choice.blockSignals(False)
        self.preview_proposal()
        self.proposals_button.setText(f"제안 검토 ({len(self.document.get('proposals', []))})")
        title = self.document.get('title') or '새 대화'
        if title == '새 대화' and self.document.get('turns'):
            question_title = ' '.join(self.document['turns'][0].get('question', '').split())
            title = question_title if len(question_title) <= 36 else question_title[:36].rsplit(' ', 1)[0] + '…'
        self.heading.setText(human_text(title))
        self.setWindowTitle(human_text(title) + ' — 전문가 논의')
        self.refresh_provider()
        self._set_busy(bool(self._operation))

    def preview_proposal(self, *_):
        item = next((item for item in self.document.get('proposals', [])
                     if isinstance(item, dict) and item.get('id') == self.proposal_choice.currentData()), None)
        self.proposals.setPlainText(proposal_text(item) if item is not None else
                                   '아직 제안이 없습니다. 원본 변경과 계산은 전용 프로그램에서 별도로 실행합니다.')

    def check_selected_proposal(self):
        self.review_proposal('check')

    def reject_selected_proposal(self):
        self.review_proposal('reject')

    def review_proposal(self, decision):
        proposal_id = self.proposal_choice.currentData()
        if self._operation or not proposal_id:
            return
        reason = ''
        if decision == 'reject':
            reason, accepted = QInputDialog.getMultiLineText(self, '제안 거절', '다음 논의에 남길 이유')
            if not accepted:
                return
            if not reason.strip():
                self._notice('제안을 거절하는 이유를 입력하세요.')
                return
        if not self.save_document():
            return
        try:
            self.document = self.workbench.review_expert_proposal(
                self.path, proposal_id, expected_revision=self.document['revision'],
                decision=decision, reason=reason)
            self.render()
            self._notice('제안 검토를 저장했습니다. 원본 파일은 변경하지 않았습니다.')
        except Exception as error:
            self._error(error)

    def preview_evidence(self, *_):
        item = self.sources.currentItem()
        evidence = self.document.get('evidences', {}).get(item.data(Qt.UserRole), {}) if item else {}
        roles = {'input': '원본 입력', 'include': '추가 원본 입력', 'execution_input': '보존 실행 입력',
                 'frd': '결과', 'dat': '수치 출력', 'log': '계산 로그', 'raw': '선택 파일'}
        lines = [_evidence_name(evidence)] if evidence else ['첨부 자료를 선택하세요.']
        for file in evidence.get('files', []):
            if file.get('role') in roles:
                lines.append(f"{roles[file['role']]}: {source_name(file.get('source_path'))}")
        units = evidence.get('units') or {}
        unit_names = {'length': '길이', 'force': '힘', 'time': '시간', 'stress': '응력', 'temperature': '온도'}
        if evidence:
            lines += ['', '첨부할 때 보존한 사본을 읽습니다. 원본을 다시 읽어 바꾸지 않습니다.', '단위: ' + (', '.join(f"{label} {units.get(key, '미확인')}" for key, label in unit_names.items()) if units else '미확인'),
                      '단위 출처: 사용자 선언' if evidence.get('unit_source') == 'user' else '단위 출처: 미확인',
                      '사용자 선택 자료 · 동일 계산의 파일인지 미확인' if evidence.get('source_kind') == 'manual' else '보존된 계산 자료',
                      '선택한 보존 결과: ' + str(evidence['frame_index'] + 1) + '번째 프레임' if isinstance(evidence.get('frame_index'), int) else '판독한 결과 단계 없음']
        lines += self._cautions(evidence) if evidence else []
        self.attachment_preview.setPlainText('\n'.join(lines))

    def _cautions(self, evidence):
        related = [issue for issue in self._asset_issues if evidence.get('id') and evidence['id'] in issue]
        return evidence_cautions(evidence, related)

    def select_evidence(self):
        item = self.sources.currentItem()
        if not item or self._operation:
            return
        previous = self.document.get('selected_evidence_id')
        self.document['selected_evidence_id'] = item.data(Qt.UserRole)
        if not self.save_document():
            self.document['selected_evidence_id'] = previous
        self.render()

    def _sync_composer_layout(self):
        """Activate composer and parent layouts so label height/width settle immediately."""
        if getattr(self, '_closed', False) or not self.isVisible():
            return
        for widget in (
            getattr(self, 'basis', None),
            getattr(self, 'scope_combo', None),
            getattr(self, 'role', None),
            getattr(self, 'wait_label', None),
            getattr(self, 'composer_card', None),
            getattr(self, '_column', None),
            getattr(self, '_root', None),
        ):
            if widget is not None:
                widget.updateGeometry()
        for layout_obj in (getattr(self, '_composer_layout', None), getattr(self, '_column_layout', None)):
            if layout_obj is not None:
                layout_obj.activate()

    def _set_wait_text(self, text):
        self.wait_label.setText(text)
        self._sync_composer_layout()

    def _set_busy(self, busy):
        live = bool((self.document.get('pending_request') or {}).get('live'))
        verifying = getattr(self, '_asset_verifying', False)
        verify_failed = getattr(self, '_asset_verify_failed', False)
        scope = self._current_scope()
        has_evidence = bool(self.document.get('selected_evidence_id'))
        can_ask_without_evidence = scope == 'theory'
        invalid_role = not can_ask_without_evidence and self.role.currentData() == 'theory'
        provider_ok = getattr(self, '_provider_available', False)
        for action in self._edit_actions:
            action.setEnabled(not busy)
        for widget in (self.use_source, self.capture, self.import_button, self.scope_combo, self.role,
                       self.retrieval_profile_combo, self.settings, self.recheck):
            widget.setEnabled(not busy and not live)
        for widget in (self.check_proposal, self.reject_proposal):
            widget.setEnabled(not busy and not live and bool(self.proposal_choice.currentData()))
        self.question.setReadOnly(busy or live)
        self.ask_button.setEnabled(
            not busy and not live and (has_evidence or can_ask_without_evidence) and provider_ok
            and not invalid_role and (can_ask_without_evidence or not (verifying or verify_failed))
        )
        if busy or live:
            ask_tip = '진행 중인 작업이 끝난 뒤 다시 질문할 수 있습니다.'
        elif invalid_role:
            ask_tip = '계산 결과 분석에는 실행 근거를 읽는 역할을 선택하세요.'
        elif verifying and not can_ask_without_evidence:
            ask_tip = '첨부 자료와 제안의 무결성을 확인하는 중입니다.'
        elif verify_failed and not can_ask_without_evidence:
            ask_tip = '첨부 자료 무결성 확인에 실패했습니다. [다시 확인] 후 질문하세요.'
        elif not has_evidence and not can_ask_without_evidence:
            ask_tip = '첨부 자료를 선택한 뒤 질문할 수 있습니다.'
        elif not provider_ok:
            ask_tip = '연결 설정에서 전문가 공급자를 설정한 뒤 질문할 수 있습니다.'
        else:
            ask_tip = '질문 보내기 (Enter 또는 Ctrl+Enter)'
        self.ask_button.setToolTip(ask_tip)
        show_reverify = (
            not self.asset_warning.isHidden()
            and (verify_failed or bool(getattr(self, '_asset_issues', [])))
        )
        self.reverify_assets_button.setVisible(show_reverify)
        self.reverify_assets_button.setEnabled(not busy and not live and not verifying)
        if not self._operation:
            self.wait_label.setText(
                '무결성 확인 중…' if verifying
                else '무결성 확인 실패' if verify_failed
                else ''
            )
        self.stop.setEnabled(self._operation in ('ask', 'review') and not self._cancel.is_set())
        self._sync_composer_layout()

    def refresh_provider(self):
        try:
            status = self.workbench.expert_provider_status(self.document.get('provider_id'))
        except Exception:
            status = {'available': False}
        self._provider_available = status['available']
        self.provider.setText('공급자 설정 확인됨' if status['available'] else '공급자 설정이 필요합니다.')
        self.settings.setText('연결 설정' if status['available'] else '연결 설정 필요')
        self.provider.setToolTip('설정 확인이며 실제 호출 성공을 뜻하지 않습니다.')
        self._set_busy(bool(self._operation))

    def configure_provider(self):
        if not self._ensure_document():
            return
        configuration = self.workbench.expert_provider_configuration()
        presets = experts.list_provider_presets()
        preset_map = {item['id']: item for item in presets}
        default_endpoints = {item['default_endpoint'] for item in presets if item['default_endpoint']}
        default_models = {item['default_model'] for item in presets if item['default_model']}

        dialog = QDialog(self)
        dialog.setWindowTitle('전문가 공급자 설정')
        dialog.resize(520, 320)
        form = QFormLayout(dialog)
        choice = QComboBox()
        choice.setObjectName('provider_choice')
        for preset in presets:
            choice.addItem(preset['name'], preset['id'])
        current_id = self.document.get('provider_id') or configuration['provider_id'] or 'none'
        choice.setCurrentIndex(max(0, choice.findData(current_id)))
        form.addRow('공급자', choice)
        fields = {}
        for key, label, obj_name in [
            ('endpoint', '엔드포인트', 'provider_endpoint_edit'),
            ('model', '모델', 'provider_model_edit'),
            ('api_key', 'API 키', 'provider_api_key_edit'),
        ]:
            field = QLineEdit(configuration[key])
            field.setObjectName(obj_name)
            if key == 'api_key':
                field.setEchoMode(QLineEdit.Password)
                field.setPlaceholderText('실행 중 메모리에만 보관 (discussion.json에 저장 안 함)')
            form.addRow(label, field)
            fields[key] = field

        probe_row = QHBoxLayout()
        probe_button = QPushButton('도구 호출 연결 시험')
        probe_button.setObjectName('probe_provider_tools_button')
        probe_label = QLabel('도구 연결 시험: 미실행 (설정 저장만으로 지원 확인이 되지 않습니다)')
        probe_label.setObjectName('probe_status_label')
        probe_label.setWordWrap(True)
        probe_row.addWidget(probe_button)
        probe_row.addWidget(probe_label, 1)
        form.addRow('도구 지원', probe_row)

        def _sync_preset_fields(_idx=None):
            pid = choice.currentData() or 'none'
            preset = preset_map.get(pid, {})
            is_manual_fields = pid not in ('none', 'openscience')
            for edit in fields.values():
                edit.setEnabled(is_manual_fields)
            ep_cur = fields['endpoint'].text().strip()
            md_cur = fields['model'].text().strip()
            if is_manual_fields:
                if not ep_cur or ep_cur in default_endpoints:
                    fields['endpoint'].setText(preset.get('default_endpoint', ''))
                if not md_cur or md_cur in default_models:
                    fields['model'].setText(preset.get('default_model', ''))
                env_name = preset.get('env_key', '')
                if pid == 'local_llm':
                    fields['api_key'].setPlaceholderText('로컬 LLM(Ollama 등)은 비워 둘 수 있습니다')
                elif env_name:
                    fields['api_key'].setPlaceholderText(f'비워 두면 환경변수({env_name})를 사용합니다 (디스크 미저장)')
            probe_button.setEnabled(pid not in ('none',))

        def _run_probe():
            pid = choice.currentData() or 'none'
            snapshot = {k: os.environ.get(k) for k in (
                'CAELAB_EXPERT_PROVIDER', 'CAELAB_EXPERT_ENDPOINT',
                'CAELAB_EXPERT_MODEL', 'CAELAB_EXPERT_API_KEY',
            )}
            try:
                experts.configure_provider_runtime(
                    provider_id=pid,
                    endpoint=fields['endpoint'].text().strip(),
                    model=fields['model'].text().strip(),
                    api_key=fields['api_key'].text().strip(),
                )
                temp_provider = experts.get_provider(pid)
                caps = provider_steps.probe_provider_tools(temp_provider)
            finally:
                for env_k, prev in snapshot.items():
                    if prev is None:
                        os.environ.pop(env_k, None)
                    else:
                        os.environ[env_k] = prev
            badge = '실공급자 검증(live-provider-verified)' if caps.probe_status == 'passed' else f'계약 검증({caps.verification_level})'
            probe_label.setText(f'{badge} · 상태: {caps.probe_status} · {caps.probe_reason or ""}')

        choice.currentIndexChanged.connect(_sync_preset_fields)
        probe_button.clicked.connect(_run_probe)
        _sync_preset_fields()

        hint = QLabel(
            '주소·모델·API 키는 이 프로그램 실행 동안만 환경변수로 유지하며 discussion.json에 저장하지 않습니다.\n'
            '공급자 선택(provider_id)만 대화에 기록합니다. 설정 저장만으로 모델 호출이나 도구 시험을 실행하지 않습니다.'
        )
        hint.setWordWrap(True)
        form.addRow(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        chosen_pid = choice.currentData() or 'none'
        cfg_values = {key: field.text().strip() for key, field in fields.items()}
        experts.configure_provider_runtime(provider_id=chosen_pid, **cfg_values)
        self.workbench.configure_expert_provider(**cfg_values)
        os.environ['CAELAB_EXPERT_PROVIDER'] = chosen_pid
        self.document['provider_id'] = chosen_pid
        self.save_document()
        self.refresh_provider()

    def show_trace_drawer(self):
        if not self._ensure_document():
            return
        document = copy.deepcopy(self.document)
        path, root = self.path, self.assets
        turns = document.get('turns') or []
        dialog = QDialog(self)
        dialog.setObjectName('expert_trace_dialog')
        dialog.setWindowTitle('도구·근거 추적 및 검증 수준')
        dialog.resize(720, 520)
        layout = QVBoxLayout(dialog)

        selector_row = QHBoxLayout()
        selector_row.addWidget(QLabel('확인할 질문'))
        turn_combo = QComboBox()
        turn_combo.setObjectName('trace_turn_combo')
        if not turns:
            turn_combo.addItem('기록된 질문이 없습니다', None)
        else:
            for idx, turn in enumerate(turns, 1):
                q_preview = ' '.join(str(turn.get('question', '')).split())[:55]
                model = turn.get('provider_model') or turn.get('provider_name') or ''
                stamp = _run_time_text(turn.get('created_at'))
                turn_combo.addItem(f"#{idx} [{turn.get('status', '')}] {stamp} {model} · {q_preview}", turn)
            turn_combo.setCurrentIndex(len(turns) - 1)
        selector_row.addWidget(turn_combo, 1)
        layout.addLayout(selector_row)

        summary_label = QLabel()
        summary_label.setObjectName('trace_verification_badge')
        summary_label.setWordWrap(True)
        layout.addWidget(summary_label)

        detail_view = QPlainTextEdit()
        detail_view.setObjectName('trace_detail_view')
        detail_view.setReadOnly(True)
        layout.addWidget(detail_view, 1)

        from .expert_dat import DatComparison
        from .expert_displacement import DisplacementLookup

        lookup = DisplacementLookup(dialog)
        layout.addWidget(lookup)
        pending_node = None
        comparison = DatComparison(dialog)
        layout.addWidget(comparison)
        pending_selection = None

        review_button = QPushButton('이 답변 검토 요청')
        review_button.setObjectName('request_answer_review')
        review_button.setToolTip('현재 공급자에 질문과 원답변, 당시 전달된 문헌만 한 번 더 보냅니다.')
        review_button.setVisible(False)
        respond = QPushButton('이견에 답하기')
        respond.setObjectName('respond_to_review')
        decide = QPushButton('이견 처리')
        decide.setObjectName('record_review_decision')
        actions = QHBoxLayout()
        for button in (review_button, respond, decide):
            actions.addWidget(button)
        layout.addLayout(actions)

        # One reader per drawer. Collapse rapid changes to the latest selection.
        results = queue.SimpleQueue()
        timer = QTimer(dialog)
        generation = 0
        running = False

        def _current():
            return (self.path == path and self.document.get('id') == document.get('id')
                    and self.document.get('revision') == document.get('revision')
                    and self.document.get('turns') == document.get('turns'))

        def _read(token, turn, node_query):
            try:
                trace = {}
                if turn.get('tool_trace_ref') or turn.get('provided_materials'):
                    trace = discussions.verified_turn_trace(document, turn, root)
                if node_query and trace.get('numeric_delivery'):
                    from caelab.assist.numeric_citations import lookup_displacement

                    evidence = document['evidences'][turn['evidence_id']]
                    try:
                        trace['direct_displacement'] = lookup_displacement(root, evidence, *node_query)
                    except (OSError, ValueError):
                        trace['direct_displacement'] = None
                if trace.get('dat_totals'):
                    from caelab.native.result_adapters import verified_dat_rows
                    from caelab.result_readers import ResultError

                    # Answer-time delivery and today's archived file are two
                    # different checks. Neither is the model's own citation.
                    evidence = document['evidences'][turn['evidence_id']]
                    try:
                        trace['dat_rows'] = verified_dat_rows(evidence, root, trace['dat_totals'])
                    except ResultError:
                        trace['dat_rows'] = None
                lines = []
                if turn.get('question_scope') == 'theory' and turn.get('status') == 'completed':
                    lines = expert_reviews.details(document, root, turn, trace)
                results.put((token, turn, trace, lines, None))
            except Exception as exc:
                from caelab.assist.numeric_delivery import NumericSourceError

                if isinstance(exc, NumericSourceError):
                    label = ('수치 근거 파일 누락' if exc.availability == 'source_unavailable'
                             else '수치 근거 불일치')
                else:
                    label = '무결성 확인 실패'
                # Do not retain the worker traceback and its dialog closures.
                results.put((token, turn, {}, [], (label, str(exc))))

        def _load():
            nonlocal running
            index = turn_combo.currentIndex()
            if 0 <= index < len(turns) and not running:
                running = True
                threading.Thread(target=_read, args=(generation, turns[index], pending_node), daemon=True).start()
                timer.start(15)

        def _poll_trace():
            nonlocal running
            try:
                token, turn, trace, lines, error = results.get_nowait()
            except queue.Empty:
                return
            timer.stop()
            running = False
            if token != generation:
                _load()
                return
            if not _current():
                error = ('무결성 확인 실패', '대화가 변경되었습니다. 추적 창을 다시 열어 주세요.')
            if error is not None:
                lookup.reset()
                comparison.reset()
                summary_label.setText(error[0])
                detail_view.setPlainText(error[1])
            else:
                _display(turn, trace, lines)
            dialog.setProperty('trace_loading', False)

        timer.timeout.connect(_poll_trace)

        def _compare():
            nonlocal pending_selection
            if running or not comparison.button.isEnabled():
                return
            pending_selection = comparison.selection()
            lookup.reset()
            comparison.setEnabled(False)
            comparison.output.setText('첨부한 DAT 원문을 다시 확인하는 중입니다…')
            dialog.setProperty('trace_loading', True)
            _load()

        comparison.requested.connect(_compare)

        def _lookup():
            nonlocal pending_node
            if running or not lookup.button.isEnabled():
                return
            pending_node = lookup.start()
            comparison.setEnabled(False)
            dialog.setProperty('trace_loading', True)
            _load()

        lookup.requested.connect(_lookup)

        def _render_turn(_idx=None):
            nonlocal generation, pending_selection, pending_node
            generation += 1
            pending_selection = None
            pending_node = None
            lookup.reset()
            comparison.reset()
            detail_view.clear()
            for button in (review_button, respond, decide):
                button.setVisible(False)
            index = turn_combo.currentIndex()
            turn = turns[index] if 0 <= index < len(turns) else None
            if not isinstance(turn, dict):
                summary_label.setText('대화 기록이 아직 없습니다.')
                detail_view.setPlainText('')
                return
            caps = turn.get('provider_capabilities') or {}
            limits = turn.get('capability_limits') or {}
            budget = turn.get('budget_used') or {}
            ver_level = caps.get('verification_level') or limits.get('verification_level') or 'contract-verified'
            probe_status = caps.get('probe_status', 'not_run')
            transport = caps.get('transport_mode') or limits.get('transport_mode') or 'prompt_only'
            assessment = (f" (문헌 관련성 판정 {budget['assessment_calls']}회 포함)"
                          if 'assessment_calls' in budget else '')
            badge_text = (
                '검증 수준: 실공급자 검증 완료 (live-provider-verified)'
                if ver_level == 'live-provider-verified' and probe_status == 'passed'
                else '검증 수준: 계약 검증 (contract-verified · 실공급자 도구 시험 미통과 또는 프롬프트 전용)'
            )
            summary_label.setText(
                f"{badge_text}\n"
                f"공급자: {turn.get('provider_id')} · 모델: {turn.get('provider_model') or '-'} · "
                f"전송 방식: {transport} · 도구 시험: {probe_status}\n"
                f"공급자 요청 {budget.get('rounds', 0)}회 / 4회{assessment}, "
                f"도구 호출 {budget.get('tool_calls', 0)}회 / 6회, "
                f"총 {budget.get('total_seconds', 0.0):.2f}초 / 85초"
            )
            dialog.setProperty('trace_loading', True)
            detail_view.setPlainText('보존된 근거를 확인하는 중입니다…')
            _load()

        def _display(turn, trace, lines):
            nonlocal pending_node
            if trace.get('numeric_delivery'):
                lookup.setEnabled(True)
                lookup.show()
                if pending_node:
                    lookup.finish(trace.get('direct_displacement'))
            pending_node = None
            if turn.get('question_scope') == 'theory' and turn.get('status') == 'completed':
                idle = not self._operation and not (self.document.get('pending_request') or {}).get('live')
                respond.setVisible(bool(list(expert_reviews.review_choices(self.document, turn))))
                respond.setEnabled(bool(idle and self._provider_available))
                decide.setVisible(bool(turn.get('responds_to_review_ids')))
                decide.setEnabled(bool(idle))
                review_button.setText('이 답변 재검토 요청' if turn.get('responds_to_review_ids') else '이 답변 검토 요청')
                review_button.setVisible(True)
                review_button.setEnabled(bool(self._provider_available and not self._operation
                                              and not (self.document.get('pending_request') or {}).get('live')))
                if not self._provider_available:
                    review_button.setToolTip('연결 설정에서 검토 공급자를 선택하세요.')
            cites = turn.get('citations') or {}
            lines.append('[인용 검증]')
            lines.append(f"  제공된 ID: {cites.get('shown_ids', [])}")
            lines.append(f"  검증됨: {cites.get('verified', [])}")
            lines.append(f"  미검증: {cites.get('unverified', [])}")
            lines.append('')
            totals = trace.get('dat_totals')
            numeric = trace.get('numeric_citations') or {}
            reply = (turn.get('reply') or '') if trace.get('numeric_delivery') else ''
            marker_ids = set(re.findall(r'\[수치:\s*(N-[0-9a-f]{16})\]', reply))
            plain_ids = set(re.findall(r'(?<![A-Za-z0-9_-])N-[0-9a-f]{16}(?![A-Za-z0-9_-])', reply))
            if totals or trace.get('numeric_delivery'):
                # Free text may itself contain a pasted data table. Identify every
                # quoted line so it cannot impersonate the host's recorded rows.
                for heading, text in (('[질문]', turn['question']), ('[답변]', turn.get('reply') or '—')):
                    lines.append(heading)
                    lines.extend('│ ' + line for line in text.splitlines())
                    lines.append('')
                attached = self.document['evidences'][turn['evidence_id']]
                label = ' '.join(_evidence_name(attached).splitlines())
                lines.extend((f"[첨부 자료] {label}", f"  실행 {attached.get('run_id') or '—'}", ''))
            if numeric or marker_ids:
                lines.append('[선택 절점 변위 · 최종 답변 요청에 전달한 수치]')
                for alias, item in numeric.items():
                    record = item['record']
                    source = record['source']
                    ref = source['source_result_ref']
                    if alias in marker_ids:
                        status = '답변에 표기됨'
                    elif alias in plain_ids:
                        status = '답변에 ID만 있음'
                    else:
                        status = '답변에 표기되지 않음'
                    lines.append(f"  [수치: {alias}] · {status}")
                    lines.append(f"    │ {item['display']}")
                    lines.append(f"    원본 프레임 {ref['frame_id']} · 수치 결과 JSON {source['locator']['json_pointer']}")
                    lines.append(f"    인용 ID {record['citation_id']}")
                for alias in sorted(marker_ids.difference(numeric)):
                    lines.append(f"  [수치: {alias}] · 최종 요청에서 확인되지 않은 표기")
                lines.extend(('  답변에 같은 표기가 있어도 해석이나 결론의 타당성은 별도로 확인해야 합니다.', ''))
            if totals:
                frame = totals['frame']
                coordinates = ' · '.join(f'{label} {frame[key]}' for key, label in (
                    ('step', '단계'), ('increment', '증분'), ('value', '값')) if frame.get(key) is not None)
                counts = totals['counts']
                rounds = sorted({record['round'] for record in trace['dat_delivery']['deliveries']})
                lines.extend((f"[DAT 최종 프레임 · {coordinates}]",
                              f"  {totals['source']} · 공급자 요청 {', '.join(map(str, rounds))}회차",
                              f"  절점력 합계 원값 · {totals['units']['symbol']} · 집합 {counts['returned']}/{counts['total']}"))
                rows = trace.get('dat_rows')
                comparison.populate(rows, totals['units']['symbol'], pending_selection)
                if rows:
                    lines.append("  첨부한 DAT 원문과 대조했습니다. 아래 행 번호는 파일 첫 줄부터 셉니다.")
                else:
                    lines.append("  첨부한 DAT 원문을 확인할 수 없습니다. 당시 전달한 값만 표시합니다.")
                for name, vector in totals['sets'].items():
                    components = '  '.join(f"{axis.upper()}={vector[axis]}" for axis in 'xyz')
                    lines.append(f"  {name}  {components}")
                    if rows:
                        row = rows[name]
                        tokens = '  '.join(row['tokens'][axis] for axis in 'xyz')
                        lines.append(f"    집합명 {row['header_line']}행 · 값 {row['value_line']}행 (X, Y, Z)")
                        lines.append(f"    │ {tokens}")
                lines.append(f"  SHA-256 {totals['dat_sha256']}")
                lines.append("  집합 사이에 같은 절점이 있을 수 있습니다. 합산 전 집합 구성과 구속 조건을 확인하세요.")
                lines.append('')
            lines.append('[검색 판정 (RetrievalDecisionV1)]')
            for dec in turn.get('retrieval_decisions') or []:
                lines.append(
                    f"  - 프로필: {dec.get('assessment_profile_id')} | 상태: {dec.get('status')} | "
                    f"미충족: {dec.get('missing_evidence', [])} | 한계: {dec.get('limitations', [])}"
                )
            lines.append('')
            def append_chunk(chunk, *, measured=False):
                source = [chunk['citation_id'], chunk.get('topic'), chunk.get('edition')]
                for field, unit in (('page', '쪽'), ('line', '행'), ('char', '자')):
                    start, end = chunk.get(field + '_start'), chunk.get(field + '_end')
                    if start is not None:
                        source.append(f'{start}–{end}{unit}' if end is not None and end != start else f'{start}{unit}')
                if measured:
                    source.append(f"SHA-256 {chunk['text_sha256']}")
                    citation = trace.get('literature_citations', {}).get(chunk['citation_id'], {})
                    if citation.get('status') == 'verified':
                        source.append('보존 원문 확인')
                    elif citation.get('status') == 'unreviewed':
                        source.append('원문 검토 전')
                    else:
                        source.append('전달 구간만 확인')
                    if citation.get('url'):
                        source.append(citation['url'])
                lines.append(' · '.join(' '.join(str(value).splitlines()) for value in source if value))
                lines.extend('│ ' + line for line in chunk['text'].splitlines())
                lines.append('')

            if 'literature_delivery' in trace:
                sent = {chunk['citation_id']: chunk for chunk in trace['chunks']}
                for chunk in trace['collected_literature']:
                    excerpt = sent.get(chunk['citation_id'])
                    if excerpt != chunk:
                        lines.append('[검색 원문]')
                        append_chunk(chunk, measured=True)
                    if excerpt:
                        lines.append('[답변 요청에 제공된 문헌]')
                        append_chunk(excerpt, measured=True)
            else:
                for chunk in trace.get('chunks', ()):
                    append_chunk(chunk)
            lines.append('[추적 이벤트 체인 (trace.json)]')
            for ev in trace.get('events', ()):
                lines.append(
                    f"  seq={ev.get('seq')} stage={ev.get('stage')} status={ev.get('status')} "
                    + (f"call={ev.get('call')} err={ev.get('error')}" if 'call' in ev else '')
                )
            if not trace.get('events'):
                lines.append('  기록된 추적 참조가 없습니다.')
            detail_view.setPlainText('\n'.join(lines))

        def _request():
            if not _current() or dialog.property('trace_loading'):
                dialog.reject()
                return
            turn = turns[turn_combo.currentIndex()]
            targets = ()
            if turn.get('responds_to_review_ids'):
                from caelab.assist import review_events

                target = _choose('재검토할 이견', expert_reviews.decision_choices(self.document, turn))
                if not target:
                    return
                targets = tuple(link for link in review_events.links_for_turn(self.document, turn)
                                if (link.review_id, link.item_id) == target)
            dialog.accept()
            self.request_answer_review(turn['id'], targets)

        def _choose(title, choices):
            rows = {f"{i}. {label}": value for i, (label, value) in enumerate(choices, 1)}
            if not rows:
                return None
            label, ok = QInputDialog.getItem(dialog, title, '검토 항목', list(rows), 0, False)
            return rows[label] if ok else None

        def _respond():
            if not _current() or dialog.property('trace_loading'):
                dialog.reject()
                return
            turn = turns[turn_combo.currentIndex()]
            rid = _choose('이견에 답하기', expert_reviews.review_choices(self.document, turn))
            if not rid:
                return
            text, ok = QInputDialog.getMultiLineText(
                dialog, '이견에 답하기', '보낼 내용을 확인하세요. 새 이론 질문으로 전송합니다.',
                expert_reviews.response_text(self.document, rid))
            if ok and text.strip():
                dialog.accept()
                self.respond_to_review(rid, text.strip())

        def _decide():
            if not _current() or dialog.property('trace_loading'):
                dialog.reject()
                return
            turn = turns[turn_combo.currentIndex()]
            selected = _choose('이견 처리', expert_reviews.decision_choices(self.document, turn))
            if not selected:
                return
            decision = _choose('처리 결과', [('미해결 유지', 'keep'), ('해결', 'resolve'), ('철회', 'withdraw')])
            if not decision:
                return
            reason, ok = QInputDialog.getMultiLineText(dialog, '이견 처리', '판단 근거')
            if ok and reason.strip():
                dialog.accept()
                self.record_review_decision(turn['id'], *selected, decision, reason.strip())

        respond.clicked.connect(_respond)
        decide.clicked.connect(_decide)
        review_button.clicked.connect(_request)
        turn_combo.currentIndexChanged.connect(_render_turn)
        _render_turn()

        close_box = QDialogButtonBox(QDialogButtonBox.Close)
        close_box.rejected.connect(dialog.reject)
        close_box.accepted.connect(dialog.accept)
        layout.addWidget(close_box)
        try:
            dialog.exec()
        finally:
            # The caller may close and release the owning window as soon as
            # exec returns. Finish this dialog's teardown while its owner lives.
            timer.stop()
            dialog.deleteLater()
            QCoreApplication.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)

    def respond_to_review(self, review_id, text):
        if self._operation or not self.path or not self._provider_available or not self.save_document():
            return
        path, revision = self.path, self.document['revision']
        provider = self.document.get('provider_id')
        event, ask = self._cancel, self.workbench.ask_expert_discussion
        def check_cancelled():
            if event.is_set():
                raise RuntimeError('사용자가 응답 대기를 중단했습니다.')
        self._pending_message = dict(question=text, role='이론·문헌 자문', evidence_id=None,
                                     question_scope='theory', status='pending')
        self._start('ask', lambda: ask(path, text, template_id='theory', question_scope='theory',
                                       provider_id=provider, responds_to_review_ids=(review_id,),
                                       check_cancelled=check_cancelled, expected_revision=revision))

    def record_review_decision(self, turn_id, review_id, item_id, decision, reason):
        if self._operation or not self.path or not self.save_document():
            return
        path, revision = self.path, self.document['revision']
        record = self.workbench.record_expert_review_decision
        self._start('decision', lambda: record(
            path, review_id, item_id, responding_turn_id=turn_id, decision=decision,
            reason=reason, expected_revision=revision))

    def request_answer_review(self, turn_id, targets=()):
        if self._operation or not self.path or not self._provider_available or not self.save_document():
            return
        path, revision = self.path, self.document['revision']
        provider = self.document.get('provider_id')
        cancelled = self._cancel.is_set
        review = self.workbench.review_expert_answer
        self._start('review', lambda: review(path, turn_id, expected_revision=revision,
                                             provider_id=provider, check_cancelled=cancelled,
                                             reassessment_of=targets))

    def edit_context(self):
        if not self._ensure_document():
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('제약과 후보별 실패 기록')
        dialog.resize(620, 460)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel('한 줄에 한 항목을 적습니다. 저장된 이전 기록은 새 근거를 붙여도 유지됩니다.'))
        constraints = QPlainTextEdit('\n'.join(str(x) for x in self.document.get('constraints', [])))
        layout.addWidget(QLabel('사용자 제약'))
        layout.addWidget(constraints)
        failures = QPlainTextEdit()
        failures.setPlaceholderText('이번에 추가할 후보별 실패 이유')
        layout.addWidget(QLabel('실패 이유 추가'))
        layout.addWidget(failures)
        history = QPlainTextEdit('\n'.join(
            user_error(item.get('reason', '')) if isinstance(item, dict) and 'request_id' in item
            else str(item.get('reason', item)) if isinstance(item, dict) else str(item)
            for item in self.document.get('failures', [])))
        history.setReadOnly(True)
        history.setMaximumHeight(90)
        layout.addWidget(QLabel('이전 실패 기록'))
        layout.addWidget(history)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.Accepted:
            previous = copy.deepcopy(self.document)
            self.document['constraints'] = [line for line in constraints.toPlainText().splitlines() if line.strip()]
            self.document['failures'].extend(line for line in failures.toPlainText().splitlines() if line.strip())
            if not self.save_document():
                self.document = previous

    def _allow_attachment(self):
        if self._current_scope() == 'case_analysis':
            return True
        self._notice('질문에 실행 근거를 첨부하려면 질문 범위를 계산 결과 분석으로 바꾸세요.')
        return False

    def import_files(self):
        if not self._allow_attachment():
            return
        names, _ = QFileDialog.getOpenFileNames(self, '입력, 결과, 로그 선택', '',
                                               '해석 자료 (*.inp *.frd *.dat *.log *.txt);;모든 파일 (*)')
        if not names:
            return
        files = {}
        for name in names:
            role = {'.inp': 'input', '.frd': 'frd', '.dat': 'dat', '.log': 'log', '.txt': 'log'}.get(Path(name).suffix.lower(), 'raw')
            if role in files:
                self._notice('같은 종류의 파일은 한 번에 하나씩 불러오세요. 서로 다른 실행은 별도 근거로 보존합니다.')
                return
            files[role] = Path(name)
        dialog = QDialog(self)
        dialog.setWindowTitle('자료의 솔버와 단위')
        form = QFormLayout(dialog)
        solver = QComboBox()
        for label, value in [('CalculiX', 'calculix'), ('Code_Aster', 'code_aster'),
                             ('LS-DYNA', 'lsdyna'), ('OpenRadioss', 'radioss'), ('미확인', 'unknown')]:
            solver.addItem(label, value)
        form.addRow('솔버', solver)
        unit_fields = {}
        for key, label in [('length', '길이'), ('force', '힘'), ('time', '시간'), ('stress', '응력')]:
            field = QLineEdit()
            field.setPlaceholderText('모르면 비워 두세요')
            form.addRow(label, field)
            unit_fields[key] = field
        hint = QLabel('사용자가 선택한 파일 묶음입니다. 동일 실행의 파일인지 자동 판정하지 않습니다.')
        hint.setWordWrap(True)
        form.addRow(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() == QDialog.Accepted:
            if not self._ensure_document() or not self.save_document():
                return
            solver_id = solver.currentData()
            units = {key: field.text().strip() for key, field in unit_fields.items() if field.text().strip()}
            assets = self.assets
            workbench = self.workbench
            self._start('attach', lambda: workbench.import_expert_files(
                assets, files=files, solver_id=solver_id, units=units))

    def capture_run(self, _checked=False):
        if not self._allow_attachment():
            return
        try:
            project = self.workbench.open_native_project(self.project_path)
            current_run = self.workbench.expert_evidence_run(project, self.node_id)
            pinned_run = None
            if self.run_id:
                try:
                    pinned_run = self.workbench.expert_evidence_run(project, self.node_id, self.run_id)
                except ValueError:
                    pass  # Show the missing pinned choice; never substitute a new run silently.
            dialog = QDialog(self)
            dialog.setWindowTitle('가져올 실행과 결과 프레임')
            layout = QFormLayout(dialog)
            runs, frames = QComboBox(), QComboBox()
            runs.setObjectName('capture_run_choice')
            frames.setObjectName('capture_frame_choice')
            if self.run_id:
                runs.addItem(
                    '전달받은 계산 · '
                    + (source_name(pinned_run.input_path) + ' · ' + _run_time_text(pinned_run.created_at)
                       if pinned_run else '기록 없음'),
                    pinned_run,
                )
            if current_run and (pinned_run is None or current_run.id != pinned_run.id):
                runs.addItem(
                    '현재 선택 · ' + source_name(current_run.input_path) + ' · ' + _run_time_text(current_run.created_at),
                    current_run,
                )
            if not runs.count():
                self._notice('연결된 선택 실행이 없습니다. 해석 창에서 실행을 선택하거나 자료를 직접 불러오세요.')
                return
            layout.addRow('실행', runs)
            layout.addRow('프레임', frames)
            capture_hint = QLabel(
                "요청한 프레임이 계산 결과에 없습니다. 다른 프레임을 선택하거나 "
                "'판독한 결과 프레임 없음 — 입력과 로그 가져오기'를 선택하세요."
            )
            capture_hint.setObjectName('capture_missing_hint')
            capture_hint.setWordWrap(True)
            capture_hint.setStyleSheet(status_badge_style('warning', getattr(self, '_theme_mode', None)))
            capture_hint.hide()
            layout.addRow(capture_hint)
            buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            buttons.button(QDialogButtonBox.Ok).setText('가져오기')
            buttons.button(QDialogButtonBox.Cancel).setText('취소')
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout.addRow(buttons)

            def update_ok_button():
                cur_run = runs.currentData()
                cur_frame_data = frames.currentData()
                is_missing_frame = (
                    isinstance(cur_frame_data, tuple)
                    and len(cur_frame_data) > 0
                    and cur_frame_data[0] == '__missing_frame__'
                )
                capture_hint.setVisible(is_missing_frame)
                buttons.button(QDialogButtonBox.Ok).setEnabled(
                    cur_run is not None and not is_missing_frame
                )

            def update_frames():
                run = runs.currentData()
                frames.blockSignals(True)
                frames.clear()
                for pos, frame in enumerate((run.result or {}).get('frames', []) if run else []):
                    idx_val = frame.get('index')
                    frame_num = (
                        (idx_val + 1)
                        if isinstance(idx_val, int) and not isinstance(idx_val, bool)
                        else pos + 1
                    )
                    frames.addItem(
                        f"프레임 {frame_num} · 단계 {frame.get('step')} / 증분 {frame.get('increment')} / 값 {frame.get('value')}",
                        idx_val,
                    )
                is_pinned = (
                    run is not None
                    and pinned_run is not None
                    and getattr(run, 'id', None) == getattr(pinned_run, 'id', None)
                )
                if not frames.count():
                    if is_pinned and self.requested_frame_index is not None:
                        frames.addItem(
                            f'전달받은 프레임 {self.requested_frame_index + 1} · 기록 없음',
                            ('__missing_frame__', self.requested_frame_index),
                        )
                        frames.addItem('판독한 결과 프레임 없음 — 입력과 로그 가져오기', None)
                        frames.setCurrentIndex(0)
                        self.frame_context_state = 'missing'
                    else:
                        frames.addItem('판독한 결과 프레임 없음 — 입력과 로그 가져오기', None)
                elif run:
                    if is_pinned and self.requested_frame_index is not None:
                        idx = frames.findData(self.requested_frame_index)
                        if idx >= 0:
                            frames.setCurrentIndex(idx)
                            self.frame_context_state = 'matched'
                        else:
                            frames.insertItem(
                                0,
                                f'전달받은 프레임 {self.requested_frame_index + 1} · 기록 없음',
                                ('__missing_frame__', self.requested_frame_index),
                            )
                            frames.setCurrentIndex(0)
                            self.frame_context_state = 'missing'
                    else:
                        frames.setCurrentIndex(
                            max(0, frames.findData((run.result or {}).get('summary', {}).get('frame_index')))
                        )
                frames.blockSignals(False)
                update_ok_button()

            runs.currentIndexChanged.connect(update_frames)
            runs.currentIndexChanged.connect(update_ok_button)
            frames.currentIndexChanged.connect(update_ok_button)
            update_frames()
            if dialog.exec() != QDialog.Accepted:
                return
            run, frame_index = runs.currentData(), frames.currentData()
            if run is None or isinstance(frame_index, tuple):
                return
            if not self._ensure_document() or not self.save_document():
                return
            assets = self.assets
            workbench = self.workbench
            self._start('attach', lambda: workbench.capture_expert_run(run, assets, frame_index=frame_index))
        except Exception as error:
            self._error(error)

    def ask(self):
        scope = self._current_scope()
        if scope == 'theory':
            self._remove_native_analysis_framing()
        question = self.question.toPlainText().strip()
        if not question or not self.ask_button.isEnabled():
            return
        if self.path is None and not self._ensure_document():
            return
        if not self.save_document():
            return
        path, revision = self.path, self.document['revision']
        evidence_id = None if scope == 'theory' else self.document.get('selected_evidence_id')
        role, provider = self.role.currentData(), self.document.get('provider_id')
        workbench = self.workbench
        cancel_event = self._cancel
        def cancelled():
            if cancel_event.is_set():
                raise RuntimeError('사용자가 응답 대기를 중단했습니다.')
        stage_token, stage_mailbox = object(), self._stage_mailbox
        def report_stage(stage):
            stage_mailbox.put((stage_token, stage))
        self._pending_message = dict(
            question=question,
            role=self.role.currentText(),
            evidence_id=evidence_id,
            question_scope=scope,
            status='pending',
        )
        ask_kwargs = dict(
            evidence_id=evidence_id,
            template_id=role,
            provider_id=provider,
            expected_revision=revision,
            check_cancelled=cancelled,
            on_stage=report_stage,
        )
        try:
            sig = inspect.signature(workbench.ask_expert_discussion)
            supports_var_kw = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values())
            if 'question_scope' in sig.parameters or supports_var_kw:
                ask_kwargs['question_scope'] = scope
            if 'retrieval_assessment_profile_ref' in sig.parameters or supports_var_kw:
                profile_ref = self._current_retrieval_profile_ref()
                if profile_ref is not None:
                    ask_kwargs['retrieval_assessment_profile_ref'] = profile_ref
        except (TypeError, ValueError):
            if scope == 'theory':
                ask_kwargs['question_scope'] = scope
        self._start('ask', lambda: workbench.ask_expert_discussion(path, question, **ask_kwargs),
                    stage_token=stage_token)

    def _start(self, operation, function, *, stage_token=None):
        if self._operation:
            return
        self._operation = operation
        op_token = object()
        self._op_token = op_token
        target_path = Path(self.path).resolve() if self.path else None
        self._stage_token = stage_token
        self._cancel.clear()
        self._set_busy(True)
        self._set_wait_text({'ask': '자료 준비 중…', 'review': '답변과 문헌을 검토하는 중…',
                             'decision': '검토 기록을 확인하고 판단 근거를 저장하는 중…'}.get(
            operation, '첨부 자료를 보존하는 중'))
        self.render()
        if operation == 'ask':
            self.transcript.restored_anchor = None
            self.transcript.follow_tail = True
            self.transcript.verticalScrollBar().setValue(self.transcript.verticalScrollBar().maximum())
        mailbox = self._mailbox
        def work():
            try:
                mailbox.put((op_token, target_path, True, function()))
            except Exception as error:
                mailbox.put((op_token, target_path, False, error))
        threading.Thread(target=work, daemon=True).start()

    def cancel_request(self):
        self._cancel.set()
        self.stop.setEnabled(False)
        self._set_wait_text('중단 요청 중…')
        if self._pending_message:
            self._pending_message['status'] = 'cancelled'
        self.render()

    def _poll(self):
        if getattr(self, '_closed', False):
            return
        labels = {'preparation': '자료 준비 중…', 'retrieval_assessment': '문헌 관련성 판정 중…',
                  'provider': '모델 응답을 기다리는 중…'}
        while True:
            try:
                token, stage = self._stage_mailbox.get_nowait()
            except queue.Empty:
                break
            if (self._operation == 'ask' and token is self._stage_token
                    and not self._cancel.is_set() and stage in labels):
                self._set_wait_text(labels[stage])
        while True:
            try:
                token, path, rev, target_assets, ok, issues = self._asset_mailbox.get_nowait()
            except queue.Empty:
                break
            if (not getattr(self, '_closed', False)
                    and token is self._asset_token
                    and self.path
                    and path == Path(self.path).resolve()):
                current_assets = self._asset_state()
                if rev is None or self.document.get('revision') == rev or current_assets == target_assets:
                    self._asset_verifying = False
                    self._asset_issues = issues
                    problems = self._asset_issues
                    request_issues = [
                        issue for issue in problems
                        if any(key in issue for key in ('request_context_ref', 'request_artifact_ref',
                                                       'tool_trace_ref', 'retrieval_trace_ref', '답변 검토 기록'))
                    ] if ok else []
                    self.asset_warning.setToolTip('\n'.join(request_issues))
                    if not ok:
                        self._asset_verify_failed = True
                        self._asset_warning_tone = 'error'
                        self.asset_warning.setStyleSheet(
                            status_badge_style('error', getattr(self, '_theme_mode', None))
                        )
                        self.asset_warning.setText(
                            '첨부 자료 무결성 확인에 실패했습니다. 자료를 다시 확인한 뒤 질문하세요.'
                        )
                        self.asset_warning.setVisible(True)
                    elif problems:
                        self._asset_verify_failed = False
                        self._asset_warning_tone = 'warning'
                        self.asset_warning.setStyleSheet(
                            status_badge_style('warning', getattr(self, '_theme_mode', None))
                        )
                        self.asset_warning.setText(
                            '보존된 요청 문맥 또는 도구 기록이 누락되었거나 변경되었습니다.'
                            if request_issues else
                            '보존된 제안의 내용이나 출처를 확인할 수 없습니다. 대화는 읽을 수 있지만 제안은 다시 확인해 주세요.'
                            if any('제안' in problem for problem in problems) else
                            '첨부 자료에 누락·변경 또는 출처 확인 문제가 있습니다. 자료를 다시 확인한 뒤 질문하세요.'
                        )
                        self.asset_warning.setVisible(True)
                    else:
                        self._asset_verify_failed = False
                        self._asset_warning_tone = 'warning'
                        self.asset_warning.setText('')
                        self.asset_warning.setVisible(False)
                    self._set_busy(bool(self._operation))
                    self.render()
                else:
                    self._start_asset_verification()
        while True:
            try:
                op_token, target_path, ok, value = self._mailbox.get_nowait()
            except queue.Empty:
                break
            if (getattr(self, '_closed', False)
                    or not self._operation
                    or op_token is not self._op_token):
                continue
            if target_path is not None and (not self.path or Path(self.path).resolve() != target_path):
                continue
            operation, self._operation = self._operation, None
            self._op_token = None
            self._stage_token = None
            try:
                if not ok:
                    raise value
                if operation == 'attach':
                    self.document = self.workbench.attach_expert_evidence(
                        self.path, value, expected_revision=self.document['revision'])
                    self._notice('자료를 첨부했습니다.')
                    self._start_asset_verification()
                elif operation == 'decision':
                    self.document = value
                    self._notice('검토 기록에 판단 근거를 추가했습니다.')
                    self._start_asset_verification()
                elif operation == 'review':
                    self.document = value
                    self._notice(expert_reviews.summary(value['review_requests'][-1]) + ' · 도구·근거 추적에서 확인')
                    self._start_asset_verification()
                else:
                    self.document = value
                    self._pending_message = None
                    draft_ctx = value.get('draft_context') or {}
                    self._native_analysis_framing = draft_ctx.get('native_analysis_framing')
                    scope = _normalize_question_scope(
                        draft_ctx.get('question_scope')
                        if isinstance(draft_ctx, dict) and 'question_scope' in draft_ctx
                        else value.get('question_scope')
                    )
                    template_id = draft_ctx.get('template_id') if isinstance(draft_ctx, dict) else None
                    self._sync_scope_and_role_widgets(scope, template_id=template_id)
                    self.question.setPlainText(value.get('draft_question', ''))
                    self._start_asset_verification()
                self.render()
            except Exception as error:
                self._error(error)
                if self._pending_message:
                    self._pending_message.update(status='failed', error=str(error))
                self.render()
                self._set_busy(False)
            self._set_busy(bool(self._operation))
            if self._close_after:
                self._close_after = False
                self.close()

    def _view_key(self):
        path = os.path.normcase(str(self.path.resolve()))
        return 'documents/' + hashlib.sha256(path.encode('utf-8')).hexdigest()

    def _save_view_state(self):
        if self.path is None or not self.isVisible():
            return
        try:
            bar = self.transcript.verticalScrollBar()
            key = self._view_key()
            if self.transcript.restored_anchor is not None:  # A resize may have clamped the scrollbar.
                view = (*self.transcript.restored_anchor, False)
            else:
                cursor = self.transcript.reading_cursor()
                view = (cursor.position(), self.transcript.cursorRect(cursor).top(), bar.maximum() - bar.value() <= 32)
            block, column = self.transcript.place(view[0])
            for name, value in zip(('anchor', 'offset', 'follow', 'block', 'column'), (*view, block, column)):
                self.view_settings.setValue(f'{key}/{name}', value)
            self.view_settings.sync()
        except (OSError, ValueError, TypeError):
            pass  # View preferences must never prevent saving the conversation.

    def _read_view_state(self):
        self._pending_view = (0, 0, True)
        self._pending_place = None
        try:
            key = self._view_key()
            if self.view_settings.contains(key + '/anchor'):
                self._pending_view = (self.view_settings.value(key + '/anchor', 0, type=int),
                                      self.view_settings.value(key + '/offset', 0, type=int),
                                      self.view_settings.value(key + '/follow', False, type=bool))
                if self.view_settings.contains(key + '/block'):
                    self._pending_place = (self.view_settings.value(key + '/block', 0, type=int),
                                           self.view_settings.value(key + '/column', 0, type=int))
        except (OSError, ValueError, TypeError):
            pass
        self.transcript.restored_anchor = None  # Never carry another document's position.
        self.transcript.follow_tail = self._pending_view[2]
        if self.isVisible():
            self._restore_view_state()

    def _restore_view_state(self):
        if self._pending_view is not None:
            position, offset, follow = self._pending_view
            self._pending_view = None
            if self._pending_place is not None:
                # Attachment warnings present when saving may not be shown yet.
                position = self.transcript.position_at(*self._pending_place, position)
            self.transcript.restore_anchor(position, offset, follow)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._sync_composer_layout()
        # Restore before the first input or close. ChatBrowser keeps this
        # text position through subsequent layout and scroll-range changes.
        self._restore_view_state()

    def closeEvent(self, event):  # noqa: N802
        if self._operation:
            self._close_after = True
            self.cancel_request()
            event.ignore()
            return
        live_elsewhere = bool((self.document.get('pending_request') or {}).get('live'))
        if not live_elsewhere and not self._save_before_leaving():
            answer = QMessageBox.question(self, '대화를 저장하지 못했습니다',
                '다른 창의 변경 또는 파일 오류로 저장하지 못했습니다. 이 창의 저장되지 않은 변경을 버리고 닫을까요?',
                QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Cancel)
            if answer != QMessageBox.Discard:
                event.ignore()
                return
        self._closed = True
        self._op_token = None
        self._asset_token = None
        self._asset_verifying = False
        self.timer.stop()
        if self._owns_workbench:
            self.workbench.close()
        event.accept()


def main(argv=None):
    parser = argparse.ArgumentParser(description='파일을 근거로 토론하는 독립 전문가 프로그램')
    parser.add_argument('--discussion')
    parser.add_argument('--project')
    parser.add_argument('--node')
    parser.add_argument('--run-id')
    parser.add_argument('--frame-index', type=int, default=None)
    args = parser.parse_args(argv)
    app = QApplication(sys.argv[:1])
    app.setStyle('Fusion')
    try:
        window = ExpertWindow(
            args.discussion,
            project_path=args.project,
            node_id=args.node,
            run_id=args.run_id,
            requested_frame_index=args.frame_index,
        )
    except Exception as error:
        traceback.print_exc()
        QMessageBox.critical(None, '전문가 프로그램을 열지 못했습니다',
                             user_error(error) + '\n대화 파일을 확인하거나 보존된 다른 대화 파일로 프로그램을 다시 시작해 주세요.')
        return 1
    window.show()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
