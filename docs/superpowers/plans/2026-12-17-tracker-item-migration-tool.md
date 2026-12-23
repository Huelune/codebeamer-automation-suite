# 트래커 아이템 이관 변환 도구 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A·B 트래커 내보내기 Excel을 읽어 결정표를 만들고, 결정표대로 B 업로드용 Excel을 만드는 별도 스크립트를 만든다.

**Architecture:** `scripts/migrate_tracker_items.py` 한 파일에 읽기·분석·결정표 입출력·검사·쓰기·CLI를 둔다. 읽기와 레코드·계층
판단은 업로드와 같은 `ExcelReader`, `HierarchyProcessor`를 그대로 쓴다. 결과 파일은 A 시트의 행을 새 워크북에 서식째 복사해 만든다.

**Tech Stack:** Python 3.13, pandas, openpyxl(이미 의존성에 있음), unittest.

**Spec:** `docs/superpowers/specs/2026-12-17-tracker-item-migration-design.md` (1부만 구현한다. 2부 업로드 옵션은 별도 계획)

## Global Constraints

- 새 의존성 없음. ruff `line-length = 120`, mypy는 `scripts`도 검사한다(`check_untyped_defs = true`). 모든 함수에 타입 주석.
- 화면 출력은 40줄·120자 이내. 칸 값, 열 이름, 시트 이름, 파일 이름, 경로를 찍지 않는다. 개수와 아래에 정한 문구만 찍는다.
- 예상하지 못한 예외는 클래스 이름과 할 일만 찍고 traceback은 `Path(tempfile.gettempdir()) / "migrate_tracker_items.log"`에 쓴다.
  화면에는 `%TEMP%\migrate_tracker_items.log`라고만 찍는다.
- A·B 원본 파일에는 쓰지 않는다. 입력은 `.xlsx`만 받는다.
- 결정표: A와 같은 폴더의 `<A stem>_결정표.xlsx`. 결과: 같은 폴더의 `<A stem>_B업로드.xlsx`. 저장은 임시 파일에 쓴 뒤 `os.replace`.
- 처리 값은 `덮어씀`, `새로 만듦`, `중복` 세 가지. 값 비교 칸은 `예`/`아니오`.
- 값 비교 기준 상수 `VALUE_COMPARE_MAX_DISTINCT = 50`.
- `=`로 시작하는 문자열을 셀에 쓸 때는 쓴 뒤 `cell.data_type = "s"`로 둔다(수식이 되지 않게).
- 경고는 `warnings.catch_warnings()` 안에서 끄고 끝나면 되돌린다. 출력 직전 화면을 지운다(`clear_screen()`).
- 테스트 파일 이름·열 이름·칸 값에는 `secret`을 넣고 화면 출력에 없는지 본다.
- 커밋은 `docs/ai/commit-convention.md`를 따르고 끝에 `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`을 붙인다.
- 테스트 실행: `.venv\Scripts\python.exe -m unittest tests.test_migrate_tracker_items -v`

## Review Focus

1. A 칸이나 결정표 값이 `=`로 시작하는 글자면 결과·결정표에 수식이 아니라 같은 글자로 남아야 한다. (Task 4, Task 6 테스트)
2. 결정표나 결과 파일이 Excel에서 열려 있으면 저장이 `PermissionError`로 실패한다. "Excel에서 닫고 다시" 안내만 찍어야 한다. (Task 7 테스트)
3. analyze 뒤 A 파일이 바뀌면(레코드·열이 다름) 엉뚱한 B id가 붙지 않고 convert가 멈춰야 한다. (Task 5 테스트)
4. B id가 `1234.0` 실수나 `"1234"` 글자로 들어와도, 값이 날짜·숫자여도 analyze와 convert가 같은 키로 비교해야 한다. (Task 1, Task 4 테스트)
5. analyze를 다시 돌리면 사람이 비운 `B 열`(버림)이 이름이 같다고 다시 채워지면 안 된다. (Task 3 테스트)

---

### Task 1: 내보내기 읽기

**Files:**
- Create: `scripts/migrate_tracker_items.py`
- Test: `tests/test_migrate_tracker_items.py`

**Interfaces:**
- Produces:
  - `class MigrationError(Exception)`: 메시지는 화면에 그대로 찍는 안내다. 칸 값·이름·경로를 넣지 않는다.
  - `@dataclass(frozen=True) class ExportSheet`: `headers: list[str]`(열 순서, `ExcelReader._normalize_headers` 결과),
    `summary_col: str`, `id_col: str | None`, `rows: pd.DataFrame`(`ExcelReader.read_excel` 결과, `_excel_row`·`_summary_indent` 포함),
    `records: pd.DataFrame`(병합 레코드. `_row_id`, `_start_excel_row`, `_end_excel_row`, `_summary_indent`, Summary 열은 값,
    나머지 열은 값 목록 또는 `None`. 계층을 읽었으면 `parent_row_id`, `depth`도 있음)
  - `value_key(value: Any) -> str | None`
  - `read_export(path: Path, *, side: str, sheet: str | int, header_row: int, summary_col: str | None, with_hierarchy: bool) -> ExportSheet`
