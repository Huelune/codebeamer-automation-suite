"""todo.md 1절: Baseline 본문 그림이 아이템 데이터에 어떤 모양으로 들어 있는지 확인한다.

읽기 전용이다. 결과를 받으면 이 파일, 테스트, 절을 함께 지운다.
"""

import collections
import hashlib
import os
import re
import sys
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any


warnings.simplefilter("ignore")
# 이 파일 위치에서 저장소 루트를 찾는다. 어느 폴더에서 실행해도 같다.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PAGE_SIZE = 500
MAX_ITEMS = 5
MAX_ATTACHMENT_CALLS = 20
MAX_DOWNLOADS = 20
MAX_CONTENT_BYTES = 10 * 1024 * 1024
MAX_WIDTH = 120
DIGESTS = ("md5", "sha1", "sha256", "sha512")
# 화면에는 영문 단어로 된 API 키 이름만 남긴다.
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,30}")
_HEX_RE = re.compile(r"[0-9A-Fa-f]+")
# 앱의 정규식보다 넓게 잡아 16진수가 아닌 해시도 센다.
_IMAGE_REF_RE = re.compile(r"\[!([^!\[\]|#\n]+?)#([^!\[\]\n]+?)!\]")
FORMS = (
    ("[!이름#해시!]", _IMAGE_REF_RE),
    ("[!이름!] 해시 없음", re.compile(r"\[![^!\[\]#\n]+?!\]")),
    ("[{Image ...}]", re.compile(r"\[\{Image\b", re.IGNORECASE)),
    ("<img> 태그", re.compile(r"<img\b", re.IGNORECASE)),
    ("displayDocument 주소", re.compile(r"displayDocument", re.IGNORECASE)),
    ("data:image", re.compile(r"data:image", re.IGNORECASE)),
)


def failure(exc: Exception) -> str:
    # 원문에는 주소가 들어 있을 수 있어 종류와 상태 코드만 찍는다.
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return f"HTTP {status}" if status else type(exc).__name__


def out(line: str) -> None:
    print(line if len(line) <= MAX_WIDTH else line[: MAX_WIDTH - 3] + "...")


def description(item: dict[str, Any]) -> str:
    return str(item.get("description") or "")


def image_refs(item: dict[str, Any]) -> dict[str, str]:
    """본문 그림의 해시 -> 파일 이름."""
    return {
        match.group(2).strip().casefold(): match.group(1).strip()
        for match in _IMAGE_REF_RE.finditer(description(item))
    }


def hash_shape(value: str) -> str:
    return f"{len(value)}자 {'hex' if _HEX_RE.fullmatch(value) else '기타'}"


def masked(path: tuple[str, ...]) -> str:
    return ".".join(part if part == "[]" or _WORD_RE.fullmatch(part) else "{x}" for part in path)


def walk(value: Any, path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], Any]]:
    yield path, value
    if isinstance(value, dict):
        for key, child in value.items():
            yield from walk(child, (*path, str(key)))
    elif isinstance(value, list):
        for child in value:
            yield from walk(child, (*path, "[]"))


def paths_with(value: Any, needle: str, *, skip_description: bool = True) -> set[str]:
    """needle이 든 문자열 값의 키 경로. 아이템 본문 자체는 뺀다."""
    folded = needle.casefold()
    return {
        masked(path)
        for path, child in walk(value)
        if isinstance(child, str)
        and folded in child.casefold()
        and not (skip_description and path == ("description",))
    }


def attach_keys(value: Any) -> set[str]:
    """이름에 attach가 든 키와 그 값의 모양."""
    found: set[str] = set()
    for path, child in walk(value):
        if not path or "attach" not in path[-1].casefold():
            continue
        if isinstance(child, list):
            keys = sorted({masked((key,)) for entry in child if isinstance(entry, dict) for key in entry})
            found.add(f"{masked(path)}(목록: {','.join(keys) or '빈 목록'})")
        elif isinstance(child, dict):
            found.add(f"{masked(path)}(객체: {','.join(sorted(masked((key,)) for key in child))})")
        else:
            found.add(f"{masked(path)}(값)")
    return found


