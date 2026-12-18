"""트래커 A의 내보내기 Excel과 트래커 B의 내보내기 Excel로 B 업로드 파일을 만드는 일회용 스크립트.

화면에는 개수와 정해 둔 안내 문구만 찍는다. 칸 값, 열 이름, 시트 이름, 경로는 찍지 않는다.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import tempfile
import traceback
import warnings
import zipfile
from collections import Counter
from collections.abc import Iterator
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from typing import NoReturn

import pandas as pd
from openpyxl import Workbook
from openpyxl import load_workbook
from openpyxl.styles import Alignment
from openpyxl.styles import PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.escape import unescape
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.datavalidation import DataValidation


# 이 파일 위치에서 저장소 루트를 찾는다. 어느 폴더에서 실행해도 같다.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.excel_reader import ExcelReader
from src.hierarchy_processor import HierarchyProcessor


class MigrationError(Exception):
    """메시지는 화면에 그대로 찍는 안내다. 칸 값·이름·경로를 넣지 않는다."""


ACTION_OVERWRITE = "덮어씀"
ACTION_CREATE = "새로 만듦"
ACTION_DUPLICATE = "중복"


@dataclass(frozen=True)
class ExportSheet:
    headers: list[str]
    summary_col: str
    id_col: str | None
    rows: pd.DataFrame
    records: pd.DataFrame
    space_summaries: int = 0  # 앞에 공백이 있는 Summary 칸 수. 읽기 과정에서 값이 다듬어져 원본 파일에서 센다


def count_space_summaries(path: Path, sheet: str | int, header_row: int, summary_index: int) -> int:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        worksheet = ExcelReader._resolve_openpyxl_sheet(workbook, sheet)
        count = 0
        for row in worksheet.iter_rows(min_row=header_row + 1, min_col=summary_index + 1, max_col=summary_index + 1):
            value = row[0].value if row else None
            count += isinstance(value, str) and value[:1].isspace()
        return count
    finally:
        workbook.close()


def value_key(value: Any) -> str | None:
    """칸 값을 비교용 글자로 맞춘다. 빈 값은 None."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, str):
        value = unescape(value).replace("\r\n", "\n").replace("\r", "\n").strip()
        return value or None
    return str(value)


EXCEL_OPEN_FAILED = (
    "{side} 파일을 Excel로 열지 못했습니다({kind}) -> Excel에서 열리는지 확인하고, 안 되면 DRM을 해제해 주세요"
)


def copy_through_excel(
    source: Path, target: Path, *, indent: bool, sheet: str | int, header_row: int, summary_col: str | None
) -> None:
    """설치된 Excel로 연 통합 문서의 모든 시트 값을 target에 옮긴다.

    indent이면 sheet의 Summary 칸 들여쓰기(계층)도 옮긴다. summary_col이 None이면 read_export처럼 이름으로 찾는다.
    글꼴·채우기·열 너비는 옮기지 않는다.
    """
    app = ExcelReader._create_xlwings_app()
    book = None
    try:
        book = app.books.open(str(source), read_only=True)
        out = Workbook()
        out.remove(out.worksheets[0])
        for xl_sheet in book.sheets:
            ws = out.create_sheet(xl_sheet.name)
            used = xl_sheet.used_range
            rows = ExcelReader._normalize_xlwings_matrix(
                used.value, row_count=int(used.rows.count), column_count=int(used.columns.count)
            )
            for row, values in enumerate(rows, start=int(used.row)):
                for col, value in enumerate(values, start=int(used.column)):
                    if value is None:
                        continue
                    if isinstance(value, float) and value.is_integer():
                        value = int(value)  # Excel은 정수도 실수로 준다
                    cell = ws.cell(row=row, column=col, value=value)
                    if isinstance(value, str):
                        cell.data_type = "s"  # '='로 시작해도 수식이 되지 않게
        if indent:
            with contextlib.suppress(ValueError):  # 시트가 없으면 read_export가 안내한다
                ws = ExcelReader._resolve_openpyxl_sheet(out, sheet)
                headers = [value_key(cell.value) for cell in ws[header_row]]
                summary_at = next(
                    (
                        i
                        for i, name in enumerate(headers, start=1)
                        if name is not None and (name == summary_col if summary_col else name.casefold() == "summary")
                    ),
                    None,
                )
                if summary_at is not None:
                    xl_sheet = book.sheets[out.worksheets.index(ws)]
                    for row in range(header_row + 1, ws.max_row + 1):
                        cell = ws.cell(row=row, column=summary_at)
                        level = int(xl_sheet.range((row, summary_at)).api.IndentLevel or 0) if cell.value else 0
                        if level:
                            cell.alignment = Alignment(indent=level)
        out.save(target)
    finally:
        if book is not None:
            with contextlib.suppress(Exception):  # Excel 정리 실패는 결과에 영향이 없다
                book.close()
        app.quit()


@contextlib.contextmanager
def readable_xlsx(
    path: Path,
    side: str,
    *,
    indent: bool = False,
    sheet: str | int = 0,
    header_row: int = 1,
    summary_col: str | None = None,
) -> Iterator[Path]:
    """openpyxl로 읽을 수 있는 경로를 준다.

    DRM으로 암호화된 .xlsx는 zip이 아니라 openpyxl이 못 연다. 그때만 설치된 Excel로 열어 값을 임시 사본에 옮기고,
    with가 끝나면 사본을 지운다. 나머지 인자는 copy_through_excel과 같다.
    """
    if not path.is_file() or path.suffix.lower() != ".xlsx" or zipfile.is_zipfile(path):
        yield path  # 없는 파일·다른 형식은 원래 검사가 안내한다
        return
    with tempfile.TemporaryDirectory(prefix="migrate_") as folder:
        plain = Path(folder) / "plain.xlsx"
        try:
            copy_through_excel(
                path, plain, indent=indent, sheet=sheet, header_row=header_row, summary_col=summary_col
            )
        except Exception as exc:  # COM 오류 모양이 여러 가지라 모두 받는다. 원문은 로그 파일에만 쓴다
            write_log()
            raise MigrationError(EXCEL_OPEN_FAILED.format(side=side, kind=type(exc).__name__)) from exc
        yield plain