- 테스트 helper(테스트 파일 안): `write_export(path: Path, headers: list[str], rows: list[list[Any]], indents: list[int] | None = None) -> Path`
  — 헤더를 1행에 쓰고, `indents[i]`를 i번째 데이터 행의 Summary 칸 `Alignment(indent=...)`로 둔다.
  스크립트는 `tests/test_todo_check_baseline_image_data.py`처럼 `importlib.util.spec_from_file_location`으로 불러온다.

- [ ] **Step 1: 실패하는 테스트 작성** (`class ReadExportTest`)

```python
def test_value_key_normalizes(self):
    self.assertEqual(script.value_key(" a "), "a")
    self.assertEqual(script.value_key("a\r\nb"), "a\nb")
    self.assertEqual(script.value_key(1234.0), "1234")
    self.assertEqual(script.value_key(datetime(2026, 1, 2)), "2026-01-02 00:00:00")
    self.assertIsNone(script.value_key("  "))
    self.assertIsNone(script.value_key(None))

def test_reads_multirow_records_and_hierarchy(self):
    # 헤더 ["ID", "Summary", "secret_tags"], 행 [[11, "P", "t1"], [None, None, "t2"], [12, "C", "t3"]], indents [0, 0, 1]
    sheet = script.read_export(path, side="A", sheet=0, header_row=1, summary_col=None, with_hierarchy=True)
    self.assertEqual(sheet.id_col, "ID")
    self.assertEqual(len(sheet.records), 2)
    self.assertEqual(sheet.records.loc[0, "secret_tags"], ["t1", "t2"])
    self.assertEqual(sheet.records.loc[1, "parent_row_id"], 0)
    self.assertEqual(sheet.records.loc[0, "_start_excel_row"], 2)

def test_detects_summary_case_insensitive(self):   # 헤더 "SUMMARY" -> summary_col == "SUMMARY"
def test_missing_summary_raises_without_names(self):
    # 헤더 ["secret_a", "secret_b"] -> MigrationError, "secret" not in str(err), "--summary-column" in str(err)
def test_rejects_non_xlsx(self):                   # "secret.csv" -> MigrationError, "secret" not in str(err)
def test_indent_jump_raises_migration_error(self): # indents [0, 2] -> MigrationError
```

- [ ] **Step 2: 실패 확인**

Run: `.venv\Scripts\python.exe -m unittest tests.test_migrate_tracker_items.ReadExportTest -v`
Expected: 모듈 속성이 없어 FAIL/ERROR

- [ ] **Step 3: 구현**

- 파일 머리에 `sys.path.insert(0, str(Path(__file__).resolve().parents[1]))`(기존 todo 스크립트와 같음).
- `value_key`: 글자는 `openpyxl.utils.escape.unescape` → CRLF·CR을 LF로 → `strip()`, 비면 `None`. 정수로 떨어지는 float은 `str(int(v))`.
  그 밖은 `str(v)`.
- `read_export`: 확장자가 `.xlsx`가 아니면 `MigrationError`. 헤더는 `ExcelReader(header_row=...).read_headers(path, sheet)`.
  `summary_col`이 `None`이면 `casefold() == "summary"`인 헤더를 고른다. id 열은 `HierarchyProcessor._item_id_column(headers)`.
  `ExcelReader(header_row, summary_col).read_excel(path, sheet)` → `HierarchyProcessor(...).merge_multiline_records(rows,
  list_cols=[Summary 외 모든 헤더])` → `with_hierarchy`면 `add_hierarchy_by_indent`.
- 오류 문구(`{side}`는 `A`/`B`):
  - 확장자: `"{side} 파일이 .xlsx가 아닙니다 -> Excel에서 .xlsx로 저장해 다시 실행해 주세요"`
  - Summary 없음: `"{side} 파일에서 Summary 열을 찾지 못했습니다 -> --summary-column으로 열 이름을 지정해 주세요"`
  - 읽기 중 `ValueError`: `"{side} 파일을 읽지 못했습니다 -> 시트(--sheet)·헤더 행(--header-row)과 겹치는 헤더 이름을 확인해 주세요"`
  - 계층 `ValueError`: `"{side} 파일의 Summary 들여쓰기가 한 번에 두 단계 이상 깊어지는 곳이 있습니다 -> 그 행의 들여쓰기를 고쳐 주세요"`

- [ ] **Step 4: 통과 확인** — 같은 명령, Expected: PASS

- [ ] **Step 5: 커밋**