def joined(values: set[str]) -> str:
    return ", ".join(sorted(values)) if values else "없음"


def items(
    client: Any,
    tracker_id: int,
    baseline_id: int | None = None,
    item_id: int | None = None,
) -> dict[int, dict[str, Any]]:
    only = f" AND item.id IN ({item_id})" if item_id is not None else ""
    payload = client.search_items(
        query_string=f"tracker.id = {tracker_id}{only} ORDER BY item.id DESC",
        baseline_id=baseline_id,
        page=1,
        page_size=PAGE_SIZE,
    )
    found = payload.get("items", []) if isinstance(payload, dict) else []
    return {int(item["id"]): item for item in found if isinstance(item, dict) and "id" in item}


class Checker:
    def __init__(self, client: Any) -> None:
        self.client = client
        self.calls: collections.Counter[str] = collections.Counter()
        self.failures: collections.Counter[str] = collections.Counter()
        self.counts: collections.Counter[str] = collections.Counter()
        self.found: collections.defaultdict[str, set[str]] = collections.defaultdict(set)

    def call(self, kind: str, function: Any, limit: int | None = None) -> Any:
        if limit is not None and self.calls[kind] >= limit:
            return None
        self.calls[kind] += 1
        try:
            return function()
        except Exception as exc:
            self.failures[failure(exc)] += 1
            return None

    def inspect(self, item_id: int, baseline_id: int) -> None:
        now = self.call("item", lambda: self.client.get_item(item_id))
        then = self.call("item", lambda: self.client.get_item(item_id, baseline_id=baseline_id))
        if not isinstance(now, dict) or not isinstance(then, dict):
            self.counts["item_failed"] += 1
            return
        self.counts["items"] += 1
        self.found["then_only_keys"] |= {masked((key,)) for key in then.keys() - now.keys()}
        self.found["now_only_keys"] |= {masked((key,)) for key in now.keys() - then.keys()}
        self.found["now_attach"] |= attach_keys(now)
        self.found["then_attach"] |= attach_keys(then)
        refs_now, refs_then = image_refs(now), image_refs(then)
        for side, item, refs in (("now", now, refs_now), ("then", then, refs_then)):
            for content_hash, name in refs.items():
                self.found[f"{side}_hash_paths"] |= paths_with(item, content_hash)
                self.found[f"{side}_name_paths"] |= paths_with(item, name)
        attachments = self.call("attachments", lambda: self.client.get_item_attachments(item_id))
        attachments = [value for value in attachments or [] if isinstance(value, dict)]
        for content_hash, name in refs_now.items():
            self.match("now", content_hash, name, attachments, download=True)
        for content_hash, name in refs_then.items():
            if content_hash not in refs_now:
                self.match("then", content_hash, name, attachments, download=False)

    def match(
        self,
        side: str,
        content_hash: str,
        name: str,
        attachments: list[dict[str, Any]],
        *,
        download: bool,
    ) -> None:
        self.counts[f"{side}_refs"] += 1
        same_name = [value for value in attachments if str(value.get("name") or "") == name and "id" in value]
        self.counts[f"{side}_same_name" if same_name else f"{side}_no_name"] += 1
        paths: set[str] = set()
        for value in attachments:
            paths |= {f"목록.{path}" for path in paths_with(value, content_hash, skip_description=False)}
        for value in same_name:
            single = self.call(
                "attachment",
                lambda value=value: self.client._get(f"/v3/attachments/{int(value['id'])}"),
                MAX_ATTACHMENT_CALLS,
            )
            paths |= {f"단건.{path}" for path in paths_with(single, content_hash, skip_description=False)}
        if paths:
            self.counts[f"{side}_hash_in_attachment"] += 1
            self.found[f"{side}_attachment_paths"] |= paths
        if not download:
            return
        for value in same_name:
            content = self.call(
                "content",
                lambda value=value: self.client.download_attachment_content(
                    int(value["id"]), max_bytes=MAX_CONTENT_BYTES
                ),
                MAX_DOWNLOADS,
            )
            if content is None:
                continue
            self.counts["downloaded"] += 1
            for algorithm in DIGESTS:
                # 해시가 내용 해시의 앞부분만 쓰는 경우도 같다고 본다.
                if hashlib.new(algorithm, content[1]).hexdigest().startswith(content_hash):
                    self.counts[algorithm] += 1


