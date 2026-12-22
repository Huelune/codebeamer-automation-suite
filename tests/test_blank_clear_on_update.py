"""매핑 화면에서 '빈칸이면 지우기'를 고른 열만 수정 행의 빈칸으로 기존 값을 지운다."""

from __future__ import annotations

import unittest
from typing import Any

import pandas as pd

from src.hierarchy_processor import HierarchyProcessor
from src.mapping_service import MappingService
from src.models import PayloadStatus
from src.wizard import CodebeamerUploadWizard


SCHEMA: list[dict[str, Any]] = [
    {"id": 1, "name": "Summary", "type": "TextField", "trackerItemField": "name", "valueModel": "TextFieldValue"},
    {
        "id": 2,
        "name": "Description",
        "type": "WikiTextField",
        "trackerItemField": "description",
        "valueModel": "WikiTextFieldValue",
    },
    {
        "id": 3,
        "name": "Versions",
        "type": "ReferenceField",
        "trackerItemField": "versions",
        "valueModel": "ChoiceFieldValue<TrackerItemReference>",
        "referenceType": "TrackerItemReference",
        "multipleValues": True,
    },
    {
        "id": 4,
        "name": "Start Date",
        "type": "DateField",
        "trackerItemField": "startDate",
        "valueModel": "DateFieldValue",
    },
    {"id": 10, "name": "Note", "type": "TextField", "valueModel": "TextFieldValue"},
    {"id": 11, "name": "Detail", "type": "WikiTextField", "valueModel": "WikiTextFieldValue"},
    {"id": 12, "name": "Count", "type": "IntegerField", "valueModel": "IntegerFieldValue"},
    {"id": 13, "name": "Ratio", "type": "DecimalField", "valueModel": "DecimalFieldValue"},
    {"id": 14, "name": "Done", "type": "BoolField", "valueModel": "BoolFieldValue"},
    {"id": 15, "name": "Due", "type": "DateField", "valueModel": "DateFieldValue"},
    {
        "id": 16,
        "name": "Grade",
        "type": "OptionChoiceField",
        "valueModel": "ChoiceFieldValue<ChoiceOptionReference>",
        "options": [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}],
    },
    {"id": 17, "name": "Link", "type": "UrlField", "valueModel": "UrlFieldValue"},
    {"id": 18, "name": "Owner Note", "type": "TextField", "valueModel": "TextFieldValue", "mandatory": True},
    {
        "id": 19,
        "name": "Status",
        "type": "OptionChoiceField",
        "trackerItemField": "status",
        "valueModel": "ChoiceFieldValue<ChoiceOptionReference>",
        "options": [{"id": 1, "name": "New"}],
    },
    {
        "id": 1000,
        "name": "Steps",
        "type": "TableField",
        "valueModel": "TableFieldValue",
        "columns": [
            {"id": 1001, "name": "Action", "type": "WikiTextField", "valueModel": "WikiTextFieldValue"},
            {"id": 1002, "name": "Expected", "type": "WikiTextField", "valueModel": "WikiTextFieldValue"},
        ],
    },
]

# 지울 수 있는 열. 값은 Excel 헤더 -> 필드 이름이다.
CLEARABLE_MAPPING = {
    "설명": "Description",
    "버전": "Versions",
    "시작일": "Start Date",
    "비고": "Note",
    "상세": "Detail",
    "개수": "Count",
    "비율": "Ratio",
    "완료": "Done",
    "마감": "Due",
    "등급": "Grade",
    "Steps.Action": "Steps",
    "Steps.Expected": "Steps",
}