```bash
git add scripts/migrate_tracker_items.py tests/test_migrate_tracker_items.py
git commit -m "feat(migration): 이관 도구의 내보내기 레코드·계층 읽기 추가"
```

---

### Task 2: 결과 파일의 레코드 순서

**Files:**
- Modify: `scripts/migrate_tracker_items.py`
- Test: `tests/test_migrate_tracker_items.py`

**Interfaces:**
- Consumes: `ExportSheet.records`의 `_row_id`, `parent_row_id`, `depth`
- Produces:
  - 상수 `ACTION_OVERWRITE = "덮어씀"`, `ACTION_CREATE = "새로 만듦"`, `ACTION_DUPLICATE = "중복"`
  - `plan_output_order(records: pd.DataFrame, actions: dict[int, str]) -> tuple[list[tuple[int, int]], set[int]]`
    — (row_id, 들여쓰기 감소량) 목록을 출력 순서로, 그리고 끝으로 옮긴 블록의 맨 위 row_id 집합을 돌려준다.

- [ ] **Step 1: 실패하는 테스트 작성** (`class OutputOrderTest`, records는 `_row_id`, `parent_row_id`, `depth` 열만 가진 DataFrame)

```python
def test_keeps_order_without_new_ancestor(self):
    # 0 P(덮어씀, d0) > 1 C(덮어씀, d1)
    self.assertEqual(script.plan_output_order(records, actions), ([(0, 0), (1, 0)], set()))

def test_moves_overwrite_under_new_parent_to_end(self):
    # 0 P(새로 만듦,d0) > 1 C(덮어씀,d1) > 2 C1(새로 만듦,d2); 3 D(새로 만듦,d1, 부모 0)
    self.assertEqual(script.plan_output_order(records, actions), ([(0, 0), (3, 0), (1, 1), (2, 1)], {1}))

def test_moves_nested_case_again(self):
    # 0 P(새로,d0) > 1 C(덮어씀,d1) > 2 D(새로,d2) > 3 E(덮어씀,d3)
    self.assertEqual(script.plan_output_order(records, actions), ([(0, 0), (1, 1), (2, 1), (3, 3)], {1, 3}))
```

- [ ] **Step 2: 실패 확인** — `...OutputOrderTest -v`, Expected: FAIL

- [ ] **Step 3: 구현** — 업로드의 `UPSERT_UPDATE_WITH_NEW_ANCESTOR`와 같은 판단을 블록 단위로 한다.

```python
def emit(row_id, shift, under_new):            # 깊이 우선, 원래 자식 순서
    if actions[row_id] == ACTION_OVERWRITE and under_new:
        deferred.append(row_id); return         # 하위 레코드와 함께 끝으로
    order.append((row_id, shift))
    for child in children[row_id]:
        emit(child, shift, under_new or actions[row_id] == ACTION_CREATE)

for root in roots: emit(root, 0, False)
while deferred:                                  # 옮긴 블록 안에서 또 나오면 뒤에 붙는다
    row_id = deferred.pop(0); moved.add(row_id)
    order.append((row_id, depth[row_id]))
    for child in children[row_id]: emit(child, depth[row_id], False)
```

- [ ] **Step 4: 통과 확인** — Expected: PASS

- [ ] **Step 5: 커밋**

```bash
git commit -am "feat(migration): 새 부모 아래 덮어쓰기 레코드를 끝으로 옮기는 순서 계산 추가"
```

---

### Task 3: 분석

**Files:**
- Modify: `scripts/migrate_tracker_items.py`
- Test: `tests/test_migrate_tracker_items.py`

**Interfaces:**
- Consumes: `ExportSheet`, `value_key`, `plan_output_order`, `HierarchyProcessor._item_id_text`
- Produces:
  - `@dataclass class FieldDecision`: `a_col: str`, `b_col: str | None`(None = 버림), `compare: bool`, `compared_b_col: str | None`
  - `@dataclass class ValueDecision`: `a_col: str`, `a_value: str`, `new_value: str | None`(None = 빈칸), `count: int`
  - `@dataclass class MatchDecision`: `a_row: int`, `summary: str | None`, `b_id: int | None`, `action: str`, `note: str`
  - `@dataclass class Decisions`: `fields: list[FieldDecision]`, `values: list[ValueDecision]`, `matches: list[MatchDecision]`
  - `@dataclass class AnalyzeStats`: `a_records`, `b_items`, `overwrite`, `create`, `duplicate`, `moved`, `no_summary`,
    `fields_kept`, `fields_dropped`, `values_to_check`, `value_columns`, `multi_value` (모두 `int`)
  - `b_candidate_headers(b: ExportSheet) -> list[str]` — B 헤더에서 id 열과 Summary 열을 뺀 것
  - `analyze(a: ExportSheet, b: ExportSheet, previous: Decisions | None = None) -> tuple[Decisions, AnalyzeStats]`
  - 상수 `NOTE_MOVED = "B의 지금 위치에 덮어씀(A의 부모가 새 아이템)"`, `NOTE_NO_SUMMARY = "Summary 없음"`,
    `NOTE_MULTI = "여러 값이 값 하나 필드로 감: "`(뒤에 A 열 이름을 `, `로 잇는다). 한 레코드의 비고는 ` / `로 잇는다.

