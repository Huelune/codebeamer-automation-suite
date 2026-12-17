"""scripts/migrate_tracker_items.py 이관 도구 테스트."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_tracker_items.py"
_spec = importlib.util.spec_from_file_location("migrate_tracker_items", SCRIPT)
assert _spec is not None and _spec.loader is not None
script = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = script  # dataclass가 모듈을 sys.modules에서 찾는다
_spec.loader.exec_module(script)


def write_export(
    path: Path,
    headers: list[str],
    rows: list[list[Any]],
    indents: list[int] | None = None,
) -> Path:
    """헤더를 1행에 쓰고 indents[i]를 i번째 데이터 행의 Summary 칸 들여쓰기로 둔다."""
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(headers)
    summary_index = next((i for i, name in enumerate(headers) if name.casefold() == "summary"), None)
    for row_index, row in enumerate(rows):
        sheet.append(row)
        if indents is not None and summary_index is not None:
            sheet.cell(row=row_index + 2, column=summary_index + 1).alignment = Alignment(indent=indents[row_index])
    workbook.save(path)
    return path


class ReadExportTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def read(self, path: Path, **kwargs: Any) -> Any:
        options: dict[str, Any] = {
            "side": "A",
            "sheet": 0,
            "header_row": 1,
            "summary_col": None,
            "with_hierarchy": True,
        }
        options.update(kwargs)
        return script.read_export(path, **options)

    def test_value_key_normalizes(self) -> None:
        self.assertEqual(script.value_key(" a "), "a")
        self.assertEqual(script.value_key("a\r\nb"), "a\nb")
        self.assertEqual(script.value_key(1234.0), "1234")
        self.assertEqual(script.value_key(datetime(2026, 1, 2)), "2026-01-02 00:00:00")
        self.assertIsNone(script.value_key("  "))
        self.assertIsNone(script.value_key(None))

    def test_reads_multirow_records_and_hierarchy(self) -> None:
        path = write_export(
            self.dir / "a.xlsx",
            ["ID", "Summary", "secret_tags"],
            [[11, "P", "t1"], [None, None, "t2"], [12, "C", "t3"]],
            [0, 0, 1],
        )
        sheet = self.read(path)
        self.assertEqual(sheet.id_col, "ID")
        self.assertEqual(len(sheet.records), 2)
        self.assertEqual(sheet.records.loc[0, "secret_tags"], ["t1", "t2"])
        self.assertEqual(sheet.records.loc[1, "parent_row_id"], 0)
        self.assertEqual(sheet.records.loc[0, "_start_excel_row"], 2)

    def test_detects_summary_case_insensitive(self) -> None:
        path = write_export(self.dir / "a.xlsx", ["SUMMARY", "x"], [["P", "1"]])
        sheet = self.read(path, with_hierarchy=False)
        self.assertEqual(sheet.summary_col, "SUMMARY")
        self.assertIsNone(sheet.id_col)
        self.assertNotIn("depth", sheet.records.columns)

    def test_missing_summary_raises_without_names(self) -> None:
        path = write_export(self.dir / "a.xlsx", ["secret_a", "secret_b"], [["1", "2"]])
        with self.assertRaises(script.MigrationError) as ctx:
            self.read(path)
        self.assertNotIn("secret", str(ctx.exception))
        self.assertIn("--summary-column", str(ctx.exception))

    def test_rejects_non_xlsx(self) -> None:
        path = self.dir / "secret.csv"
        path.write_text("Summary\nx\n", encoding="utf-8")
        with self.assertRaises(script.MigrationError) as ctx:
            self.read(path)
        self.assertNotIn("secret", str(ctx.exception))

    def test_empty_export_raises_migration_error(self) -> None:
        path = write_export(self.dir / "secret.xlsx", ["ID", "Summary"], [])
        with self.assertRaises(script.MigrationError) as ctx:
            self.read(path)
        self.assertNotIn("secret", str(ctx.exception))

    def test_indent_jump_raises_migration_error(self) -> None:
        path = write_export(self.dir / "a.xlsx", ["ID", "Summary"], [[1, "P"], [2, "C"]], [0, 2])
        with self.assertRaises(script.MigrationError):
            self.read(path)