class RecordingClient:
    def __init__(self) -> None:
        self.update_item_calls: list[tuple[int, dict[str, Any]]] = []
        self.create_item_calls: list[dict[str, Any]] = []

    def get_tracker_schema(self, tracker_id: int):
        del tracker_id
        return SCHEMA

    def get_item(self, item_id: int) -> dict[str, Any]:
        return {
            "id": int(item_id),
            "name": f"기존-{item_id}",
            "description": "기존 설명",
            "tracker": {"id": 2, "type": "TrackerReference"},
            "customFields": [{"fieldId": 10, "name": "Note", "type": "TextFieldValue", "value": "기존 비고"}],
        }

    def update_item(self, item_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        self.update_item_calls.append((int(item_id), dict(payload)))
        return {"id": int(item_id)}

    def create_item(self, tracker_id: int, payload: dict[str, Any], parent_item_id: int | None = None):
        del tracker_id, parent_item_id
        self.create_item_calls.append(payload)
        return {"id": 5000 + len(self.create_item_calls)}


def _wizard(
    client: RecordingClient,
    rows: list[dict[str, Any]],
    mapping: dict[str, str],
    *,
    upload_mode: str = "update",
    clear_blank_columns: list[str] | None = None,  # None이면 매핑한 열 모두
    mapping_modes: dict[str, Any] | None = None,
    default_values: dict[str, str] | None = None,
) -> CodebeamerUploadWizard:
    wizard = CodebeamerUploadWizard(
        client=client,  # type: ignore[arg-type]
        processor=HierarchyProcessor(summary_col="요약"),
        mapper=MappingService(),
    )
    wizard.select_project(1)
    wizard.select_tracker(2)
    wizard.state.upload_mode = upload_mode
    wizard.state.clear_blank_columns = list(mapping) if clear_blank_columns is None else clear_blank_columns
    raw_df = pd.DataFrame(
        [{"_excel_row": index + 2, "_summary_indent": 0, **row} for index, row in enumerate(rows)],
        dtype=object,
    )
    wizard.load_raw_dataframe(raw_df, list_cols=[column for column in mapping if column.startswith("Steps.")])
    wizard.load_schema_and_compare(mapping)
    wizard.process_option_mapping(
        mapping,
        selected_mapping_modes=mapping_modes,
        selected_default_values=default_values,
    )
    return wizard


def _blank_row(item_id: int | None, summary: str | None) -> dict[str, Any]:
    return {"id": item_id, "요약": summary, **dict.fromkeys(CLEARABLE_MAPPING)}


def _custom_field(payload: dict[str, Any], field_id: int) -> dict[str, Any] | None:
    return next((field for field in payload.get("customFields", []) if field.get("fieldId") == field_id), None)


class BlankClearOnUpdateTest(unittest.TestCase):
    def test_blank_cells_clear_each_field_type(self) -> None:
        client = RecordingClient()
        # 요약(이름)도 빈칸이지만 이름은 지우지 않는다.
        wizard = _wizard(client, [_blank_row(101, None)], {"요약": "Summary", **CLEARABLE_MAPPING})

        wizard.update_items(dry_run=False)

        payload = client.update_item_calls[0][1]
        self.assertEqual(payload["description"], "")
        self.assertEqual(payload["versions"], [])
        self.assertIsNone(payload["startDate"])
        self.assertEqual(payload["name"], "기존-101")
        expected = {
            10: {"type": "TextFieldValue", "value": ""},
            11: {"type": "WikiTextFieldValue", "value": ""},
            12: {"type": "IntegerFieldValue", "value": None},
            13: {"type": "DecimalFieldValue", "value": None},
            14: {"type": "BoolFieldValue", "value": None},
            15: {"type": "DateFieldValue", "value": None},
            16: {"type": "ChoiceFieldValue", "values": []},
            1000: {"type": "TableFieldValue", "values": []},
        }
        for field_id, shape in expected.items():
            field = _custom_field(payload, field_id)
            self.assertIsNotNone(field, field_id)
            assert field is not None
            self.assertEqual({key: field[key] for key in shape}, shape, field_id)
        # 기존 비고는 같은 fieldId 로 한 번만 남는다.
        self.assertEqual([field["fieldId"] for field in payload["customFields"]].count(10), 1)

    def test_only_chosen_columns_are_cleared(self) -> None:
        client = RecordingClient()
        wizard = _wizard(
            client,
            [_blank_row(101, "REQ-101")],
            {"요약": "Summary", **CLEARABLE_MAPPING},
            clear_blank_columns=["비고", "개수", "Steps.Action"],
        )

        wizard.update_items(dry_run=False)

        payload = client.update_item_calls[0][1]
        self.assertEqual(payload["description"], "기존 설명")  # 고르지 않은 열은 비어 있어도 그대로다
        # 표는 연결한 열을 모두 골라야 비운다
        self.assertEqual({field["fieldId"] for field in payload["customFields"]}, {10, 12})
        self.assertEqual(_custom_field(payload, 10)["value"], "")  # type: ignore[index]
        self.assertEqual(wizard.state.payload_df["_blank_clear_count"].tolist(), [2])

    def test_no_chosen_column_keeps_existing_values(self) -> None:
        client = RecordingClient()
        wizard = _wizard(
            client,
            [_blank_row(101, "REQ-101")],
            {"요약": "Summary", **CLEARABLE_MAPPING},
            clear_blank_columns=[],
        )

        wizard.update_items(dry_run=False)

        payload = client.update_item_calls[0][1]
        self.assertEqual(payload["description"], "기존 설명")
        self.assertNotIn("versions", payload)
        self.assertNotIn("startDate", payload)
        self.assertEqual(
            payload["customFields"],
            [{"fieldId": 10, "name": "Note", "type": "TextFieldValue", "value": "기존 비고"}],
        )
        self.assertEqual(wizard.state.payload_df["_blank_clear_count"].tolist(), [0])

    def test_filled_cells_and_defaults_are_not_cleared(self) -> None:
        client = RecordingClient()
        row = {**_blank_row(101, "REQ-101"), "비고": "새 비고", "Steps.Action": "a1"}
        wizard = _wizard(
            client,
            [row],
            {"요약": "Summary", "비고": "Note", "등급": "Grade", "Steps.Action": "Steps", "Steps.Expected": "Steps"},
            default_values={"Grade": "B"},
        )

        wizard.update_items(dry_run=False)

        payload = client.update_item_calls[0][1]
        self.assertEqual(_custom_field(payload, 10)["value"], "새 비고")  # type: ignore[index]
        self.assertEqual(_custom_field(payload, 16)["values"][0]["id"], 2)  # type: ignore[index]
        self.assertEqual(len(_custom_field(payload, 1000)["values"]), 1)  # type: ignore[arg-type,index]
        self.assertEqual(wizard.state.payload_df["_blank_clear_count"].tolist(), [0])

    def test_columns_outside_update_scope_and_create_rows_are_not_cleared(self) -> None:
        client = RecordingClient()
        wizard = _wizard(
            client,
            [_blank_row(None, "NEW-1"), _blank_row(101, "REQ-101")],
            {"요약": "Summary", "비고": "Note", "개수": "Count"},
            upload_mode="upsert",
            mapping_modes={
                "요약": {"create": True, "update": True},
                "비고": {"create": True, "update": True},
                "개수": {"create": True, "update": False},
            },
        )

        payload_df = wizard.build_payloads(force=True, fetch_existing_items=False)

        self.assertEqual(payload_df["_operation"].tolist(), ["create", "update"])
        self.assertEqual(payload_df["_blank_clear_count"].tolist(), [0, 1])
        create_payload, update_payload = payload_df["payload_json"].tolist()
        self.assertNotIn("customFields", create_payload)
        self.assertEqual(
            update_payload["customFields"],
            [{"fieldId": 10, "name": "Note", "type": "TextFieldValue", "value": ""}],
        )

    def test_mandatory_status_and_unknown_types_are_refused(self) -> None:
        for column, field_name, reason in (
            ("담당 메모", "Owner Note", "mandatory"),
            ("상태", "Status", "status"),
            ("링크", "Link", "unsupported_type"),
        ):
            with self.subTest(field=field_name):
                mapping = {"요약": "Summary", column: field_name}
                row = {"id": 101, "요약": "REQ-101", column: None}

                payload_df = _wizard(RecordingClient(), [row], mapping).build_payloads(
                    force=True, fetch_existing_items=False
                )
                off_df = _wizard(RecordingClient(), [row], mapping, clear_blank_columns=[]).build_payloads(
                    force=True, fetch_existing_items=False
                )

                self.assertEqual(payload_df.iloc[0]["payload_status"], PayloadStatus.FAILED.value)
                error = str(payload_df.iloc[0]["payload_error"])
                self.assertIn("[BLANK_CLEAR_NOT_ALLOWED]", error)
                self.assertIn(f"reason={reason}", error)
                self.assertEqual(off_df.iloc[0]["payload_status"], PayloadStatus.READY.value)


if __name__ == "__main__":
    unittest.main()