def verdicts(checker: Checker) -> list[str]:
    counts, found = checker.counts, checker.found
    if counts["item_failed"] and not counts["items"]:
        return ["판단 불가: 아이템 단건 조회 실패 -> 아래 실패 종류를 보고 사내망/VPN과 권한 확인"]
    if not counts["then_refs"]:
        return ["판단 불가: 그림이 바뀐 아이템을 못 봄 -> 그림을 바꾼 Baseline ID와 아이템 ID를 붙여 다시 실행"]
    lines = []
    if found["then_attach"]:
        lines.append("판정: Baseline JSON에 첨부로 보이는 키가 있음 -> 그 값으로 그림을 고를 수 있는지 다음에 봄")
    if found["then_hash_paths"]:
        lines.append("판정: Baseline JSON의 본문 밖에도 그림 해시가 있음 -> 그 키를 다음에 봄")
    matched = [algorithm for algorithm in DIGESTS if counts[algorithm]]
    if matched:
        lines.append(f"판정: 본문 해시는 첨부 내용의 {'/'.join(matched)} -> 이전 버전 내용으로 찾을 수 있는지 봄")
    if counts["now_hash_in_attachment"] or counts["then_hash_in_attachment"]:
        lines.append("판정: 본문 해시가 첨부 정보 값에 있음 -> 그 키로 그림을 고를 수 있는지 봄")
    if not lines:
        lines.append("판정: 본문 표기 말고는 Baseline 그림의 단서가 아이템·첨부 데이터에 없음")
    if not counts["then_same_name"]:
        lines.append("참고: Baseline에만 있는 그림은 같은 이름 첨부가 현재 목록에 없음(지웠거나 이름을 바꿈)")
    return lines