def read_export(
    path: Path,
    *,
    side: str,
    sheet: str | int,
    header_row: int,
    summary_col: str | None,
    with_hierarchy: bool,
) -> ExportSheet:
    """내보내기 Excel을 읽어 여러 줄 레코드를 합치고 필요하면 Summary 들여쓰기로 계층을 만든다."""
    if path.suffix.lower() != ".xlsx":
        raise MigrationError(f"{side} 파일이 .xlsx가 아닙니다 -> Excel에서 .xlsx로 저장해 다시 실행해 주세요")
    try:
        headers = ExcelReader(header_row=header_row).read_headers(str(path), sheet)
        if summary_col is None:
            summary_col = next((name for name in headers if name.casefold() == "summary"), None)
        if summary_col is None:
            raise MigrationError(
                f"{side} 파일에서 Summary 열을 찾지 못했습니다 -> --summary-column으로 열 이름을 지정해 주세요"
            )
        rows = ExcelReader(header_row, summary_col).read_excel(str(path), sheet)
        if rows.empty:
            raise MigrationError(
                f"{side} 파일에 데이터 행이 없습니다 -> 시트(--sheet)·헤더 행(--header-row)을 확인해 주세요"
            )
        processor = HierarchyProcessor(header_row, summary_col)
        records = processor.merge_multiline_records(rows, list_cols=[name for name in headers if name != summary_col])
    except ValueError as exc:
        raise MigrationError(
            f"{side} 파일을 읽지 못했습니다 -> 시트(--sheet)·헤더 행(--header-row)과 겹치는 헤더 이름을 확인해 주세요"
        ) from exc
    if with_hierarchy:
        try:
            records = processor.add_hierarchy_by_indent(records)
        except ValueError as exc:
            if side == "B":  # B 계층은 부모로 짝짓는 데만 쓴다. 못 읽으면 Summary로만 짝짓는다
                return ExportSheet(headers, summary_col, processor._item_id_column(headers), rows, records)
            raise MigrationError(
                f"{side} 파일의 Summary 들여쓰기가 한 번에 두 단계 이상 깊어지는 곳이 있습니다 "
                "-> 그 행의 들여쓰기를 고쳐 주세요"
            ) from exc
    spaces = count_space_summaries(path, sheet, header_row, headers.index(summary_col)) if with_hierarchy else 0
    return ExportSheet(headers, summary_col, processor._item_id_column(headers), rows, records, spaces)


def plan_output_order(records: pd.DataFrame, actions: dict[int, str]) -> tuple[list[tuple[int, int]], set[int]]:
    """결과 파일의 레코드 순서를 정한다.

    새로 만든 부모 아래의 덮어씀 레코드는 업로드가 거부하므로, 그 블록을 맨 아래로 옮긴다.
    돌려주는 목록은 (row_id, 들여쓰기 감소량)이고, 두 번째 값은 옮긴 블록의 맨 위 row_id 집합이다.
    """
    row_ids = [int(value) for value in records["_row_id"]]
    depth = {row_id: int(value) for row_id, value in zip(row_ids, records["depth"], strict=True)}
    ids = set(row_ids)
    children: dict[int, list[int]] = {row_id: [] for row_id in row_ids}
    roots: list[int] = []
    for row_id, parent in zip(row_ids, records["parent_row_id"], strict=True):
        # 부모가 없거나 파일 밖이면 루트로 둔다. 그래야 레코드가 빠지지 않는다.
        if pd.isna(parent) or int(parent) not in ids:
            roots.append(row_id)
        else:
            children[int(parent)].append(row_id)

    order: list[tuple[int, int]] = []
    deferred: list[int] = []
    moved: set[int] = set()

    def emit(row_id: int, shift: int, under_new: bool) -> None:
        if actions[row_id] == ACTION_OVERWRITE and under_new:
            deferred.append(row_id)
            return
        order.append((row_id, shift))
        for child in children[row_id]:
            emit(child, shift, under_new or actions[row_id] == ACTION_CREATE)

    for root in roots:
        emit(root, 0, False)
    while deferred:
        # 옮긴 블록 안에서 또 나온 덮어씀 레코드는 뒤에 붙는다
        row_id = deferred.pop(0)
        moved.add(row_id)
        order.append((row_id, depth[row_id]))
        for child in children[row_id]:
            emit(child, depth[row_id], False)
    return order, moved


VALUE_COMPARE_MAX_DISTINCT = 50
NOTE_MOVED = "B의 지금 위치에 덮어씀(A의 부모가 새 아이템)"
NOTE_NO_SUMMARY = "Summary 없음"
NOTE_MULTI = "여러 값이 값 하나 필드로 감: "
NOTE_B_CHANGED = "B가 바뀜: 이 결정을 다시 확인해 주세요"
NOTE_A_DUP = "A 안에 같은 Summary 여러 건"
NOTE_BY_PARENT = "부모 Summary로 짝지음"
MAX_NOTE_IDS = 10


@dataclass
class FieldDecision:
    a_col: str
    b_col: str | None  # None이면 버린다
    compare: bool
    compared_b_col: str | None
    # 도구가 마지막으로 낸 제안. 현재 값과 다르면 사용자가 고친 것이다. 기본값은 제안 없음(= 고친 것으로 본다)
    suggested_b_col: str | None = None
    suggested_compare: bool = False


@dataclass
class ValueDecision:
    a_col: str
    a_value: str
    new_value: str | None  # None이면 빈칸
    count: int


@dataclass
class MatchDecision:
    a_row: int
    summary: str | None
    b_id: int | None
    action: str
    note: str
    suggested_b_id: int | None = None
    suggested_action: str = ""
    suggested_b_ids: str = ""  # 분석 때 같은 Summary였던 B id 전부. 바뀌면 이어받은 결정을 다시 보게 한다
    a_id: int | None = None  # 사람이 A 아이템을 찾는 데만 쓴다. 결정표에서 다시 읽지 않는다


@dataclass
class Decisions:
    fields: list[FieldDecision]
    values: list[ValueDecision]
    matches: list[MatchDecision]


@dataclass
class AnalyzeStats:
    a_records: int
    b_items: int
    overwrite: int
    create: int
    duplicate: int
    moved: int
    no_summary: int
    fields_kept: int
    fields_dropped: int
    values_to_check: int
    value_columns: int
    multi_value: int
    recheck: int
    child_records: int
    max_depth: int
    space_summaries: int
    b_child_records: int
    parent_paired: int


