from __future__ import annotations

import unittest

import pandas as pd

from src.gui.validation_presenter import ValidationPresenter
from src.models import PayloadStatus
from tests.gui_widget_cleanup import tearDownModule  # noqa: F401


class ValidationPresenterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.presenter = ValidationPresenter()

    def test_build_user_issue_df_formats_structured_update_error(self) -> None:
        payload_df = pd.DataFrame(
            [
                {
                    "_row_id": 1,
                    "upload_name": "Requirement",
                    "payload_status": PayloadStatus.FAILED.value,
                    "payload_error": (
                        "[UPDATE_ITEM_ID_INVALID] field='id' df_column='id' "
                        "_row_id=1 value='invalid'"
                    ),
                }
            ]
        )

        issue_df = self.presenter.build_user_issue_df(
            pd.DataFrame(),
            pd.DataFrame(),
            payload_df,
        )

        self.assertEqual(len(issue_df), 1)
        self.assertEqual(issue_df.iloc[0]["column"], "id")
        self.assertEqual(issue_df.iloc[0]["field"], "id")
        self.assertIn("숫자", issue_df.iloc[0]["message"])

    def test_tracker_mismatch_error_points_to_id_column(self) -> None:
        row = pd.Series(
            {
                "payload_error": (
                    "[UPDATE_ITEM_TRACKER_MISMATCH] field='id' df_column='id' _row_id=0 "
                    "item_id=101 tracker_id=99 selected_tracker_id=2"
                )
            }
        )

        column, field, message, action = ValidationPresenter.message_from_payload_error(row)

        self.assertEqual((column, field), ("id", "id"))
        self.assertIn("선택한 트래커", message)
        self.assertIn("다른 트래커", action)

    def test_parent_item_error_points_to_parent_column(self) -> None:
        row = pd.Series(
            {
                "payload_error": (
                    "[PARENT_ITEM_TRACKER_MISMATCH] field='parent' df_column='parent' _row_id=0 "
                    "item_id=600 tracker_id=99 selected_tracker_id=2"
                )
            }
        )

        column, field, message, _action = ValidationPresenter.message_from_payload_error(row)

        self.assertEqual((column, field), ("parent", "parent"))
        self.assertIn("목적지", message)

    def test_ignored_parent_value_is_reported_as_notice_only(self) -> None:
        payload_df = pd.DataFrame(
            [
                {
                    "_row_id": 0,
                    "upload_name": "Existing",
                    "_operation": "update",
                    "_parent_ignored": True,
                    "payload_status": PayloadStatus.READY.value,
                    "payload_error": None,
                },
                {
                    "_row_id": 1,
                    "upload_name": "Child",
                    "_operation": "create",
                    "_parent_ignored": True,
                    "payload_status": PayloadStatus.READY.value,
                    "payload_error": None,
                },
                {
                    "_row_id": 2,
                    "upload_name": "New",
                    "_operation": "create",
                    "_parent_ignored": False,
                    "payload_status": PayloadStatus.READY.value,
                    "payload_error": None,
                },
            ]
        )

        issue_df = self.presenter.build_user_issue_df(pd.DataFrame(), pd.DataFrame(), payload_df)

        self.assertEqual(issue_df["severity"].tolist(), ["안내", "안내"])
        self.assertEqual(issue_df["column"].tolist(), ["parent", "parent"])
        self.assertIn("기존 위치", issue_df.iloc[0]["message"])
        self.assertIn("상위 행", issue_df.iloc[1]["message"])

    def test_blank_clear_refusal_names_the_reason(self) -> None:
        for reason, expected in (("mandatory", "필수"), ("status", "상태"), ("unsupported_type", "형식")):
            with self.subTest(reason=reason):
                row = pd.Series(
                    {
                        "payload_error": (
                            "[BLANK_CLEAR_NOT_ALLOWED] field='담당' df_column='담당 열' _row_id=3 "
                            f"reason={reason}"
                        )
                    }
                )

                column, field, message, action = ValidationPresenter.message_from_payload_error(row)

                self.assertEqual((column, field), ("담당 열", "담당"))
                self.assertIn(expected, message)
                self.assertIn("빈칸이면 기존 값 지우기", action)

    def test_missing_name_error_asks_to_fill_summary_or_id(self) -> None:
        row = pd.Series(
            {
                "payload_error": (
                    "[ITEM_NAME_MISSING] field='name' df_column='upload_name' _row_id=0 summary is empty"
                )
            }
        )

        column, field, message, action = ValidationPresenter.message_from_payload_error(row)

        self.assertEqual((column, field), ("요약", "name"))
        self.assertIn("요약", message)
        self.assertIn("id", action)

    def test_build_summary_stats_scopes_same_row_id_by_file(self) -> None:
        row_context_df = pd.DataFrame(
            [
                {"_row_id": 1, "source_file_path": "A.xlsx"},
                {"_row_id": 1, "source_file_path": "B.xlsx"},
            ]
        )

        summary = self.presenter.build_summary_stats(pd.DataFrame(), row_context_df)

        self.assertEqual(summary["total_rows"], 2)
        self.assertEqual(summary["ready_rows"], 2)

    def test_finalize_issue_df_prioritizes_errors(self) -> None:
        issue_df = pd.DataFrame(
            [
                {
                    "severity": "안내",
                    "category": "값 검증",
                    "row_id": "2",
                    "column": "B",
                    "field": "B",
                },
                {
                    "severity": "오류",
                    "category": "Payload 생성",
                    "row_id": "1",
                    "column": "A",
                    "field": "A",
                },
            ]
        )

        finalized = self.presenter.finalize_issue_df(issue_df)

        self.assertEqual(finalized.iloc[0]["severity"], "오류")

    def test_finalize_issue_df_orders_multi_file_rows_by_file_then_row_number(self) -> None:
        """여러 파일이면 row_id가 `경로::번호`라 숫자로 바뀌지 않아 행 순서가 무시되었다."""
        issue_df = pd.DataFrame(
            [
                {"severity": "오류", "category": "값 검증", "row_id": "/w/b.xlsx::1", "source_file": "b.xlsx"},
                {"severity": "오류", "category": "값 검증", "row_id": "/w/a.xlsx::10", "source_file": "a.xlsx"},
                {"severity": "오류", "category": "값 검증", "row_id": "/w/a.xlsx::9", "source_file": "a.xlsx"},
                {"severity": "오류", "category": "값 검증", "row_id": "/w/a.xlsx::2", "source_file": "a.xlsx"},
            ]
        ).assign(column="A", field="A")

        finalized = self.presenter.finalize_issue_df(issue_df)

        self.assertEqual(
            finalized["row_id"].tolist(),
            ["/w/a.xlsx::2", "/w/a.xlsx::9", "/w/a.xlsx::10", "/w/b.xlsx::1"],
        )

    def test_server_lookup_failure_is_not_reported_as_unknown_user(self) -> None:
        """요청 제한·연결 문제로 조회하지 못한 값을 입력값 문제처럼 안내하지 않는다."""
        for status in ("USER_LOOKUP_FAILED", "MEMBER_LOOKUP_FAILED"):
            with self.subTest(status=status):
                row = pd.Series({"status": status, "df_column": "담당자", "field_name": "담당자"})

                severity, message, action = ValidationPresenter.message_from_option_status(row)

                self.assertEqual(severity, "오류")
                self.assertIn("조회하지 못했습니다", message)
                self.assertIn("다시 검증", action)

        not_found = pd.Series({"status": "USER_NOT_FOUND", "df_column": "담당자", "field_name": "담당자"})
        self.assertIn("찾지 못했습니다", ValidationPresenter.message_from_option_status(not_found)[1])


if __name__ == "__main__":
    unittest.main()