규칙(스펙 7.3):
- 필드: A 헤더 중 A id 열·Summary 열을 뺀 것을 순서대로. `B 열`은 `b_candidate_headers` 중 `casefold`가 같은 것, 단 A 열
  이름의 `casefold()`가 `"parent"`면 `None`. `previous`에 같은 `a_col`이 있으면 `b_col`·`compare`를 그대로 가져온다.
  없으면 `compare = b_col is not None and len(A 열 값 키 ∪ B 열 값 키) <= VALUE_COMPARE_MAX_DISTINCT`. `b_col`이 `None`이면
  `compare`는 늘 `False`. `compared_b_col = b_col if compare else None`.
- 값: `compare`인 필드마다 `a.rows`의 칸 값 키를 `Counter`로 세고, `b.rows[b_col]` 값 키 집합에 없는 것만 첫 등장 순서로
  `ValueDecision(new_value=a_value)`. `previous`에 같은 (a_col, a_value)가 있고 이전 필드의 `compared_b_col`이 지금 `b_col`과
  같으면 `new_value`를 가져온다.
- 매칭: B 레코드의 (Summary 키 → B id 목록). A 레코드마다 Summary 키가 `None`이면 `새로 만듦`+`NOTE_NO_SUMMARY`;
  A 안 같은 키가 2건 이상이거나 B 목록이 2건 이상이면 `중복`(b_id None); 1건이면 `덮어씀`; 0건이면 `새로 만듦`.
  `previous`에 같은 `a_row`·`summary`가 있으면 `b_id`·`action`을 가져온다. 비고는 늘 새로 계산한다.
- `NOTE_MOVED`: 최종 action으로 `plan_output_order`를 돌려 옮긴 블록 맨 위 레코드에 붙인다.
- `NOTE_MULTI`: `b_col`이 있고 이름에 `.`이 없는 필드에서, B 레코드 중 그 열 값이 있는 것이 있고 모두 1개 이하인데 A 레코드는
  2개 이상인 경우.

- [ ] **Step 1: 실패하는 테스트 작성** (`class AnalyzeTest`, Task 1의 `write_export`로 만든 파일을 `read_export`로 읽어 쓴다)

```python
def test_field_prefill_case_insensitive_and_parent_dropped(self):
    # A 헤더 ["ID","Summary","secret_Status","Parent"], B 헤더 ["ID","Summary","SECRET_STATUS","parent"]
    fields = {f.a_col: f.b_col for f in decisions.fields}
    self.assertEqual(fields, {"secret_Status": "SECRET_STATUS", "Parent": None})

def test_compare_rule_uses_union_of_distinct_values(self):
    # 열 x: B 서로 다른 값 51개 -> compare False / 열 y: A 3개 ∪ B 5개 -> True / 열 z: B 비어 있고 A 2개 -> True

def test_value_rows_only_missing_in_b_prefilled_with_a_value(self):
    # A 열 값 ["Open","secret old","secret old"], B 값 ["Open","Closed"]
    self.assertEqual([(v.a_value, v.new_value, v.count) for v in decisions.values], [("secret old", "secret old", 2)])

def test_matching_unique_none_and_duplicates(self):
    # A: "one","two","dupA","dupA","dupB" / B: "one"(id 101), "dupB"(201), "dupB"(202)
    self.assertEqual([(m.action, m.b_id) for m in decisions.matches],
                     [("덮어씀", 101), ("새로 만듦", None), ("중복", None), ("중복", None), ("중복", None)])

def test_moved_note_for_overwrite_under_new_parent(self):  # 새 부모 아래 덮어씀 레코드 비고 == NOTE_MOVED, stats.moved == 1
def test_multi_value_warning_when_b_single(self):          # 비고가 NOTE_MULTI로 시작, stats.multi_value == 1
def test_previous_decisions_are_kept(self):
    # previous: 필드 b_col None(버림) -> 다시 분석해도 None
    #           값 new_value "Closed" + 같은 compared_b_col -> "Closed" 유지, compared_b_col이 다르면 A 값으로 다시 채움
    #           매칭 (a_row, summary) 같으면 b_id 999, action "덮어씀" 유지
def test_stats_counts(self):                                # 위 matching 데이터에서 overwrite 1, create 1, duplicate 3
```

- [ ] **Step 2: 실패 확인** — `...AnalyzeTest -v`, Expected: FAIL
- [ ] **Step 3: 위 규칙대로 구현**
- [ ] **Step 4: 통과 확인** — Expected: PASS
- [ ] **Step 5: 커밋**