def b_candidate_headers(b: ExportSheet) -> list[str]:
    return [name for name in b.headers if name != b.id_col and name != b.summary_col]


def _cell_keys(rows: pd.DataFrame, col: str) -> list[str]:
    keys = (value_key(None if pd.isna(value) else value) for value in rows[col])
    return [key for key in keys if key is not None]


def _list_len(value: Any) -> int:
    return len(value) if isinstance(value, list) else 0


def _record_id(sheet: ExportSheet, record: pd.Series) -> int | None:
    """레코드의 id. 없거나 숫자가 아니면 None."""
    if sheet.id_col is None:
        return None
    values = record[sheet.id_col]
    text = HierarchyProcessor._item_id_text(values[0]) if isinstance(values, list) and values else None
    try:
        return int(text) if text is not None else None
    except ValueError:
        return None


def _b_ids_by_summary(b: ExportSheet) -> dict[str, list[int]]:
    ids: dict[str, list[int]] = {}
    for _, record in b.records.iterrows():
        key = value_key(record[b.summary_col])
        item_id = _record_id(b, record)
        if key is not None and item_id is not None:
            ids.setdefault(key, []).append(item_id)
    return ids


def ancestor_keys(sheet: ExportSheet) -> list[list[str | None]]:
    """레코드마다 부모부터 위로 올라가며 Summary 키를 모은다. 계층을 읽지 않았으면 모두 빈 목록이다."""
    keys = [value_key(value) for value in sheet.records[sheet.summary_col]]
    if "parent_row_id" not in sheet.records:
        return [[] for _ in keys]
    chains: list[list[str | None]] = []
    for parent in sheet.records["parent_row_id"]:
        p = None if ExcelReader.is_blank(parent) else int(parent)  # 부모는 늘 앞에 있다
        chains.append([] if p is None else [keys[p], *chains[p]])
    return chains


def common_parents(a_chain: list[str | None], b_chain: list[str | None]) -> int:
    """부모부터 몇 단계 위까지 Summary가 같은지. Summary 없는 조상에서 멈춘다."""
    count = 0
    for a_key, b_key in zip(a_chain, b_chain, strict=False):
        if a_key is None or a_key != b_key:
            break
        count += 1
    return count


def suggest_matches(a: ExportSheet, b: ExportSheet) -> list[tuple[str, int | None, bool]]:
    """A 레코드마다 (제안 처리, 제안 B id, 부모로 짝지었는지).

    - B에 같은 Summary가 없으면 A 안에서 겹쳐도 새로 만든다.
    - A와 B에 하나씩이면 덮어쓴다.
    - 그 밖에는 부모부터 위로 Summary가 가장 많이 같은 짝을 찾는다. 서로가 서로의 유일한 최선(1단계 이상)일 때만
      덮어쓰고, B 후보가 모두 짝지어지면 남은 A는 새로 만든다. 나머지는 중복으로 둔다.
    """
    b_by_key: dict[str, list[tuple[int, list[str | None]]]] = {}
    for (_, record), chain in zip(b.records.iterrows(), ancestor_keys(b), strict=True):
        key = value_key(record[b.summary_col])
        item_id = _record_id(b, record)
        if key is not None and item_id is not None:
            b_by_key.setdefault(key, []).append((item_id, chain))
    a_chains = ancestor_keys(a)
    a_by_key: dict[str, list[int]] = {}
    for position, value in enumerate(a.records[a.summary_col]):
        if (key := value_key(value)) is not None:
            a_by_key.setdefault(key, []).append(position)

    def only_best(scores: list[tuple[int, int]]) -> int | None:
        top = max(score for score, _ in scores)
        best = [index for score, index in scores if score == top]
        return best[0] if top >= 1 and len(best) == 1 else None

    result: list[tuple[str, int | None, bool]] = [(ACTION_CREATE, None, False)] * len(a.records)
    for key, positions in a_by_key.items():
        candidates = b_by_key.get(key, [])
        if not candidates:
            continue
        if len(positions) == 1 and len(candidates) == 1:
            result[positions[0]] = (ACTION_OVERWRITE, candidates[0][0], False)
            continue
        score = {
            (i, j): common_parents(a_chains[i], chain) for i in positions for j, (_, chain) in enumerate(candidates)
        }
        a_best = {i: only_best([(score[i, j], j) for j in range(len(candidates))]) for i in positions}
        b_best = {j: only_best([(score[i, j], i) for i in positions]) for j in range(len(candidates))}
        paired = {i: j for i, j in a_best.items() if j is not None and b_best[j] == i}
        for i in positions:
            if i in paired:
                result[i] = (ACTION_OVERWRITE, candidates[paired[i]][0], True)
            elif len(paired) < len(candidates):
                result[i] = (ACTION_DUPLICATE, None, False)
    return result


