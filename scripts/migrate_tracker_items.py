"""트래커 A의 내보내기 Excel과 트래커 B의 내보내기 Excel로 B 업로드 파일을 만드는 일회용 스크립트.

화면에는 개수와 정해 둔 안내 문구만 찍는다. 칸 값, 열 이름, 시트 이름, 경로는 찍지 않는다.
"""

from __future__ import annotations

import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl.utils.escape import unescape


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
            raise MigrationError(
                f"{side} 파일의 Summary 들여쓰기가 한 번에 두 단계 이상 깊어지는 곳이 있습니다 "
                "-> 그 행의 들여쓰기를 고쳐 주세요"
            ) from exc
    return ExportSheet(headers, summary_col, processor._item_id_column(headers), rows, records)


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


@dataclass
class FieldDecision:
    a_col: str
    b_col: str | None  # None이면 버린다
    compare: bool
    compared_b_col: str | None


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


def b_candidate_headers(b: ExportSheet) -> list[str]:
    return [name for name in b.headers if name != b.id_col and name != b.summary_col]


def _cell_keys(rows: pd.DataFrame, col: str) -> list[str]:
    keys = (value_key(None if pd.isna(value) else value) for value in rows[col])
    return [key for key in keys if key is not None]


def _list_len(value: Any) -> int:
    return len(value) if isinstance(value, list) else 0


def _b_ids_by_summary(b: ExportSheet) -> dict[str, list[int]]:
    ids: dict[str, list[int]] = {}
    if b.id_col is None:
        return ids
    for _, record in b.records.iterrows():
        key = value_key(record[b.summary_col])
        values = record[b.id_col]
        text = HierarchyProcessor._item_id_text(values[0]) if isinstance(values, list) and values else None
        if key is None or text is None:
            continue
        try:
            ids.setdefault(key, []).append(int(text))
        except ValueError:
            continue
    return ids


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
        if old is not None:
            b_col, compare = old.b_col, old.compare and old.b_col is not None
        else:
            b_col = None
            if a_col.casefold() != "parent":
                b_col = next((name for name in candidates if name.casefold() == a_col.casefold()), None)
        a_keys = Counter(_cell_keys(a.rows, a_col))
        # 사용자가 결정표에 적은 B 열이 B에 없으면 값은 그대로 두고 비교·경고만 건너뛴다
        known = b_col in candidates
        b_keys = set(_cell_keys(b.rows, b_col)) if known and b_col is not None else set()
        if old is None:
            compare = b_col is not None and len(set(a_keys) | b_keys) <= VALUE_COMPARE_MAX_DISTINCT
        field = FieldDecision(a_col, b_col, compare, b_col if compare and known else None)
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
    matches: list[MatchDecision] = []
    for (_, record), key in zip(a.records.iterrows(), a_keys_per_record, strict=True):
        a_row = int(record["_start_excel_row"])
        found = b_ids.get(key, []) if key is not None else []
        b_id: int | None = None
        if key is None:
            action = ACTION_CREATE
        elif a_key_counts[key] >= 2 or len(found) >= 2:
            action = ACTION_DUPLICATE
        elif found:
            action, b_id = ACTION_OVERWRITE, found[0]
        else:
            action = ACTION_CREATE
        before_match = prev_matches.get((a_row, key))
        if before_match is not None:
            action, b_id = before_match.action, before_match.b_id
        matches.append(MatchDecision(a_row, key, b_id, action, NOTE_NO_SUMMARY if key is None else ""))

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
    )
    return Decisions(fields, values, matches), stats