```bash
git commit -am "feat(migration): 필드·값·Summary 매칭 결정 분석 추가"
```

---

### Task 4: 결정표 쓰기·읽기

**Files:**
- Modify: `scripts/migrate_tracker_items.py`
- Test: `tests/test_migrate_tracker_items.py`

**Interfaces:**
- Consumes: `Decisions` 계열, `ExportSheet`, `b_candidate_headers`, `value_key`
- Produces:
  - `decision_path(a_path: Path) -> Path`, `upload_path(a_path: Path) -> Path`
  - `write_decisions(path: Path, decisions: Decisions, b: ExportSheet) -> None`
  - `read_decisions(path: Path) -> Decisions` — 목록 순서는 시트 행 순서(목록 i번째 = 시트 i+2행)

시트 양식(읽기·쓰기 모두 이 이름에 기댄다):
- `필드`: 1행 `A 열 | B 열 | 값 비교 | 비교한 B 열`. D열 숨김. B열 드롭다운은 `_목록` 시트 A열 범위(`b_candidate_headers`).
  C열 드롭다운은 `"예,아니오"`.
- `값`: `A 열 | A 값 | 바꿀 값 | 건수`. C열 드롭다운은 그 행 A 열이 가리키는 B 열의 값 목록(`_목록` 시트의 해당 열 범위),
  `showErrorMessage=False`(목록 밖 값도 적을 수 있게).
- `매칭`: `A 행 | A Summary | B id | 처리 | 비고`. D열 드롭다운은 `"덮어씀,새로 만듦,중복"`.
- `_목록`: 숨김 시트(`sheet_state = "hidden"`). A열은 B 후보 헤더, 그다음 열부터 값 비교한 B 열마다 그 열의 값 키 목록.
- 사람이 고치는 칸(필드 B·C열, 값 C열, 매칭 C·D열)은 `PatternFill("solid", fgColor="FFF2CC")`.
- 읽기: 시트나 헤더가 없으면 `MigrationError("결정표 양식이 맞지 않습니다 -> 결정표를 지우고 analyze를 다시 돌려 주세요")`.
  `B 열` 빈칸 → None, `값 비교` == "예" → True, `바꿀 값`은 `value_key`(None = 빈칸), `B id`는 `HierarchyProcessor._item_id_text`가
  숫자 글자면 `int`, 아니면 None, `처리`는 `strip()`한 글자 그대로.

- [ ] **Step 1: 실패하는 테스트 작성** (`class DecisionFileTest`)

```python
def test_roundtrip(self):
    script.write_decisions(path, decisions, b_sheet)
    self.assertEqual(script.read_decisions(path), decisions)

def test_layout(self):
    wb = load_workbook(path)
    self.assertEqual(wb.sheetnames, ["필드", "값", "매칭", "_목록"])
    self.assertEqual(wb["_목록"].sheet_state, "hidden")
    self.assertTrue(wb["필드"].column_dimensions["D"].hidden)
    self.assertGreaterEqual(len(wb["매칭"].data_validations.dataValidation), 1)

def test_formula_like_text_stays_text(self):   # a_value "=secret()" -> 셀 data_type "s", 다시 읽어 "=secret()"
def test_float_and_text_b_id_parse(self):      # B id 칸에 1234.0, "1234" -> 1234 / "abc" -> None
def test_missing_sheet_raises(self):           # "매칭" 시트를 지운 파일 -> MigrationError
def test_paths(self):                          # decision_path(Path("x/secret.xlsx")) == Path("x/secret_결정표.xlsx"), upload_path도 같은 규칙
```

- [ ] **Step 2: 실패 확인** — `...DecisionFileTest -v`, Expected: FAIL
- [ ] **Step 3: 구현** — 저장은 같은 폴더 임시 이름에 쓴 뒤 `os.replace`.
- [ ] **Step 4: 통과 확인** — Expected: PASS
- [ ] **Step 5: 커밋**

```bash
git commit -am "feat(migration): 필드·값·매칭 결정표 Excel 쓰기·읽기 추가"
```

---

### Task 5: 변환 전 결정표 검사

**Files:**
- Modify: `scripts/migrate_tracker_items.py`
- Test: `tests/test_migrate_tracker_items.py`