def analyze(a: ExportSheet, b: ExportSheet, previous: Decisions | None = None) -> tuple[Decisions, AnalyzeStats]:
    """A와 B로 결정표 초안을 만든다. previous가 있으면 사용자가 고친 결정을 이어받는다."""
    previous = previous or Decisions([], [], [])
    prev_fields = {f.a_col: f for f in previous.fields}
    prev_values = {(v.a_col, v.a_value): v for v in previous.values}
    prev_matches = {(m.a_row, m.summary): m for m in previous.matches}

    candidates = b_candidate_headers(b)
    fields: list[FieldDecision] = []
    values: list[ValueDecision] = []
    multi_cols: dict[int, list[str]] = {}
    for a_col in (name for name in a.headers if name != a.id_col and name != a.summary_col):
        old = prev_fields.get(a_col)
        a_keys = Counter(_cell_keys(a.rows, a_col))
        suggested_b: str | None = None
        if a_col.casefold() != "parent":
            suggested_b = next((name for name in candidates if name.casefold() == a_col.casefold()), None)
        suggested_compare = (
            suggested_b is not None
            and len(set(a_keys) | set(_cell_keys(b.rows, suggested_b))) <= VALUE_COMPARE_MAX_DISTINCT
        )
        if old is not None and (old.b_col, old.compare) != (old.suggested_b_col, old.suggested_compare):
            b_col, compare = old.b_col, old.compare and old.b_col is not None  # 사용자가 고친 결정
        else:
            b_col, compare = suggested_b, suggested_compare
        # 사용자가 결정표에 적은 B 열이 B에 없으면 값은 그대로 두고 비교·경고만 건너뛴다
        known = b_col in candidates
        b_keys = set(_cell_keys(b.rows, b_col)) if known and b_col is not None else set()
        field = FieldDecision(
            a_col, b_col, compare, b_col if compare and known else None, suggested_b, suggested_compare
        )
        fields.append(field)
        if compare and known:
            for a_value, count in a_keys.items():
                if a_value in b_keys:
                    continue
                new_value: str | None = a_value
                before = prev_values.get((a_col, a_value))
                if before is not None and old is not None and old.compared_b_col == b_col:
                    new_value = before.new_value
                values.append(ValueDecision(a_col, a_value, new_value, count))
        if known and b_col is not None and "." not in a_col:
            b_lens = [_list_len(v) for v in b.records[b_col]]
            if max(b_lens, default=0) == 1:
                for row_id, value in zip(a.records["_row_id"], a.records[a_col], strict=True):
                    if _list_len(value) >= 2:
                        multi_cols.setdefault(int(row_id), []).append(a_col)

    b_ids = _b_ids_by_summary(b)
    a_keys_per_record = [value_key(value) for value in a.records[a.summary_col]]
    a_key_counts = Counter(key for key in a_keys_per_record if key is not None)
    suggestions = suggest_matches(a, b)
    matches: list[MatchDecision] = []
    recheck = 0
    parent_paired = 0
    for (_, record), key, (suggested_action, suggested_id, by_parent) in zip(
        a.records.iterrows(), a_keys_per_record, suggestions, strict=True
    ):
        a_row = int(record["_start_excel_row"])
        found = b_ids.get(key, []) if key is not None else []
        notes: list[str] = []
        if key is None:
            notes.append(NOTE_NO_SUMMARY)
        if by_parent:
            notes.append(NOTE_BY_PARENT)
        if suggested_action == ACTION_DUPLICATE and key is not None and a_key_counts[key] >= 2:
            notes.append(NOTE_A_DUP)
        if len(found) >= 2 and not by_parent:  # 부모로 짝지었으면 후보 목록은 필요 없다
            rest = f" 외 {len(found) - MAX_NOTE_IDS}" if len(found) > MAX_NOTE_IDS else ""
            notes.append(f"B에 같은 Summary 여러 건: {', '.join(map(str, found[:MAX_NOTE_IDS]))}{rest}")
        b_id, action = suggested_id, suggested_action
        found_text = ", ".join(map(str, found))
        prev = prev_matches.get((a_row, key))
        if prev is not None and (prev.b_id, prev.action) != (prev.suggested_b_id, prev.suggested_action):
            b_id, action = prev.b_id, prev.action  # 사용자가 고친 결정
            # 중복을 정해 둔 뒤 B에 같은 Summary가 생기면 제안은 그대로 중복이므로 후보 id까지 비교한다
            if (suggested_id, suggested_action, found_text) != (
                prev.suggested_b_id,
                prev.suggested_action,
                prev.suggested_b_ids,
            ):
                notes.append(NOTE_B_CHANGED)
                recheck += 1
        parent_paired += by_parent and (b_id, action) == (suggested_id, suggested_action)
        matches.append(
            MatchDecision(
                a_row,
                key,
                b_id,
                action,
                " / ".join(notes),
                suggested_id,
                suggested_action,
                found_text,
                _record_id(a, record),
            )
        )

    row_ids = [int(value) for value in a.records["_row_id"]]
    _, moved = plan_output_order(a.records, {row_id: m.action for row_id, m in zip(row_ids, matches, strict=True)})
    for row_id, match in zip(row_ids, matches, strict=True):
        notes = [match.note] if match.note else []
        if row_id in multi_cols:
            notes.append(NOTE_MULTI + ", ".join(multi_cols[row_id]))
        if row_id in moved:
            notes.append(NOTE_MOVED)
        match.note = " / ".join(notes)

    actions = Counter(m.action for m in matches)
    stats = AnalyzeStats(
        a_records=len(a.records),
        b_items=len(b.records),
        overwrite=actions[ACTION_OVERWRITE],
        create=actions[ACTION_CREATE],
        duplicate=actions[ACTION_DUPLICATE],
        moved=len(moved),
        no_summary=sum(1 for key in a_keys_per_record if key is None),
        fields_kept=sum(1 for f in fields if f.b_col is not None),
        fields_dropped=sum(1 for f in fields if f.b_col is None),
        values_to_check=len(values),
        value_columns=len({v.a_col for v in values}),
        multi_value=len(multi_cols),
        recheck=recheck,
        child_records=int(a.records["parent_row_id"].notna().sum()),
        max_depth=int(a.records["depth"].max()) if len(a.records) else 0,
        space_summaries=a.space_summaries,
        b_child_records=int(b.records["parent_row_id"].notna().sum()) if "parent_row_id" in b.records else 0,
        parent_paired=parent_paired,
    )
    return Decisions(fields, values, matches), stats


SHEET_FIELDS = "필드"
SHEET_VALUES = "값"
SHEET_MATCHES = "매칭"
SHEET_LISTS = "_목록"
FIELD_HEADERS = ["A 열", "B 열", "값 비교", "비교한 B 열", "제안 B 열", "제안 값 비교"]
VALUE_HEADERS = ["A 열", "A 값", "바꿀 값", "건수"]
MATCH_HEADERS = ["A 행", "A Summary", "B id", "처리", "비고", "제안 B id", "제안 처리", "B 후보 id"]
# 맨 뒤의 보기용 열. MATCH_HEADERS까지만 읽으므로 이 열이 없는 예전 결정표도 읽힌다
A_ID_HEADER = "A id"
EDIT_FILL = PatternFill("solid", fgColor="FFF2CC")
BAD_FORMAT = (
    "결정표 양식이 맞지 않습니다 -> 중간에 빈 행이나 지운 칸이 있는지 확인해 주세요. "
    "고칠 수 없으면 결정표를 지우고 analyze를 다시 돌려 주세요"
)


def decision_path(a_path: Path) -> Path:
    return a_path.with_name(f"{a_path.stem}_결정표.xlsx")


def upload_path(a_path: Path) -> Path:
    return a_path.with_name(f"{a_path.stem}_B업로드.xlsx")


