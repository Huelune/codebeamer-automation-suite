from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd

from src.gui.batch_validation import BatchValidationService
from src.upload_policy import UPLOAD_MODE_CREATE
from src.upload_policy import UPLOAD_MODE_UPDATE
from src.upload_policy import UPLOAD_MODE_UPSERT
from tests.gui_widget_cleanup import tearDownModule  # noqa: F401


class BatchValidationServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.service = BatchValidationService(
            mapper=Mock(),
            reader_cls=object,
        )

    def test_normalize_file_paths_prefers_multi_file_selection(self) -> None:
        file_paths = self.service._normalize_file_paths(
            {
                "file_path": "fallback.xlsx",
                "file_paths": ["A.xlsx", "", "B.xlsx"],
            }
        )

        self.assertEqual(file_paths, ["A.xlsx", "B.xlsx"])

    def test_duplicate_update_ids_are_detected_across_files(self) -> None:
        mapping_context = SimpleNamespace(upload_mode=UPLOAD_MODE_UPDATE)
        duplicate_ids, issue_df = self.service._build_batch_update_duplicate_issue_df(
            mapping_context,
            file_upload_dfs={
                "A.xlsx": pd.DataFrame(
                    [{"_row_id": 1, "id": 100, "upload_name": "A"}]
                ),
                "B.xlsx": pd.DataFrame(
                    [{"_row_id": 1, "id": 100, "upload_name": "B"}]
                ),
            },
        )

        self.assertEqual(duplicate_ids, {100})
        self.assertEqual(len(issue_df), 1)
        self.assertIn("여러 파일", issue_df.iloc[0]["message"])

    @staticmethod
    def _duplicate_field_schema() -> pd.DataFrame:
        return pd.DataFrame(
            [
                {"field_name": "담당자", "is_table_field": False},
                {"field_name": "Steps", "is_table_field": True},
            ]
        )

    def test_same_field_from_columns_with_separate_create_and_update_scopes_is_allowed(self) -> None:
        """생성에는 A열, 수정에는 B열을 쓰는 것은 한 번에 한 열만 쓰므로 막지 않는다."""
        issue_df = BatchValidationService._build_duplicate_field_mapping_issue_df(
            self._duplicate_field_schema(),
            {"A": "담당자", "B": "담당자"},
            {"A": {"create": True, "update": False}, "B": {"create": False, "update": True}},
            upload_mode=UPLOAD_MODE_UPSERT,
        )

        self.assertTrue(issue_df.empty)

    def test_same_field_from_columns_with_overlapping_scope_is_one_blocking_issue(self) -> None:
        issue_df = BatchValidationService._build_duplicate_field_mapping_issue_df(
            self._duplicate_field_schema(),
            {"A": "담당자", "B": "담당자", "C": "담당자"},
            {"A": {"create": True, "update": True}, "B": {"create": False, "update": True}},
            upload_mode=UPLOAD_MODE_UPSERT,
        )

        self.assertEqual(len(issue_df), 1)
        self.assertEqual(issue_df.iloc[0]["severity"], "오류")
        self.assertEqual(issue_df.iloc[0]["column"], "A, B, C")

    def test_table_field_columns_may_share_their_table_field(self) -> None:
        issue_df = BatchValidationService._build_duplicate_field_mapping_issue_df(
            self._duplicate_field_schema(),
            {"Steps.Action": "Steps", "Steps.Expected": "Steps"},
            {},
            upload_mode=UPLOAD_MODE_CREATE,
        )

        self.assertTrue(issue_df.empty)

    @staticmethod
    def _three_column_table_schema() -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "field_name": "Steps",
                    "is_table_field": True,
                    "table_columns": [{"name": "Action"}, {"name": "Expected"}, {"name": "Note"}],
                },
            ]
        )

    def test_partial_table_update_is_one_notice_per_table(self) -> None:
        """수정 범위에 일부 열만 있으면 막지 않고 표마다 안내 한 줄로 그대로 두는 열을 알린다."""
        issue_df = BatchValidationService._build_partial_table_update_issue_df(
            self._three_column_table_schema(),
            {"Steps.Action": "Steps", "Steps.Note": "Steps"},
            {"Steps.Note": {"create": True, "update": False}},
            upload_mode=UPLOAD_MODE_UPSERT,
        )

        self.assertEqual(len(issue_df), 1)
        self.assertEqual(issue_df.iloc[0]["severity"], "안내")
        self.assertEqual(issue_df.iloc[0]["row_id"], "")
        self.assertEqual(issue_df.iloc[0]["column"], "Steps.Action")
        self.assertIn("매핑하지 않은 열(Expected, Note)은 기존 값을 그대로 둡니다", issue_df.iloc[0]["message"])

    def test_partial_table_notice_skips_full_unmapped_and_create_only(self) -> None:
        schema_df = self._three_column_table_schema()
        all_columns = {"Steps.Action": "Steps", "Steps.Expected": "Steps", "Steps.Note": "Steps"}
        cases = [
            (all_columns, UPLOAD_MODE_UPDATE),
            ({}, UPLOAD_MODE_UPDATE),
            ({"Steps.Action": "Steps"}, UPLOAD_MODE_CREATE),
        ]
        for selected_mapping, upload_mode in cases:
            with self.subTest(upload_mode=upload_mode, columns=sorted(selected_mapping)):
                issue_df = BatchValidationService._build_partial_table_update_issue_df(
                    schema_df,
                    selected_mapping,
                    {},
                    upload_mode=upload_mode,
                )
                self.assertTrue(issue_df.empty)


if __name__ == "__main__":
    unittest.main()
