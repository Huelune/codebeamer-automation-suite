"""트래커 A의 내보내기 Excel과 트래커 B의 내보내기 Excel로 B 업로드 파일을 만드는 일회용 스크립트.

화면에는 개수와 정해 둔 안내 문구만 찍는다. 칸 값, 열 이름, 시트 이름, 경로는 찍지 않는다.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
import tempfile
import traceback
import warnings
import zipfile
from collections import Counter
from collections.abc import Iterator
from copy import copy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from typing import NoReturn

import pandas as pd
from openpyxl import Workbook
from openpyxl import load_workbook
from openpyxl.styles import Alignment
from openpyxl.styles import Font
from openpyxl.styles import PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.escape import unescape
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.datavalidation import DataValidation


# 이 파일 위치에서 저장소 루트를 찾는다. 어느 폴더에서 실행해도 같다.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.excel_reader import ExcelReader
from src.hierarchy_processor import HierarchyProcessor


def side_name(side: str) -> str:
    """화면에 찍을 파일 이름표. 결정표는 그대로 쓴다."""
    return {"A": "옮길 트래커(A)", "B": "받을 트래커(B)"}.get(side, side)


class MigrationError(Exception):
    """메시지는 화면에 그대로 찍는 안내다. 칸 값·이름·경로를 넣지 않는다."""


ACTION_OVERWRITE = "덮어씀"
ACTION_CREATE = "새로 만듦"
ACTION_DUPLICATE = "중복"
ACTION_EXCLUDE = "제외"
ACTIONS = (ACTION_OVERWRITE, ACTION_CREATE, ACTION_EXCLUDE, ACTION_DUPLICATE)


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
    "{side} 파일을 Excel로 열지 못했습니다({kind}) -> Excel에서 열어 보고 안 되면 DRM을 풀어 주세요"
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
            raise MigrationError(EXCEL_OPEN_FAILED.format(side=side_name(side), kind=type(exc).__name__)) from exc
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
    name = side_name(side)
    if path.suffix.lower() != ".xlsx":
        raise MigrationError(f"{name} 파일이 .xlsx가 아닙니다 -> Excel에서 .xlsx로 저장해 다시 실행해 주세요")
    try:
        headers = ExcelReader(header_row=header_row).read_headers(str(path), sheet)
        if summary_col is None:
            summary_col = next((name for name in headers if name.casefold() == "summary"), None)
        if summary_col is None:
            raise MigrationError(
                f"{name} 파일에서 Summary 열을 찾지 못했습니다 -> --summary-column으로 열 이름을 지정해 주세요"
            )
        rows = ExcelReader(header_row, summary_col).read_excel(str(path), sheet)
        if rows.empty:
            raise MigrationError(
                f"{name} 파일에 데이터 행이 없습니다 -> 시트(--sheet)·헤더 행(--header-row)을 확인해 주세요"
            )
        processor = HierarchyProcessor(header_row, summary_col)
        records = processor.merge_multiline_records(rows, list_cols=[name for name in headers if name != summary_col])
    except ValueError as exc:
        raise MigrationError(
            f"{name} 파일을 읽지 못했습니다 -> 시트(--sheet)·헤더 행(--header-row)과 겹치는 헤더 이름을 확인해 주세요"
        ) from exc
    if with_hierarchy:
        try:
            records = processor.add_hierarchy_by_indent(records)
        except ValueError as exc:
            if side == "B":  # B 계층은 부모로 짝짓는 데만 쓴다. 못 읽으면 Summary로만 짝짓는다
                return ExportSheet(headers, summary_col, processor._item_id_column(headers), rows, records)
            raise MigrationError(
                f"{name} 파일에 Summary 들여쓰기가 한 번에 두 단계 이상 깊어지는 행이 있습니다 "
                "-> 그 들여쓰기를 고쳐 주세요"
            ) from exc
    spaces = count_space_summaries(path, sheet, header_row, headers.index(summary_col)) if with_hierarchy else 0
    return ExportSheet(headers, summary_col, processor._item_id_column(headers), rows, records, spaces)


def plan_output_order(
    records: pd.DataFrame, actions: dict[int, str], excluded_b_ids: dict[int, int] | None = None
) -> tuple[list[tuple[int, int]], set[int], dict[int, int]]:
    """결과 파일의 레코드 순서를 정한다.

    새로 만든 부모 아래의 덮어씀 레코드는 업로드가 거부하므로, 그 블록을 맨 아래로 옮긴다.
    제외한 레코드는 빼고 하위만 남긴다. 하위의 새 아이템은 제외한 레코드의 B id(excluded_b_ids)가 있으면 그 B 아이템
    아래에 만들도록 맨 아래 최상위 블록으로 옮기고, 없으면 남은 가장 가까운 상위로 올린다.
    돌려주는 값은 (row_id, 들여쓰기 감소량) 목록, 옮긴 덮어씀 블록의 맨 위 row_id 집합, 새 최상위 블록의 부모 B id다.
    """
    b_id_of = excluded_b_ids or {}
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
    b_parents: dict[int, int] = {}

    def emit(row_id: int, shift: int, under_new: bool, b_parent: int | None = None) -> None:
        """b_parent는 바로 위의 제외한 레코드에 대응하는 B id."""
        action = actions[row_id]
        if action == ACTION_EXCLUDE:
            for child in children[row_id]:
                emit(child, shift + 1, under_new, b_id_of.get(row_id, b_parent))
            return
        if action == ACTION_CREATE and b_parent is not None:
            b_parents[row_id] = b_parent
            deferred.append(row_id)
            return
        if action == ACTION_OVERWRITE and under_new:
            moved.add(row_id)
            deferred.append(row_id)
            return
        order.append((row_id, shift))
        for child in children[row_id]:
            emit(child, shift, under_new or action == ACTION_CREATE)

    for root in roots:
        emit(root, 0, False)
    while deferred:
        # 옮긴 블록 안에서 또 나온 옮길 레코드는 뒤에 붙는다
        row_id = deferred.pop(0)
        order.append((row_id, depth[row_id]))
        for child in children[row_id]:
            emit(child, depth[row_id], actions[row_id] == ACTION_CREATE)
    return order, moved, b_parents


VALUE_COMPARE_MAX_DISTINCT = 50
NOTE_MOVED = "덮어쓰지만 B에서의 위치는 그대로임(A에서의 부모는 새로 만드는 아이템이라 그 아래로 옮기지 않음)"
NOTE_NO_SUMMARY = "Summary 없음"
NOTE_MULTI = "값이 여러 개인데 B 필드는 하나만 받는 것으로 보임(그러면 첫 번째 값만 올라감): "
NOTE_B_CHANGED = "이 결정을 한 뒤 B에서 Summary가 같은 아이템이 바뀜 -> 다시 확인해 주세요"
NOTE_UNDECIDED = "Summary가 같은 아이템이 A에 {a}건, B에 {b}건 있고 부모로도 짝을 정하지 못함"
NOTE_B_TAKEN = "Summary가 같은 B 아이템은 모두 다른 A 아이템이 덮어쓰므로 새로 만듦"
NOTE_BY_PARENT = "Summary가 같은 아이템이 여럿이라 부모의 Summary까지 비교해 짝을 정함"
NOTE_LIFTED = "제외해서 하위의 새 아이템이 위 단계로 올라감(B id를 적으면 그 B 아이템 아래에 만듦)"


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
    bad_b_id: bool = False  # B id 칸이 채워져 있지만 숫자 ID 하나가 아니다. 이때 b_id는 None이다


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
    excluded: int
    lifted: int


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


def parent_paths(sheet: ExportSheet) -> list[str]:
    """레코드마다 위에서부터 적은 상위 경로."""
    return [
        " > ".join(key or "(Summary 없음)" for key in reversed(chain)) or "(최상위)" for chain in ancestor_keys(sheet)
    ]


def common_parents(a_chain: list[str | None], b_chain: list[str | None]) -> int:
    """부모부터 몇 단계 위까지 Summary가 같은지. Summary 없는 조상에서 멈춘다."""
    count = 0
    for a_key, b_key in zip(a_chain, b_chain, strict=False):
        if a_key is None or a_key != b_key:
            break
        count += 1
    return count


def multi_value_columns(a: ExportSheet, b: ExportSheet, fields: list[FieldDecision]) -> dict[int, list[str]]:
    """A 레코드(row_id)마다 값이 둘 이상인데 B 내보내기에서는 값이 늘 하나뿐인 A 열."""
    candidates = set(b_candidate_headers(b))
    found: dict[int, list[str]] = {}
    for f in fields:
        if f.b_col is None or f.b_col not in candidates or "." in f.a_col:
            continue
        if max((_list_len(value) for value in b.records[f.b_col]), default=0) != 1:
            continue
        for row_id, value in zip(a.records["_row_id"], a.records[f.a_col], strict=True):
            if _list_len(value) >= 2:
                found.setdefault(int(row_id), []).append(f.a_col)
    return found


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

    # 제외한 레코드에만 있는 값은 확인할 필요가 없다. 값 비교 제안은 제외에 따라 바뀌지 않게 전체로 센다
    excluded_rows = {
        row
        for start, end, summary in zip(
            a.records["_start_excel_row"], a.records["_end_excel_row"], a.records[a.summary_col], strict=True
        )
        if (old_match := prev_matches.get((int(start), value_key(summary)))) and old_match.action == ACTION_EXCLUDE
        for row in range(int(start), int(end) + 1)
    }
    kept_a_rows = a.rows[~a.rows["_excel_row"].isin(excluded_rows)]

    candidates = b_candidate_headers(b)
    fields: list[FieldDecision] = []
    values: list[ValueDecision] = []
    for a_col in (name for name in a.headers if name != a.id_col and name != a.summary_col):
        old = prev_fields.get(a_col)
        a_keys = set(_cell_keys(a.rows, a_col))
        suggested_b: str | None = None
        if a_col.casefold() != "parent":
            suggested_b = next((name for name in candidates if name.casefold() == a_col.casefold()), None)
        suggested_compare = (
            suggested_b is not None
            and len(a_keys | set(_cell_keys(b.rows, suggested_b))) <= VALUE_COMPARE_MAX_DISTINCT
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
            for a_value, count in Counter(_cell_keys(kept_a_rows, a_col)).items():
                if a_value in b_keys:
                    continue
                new_value: str | None = a_value
                before = prev_values.get((a_col, a_value))
                if before is not None and old is not None and old.compared_b_col == b_col:
                    new_value = before.new_value
                values.append(ValueDecision(a_col, a_value, new_value, count))

    multi_cols = multi_value_columns(a, b, fields)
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
        if suggested_action == ACTION_DUPLICATE and key is not None:
            notes.append(NOTE_UNDECIDED.format(a=a_key_counts[key], b=len(found)))
        if suggested_action == ACTION_CREATE and found:
            notes.append(NOTE_B_TAKEN)
        b_id, action = suggested_id, suggested_action
        found_text = ", ".join(map(str, found))
        prev = prev_matches.get((a_row, key))
        if prev is not None and (prev.b_id, prev.action) != (prev.suggested_b_id, prev.suggested_action):
            b_id, action = prev.b_id, prev.action  # 사용자가 고친 결정
            # 중복을 정해 둔 뒤 B에 같은 Summary가 생기면 제안은 그대로 중복이므로 후보 id까지 비교한다
            # 제외는 B와 상관없는 결정이라 다시 묻지 않는다
            if action != ACTION_EXCLUDE and (suggested_id, suggested_action, found_text) != (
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
    match_by_id = dict(zip(row_ids, matches, strict=True))
    _, moved, _ = plan_output_order(a.records, {row_id: m.action for row_id, m in match_by_id.items()})
    multi_cols = {row_id: cols for row_id, cols in multi_cols.items() if match_by_id[row_id].action != ACTION_EXCLUDE}
    # 제외했는데 B id도 없어서, 바로 아래의 새 아이템이 A와 다른 상위로 가는 레코드
    lifted = {
        int(parent)
        for match, parent in zip(matches, a.records["parent_row_id"], strict=True)
        if match.action == ACTION_CREATE
        and not pd.isna(parent)
        and (match_by_id[int(parent)].action, match_by_id[int(parent)].b_id) == (ACTION_EXCLUDE, None)
    }
    for row_id, match in match_by_id.items():
        notes = [match.note] if match.note else []
        if row_id in multi_cols:
            notes.append(NOTE_MULTI + ", ".join(multi_cols[row_id]))
        if row_id in moved:
            notes.append(NOTE_MOVED)
        if row_id in lifted:
            notes.append(NOTE_LIFTED)
        match.note = " / ".join(notes)

    actions = Counter(m.action for m in matches)
    stats = AnalyzeStats(
        a_records=len(a.records),
        b_items=len(b.records),
        overwrite=actions[ACTION_OVERWRITE],
        create=actions[ACTION_CREATE],
        duplicate=actions[ACTION_DUPLICATE],
        moved=len(moved),
        no_summary=sum(1 for m in matches if m.summary is None and m.action != ACTION_EXCLUDE),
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
        excluded=actions[ACTION_EXCLUDE],
        lifted=len(lifted),
    )
    return Decisions(fields, values, matches), stats


# 검토 목록: Codebeamer만 아는 사람이 읽도록 이 도구의 용어(결정표, 처리 칸 등)를 쓰지 않는다
LEVEL_REQUIRED = "필수"
LEVEL_CHECK = "확인 권장"
LEVEL_INFO = "참고"
LEVELS = [LEVEL_REQUIRED, LEVEL_CHECK, LEVEL_INFO]
ITEM_UNDECIDED = "대응 아이템 미확정"
ITEM_NO_SUMMARY = "Summary 없음"
ITEM_B_CHANGED = "B 트래커 변경"
ITEM_MULTI = "단일 값 필드에 여러 값"
ITEM_MOVED = "계층 위치 차이"
ITEM_BY_PARENT = "상위 아이템 기준 대응"
ITEM_LIFTED = "이관 제외로 계층 변경"
ITEM_EXCLUDED = "이관 제외"
VALUE_UNKNOWN = "B에서 쓰지 않는 값"
VALUE_BLANK = "값 비움"
VALUE_REPLACED = "값 바꿈"
VALUE_DROPPED = "이관하지 않는 필드"
VALUE_UNCHECKED = "값 비교 안 함"
# 구분마다 (조치 필요도, 권장 조치)
REVIEW_KINDS = {
    ITEM_UNDECIDED: (
        LEVEL_REQUIRED,
        "관련 B 아이템의 내용과 위치를 비교해 대응하는 B 아이템 ID를 정해 업데이트하거나, 대응하는 아이템이 없으면 "
        "새로 생성하도록 정합니다. 정하기 전에는 업로드 파일을 만들 수 없습니다.",
    ),
    ITEM_NO_SUMMARY: (
        LEVEL_REQUIRED,
        "A 트래커에서 Summary를 입력하고 다시 내보냅니다. Summary가 없으면 업로드 파일을 만들 수 없습니다.",
    ),
    ITEM_B_CHANGED: (
        LEVEL_REQUIRED,
        "관련 B 아이템을 확인합니다. 이 아이템을 앞서 이관해 생성된 B 아이템이 있으면 새로 생성하지 말고 그 B 아이템 "
        "ID로 업데이트해야 같은 아이템이 두 번 생성되지 않습니다.",
    ),
    ITEM_MULTI: (
        LEVEL_CHECK,
        "B 트래커의 필드 설정에서 여러 값 허용(Multiple) 여부를 확인합니다. 여러 값을 받는 필드라면 그대로 둡니다. 값 "
        "하나만 받는 필드라면 첫 번째 값만 이관되고 나머지는 오류 표시 없이 빠지므로, A 내보내기 파일에서 남길 값만 "
        "두거나 B 필드가 여러 값을 받도록 바꿉니다.",
    ),
    ITEM_MOVED: (
        LEVEL_CHECK,
        "A 트래커와 같은 계층이 필요하면 업로드 후 Codebeamer에서 이 아이템을 새로 생성된 상위 아이템 아래로 옮깁니다.",
    ),
    ITEM_BY_PARENT: (LEVEL_INFO, "일부를 골라 대응이 맞는지 확인합니다."),
    ITEM_LIFTED: (
        LEVEL_CHECK,
        "하위 아이템이 들어갈 기존 B 아이템이 있으면 그 ID를 정해 그 아래에 생성하게 합니다. A 트래커와 같은 계층이 "
        "필요하면 이 아이템도 이관합니다.",
    ),
    ITEM_EXCLUDED: (LEVEL_INFO, "이관 대상이 아닌지 확인합니다."),
    VALUE_UNKNOWN: (
        LEVEL_CHECK,
        "B 필드의 옵션 목록을 확인합니다. 같은 이름의 옵션이 있으면 그대로 두고, 이름이 다르면 B 옵션 이름으로 "
        "바꾸고, 없으면 B 필드에 옵션을 추가하거나 다른 옵션으로 바꿉니다.",
    ),
    VALUE_BLANK: (LEVEL_CHECK, "비워도 되는 값인지 확인합니다."),
    VALUE_REPLACED: (LEVEL_INFO, "바꾼 값이 맞는지 확인합니다."),
    VALUE_DROPPED: (
        LEVEL_CHECK,
        "필요한 필드라면 B 트래커에 필드를 추가하거나, 이 값을 받을 B 필드를 정합니다.",
    ),
    VALUE_UNCHECKED: (LEVEL_INFO, "선택 필드라면 업로드 검증 결과에서 옵션 오류가 없는지 확인합니다."),
}
VALUE_DETAILS = {
    VALUE_UNKNOWN: (
        "B 트래커 내보내기에는 이 필드에 이 값을 쓰는 아이템이 없습니다. 선택 필드(Choice)라면 B 필드의 옵션 목록에 "
        "같은 이름의 옵션이 없을 때 업로드 검증에서 오류가 납니다. 텍스트 필드라면 그대로 이관됩니다."
    ),
    VALUE_BLANK: (
        "이관할 때 이 값을 비웁니다. 새로 생성하는 아이템은 이 필드가 빈 채로 생성되고, 기존 B 아이템을 업데이트할 "
        "때 B의 값을 지우는지는 업로드 설정에 따릅니다."
    ),
    VALUE_REPLACED: "이관할 때 A 값을 이관 값으로 바꿉니다.",
    VALUE_DROPPED: "이 필드에 대응하는 B 필드를 정하지 않아 값이 이관되지 않습니다.",
    VALUE_UNCHECKED: (
        "값의 종류가 많거나 비교하지 않도록 정해, B 트래커 내보내기의 값과 비교하지 않았습니다. 선택 필드라면 B "
        "옵션 목록에 없는 값이 있을 수 있습니다."
    ),
}
MAX_REVIEW_IDS = 2000  # Excel 칸 하나에는 32,767자까지 들어간다


@dataclass(frozen=True)
class ItemReview:
    a_id: int | None
    a_row: int
    summary: str | None
    path: str
    kind: str
    detail: str
    b_ids: str

    @property
    def level(self) -> str:
        return REVIEW_KINDS[self.kind][0]

    @property
    def todo(self) -> str:
        return REVIEW_KINDS[self.kind][1]


@dataclass(frozen=True)
class ValueReview:
    kind: str
    a_col: str
    b_col: str | None
    a_value: str | None  # None이면 필드 전체
    new_value: str | None
    count: int
    a_ids: str

    @property
    def level(self) -> str:
        return REVIEW_KINDS[self.kind][0]

    @property
    def detail(self) -> str:
        return VALUE_DETAILS[self.kind]

    @property
    def todo(self) -> str:
        return REVIEW_KINDS[self.kind][1]


def _record_keys(value: Any) -> set[str]:
    values = value if isinstance(value, list) else [value]
    return {key for v in values if (key := value_key(None if pd.isna(v) else v)) is not None}


def review(a: ExportSheet, b: ExportSheet, decisions: Decisions) -> tuple[list[ItemReview], list[ValueReview]]:
    """A 아이템 ID별 검토 목록. analyze가 이번에 만든 결정을 받는다(부모 짝·위치·B 변경은 비고에 적힌 판단을 쓴다)."""
    b_ids = _b_ids_by_summary(b)
    a_counts = Counter(m.summary for m in decisions.matches)
    field_of = {f.a_col: f for f in decisions.fields}
    multi = multi_value_columns(a, b, decisions.fields)
    items: list[ItemReview] = []
    # 값 시트에 적을 A 아이템 ID. ID가 없으면 A 파일 행, 이관에서 제외했으면 None
    labels: list[str | None] = []
    for (_, record), path, m in zip(a.records.iterrows(), parent_paths(a), decisions.matches, strict=True):
        a_id = _record_id(a, record)
        excluded = m.action == ACTION_EXCLUDE
        labels.append(None if excluded else str(a_id) if a_id is not None else f"{m.a_row}행")
        found = b_ids.get(m.summary, []) if m.summary is not None else []
        same = f"Summary가 같은 아이템이 A 트래커에 {a_counts[m.summary]}개, B 트래커에 {len(found)}개 있습니다. "
        rows: list[tuple[str, str, str]] = []  # (구분, 상세 설명, 관련 B 아이템 ID)
        if excluded:
            text = "이 아이템은 이관하지 않습니다. "
            if NOTE_LIFTED in m.note:
                text += (
                    "대응하는 B 아이템을 정하지 않아, 이 아이템 아래에 새로 생성하는 하위 아이템은 이관하는 가장 "
                    "가까운 상위 아이템 아래(없으면 최상위)에 생성되고 A 트래커와 계층이 달라집니다."
                )
            elif m.b_id is not None:
                text += (
                    f"기존 B 아이템(ID {m.b_id})은 업데이트하지 않으며, 이 아이템 아래에 새로 생성하는 하위 아이템은 "
                    "그 B 아이템 아래에 생성됩니다."
                )
            kind = ITEM_LIFTED if NOTE_LIFTED in m.note else ITEM_EXCLUDED
            items.append(ItemReview(a_id, m.a_row, m.summary, path, kind, text.strip(), str(m.b_id or "")))
            continue
        if m.summary is None:
            rows.append((ITEM_NO_SUMMARY, "Summary가 비어 있어 B 트래커의 아이템과 대응시킬 수 없습니다.", ""))
        if m.action == ACTION_DUPLICATE:
            text = "상위 아이템(Parent)의 Summary를 최상위까지 비교해도 대응하는 B 아이템을 하나로 정할 수 없습니다."
            rows.append((ITEM_UNDECIDED, same + text, ", ".join(map(str, found))))
        if NOTE_B_CHANGED in m.note:
            text = "대응 방법을 정한 뒤 B 트래커에서 Summary가 같은 아이템의 구성이 바뀌었습니다."
            rows.append((ITEM_B_CHANGED, text, ", ".join(map(str, found))))
        for a_col in multi.get(int(record["_row_id"]), []):
            text = (
                f"'{field_of[a_col].b_col}' 필드에 값이 {_list_len(record[a_col])}개 지정되어 있습니다. B 트래커 "
                "내보내기에는 이 필드에 값이 두 개 이상인 아이템이 없어, 값을 하나만 받는 필드로 추정됩니다."
            )
            rows.append((ITEM_MULTI, text, ""))
        if NOTE_MOVED in m.note:
            text = (
                f"A 트래커에서 이 아이템의 상위 아이템은 B 트래커에 새로 생성되지만, 이 아이템은 기존 B 아이템(ID "
                f"{m.b_id})을 업데이트하므로 B 트래커의 현재 위치에 남습니다. 이 아이템 아래에 새로 생성하는 하위 "
                "아이템도 이 아이템 아래에 생성됩니다."
            )
            rows.append((ITEM_MOVED, text, str(m.b_id)))
        if NOTE_BY_PARENT in m.note and (m.b_id, m.action) == (m.suggested_b_id, m.suggested_action):
            text = f"상위 아이템(Parent)의 Summary가 가장 많이 일치하는 B 아이템(ID {m.b_id})에 대응시켰습니다."
            rows.append((ITEM_BY_PARENT, same + text, str(m.b_id)))
        items += [ItemReview(a_id, m.a_row, m.summary, path, *row) for row in rows]

    def a_ids(a_col: str, key: str | None) -> list[str]:
        """a_col에 key(None이면 아무 값)가 있는 A 아이템."""
        return [
            label
            for label, value in zip(labels, a.records[a_col], strict=True)
            if label is not None and (keys := _record_keys(value)) and (key is None or key in keys)
        ]

    def value_row(kind: str, a_col: str, a_value: str | None, new_value: str | None) -> ValueReview:
        found = a_ids(a_col, a_value)
        rest = f" 외 {len(found) - MAX_REVIEW_IDS}건" if len(found) > MAX_REVIEW_IDS else ""
        text = ", ".join(found[:MAX_REVIEW_IDS]) + rest
        return ValueReview(kind, a_col, field_of[a_col].b_col, a_value, new_value, len(found), text)

    values: list[ValueReview] = []
    for v in decisions.values:
        kind = VALUE_BLANK if v.new_value is None else VALUE_UNKNOWN if v.new_value == v.a_value else VALUE_REPLACED
        values.append(value_row(kind, v.a_col, v.a_value, v.new_value))
    for f in decisions.fields:
        if f.a_col.casefold() == "parent":  # 계층은 Summary 들여쓰기로 옮긴다
            continue
        if f.b_col is None or not f.compare:
            row = value_row(VALUE_DROPPED if f.b_col is None else VALUE_UNCHECKED, f.a_col, None, None)
            if row.count:
                values.append(row)
    # 조치 필요도 순으로. 같은 필요도 안에서는 A 파일 순서를 지킨다(sort는 안정 정렬)
    items.sort(key=lambda item: LEVELS.index(item.level))
    values.sort(key=lambda value: LEVELS.index(value.level))
    return items, values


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


def review_path(a_path: Path) -> Path:
    return a_path.with_name(f"{a_path.stem}_검토.xlsx")


def result_path(a_path: Path) -> Path:
    return a_path.with_name(f"{a_path.stem}_결과정리.xlsx")


def failed_path(upload: Path) -> Path:
    return upload.with_name(f"{upload.stem}_수정실패.xlsx")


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
        type="list",
        formula1=f'"{",".join(ACTIONS)}"',
        showErrorMessage=True,
        showInputMessage=True,
        promptTitle="처리",
        prompt=(
            "덮어씀: B id 칸의 아이템을 A 값으로 바꿉니다.\n새로 만듦: 받을 트래커(B)에 새로 만듭니다.\n"
            "제외: 옮기지 않습니다. 하위 아이템은 옮깁니다.\n중복: 아직 정하지 않았습니다. 바꿔야 합니다."
        ),
    )
    # 직접 입력할 때만 막힌다. 붙여 넣은 값은 convert가 검사한다
    id_rule = DataValidation(
        type="whole",
        operator="greaterThan",
        formula1="0",
        allow_blank=True,
        showErrorMessage=True,
        errorTitle="B id",
        error="받을 트래커(B)의 아이템 ID 하나를 숫자로만 적어 주세요.",
        showInputMessage=True,
        promptTitle="B id",
        prompt=(
            "처리가 '덮어씀'이면 덮어쓸 받을 트래커(B) 아이템의 ID 하나를 적습니다. Summary가 같은 B 아이템의 ID는 "
            "같은 행 H열에 있습니다.\n'새로 만듦'이면 비워 둡니다."
        ),
    )
    for rule, col in ((action_list, "D"), (id_rule, "C")):
        rule.add(f"{col}2:{col}{max(len(decisions.matches) + 1, 2)}")
        matches_ws.add_data_validation(rule)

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


REVIEW_ITEM_HEADERS = [
    "A 아이템 ID",
    "Summary",
    "상위 경로",
    "구분",
    "조치 필요도",
    "상세 설명",
    "관련 B 아이템 ID",
    "권장 조치",
    "A 파일 행",
]
REVIEW_VALUE_HEADERS = [
    "구분",
    "조치 필요도",
    "A 필드",
    "B 필드",
    "A 값",
    "이관 값",
    "아이템 수",
    "상세 설명",
    "권장 조치",
    "A 아이템 ID",
]
REVIEW_OVERVIEW = [
    "A 트래커(옮길 트래커)의 아이템을 B 트래커(받을 트래커)로 옮기기 전에 확인할 내용",
    "",
    "이관 방식",
    "- A 아이템과 Summary가 같은 아이템이 B 트래커에 있으면 그 B 아이템을 업데이트하고, 없으면 B 트래커에 새로 "
    "생성합니다.",
    "- Summary가 같은 아이템이 여럿이면 상위 아이템(Parent)의 Summary를 위로 차례로 비교해 대응 아이템을 정합니다.",
    "- 새로 생성하는 아이템은 A 트래커의 상위·하위 계층을 따릅니다.",
    "- 이관에서 제외한 아이템은 그 아이템만 건너뛰고 하위 아이템은 이관합니다.",
    "- 대응하는 B 필드를 정하지 않은 A 필드는 이관하지 않습니다.",
    "",
    "조치 필요도",
    f"- {LEVEL_REQUIRED}: 업로드 전에 반드시 정하거나 고쳐야 합니다.",
    f"- {LEVEL_CHECK}: 업로드 검증에서 오류가 나거나 의도와 다르게 이관될 수 있습니다.",
    f"- {LEVEL_INFO}: 자동으로 처리한 내용입니다. 일부를 골라 맞는지 확인합니다.",
    "",
    "시트",
    "- 아이템별: A 아이템 ID마다 한 줄입니다. 한 아이템에 여러 문제가 있으면 여러 줄입니다.",
    "- 값·필드별: 필드 값과 필드 단위의 문제입니다. 해당하는 A 아이템 ID를 함께 적습니다.",
    "",
    "이 목록은 이관 분석을 다시 할 때마다 새로 만들어집니다.",
    "",
]
SHEET_REVIEW_ITEMS = "아이템별"
SHEET_REVIEW_VALUES = "값·필드별"


def write_review(path: Path, items: list[ItemReview], values: list[ValueReview]) -> None:
    """검토 목록을 쓴다. 개요 시트에 이관 방식과 구분별 건수를 적는다."""
    counts = Counter((SHEET_REVIEW_ITEMS, i.kind) for i in items)
    counts.update((SHEET_REVIEW_VALUES, v.kind) for v in values)
    summary: list[list[Any]] = [[line] for line in REVIEW_OVERVIEW] + [["시트", "구분", "조치 필요도", "건수"]]
    summary += [[sheet, kind, REVIEW_KINDS[kind][0], count] for (sheet, kind), count in counts.items()]
    item_rows = [
        [i.a_id, i.summary, i.path, i.kind, i.level, i.detail, i.b_ids or None, i.todo, i.a_row] for i in items
    ]
    value_rows = [
        [v.kind, v.level, v.a_col, v.b_col, v.a_value, v.new_value, v.count, v.detail, v.todo, v.a_ids]
        for v in values
    ]
    _write_report(
        path,
        summary,
        [60, 24, 12, 8],
        [
            (SHEET_REVIEW_ITEMS, REVIEW_ITEM_HEADERS, item_rows, [12, 36, 40, 20, 10, 60, 18, 60, 9], {6, 8}),
            (SHEET_REVIEW_VALUES, REVIEW_VALUE_HEADERS, value_rows, [18, 10, 20, 20, 24, 24, 9, 60, 60, 40], {8, 9}),
        ],
    )


# 결과 정리: 변환할 때 확정된 내용. 검토 목록처럼 이 도구의 용어를 쓰지 않는다
RESULT_ACTIONS = {ACTION_OVERWRITE: "업데이트", ACTION_CREATE: "신규 생성", ACTION_EXCLUDE: "이관 제외"}
RESULT_ITEM_HEADERS = ["A 아이템 ID", "Summary", "상위 경로", "처리 결과", "B 아이템 ID", "A 파일 행"]
RESULT_VALUE_HEADERS = ["구분", "A 필드", "B 필드", "A 값", "이관 값", "아이템 수", "A 아이템 ID"]
RESULT_FIELD_HEADERS = ["A 필드", "값이 있는 아이템 수", "A 아이템 ID"]
SHEET_RESULT_VALUES = "값 변경"
SHEET_RESULT_FIELDS = "이관하지 않은 필드"
RESULT_OVERVIEW = [
    "A 트래커(옮길 트래커)의 아이템을 B 트래커(받을 트래커)로 이관하는 업로드 파일의 내용",
    "",
    "업로드하기 전에 만든 목록입니다. 업로드 성공 여부와 새로 생성되는 B 아이템의 ID는 들어 있지 않습니다.",
    "",
    "처리 결과",
    "- 업데이트: 기존 B 아이템(B 아이템 ID)의 필드를 A 값으로 바꿉니다. B 트래커에서의 위치는 그대로입니다.",
    "- 신규 생성: B 트래커에 새 아이템을 생성합니다. ID는 업로드할 때 정해지므로 B 아이템 ID가 비어 있습니다.",
    "- 이관 제외: 업로드 파일에 없습니다. 하위 아이템은 각자의 처리 결과를 따릅니다. 다른 두 시트에서는 세지 않습니다.",
    "",
    "시트",
    f"- {SHEET_REVIEW_ITEMS}: A 아이템마다 한 줄입니다.",
    f"- {SHEET_RESULT_VALUES}: 다른 값으로 바꾸거나 비운 필드 값입니다. 여기에 없는 값은 그대로 이관합니다.",
    f"- {SHEET_RESULT_FIELDS}: 대응하는 B 필드를 정하지 않은 A 필드 중 값이 있던 필드입니다.",
    "",
    "참고",
    "- 값을 하나만 받는 B 필드에는 여러 값 중 첫 번째 값만 이관됩니다. 이 목록에는 따로 표시하지 않습니다.",
    "- 업데이트하는 아이템에서 비운 값이 B의 기존 값을 지우는지는 업로드 설정에 따릅니다.",
    "",
]


def write_result(path: Path, a: ExportSheet, b: ExportSheet, decisions: Decisions) -> None:
    """검사를 통과한 결정으로 결과 정리를 쓴다. 업로드 파일에 실제로 들어간 것과 같은 규칙으로 고른다."""
    # 분석한 뒤에 버리거나 비교를 끈 필드의 값 행은 결정표에 남아 있어도 적용되지 않는다. 겹친 행은 마지막이 이긴다
    compared = {f.a_col for f in decisions.fields if f.compare and f.b_col is not None}
    applied = {(v.a_col, v.a_value): v for v in decisions.values if v.a_col in compared}
    matches = sorted(decisions.matches, key=lambda m: m.a_row)  # 사용자가 매칭 시트를 정렬했을 수 있다
    _, values = review(a, b, Decisions(decisions.fields, list(applied.values()), matches))
    item_rows = [
        [
            _record_id(a, record),
            m.summary,
            parents,
            RESULT_ACTIONS[m.action],
            m.b_id if m.action == ACTION_OVERWRITE else None,
            m.a_row,
        ]
        for (_, record), parents, m in zip(a.records.iterrows(), parent_paths(a), matches, strict=True)
    ]
    value_rows = [
        [v.kind, v.a_col, v.b_col, v.a_value, v.new_value, v.count, v.a_ids]
        for v in values
        if v.kind in (VALUE_REPLACED, VALUE_BLANK) and v.count
    ]
    field_rows = [[v.a_col, v.count, v.a_ids] for v in values if v.kind == VALUE_DROPPED]
    actions = Counter(row[3] for row in item_rows)
    kinds = Counter(row[0] for row in value_rows)
    overview: list[list[Any]] = [[line] for line in RESULT_OVERVIEW] + [["항목", "건수"]]
    overview += [[label, actions[label]] for label in RESULT_ACTIONS.values()]
    overview += [[kind, kinds[kind]] for kind in (VALUE_REPLACED, VALUE_BLANK)]
    overview.append([SHEET_RESULT_FIELDS, len(field_rows)])
    _write_report(
        path,
        overview,
        [60, 8],
        [
            (SHEET_REVIEW_ITEMS, RESULT_ITEM_HEADERS, item_rows, [12, 50, 50, 12, 12, 10], set()),
            (SHEET_RESULT_VALUES, RESULT_VALUE_HEADERS, value_rows, [10, 24, 24, 30, 30, 10, 60], set()),
            (SHEET_RESULT_FIELDS, RESULT_FIELD_HEADERS, field_rows, [30, 20, 60], set()),
        ],
    )


def _write_report(
    path: Path,
    overview: list[list[Any]],
    overview_widths: list[int],
    tables: list[tuple[str, list[str], list[list[Any]], list[int], set[int]]],
) -> None:
    """개요 시트와 표 시트들을 쓴다. 표는 (시트 이름, 헤더, 행, 열 너비, 줄바꿈할 열 번호)다."""
    workbook = Workbook()
    first = workbook.active
    assert first is not None
    first.title = "개요"
    sheets: list[tuple[Any, list[list[Any]], list[int], set[int]]] = [(first, overview, overview_widths, set())]
    for title, headers, rows, widths, wrap in tables:
        ws = workbook.create_sheet(title)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"
        sheets.append((ws, [headers, *rows], widths, wrap))
    for ws, rows, widths, wrap in sheets:
        for r, row in enumerate(rows, start=1):
            for c, value in enumerate(row, start=1):
                cell = ws.cell(row=r, column=c, value=value)
                if isinstance(value, str):
                    cell.data_type = "s"  # '='로 시작해도 수식이 되지 않게
                if c in wrap and r > 1:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
        for c, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(c)].width = width
        if ws is not first:
            for cell in ws[1]:
                cell.font = Font(bold=True)
    _save_workbook(workbook, path)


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
                    bad_b_id=value_key(r[2]) is not None and _id_or_none(r[2]) is None,
                )
            )
    except (TypeError, ValueError) as exc:
        raise MigrationError(BAD_FORMAT) from exc
    return Decisions(fields, values, matches)


# 멈춤 화면의 문제 설명. 고치는 법은 STOP_FIXES에 둔다. 열 글자는 결정표에서 보이는 Excel 열이다
FIELD_UNKNOWN_B = "'B 열' 칸에 적은 이름이 받을 트래커(B) 파일의 열 이름에 없습니다."
FIELD_DUP_B = "여러 행의 'B 열' 칸에 같은 이름이 있습니다. B 필드 하나에는 A 필드 하나만 넣을 수 있습니다."
FIELD_STALE = "값을 비교한 뒤에 'B 열' 칸이 바뀌어 값 시트의 내용이 맞지 않습니다."
FIELD_A_CHANGED = "옮길 트래커(A) 파일의 열이 결정표를 만들 때와 다릅니다."
MATCH_STALE = "옮길 트래커(A) 파일의 아이템이나 행 위치가 결정표를 만들 때와 다릅니다."
MATCH_DUP = "'처리'(D열)가 아직 '중복'입니다. Summary가 같은 아이템이 여럿이라 도구가 정하지 못했습니다."
MATCH_BLANK_ID = "'처리'(D열)는 '덮어씀'인데 'B id'(C열)가 비어 있습니다."
MATCH_BAD_ID = "'B id'(C열)에 ID 하나가 아닌 내용이 있습니다(ID 여러 개, 글자, 보이지 않는 문자 등)."
MATCH_NO_ID = "'B id'(C열)에 적은 ID가 받을 트래커(B) 파일에 없습니다. A의 ID를 적었는지 확인해 주세요."
MATCH_SAME_ID = "여러 행의 'B id'(C열)에 같은 ID가 있습니다. B 아이템 하나는 한 번만 덮어쓸 수 있습니다."
MATCH_BAD_ACTION = "'처리'(D열)가 비었거나 정해진 말이 아닙니다."
MATCH_NO_SUMMARY = "옮길 트래커(A) 아이템의 Summary가 비어 있습니다."
RERUN_ANALYZE = "analyze를 다시 돌립니다. 결정표에 고쳐 둔 내용은 이어받습니다."
STOP_FIXES = {
    FIELD_UNKNOWN_B: ["'B 열' 칸의 목록에서 고릅니다. 옮기지 않을 필드이면 칸을 비웁니다."],
    FIELD_DUP_B: ["옮길 행 하나만 남기고 나머지 행의 'B 열' 칸을 비웁니다."],
    FIELD_STALE: [RERUN_ANALYZE, "그다음 값 시트에 새로 나온 값을 확인합니다."],
    FIELD_A_CHANGED: [RERUN_ANALYZE],
    MATCH_STALE: [RERUN_ANALYZE, "A 파일에서 행 위치가 바뀐 아이템은 이어받지 못하니 다시 정합니다."],
    MATCH_DUP: ["덮어씀(C열에 B 아이템 ID도 적음), 새로 만듦, 제외 중 하나로 바꿉니다."],
    MATCH_BLANK_ID: [
        "덮어쓸 B 아이템의 ID 하나를 C열에 적습니다. Summary가 같은 B 아이템의 ID가 같은 행 H열에 있습니다.",
        "덮어쓸 아이템이 없으면 '처리'를 '새로 만듦'으로 바꿉니다.",
    ],
    MATCH_BAD_ID: ["칸을 지우고 숫자 ID 하나만 직접 입력합니다. H열에 ID가 여러 개면 그중 하나만 적습니다."],
    MATCH_NO_ID: ["같은 행 H열이나 B 파일의 ID 열에 있는 ID로 바꿉니다. '제외'인 행은 비워도 됩니다."],
    MATCH_SAME_ID: ["한 행만 '덮어씀'으로 두고, 나머지는 다른 ID를 적거나 '새로 만듦' 또는 '제외'로 바꿉니다."],
    MATCH_BAD_ACTION: ["덮어씀, 새로 만듦, 제외 중 하나를 칸의 목록에서 고릅니다."],
    MATCH_NO_SUMMARY: [
        "옮기지 않을 아이템이면 '제외'로 바꿉니다.",
        "옮길 아이템이면 A 파일에 Summary를 채우고 analyze를 다시 돌립니다.",
    ],
}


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
        if match.action not in ACTIONS:
            problems.append(Problem(MATCH_BAD_ACTION, SHEET_MATCHES, row))
        if match.action == ACTION_DUPLICATE:
            problems.append(Problem(MATCH_DUP, SHEET_MATCHES, row))
        # 제외의 B id는 하위의 새 아이템을 넣을 자리다. 비워 둘 수 있다
        if match.action in (ACTION_OVERWRITE, ACTION_EXCLUDE):
            if match.bad_b_id:
                problems.append(Problem(MATCH_BAD_ID, SHEET_MATCHES, row))
            elif match.b_id is not None and match.b_id not in b_ids:
                problems.append(Problem(MATCH_NO_ID, SHEET_MATCHES, row))
            elif match.b_id is None and match.action == ACTION_OVERWRITE:
                problems.append(Problem(MATCH_BLANK_ID, SHEET_MATCHES, row))
        if match.summary is None and match.action != ACTION_EXCLUDE:
            problems.append(Problem(MATCH_NO_SUMMARY, SHEET_MATCHES, row))
        if match.action == ACTION_OVERWRITE and match.b_id is not None and used[match.b_id] >= 2:
            problems.append(Problem(MATCH_SAME_ID, SHEET_MATCHES, row))
    return problems


@dataclass
class ConvertStats:
    overwrite: int
    create: int
    excluded: int
    moved: int
    columns_kept: int
    columns_dropped: int
    replaced_cells: int
    blanked_cells: int


def _put_cell(ws: Any, row: int, col: int, value: Any, origin: Any) -> None:
    """값을 쓰고 origin 칸이 있으면 서식을 옮긴다."""
    cell = ws.cell(row=row, column=col, value=value)
    if isinstance(value, str):
        cell.data_type = "s"  # '='로 시작해도 수식이 되지 않게
    if origin is not None:
        for attr in ("font", "fill", "border", "alignment", "number_format", "protection"):
            setattr(cell, attr, copy(getattr(origin, attr)))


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
    excluded_b_ids = {
        row_id: m.b_id for row_id, m in match_by_id.items() if m.action == ACTION_EXCLUDE and m.b_id is not None
    }
    order, moved, b_parents = plan_output_order(
        a.records, {row_id: m.action for row_id, m in match_by_id.items()}, excluded_b_ids
    )

    # 출력 열: (A 열 번호 또는 None=끼워 넣은 id·parent, 출력 헤더, 값 비교 여부). A 열 번호는 헤더 순서 + 1이다.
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
    parent_out_col = len(columns) + 1 if b_parents else None
    if b_parents:  # 업로드가 새 최상위 행의 부모 아이템 id로 읽는 열
        columns.append((None, "parent", None))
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

        for out_col, (a_col, header, _) in enumerate(columns, start=1):
            origin = source_ws.cell(row=header_row, column=a_col) if a_col is not None else None
            _put_cell(out_ws, 1, out_col, header, origin)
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
                    if out_col == parent_out_col:
                        value = b_parents.get(row_id) if first else None
                    elif a_col == id_index or a_col is None:
                        value = match.b_id if first and match.action == ACTION_OVERWRITE else None
                    elif compared is not None and (key := value_key(value)) and (compared, key) in new_values:
                        new_value = new_values[(compared, key)]
                        if new_value is None:
                            blanked += 1
                            value = None
                        elif new_value != key:
                            replaced += 1
                            value = new_value
                    _put_cell(out_ws, out_row, out_col, value, origin)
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
        excluded=actions[ACTION_EXCLUDE],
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
MAX_STOP_KINDS = 8  # 종류마다 네 줄까지 쓴다. 한 화면(40줄)에 들어가는 만큼만 찍는다
MAX_STOP_ROWS = 10
OPEN_WARNING = (
    "주의: 결정표가 Excel에 열려 있습니다. 저장하지 않은 내용은 읽지 못합니다 "
    "-> 저장하고 닫은 뒤 다시 돌려 주세요"
)


def clear_screen() -> None:
    os.system("cls" if os.name == "nt" else "clear")


def load_export(path: Path, side: str, sheet: str | int, header_row: int, summary_col: str | None) -> ExportSheet:
    name = side_name(side)
    if not path.is_file():
        raise MigrationError(f"{name} 파일을 찾지 못했습니다 -> 경로를 확인해 주세요")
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
        raise MigrationError(f"{name} 파일을 열지 못했습니다 -> Excel에서 .xlsx로 다시 저장해 주세요") from exc
    if side == "B" and export.id_col is None:
        raise MigrationError("받을 트래커(B) 파일에 id 열이 없습니다 -> ID 열을 넣어 다시 내보내 주세요")
    return export


def moved_text(moved: int) -> str:
    return f" (그중 위치 유지로 옮김 {moved})" if moved else ""


def run_analyze(a_path: Path, a: ExportSheet, b: ExportSheet) -> None:
    out_path = decision_path(a_path)
    previous = read_decisions(out_path) if out_path.exists() else None
    decisions, s = analyze(a, b, previous)
    write_decisions(out_path, decisions, b)
    items, values = review(a, b, decisions)
    write_review(review_path(a_path), items, values)
    levels = Counter(item.level for item in items) + Counter(value.level for value in values)
    print(f"[분석] 옮길 트래커(A) 아이템 {s.a_records}건 / 받을 트래커(B) 아이템 {s.b_items}건")
    print(
        f"  계층: A 하위 레코드 {s.child_records}건 (가장 깊은 단계 {s.max_depth}), "
        f"B 하위 아이템 {s.b_child_records}건"
    )
    details = [f"부모로 짝지음 {s.parent_paired}"] if s.parent_paired else []
    details += [f"위치 유지로 옮김 {s.moved}"] if s.moved else []
    detail = f" (그중 {', '.join(details)})" if details else ""
    lifted = f" (그중 하위가 위 단계로 올라감 {s.lifted})" if s.lifted else ""
    excluded = f", 제외 {s.excluded}{lifted}" if s.excluded else ""
    print(f"  매칭: 덮어씀 {s.overwrite}{detail}, 새로 만듦 {s.create}, 중복 {s.duplicate}{excluded}")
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
    print("결정표와 검토 목록(A 아이템 ID별 설명)을 A 파일과 같은 폴더에 만들었습니다.")
    print(f"검토 목록: 필수 {levels[LEVEL_REQUIRED]}건, 확인 권장 {levels[LEVEL_CHECK]}건, 참고 {levels[LEVEL_INFO]}건")
    if s.duplicate:
        print(f"먼저 결정표 매칭 시트에서 '처리'가 '중복'인 {s.duplicate}건을 다른 값으로 정해 주세요.")
    print("다음: 결정표의 노란 칸을 확인하고 convert를 돌려 주세요.")


def warn_if_open(path: Path) -> None:
    """Excel은 문서를 열어 둔 동안 같은 폴더에 ~$ 파일을 만든다. 열려 있어도 읽히므로 예전 내용을 읽을 수 있다."""
    if path.with_name(f"~${path.name}").exists():
        print(OPEN_WARNING)


def print_problems(problems: list[Problem], path: Path) -> None:
    """고칠 곳을 종류별로 어느 시트 몇 행인지, 무엇이 문제인지, 어떻게 고치는지 찍는다."""
    saved = datetime.fromtimestamp(path.stat().st_mtime)
    print(f"[변환 멈춤] 결정표에서 고칠 곳 {len(problems)}건 (A = 옮길 트래커, B = 받을 트래커)")
    print("  행 번호는 이름이 '_결정표.xlsx'로 끝나는 파일의 행입니다. A·B 내보내기 파일의 행이 아닙니다.")
    print(f"  {saved:%m-%d %H:%M}에 저장한 결정표를 읽었습니다. 그 뒤에 고친 내용은 저장해야 반영됩니다.")
    warn_if_open(path)
    kinds = list(dict.fromkeys(p.kind for p in problems))
    for number, kind in enumerate(kinds[:MAX_STOP_KINDS], start=1):
        same = [p for p in problems if p.kind == kind]
        if same[0].row == 1:
            where = "전체"
        else:
            rows = ", ".join(str(p.row) for p in same[:MAX_STOP_ROWS])
            rest = f" 외 {len(same) - MAX_STOP_ROWS}" if len(same) > MAX_STOP_ROWS else ""
            where = f"{len(same)}건: 행 {rows}{rest}"
        print(f"{number}) {same[0].sheet} 시트 {where}")
        print(f"   문제: {kind}")
        for label, line in zip(("고치기:", "       "), STOP_FIXES[kind], strict=False):
            print(f"   {label} {line}")
    if len(kinds) > MAX_STOP_KINDS:
        print(f"나머지 {len(kinds) - MAX_STOP_KINDS}종류는 위를 고친 뒤 다시 돌리면 나옵니다.")
    print("모두 고치면 결정표를 저장하고 Excel에서 닫은 뒤 convert를 다시 돌려 주세요.")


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
        print_problems(problems, decision_path(a_path))
        return 1
    s = write_upload_file(a_source, a, b, decisions, upload_path(a_path), sheet=sheet, header_row=header_row)
    write_result(result_path(a_path), a, b, decisions)
    excluded = f", 제외 {s.excluded}" if s.excluded else ""
    print(f"[변환] 덮어씀 {s.overwrite}{moved_text(s.moved)}, 새로 만듦 {s.create}{excluded}")
    print(
        f"  열: 옮김 {s.columns_kept}, 버림 {s.columns_dropped} / "
        f"값: 바꾼 칸 {s.replaced_cells}, 비운 칸 {s.blanked_cells}"
    )
    print("받을 트래커(B)에 올릴 파일(헤더 행 1)과 결과 정리 파일을 A 파일과 같은 폴더에 만들었습니다.")
    print("다음: 배치 작업의 혼합 처리로 검증까지 돌려 보세요. 빈칸으로 B 값을 지울 필드는 매핑 표에서 고릅니다.")
    warn_if_open(decision_path(a_path))
    return 0


NOT_A_REPORT = "실패 보고서가 아닙니다 -> 업로드 파일, 실패 보고서 순서로 적었는지 확인해 주세요"
MAX_LOCKED_FIELDS = 5


def read_locked_items(path: Path) -> tuple[dict[int, list[str]], int]:
    """앱이 내보낸 실패 보고서에서 상태 때문에 수정이 거절된 {아이템 id: 필드 번호}와 그 밖의 실패 건수를 읽는다."""
    if not path.is_file():
        raise MigrationError("실패 보고서 파일을 찾지 못했습니다 -> 경로를 확인해 주세요")
    try:
        with readable_xlsx(path, "실패 보고서") as plain:
            rows = pd.read_excel(plain, sheet_name="실패", dtype=object)
        errors = rows["오류 요약"]
    except (KeyError, ValueError, zipfile.BadZipFile) as exc:
        raise MigrationError(NOT_A_REPORT) from exc
    locked: dict[int, list[str]] = {}
    others = 0
    # 생성만 실패한 보고서에는 대상 아이템 ID 열이 없다
    for cell, error in zip(rows.get("대상 아이템 ID", [None] * len(rows)), errors, strict=True):
        item_id = _id_or_none(str(cell).removesuffix(".0"))  # 생성 실패가 섞이면 '101.0'으로 적혀 있다
        if item_id is None or "not writable" not in str(error):
            others += 1
            continue
        locked[item_id] = re.findall(r"Field with (\d+) id", str(error))
    return locked, others


def run_extract(
    upload_file: Path, report: Path, sheet: str | int, header_row: int, summary_col: str | None
) -> int:
    """업로드 파일에서 상태 때문에 수정이 거절된 아이템의 행만 새 파일로 옮긴다."""
    locked, others = read_locked_items(report)
    if not locked:
        raise MigrationError(
            "실패 보고서에 상태 때문에 거절된 항목이 없습니다 -> '실패' 시트의 '오류 요약'에서 이유를 확인해 주세요"
        )
    with readable_xlsx(upload_file, "업로드") as source:
        upload = load_export(source, "업로드", sheet, header_row, summary_col)
        spans = {
            item_id: range(int(record["_start_excel_row"]), int(record["_end_excel_row"]) + 1)
            for _, record in upload.records.iterrows()
            if (item_id := _record_id(upload, record)) in locked
        }
        if not spans:
            raise MigrationError(
                "업로드 파일에서 실패한 아이템을 하나도 찾지 못했습니다 -> 그때 올린 업로드 파일인지 확인해 주세요"
            )
        workbook = load_workbook(source, data_only=True)
        try:
            source_ws = ExcelReader._resolve_openpyxl_sheet(workbook, sheet)
            out = Workbook()
            out_ws = out.active
            assert out_ws is not None
            out_ws.title = source_ws.title
            summary_at = upload.headers.index(upload.summary_col) + 1
            for out_row, row in enumerate([header_row, *(row for span in spans.values() for row in span)], start=1):
                for col in range(1, len(upload.headers) + 1):
                    origin = source_ws.cell(row=row, column=col)
                    _put_cell(out_ws, out_row, col, origin.value, origin)
                # 상위 행이 빠졌으므로 들여쓰기를 남기면 업로드가 계층 오류로 멈춘다. 업데이트는 위치를 바꾸지 않는다
                cell = out_ws.cell(row=out_row, column=summary_at)
                alignment = copy(cell.alignment)
                alignment.indent = 0
                cell.alignment = alignment
            _save_workbook(out, failed_path(upload_file))
        finally:
            workbook.close()
    print(f"[추출] 상태 때문에 수정이 거절된 아이템 {len(spans)}건을 담았습니다.")
    fields = Counter(field for item_id in spans for field in locked[item_id])
    if fields:
        shown = ", ".join(f"{field}번 {count}건" for field, count in fields.most_common(MAX_LOCKED_FIELDS))
        rest = f" 외 {len(fields) - MAX_LOCKED_FIELDS}종류" if len(fields) > MAX_LOCKED_FIELDS else ""
        print(f"  거절된 필드 번호: {shown}{rest}")
    if others:
        print(f"  다른 이유로 실패해 뺀 항목: {others}건")
    if missing := len(locked) - len(spans):
        print(f"  경고: 업로드 파일에서 찾지 못한 아이템 {missing}건 -> 그때 올린 업로드 파일인지 확인해 주세요")
    print("업로드 파일과 같은 폴더에 이름이 '_수정실패.xlsx'로 끝나는 파일(헤더 행 1)을 만들었습니다.")
    print("다음: 배치 작업의 '기존 수정'으로 올립니다. 3번(Summary)이면 매핑 표에서 Summary의 '수정'을 끄세요.")
    return 0


def run(args: argparse.Namespace) -> int:
    a_path, b_path = Path(args.a_file), Path(args.b_file)
    if args.header_row < 1:
        raise MigrationError("--header-row는 1 이상이어야 합니다 -> 헤더가 있는 행 번호를 적어 주세요")
    sheet: str = args.sheet  # 이름을 먼저, 없으면 순번으로 찾는다(_resolve_openpyxl_sheet)
    if args.command == "extract":
        return run_extract(a_path, b_path, sheet, args.header_row, args.summary_column)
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
    parser.add_argument("command", choices=["analyze", "convert", "extract"])
    parser.add_argument("a_file", help="A 내보내기. extract에서는 그때 올린 업로드 파일")
    parser.add_argument("b_file", help="B 내보내기. extract에서는 앱에서 내보낸 실패 보고서")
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