def write_decisions(path: Path, decisions: Decisions, b: ExportSheet) -> None:
    """결정표를 쓴다. 임시 파일에 쓴 뒤 바꿔 치기 때문에 쓰는 도중 실패해도 기존 파일은 남는다."""
    workbook = Workbook()
    fields_ws = workbook.active
    assert fields_ws is not None
    fields_ws.title = SHEET_FIELDS
    values_ws = workbook.create_sheet(SHEET_VALUES)
    matches_ws = workbook.create_sheet(SHEET_MATCHES)
    lists_ws = workbook.create_sheet(SHEET_LISTS)
    lists_ws.sheet_state = "hidden"

    def put(ws: Any, row: int, col: int, value: Any, edit: bool = False) -> None:
        cell = ws.cell(row=row, column=col, value=value)
        if isinstance(value, str):
            cell.data_type = "s"  # '='로 시작해도 수식이 되지 않게
        if edit:
            cell.fill = EDIT_FILL

    candidates = b_candidate_headers(b)
    for i, name in enumerate(candidates, start=2):
        put(lists_ws, i, 1, name)
    list_col: dict[str, str] = {}
    for field in decisions.fields:
        col = field.compared_b_col
        if col is None or col in list_col:
            continue
        index = len(list_col) + 2
        keys = list(dict.fromkeys(_cell_keys(b.rows, col)))
        put(lists_ws, 1, index, col)
        for i, key in enumerate(keys, start=2):
            put(lists_ws, i, index, key)
        # 값이 없는 열은 드롭다운을 만들지 않는다
        if keys:
            list_col[col] = f"'{SHEET_LISTS}'!${get_column_letter(index)}$2:${get_column_letter(index)}${len(keys) + 1}"
    put(lists_ws, 1, 1, "B 후보 열")

    for ws, headers in ((fields_ws, FIELD_HEADERS), (values_ws, VALUE_HEADERS), (matches_ws, MATCH_HEADERS)):
        for i, name in enumerate(headers, start=1):
            put(ws, 1, i, name)
    put(matches_ws, 1, len(MATCH_HEADERS) + 1, A_ID_HEADER)

    for r, f in enumerate(decisions.fields, start=2):
        put(fields_ws, r, 1, f.a_col)
        put(fields_ws, r, 2, f.b_col, edit=True)
        put(fields_ws, r, 3, "예" if f.compare else "아니오", edit=True)
        put(fields_ws, r, 4, f.compared_b_col)
        put(fields_ws, r, 5, f.suggested_b_col)
        put(fields_ws, r, 6, "예" if f.suggested_compare else "아니오")
    for col in "DEF":
        fields_ws.column_dimensions[col].hidden = True
    if candidates:
        b_list = DataValidation(
            type="list",
            formula1=f"'{SHEET_LISTS}'!$A$2:$A${len(candidates) + 1}",
            showErrorMessage=True,
            allow_blank=True,  # 빈칸은 그 열을 버린다는 뜻
        )
        b_list.add(f"B2:B{max(len(decisions.fields) + 1, 2)}")
        fields_ws.add_data_validation(b_list)
    compare_list = DataValidation(type="list", formula1='"예,아니오"', showErrorMessage=True)
    compare_list.add(f"C2:C{max(len(decisions.fields) + 1, 2)}")
    fields_ws.add_data_validation(compare_list)

    compared_of = {f.a_col: f.compared_b_col for f in decisions.fields}
    by_list: dict[str, DataValidation] = {}
    for r, v in enumerate(decisions.values, start=2):
        put(values_ws, r, 1, v.a_col)
        put(values_ws, r, 2, v.a_value)
        put(values_ws, r, 3, v.new_value, edit=True)
        put(values_ws, r, 4, v.count)
        b_col = compared_of.get(v.a_col)
        if b_col in list_col:
            if b_col not in by_list:
                # 목록 밖 값도 적을 수 있게 오류 메시지를 끈다
                by_list[b_col] = DataValidation(type="list", formula1=list_col[b_col], showErrorMessage=False)
                values_ws.add_data_validation(by_list[b_col])
            by_list[b_col].add(f"C{r}")

    for r, m in enumerate(decisions.matches, start=2):
        put(matches_ws, r, 1, m.a_row)
        put(matches_ws, r, 2, m.summary)
        put(matches_ws, r, 3, m.b_id, edit=True)
        put(matches_ws, r, 4, m.action, edit=True)
        put(matches_ws, r, 5, m.note)
        put(matches_ws, r, 6, m.suggested_b_id)
        put(matches_ws, r, 7, m.suggested_action or None)
        put(matches_ws, r, 8, m.suggested_b_ids or None)
        put(matches_ws, r, 9, m.a_id)
    for col in "FG":
        matches_ws.column_dimensions[col].hidden = True
    action_list = DataValidation(
        type="list", formula1=f'"{ACTION_OVERWRITE},{ACTION_CREATE},{ACTION_DUPLICATE}"', showErrorMessage=True
    )
    action_list.add(f"D2:D{max(len(decisions.matches) + 1, 2)}")
    matches_ws.add_data_validation(action_list)

    _save_workbook(workbook, path)


def _save_workbook(workbook: Workbook, path: Path) -> None:
    """임시 파일에 쓴 뒤 바꿔 치기 때문에 쓰는 도중 실패해도 기존 파일은 남는다."""
    temp = path.with_name(f"{path.name}.tmp")
    try:
        workbook.save(temp)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _id_or_none(cell: Any) -> int | None:
    text = HierarchyProcessor._item_id_text(cell)
    return int(text) if text is not None and text.isdigit() else None