def main() -> None:
    # 고정 문자열이라 입력이 섞이지 않는다. 결과를 한 화면에 담으려고 먼저 지운다.
    os.system("cls" if os.name == "nt" else "clear")
    print("todo 1절: Baseline 본문 그림이 데이터에 어떤 모양으로 들어 있는지 확인 (읽기 전용)")
    from src.codebeamer_client import CodebeamerClient
    from src.gui.settings_store import GuiSettingsStore

    settings = GuiSettingsStore().load()
    if not settings.base_url or not settings.password:
        print("실패: 저장된 연결 정보 없음 -> GUI에서 연결 테스트를 통과시킨 뒤 다시 실행")
        return
    arguments = [value.strip() for value in sys.argv[1:4]]
    if not arguments or not all(value.isdigit() for value in arguments):
        print("실패: 트래커 ID 없음 -> 명령 뒤에 트래커 ID 숫자를 붙여 다시 실행")
        return
    tracker_id = int(arguments[0])
    item_id = int(arguments[2]) if len(arguments) > 2 else None
    client = CodebeamerClient(settings.base_url, settings.username, settings.password, None)

    try:
        baseline_ids = [int(value["id"]) for value in client.get_tracker_baselines(tracker_id) if "id" in value]
        baseline_id = int(arguments[1]) if len(arguments) > 1 else (max(baseline_ids) if baseline_ids else None)
        if baseline_id is None:
            print("판단 불가: Baseline 없음 -> Baseline이 있는 트래커로 다시 실행")
            return
        current = items(client, tracker_id, None, item_id)
        baseline = items(client, tracker_id, baseline_id, item_id)
    except Exception as exc:
        print(f"실패: 트래커·Baseline 조회 실패({failure(exc)}) -> 사내망/VPN과 트래커·Baseline ID 확인")
        return
    if item_id is not None and not baseline:
        print("판단 불가: 지정한 아이템이 Baseline에 없음 -> 트래커·Baseline·아이템 ID 확인")
        return

    with_images = [key for key, item in baseline.items() if any(regex.search(description(item)) for _, regex in FORMS)]
    changed = [
        key for key in with_images if image_refs(baseline[key]).keys() != image_refs(current.get(key, {})).keys()
    ]
    chosen = (changed or with_images)[:MAX_ITEMS]
    out(
        f"[대상] {'지정한' if len(arguments) > 1 else '가장 최근'} Baseline, 아이템 현재 {len(current)}개 / "
        f"Baseline {len(baseline)}개, 본문 그림 있는 Baseline 아이템 {len(with_images)}개, "
        f"그중 현재와 그림 다름 {len(changed)}개"
    )
    out("[본문 표기] 전체 아이템 기준. 한 그림이 두 표기에 겹쳐 셀 수 있음")
    for label, regex in FORMS:
        now = sum(len(regex.findall(description(item))) for item in current.values())
        then = sum(len(regex.findall(description(item))) for item in baseline.values())
        out(f"  {label}: 현재 {now}개 / Baseline {then}개")
    for side, source in (("현재", current), ("Baseline", baseline)):
        shapes = collections.Counter(hash_shape(value) for item in source.values() for value in image_refs(item))
        out(f"  해시 모양({side}): " + (", ".join(f"{shape} {n}개" for shape, n in shapes.most_common(3)) or "없음"))

    checker = Checker(client)
    for key in chosen:
        checker.inspect(key, baseline_id)
    counts, found = checker.counts, checker.found
    out(f"[아이템 JSON] 자세히 본 아이템 {counts['items']}개" + (
        f", 단건 조회 실패 {counts['item_failed']}개" if counts["item_failed"] else ""))
    out(f"  키 차이: Baseline에만 {joined(found['then_only_keys'])} / 현재에만 {joined(found['now_only_keys'])}")
    out(f"  attach 든 키(현재): {joined(found['now_attach'])}")
    out(f"  attach 든 키(Baseline): {joined(found['then_attach'])}")
    out(f"  본문 밖 그림 해시: 현재 {joined(found['now_hash_paths'])} / Baseline {joined(found['then_hash_paths'])}")
    out(f"  본문 밖 파일 이름: 현재 {joined(found['now_name_paths'])} / Baseline {joined(found['then_name_paths'])}")
    out("[첨부] 첨부 API는 현재 첨부만 돌려줌")
    for side, label in (("now", "현재 본문 그림"), ("then", "Baseline에만 있는 그림")):
        out(
            f"  {label} {counts[f'{side}_refs']}개: 같은 이름 첨부 있음 {counts[f'{side}_same_name']}개, "
            f"없음 {counts[f'{side}_no_name']}개, 첨부 정보에 해시 있음 {counts[f'{side}_hash_in_attachment']}개"
        )
        if found[f"{side}_attachment_paths"]:
            out(f"    해시가 나온 키: {joined(found[f'{side}_attachment_paths'])}")
    out(
        f"  현재 그림 내용 해시와 비교(받은 그림 {counts['downloaded']}개): "
        + ", ".join(f"{algorithm} {counts[algorithm]}개" for algorithm in DIGESTS)
    )
    for line in verdicts(checker):
        out(line)
    out(
        f"[요청] 아이템 단건 {checker.calls['item']}회, 첨부 목록 {checker.calls['attachments']}회, "
        f"첨부 단건 {checker.calls['attachment']}회, 내용 받기 {checker.calls['content']}회"
    )
    if checker.failures:
        out("  실패: " + ", ".join(f"{kind} {count}회" for kind, count in checker.failures.most_common(4)))


if __name__ == "__main__":
    main()
