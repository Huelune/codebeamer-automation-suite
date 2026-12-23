"""scripts/migrate_tracker_items.py 이관 도구 테스트."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import importlib.util
import io
import sys
import tempfile
import unicodedata
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pandas as pd
from openpyxl import Workbook
from openpyxl import load_workbook
from openpyxl.styles import Alignment

from src.gui.upload_workbook_tools import UploadWorkbookService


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


def records_of(rows: list[tuple[int, int | None, int]]) -> pd.DataFrame:
    """(_row_id, parent_row_id, depth) 목록을 레코드 DataFrame으로 만든다."""
    return pd.DataFrame(rows, columns=["_row_id", "parent_row_id", "depth"])


class OutputOrderTest(unittest.TestCase):
    def test_keeps_order_without_new_ancestor(self) -> None:
        # 0 P(덮어씀, d0) > 1 C(덮어씀, d1)
        records = records_of([(0, None, 0), (1, 0, 1)])
        actions = {0: script.ACTION_OVERWRITE, 1: script.ACTION_OVERWRITE}
        self.assertEqual(script.plan_output_order(records, actions), ([(0, 0), (1, 0)], set(), {}))

    def test_moves_overwrite_under_new_parent_to_end(self) -> None:
        # 0 P(새로 만듦, d0) > 1 C(덮어씀, d1) > 2 C1(새로 만듦, d2); 3 D(새로 만듦, d1, 부모 0)
        records = records_of([(0, None, 0), (1, 0, 1), (2, 1, 2), (3, 0, 1)])
        actions = {
            0: script.ACTION_CREATE,
            1: script.ACTION_OVERWRITE,
            2: script.ACTION_CREATE,
            3: script.ACTION_CREATE,
        }
        self.assertEqual(
            script.plan_output_order(records, actions),
            ([(0, 0), (3, 0), (1, 1), (2, 1)], {1}, {}),
        )

    def test_moves_nested_case_again(self) -> None:
        # 0 P(새로, d0) > 1 C(덮어씀, d1) > 2 D(새로, d2) > 3 E(덮어씀, d3)
        records = records_of([(0, None, 0), (1, 0, 1), (2, 1, 2), (3, 2, 3)])
        actions = {
            0: script.ACTION_CREATE,
            1: script.ACTION_OVERWRITE,
            2: script.ACTION_CREATE,
            3: script.ACTION_OVERWRITE,
        }
        self.assertEqual(
            script.plan_output_order(records, actions),
            ([(0, 0), (1, 1), (2, 1), (3, 3)], {1, 3}, {}),
        )

    def test_excluded_record_is_skipped_and_new_children_follow_b_parent(self) -> None:
        # 0 P(덮어씀, d0) > 1 X(제외, d1) > 2 C(새로, d2) > 3 C1(새로, d3); 4 D(새로, d1, 부모 0)
        records = records_of([(0, None, 0), (1, 0, 1), (2, 1, 2), (3, 2, 3), (4, 0, 1)])
        actions = dict.fromkeys(range(5), script.ACTION_CREATE)
        actions |= {0: script.ACTION_OVERWRITE, 1: script.ACTION_EXCLUDE}
        # B id가 없으면 남은 가장 가까운 상위로 한 단계 올라간다
        self.assertEqual(
            script.plan_output_order(records, actions), ([(0, 0), (2, 1), (3, 1), (4, 0)], set(), {})
        )
        # B id가 있으면 그 B 아이템 아래에 만들도록 맨 아래 최상위 블록으로 옮긴다
        self.assertEqual(
            script.plan_output_order(records, actions, {1: 101}),
            ([(0, 0), (4, 0), (2, 2), (3, 2)], set(), {2: 101}),
        )

    def test_nested_exclusion_passes_b_parent_down(self) -> None:
        # 0 X(제외, B 101, d0) > 1 Y(제외, d1) > 2 C(새로, d2) > 3 E(덮어씀, d3); 4 D(덮어씀, d1, 부모 0)
        records = records_of([(0, None, 0), (1, 0, 1), (2, 1, 2), (3, 2, 3), (4, 0, 1)])
        actions = {
            0: script.ACTION_EXCLUDE,
            1: script.ACTION_EXCLUDE,
            2: script.ACTION_CREATE,
            3: script.ACTION_OVERWRITE,
            4: script.ACTION_OVERWRITE,
        }
        self.assertEqual(
            script.plan_output_order(records, actions, {0: 101}), ([(4, 1), (2, 2), (3, 3)], {3}, {2: 101})
        )


class AnalyzeTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def sheets(
        self,
        a_headers: list[str],
        a_rows: list[list[Any]],
        b_headers: list[str],
        b_rows: list[list[Any]],
        a_indents: list[int] | None = None,
        b_indents: list[int] | None = None,
    ) -> tuple[Any, Any]:
        a_path = write_export(self.dir / "a.xlsx", a_headers, a_rows, a_indents)
        b_path = write_export(self.dir / "b.xlsx", b_headers, b_rows, b_indents)
        options: dict[str, Any] = {"sheet": 0, "header_row": 1, "summary_col": None, "with_hierarchy": True}
        a = script.read_export(a_path, side="A", **options)
        b = script.read_export(b_path, side="B", **options)
        return a, b

    def match_sheets(self) -> tuple[Any, Any]:
        return self.sheets(
            ["ID", "Summary"],
            [[1, "one"], [2, "two"], [3, "dupA"], [4, "dupA"], [5, "dupB"]],
            ["ID", "Summary"],
            [[101, "one"], [201, "dupB"], [202, "dupB"]],
        )

    def test_field_prefill_case_insensitive_and_parent_dropped(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary", "secret_Status", "Parent"],
            [[1, "x", "Open", None]],
            ["ID", "Summary", "SECRET_STATUS", "parent"],
            [[9, "y", "Open", None]],
        )
        decisions, stats = script.analyze(a, b)
        self.assertEqual(
            {f.a_col: f.b_col for f in decisions.fields}, {"secret_Status": "SECRET_STATUS", "Parent": None}
        )
        self.assertEqual((stats.fields_kept, stats.fields_dropped), (1, 1))

    def test_compare_rule_uses_union_of_distinct_values(self) -> None:
        # x: B 서로 다른 값 51개, y: A 3개 + B 5개, z: B 비어 있고 A 2개
        a_rows = [[i, f"s{i}", "q", f"y{i}", f"z{i % 2}"] for i in range(3)]
        b_rows = [[100 + i, f"t{i}", f"v{i}", f"w{i % 5}", None] for i in range(51)]
        a, b = self.sheets(["ID", "Summary", "x", "y", "z"], a_rows, ["ID", "Summary", "x", "y", "z"], b_rows)
        decisions, _ = script.analyze(a, b)
        self.assertEqual({f.a_col: f.compare for f in decisions.fields}, {"x": False, "y": True, "z": True})

    def test_value_rows_only_missing_in_b_prefilled_with_a_value(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary", "secret_s"],
            [[1, "a", "Open"], [2, "b", "secret old"], [3, "c", "secret old"]],
            ["ID", "Summary", "secret_s"],
            [[9, "x", "Open"], [8, "y", "Closed"]],
        )
        decisions, stats = script.analyze(a, b)
        self.assertEqual(
            [(v.a_value, v.new_value, v.count) for v in decisions.values], [("secret old", "secret old", 2)]
        )
        self.assertEqual((stats.values_to_check, stats.value_columns), (1, 1))

    def test_matching_unique_none_and_duplicates(self) -> None:
        decisions, _ = script.analyze(*self.match_sheets())
        self.assertEqual(
            [(m.action, m.b_id) for m in decisions.matches],
            [("덮어씀", 101), ("새로 만듦", None), ("새로 만듦", None), ("새로 만듦", None), ("중복", None)],
        )

    def test_a_only_duplicates_are_created_without_note(self) -> None:
        a, b = self.sheets(["ID", "Summary"], [[1, "secret same"], [2, "secret same"]], ["ID", "Summary"], [[9, "x"]])
        decisions, stats = script.analyze(a, b)
        self.assertEqual([(m.action, m.note) for m in decisions.matches], [("새로 만듦", ""), ("새로 만듦", "")])
        self.assertEqual(stats.duplicate, 0)

    def test_duplicates_are_paired_by_parent(self) -> None:
        # A: c1 > ov, c2 > ov, c3 > ov / B: c1 > ov(102), c2 > ov(104). c3 아래 ov는 B 후보가 다 짝지어져 새로 만든다
        a, b = self.sheets(
            ["ID", "Summary"],
            [[1, "c1"], [2, "ov"], [3, "c2"], [4, "ov"], [5, "c3"], [6, "ov"]],
            ["ID", "Summary"],
            [[101, "c1"], [102, "ov"], [103, "c2"], [104, "ov"]],
            a_indents=[0, 1, 0, 1, 0, 1],
            b_indents=[0, 1, 0, 1],
        )
        decisions, stats = script.analyze(a, b)
        self.assertEqual(
            [(m.action, m.b_id) for m in decisions.matches],
            [*[("덮어씀", i) for i in (101, 102, 103, 104)], ("새로 만듦", None), ("새로 만듦", None)],
        )
        self.assertEqual([m.note for m in decisions.matches[1:4:2]], [script.NOTE_BY_PARENT] * 2)
        self.assertEqual((stats.parent_paired, stats.duplicate, stats.b_child_records), (2, 0, 2))

    def test_parent_pairing_looks_further_up_and_keeps_ties(self) -> None:
        # goal은 부모(ov)가 같아 조부모(c1, c2)로 가린다. t는 부모 p가 같은 B 두 건이라 가릴 수 없다
        a, b = self.sheets(
            ["ID", "Summary"],
            [[1, "c1"], [2, "ov"], [3, "goal"], [4, "c2"], [5, "ov"], [6, "goal"], [7, "p"], [8, "t"]],
            ["ID", "Summary"],
            [
                *[[101, "c1"], [102, "ov"], [103, "goal"], [104, "c2"], [105, "ov"], [106, "goal"]],
                *[[201, "p"], [202, "t"], [203, "p"], [204, "t"]],
            ],
            a_indents=[0, 1, 2, 0, 1, 2, 0, 1],
            b_indents=[0, 1, 2, 0, 1, 2, 0, 1, 0, 1],
        )
        decisions, _ = script.analyze(a, b)
        self.assertEqual([m.b_id for m in decisions.matches[:6]], [101, 102, 103, 104, 105, 106])
        self.assertEqual([m.action for m in decisions.matches[6:]], ["중복", "중복"])

    def test_single_a_record_picks_b_duplicate_by_parent(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary"],
            [[1, "c2"], [2, "secret set"]],
            ["ID", "Summary"],
            [[101, "c1"], [102, "secret set"], [205, "c2"], [206, "secret set"]],
            a_indents=[0, 1],
            b_indents=[0, 1, 0, 1],
        )
        decisions, _ = script.analyze(a, b)
        self.assertEqual((decisions.matches[1].action, decisions.matches[1].b_id), ("덮어씀", 206))
        self.assertIn(script.NOTE_BY_PARENT, decisions.matches[1].note)

    def test_b_hierarchy_jump_falls_back_to_summary_only(self) -> None:
        a, b = self.sheets(["ID", "Summary"], [[1, "x"]], ["ID", "Summary"], [[9, "p"], [10, "x"]], b_indents=[0, 2])
        decisions, stats = script.analyze(a, b)
        self.assertEqual((decisions.matches[0].b_id, stats.b_child_records), (10, 0))

    def test_no_summary_record_is_created_with_note(self) -> None:
        a, b = self.sheets(["ID", "Summary", "n"], [[1, None, "q"]], ["ID", "Summary"], [[9, "x"]])
        decisions, stats = script.analyze(a, b)
        self.assertEqual(
            (decisions.matches[0].action, decisions.matches[0].note), ("새로 만듦", script.NOTE_NO_SUMMARY)
        )
        self.assertEqual(stats.no_summary, 1)

    def test_moved_note_for_overwrite_under_new_parent(self) -> None:
        a, b = self.sheets(["ID", "Summary"], [[1, "newP"], [2, "old"]], ["ID", "Summary"], [[9, "old"]], [0, 1])
        decisions, stats = script.analyze(a, b)
        self.assertEqual([m.note for m in decisions.matches], ["", script.NOTE_MOVED])
        self.assertEqual(stats.moved, 1)

    def test_multi_value_warning_when_b_single(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary", "secret_t"],
            [[1, "a", "t1"], [None, None, "t2"]],
            ["ID", "Summary", "secret_t"],
            [[9, "x", "t1"]],
        )
        decisions, stats = script.analyze(a, b)
        self.assertTrue(decisions.matches[0].note.startswith(script.NOTE_MULTI))
        self.assertEqual(stats.multi_value, 1)

    def test_previous_decisions_are_kept(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary", "secret_s", "secret_d"],
            [[1, "one", "old", "p"]],
            ["ID", "Summary", "secret_s", "secret_d"],
            [[9, "one", "Open", "q"]],
        )
        first, _ = script.analyze(a, b)
        self.assertEqual([(v.a_col, v.new_value) for v in first.values], [("secret_s", "old"), ("secret_d", "p")])
        previous = script.Decisions(
            [
                script.FieldDecision("secret_s", "secret_s", True, "secret_s"),
                # 도구는 secret_d를 B 열로 제안했지만 사용자가 비웠다
                script.FieldDecision("secret_d", None, False, None, "secret_d", True),
            ],
            [script.ValueDecision("secret_s", "old", "Closed", 1)],
            [script.MatchDecision(2, "one", 999, "덮어씀", "")],
        )
        again, _ = script.analyze(a, b, previous)
        self.assertEqual([f.b_col for f in again.fields], ["secret_s", None])
        self.assertEqual([v.new_value for v in again.values], ["Closed"])
        self.assertEqual((again.matches[0].b_id, again.matches[0].action), (999, "덮어씀"))
        previous.fields[0].compared_b_col = "other"
        changed, _ = script.analyze(a, b, previous)
        self.assertEqual([v.new_value for v in changed.values], ["old"])

    def test_previous_unknown_b_col_does_not_crash(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary", "secret_s"], [[1, "one", "old"]], ["ID", "Summary", "secret_s"], [[9, "one", "Open"]]
        )
        previous = script.Decisions([script.FieldDecision("secret_s", "secret_typo", True, None)], [], [])
        decisions, _ = script.analyze(a, b, previous)
        field = decisions.fields[0]
        self.assertEqual((field.b_col, field.compare, field.compared_b_col), ("secret_typo", True, None))
        self.assertEqual(decisions.values, [])

    def test_stats_counts(self) -> None:
        _, stats = script.analyze(*self.match_sheets())
        self.assertEqual((stats.a_records, stats.b_items), (5, 3))
        self.assertEqual((stats.overwrite, stats.create, stats.duplicate), (1, 3, 1))

    def test_hierarchy_stats(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary"],
            [[1, "P"], [2, "C"], [3, "C1"], [4, "Q"]],
            ["ID", "Summary"],
            [[9, "x"]],
            [0, 1, 2, 0],
        )
        _, stats = script.analyze(a, b)
        self.assertEqual((stats.child_records, stats.max_depth, stats.space_summaries), (2, 2, 0))

    def test_space_indented_summaries_are_counted_not_read_as_hierarchy(self) -> None:
        a, b = self.sheets(["ID", "Summary"], [[1, " P"], [2, "  C"]], ["ID", "Summary"], [[9, "x"]])
        _, stats = script.analyze(a, b)
        self.assertEqual((stats.child_records, stats.space_summaries), (0, 2))

    def test_notes_explain_undecided_and_created_items(self) -> None:
        decisions, _ = script.analyze(*self.match_sheets())
        notes = [m.note for m in decisions.matches]
        self.assertEqual(notes[2:4], ["", ""])  # B에 없어 새로 만든다
        self.assertEqual(notes[4], "Summary가 같은 아이템이 A에 1건, B에 2건 있고 부모로도 짝을 정하지 못함")
        self.assertEqual(decisions.matches[4].suggested_b_ids, "201, 202")
        a, b = self.sheets(
            ["ID", "Summary"],
            [[1, "p1"], [2, "dup"], [3, "p2"], [4, "dup"]],
            ["ID", "Summary"],
            [[101, "p1"], [102, "dup"]],
            a_indents=[0, 1, 0, 1],
            b_indents=[0, 1],
        )
        decisions, _ = script.analyze(a, b)
        self.assertEqual(
            [(m.action, m.note) for m in decisions.matches[1::2]],
            [("덮어씀", script.NOTE_BY_PARENT), ("새로 만듦", script.NOTE_B_TAKEN)],
        )

    def reanalyze_after_b_grows(self, edit: Any = None) -> tuple[Any, Any]:
        """B에 Y(101)만 있을 때 분석·저장한 뒤, B에 X(102)와 둘째 Y(103)가 생기고 다시 분석한다."""
        a_rows = [[1, "secretX"], [2, "secretY"]]
        a, b = self.sheets(["ID", "Summary"], a_rows, ["ID", "Summary"], [[101, "secretY"]])
        first, _ = script.analyze(a, b)
        self.assertEqual([(m.action, m.b_id) for m in first.matches], [("새로 만듦", None), ("덮어씀", 101)])
        path = self.dir / "secret_결정표.xlsx"
        script.write_decisions(path, first, b)
        saved = script.read_decisions(path)
        if edit is not None:
            edit(saved)
        a, b = self.sheets(
            ["ID", "Summary"], a_rows, ["ID", "Summary"], [[101, "secretY"], [102, "secretX"], [103, "secretY"]]
        )
        return script.analyze(a, b, saved)

    def test_rerun_recomputes_untouched_automatic_decisions(self) -> None:
        decisions, stats = self.reanalyze_after_b_grows()
        self.assertEqual([(m.action, m.b_id) for m in decisions.matches], [("덮어씀", 102), ("중복", None)])
        self.assertEqual(stats.recheck, 0)
        self.assertNotIn(script.NOTE_B_CHANGED, decisions.matches[1].note)

    def test_rerun_keeps_user_edit_and_flags_changed_suggestion(self) -> None:
        def edit(saved: Any) -> None:
            saved.matches[1].action = "새로 만듦"

        decisions, stats = self.reanalyze_after_b_grows(edit)
        self.assertEqual(decisions.matches[1].action, "새로 만듦")
        self.assertIn(script.NOTE_B_CHANGED, decisions.matches[1].note)
        self.assertEqual(stats.recheck, 1)
        self.assertEqual((decisions.matches[0].action, decisions.matches[0].b_id), ("덮어씀", 102))

    def test_review_lists_item_problems_by_a_id(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary", "secret_s"],
            [[1, "P", "x"], [2, "ov", "x"], [3, "dup", "x"], [None, None, "y"], [4, "dup", "x"]],
            ["ID", "Summary", "secret_s"],
            [[102, "ov", "x"], [201, "dup", "x"], [202, "dup", "y"]],
            a_indents=[0, 1, 0, 0, 0],
            b_indents=[0, 0, 0],
        )
        decisions, _ = script.analyze(a, b)
        items, values = script.review(a, b, decisions)
        self.assertEqual(
            [(i.a_id, i.kind, i.level) for i in items],
            [
                (3, script.ITEM_UNDECIDED, script.LEVEL_REQUIRED),
                (4, script.ITEM_UNDECIDED, script.LEVEL_REQUIRED),
                (2, script.ITEM_MOVED, script.LEVEL_CHECK),
                (3, script.ITEM_MULTI, script.LEVEL_CHECK),
            ],
        )
        self.assertEqual((items[0].b_ids, items[0].a_row), ("201, 202", 4))
        self.assertIn("A 트래커에 2개, B 트래커에 2개", items[0].detail)
        self.assertEqual((items[2].path, items[2].b_ids), ("P", "102"))
        self.assertIn("'secret_s' 필드에 값이 2개", items[3].detail)
        self.assertIn("첫 번째 값만 이관되고 나머지는 오류 표시 없이 빠지므로", items[3].todo)
        self.assertEqual(values, [])

    def test_review_marks_parent_pairs_and_changed_b(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary"],
            [[1, "c1"], [2, "ov"], [3, "c2"], [4, "ov"]],
            ["ID", "Summary"],
            [[101, "c1"], [102, "ov"], [103, "c2"], [104, "ov"]],
            a_indents=[0, 1, 0, 1],
            b_indents=[0, 1, 0, 1],
        )
        decisions, _ = script.analyze(a, b)
        items, _ = script.review(a, b, decisions)
        self.assertEqual(
            [(i.a_id, i.kind, i.level, i.path) for i in items],
            [(2, script.ITEM_BY_PARENT, script.LEVEL_INFO, "c1"), (4, script.ITEM_BY_PARENT, script.LEVEL_INFO, "c2")],
        )

        def edit(saved: Any) -> None:
            saved.matches[1].action = "새로 만듦"

        decisions, _ = self.reanalyze_after_b_grows(edit)
        a, b = self.sheets(
            ["ID", "Summary"],
            [[1, "secretX"], [2, "secretY"]],
            ["ID", "Summary"],
            [[101, "secretY"], [102, "secretX"], [103, "secretY"]],
        )
        items, _ = script.review(a, b, decisions)
        self.assertEqual(
            [(i.a_id, i.kind, i.b_ids) for i in items], [(2, script.ITEM_B_CHANGED, "101, 103")]
        )

    def test_excluded_records_leave_values_warnings_and_review(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary", "secret_s"],
            [[1, "X", "only"], [None, None, "x"], [2, "C", "new"], [3, "Y", "x"], [4, "D", "x"], [5, None, "x"]],
            ["ID", "Summary", "secret_s"],
            [[101, "X", "x"]],
            a_indents=[0, 0, 1, 0, 1, 0],
        )
        first, before = script.analyze(a, b)
        self.assertEqual((before.multi_value, before.no_summary, before.excluded), (1, 1, 0))
        self.assertEqual([v.a_value for v in first.values], ["only", "new"])
        for index in (0, 2, 4):
            first.matches[index].action = script.ACTION_EXCLUDE
        decisions, stats = script.analyze(a, b, first)
        self.assertEqual(
            [(m.action, m.b_id) for m in decisions.matches],
            [("제외", 101), ("새로 만듦", None), ("제외", None), ("새로 만듦", None), ("제외", None)],
        )
        self.assertEqual((stats.excluded, stats.lifted, stats.recheck), (3, 1, 0))
        self.assertEqual((stats.multi_value, stats.no_summary), (0, 0))
        self.assertEqual([v.a_value for v in decisions.values], ["new"])
        self.assertEqual([script.NOTE_LIFTED in m.note for m in decisions.matches], [False, False, True, False, False])
        items, values = script.review(a, b, decisions)
        self.assertEqual(
            [(i.a_id, i.kind, i.level, i.b_ids) for i in items],
            [
                (3, script.ITEM_LIFTED, script.LEVEL_CHECK, ""),
                (1, script.ITEM_EXCLUDED, script.LEVEL_INFO, "101"),
                (5, script.ITEM_EXCLUDED, script.LEVEL_INFO, ""),
            ],
        )
        self.assertIn("ID 101", items[1].detail)
        self.assertEqual([(v.a_value, v.a_ids) for v in values], [("new", "2")])

    def test_exclusion_is_not_flagged_when_b_changes(self) -> None:
        def edit(saved: Any) -> None:
            saved.matches[1].action = script.ACTION_EXCLUDE

        decisions, stats = self.reanalyze_after_b_grows(edit)
        self.assertEqual((decisions.matches[1].action, stats.recheck), (script.ACTION_EXCLUDE, 0))
        self.assertNotIn(script.NOTE_B_CHANGED, decisions.matches[1].note)

    def test_review_summarizes_values_and_fields(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary", "secret_s", "secret_drop", "secret_many", "Parent"],
            [
                [1, "one", "old", "d1", "m1", "p"],
                [2, "two", "gone", None, "m2", "p"],
                [3, "three", "rep", "d3", None, "p"],
            ],
            ["ID", "Summary", "secret_s", "secret_many"],
            [[9, "x", "Open", "m1"]],
        )
        decisions, _ = script.analyze(a, b)
        decisions.fields = [
            dataclasses.replace(f, compare=False) if f.a_col == "secret_many" else f for f in decisions.fields
        ]
        new_values = {"old": "old", "gone": None, "rep": "Open"}
        decisions.values = [
            dataclasses.replace(v, new_value=new_values[v.a_value]) for v in decisions.values if v.a_col == "secret_s"
        ]
        _, values = script.review(a, b, decisions)
        self.assertEqual(
            [(v.level, v.kind, v.a_col, v.b_col, v.a_value, v.new_value, v.count, v.a_ids) for v in values],
            [
                (script.LEVEL_CHECK, script.VALUE_UNKNOWN, "secret_s", "secret_s", "old", "old", 1, "1"),
                (script.LEVEL_CHECK, script.VALUE_BLANK, "secret_s", "secret_s", "gone", None, 1, "2"),
                (script.LEVEL_CHECK, script.VALUE_DROPPED, "secret_drop", None, None, None, 2, "1, 3"),
                (script.LEVEL_INFO, script.VALUE_REPLACED, "secret_s", "secret_s", "rep", "Open", 1, "3"),
                (script.LEVEL_INFO, script.VALUE_UNCHECKED, "secret_many", "secret_many", None, None, 2, "1, 2"),
            ],
        )

    def test_result_file_lists_what_the_upload_file_holds(self) -> None:
        a, b = self.sheets(
            ["ID", "Summary", "secret_s", "secret_late", "secret_drop", "secret_unused", "Parent"],
            [
                [1, "one", "gone", "x", "d1", None, "p"],
                [2, "two", "rep", None, None, None, "p"],
                [3, "three", "rep", "x", "d3", "u", "p"],
                [4, "four", "only", None, "d4", None, "p"],
                [5, "five", "keep", None, None, None, "p"],
            ],
            ["ID", "Summary", "secret_s", "secret_late"],
            [[9, "one", "Open", "y"]],
            a_indents=[0, 1, 1, 0, 0],
        )
        decisions, _ = script.analyze(a, b)
        new_values = {"gone": None, "rep": "Open", "only": "Open", "keep": "keep", "x": "y"}
        decisions.values = [dataclasses.replace(v, new_value=new_values[v.a_value]) for v in decisions.values]
        # 분석한 뒤에 버린 필드: 값 시트에는 행이 남아 있지만 이관하지 않는다
        decisions.fields = [
            dataclasses.replace(f, b_col=None, compare=False) if f.a_col == "secret_late" else f
            for f in decisions.fields
        ]
        decisions.matches = [
            dataclasses.replace(m, action=script.ACTION_EXCLUDE, b_id=9) if m.summary in ("three", "four") else m
            for m in decisions.matches
        ][::-1]  # 사용자가 매칭 시트를 정렬한 경우
        path = self.dir / "result.xlsx"
        script.write_result(path, a, b, decisions)
        workbook = load_workbook(path)
        self.assertEqual(workbook.sheetnames, ["개요", "아이템별", "값 변경", "이관하지 않은 필드"])
        self.assertEqual(
            list(workbook["아이템별"].iter_rows(values_only=True)),
            [
                tuple(script.RESULT_ITEM_HEADERS),
                (1, "one", "(최상위)", "업데이트", 9, 2),
                (2, "two", "one", "신규 생성", None, 3),
                (3, "three", "one", "이관 제외", None, 4),
                (4, "four", "(최상위)", "이관 제외", None, 5),
                (5, "five", "(최상위)", "신규 생성", None, 6),
            ],
        )
        self.assertEqual(
            list(workbook["값 변경"].iter_rows(values_only=True)),
            [
                tuple(script.RESULT_VALUE_HEADERS),
                ("값 비움", "secret_s", "secret_s", "gone", None, 1, "1"),
                ("값 바꿈", "secret_s", "secret_s", "rep", "Open", 1, "2"),
            ],
        )
        self.assertEqual(
            list(workbook["이관하지 않은 필드"].iter_rows(values_only=True)),
            [tuple(script.RESULT_FIELD_HEADERS), ("secret_late", 1, "1"), ("secret_drop", 1, "1")],
        )
        counts = {row[0]: row[1] for row in workbook["개요"].iter_rows(values_only=True) if row[1] is not None}
        self.assertEqual(
            counts,
            {
                "항목": "건수",
                "업데이트": 1,
                "신규 생성": 2,
                "이관 제외": 2,
                "값 바꿈": 1,
                "값 비움": 1,
                "이관하지 않은 필드": 2,
            },
        )

    def test_rerun_flags_resolved_duplicate_when_b_candidates_change(self) -> None:
        # 중복을 새로 만듦으로 정해 올린 뒤 B를 다시 내보내면 제안은 여전히 중복이지만 B 후보가 바뀐다
        a_rows = [[1, "secretD"], [2, "secretD"]]
        a, b = self.sheets(["ID", "Summary"], a_rows, ["ID", "Summary"], [[101, "secretD"]])
        first, _ = script.analyze(a, b)
        path = self.dir / "secret_결정표.xlsx"
        script.write_decisions(path, first, b)
        saved = script.read_decisions(path)
        for match in saved.matches:
            match.action = "새로 만듦"
        a, b = self.sheets(
            ["ID", "Summary"], a_rows, ["ID", "Summary"], [[101, "secretD"], [201, "secretD"]]
        )
        decisions, stats = script.analyze(a, b, saved)
        self.assertEqual([m.action for m in decisions.matches], ["새로 만듦", "새로 만듦"])
        self.assertTrue(all(script.NOTE_B_CHANGED in m.note for m in decisions.matches))
        self.assertEqual(stats.recheck, 2)

    def test_rerun_maps_field_once_b_gains_column_but_keeps_cleared_field(self) -> None:
        a_headers = ["ID", "Summary", "secret_s", "secret_t"]
        a_rows = [[1, "one", "p", "q"]]
        a, b = self.sheets(a_headers, a_rows, ["ID", "Summary", "secret_t"], [[9, "one", "q"]])
        first, _ = script.analyze(a, b)
        self.assertEqual([f.b_col for f in first.fields], [None, "secret_t"])
        path = self.dir / "secret_결정표.xlsx"
        script.write_decisions(path, first, b)
        saved = script.read_decisions(path)
        saved.fields[1].b_col, saved.fields[1].compare = None, False  # 사용자가 비움
        a, b = self.sheets(a_headers, a_rows, ["ID", "Summary", "secret_s", "secret_t"], [[9, "one", "p", "q"]])
        again, _ = script.analyze(a, b, saved)
        self.assertEqual([f.b_col for f in again.fields], ["secret_s", None])


class DecisionFileTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "secret_결정표.xlsx"
        b_path = write_export(
            self.dir / "b.xlsx",
            ["ID", "Summary", "secret_s", "secret_t"],
            [[9, "x", "Open", "p"], [8, "y", "Closed", "q"], [7, "z", "Open", None]],
        )
        self.b = script.read_export(b_path, side="B", sheet=0, header_row=1, summary_col=None, with_hierarchy=False)
        self.decisions = script.Decisions(
            [
                script.FieldDecision("secret_s", "secret_s", True, "secret_s", "secret_s", True),
                script.FieldDecision("secret_d", None, False, None),
                script.FieldDecision("secret_typo", "secret_nope", True, None, None, False),
            ],
            [
                script.ValueDecision("secret_s", "old", "Closed", 2),
                script.ValueDecision("secret_s", "gone", None, 1),
            ],
            [
                script.MatchDecision(2, "one", 101, "덮어씀", "", 101, "덮어씀"),
                script.MatchDecision(3, None, None, "새로 만듦", "Summary 없음"),
                script.MatchDecision(4, "dup", None, "중복", "메모"),
            ],
        )

    def test_roundtrip(self) -> None:
        script.write_decisions(self.path, self.decisions, self.b)
        self.assertEqual(script.read_decisions(self.path), self.decisions)
        self.assertEqual([p.name for p in self.dir.iterdir() if p.suffix == ".tmp"], [])

    def test_layout(self) -> None:
        script.write_decisions(self.path, self.decisions, self.b)
        wb = load_workbook(self.path)
        self.assertEqual(wb.sheetnames, ["필드", "값", "매칭", "_목록"])
        self.assertEqual(wb["_목록"].sheet_state, "hidden")
        self.assertTrue(wb["필드"].column_dimensions["D"].hidden)
        self.assertTrue(all(wb["필드"].column_dimensions[c].hidden for c in "EF"))
        self.assertTrue(all(wb["매칭"].column_dimensions[c].hidden for c in "FG"))
        self.assertFalse(wb["매칭"].column_dimensions["H"].hidden)  # 중복을 정할 때 B 후보 id를 본다
        self.assertEqual([c.value for c in wb["필드"][1]], script.FIELD_HEADERS)
        self.assertEqual([c.value for c in wb["매칭"][1]], [*script.MATCH_HEADERS, "A id"])
        self.assertGreaterEqual(len(wb["매칭"].data_validations.dataValidation), 1)
        lists = wb["_목록"]
        self.assertEqual([c.value for c in lists["A"]], ["B 후보 열", "secret_s", "secret_t"])
        self.assertEqual([c.value for c in lists["B"]], ["secret_s", "Open", "Closed"])
        formulas = [v.formula1 for v in wb["값"].data_validations.dataValidation]
        self.assertEqual(formulas, ["'_목록'!$B$2:$B$3"])

    def test_formula_like_text_stays_text(self) -> None:
        self.decisions.values[0].a_value = "=secret()"
        script.write_decisions(self.path, self.decisions, self.b)
        self.assertEqual(load_workbook(self.path)["값"]["B2"].data_type, "s")
        self.assertEqual(script.read_decisions(self.path).values[0].a_value, "=secret()")

    def test_float_and_text_b_id_parse(self) -> None:
        script.write_decisions(self.path, self.decisions, self.b)
        wb = load_workbook(self.path)
        wb["매칭"]["C2"] = 1234.0
        wb["매칭"]["C3"] = "1234"
        wb["매칭"]["C4"] = "abc"
        wb.save(self.path)
        self.assertEqual([m.b_id for m in script.read_decisions(self.path).matches], [1234, 1234, None])

    def test_missing_sheet_raises(self) -> None:
        script.write_decisions(self.path, self.decisions, self.b)
        wb = load_workbook(self.path)
        del wb["매칭"]
        wb.save(self.path)
        with self.assertRaises(script.MigrationError):
            script.read_decisions(self.path)

    def test_paths(self) -> None:
        self.assertEqual(script.decision_path(Path("x/secret.xlsx")), Path("x/secret_결정표.xlsx"))
        self.assertEqual(script.upload_path(Path("x/secret.xlsx")), Path("x/secret_B업로드.xlsx"))
        self.assertEqual(script.result_path(Path("x/secret.xlsx")), Path("x/secret_결과정리.xlsx"))

    def written(self) -> Any:
        script.write_decisions(self.path, self.decisions, self.b)
        return load_workbook(self.path)

    def test_trailing_empty_rows_are_ignored(self) -> None:
        wb = self.written()
        for name in ("필드", "값", "매칭"):
            wb[name].cell(row=wb[name].max_row + 3, column=1).fill = script.EDIT_FILL
        wb.save(self.path)
        self.assertEqual(script.read_decisions(self.path), self.decisions)

    def test_blank_middle_row_raises_fixed_message(self) -> None:
        wb = self.written()
        for col in range(1, 6):
            wb["매칭"].cell(row=3, column=col).value = None
        wb.save(self.path)
        with self.assertRaises(script.MigrationError) as ctx:
            script.read_decisions(self.path)
        self.assertEqual(str(ctx.exception), script.BAD_FORMAT)
        self.assertIn("중간에 빈 행", script.BAD_FORMAT)

    def test_garbage_file_raises_without_name(self) -> None:
        for name, data in (("secret_bad.xlsx", b"not a zip"), ("secret_empty.xlsx", b""), ("secret.txt", b"x")):
            bad = self.dir / name
            bad.write_bytes(data)
            with self.assertRaises(script.MigrationError) as ctx:
                script.read_decisions(bad)
            self.assertNotIn("secret", str(ctx.exception))

    def test_numeric_cells_read_as_ruled(self) -> None:
        wb = self.written()
        wb["값"]["C2"] = 3
        wb["값"]["D3"] = None
        wb["매칭"]["A2"] = 2.0
        wb.save(self.path)
        read = script.read_decisions(self.path)
        self.assertEqual((read.values[0].new_value, read.values[1].count, read.matches[0].a_row), ("3", 0, 2))

    def test_filled_b_id_that_is_not_one_id_is_not_read_as_blank(self) -> None:
        for value, expected in (
            (None, (None, False)),
            ("  ", (None, False)),
            (201, (201, False)),
            (" 201 ", (201, False)),
            ("201, 202", (None, True)),
            ("ID 201", (None, True)),
            ("\u200b201", (None, True)),
        ):
            with self.subTest(value=value):
                wb = self.written()
                wb["매칭"]["C2"] = value
                wb.save(self.path)
                match = script.read_decisions(self.path).matches[0]
                self.assertEqual((match.b_id, match.bad_b_id), expected)

    def test_save_failure_keeps_original_and_cleans_temp(self) -> None:
        script.write_decisions(self.path, self.decisions, self.b)
        before = self.path.read_bytes()
        self.decisions.fields.clear()
        with (
            mock.patch.object(script.os, "replace", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            script.write_decisions(self.path, self.decisions, self.b)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name != "b.xlsx"], [self.path.name])

    def test_validations_and_fills(self) -> None:
        wb = self.written()
        field_formulas = [v.formula1 for v in wb["필드"].data_validations.dataValidation]
        self.assertIn('"예,아니오"', field_formulas)
        match_rules = {str(v.sqref)[0]: v for v in wb["매칭"].data_validations.dataValidation}
        self.assertEqual(match_rules["D"].formula1, '"덮어씀,새로 만듦,제외,중복"')
        self.assertEqual((match_rules["C"].type, match_rules["C"].allow_blank), ("whole", True))
        for rule in match_rules.values():
            self.assertTrue(rule.showInputMessage)
            self.assertLessEqual(max(len(rule.prompt), len(rule.error or "")), 255)  # Excel 한도
        for name in ("필드", "매칭"):
            self.assertTrue(all(v.showErrorMessage for v in wb[name].data_validations.dataValidation))
        self.assertFalse(any(v.showErrorMessage for v in wb["값"].data_validations.dataValidation))
        for ref in ("C2", "D2"):
            self.assertEqual(wb["매칭"][ref].fill.fgColor.rgb, "00FFF2CC")
        for ref in ("E2", "F2"):  # 숨김 제안 열은 노란 칸이 아니다
            self.assertNotEqual(wb["필드"][ref].fill.fgColor.rgb, "00FFF2CC")
        self.assertNotEqual(wb["매칭"]["A2"].fill.fgColor.rgb, "00FFF2CC")


class CheckDecisionsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.a_rows = [[1, "one", "x", "p"], [2, "two", "y", "q"], [3, "three", "z", "r"]]
        self.a, self.b = self.read(self.a_rows)
        self.decisions, _ = script.analyze(self.a, self.b)

    def read(self, a_rows: list[list[Any]]) -> tuple[Any, Any]:
        headers = ["ID", "Summary", "st", "other"]
        a_path = write_export(self.dir / "a.xlsx", headers, a_rows)
        b_path = write_export(self.dir / "b.xlsx", headers, [[101, "one", "x", "p"], [102, "two", "y", "q"]])
        options: dict[str, Any] = {"sheet": 0, "header_row": 1, "summary_col": None}
        a = script.read_export(a_path, side="A", with_hierarchy=True, **options)
        b = script.read_export(b_path, side="B", with_hierarchy=False, **options)
        return a, b

    def broken(self, *, fields: Any = None, matches: Any = None) -> list[Any]:
        decisions = dataclasses.replace(
            self.decisions,
            fields=fields if fields is not None else self.decisions.fields,
            matches=matches if matches is not None else self.decisions.matches,
        )
        return script.check_decisions(decisions, self.a, self.b)

    def test_clean_decisions_have_no_problems(self) -> None:
        self.assertEqual(self.broken(), [])

    def test_each_problem_kind(self) -> None:
        f, m = self.decisions.fields, self.decisions.matches
        replace = dataclasses.replace
        P = script.Problem
        cases: list[tuple[str, dict[str, Any], list[Any]]] = [
            (
                "unknown b",
                {"fields": [replace(f[0], b_col="nope", compare=False), f[1]]},
                [P(script.FIELD_UNKNOWN_B, "필드", 2)],
            ),
            (
                "dup b",
                {"fields": [f[0], replace(f[1], b_col="st", compare=False)]},
                [P(script.FIELD_DUP_B, "필드", 2), P(script.FIELD_DUP_B, "필드", 3)],
            ),
            (
                "stale field",
                {"fields": [replace(f[0], compared_b_col="old"), f[1]]},
                [P(script.FIELD_STALE, "필드", 2)],
            ),
            ("a changed", {"fields": f[:1]}, [P(script.FIELD_A_CHANGED, "필드", 1)]),
            ("dropped field", {"fields": [replace(f[0], b_col=None, compare=False), f[1]]}, []),
            ("stale match", {"matches": m[:2]}, [P(script.MATCH_STALE, "매칭", 1)]),
            (
                "dup",
                {"matches": [m[0], m[1], replace(m[2], action="중복")]},
                [P(script.MATCH_DUP, "매칭", 4)],
            ),
            (
                "no id",
                {"matches": [replace(m[0], b_id=999), m[1], m[2]]},
                [P(script.MATCH_NO_ID, "매칭", 2)],
            ),
            (
                "overwrite without id",
                {"matches": [replace(m[0], b_id=None), m[1], m[2]]},
                [P(script.MATCH_BLANK_ID, "매칭", 2)],
            ),
            (
                "filled but not one id",
                {
                    "matches": [
                        replace(m[0], b_id=None, bad_b_id=True),
                        replace(m[1], action="제외", b_id=None, bad_b_id=True),
                        replace(m[2], bad_b_id=True),  # 새로 만듦은 B id를 쓰지 않는다
                    ]
                },
                [P(script.MATCH_BAD_ID, "매칭", 2), P(script.MATCH_BAD_ID, "매칭", 3)],
            ),
            (
                "same id",
                {"matches": [m[0], replace(m[1], b_id=101), m[2]]},
                [P(script.MATCH_SAME_ID, "매칭", 2), P(script.MATCH_SAME_ID, "매칭", 3)],
            ),
            (
                "bad action only",
                {"matches": [m[0], m[1], replace(m[2], action="foo", b_id=101)]},
                [P(script.MATCH_BAD_ACTION, "매칭", 4)],
            ),
            ("create ignores id", {"matches": [m[0], m[1], replace(m[2], b_id=999)]}, []),
            (
                "exclude may share id or leave it blank",
                {"matches": [m[0], replace(m[1], action="제외", b_id=101), replace(m[2], action="제외")]},
                [],
            ),
            (
                "exclude with unknown id",
                {"matches": [m[0], m[1], replace(m[2], action="제외", b_id=999)]},
                [P(script.MATCH_NO_ID, "매칭", 4)],
            ),
            (
                "no summary after whole-sheet problem",
                {"matches": [m[0], m[1], replace(m[2], summary=None)]},
                [P(script.MATCH_STALE, "매칭", 1), P(script.MATCH_NO_SUMMARY, "매칭", 4)],
            ),
        ]
        for name, changes, expected in cases:
            with self.subTest(name):
                self.assertEqual(self.broken(**changes), expected)

    def test_problems_are_ordered_and_not_repeated(self) -> None:
        f, m = self.decisions.fields, self.decisions.matches
        matches = [dataclasses.replace(m[0], b_id=101), dataclasses.replace(m[1], b_id=101), m[2]]
        fields = [dataclasses.replace(f[0], b_col="nope"), f[1]]
        self.assertEqual(
            self.broken(fields=fields, matches=matches),
            [
                script.Problem(script.FIELD_UNKNOWN_B, "필드", 2),
                script.Problem(script.FIELD_STALE, "필드", 2),
                script.Problem(script.MATCH_SAME_ID, "매칭", 2),
                script.Problem(script.MATCH_SAME_ID, "매칭", 3),
            ],
        )

    def test_excluded_record_may_lack_summary(self) -> None:
        a, b = self.read([*self.a_rows, [4, None, "x", "p"]])
        decisions, _ = script.analyze(a, b)
        self.assertEqual(
            script.check_decisions(decisions, a, b), [script.Problem(script.MATCH_NO_SUMMARY, "매칭", 5)]
        )
        decisions.matches[3].action = script.ACTION_EXCLUDE
        self.assertEqual(script.check_decisions(decisions, a, b), [])

    def test_changed_a_file_is_stale(self) -> None:
        a, _ = self.read([*self.a_rows, [4, "four", "x", "p"]])
        problems = script.check_decisions(self.decisions, a, self.b)
        self.assertIn(script.Problem(script.MATCH_STALE, "매칭", 1), problems)


class WriteUploadFileTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def build(
        self,
        a_headers: list[str],
        a_rows: list[list[Any]],
        b_rows: list[list[Any]],
        indents: list[int] | None = None,
    ) -> tuple[Path, Any, Any, Any]:
        a_path = write_export(self.dir / "a_secret.xlsx", a_headers, a_rows, indents)
        b_path = write_export(self.dir / "b_secret.xlsx", ["id", "Summary", "B_a"], b_rows)
        options: dict[str, Any] = {"sheet": 0, "header_row": 1, "summary_col": None}
        a = script.read_export(a_path, side="A", with_hierarchy=True, **options)
        b = script.read_export(b_path, side="B", with_hierarchy=False, **options)
        decisions, _ = script.analyze(a, b)
        return a_path, a, b, decisions

    def write(self, a_path: Path, a: Any, b: Any, decisions: Any) -> tuple[Any, Path]:
        out = self.dir / "out_secret.xlsx"
        stats = script.write_upload_file(a_path, a, b, decisions, out, sheet=0, header_row=1)
        return stats, out

    def reread(self, out: Path) -> Any:
        return script.read_export(
            out, side="A", sheet=0, header_row=1, summary_col=None, with_hierarchy=True
        )

    def test_output_rereads_as_same_records_with_b_ids_on_first_row(self) -> None:
        a_path, a, b, decisions = self.build(
            ["ID", "Summary", "B_a"],
            [[1, "one", "x"], [None, None, "y"], [2, "two", "z"]],
            [[101, "one", "x"]],
        )
        stats, out = self.write(a_path, a, b, decisions)
        sheet = load_workbook(out).worksheets[0]
        self.assertEqual([c.value for c in sheet[1]], ["id", "Summary", "B_a"])
        self.assertEqual([sheet.cell(row=r, column=1).value for r in (2, 3, 4)], [101, None, None])
        again = self.reread(out)
        self.assertEqual(len(again.records), 2)
        self.assertEqual(again.id_col, "id")
        self.assertEqual((stats.overwrite, stats.create, stats.moved), (1, 1, 0))

    def test_headers_renamed_dropped_and_id_inserted_when_missing(self) -> None:
        a_path, a, b, decisions = self.build(
            ["Summary", "secret_a", "secret_drop"],
            [["one", "x", "p"]],
            [[101, "one", "x"]],
        )
        fields = [
            dataclasses.replace(f, b_col="B_a" if f.a_col == "secret_a" else None, compare=False, compared_b_col=None)
            for f in decisions.fields
        ]
        decisions = dataclasses.replace(decisions, fields=fields, values=[])
        stats, out = self.write(a_path, a, b, decisions)
        sheet = load_workbook(out).worksheets[0]
        self.assertEqual([c.value for c in sheet[1]], ["id", "Summary", "B_a"])
        self.assertEqual([c.value for c in sheet[2]], [101, "one", "x"])
        self.assertEqual((stats.columns_kept, stats.columns_dropped), (1, 1))

    def test_values_replaced_and_blanked_per_cell(self) -> None:
        a_path, a, b, decisions = self.build(
            ["ID", "Summary", "B_a"],
            [[1, "one", "x"], [None, None, "y"], [2, "two", "z"], [3, "three", "w"]],
            [[101, "one", "q"]],
        )
        values = [
            dataclasses.replace(v, new_value={"x": "X2", "y": "Y2", "z": None}.get(v.a_value, v.a_value))
            for v in decisions.values
        ]
        decisions = dataclasses.replace(decisions, values=values)
        stats, out = self.write(a_path, a, b, decisions)
        sheet = load_workbook(out).worksheets[0]
        self.assertEqual([sheet.cell(row=r, column=3).value for r in (2, 3, 4, 5)], ["X2", "Y2", None, "w"])
        self.assertEqual((stats.replaced_cells, stats.blanked_cells), (2, 1))

    def test_moved_block_goes_to_end_as_top_level(self) -> None:
        a_path, a, b, decisions = self.build(
            ["ID", "Summary", "B_a"],
            [[1, "P", "x"], [2, "C", "x"], [3, "C1", "x"], [4, "Q", "x"]],
            [[101, "C", "x"]],
            indents=[0, 1, 2, 0],
        )
        stats, out = self.write(a_path, a, b, decisions)
        sheet = load_workbook(out).worksheets[0]
        self.assertEqual([sheet.cell(row=r, column=2).value for r in (2, 3, 4, 5)], ["P", "Q", "C", "C1"])
        self.assertEqual([sheet.cell(row=r, column=2).alignment.indent for r in (2, 3, 4, 5)], [0, 0, 0, 1])
        again = self.reread(out)
        names = list(again.records["Summary"])
        self.assertEqual(names, ["P", "Q", "C", "C1"])
        parents = list(again.records["parent_row_id"])
        self.assertTrue(pd.isna(parents[-2]))
        self.assertEqual(parents[-1], again.records["_row_id"].iloc[-2])
        self.assertEqual(stats.moved, 1)

    def test_moved_block_with_continuation_rows(self) -> None:
        a_path, a, b, decisions = self.build(
            ["ID", "Summary", "B_a"],
            [[1, "P", "x"], [2, "C", "x"], [None, None, "y"], [3, "C1", "x"], [None, None, "z"], [4, "Q", "x"]],
            [[101, "C", "x"]],
            indents=[0, 1, 0, 2, 0, 0],
        )
        stats, out = self.write(a_path, a, b, decisions)
        sheet = load_workbook(out).worksheets[0]
        rows = range(2, 8)
        self.assertEqual([sheet.cell(row=r, column=2).value for r in rows], ["P", "Q", "C", None, "C1", None])
        self.assertEqual([sheet.cell(row=r, column=1).value for r in rows], [None, None, 101, None, None, None])
        self.assertEqual([sheet.cell(row=r, column=3).value for r in rows], ["x", "x", "x", "y", "x", "z"])
        again = self.reread(out)
        self.assertEqual(list(again.records["Summary"]), ["P", "Q", "C", "C1"])
        self.assertEqual(list(again.records["depth"]), [0, 0, 0, 1])
        self.assertEqual(again.records["B_a"].tolist()[2:], [["x", "y"], ["x", "z"]])
        parents = list(again.records["parent_row_id"])
        self.assertEqual(parents[3], again.records["_row_id"].iloc[2])
        self.assertEqual(stats.moved, 1)

    def exclude_second(self, b_id: int | None) -> tuple[Any, Any]:
        """P(새로) > X(제외) > C(새로, 두 줄) > C1(새로), Q(새로)를 쓴다."""
        a_path, a, b, decisions = self.build(
            ["ID", "Summary", "B_a"],
            [[1, "P", "x"], [2, "X", "x"], [3, "C", "x"], [None, None, "y"], [4, "C1", "x"], [5, "Q", "x"]],
            [[101, "X", "x"]],
            indents=[0, 1, 2, 0, 3, 0],
        )
        decisions.matches[1].action = script.ACTION_EXCLUDE
        decisions.matches[1].b_id = b_id
        self.assertEqual(script.check_decisions(decisions, a, b), [])
        stats, out = self.write(a_path, a, b, decisions)
        self.assertEqual((stats.overwrite, stats.create, stats.excluded, stats.moved), (0, 4, 1, 0))
        return load_workbook(out).worksheets[0], self.reread(out)

    def test_excluded_record_with_b_id_keeps_children_under_that_item(self) -> None:
        sheet, again = self.exclude_second(101)
        self.assertEqual([c.value for c in sheet[1]], ["id", "Summary", "B_a", "parent"])
        self.assertEqual(
            [[c.value for c in row] for row in sheet.iter_rows(min_row=2)],
            [
                [None, "P", "x", None],
                [None, "Q", "x", None],
                [None, "C", "x", 101],
                [None, None, "y", None],
                [None, "C1", "x", None],
            ],
        )
        self.assertEqual(list(again.records["depth"]), [0, 0, 0, 1])

    def test_excluded_record_without_b_id_lifts_children(self) -> None:
        sheet, again = self.exclude_second(None)
        self.assertEqual([c.value for c in sheet[1]], ["id", "Summary", "B_a"])
        self.assertEqual(list(again.records["Summary"]), ["P", "C", "C1", "Q"])
        self.assertEqual(list(again.records["depth"]), [0, 1, 2, 0])

    def test_unmoved_indent_is_kept(self) -> None:
        a_path, a, b, decisions = self.build(
            ["ID", "Summary", "B_a"],
            [[1, "P", "x"], [2, "C", "x"]],
            [[101, "P", "x"], [102, "C", "x"]],
            indents=[0, 1],
        )
        _, out = self.write(a_path, a, b, decisions)
        sheet = load_workbook(out).worksheets[0]
        self.assertEqual(sheet.cell(row=3, column=2).alignment.indent, 1)

    def test_formula_like_text_stays_text(self) -> None:
        a_path, a, b, decisions = self.build(["ID", "Summary", "B_a"], [[1, "one", "x"]], [[101, "one", "x"]])
        workbook = load_workbook(a_path)
        cell = workbook.worksheets[0]["C2"]
        cell.value = "=secret"
        cell.data_type = "s"  # 수식이 아닌 글자로 저장
        workbook.save(a_path)
        a = script.read_export(a_path, side="A", sheet=0, header_row=1, summary_col=None, with_hierarchy=True)
        decisions = dataclasses.replace(decisions, fields=[dataclasses.replace(decisions.fields[0], compare=False)])
        _, out = self.write(a_path, a, b, dataclasses.replace(decisions, values=[]))
        cell = load_workbook(out).worksheets[0].cell(row=2, column=3)
        self.assertEqual((cell.data_type, cell.value), ("s", "=secret"))

    def test_source_file_is_unchanged(self) -> None:
        a_path, a, b, decisions = self.build(["ID", "Summary", "B_a"], [[1, "one", "x"]], [[101, "one", "x"]])
        before = hashlib.sha256(a_path.read_bytes()).hexdigest()
        self.write(a_path, a, b, decisions)
        self.assertEqual(hashlib.sha256(a_path.read_bytes()).hexdigest(), before)

    def test_identity_decision_keeps_original_type(self) -> None:
        a_path, a, b, decisions = self.build(
            ["ID", "Summary", "B_a", "B_d"],
            [[1, "one", 5, datetime(2026, 1, 2)]],
            [[101, "one", "q", "r"]],
        )
        fields = [dataclasses.replace(f, b_col=f.a_col, compare=True, compared_b_col=f.a_col) for f in decisions.fields]
        stamp = "2026-01-02 00:00:00"
        values = [script.ValueDecision("B_a", "5", "5", 1), script.ValueDecision("B_d", stamp, stamp, 1)]
        decisions = dataclasses.replace(decisions, fields=fields, values=values)
        stats, out = self.write(a_path, a, b, decisions)
        sheet = load_workbook(out).worksheets[0]
        self.assertEqual((type(sheet["C2"].value), type(sheet["D2"].value)), (int, datetime))
        self.assertEqual((stats.replaced_cells, stats.blanked_cells), (0, 0))


def display_width(line: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in line)


class MainTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="secret_")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patcher = mock.patch.object(script, "clear_screen")
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_safe_screen(self, text: str) -> None:
        self.assertNotIn("secret", text)
        self.assertLessEqual(len(text.splitlines()), 40)
        self.assertLessEqual(max(map(display_width, text.splitlines())), 120)

    def run_main(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = script.main(list(args))
        return code, out.getvalue()

    def make(
        self,
        a_rows: list[list[Any]] | None = None,
        b_headers: list[str] | None = None,
    ) -> tuple[Path, Path]:
        a_rows = a_rows or [[1, "secret one", "secret_x"], [2, "secret two", "secret_y"]]
        a = write_export(self.dir / "a_secret.xlsx", ["ID", "Summary", "secret_col"], a_rows)
        b = write_export(
            self.dir / "b_secret.xlsx",
            b_headers or ["id", "Summary", "secret_col"],
            [[101, "secret one", "secret_x"]],
        )
        return a, b

    def test_analyze_then_convert(self) -> None:
        a, b = self.make()
        code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 0)
        self.assert_safe_screen(text)
        self.assertTrue(script.decision_path(a).exists())
        code, text = self.run_main("convert", str(a), str(b))
        self.assertEqual(code, 0)
        self.assert_safe_screen(text)
        self.assertTrue(script.upload_path(a).exists())
        items = load_workbook(script.result_path(a))["아이템별"]
        self.assertEqual([c.value for c in items["D"]], ["처리 결과", "업데이트", "신규 생성"])

    def test_rerun_analyze_keeps_user_edits(self) -> None:
        a, b = self.make()
        self.run_main("analyze", str(a), str(b))
        path = script.decision_path(a)
        workbook = load_workbook(path)
        workbook[script.SHEET_FIELDS]["B2"].value = None
        workbook.save(path)
        code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 0)
        self.assert_safe_screen(text)
        self.assertIsNone(script.read_decisions(path).fields[0].b_col)

    def test_analyze_writes_review_file(self) -> None:
        a, b = self.make()
        code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 0)
        self.assert_safe_screen(text)
        self.assertIn("검토 목록: 필수 0건, 확인 권장 1건, 참고 0건", text)
        workbook = load_workbook(script.review_path(a))
        self.assertEqual(workbook.sheetnames, ["개요", "아이템별", "값·필드별"])
        self.assertEqual([c.value for c in workbook["아이템별"][1]], script.REVIEW_ITEM_HEADERS)
        values = workbook["값·필드별"]
        self.assertEqual([c.value for c in values[1]], script.REVIEW_VALUE_HEADERS)
        self.assertEqual([values.cell(row=2, column=c).value for c in (1, 3, 5, 10)], [
            script.VALUE_UNKNOWN, "secret_col", "secret_y", "2"
        ])
        self.assertEqual(values.max_row, 2)

    def test_match_sheet_shows_a_id_and_reads_older_file_without_it(self) -> None:
        a, b = self.make()
        self.run_main("analyze", str(a), str(b))
        path = script.decision_path(a)
        workbook = load_workbook(path)
        sheet = workbook[script.SHEET_MATCHES]
        self.assertEqual([c.value for c in sheet["I"]], ["A id", 1, 2])
        sheet.delete_cols(9)  # A id 열이 없던 예전 결정표
        sheet["C2"].value = None
        sheet["D2"].value = "새로 만듦"
        workbook.save(path)
        code, _ = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 0)
        sheet = load_workbook(path)[script.SHEET_MATCHES]
        self.assertEqual([c.value for c in sheet["I"]], ["A id", 1, 2])
        self.assertEqual(sheet["D2"].value, "새로 만듦")

    def test_analyze_screen_shows_b_hierarchy_and_parent_pairs(self) -> None:
        a = write_export(
            self.dir / "a_secret.xlsx", ["ID", "Summary"], [[1, "c1"], [2, "ov"], [3, "c2"], [4, "ov"]], [0, 1, 0, 1]
        )
        b = write_export(self.dir / "b_secret.xlsx", ["id", "Summary"], [[101, "c1"], [102, "ov"]], [0, 1])
        code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 0, text)
        self.assert_safe_screen(text)
        self.assertIn("  계층: A 하위 레코드 2건 (가장 깊은 단계 1), B 하위 아이템 1건", text.splitlines())
        self.assertIn("  매칭: 덮어씀 2 (그중 부모로 짝지음 1), 새로 만듦 2, 중복 0", text.splitlines())

    def test_excluding_in_match_sheet(self) -> None:
        headers = ["ID", "Summary"]
        rows = [[1, "secret p"], [2, "secret c"], [3, "secret q"]]
        a = write_export(self.dir / "a_secret.xlsx", headers, rows, [0, 1, 0])
        b = write_export(self.dir / "b_secret.xlsx", headers, [[101, "secret q"]])
        self.run_main("analyze", str(a), str(b))
        path = script.decision_path(a)
        workbook = load_workbook(path)
        sheet = workbook[script.SHEET_MATCHES]
        self.assertIn("제외", sheet.data_validations.dataValidation[0].formula1)
        sheet["D2"].value = sheet["D4"].value = "제외"
        workbook.save(path)
        code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 0, text)
        self.assert_safe_screen(text)
        self.assertIn(
            "  매칭: 덮어씀 0, 새로 만듦 1, 중복 0, 제외 2 (그중 하위가 위 단계로 올라감 1)", text.splitlines()
        )
        code, text = self.run_main("convert", str(a), str(b))
        self.assertEqual(code, 0, text)
        self.assert_safe_screen(text)
        self.assertIn("[변환] 덮어씀 0, 새로 만듦 1, 제외 2", text.splitlines())
        sheet = load_workbook(script.upload_path(a)).worksheets[0]
        self.assertEqual([c.value for c in sheet["B"]], ["Summary", "secret c"])

    def test_convert_stops_on_duplicates(self) -> None:
        a, b = self.make([[1, "secret one", "secret_x"], [2, "secret one", "secret_y"]])
        self.run_main("analyze", str(a), str(b))
        code, text = self.run_main("convert", str(a), str(b))
        self.assertEqual(code, 1)
        self.assertIn(f"   문제: {script.MATCH_DUP}", text.splitlines())
        self.assert_safe_screen(text)
        self.assertFalse(script.upload_path(a).exists())
        self.assertFalse(script.result_path(a).exists())

    def test_analyze_screen_shows_hierarchy_line(self) -> None:
        a, b = self.make()
        workbook = load_workbook(a)
        sheet = workbook.worksheets[0]
        sheet.append([3, "secret three", "secret_z"])
        sheet.cell(row=3, column=2).alignment = Alignment(indent=1)
        sheet.cell(row=4, column=2).alignment = Alignment(indent=2)
        workbook.save(a)
        code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 0)
        lines = text.splitlines()
        self.assertEqual(lines[1], "  계층: A 하위 레코드 2건 (가장 깊은 단계 2), B 하위 아이템 0건")
        self.assertFalse(any("앞 공백" in line for line in lines))
        self.assert_safe_screen(text)

    def test_analyze_screen_warns_about_space_indented_summary(self) -> None:
        a, b = self.make([[1, "secret one", "secret_x"], [2, "  secret two", "secret_y"]])
        code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 0)
        lines = text.splitlines()
        self.assertEqual(lines[1], "  계층: A 하위 레코드 0건 (가장 깊은 단계 0), B 하위 아이템 0건")
        self.assertIn("  경고: Summary 앞 공백 1건 -> 계층은 셀 들여쓰기 서식으로만 읽습니다", lines)
        self.assert_safe_screen(text)

    def test_analyze_screen_warns_when_b_changed(self) -> None:
        a, b = self.make()
        self.run_main("analyze", str(a), str(b))
        path = script.decision_path(a)
        workbook = load_workbook(path)
        workbook[script.SHEET_MATCHES]["D2"].value = script.ACTION_CREATE  # 사용자가 덮어씀을 새로 만듦으로 고침
        workbook.save(path)
        workbook = load_workbook(b)
        workbook.worksheets[0].append([102, "secret one", "secret_q"])  # B에 같은 Summary가 하나 더 생김
        workbook.save(b)
        code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 0)
        self.assertIn("  경고: B가 바뀌어 다시 확인할 매칭 1건", text.splitlines())
        self.assert_safe_screen(text)

    def test_usage_errors_do_not_print_what_was_typed(self) -> None:
        a, b = self.make()
        expected = "실패: 명령 형식이 맞지 않습니다 -> 예: analyze A.xlsx B.xlsx (옵션은 -h)"
        cases = [
            ("secret_cmd", str(a), str(b)),
            ("analyze", str(a)),
            ("analyze", str(a), str(b), "--header-row", "secret"),
            ("analyze", str(a), str(b), "--secret_option"),
        ]
        for args in cases:
            with self.subTest(args=args[:1] + args[3:]):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code, text = self.run_main(*args)
                self.assertEqual((code, text.splitlines()), (1, [expected]))
                self.assertEqual(err.getvalue(), "")

    def test_keyboard_interrupt_message(self) -> None:
        a, b = self.make()
        with mock.patch.object(script, "read_export", side_effect=KeyboardInterrupt):
            code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual((code, text.splitlines()), (1, ["실패: 중단했습니다 -> 다시 실행해 주세요"]))

    def test_sheet_option_accepts_sheet_named_like_a_number(self) -> None:
        a, b = self.make()
        for path in (a, b):
            workbook = load_workbook(path)
            workbook.worksheets[0].title = "2024"
            workbook.create_sheet("secret_first", 0).append(["junk"])
            workbook.save(path)
        code, text = self.run_main("analyze", str(a), str(b), "--sheet", "2024")
        self.assertEqual(code, 0)
        self.assert_safe_screen(text)

    def test_stop_screen_limits_rows_and_marks_whole_sheet(self) -> None:
        a, b = self.make()
        self.run_main("analyze", str(a), str(b))
        problems = [script.Problem(script.MATCH_DUP, script.SHEET_MATCHES, row) for row in range(2, 15)]
        problems.append(script.Problem(script.FIELD_A_CHANGED, script.SHEET_FIELDS, 1))
        with mock.patch.object(script, "check_decisions", return_value=problems):
            code, text = self.run_main("convert", str(a), str(b))
        self.assertEqual(code, 1)
        self.assertIn("[변환 멈춤] 결정표에서 고칠 곳 14건 (A = 옮길 트래커, B = 받을 트래커)", text.splitlines())
        self.assertIn("1) 매칭 시트 13건: 행 2, 3, 4, 5, 6, 7, 8, 9, 10, 11 외 3", text.splitlines())
        self.assertIn("2) 필드 시트 전체", text.splitlines())
        self.assert_safe_screen(text)

    def test_stop_screen_separates_blank_wrong_and_unknown_b_id(self) -> None:
        a, b = self.make([[1, "secret one", "secret_x"], [2, "secret two", "secret_x"], [3, "secret three", None]])
        self.run_main("analyze", str(a), str(b))
        path = script.decision_path(a)
        workbook = load_workbook(path)
        sheet = workbook[script.SHEET_MATCHES]
        for row, value in ((2, None), (3, "101, 102"), (4, 999)):
            sheet.cell(row=row, column=3).value = value
            sheet.cell(row=row, column=4).value = "덮어씀"
        workbook.save(path)
        saved = datetime(2026, 1, 2, 3, 4)
        script.os.utime(path, (saved.timestamp(), saved.timestamp()))
        code, text = self.run_main("convert", str(a), str(b))
        self.assertEqual(code, 1)
        self.assert_safe_screen(text)
        lines = text.splitlines()
        for number, row, kind in (
            (1, 2, script.MATCH_BLANK_ID),
            (2, 3, script.MATCH_BAD_ID),
            (3, 4, script.MATCH_NO_ID),
        ):
            at = lines.index(f"{number}) 매칭 시트 1건: 행 {row}")
            self.assertEqual(lines[at + 1], f"   문제: {kind}")
            self.assertEqual(lines[at + 2], f"   고치기: {script.STOP_FIXES[kind][0]}")
        self.assertIn("01-02 03:04에 저장한 결정표", text)
        self.assertNotIn(script.OPEN_WARNING, text)

    def test_convert_warns_when_decisions_are_open_in_excel(self) -> None:
        a, b = self.make()
        self.run_main("analyze", str(a), str(b))
        path = script.decision_path(a)
        path.with_name(f"~${path.name}").touch()  # Excel이 열어 둔 동안 만드는 파일
        code, text = self.run_main("convert", str(a), str(b))
        self.assertEqual(code, 0)
        self.assertIn(script.OPEN_WARNING, text.splitlines())
        self.assert_safe_screen(text)
        problems = [script.Problem(script.MATCH_DUP, script.SHEET_MATCHES, 2)]
        with mock.patch.object(script, "check_decisions", return_value=problems):
            code, text = self.run_main("convert", str(a), str(b))
        self.assertEqual(code, 1)
        self.assertIn(script.OPEN_WARNING, text.splitlines())
        self.assert_safe_screen(text)

    def test_convert_without_decisions(self) -> None:
        a, b = self.make()
        code, text = self.run_main("convert", str(a), str(b))
        self.assertEqual(code, 1)
        self.assertIn("analyze를 먼저", text)
        self.assert_safe_screen(text)

    def test_missing_input_file(self) -> None:
        _, b = self.make()
        code, text = self.run_main("analyze", str(self.dir / "none_secret.xlsx"), str(b))
        self.assertEqual(code, 1)
        self.assertIn("옮길 트래커(A) 파일을 찾지 못했습니다", text)
        self.assert_safe_screen(text)

    def test_b_without_id_column_stops(self) -> None:
        a, b = self.make(b_headers=["no", "Summary", "secret_col"])
        code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 1)
        self.assertIn("id 열이 없습니다", text)
        self.assert_safe_screen(text)

    def test_permission_error_message(self) -> None:
        a, b = self.make()
        with mock.patch.object(script, "write_decisions", side_effect=PermissionError("secret path")):
            code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 1)
        self.assertIn("Excel에서 닫고", text)
        self.assert_safe_screen(text)

    def test_unexpected_error_writes_log(self) -> None:
        a, b = self.make()
        with (
            mock.patch.object(script, "read_export", side_effect=RuntimeError("secret detail")),
            mock.patch.object(script.tempfile, "gettempdir", return_value=str(self.dir)),
        ):
            code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 2)
        self.assertIn("RuntimeError", text)
        self.assertIn("%TEMP%\\migrate_tracker_items.log", text)
        self.assert_safe_screen(text)
        self.assertIn("secret detail", (self.dir / "migrate_tracker_items.log").read_text(encoding="utf-8"))

    def test_stop_screen_every_kind_fits_display_width(self) -> None:
        a, b = self.make()
        self.run_main("analyze", str(a), str(b))
        kinds = [
            getattr(script, name)
            for name in dir(script)
            if name.startswith(("FIELD_", "MATCH_")) and isinstance(getattr(script, name), str)
        ]
        self.assertEqual(set(kinds), set(script.STOP_FIXES))
        for kind in kinds:
            with self.subTest(kind=kind):
                problems = [script.Problem(kind, "매칭", 10000 + row) for row in range(10010)]
                with mock.patch.object(script, "check_decisions", return_value=problems):
                    _, text = self.run_main("convert", str(a), str(b))
                self.assertIn("1) 매칭 시트 10010건: 행 10000, 10001,", text)
                self.assertIn("10009 외 10000", text)
                self.assert_safe_screen(text)
        # 모든 종류가 한꺼번에 나오고 결정표까지 열려 있어도 한 화면에 들어간다
        path = script.decision_path(a)
        path.with_name(f"~${path.name}").touch()
        problems = [script.Problem(kind, "매칭", 2) for kind in sorted(kinds, key=lambda k: -len(script.STOP_FIXES[k]))]
        with mock.patch.object(script, "check_decisions", return_value=problems):
            _, text = self.run_main("convert", str(a), str(b))
        self.assertIn("나머지 4종류는 위를 고친 뒤 다시 돌리면 나옵니다.", text.splitlines())
        self.assert_safe_screen(text)

    def test_folder_as_input_and_bad_header_row(self) -> None:
        a, b = self.make()
        code, text = self.run_main("analyze", str(self.dir), str(b))
        self.assertEqual((code, "옮길 트래커(A) 파일을 찾지 못했습니다" in text), (1, True))
        code, text = self.run_main("analyze", str(a), str(b), "--header-row", "0")
        self.assertEqual((code, "1 이상" in text), (1, True))
        self.assert_safe_screen(text)

    def make_failed(self) -> tuple[Path, Path]:
        """업로드 파일과, 앱이 그 업로드에서 내보내는 실패 보고서를 만든다."""
        upload = write_export(
            self.dir / "up_secret.xlsx",
            ["id", "Summary", "secret_col"],
            [
                [None, "secret new", "secret_v"],
                [101, "secret one", "=secret"],
                [None, None, "secret second"],
                [102, "secret two", "secret_x"],
                [103, "secret three", "secret_y"],
            ],
            indents=[0, 1, 0, 2, 0],
        )
        workbook = load_workbook(upload)
        workbook.worksheets[0]["C3"].data_type = "s"  # convert는 '='로 시작하는 값을 글자로 쓴다
        workbook.save(upload)
        locked = "{{'message': 'Field with {} id is not writable on source status 5 or on target status: 5'}}"
        created = pd.DataFrame([{"phase": "insert", "upload_name": "secret new", "error": "secret reason"}])
        updated = pd.DataFrame(
            [
                {"phase": "update", "target_item_id": item_id, "error": error}
                for item_id, error in (
                    (101, locked.format(3)),
                    (102, "secret other reason"),
                    (103, locked.format(1001)),
                )
            ]
        )
        report = self.dir / "report_secret.xlsx"
        # 생성 실패와 합치면 대상 아이템 ID가 실수가 되어 보고서에 101.0으로 적힌다
        UploadWorkbookService().export_failed_upload_report(
            pd.concat([created, updated], ignore_index=True), None, report
        )
        return upload, report

    def test_extract_writes_only_items_locked_by_status(self) -> None:
        upload, report = self.make_failed()
        code, text = self.run_main("extract", str(upload), str(report))
        self.assertEqual(code, 0, text)
        self.assert_safe_screen(text)
        lines = text.splitlines()
        self.assertEqual(lines[0], "[추출] 상태 때문에 수정이 거절된 아이템 2건을 담았습니다.")
        self.assertIn("  거절된 필드 번호: 3번 1건, 1001번 1건", lines)
        self.assertIn("  다른 이유로 실패해 뺀 항목: 2건", lines)
        self.assertNotIn("찾지 못한", text)
        self.assertIn("배치 작업의 '기존 수정'으로", text)
        sheet = load_workbook(script.failed_path(upload)).worksheets[0]
        self.assertEqual(
            [[cell.value for cell in row] for row in sheet.iter_rows()],
            [
                ["id", "Summary", "secret_col"],
                [101, "secret one", "=secret"],
                [None, None, "secret second"],
                [103, "secret three", "secret_y"],
            ],
        )
        self.assertEqual(sheet["C2"].data_type, "s")
        # 상위 행이 빠지므로 들여쓰기를 남기면 업로드가 계층 오류로 멈춘다
        self.assertEqual({cell.alignment.indent for cell in sheet["B"]}, {0})

    def test_extract_reports_items_missing_from_upload_file(self) -> None:
        upload, report = self.make_failed()
        workbook = load_workbook(upload)
        workbook.worksheets[0].delete_rows(6)
        workbook.save(upload)
        code, text = self.run_main("extract", str(upload), str(report))
        self.assertEqual(code, 0, text)
        self.assert_safe_screen(text)
        self.assertIn("아이템 1건을 담았습니다", text)
        self.assertIn("  거절된 필드 번호: 3번 1건", text.splitlines())
        self.assertIn("업로드 파일에서 찾지 못한 아이템 1건", text)

    def test_extract_stops_when_nothing_can_be_extracted(self) -> None:
        upload, report = self.make_failed()
        other = write_export(self.dir / "other_secret.xlsx", ["ID", "Summary"], [[1, "secret one"]])
        no_locked = self.dir / "no_locked_secret.xlsx"
        UploadWorkbookService().export_failed_upload_report(
            pd.DataFrame([{"phase": "insert", "error": "secret reason"}]), None, no_locked
        )
        cases = [
            ((other, report), "업로드 파일에서 실패한 아이템을 하나도 찾지 못했습니다"),
            ((upload, no_locked), "상태 때문에 거절된 항목이 없습니다"),
            ((report, upload), "실패 보고서가 아닙니다"),
            ((upload, self.dir / "none_secret.xlsx"), "실패 보고서 파일을 찾지 못했습니다"),
        ]
        for (first, second), message in cases:
            with self.subTest(message=message):
                code, text = self.run_main("extract", str(first), str(second))
                self.assertEqual(code, 1)
                self.assertIn(message, text)
                self.assert_safe_screen(text)
                self.assertFalse(script.failed_path(first).exists())

    def test_extract_reads_drm_files_through_excel(self) -> None:
        upload, report = self.make_failed()
        views = {upload: self.lock(upload), report: self.lock(report)}
        opened: list[str] = []
        with mock.patch.object(
            script.ExcelReader, "_create_xlwings_app", side_effect=lambda **_: self.fake_excel(views, opened)
        ):
            code, text = self.run_main("extract", str(upload), str(report))
        self.assertEqual(code, 0, text)
        self.assert_safe_screen(text)
        self.assertEqual(set(opened), {str(upload), str(report)})
        sheet = load_workbook(script.failed_path(upload)).worksheets[0]
        self.assertEqual([cell.value for cell in sheet["A"]], ["id", 101, None, 103])

    def lock(self, path: Path) -> Path:
        """path를 DRM 문서처럼 zip이 아닌 파일로 바꾸고, Excel이 보여 줄 평문은 따로 남겨 그 경로를 돌려준다."""
        view = path.with_name(f"view_{path.name}")
        path.replace(view)
        path.write_bytes(b"secret DRM header " + view.read_bytes()[:64])
        return view

    def fake_excel(self, views: dict[Path, Path], opened: list[str]) -> Any:
        """DRM 파일을 열면 views의 평문을 보여 주는 Excel 흉내. 정수는 실제 Excel처럼 실수로 준다."""

        def excel_value(value: Any) -> Any:
            return float(value) if isinstance(value, int) and not isinstance(value, bool) else value

        class Sheet:
            def __init__(self, ws: Any) -> None:
                self.ws = ws
                self.name = ws.title
                self.used_range = SimpleNamespace(
                    row=ws.min_row,
                    column=ws.min_column,
                    rows=SimpleNamespace(count=ws.max_row - ws.min_row + 1),
                    columns=SimpleNamespace(count=ws.max_column - ws.min_column + 1),
                    value=[[excel_value(cell.value) for cell in row] for row in ws.iter_rows()],
                )

            def range(self, cell: tuple[int, int]) -> Any:
                return SimpleNamespace(api=SimpleNamespace(IndentLevel=int(self.ws.cell(*cell).alignment.indent)))

        def open_book(path: str, **_kwargs: Any) -> Any:
            opened.append(path)
            view = load_workbook(views[Path(path)])
            return SimpleNamespace(sheets=[Sheet(ws) for ws in view.worksheets], close=lambda: None)

        return SimpleNamespace(books=SimpleNamespace(open=open_book), quit=lambda: None)

    def test_drm_exports_are_read_through_excel(self) -> None:
        headers = ["ID", "Summary", "secret_col"]
        a = write_export(
            self.dir / "a_secret.xlsx",
            headers,
            [[1, "secret parent", "=secret formula"], [2, "secret child", "secret_x"]],
            indents=[0, 1],
        )
        b = write_export(
            self.dir / "b_secret.xlsx",
            ["id", "Summary", "secret_col"],
            [[101, "secret parent", "=secret formula"], [102, "secret other", "secret_x"]],
        )
        views = {a: self.lock(a), b: self.lock(b)}
        opened: list[str] = []
        scratch = self.dir / "tmp"
        scratch.mkdir()
        with (
            mock.patch.object(
                script.ExcelReader, "_create_xlwings_app", side_effect=lambda **_: self.fake_excel(views, opened)
            ),
            mock.patch.object(script.tempfile, "gettempdir", return_value=str(scratch)),
        ):
            code, text = self.run_main("analyze", str(a), str(b))
            self.assertEqual(code, 0, text)
            self.assert_safe_screen(text)
            self.assertIn("하위 레코드 1건", text)
            code, text = self.run_main("convert", str(a), str(b))
        self.assertEqual(code, 0, text)
        self.assert_safe_screen(text)
        self.assertEqual(set(opened), {str(a), str(b)})
        self.assertEqual(list(scratch.iterdir()), [])  # 암호를 푼 임시 사본은 남지 않는다
        sheet = load_workbook(script.upload_path(a)).active
        assert sheet is not None
        out_headers = [cell.value for cell in sheet[1]]
        rows = {row[1].value: row for row in sheet.iter_rows(min_row=2)}
        self.assertEqual(out_headers, ["id", "Summary", "secret_col"])
        self.assertEqual(rows["secret child"][1].alignment.indent, 1)
        self.assertEqual(rows["secret parent"][0].value, 101)
        formula_like = rows["secret parent"][2]
        self.assertEqual((formula_like.value, formula_like.data_type), ("=secret formula", "s"))

    def test_drm_decision_file_is_read_through_excel(self) -> None:
        a, b = self.make()
        self.run_main("analyze", str(a), str(b))
        path = script.decision_path(a)
        views = {path: self.lock(path)}
        opened: list[str] = []
        with mock.patch.object(
            script.ExcelReader, "_create_xlwings_app", side_effect=lambda **_: self.fake_excel(views, opened)
        ):
            code, text = self.run_main("convert", str(a), str(b))
        self.assertEqual(code, 0, text)
        self.assert_safe_screen(text)
        self.assertEqual(opened, [str(path)])

    def test_drm_file_excel_failure_shows_guidance(self) -> None:
        a, b = self.make()
        self.lock(a)
        with (
            mock.patch.object(script.ExcelReader, "_create_xlwings_app", side_effect=RuntimeError("secret detail")),
            mock.patch.object(script.tempfile, "gettempdir", return_value=str(self.dir)),
        ):
            code, text = self.run_main("analyze", str(a), str(b))
        self.assertEqual(code, 1)
        self.assertIn("옮길 트래커(A) 파일을 Excel로 열지 못했습니다(RuntimeError)", text)
        self.assert_safe_screen(text)
        self.assertIn("secret detail", (self.dir / script.LOG_NAME).read_text(encoding="utf-8"))