def read_decisions(path: Path) -> Decisions:
    """결정표를 읽는다. 목록 i번째가 시트 i+2행이다."""
    try:
        with readable_xlsx(path, "결정표") as plain:
            workbook = load_workbook(plain, data_only=True)
    except (
        KeyError,
        ValueError,
        zipfile.BadZipFile,
        InvalidFileException,
    ) as exc:  # PermissionError 등은 그대로 올린다
        raise MigrationError(BAD_FORMAT) from exc

    def rows(name: str, headers: list[str]) -> list[tuple[Any, ...]]:
        if name not in workbook.sheetnames:
            raise MigrationError(BAD_FORMAT)
        sheet = workbook[name]
        width = len(headers)
        first = [cell.value for cell in sheet[1][:width]]
        if first != headers:
            raise MigrationError(BAD_FORMAT)
        data = list(sheet.iter_rows(min_row=2, max_col=width, values_only=True))
        # Excel이 서식만 남겨 둔 끝의 빈 행은 버린다. 중간의 빈 행은 아래 검사에서 걸린다
        while data and all(cell is None for cell in data[-1]):
            data.pop()
        if any(value_key(row[0]) is None for row in data):
            raise MigrationError(BAD_FORMAT)
        return data

    try:
        fields = [
            FieldDecision(
                str(r[0]),
                value_key(r[1]),
                value_key(r[2]) == "예",
                value_key(r[3]),
                value_key(r[4]),
                value_key(r[5]) == "예",
            )
            for r in rows(SHEET_FIELDS, FIELD_HEADERS)
        ]
        values = [
            ValueDecision(str(r[0]), value_key(r[1]) or "", value_key(r[2]), int(r[3] or 0))
            for r in rows(SHEET_VALUES, VALUE_HEADERS)
        ]
        matches = []
        for r in rows(SHEET_MATCHES, MATCH_HEADERS):
            matches.append(
                MatchDecision(
                    int(r[0]),
                    value_key(r[1]),
                    _id_or_none(r[2]),
                    (value_key(r[3]) or ""),
                    str(r[4] or ""),
                    _id_or_none(r[5]),
                    value_key(r[6]) or "",
                    str(r[7] or ""),
                )
            )
    except (TypeError, ValueError) as exc:
        raise MigrationError(BAD_FORMAT) from exc
    return Decisions(fields, values, matches)


FIELD_UNKNOWN_B = "필드: B 파일에 없는 B 열 이름"
FIELD_DUP_B = "필드: 두 A 열이 같은 B 열을 가리킴"
FIELD_STALE = "필드: 값 비교 뒤 B 열이 바뀜 -> analyze를 다시 돌려 주세요"
FIELD_A_CHANGED = "필드: A 파일 열과 맞지 않음 -> analyze를 다시 돌려 주세요"
MATCH_STALE = "매칭: A 파일 레코드와 맞지 않음 -> analyze를 다시 돌려 주세요"
MATCH_DUP = "매칭: 중복이 남음 -> B id와 덮어씀, 또는 새로 만듦으로 바꿔 주세요"
MATCH_NO_ID = "매칭: 덮어씀인데 B id가 비었거나 B 파일에 없음"
MATCH_SAME_ID = "매칭: 같은 B id를 두 레코드가 씀"
MATCH_BAD_ACTION = "매칭: 처리 칸이 덮어씀·새로 만듦·중복이 아님"
MATCH_NO_SUMMARY = "매칭: Summary 없는 레코드 -> A에서 채운 뒤 analyze를 다시 돌려 주세요"


@dataclass(frozen=True)
class Problem:
    kind: str
    sheet: str
    row: int  # 결정표 행 번호, 시트 전체 문제면 1


def check_decisions(decisions: Decisions, a: ExportSheet, b: ExportSheet) -> list[Problem]:
    """변환 전에 결정표를 검사한다. 필드 시트 문제가 먼저, 시트 안에서는 전체 문제, 행 순서다."""
    problems: list[Problem] = []

    a_cols = Counter(name for name in a.headers if name != a.id_col and name != a.summary_col)
    if Counter(f.a_col for f in decisions.fields) != a_cols:
        problems.append(Problem(FIELD_A_CHANGED, SHEET_FIELDS, 1))
    candidates = set(b_candidate_headers(b))
    b_count = Counter(f.b_col.casefold() for f in decisions.fields if f.b_col is not None)
    for index, field in enumerate(decisions.fields):
        row = index + 2
        if field.b_col is not None and field.b_col not in candidates:
            problems.append(Problem(FIELD_UNKNOWN_B, SHEET_FIELDS, row))
        if field.b_col is not None and b_count[field.b_col.casefold()] >= 2:
            problems.append(Problem(FIELD_DUP_B, SHEET_FIELDS, row))
        if field.compare and field.b_col != field.compared_b_col:
            problems.append(Problem(FIELD_STALE, SHEET_FIELDS, row))

    a_records = Counter(
        (int(row), value_key(summary))
        for row, summary in zip(a.records["_start_excel_row"], a.records[a.summary_col], strict=True)
    )
    if Counter((m.a_row, m.summary) for m in decisions.matches) != a_records:
        problems.append(Problem(MATCH_STALE, SHEET_MATCHES, 1))
    b_ids = {item_id for _, record in b.records.iterrows() if (item_id := _record_id(b, record)) is not None}
    used = Counter(m.b_id for m in decisions.matches if m.action == ACTION_OVERWRITE and m.b_id is not None)
    for index, match in enumerate(decisions.matches):
        row = index + 2
        if match.action not in (ACTION_OVERWRITE, ACTION_CREATE, ACTION_DUPLICATE):
            problems.append(Problem(MATCH_BAD_ACTION, SHEET_MATCHES, row))
        if match.action == ACTION_DUPLICATE:
            problems.append(Problem(MATCH_DUP, SHEET_MATCHES, row))
        if match.action == ACTION_OVERWRITE and (match.b_id is None or match.b_id not in b_ids):
            problems.append(Problem(MATCH_NO_ID, SHEET_MATCHES, row))
        if match.summary is None:
            problems.append(Problem(MATCH_NO_SUMMARY, SHEET_MATCHES, row))
        if match.action == ACTION_OVERWRITE and match.b_id is not None and used[match.b_id] >= 2:
            problems.append(Problem(MATCH_SAME_ID, SHEET_MATCHES, row))
    return problems


@dataclass
class ConvertStats:
    overwrite: int
    create: int
    moved: int
    columns_kept: int
    columns_dropped: int
    replaced_cells: int
    blanked_cells: int


