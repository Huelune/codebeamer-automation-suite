"""todo.md 1절 스크립트가 서버 주소·이름·값 없이 한 화면에 결과를 찍는지 확인한다.

스크립트와 절을 지울 때 이 테스트도 함께 지운다.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "todo_check_baseline_image_data.py"
_spec = importlib.util.spec_from_file_location("todo_check_baseline_image_data", SCRIPT)
assert _spec is not None and _spec.loader is not None
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

BASE_URL = "https://secret-host.test/secret-context/api"
NEW = b"secret new image"
NEW_HASH = hashlib.sha1(NEW).hexdigest()
OLD_HASH = "a" * 32


class HttpError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"{status} for url {BASE_URL}/secret-path")
        self.response = SimpleNamespace(status_code=status)


class FakeClient:
    changed = True
    item_status = 200

    def __init__(self, base_url: str, username: str, password: str, logger: Any = None) -> None:
        self.base_url = base_url

    def get_tracker_baselines(self, tracker_id: int) -> list[dict[str, Any]]:
        return [{"id": 777001, "name": "secret baseline"}, {"id": 777002, "name": "secret newer"}]

    def description(self, baseline_id: int | None) -> str:
        if baseline_id is not None and self.changed:
            return f"secret [!secret-old.png#{OLD_HASH}!] [{{Image wiki='[!secret-old.png#{OLD_HASH}!]'}}]"
        return f"secret [!secret-diagram.png#{NEW_HASH}!]"

    def search_items(self, *, baseline_id: int | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"items": [
            {"id": 900001, "description": self.description(baseline_id)},
            {"id": 900002, "description": "secret no image"},
        ]}

    def get_item(self, item_id: int, baseline_id: int | None = None) -> dict[str, Any]:
        if self.item_status != 200:
            raise HttpError(self.item_status)
        item: dict[str, Any] = {
            "id": item_id,
            "name": "secret item",
            "description": self.description(baseline_id),
            "customFields": [{"name": "secret field", "value": "secret value"}],
        }
        if baseline_id is not None:
            # Baseline JSON에만 그 시점 첨부가 들어 있다고 가정한다.
            item["attachments"] = [{"id": 555009, "name": "secret-old.png", "md5": OLD_HASH, "비밀키": "x"}]
        return item

    def get_item_attachments(self, item_id: int) -> list[dict[str, Any]]:
        return [{"id": 555001, "name": "secret-diagram.png", "sha512": "secret-sha"}]

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"id": 555001, "name": "secret-diagram.png", "version": 2}

    def download_attachment_content(self, attachment_id: int, *, max_bytes: int) -> tuple[str, bytes]:
        return "image/png", NEW


def run_script(*arguments: str, changed: bool = True, item_status: int = 200) -> str:
    settings = SimpleNamespace(base_url=BASE_URL, username="secret-user", password="secret-password")
    output = io.StringIO()
    with (
        patch("os.system"),
        patch("sys.argv", ["script", *arguments]),
        patch("src.gui.settings_store.GuiSettingsStore.load", return_value=settings),
        patch("src.codebeamer_client.CodebeamerClient", FakeClient),
        patch.object(FakeClient, "changed", changed),
        patch.object(FakeClient, "item_status", item_status),
        contextlib.redirect_stdout(output),
    ):
        script.main()
    return output.getvalue()


def assert_no_internal_values(test: unittest.TestCase, output: str) -> None:
    test.assertNotIn("secret", output)
    test.assertNotIn("비밀키", output)
    for value in ("123456", "777001", "777002", "900001", "555001", "555009", OLD_HASH, NEW_HASH):
        test.assertNotIn(value, output)
    test.assertLessEqual(len(output.splitlines()), 40)
    test.assertTrue(all(len(line) <= 120 for line in output.splitlines()))


class TodoCheckBaselineImageDataTest(unittest.TestCase):
    def test_baseline_json_attachment_and_hash_are_reported(self) -> None:
        output = run_script("123456")

        assert_no_internal_values(self, output)
        self.assertIn("가장 최근 Baseline, 아이템 현재 2개 / Baseline 2개, 본문 그림 있는 Baseline 아이템 1개, "
                      "그중 현재와 그림 다름 1개", output)
        self.assertIn("  [!이름#해시!]: 현재 1개 / Baseline 2개", output)
        self.assertIn("  [{Image ...}]: 현재 0개 / Baseline 1개", output)
        self.assertIn("  해시 모양(현재): 40자 hex 1개", output)
        self.assertIn("  해시 모양(Baseline): 32자 hex 1개", output)
        self.assertIn("  키 차이: Baseline에만 attachments / 현재에만 없음", output)
        self.assertIn("  attach 든 키(Baseline): attachments(목록: id,md5,name,{x})", output)
        self.assertIn("  본문 밖 그림 해시: 현재 없음 / Baseline attachments.[].md5", output)
        self.assertIn("  본문 밖 파일 이름: 현재 없음 / Baseline attachments.[].name", output)
        self.assertIn("  현재 본문 그림 1개: 같은 이름 첨부 있음 1개, 없음 0개", output)
        self.assertIn("  Baseline에만 있는 그림 1개: 같은 이름 첨부 있음 0개, 없음 1개", output)
        self.assertIn("(받은 그림 1개): md5 0개, sha1 1개, sha256 0개, sha512 0개", output)
        self.assertIn("판정: Baseline JSON에 첨부로 보이는 키가 있음", output)
        self.assertIn("판정: 본문 해시는 첨부 내용의 sha1", output)
        self.assertIn("참고: Baseline에만 있는 그림은 같은 이름 첨부가 현재 목록에 없음", output)
        self.assertIn("[요청] 아이템 단건 2회, 첨부 목록 1회, 첨부 단건 1회, 내용 받기 1회", output)

    def test_unchanged_images_cannot_be_judged(self) -> None:
        output = run_script("123456", "777001", changed=False)

        assert_no_internal_values(self, output)
        self.assertIn("지정한 Baseline", output)
        self.assertIn("그중 현재와 그림 다름 0개", output)
        self.assertIn("판단 불가: 그림이 바뀐 아이템을 못 봄", output)

    def test_item_failure_shows_only_kind(self) -> None:
        output = run_script("123456", item_status=404)

        assert_no_internal_values(self, output)
        self.assertIn("자세히 본 아이템 0개, 단건 조회 실패 1개", output)
        self.assertIn("판단 불가: 아이템 단건 조회 실패", output)
        self.assertIn("실패: HTTP 404 2회", output)

    def test_missing_tracker_id_is_explained(self) -> None:
        self.assertIn("실패: 트래커 ID 없음", run_script())

    def test_paths_keep_only_english_keys(self) -> None:
        value = {"description": "secret", "필드": {"values": ["secret"]}}

        self.assertEqual({"{x}.values.[]"}, script.paths_with(value, "secret"))
        self.assertEqual({"description", "{x}.values.[]"}, script.paths_with(value, "secret", skip_description=False))


if __name__ == "__main__":
    unittest.main()