**Interfaces:**
- Consumes: `Decisions`, `ExportSheet`, `b_candidate_headers`
- Produces:
  - `@dataclass(frozen=True) class Problem`: `kind: str`, `sheet: str`, `row: int`(결정표 행 번호, 시트 전체 문제면 1)
  - `check_decisions(decisions: Decisions, a: ExportSheet, b: ExportSheet) -> list[Problem]`
  - 문구 상수(`kind`에 그대로 들어간다):
    - `FIELD_UNKNOWN_B = "필드: B 파일에 없는 B 열 이름"`
    - `FIELD_DUP_B = "필드: 두 A 열이 같은 B 열을 가리킴"`
    - `FIELD_STALE = "필드: 값 비교 뒤 B 열이 바뀜 -> analyze를 다시 돌려 주세요"`
    - `FIELD_A_CHANGED = "필드: A 파일 열과 맞지 않음 -> analyze를 다시 돌려 주세요"`
    - `MATCH_STALE = "매칭: A 파일 레코드와 맞지 않음 -> analyze를 다시 돌려 주세요"`
    - `MATCH_DUP = "매칭: 중복이 남아 있음 -> B id를 적고 덮어씀으로 바꾸거나 새로 만듦으로 바꿔 주세요"`
    - `MATCH_NO_ID = "매칭: 덮어씀인데 B id가 비었거나 B 파일에 없음"`
    - `MATCH_SAME_ID = "매칭: 같은 B id를 두 레코드가 씀"`
    - `MATCH_BAD_ACTION = "매칭: 처리 칸이 덮어씀·새로 만듦·중복이 아님"`
    - `MATCH_NO_SUMMARY = "매칭: Summary가 없는 레코드"`

규칙: 필드 시트의 `a_col` 집합이 A 헤더(id·Summary 제외)와 다르면 `FIELD_A_CHANGED`. `b_col`이 후보 헤더에 없으면
`FIELD_UNKNOWN_B`, 같은 `b_col`(casefold)을 가진 행이 둘 이상이면 그 행 모두 `FIELD_DUP_B`, `compare`인데 `b_col != compared_b_col`이면
`FIELD_STALE`. 매칭 시트의 (a_row, summary) 집합이 A 레코드의 (`_start_excel_row`, Summary 키) 집합과 다르면 `MATCH_STALE`.
행마다 처리 값, 중복, B id(B 레코드 id 집합에 있어야 함), Summary 없음을 본다. 같은 B id를 쓰는 `덮어씀` 행이 둘 이상이면 모두 `MATCH_SAME_ID`.

- [ ] **Step 1: 실패하는 테스트 작성** (`class CheckDecisionsTest`)

```python
def test_clean_decisions_have_no_problems(self):    # analyze 결과 그대로(중복 없음) -> []
def test_each_problem_kind(self):
    # 결정 하나씩 망가뜨려 기대 kind와 row를 확인 (subTest로 위 10개 kind 모두)
    self.assertIn(script.Problem(script.MATCH_DUP, "매칭", 4), problems)
def test_changed_a_file_is_stale(self):              # analyze 뒤 A에 레코드 하나 추가한 파일로 검사 -> MATCH_STALE 포함
```

- [ ] **Step 2: 실패 확인** — `...CheckDecisionsTest -v`, Expected: FAIL
- [ ] **Step 3: 위 규칙대로 구현**
- [ ] **Step 4: 통과 확인** — Expected: PASS
- [ ] **Step 5: 커밋**

```bash
git commit -am "feat(migration): 변환 전 결정표 중복·누락·불일치 검사 추가"
```

---

### Task 6: B 업로드 파일 쓰기

**Files:**
- Modify: `scripts/migrate_tracker_items.py`
- Test: `tests/test_migrate_tracker_items.py`

**Interfaces:**
- Consumes: `ExportSheet`, `Decisions`, `plan_output_order`, `value_key`, 액션 상수
- Produces:
  - `@dataclass class ConvertStats`: `overwrite`, `create`, `moved`, `columns_kept`, `columns_dropped`, `replaced_cells`, `blanked_cells` (모두 `int`)
  - `write_upload_file(a_path: Path, a: ExportSheet, b: ExportSheet, decisions: Decisions, out_path: Path, *, sheet: str | int, header_row: int) -> ConvertStats`

규칙(스펙 7.4):
- A 워크북을 `load_workbook(a_path, data_only=True)`로 열고 새 워크북에 같은 시트 제목으로 쓴다. 헤더는 1행.
- 열: A 순서대로 id 열, Summary 열, `b_col`이 있는 열만. 헤더는 id → `"id"`, Summary → `b.summary_col`, 그 밖 → `b_col`.
  A에 id 열이 없으면 맨 앞에 `"id"` 열을 넣는다. 열 너비를 복사한다.
- 행: `plan_output_order` 순서로, 레코드마다 A의 `_start_excel_row`~`_end_excel_row` 중 `a.rows`에 있는 행만 복사한다.
- 칸: 값과 `font`, `fill`, `border`, `alignment`, `number_format`, `protection`을 복사한다. `compare`인 필드 칸은 `value_key`가
  값 결정에 있으면 `new_value`로 바꾼다(`None`이면 빈칸). 옮긴 레코드는 Summary 칸 `alignment.indent`를 감소량만큼 줄인다.
  id 칸은 `덮어씀` 레코드의 첫 행에만 B id, 나머지는 빈칸.