def write_upload_file(
    a_path: Path,
    a: ExportSheet,
    b: ExportSheet,
    decisions: Decisions,
    out_path: Path,
    *,
    sheet: str | int,
    header_row: int,
) -> ConvertStats:
    """결정표대로 A의 행을 B 업로드용 Excel로 옮겨 쓴다. 검사를 통과한 결정만 받는다고 본다."""
    field_of = {f.a_col: f for f in decisions.fields}
    new_values = {(v.a_col, v.a_value): v.new_value for v in decisions.values}
    match_of = {m.a_row: m for m in decisions.matches}
    row_ids = [int(value) for value in a.records["_row_id"]]
    start_rows = [int(value) for value in a.records["_start_excel_row"]]
    end_rows = [int(value) for value in a.records["_end_excel_row"]]
    match_by_id = {row_id: match_of[start] for row_id, start in zip(row_ids, start_rows, strict=True)}
    span = {row_id: (start, end) for row_id, start, end in zip(row_ids, start_rows, end_rows, strict=True)}
    kept_rows = {int(value) for value in a.rows["_excel_row"]}
    order, moved = plan_output_order(a.records, {row_id: m.action for row_id, m in match_by_id.items()})

    # 출력 열: (A 열 번호 또는 None=끼워 넣은 id, 출력 헤더, 값 비교 여부). A 열 번호는 헤더 순서 + 1이다.
    columns: list[tuple[int | None, str, str | None]] = []
    if a.id_col is None:
        columns.append((None, "id", None))
    for index, name in enumerate(a.headers, start=1):
        if name == a.id_col:
            columns.append((index, "id", None))
        elif name == a.summary_col:
            columns.append((index, b.summary_col, None))
        elif (field := field_of[name]).b_col is not None:
            columns.append((index, field.b_col, name if field.compare else None))
    summary_index = a.headers.index(a.summary_col) + 1
    id_index = a.headers.index(a.id_col) + 1 if a.id_col is not None else None
    others = [name for name in a.headers if name != a.id_col and name != a.summary_col]
    kept = sum(1 for name in others if field_of[name].b_col is not None)

    source = load_workbook(a_path, data_only=True)
    try:
        source_ws = ExcelReader._resolve_openpyxl_sheet(source, sheet)
        out = Workbook()
        out_ws = out.active
        assert out_ws is not None
        out_ws.title = source_ws.title

        def put(row: int, col: int, value: Any, origin: Any) -> None:
            cell = out_ws.cell(row=row, column=col, value=value)
            if isinstance(value, str):
                cell.data_type = "s"  # '='로 시작해도 수식이 되지 않게
            if origin is not None:
                for attr in ("font", "fill", "border", "alignment", "number_format", "protection"):
                    setattr(cell, attr, copy(getattr(origin, attr)))

        for out_col, (a_col, header, _) in enumerate(columns, start=1):
            origin = source_ws.cell(row=header_row, column=a_col) if a_col is not None else None
            put(1, out_col, header, origin)
            if a_col is not None:
                width = source_ws.column_dimensions[get_column_letter(a_col)].width
                if width:
                    out_ws.column_dimensions[get_column_letter(out_col)].width = width

        replaced = blanked = 0
        out_row = 1
        for row_id, shift in order:
            start, end = span[row_id]
            match = match_by_id[row_id]
            first = True
            for excel_row in range(start, end + 1):
                if excel_row not in kept_rows:
                    continue
                out_row += 1
                for out_col, (a_col, _, compared) in enumerate(columns, start=1):
                    origin = source_ws.cell(row=excel_row, column=a_col) if a_col is not None else None
                    value = origin.value if origin is not None else None
                    if a_col == id_index or a_col is None:
                        value = match.b_id if first and match.action == ACTION_OVERWRITE else None
                    elif compared is not None and (key := value_key(value)) and (compared, key) in new_values:
                        new_value = new_values[(compared, key)]
                        if new_value is None:
                            blanked += 1
                            value = None
                        elif new_value != key:
                            replaced += 1
                            value = new_value
                    put(out_row, out_col, value, origin)
                    if shift and a_col == summary_index and origin is not None:
                        alignment = copy(origin.alignment)
                        alignment.indent = max(0, int(alignment.indent) - shift)
                        out_ws.cell(row=out_row, column=out_col).alignment = alignment
                first = False
        _save_workbook(out, out_path)
    finally:
        source.close()

    actions = Counter(m.action for m in match_by_id.values())
    return ConvertStats(
        overwrite=actions[ACTION_OVERWRITE],
        create=actions[ACTION_CREATE],
        moved=len(moved),
        columns_kept=kept,
        columns_dropped=len(others) - kept,
        replaced_cells=replaced,
        blanked_cells=blanked,
    )


LOG_NAME = "migrate_tracker_items.log"


def write_log() -> None:
    """처리 중인 예외의 원문을 %TEMP%의 로그 파일에 쓴다. 화면에는 찍지 않는다."""
    with contextlib.suppress(OSError):
        (Path(tempfile.gettempdir()) / LOG_NAME).write_text(traceback.format_exc(), encoding="utf-8")

NO_DECISIONS = "결정표가 없습니다 -> analyze를 먼저 돌려 주세요"
MAX_STOP_KINDS = 10
MAX_STOP_ROWS = 5


def clear_screen() -> None:
    os.system("cls" if os.name == "nt" else "clear")


def load_export(path: Path, side: str, sheet: str | int, header_row: int, summary_col: str | None) -> ExportSheet:
    if not path.is_file():
        raise MigrationError(f"{side} 파일을 찾지 못했습니다 -> 경로를 확인해 주세요")
    try:
        export = read_export(
            path,
            side=side,
            sheet=sheet,
            header_row=header_row,
            summary_col=summary_col,
            with_hierarchy=True,  # B 계층은 부모로 짝짓는 데 쓴다
        )
    except zipfile.BadZipFile as exc:
        raise MigrationError(f"{side} 파일을 열지 못했습니다 -> Excel에서 .xlsx로 다시 저장해 주세요") from exc
    if side == "B" and export.id_col is None:
        raise MigrationError("B 파일에 id 열이 없습니다 -> ID 열을 넣어 다시 내보내 주세요")
    return export


def moved_text(moved: int) -> str:
    return f" (그중 위치 유지로 옮김 {moved})" if moved else ""


