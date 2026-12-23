"""트래커 작업공간의 검색 탭을 맡는 자식 위젯.

트래커 범위 검색, 결과 표 선택, 선택한 아이템의 일괄 수정을 들고 있다.

작업공간과는 두 방향으로만 이어진다.

- 작업공간 -> panel: `update_scope`, `load_schema`, `clear_selection`,
  `reset_condition_search`, `selected_count`, `refresh_item`, `remove_item`,
  `open_bulk_retry`, `show_source`
- panel -> 작업공간: `SearchPanelHost` 의 콜백

조회 기준(현재 상태 또는 Baseline)은 계층 탭과 하나다. 계층 탭 콤보가 기준을 들고
`show_source`로 알려 주고, 이 탭에서 고르면 `select_source`로 계층 탭 콤보를 바꾼다.
"""

from __future__ import annotations

from dataclasses import dataclass


try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QAbstractItemView
    from PySide6.QtWidgets import QComboBox
    from PySide6.QtWidgets import QDialog
    from PySide6.QtWidgets import QHBoxLayout
    from PySide6.QtWidgets import QHeaderView
    from PySide6.QtWidgets import QLabel
    from PySide6.QtWidgets import QLineEdit
    from PySide6.QtWidgets import QMessageBox
    from PySide6.QtWidgets import QPushButton
    from PySide6.QtWidgets import QTableWidget
    from PySide6.QtWidgets import QTableWidgetItem
    from PySide6.QtWidgets import QVBoxLayout
    from PySide6.QtWidgets import QWidget
except ImportError as exc:  # pragma: no cover - GUI dependency guard
    raise RuntimeError("GUI 실행에는 PySide6 패키지가 필요합니다.") from exc


from collections.abc import Callable
from dataclasses import replace
from typing import Any

from .activity_history import ActivityOperation
from .activity_history import ActivityRecord
from .activity_history import ActivityResult
from .settings_store import GuiSettings
from .tracker_bulk_update import bulk_run_server_key
from .tracker_bulk_update_dialog import BulkItemIdDialog
from .tracker_bulk_update_dialog import BulkUpdateProgressDialog
from .tracker_bulk_update_dialog import BulkUpdateRequest
from .tracker_bulk_update_dialog import TrackerBulkUpdateDialog
from .tracker_condition_builder import TrackerConditionDialog
from .tracker_item_editor import EditableTrackerSchema
from .tracker_query_models import PageResult
from .tracker_query_models import ProjectSummary
from .tracker_query_models import TrackerItemSummary
from .tracker_query_models import TrackerQuery
from .tracker_query_models import TrackerSearchMode
from .tracker_query_models import TrackerSummary
from .tracker_workspace_support import DEFAULT_SEARCH_PAGE_SIZE
from .tracker_workspace_support import ITEM_SUMMARY_ROLE
from .worker import BulkUpdateWorker


@dataclass(frozen=True)
class SearchPanelHost:
    """검색 탭이 작업공간 화면에 되돌려주는 일."""

    submit: Callable[..., int]
    show_error: Callable[..., None]
    set_workspace_status: Callable[..., None]
    open_baseline_comparison: Callable[[], None]
    selected_hierarchy_baseline_id: Callable[[], int | None]
    select_source: Callable[[int | None], None]
    current_tracker: Callable[[], TrackerSummary | None]
    current_project: Callable[[], ProjectSummary | None]
    detail_panel: Callable[[], Any]