- action은 매칭 결정을 `a_row`로 A 레코드에 붙여 얻는다(검사를 통과한 결정만 들어온다고 본다).

- [ ] **Step 1: 실패하는 테스트 작성** (`class WriteUploadFileTest`, 결과를 `ExcelReader`+`HierarchyProcessor`로 다시 읽어 본다)

```python
def test_output_rereads_as_same_records_with_b_ids_on_first_row(self):
    # 덮어씀 레코드(2줄)와 새로 만듦 레코드 -> 다시 읽은 레코드 수 2, 첫 레코드 id 101, 둘째 id 없음, 둘째 줄 id 칸 빈칸
def test_headers_renamed_dropped_and_id_inserted_when_missing(self):
    # A 헤더 ["Summary","secret_a","secret_drop"](id 없음), 매핑 secret_a -> "B_a", secret_drop -> None
    self.assertEqual(headers, ["id", "Summary", "B_a"])
def test_values_replaced_and_blanked_per_cell(self):
    # 이어지는 줄 칸까지 바뀜, stats.replaced_cells == 2, stats.blanked_cells == 1
def test_moved_block_goes_to_end_as_top_level(self):
    # P(새로) > C(덮어씀) > C1(새로): 다시 읽으면 마지막 두 레코드가 C, C1이고 C의 parent_row_id None, C1의 부모는 C
def test_unmoved_indent_is_kept(self):              # 옮기지 않은 C의 Summary 칸 alignment.indent == 1
def test_formula_like_text_stays_text(self):        # A 칸 "=secret" -> 결과 칸 data_type "s", 값 "=secret"
def test_source_file_is_unchanged(self):            # 쓰기 전후 A 파일 바이트 sha256 같음
```

- [ ] **Step 2: 실패 확인** — `...WriteUploadFileTest -v`, Expected: FAIL
- [ ] **Step 3: 위 규칙대로 구현** — 저장은 임시 이름에 쓴 뒤 `os.replace`.
- [ ] **Step 4: 통과 확인** — Expected: PASS
- [ ] **Step 5: 커밋**

```bash
git commit -am "feat(migration): 결정표대로 B 업로드용 Excel 쓰기 추가"
```

---

### Task 7: 명령과 화면 출력, 사용 문서

**Files:**
- Modify: `scripts/migrate_tracker_items.py`
- Create: `docs/tracker-item-migration.md`
- Modify: `docs/index.md`(문서 목록에 한 줄), `docs/feature-status.md`(현재 제공 기능에 한 줄)
- Test: `tests/test_migrate_tracker_items.py`

**Interfaces:**
- Consumes: 앞 Task의 모든 공개 함수
- Produces: `clear_screen() -> None`, `main(argv: list[str] | None = None) -> int`(0 성공, 1 멈춤, 2 예상하지 못한 오류),
  `if __name__ == "__main__": raise SystemExit(main())`

명령: `analyze|convert A파일 B파일 [--sheet 0] [--header-row 1] [--summary-column 이름]`. `--sheet`는 글자로 받아
`ExcelReader`에 그대로 넘긴다(숫자 글자는 순번). A는 `with_hierarchy=True`, B는 `False`로 읽는다.
B에 id 열이 없으면 `MigrationError("B 파일에 id 열이 없습니다 -> ID 열을 넣어 다시 내보내 주세요")`.

`analyze` 화면(괄호 안 줄은 값이 0이면 찍지 않는다):

```
[분석] A 레코드 {a_records}건 / B 아이템 {b_items}건
  매칭: 덮어씀 {overwrite} (그중 위치 유지로 옮김 {moved}), 새로 만듦 {create}, 중복 {duplicate}
  필드: 옮김 {fields_kept}, 버림 {fields_dropped}
  값: 확인할 값 {values_to_check}개 (열 {value_columns}개)
 (  경고: Summary 없는 레코드 {no_summary}건)
 (  경고: 여러 값이 값 하나 필드로 감 {multi_value}건)
결정표를 A 파일과 같은 폴더에 만들었습니다.
 (먼저 매칭 시트의 중복 {duplicate}건을 정해 주세요.)
다음: 결정표의 노란 칸을 확인하고 convert를 돌려 주세요.
```

결정표가 이미 있으면 `read_decisions`로 읽어 `previous`로 넘긴다.

`convert` 화면 — 성공:

```
[변환] 덮어씀 {overwrite} (그중 위치 유지로 옮김 {moved}), 새로 만듦 {create}
  열: 옮김 {columns_kept}, 버림 {columns_dropped} / 값: 바꾼 칸 {replaced_cells}, 비운 칸 {blanked_cells}
B 업로드 파일을 A 파일과 같은 폴더에 만들었습니다. 헤더 행은 1입니다.
다음: 배치 작업의 혼합 처리로 검증까지 돌려 보세요. 빈칸으로 B 값을 지우는 업로드 옵션은 아직 없습니다.
```