def run_analyze(a_path: Path, a: ExportSheet, b: ExportSheet) -> None:
    out_path = decision_path(a_path)
    previous = read_decisions(out_path) if out_path.exists() else None
    decisions, s = analyze(a, b, previous)
    write_decisions(out_path, decisions, b)
    print(f"[분석] A 레코드 {s.a_records}건 / B 아이템 {s.b_items}건")
    print(
        f"  계층: A 하위 레코드 {s.child_records}건 (가장 깊은 단계 {s.max_depth}), "
        f"B 하위 아이템 {s.b_child_records}건"
    )
    details = [f"부모로 짝지음 {s.parent_paired}"] if s.parent_paired else []
    details += [f"위치 유지로 옮김 {s.moved}"] if s.moved else []
    detail = f" (그중 {', '.join(details)})" if details else ""
    print(f"  매칭: 덮어씀 {s.overwrite}{detail}, 새로 만듦 {s.create}, 중복 {s.duplicate}")
    print(f"  필드: 옮김 {s.fields_kept}, 버림 {s.fields_dropped}")
    print(f"  값: 확인할 값 {s.values_to_check}개 (열 {s.value_columns}개)")
    if s.no_summary:
        print(f"  경고: Summary 없는 레코드 {s.no_summary}건")
    if s.space_summaries:
        print(f"  경고: Summary 앞 공백 {s.space_summaries}건 -> 계층은 셀 들여쓰기 서식으로만 읽습니다")
    if s.multi_value:
        print(f"  경고: 여러 값이 값 하나 필드로 감 {s.multi_value}건")
    if s.recheck:
        print(f"  경고: B가 바뀌어 다시 확인할 매칭 {s.recheck}건")
    print("결정표를 A 파일과 같은 폴더에 만들었습니다.")
    if s.duplicate:
        print(f"먼저 매칭 시트의 중복 {s.duplicate}건을 정해 주세요.")
    print("다음: 결정표의 노란 칸을 확인하고 convert를 돌려 주세요.")


def run_convert(
    a_path: Path,
    a_source: Path,
    a: ExportSheet,
    b: ExportSheet,
    decisions: Decisions,
    sheet: str | int,
    header_row: int,
) -> int:
    """a_source는 A 칸을 읽을 파일이다. DRM 문서면 Excel로 옮긴 임시 사본이고, 결과는 a_path 옆에 쓴다."""
    problems = check_decisions(decisions, a, b)
    if problems:
        print(f"[변환 멈춤] 결정표에서 고칠 곳 {len(problems)}건")
        kinds = list(dict.fromkeys(p.kind for p in problems))[:MAX_STOP_KINDS]
        for kind in kinds:
            same = [p for p in problems if p.kind == kind]
            if same[0].row == 1:
                where = "시트 전체"
            else:
                rows = ", ".join(str(p.row) for p in same[:MAX_STOP_ROWS])
                rest = f" 외 {len(same) - MAX_STOP_ROWS}" if len(same) > MAX_STOP_ROWS else ""
                where = f"행 {rows}{rest}"
            print(f"  {kind}: {len(same)}건 ({where})")
        print("결정표를 고친 뒤 convert를 다시 돌려 주세요.")
        return 1
    s = write_upload_file(a_source, a, b, decisions, upload_path(a_path), sheet=sheet, header_row=header_row)
    print(f"[변환] 덮어씀 {s.overwrite}{moved_text(s.moved)}, 새로 만듦 {s.create}")
    print(
        f"  열: 옮김 {s.columns_kept}, 버림 {s.columns_dropped} / "
        f"값: 바꾼 칸 {s.replaced_cells}, 비운 칸 {s.blanked_cells}"
    )
    print("B 업로드 파일을 A 파일과 같은 폴더에 만들었습니다. 헤더 행은 1입니다.")
    print("다음: 배치 작업의 혼합 처리로 검증까지 돌려 보세요. 빈칸으로 B 값을 지우는 업로드 옵션은 아직 없습니다.")
    return 0


def run(args: argparse.Namespace) -> int:
    a_path, b_path = Path(args.a_file), Path(args.b_file)
    if args.header_row < 1:
        raise MigrationError("--header-row는 1 이상이어야 합니다 -> 헤더가 있는 행 번호를 적어 주세요")
    sheet: str = args.sheet  # 이름을 먼저, 없으면 순번으로 찾는다(_resolve_openpyxl_sheet)
    if args.command == "convert" and not decision_path(a_path).exists():
        raise MigrationError(NO_DECISIONS)
    with contextlib.ExitStack() as stack:  # DRM 문서의 임시 사본은 명령이 끝날 때까지 둔다
        sources = [
            stack.enter_context(
                readable_xlsx(
                    path, side, indent=True, sheet=sheet, header_row=args.header_row, summary_col=args.summary_column
                )
            )
            for path, side in ((a_path, "A"), (b_path, "B"))
        ]
        a_source, b_source = sources
        a = load_export(a_source, "A", sheet, args.header_row, args.summary_column)
        b = load_export(b_source, "B", sheet, args.header_row, args.summary_column)
        if args.command == "analyze":
            run_analyze(a_path, a, b)
            return 0
        decisions = read_decisions(decision_path(a_path))
        return run_convert(a_path, a_source, a, b, decisions, sheet, args.header_row)


USAGE_ERROR = "명령 형식이 맞지 않습니다 -> 예: analyze A.xlsx B.xlsx (옵션은 -h)"


class QuietArgumentParser(argparse.ArgumentParser):
    """사용자가 친 글자를 되풀이하지 않도록 오류 문구를 고정한다."""

    def error(self, message: str) -> NoReturn:
        raise MigrationError(USAGE_ERROR)


def main(argv: list[str] | None = None) -> int:
    clear_screen()
    parser = QuietArgumentParser(description="트래커 A의 내보내기로 B 업로드 파일을 만든다")
    parser.add_argument("command", choices=["analyze", "convert"])
    parser.add_argument("a_file")
    parser.add_argument("b_file")
    parser.add_argument("--sheet", default="0")
    parser.add_argument("--header-row", type=int, default=1)
    parser.add_argument("--summary-column")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            return run(parser.parse_args(argv))
        except MigrationError as exc:
            print(f"실패: {exc}")
            return 1
        except KeyboardInterrupt:
            print("실패: 중단했습니다 -> 다시 실행해 주세요")
            return 1
        except PermissionError:
            print("실패: 파일이 다른 프로그램에서 열려 있습니다 -> Excel에서 닫고 다시 실행해 주세요")
            return 1
        except Exception as exc:  # 예상 밖 오류: 원문은 로그 파일에만 쓴다
            write_log()
            print(f"실패: 예상하지 못한 오류({type(exc).__name__}) -> 자세한 내용은 %TEMP%\\{LOG_NAME}")
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
