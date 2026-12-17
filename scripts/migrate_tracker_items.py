"""트래커 A의 내보내기 Excel과 트래커 B의 내보내기 Excel로 B 업로드 파일을 만드는 일회용 스크립트.

화면에는 개수와 정해 둔 안내 문구만 찍는다. 칸 값, 열 이름, 시트 이름, 경로는 찍지 않는다.
"""

from __future__ import annotations

import sys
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