멈춤(종류는 처음 나온 순서, 최대 10종류, 행은 앞 5개 뒤에 ` 외 N`):

```
[변환 멈춤] 결정표에서 고칠 곳 {총 건수}건
  {kind}: {n}건 ({sheet} 시트 {행1, 행2, ...})
결정표를 고친 뒤 convert를 다시 돌려 주세요.
```

결정표가 없으면 `MigrationError("결정표가 없습니다 -> analyze를 먼저 돌려 주세요")`.

예외 처리: `MigrationError` → `"실패: {메시지}"`, 반환 1. `PermissionError` →
`"실패: 파일이 다른 프로그램에서 열려 있습니다 -> Excel에서 닫고 다시 실행해 주세요"`, 반환 1. 그 밖 →
`"실패: 예상하지 못한 오류({type(exc).__name__}) -> 자세한 내용은 %TEMP%\migrate_tracker_items.log"`, traceback을 로그에 쓰고 반환 2.

- [ ] **Step 1: 실패하는 테스트 작성** (`class MainTest`, `clear_screen`은 `patch.object(script, "clear_screen")`,
  출력은 `contextlib.redirect_stdout`. 임시 폴더 이름·A/B 파일 이름·열 이름·칸 값에 모두 `secret`을 넣는다)

```python
def assert_safe_screen(self, text):
    self.assertNotIn("secret", text)
    self.assertLessEqual(len(text.splitlines()), 40)
    self.assertLessEqual(max(map(len, text.splitlines())), 120)

def test_analyze_then_convert(self):            # 반환 0, 0 / 결정표·결과 파일 생김 / 두 화면 모두 assert_safe_screen
def test_rerun_analyze_keeps_user_edits(self):   # 결정표 필드 B 열 하나를 openpyxl로 비운 뒤 다시 analyze -> 그 필드 b_col None
def test_convert_stops_on_duplicates(self):      # 반환 1, "중복이 남아 있음"과 "매칭 시트" 포함, 결과 파일 없음
def test_convert_without_decisions(self):        # 반환 1, "analyze를 먼저" 포함
def test_b_without_id_column_stops(self):        # 반환 1, "id 열이 없습니다" 포함
def test_permission_error_message(self):         # write_decisions가 PermissionError("secret path") -> "Excel에서 닫고" 포함, secret 없음
def test_unexpected_error_writes_log(self):
    # read_export가 RuntimeError("secret detail"), tempfile.gettempdir를 임시 폴더로 patch
    # 반환 2, 화면에 "RuntimeError"와 "%TEMP%\\migrate_tracker_items.log", secret 없음 / 로그 파일에 "secret detail"
```

- [ ] **Step 2: 실패 확인** — `...MainTest -v`, Expected: FAIL
- [ ] **Step 3: 구현**
- [ ] **Step 4: 통과 확인** — Expected: PASS
- [ ] **Step 5: 사용 문서 작성** — `docs/tracker-item-migration.md`: 언제 쓰는지, A·B 내보내기 준비(ID 열 포함), `analyze` 명령
  (cmd 블록), 결정표 세 시트를 고치는 법(노란 칸, 빈칸의 뜻, 중복·옮김 비고), `convert` 명령, 배치 작업 혼합 처리로 올리는 법과
  헤더 행 1, 빈칸으로 B 값을 지우는 업로드 옵션이 아직 없다는 점, 한계(참조·첨부·댓글은 안 옮김, 덮어쓴 아이템은 자리 유지).
  `docs/index.md`와 `docs/feature-status.md`에 한 줄씩 링크·요약.
- [ ] **Step 6: 커밋**

```bash
git add scripts/migrate_tracker_items.py tests/test_migrate_tracker_items.py docs/tracker-item-migration.md docs/index.md docs/feature-status.md
git commit -m "feat(migration): 이관 도구 analyze·convert 명령과 사용 문서 추가"
```

---

### 마무리 검증

- [ ] `.venv\Scripts\python.exe -m ruff check .` → `All checks passed!`
- [ ] `.venv\Scripts\python.exe -m mypy` 그리고 `.venv\Scripts\python.exe -m mypy --platform linux` → `Success`
- [ ] `$env:QT_QPA_PLATFORM="offscreen"; .venv\Scripts\python.exe -m unittest discover -s tests -q` → `OK`
- [ ] GUI 코드는 바꾸지 않으므로 `run-gui` 확인은 하지 않는다.

병합 뒤(이 계획 밖): main의 `todo.md`에 실제 A·B 파일로 `analyze`·`convert`·배치 검증을 돌려 보는 절을 넣는다(스펙 9절 2단계).