class TrackerSearchPanel(QWidget):
    """트래커 검색과 일괄 수정 화면."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        host: SearchPanelHost,
        settings_provider: Callable[[], GuiSettings],
        service: Any,
        editor_service: Any,
        bulk_update_service: Any,
        bulk_run_store: Any,
        bulk_request_provider: Any = None,
        bulk_chunk_size_saver: Any = None,
        activity_recorder: Any = None,
    ) -> None:
        super().__init__(parent)
        self._host = host
        self.settings_provider = settings_provider
        self.service = service
        self.editor_service = editor_service
        self.bulk_update_service = bulk_update_service
        self.bulk_run_store = bulk_run_store
        self.bulk_request_provider = bulk_request_provider
        self.bulk_chunk_size_saver = bulk_chunk_size_saver
        self.activity_recorder = activity_recorder

        self._search_page = 1
        self._last_search_query: Any = None
        self._last_search_result: Any = None
        # 표에 있는 결과를 검색한 시점. 결과를 누르면 이 시점의 상세를 연다.
        self._result_baseline_id: int | None = None
        # 콤보에 보이는 조회 기준. 바뀌면 다른 시점 결과라 표를 비운다.
        self._shown_source_baseline_id: int | None = None
        self._search_schema: Any = None
        self._selected_search_ids: set[int] = set()
        self._excluded_search_ids: set[int] = set()
        self._all_search_selected = False
        self._bulk_worker: BulkUpdateWorker | None = None
        self._bulk_progress_dialog: BulkUpdateProgressDialog | None = None

        self.setObjectName("tracker_search_tab")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(6)

        # 계층 탭과 같이 조회 기준을 맨 위 한 줄에 둔다. 검색 방식 줄에 넣으면 좁은 창에서 버튼이 잘린다.
        source_row = QHBoxLayout()
        source_row.addWidget(QLabel("조회 기준", self))
        self.search_source_combo = QComboBox(self)
        self.search_source_combo.setObjectName("tracker_search_source_combo")
        # 계층 탭 콤보와 같이 Baseline 이름 길이가 최소 폭을 정하지 않게 한다.
        self.search_source_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.search_source_combo.setMinimumContentsLength(6)
        self.search_source_combo.addItem("현재 상태", None)
        self.search_source_combo.currentIndexChanged.connect(self._on_search_source_changed)
        source_row.addWidget(self.search_source_combo, 1)
        layout.addLayout(source_row)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("검색 방식", self))
        self.search_mode_combo = QComboBox(self)
        self.search_mode_combo.addItem("간편 검색", TrackerSearchMode.SIMPLE.value)
        self.search_mode_combo.addItem("상세 조건 검색", TrackerSearchMode.CONDITIONS.value)
        self.search_mode_combo.currentIndexChanged.connect(self._on_search_mode_changed)
        mode_row.addWidget(self.search_mode_combo)
        mode_row.addStretch(1)
        self.search_button = QPushButton("현재 트래커 검색", self)
        self.search_button.setObjectName("primary_button")
        self.search_button.clicked.connect(self._run_search)
        mode_row.addWidget(self.search_button)
        self.baseline_compare_button = QPushButton("Baseline 비교", self)
        self.baseline_compare_button.setObjectName("tracker_baseline_compare_button")
        self.baseline_compare_button.setToolTip("Baseline 비교 탭으로 이동합니다.")
        self.baseline_compare_button.clicked.connect(self._host.open_baseline_comparison)
        self.baseline_compare_button.hide()
        layout.addLayout(mode_row)

        self.simple_search_host = QWidget(self)
        first_row = QHBoxLayout(self.simple_search_host)
        first_row.setContentsMargins(0, 0, 0, 0)
        self.search_text_input = QLineEdit(self.simple_search_host)
        self.search_text_input.setObjectName("tracker_search_text")
        self.search_text_input.setPlaceholderText("ID 또는 요약")
        self.search_text_input.returnPressed.connect(self._run_search)
        first_row.addWidget(self.search_text_input, 2)
        self.search_status_input = QLineEdit(self.simple_search_host)
        self.search_status_input.setObjectName("tracker_search_status")
        self.search_status_input.setPlaceholderText("상태")
        self.search_status_input.returnPressed.connect(self._run_search)
        first_row.addWidget(self.search_status_input, 1)
        self.search_assignee_input = QLineEdit(self.simple_search_host)
        self.search_assignee_input.setObjectName("tracker_search_assignee")
        self.search_assignee_input.setPlaceholderText("담당자")
        self.search_assignee_input.returnPressed.connect(self._run_search)
        first_row.addWidget(self.search_assignee_input, 1)
        layout.addWidget(self.simple_search_host)

        self.condition_dialog = TrackerConditionDialog(self)
        self.condition_builder = self.condition_dialog.builder
        self.condition_builder.changed.connect(self._update_condition_summary)
        self.condition_search_host = QWidget(self)
        condition_row = QHBoxLayout(self.condition_search_host)
        condition_row.setContentsMargins(0, 0, 0, 0)
        condition_row.setSpacing(8)
        self.condition_summary_label = QLabel(
            "상세 검색 조건을 설정하세요.", self.condition_search_host
        )
        self.condition_summary_label.setObjectName("tracker_panel_status")
        self.condition_summary_label.setWordWrap(True)
        condition_row.addWidget(self.condition_summary_label, 1)
        self.condition_open_button = QPushButton(
            "상세 조건 설정", self.condition_search_host
        )
        self.condition_open_button.clicked.connect(self._open_condition_dialog)
        condition_row.addWidget(self.condition_open_button)
        self.condition_search_host.hide()
        layout.addWidget(self.condition_search_host)

        self.search_scope_label = QLabel("프로젝트와 트래커를 먼저 선택하세요.")
        self.search_scope_label.setObjectName("tracker_panel_status")
        self.search_scope_label.setWordWrap(True)
        layout.addWidget(self.search_scope_label)

        # Baseline 결과는 읽기 전용이라 선택과 일괄 수정 줄을 통째로 숨긴다.
        self.selection_host = QWidget(self)
        selection_row = QHBoxLayout(self.selection_host)
        selection_row.setContentsMargins(0, 0, 0, 0)
        self.search_selection_label = QLabel("선택 0개", self)
        self.search_selection_label.setObjectName("tracker_panel_status")
        selection_row.addWidget(self.search_selection_label)
        selection_row.addStretch(1)
        self.select_page_button = QPushButton("현재 페이지 선택", self)
        self.select_page_button.clicked.connect(self._select_current_search_page)
        selection_row.addWidget(self.select_page_button)
        self.select_all_results_button = QPushButton("검색 결과 전체 선택", self)
        self.select_all_results_button.clicked.connect(self._select_all_search_results)
        selection_row.addWidget(self.select_all_results_button)
        self.clear_search_selection_button = QPushButton("선택 해제", self)
        self.clear_search_selection_button.clicked.connect(self.clear_selection)
        selection_row.addWidget(self.clear_search_selection_button)
        self.bulk_update_button = QPushButton("선택 항목 일괄 수정", self)
        self.bulk_update_button.setObjectName("primary_button")
        self.bulk_update_button.clicked.connect(self._start_bulk_update)
        selection_row.addWidget(self.bulk_update_button)
        layout.addWidget(self.selection_host)

        self.search_table = QTableWidget(0, 5, self)
        self.search_table.setObjectName("tracker_search_results")
        self.search_table.setHorizontalHeaderLabels(["선택", "ID", "요약", "상태", "담당자"])
        self.search_table.setAlternatingRowColors(True)
        self.search_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.search_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.search_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.search_table.verticalHeader().setVisible(False)
        self.search_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        self.search_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Stretch
        )
        self.search_table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.ResizeToContents
        )
        self.search_table.horizontalHeader().setSectionResizeMode(
            4, QHeaderView.ResizeMode.ResizeToContents
        )
        self.search_table.itemChanged.connect(self._on_search_check_changed)
        self.search_table.itemSelectionChanged.connect(self._on_search_selection_changed)
        layout.addWidget(self.search_table, 1)

        page_row = QHBoxLayout()
        self.search_previous_button = QPushButton("이전", self)
        self.search_previous_button.clicked.connect(
            lambda: self._run_search(page=max(self._search_page - 1, 1), reuse=True)
        )
        self.search_page_label = QLabel("1 페이지")
        self.search_page_label.setObjectName("tracker_page_label")
        self.search_next_button = QPushButton("다음", self)
        self.search_next_button.clicked.connect(
            lambda: self._run_search(page=self._search_page + 1, reuse=True)
        )
        # 선택 줄에 넣으면 좁은 창에서 버튼 글자가 잘린다.
        self.bulk_ids_button = QPushButton("ID로 일괄 수정", self)
        self.bulk_ids_button.setToolTip("검색하지 않고 아이템 ID 목록을 붙여 넣어 같은 값으로 수정합니다.")
        self.bulk_ids_button.clicked.connect(self._start_bulk_update_by_ids)
        page_row.addWidget(self.bulk_ids_button)
        page_row.addStretch(1)
        page_row.addWidget(self.search_previous_button)
        page_row.addWidget(self.search_page_label)
        page_row.addWidget(self.search_next_button)
        layout.addLayout(page_row)

    def reset_results(self, message: str) -> None:
        """트래커 선택이 바뀌어 검색 결과가 더 이상 맞지 않을 때 비운다."""
        self._clear_results()
        self.reset_condition_search(message)

    def _clear_results(self) -> None:
        self.search_table.setRowCount(0)
        self._last_search_query = None
        self._last_search_result = None
        self._result_baseline_id = None
        self._search_page = 1
        self.search_page_label.setText("1 페이지")
        self.search_previous_button.setEnabled(False)
        self.search_next_button.setEnabled(False)
        self.clear_selection()

    def show_source(
        self,
        options: list[tuple[str, int | None]],
        baseline_id: int | None,
    ) -> None:
        """계층 탭의 조회 기준을 그대로 보인다. 기준이 바뀌면 다른 시점 결과라 표를 비운다."""
        self.search_source_combo.blockSignals(True)
        self.search_source_combo.clear()
        for text, data in options:
            self.search_source_combo.addItem(text, data)
        index = 0 if baseline_id is None else self.search_source_combo.findData(baseline_id)
        self.search_source_combo.setCurrentIndex(max(index, 0))
        self.search_source_combo.blockSignals(False)
        if baseline_id != self._shown_source_baseline_id:
            self._shown_source_baseline_id = baseline_id
            if self._last_search_query is not None or self.search_table.rowCount():
                self._clear_results()
        historical = baseline_id is not None
        self.selection_host.setVisible(not historical)
        self.bulk_ids_button.setVisible(not historical)
        self.search_table.setColumnHidden(0, historical)
        self.update_scope()

    def _on_search_source_changed(self, *_args) -> None:
        self._host.select_source(self.search_source_combo.currentData())

    def reset_scope(self) -> None:
        self.search_scope_label.setText("프로젝트와 트래커를 먼저 선택하세요.")
        self.search_previous_button.setEnabled(False)
        self.search_next_button.setEnabled(False)

    def set_available(
        self,
        available: bool,
        *,
        has_tracker: bool,
        offline: bool,
        historical: bool,
    ) -> None:
        """조회 준비가 됐을 때만 검색과 일괄 수정을 연다."""
        ready = available and has_tracker
        self.search_text_input.setEnabled(ready)
        self.search_status_input.setEnabled(ready)
        self.search_assignee_input.setEnabled(ready)
        self.search_button.setEnabled(ready)
        self.search_mode_combo.setEnabled(ready)
        self.search_source_combo.setEnabled(ready)
        self.condition_open_button.setEnabled(ready)
        self.baseline_compare_button.setEnabled(ready and self._last_search_query is not None)
        self.bulk_ids_button.setEnabled(ready and not offline and not historical)
        self.bulk_update_button.setEnabled(
            ready and not offline and not historical and self.selected_count() > 0
        )

    def refresh_item(self, detail: Any) -> None:
        """수정 결과를 검색 결과 표에도 반영한다."""
        summary = detail.summary
        for row in range(self.search_table.rowCount()):
            id_item = self.search_table.item(row, 1)
            if id_item is None:
                continue
            existing = id_item.data(ITEM_SUMMARY_ROLE)
            if not isinstance(existing, TrackerItemSummary) or existing.item_id != detail.item_id:
                continue
            updated = replace(
                existing,
                name=summary.name,
                status=summary.status,
                assignees=summary.assignees,
                modified_at=summary.modified_at,
                version=summary.version,
            )
            id_item.setData(ITEM_SUMMARY_ROLE, updated)
            # 셀이 아직 만들어지지 않았으면 갱신할 대상이 없다.
            for column, text in (
                (2, updated.name),
                (3, updated.status or "-"),
                (4, ", ".join(updated.assignees) or "-"),
            ):
                cell = self.search_table.item(row, column)
                if cell is not None:
                    cell.setText(text)

    def remove_item(self, item_id: int) -> None:
        for row in range(self.search_table.rowCount() - 1, -1, -1):
            id_item = self.search_table.item(row, 1)
            summary = id_item.data(ITEM_SUMMARY_ROLE) if id_item is not None else None
            if isinstance(summary, TrackerItemSummary) and summary.item_id == int(item_id):
                self.search_table.removeRow(row)

    def update_scope(self) -> None:
        tracker = self._host.current_tracker()
        if tracker is None:
            self.search_scope_label.setText("프로젝트와 트래커를 먼저 선택하세요.")
            return
        if self._host.selected_hierarchy_baseline_id() is not None:
            self.search_scope_label.setText(
                f"검색 범위: {tracker.name} ({tracker.tracker_id}){self._source_text()} · "
                "Baseline 결과는 읽기 전용이라 일괄 수정할 수 없습니다."
            )
            return
        self.search_scope_label.setText(
            f"검색 범위: {tracker.name} ({tracker.tracker_id}) · "
            "ID 바로 열기와 달리 이 트래커 밖의 아이템은 검색하지 않습니다."
        )

    def _source_text(self) -> str:
        """Baseline 시점이면 범위 문구 뒤에 붙일 시점 이름. 현재 상태면 빈 값."""
        if self._host.selected_hierarchy_baseline_id() is None:
            return ""
        return f" · 시점: {self.search_source_combo.currentText()}"

    def _on_search_selection_changed(self) -> None:
        selected = self.search_table.selectedItems()
        if not selected:
            return
        summary_cell = self.search_table.item(selected[0].row(), 1)
        if summary_cell is None:
            return
        summary = summary_cell.data(ITEM_SUMMARY_ROLE)
        if isinstance(summary, TrackerItemSummary):
            self._host.detail_panel().load_detail(
                summary.item_id,
                baseline_id=self._result_baseline_id,
            )

    def _on_search_check_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != 0:
            return
        id_item = self.search_table.item(item.row(), 1)
        summary = id_item.data(ITEM_SUMMARY_ROLE) if id_item is not None else None
        if not isinstance(summary, TrackerItemSummary):
            return
        checked = item.checkState() == Qt.CheckState.Checked
        if self._all_search_selected:
            if checked:
                self._excluded_search_ids.discard(summary.item_id)
            else:
                self._excluded_search_ids.add(summary.item_id)
        elif checked:
            self._selected_search_ids.add(summary.item_id)
        else:
            self._selected_search_ids.discard(summary.item_id)
        self._update_search_selection_ui()

    def _run_search(self, *, page: int = 1, reuse: bool = False) -> None:
        tracker = self._host.current_tracker()
        if tracker is None:
            self._host.set_workspace_status("검색할 트래커를 먼저 선택하세요.", tone="warning")
            return
        baseline_id = self._host.selected_hierarchy_baseline_id()
        if reuse and self._last_search_query is not None:
            query = replace(self._last_search_query, page=max(int(page), 1))
        elif self.search_mode_combo.currentData() == TrackerSearchMode.CONDITIONS.value:
            if self._search_schema is None:
                self.load_schema(run_after=True)
                return
            try:
                groups = self.condition_builder.values()
                query = TrackerQuery(
                    tracker_id=tracker.tracker_id,
                    mode=TrackerSearchMode.CONDITIONS,
                    groups=groups,
                    page=max(int(page), 1),
                    page_size=DEFAULT_SEARCH_PAGE_SIZE,
                    sort="item.id ASC",
                    baseline_id=baseline_id,
                )
                query.build_cbql()
            except Exception as exc:
                self._host.set_workspace_status(str(exc), tone="warning")
                return
        else:
            text = self.search_text_input.text().strip()
            status = self.search_status_input.text().strip()
            assignee = self.search_assignee_input.text().strip()
            if not any((text, status, assignee)):
                self._host.set_workspace_status(
                    "트래커 검색에는 ID/요약, 상태, 담당자 중 하나 이상을 입력하세요.",
                    tone="warning",
                )
                return
            query = TrackerQuery(
                tracker_id=tracker.tracker_id,
                mode=TrackerSearchMode.SIMPLE,
                text=text,
                status=status,
                assignee=assignee,
                page=max(int(page), 1),
                page_size=DEFAULT_SEARCH_PAGE_SIZE,
                sort="item.id ASC",
                baseline_id=baseline_id,
            )
        if not reuse:
            self.clear_selection()
        self._last_search_query = replace(query, page=1)
        tracker_id = tracker.tracker_id
        settings = self.settings_provider()
        self.search_button.setEnabled(False)
        self.search_scope_label.setText(
            f"{tracker.name} ({tracker_id}){self._source_text()} 안에서 검색하는 중입니다."
        )

        def loaded(result: PageResult[TrackerItemSummary]) -> None:
            still_selected = self._host.current_tracker()
            if still_selected is None or still_selected.tracker_id != tracker_id:
                return
            if self._host.selected_hierarchy_baseline_id() != query.baseline_id:
                # 검색하는 동안 조회 기준이 바뀌었다. 다른 시점 결과를 보이지 않는다.
                return
            self.search_button.setEnabled(True)
            self.baseline_compare_button.setEnabled(True)
            self._result_baseline_id = query.baseline_id
            # 앞 결과의 행 선택이 남으면 새 결과의 같은 줄을 눌러도 선택 변경이 오지 않는다.
            self.search_table.clearSelection()
            self._render_search_results(result)
            where ="현재 트래커" if query.baseline_id is None else "Baseline 시점"
            self._host.set_workspace_status(
                f"{where}에서 검색 결과를 {self._total_text(result)} 찾았습니다."
            )

        def failed(exc: Exception) -> None:
            self.search_button.setEnabled(True)
            self.baseline_compare_button.setEnabled(self._last_search_query is not None)
            self.update_scope()
            self._host.show_error(exc, prefix="트래커 검색 실패")

        self._host.submit("search", lambda: self.service.search(settings, query), loaded, failed)

    @staticmethod
    def _total_text(result: PageResult[TrackerItemSummary]) -> str:
        # 서버가 전체 개수를 주지 않으면 다음 페이지가 남은 동안은 받은 개수만 안다.
        if result.total_known or not result.has_next:
            return f"{result.total}개"
        return f"{result.total}개 이상"

    def _render_search_results(self, result: PageResult[TrackerItemSummary]) -> None:
        self.search_table.blockSignals(True)
        self.search_table.setRowCount(len(result.items))
        for row, summary in enumerate(result.items):
            check_item = QTableWidgetItem("")
            check_item.setFlags(
                Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable
            )
            selected = (
                summary.item_id not in self._excluded_search_ids
                if self._all_search_selected
                else summary.item_id in self._selected_search_ids
            )
            check_item.setCheckState(
                Qt.CheckState.Checked if selected else Qt.CheckState.Unchecked
            )
            self.search_table.setItem(row, 0, check_item)
            values = (
                str(summary.item_id),
                summary.name,
                summary.status or "-",
                ", ".join(summary.assignees) or "-",
            )
            for column, value in enumerate(values, start=1):
                cell = QTableWidgetItem(value)
                if column == 1:
                    cell.setData(ITEM_SUMMARY_ROLE, summary)
                self.search_table.setItem(row, column, cell)
        self.search_table.blockSignals(False)
        self._last_search_result = result
        self._search_page = result.page
        visible_end = min(result.page * result.page_size, result.total)
        visible_start = 0 if not result.items else ((result.page - 1) * result.page_size) + 1
        scope_tracker = self._host.current_tracker()
        tracker_text = (
            "-"
            if scope_tracker is None
            else f"{scope_tracker.name} ({scope_tracker.tracker_id})"
        )
        self.search_scope_label.setText(
            f"검색 범위: {tracker_text}{self._source_text()} · "
            f"{self._total_text(result)} 중 {visible_start}–{visible_end}개"
        )
        self.search_page_label.setText(f"{result.page} 페이지")
        pagination_available = result.server_honored_pagination
        self.search_previous_button.setEnabled(pagination_available and result.has_previous)
        self.search_next_button.setEnabled(pagination_available and result.has_next)
        self._update_search_selection_ui()

    def _on_search_mode_changed(self, *args) -> None:
        del args
        condition_mode = (
            self.search_mode_combo.currentData() == TrackerSearchMode.CONDITIONS.value
        )
        self.simple_search_host.setVisible(not condition_mode)
        self.condition_search_host.setVisible(condition_mode)
        self.search_button.setText(
            "상세 조건으로 검색" if condition_mode else "현재 트래커 검색"
        )
        if not condition_mode:
            self.condition_dialog.close()
        self._clear_results()
        if condition_mode and self._host.current_tracker() is not None:
            self.load_schema()

    def _open_condition_dialog(self) -> None:
        tracker = self._host.current_tracker()
        if tracker is None:
            self._host.set_workspace_status(
                "상세 검색 조건을 설정할 트래커를 먼저 선택하세요.",
                tone="warning",
            )
            return
        if self._search_schema is None or self._search_schema.tracker_id != tracker.tracker_id:
            self.condition_summary_label.setText(
                "상세 검색에 사용할 필드 정보를 불러오는 중입니다."
            )
            self.load_schema(open_after=True)
            return
        self.condition_dialog.show_editor()

    def _update_condition_summary(self) -> None:
        self.condition_dialog.refresh_summary()
        self.condition_summary_label.setText(
            f"{self.condition_builder.summary_text()} · 버튼을 눌러 조건을 편집할 수 있습니다."
        )

    def reset_condition_search(self, message: str) -> None:
        self._search_schema = None
        self.condition_dialog.close()
        self.condition_builder.clear_schema()
        self.condition_summary_label.setText(message)

    def load_schema(
        self,
        *,
        run_after: bool = False,
        open_after: bool = False,
    ) -> None:
        tracker = self._host.current_tracker()
        if tracker is None:
            return
        if self._search_schema is not None and self._search_schema.tracker_id == tracker.tracker_id:
            if run_after:
                self._run_search()
            if open_after:
                self.condition_dialog.show_editor()
            return
        tracker_id = tracker.tracker_id
        settings = self.settings_provider()
        self.condition_summary_label.setText(
            "상세 검색에 사용할 필드 정보를 불러오는 중입니다."
        )

        def loaded(schema: EditableTrackerSchema) -> None:
            still_selected = self._host.current_tracker()
            if still_selected is None or still_selected.tracker_id != tracker_id:
                return
            self._search_schema = schema
            self.condition_builder.set_schema(schema)
            self._update_condition_summary()
            if run_after:
                self._run_search()
            if open_after:
                self.condition_dialog.show_editor()

        def failed(exc: Exception) -> None:
            self.condition_summary_label.setText(
                "상세 검색 필드 정보를 불러오지 못했습니다. 다시 시도하세요."
            )
            self._host.show_error(exc, prefix="검색 schema 조회 실패")

        self._host.submit(
            "search_schema",
            lambda: self.editor_service.load_create_schema(settings, tracker_id),
            loaded,
            failed,
        )

    def selected_count(self) -> int:
        if self._all_search_selected and self._last_search_result is not None:
            return max(self._last_search_result.total - len(self._excluded_search_ids), 0)
        return len(self._selected_search_ids)

    def _update_search_selection_ui(self) -> None:
        count = self.selected_count()
        suffix = " · 검색 결과 전체 기준" if self._all_search_selected else ""
        self.search_selection_label.setText(f"선택 {count:,}개{suffix}")
        has_result = self._last_search_result is not None and bool(
            self._last_search_result.items
        )
        self.select_page_button.setEnabled(has_result)
        self.select_all_results_button.setEnabled(has_result)
        self.clear_search_selection_button.setEnabled(count > 0)
        settings = self.settings_provider()
        self.bulk_update_button.setEnabled(
            count > 0
            and self._host.current_tracker() is not None
            and not bool(settings.offline_mode)
            and self._host.selected_hierarchy_baseline_id() is None
        )

    def _select_current_search_page(self) -> None:
        result = self._last_search_result
        if result is None:
            return
        if self._all_search_selected:
            self._excluded_search_ids.difference_update(
                summary.item_id for summary in result.items
            )
        else:
            self._selected_search_ids.update(summary.item_id for summary in result.items)
        self._render_search_results(result)

    def _select_all_search_results(self) -> None:
        if self._last_search_result is None:
            return
        self._all_search_selected = True
        self._selected_search_ids.clear()
        self._excluded_search_ids.clear()
        self._render_search_results(self._last_search_result)

    def clear_selection(self) -> None:
        self._selected_search_ids.clear()
        self._all_search_selected = False
        self._excluded_search_ids.clear()
        if hasattr(self, "search_table"):
            self.search_table.blockSignals(True)
            for row in range(self.search_table.rowCount()):
                item = self.search_table.item(row, 0)
                if item is not None:
                    item.setCheckState(Qt.CheckState.Unchecked)
            self.search_table.blockSignals(False)
        if hasattr(self, "search_selection_label"):
            self._update_search_selection_ui()

    def _start_bulk_update(self) -> None:
        if self._host.selected_hierarchy_baseline_id() is not None:
            self._host.set_workspace_status(
                "Baseline 조회 중에는 일괄 수정할 수 없습니다.",
                tone="warning",
            )
            return
        if self.selected_count() <= 0:
            return
        tracker = self._host.current_tracker()
        query = self._last_search_query
        if tracker is None or query is None or query.tracker_id != tracker.tracker_id:
            # 선택은 지금 트래커의 검색 결과여야 한다. 아니면 새 트래커 schema 로 엉뚱한 아이템을 고친다.
            self.reset_results("트래커가 바뀌어 검색 결과를 비웠습니다.")
            self._host.set_workspace_status(
                "선택한 검색 결과가 다른 트래커의 것이라 일괄 수정하지 않았습니다. "
                "지금 트래커에서 다시 검색하세요.",
                tone="warning",
            )
            return
        if self._all_search_selected:
            settings = self.settings_provider()
            exclusions = set(self._excluded_search_ids)

            def loaded(items: tuple[TrackerItemSummary, ...]) -> None:
                item_ids = tuple(
                    item.item_id for item in items if item.item_id not in exclusions
                )
                self._prepare_bulk_update(item_ids)

            self._host.submit(
                "search_all",
                lambda: self.service.load_all_search_items(settings, query),
                loaded,
                lambda exc: self._host.show_error(exc, prefix="전체 검색 결과 조회 실패"),
            )
            return
        self._prepare_bulk_update(tuple(sorted(self._selected_search_ids)))

    def _start_bulk_update_by_ids(self) -> None:
        tracker = self._host.current_tracker()
        if tracker is None or self._refuse_while_bulk_running():
            return
        dialog = BulkItemIdDialog(tracker.name, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        item_ids = dialog.item_ids
        settings = self.settings_provider()
        tracker_id = tracker.tracker_id

        def loaded(found_ids: tuple[int, ...]) -> None:
            still_selected = self._host.current_tracker()
            if still_selected is None or still_selected.tracker_id != tracker_id:
                self._host.set_workspace_status(
                    "ID를 확인하는 동안 트래커가 바뀌어 일괄 수정하지 않았습니다.",
                    tone="warning",
                )
                return
            found = set(found_ids)
            missing = [item_id for item_id in item_ids if item_id not in found]
            if not found_ids:
                self._host.set_workspace_status(
                    f"입력한 ID {len(item_ids):,}개를 현재 트래커에서 찾지 못해 일괄 수정하지 않았습니다.",
                    tone="warning",
                )
                return
            if missing and not self._confirm_missing_ids(len(found_ids), missing):
                self._host.set_workspace_status("일괄 수정을 취소했습니다.")
                return
            self._prepare_bulk_update(found_ids)

        self._host.submit(
            "bulk_ids",
            lambda: self.service.find_tracker_item_ids(settings, tracker_id, item_ids),
            loaded,
            lambda exc: self._host.show_error(exc, prefix="일괄 수정 대상 확인 실패"),
        )

    def _confirm_missing_ids(self, found_count: int, missing: list[int]) -> bool:
        shown = ", ".join(str(item_id) for item_id in missing[:20])
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("일부 ID를 찾지 못함")
        box.setText(
            f"입력 {found_count + len(missing):,}개 중 {len(missing):,}개를 현재 트래커에서 찾지 못했습니다.\n"
            f"제외: {shown}{' 외' if len(missing) > 20 else ''}\n\n"
            f"찾은 {found_count:,}개만 계속할까요?"
        )
        if len(missing) > 20:
            box.setDetailedText("\n".join(str(item_id) for item_id in missing))
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _prepare_bulk_update(
        self,
        item_ids: tuple[int, ...],
        *,
        initial_field_ids: tuple[int, ...] = (),
        initial_clear_field_ids: tuple[int, ...] = (),
        initial_atomic: bool = True,
        initial_chunk_size: int | None = None,
    ) -> None:
        if self._refuse_while_bulk_running():
            return
        if self._host.selected_hierarchy_baseline_id() is not None:
            self._host.set_workspace_status(
                "Baseline 조회 중에는 일괄 수정할 수 없습니다.",
                tone="warning",
            )
            return
        tracker = self._host.current_tracker()
        if tracker is None or not item_ids:
            return
        settings = self.settings_provider()
        if bool(settings.offline_mode):
            self._host.set_workspace_status(
                "테스트 모드에서는 일괄 수정할 수 없습니다.", tone="warning"
            )
            return
        tracker_id = tracker.tracker_id

        def loaded(schema: EditableTrackerSchema) -> None:
            still_selected = self._host.current_tracker()
            if still_selected is None or still_selected.tracker_id != tracker_id:
                return
            kwargs = {
                "tracker_name": tracker.name,
                "target_count": len(item_ids),
                "initial_chunk_size": (
                    initial_chunk_size
                    if initial_chunk_size is not None
                    else int(getattr(settings, "bulk_update_chunk_size", 1000) or 1000)
                ),
                "initial_field_ids": initial_field_ids,
                "initial_clear_field_ids": initial_clear_field_ids,
                "initial_atomic": initial_atomic,
                "parent": self,
            }
            request = (
                self.bulk_request_provider(schema, **kwargs)
                if self.bulk_request_provider is not None
                else TrackerBulkUpdateDialog.request(schema, **kwargs)
            )
            if request is None:
                return
            if callable(self.bulk_chunk_size_saver):
                self.bulk_chunk_size_saver(request.chunk_size)
            self._execute_bulk_update(item_ids, schema, request)

        # 수정 탭의 schema 조회와 이름이 같으면 늦게 시작한 쪽이 앞 결과를 버린다.
        self._host.submit(
            "bulk_schema",
            lambda: self.editor_service.load_create_schema(settings, tracker_id),
            loaded,
            lambda exc: self._host.show_error(exc, prefix="일괄 수정 schema 조회 실패"),
        )

    def _execute_bulk_update(
        self,
        item_ids: tuple[int, ...],
        schema: EditableTrackerSchema,
        request: BulkUpdateRequest,
    ) -> None:
        if self._refuse_while_bulk_running():
            return
        tracker = self._host.current_tracker()
        if tracker is None:
            return
        settings = self.settings_provider()
        progress = BulkUpdateProgressDialog(len(item_ids), self)
        worker = BulkUpdateWorker(
            self.bulk_update_service,
            settings,
            tracker_id=tracker.tracker_id,
            item_ids=item_ids,
            schema=schema,
            changes=request.changes,
            atomic=request.atomic,
            chunk_size=request.chunk_size,
        )
        self._bulk_progress_dialog = progress
        self._bulk_worker = worker
        progress.cancel_button.clicked.connect(worker.request_cancel)
        progress.cancel_button.clicked.connect(
            lambda _checked=False: progress.cancel_button.setEnabled(False)
        )
        worker.progress_changed.connect(progress.update_event)
        worker.completed.connect(self._finish_bulk_update)
        worker.failed.connect(self._fail_bulk_update)
        worker.finished.connect(self._cleanup_bulk_worker)
        progress.show()
        try:
            worker.start()
        except Exception as exc:
            progress.finish()
            self._bulk_progress_dialog = None
            self._cleanup_bulk_worker()
            self._host.show_error(exc, prefix="일괄 수정 시작 실패")

    def is_bulk_update_running(self) -> bool:
        return self._bulk_worker is not None

    def request_bulk_update_stop(self) -> None:
        """앱을 닫기 전에 남은 청크를 중단한다. 진행 중인 청크는 끝까지 기다린다."""
        if self._bulk_worker is None:
            return
        self._bulk_worker.request_cancel()
        if self._bulk_progress_dialog is not None:
            self._bulk_progress_dialog.cancel_button.setEnabled(False)

    def _refuse_while_bulk_running(self) -> bool:
        """일괄 수정은 한 번에 하나만 돌린다. 겹치면 같은 아이템을 두 번 고친다."""
        if self._bulk_worker is None:
            return False
        self._host.set_workspace_status(
            "일괄 수정이 진행 중입니다. 끝난 뒤 다시 실행하세요.", tone="warning"
        )
        return True

    def _finish_bulk_update(self, result) -> None:
        progress = self._bulk_progress_dialog
        if progress is not None:
            progress.finish()
        self._bulk_progress_dialog = None
        if self.bulk_run_store is not None:
            self.bulk_run_store.append(result)
        success_count = len(result.successful_item_ids)
        retry_count = len(result.retry_item_ids)
        if result.cancelled:
            activity_result = ActivityResult.CANCELLED
        elif retry_count and success_count:
            activity_result = ActivityResult.PARTIAL
        elif retry_count:
            activity_result = ActivityResult.FAILED
        else:
            activity_result = ActivityResult.SUCCESS
        tracker = self._host.current_tracker()
        project = self._host.current_project()
        if callable(self.activity_recorder):
            self.activity_recorder(
                ActivityRecord.create(
                    ActivityOperation.BULK_UPDATE,
                    activity_result,
                    source="tracker_workspace",
                    summary=(
                        f"일괄 수정 성공 {success_count:,}건, 재시도 대상 {retry_count:,}건"
                    ),
                    project_id=project.project_id if project else None,
                    project_name=project.name if project else "",
                    tracker_id=tracker.tracker_id if tracker else result.tracker_id,
                    tracker_name=tracker.name if tracker else "",
                    details={
                        "run_id": result.run_id,
                        "target_count": len(result.target_item_ids),
                        "success_count": success_count,
                        "failed_count": len(result.failed_item_ids),
                        "rolled_back_count": len(result.rolled_back_item_ids),
                        "unattempted_count": len(result.unattempted_item_ids),
                        "atomic": result.atomic,
                        "chunk_size": result.chunk_size,
                        "stopped_by_error": result.error is not None,
                    },
                )
            )
        if result.error is not None:
            # 앞 청크는 반영됐다. 무엇이 남았는지와 함께 알린다.
            self._host.show_error(
                result.error,
                prefix=(
                    f"일괄 수정 중단(성공 {success_count:,}건, 재시도 대상 {retry_count:,}건)"
                ),
            )
        else:
            self._host.set_workspace_status(
                f"일괄 수정 완료: 성공 {success_count:,}건, 재시도 대상 {retry_count:,}건.",
                tone="warning" if retry_count else "info",
            )
        self.clear_selection()

    def _fail_bulk_update(self, exc: Exception) -> None:
        if self._bulk_progress_dialog is not None:
            self._bulk_progress_dialog.finish()
        self._bulk_progress_dialog = None
        self._host.show_error(exc, prefix="일괄 수정 실패")

    def _cleanup_bulk_worker(self) -> None:
        worker = self._bulk_worker
        # 아직 도는 작업은 지우지 않는다. 실행 중인 스레드를 지우면 앱이 강제 종료된다.
        if worker is None or worker.isRunning():
            return
        self._bulk_worker = None
        worker.deleteLater()

    def open_bulk_retry(self, run_id: str) -> None:
        if self.bulk_run_store is None:
            return
        record = self.bulk_run_store.get(run_id)
        if record is None:
            self._host.set_workspace_status("재시도 실행 기록을 찾지 못했습니다.", tone="warning")
            return
        # 아이템 ID는 서버마다 다르다. 다른 연결에서 돌리면 엉뚱한 아이템을 고친다.
        if not record.server_key:
            self._host.set_workspace_status(
                "서버 정보가 없는 이전 실행 기록이라 재시도할 수 없습니다. "
                "검색에서 대상을 다시 골라 일괄 수정하세요.",
                tone="warning",
            )
            return
        if record.server_key != bulk_run_server_key(self.settings_provider()):
            self._host.set_workspace_status(
                "다른 서버나 계정에서 실행한 기록이라 재시도할 수 없습니다. "
                "그 연결로 바꾼 뒤 다시 시도하세요.",
                tone="warning",
            )
            return
        still_selected = self._host.current_tracker()
        if still_selected is None or still_selected.tracker_id != record.tracker_id:
            self._host.set_workspace_status(
                f"트래커 {record.tracker_id}을 선택한 뒤 재시도하세요.", tone="warning"
            )
            return
        if not record.retry_item_ids:
            self._host.set_workspace_status("이 실행 기록에는 재시도 대상이 없습니다.")
            return
        self._prepare_bulk_update(
            record.retry_item_ids,
            initial_field_ids=record.field_ids,
            initial_clear_field_ids=record.clear_field_ids,
            initial_atomic=record.atomic,
            initial_chunk_size=record.chunk_size,
        )
