# 업로드 기능 동작 정리

Excel 파일을 Codebeamer Tracker Item으로 생성·수정하는 업로드 기능이 현재 코드에서 어떻게 동작하는지
정리한 문서입니다. 코드와 기존 문서를 읽어 확인한 범위만 적었고, 실행이나 실서버 호출로 확인하지 못한
동작은 [미확인 사항](#미확인-사항)에 따로 모았습니다.

- schema 해석 규칙, 지원 field 매트릭스, API 목록의 상세: [Codebeamer 업로드 조사 정리](./codebeamer-upload-reference.md)
- 모듈 책임과 전체 순서도: [아키텍처](./architecture.md)

## 1. 실행 진입점

| 진입점 | 용도 | 업로드 모드 |
| --- | --- | --- |
| `gui_main.py` | 기본 경로. `src/gui/app.py`의 `run_gui()`로 GUI를 띄운다. `--version`, `--smoke-test` 옵션만 있다. | create / update / upsert |
| `cli_main.py` | 유지보수용 대화형 CLI. `wizard.upload(dry_run=...)` 후 `save_state()`를 호출한다. | create만 호출 |
| `main.py` | `cli_main.main()`을 그대로 부르는 과거 진입점 | create만 |

GUI 경로의 호출 순서:

1. 앱 셸에서 `배치 작업` 화면(`src/gui/batch_window.py`)을 연다.
2. 업로드 화면의 시작 버튼 → `BatchUploadWindow._start_upload()` (`src/gui/window_upload.py`)
3. 백그라운드 스레드 `UploadWorker.run()` (`src/gui/worker.py`)
4. `GuiUploadPipelineService.run_batch_upload()` (`src/gui/upload_service.py`, façade)
   → `BatchUploadService.run_batch_upload()` (`src/gui/batch_upload.py`)
5. 파일마다 `CodebeamerUploadWizard`(`src/wizard.py`)를 준비하고 모드에 따라
   `upload()` / `update_items()` / `upsert_items()`(`src/wizard_operations.py`)를 호출한다.

## 2. 업로드 모드와 기존 아이템 식별

모드 정규화와 판정은 `src/upload_policy.py`가 단일 출처입니다. 알 수 없는 값은 `create`로 정규화됩니다.

| 모드 | 화면 표기 | 생성 | 수정 | 루트(상단) 항목 생성 |
| --- | --- | --- | --- | --- |
| `create` | 업로드 | O | X | O |
| `update` | 업데이트 | X | O | X |
| `upsert` | 혼합 처리 | O | O | O (생성 행에만) |

### 기존 아이템 식별 (`src/wizard_update_payload.py`)

- Excel의 `id` 열이 수정 대상 item id입니다. 이름이 정확히 `id`인 열을 우선하고, 없으면 대소문자만 다른
  열(`ID` 등)을 씁니다. `_`로 시작하는 내부 열은 제외합니다.
- 값은 양의 정수, `123.0` 형태 숫자, 숫자 문자열만 허용합니다. bool, 0 이하, 소수, 그 밖의 문자열은
  `UPDATE_ITEM_ID_INVALID`입니다.
- 이름이나 summary로 기존 아이템을 찾는 경로는 없습니다. id 열이 유일한 식별 수단입니다.

### 모드별 행 판정 (`src/wizard_payload_cache.py`)

- `create`: 모든 행을 생성 payload로 만듭니다.
- `update`: `id` 열이 없으면 `UPDATE_ITEM_ID_COLUMN_MISSING`, 값이 비면 `UPDATE_ITEM_ID_MISSING`으로
  그 행을 막습니다.
- `upsert`: `id` 값이 있는 행은 수정, 비어 있는 행은 생성으로 나눕니다(`_operation` 열). `id` 열 자체가
  없으면 전부 생성입니다.
- 같은 파일 안에서 같은 id가 두 번 이상 나오면 해당 행 모두 `UPDATE_ITEM_ID_DUPLICATE`입니다.
  여러 파일에 걸친 중복은 검증 단계에서 오류로 표시하고, 업로드 시작 시에도 다시 막습니다.

### 수정 payload 구성

- 행에서 수정 범위에 해당하고 값이 있는 필드(기본값, 빈칸이면 지우기 포함)만 모아
  `{"fieldValues": [...]}`를 만들고 `PUT /v3/items/{id}/fields`로 보냅니다. 서버는 적은 필드만 바꾸고
  나머지는 그대로 둡니다. 기본 필드(이름, 설명, 상태 등)도 schema의 필드 번호와 `valueModel`로 적습니다.
- 아이템 전체를 바꾸는 `PUT /v3/items/{id}`는 쓰지 않습니다. 매핑하지 않은 필드까지 다시 보내게 되어, 쓸 수
  없는 필드가 하나만 있어도 서버가 `Field with N id is not writable`로 수정을 거절합니다.
- 업로드 직전에 `GET /v3/items/{id}`로 기존 아이템을 읽는(세션 내 cache) 것은 tracker 확인과, 표에서 매핑하지
  않은 열의 기존 값을 채우는 데만 씁니다.
- 보낼 필드가 하나도 없는 행은 요청 없이 성공으로 기록합니다.
- 조회한 아이템의 tracker가 현재 선택한 tracker와 다르면 `UPDATE_ITEM_TRACKER_MISMATCH`로 막습니다.
- 검증 단계와 파일 준비 단계에서는 수정 대상 아이템을 조회하지 않습니다. 따라서 조회 실패
  (`UPDATE_ITEM_FETCH_FAILED`)와 tracker 불일치는 실제 업로드 단계에서 실패로 드러납니다.
  아래 `parent` 열의 목적지 아이템은 이와 달리 payload를 만들 때 조회합니다.
- `upsert`에서 같은 계층 안에 새로 만드는 조상 아래에 있는 수정 행은
  `UPSERT_UPDATE_WITH_NEW_ANCESTOR`로 막습니다.
- 테스트 모드(오프라인)에서는 `update`·`upsert` 실행을 거부합니다.

### 빈칸이면 지우기

수정 행의 빈칸은 기본으로 기존 값을 그대로 둡니다. 매핑 표에서 **빈칸이면 지우기**를 체크한 열만 빈칸이 기존
값을 지웁니다. 아래 버튼 줄의 **빈칸이면 지우기 모두 선택**은 고를 수 있는 열을 한꺼번에 켜거나 끕니다. 수정이
없는 `create` 모드에서는 둘 다 숨깁니다.

- 대상: 수정 행(`update`의 모든 행, `upsert`의 수정 행)에서 체크한 열의 필드 중, 행 값도 수정 범위 기본값도
  없는 필드. 기본값이 있으면 기본값이 먼저입니다. 생성 행과 수정 체크를 끈 열은 대상이 아닙니다.
- 체크할 수 없는 필드: 이름(Summary), 상태 필드, 필수 필드, 비우는 모양을 모르는 형식(URL, 색, 기간 등).
  비어 있으면 기존 값이 남습니다. 이유는 체크박스의 도움말에 나옵니다.
- TableField: 수정 범위로 매핑한 표 열을 모두 체크했고 모두 비었을 때만 그 열을 비웁니다. 매핑하지 않은
  열의 값은 남으므로, 표를 완전히 비우려면 모든 열을 매핑합니다.
- 빈 값 모양은 작업공간 일괄 수정의 값 비우기(`src/gui/tracker_bulk_update.py`)와 같습니다.
  - 사용자 정의 필드: 선택·참조·TableField는 `values: []`, 정수·소수·불리언·날짜는 `value: null`,
    텍스트·위키 텍스트는 `value: ""`
  - 기본 필드: 참조(`assignedTo`, `versions` 등)는 `values: []`, 글자(`description` 등)는 `value: ""`,
    날짜·숫자는 `value: null`
- 화면을 거치지 않고 체크할 수 없는 필드가 넘어오면 그 행을 `BLANK_CLEAR_NOT_ALLOWED`로 막습니다.
- 고른 Excel 열은 업로드 설정(preset)에 `clear_blank_columns`로 저장합니다. 이 키가 없는 예전 preset은 고른
  열이 없는 것으로 읽습니다.

### 새 최상위 행의 목적지: `parent` 열

- `create`·`upsert`에서 Excel `parent` 열에 기존 item id를 적으면, 새로 만드는 최상위 행을 그 아이템
  아래에 만듭니다. 열은 `id` 열과 같은 규칙으로 찾습니다(이름이 정확히 `parent`인 열 우선, 없으면
  대소문자만 다른 열). `update`에서는 이 열을 보지 않습니다.
- 값 규칙은 `id` 열과 같습니다. 숫자로 해석할 수 없으면 `PARENT_ITEM_ID_INVALID`입니다.
- payload를 만들 때 목적지를 `GET /v3/items/{id}`로 조회합니다. 조회 실패는 `PARENT_ITEM_FETCH_FAILED`,
  선택한 tracker의 아이템이 아니면 `PARENT_ITEM_TRACKER_MISMATCH`로 그 행을 검증에서 막습니다.
  같은 목적지는 한 번만 조회하고, 수정 대상 cache에는 넣지 않습니다.
- 수정 행과 하위 행(Excel 계층에 상위 행이 있는 행)의 `parent` 값은 쓰지 않습니다. 막지 않고 검증 화면에
  안내 한 줄을 띄웁니다. 수정 행은 기존 위치를 유지하고, 하위 행은 Excel의 상위 행 아래에 만듭니다.
- 검증 화면에서 내보내는 `create`·`upsert` 업로드 템플릿에는 요약 열 앞에 `parent` 열이 있고, 사용 안내
  시트에 입력 방법이 있습니다. `update` 템플릿에는 넣지 않습니다.

### 필드별 생성/수정 범위

매핑 열과 기본값마다 `{create, update}` 범위(operation scope)를 가집니다. 지정하지 않으면 모드 기본값
(`create`는 생성만, `update`는 수정만, `upsert`는 둘 다)을 씁니다. 한 필드에 같은 작업으로 열이 두 개 이상
매핑되면 검증 오류입니다. 생성에는 한 열, 수정에는 다른 열을 쓰는 것은 허용합니다.

## 3. Excel 해석과 계층 구성

### 읽기 (`src/excel_reader.py`)

- `openpyxl`이 지원하는 형식은 `openpyxl`(read-only, 수식은 계산값)로 읽고, 구형 형식은 `xlwings`
  (데스크톱 Excel 필요)로 읽습니다.
- 헤더 행 번호와 summary 열 이름은 화면에서 정합니다. summary 열이 없으면 오류입니다.
- 모든 칸이 빈 행은 건너뜁니다. 각 행에 실제 Excel 행 번호 `_excel_row`와 들여쓰기 `_summary_indent`를
  붙입니다.
- 셀 안의 CR은 Excel이 `_x000D_`로 적어 두고 `openpyxl`은 그 글자를 그대로 돌려줍니다. 행을 정리할 때
  이를 되돌리고, CRLF·CR을 Excel에서 Alt+Enter로 넣는 줄바꿈(LF)으로 맞춥니다.
- 들여쓰기 판단 순서: 셀 서식의 indent → Excel `IndentLevel` → summary 문자열 앞 공백 수 ÷ 4.

### 멀티라인 병합 (`src/hierarchy_processor.py`)

- `Upload Record Key` 열이 없을 때
  - summary가 있는 행이 새 레코드의 시작입니다.
  - `id` 열이 있으면 summary가 비어도 앞 레코드와 다른 id가 나오는 행부터 새 레코드입니다.
  - 첫 summary 앞의 행도 레코드로 남깁니다(생성 행이면 이후 `ITEM_NAME_MISSING`으로 막힘).
  - list 열(`multipleValues=true` field에 매핑된 열)은 값을 모아 list로, 그 밖의 열은 첫 번째 값을 씁니다.
- `Upload Record Key` 열이 있을 때
  - 같은 키의 연속된 행이 한 레코드입니다. 키가 비거나, 같은 키가 떨어져 다시 나오면 오류입니다.
  - 한 레코드 안에서 일반 필드 값이 행마다 다르면 오류입니다.
  - `TableFieldName.ColumnName` 열은 빈 칸 위치까지 보존해 행 순서대로 모읍니다.

### 계층

- 병합된 레코드에 `_row_id`(0부터)를 붙이고 들여쓰기 stack으로 `parent_row_id`, `depth`를 계산합니다.
- 들여쓰기가 앞 행보다 2단계 이상 늘어나면 오류입니다.
- `upload_name`은 summary 값입니다.

### 루트(상단) 항목 (`src/gui/root_item_service.py`)

- 생성이 가능한 모드에서만 씁니다. 파일 단위(파일명 또는 파일명 정규식)와 열 값 기준 그룹 단위가 있습니다.
- 최상위 생성 행만 루트 항목 아래로 들어갑니다. `upsert`의 수정 행은 기존 위치를 유지하고, `parent` 열로
  목적지를 정한 행은 루트 항목이 아니라 그 목적지 아래에 만듭니다.
- 루트 설정에 차단 이슈가 있거나 정규식 오류가 있으면 그 파일의 업로드 준비가 실패합니다.

## 4. 필드 매핑과 값 변환

- 자동 매핑 후보(`src/upload_pipeline.py`): 헤더와 schema field 이름이 같거나 대소문자만 다르면
  매핑하고, `표.열` 헤더는 TableField로 매핑합니다. 사용자가 매핑 화면에서 확정합니다.
- schema는 실행 시 `GET /v3/trackers/{id}/schema`로 가져와 평탄화합니다(`src/mapping_schema.py`).
- 값 변환은 field 종류별로 나뉩니다(상세는 조사 정리 문서의 지원 매트릭스).
  - 정적 option: option 이름 → reference
  - 사용자: 이름 조회 후, 숫자면 id 조회로 대체
  - `MemberField`: USER/ROLE/GROUP 이름 매칭, 여러 후보면 모호함으로 실패
  - `TrackerItemChoiceField`·`subjects`: 정규식으로 id만 추출(이름 조회는 꺼 둠)
  - TableField: `TableFieldValue` 구조를 그대로 유지. 서버는 받은 표로 기존 표를 통째로 바꾸므로, 수정
    범위에 한 표의 일부 열만 매핑하면 매핑하지 않은 열에 기존 표의 같은 줄 값을 채워 보냅니다. 빼고
    보내면 그 열이 지워지고, 상태나 권한으로 잠긴 열이면 서버가 수정을 거절합니다.
    - 줄은 순서로 짝짓습니다. Excel과 기존 표의 줄 순서가 다르면 값이 다른 줄에 붙으므로 검증 화면에
      표마다 안내 한 줄을 띄웁니다.
    - 기존 표가 Excel보다 길면 남는 줄은 매핑하지 않은 열의 값만 남습니다. 그 값이 없으면 줄을 뺍니다.
    - 표 칸이 모두 빈 행과 표 열을 매핑하지 않은 경우는 기존 표를 그대로 둡니다.
  - 날짜: `src/models/common.py`의 서버 형식 변환을 씁니다. datetime·date와 `YYYY-MM-DD`
    (`/`, `.` 구분, 시각 포함) 문자열만 받고, 일·월 순서가 모호한 문자열과 숫자는 오류로 막습니다.
- 여러 값 필드에서 id와 종류가 같은 값은 처음 것 하나만 보냅니다. 서버는 한 필드에 같은 값이 두 번 오면
  `Duplicate key`로 요청을 거절합니다. 이름과 id로 따로 적은 같은 사용자도 하나로 합칩니다.
- 행 값이 없는 필드에는 기본값을 보충합니다. 기본값도 생성/수정 범위를 따릅니다.
- 행 payload는 `payload_df`에 cache되고, 미리보기와 업로드가 같은 cache를 씁니다.

## 5. 사전 검증

검증은 `BatchValidationService.validate_mapping()`(`src/gui/batch_validation.py`)이 대표 파일과 나머지
파일 각각에 대해 같은 파이프라인(`run_validation_pipeline`)을 돌려 합칩니다.

다음 중 하나라도 있으면 업로드로 넘어가지 못합니다(`has_blocking_issues`).

- option/reference 검증 상태가 차단 목록에 해당: `DIRECT_PARSE_FAILED`, `DF_COLUMN_MISSING`,
  `FIELD_UNSUPPORTED`, `LOOKUP_REQUIRED`, `OPTION_MAP_MISSING`, `OPTION_NOT_FOUND`,
  `OPTION_SOURCE_UNAVAILABLE`, `TRACKER_ITEM_REGEX_MISSING`
- 사용자·멤버 조회 실패 계열 상태(`USER_NOT_FOUND`, `MEMBER_LOOKUP_AMBIGUOUS` 등)
- payload 생성 실패 행이 하나라도 있음(`parent` 목적지 오류 `PARENT_ITEM_*` 포함)
- 한 필드에 여러 열이 같은 작업으로 매핑됨
- 수정 모드에서 여러 파일에 같은 id가 있음
- 그 밖에 심각도 `오류`인 이슈

쓰지 않는 `parent` 값과 표 일부 열 수정 안내는 업로드를 막지 않습니다.

"빈칸이면 지우기"를 고른 열이 있고 수정이 있는 모드면 검증 요약에 "빈칸으로 덮어쓸 칸 N개"를
보여 줍니다. N은 준비된 수정 행에서 지울 칸 수입니다. 검증은 수정 대상 아이템을 조회하지 않으므로, 서버에
실제로 값이 있는지와 상관없이 셉니다.

검증 단계는 사용자·멤버·그룹·role 조회 결과를 cache에 남겨 업로드 단계에서 다시 씁니다.

## 6. API 호출과 업로드 순서

### 사용하는 쓰기 API (`src/codebeamer_client.py`)

| 동작 | 호출 |
| --- | --- |
| 생성 | `POST /v3/trackers/{trackerId}/items` (부모가 있으면 `parentItemId` query) |
| 수정 | `PUT /v3/items/{itemId}/fields` (이 행이 바꾸는 필드만) |
| 수정 전 조회, `parent` 목적지 확인 | `GET /v3/items/{itemId}` |

- 모든 요청은 rate limit(429 또는 rate limit 문구)일 때만 재시도합니다. 그 밖의 실패는 재시도하지
  않습니다. 재시도 간격 규칙은 조사 정리 문서에 있습니다.

### 배치 순서 (`BatchUploadService.run_batch_upload`)

1. 파일마다 wizard를 준비합니다(Excel 재사용 cache → 병합·계층 → 매핑·option → payload 생성,
   루트 항목 명세 계산). 준비에 실패한 파일은 실패 행 하나로 남깁니다.
2. 전체 건수를 `batch_total` 이벤트로 알립니다.
3. 준비된 파일을 순서대로 실행합니다. 파일 사이에 일시정지·중단을 확인합니다.
4. 파일별 실행 후 `save_state()`로 산출물을 파일별 하위 폴더에 저장합니다. 저장 실패는 경고만 남기고
   서버 결과는 유지합니다.

### 한 파일 안의 생성 순서 (`upload`)

1. 루트 항목: 명세 사이에 부모 키가 있으면 부모를 먼저 만들고, 부모를 만들 수 없는 명세는
   `UNRESOLVED_PARENT`로 남깁니다.
2. 데이터 행: `payload_status`가 READY인 행만 대상입니다. 최상위 행은 `parent` 열의 목적지, 없으면
   루트 항목, 그것도 없으면 tracker 최상위 아래에 만듭니다. 하위 행은 부모 행이 만든 item id
   (`created_map`)를 `parentItemId`로 씁니다.
3. 부모가 아직 없는 행은 건너뛰고, 진척이 없을 때까지 반복합니다. 끝까지 부모가 없는 행은
   `UNRESOLVED_PARENT`입니다.

### 수정과 혼합 순서

- `update_items`: READY 행을 Excel 순서대로 한 건씩 PUT합니다. 부모-자식 순서는 따지지 않습니다.
- `upsert_items`: 생성 단계(`insert`)를 먼저 모두 실행하고, 그다음 수정 단계(`update`)를 실행합니다.
  생성 단계에서 실패·미해결이 있고 `Continue on error`가 꺼져 있거나, 사용자가 중단하면 수정 단계는
  실행하지 않고 미해결로 남깁니다.

### Dry Run

실제 API를 부르지 않고 `DRYRUN-...` 형태의 가상 id로 같은 순서를 따라갑니다. 테스트 모드에서는
Dry Run만 실행할 수 있습니다.

## 7. 오류 처리, 일시정지·중단, 결과

### 오류 처리

- 행 단위 실패에는 HTTP 상태 코드, 응답 JSON, 사유를 남깁니다. 사유는 서버 주소·경로·인증값을 가린
  문자열입니다. 서버가 필드를 번호로만 알려 주면(`Field with <번호> id ...`) 현재 스키마에서 찾은 이름을
  `(필드: <번호>=<이름>)`으로 뒤에 붙입니다. 찾지 못하면 서버 문구만 표시하고, 저장하는 응답 JSON은 바꾸지 않습니다.
- 업로드 화면의 `Continue on error`(기본 켜짐)가 켜져 있으면 실패 행만 실패로 두고 진행합니다. 꺼져 있으면 첫 실패에서 멈추고
  실행하지 않은 행을 미해결로 돌려주며, 다음 파일도 실행하지 않습니다.
- 루트 항목(단일 루트 경로) 생성이 실패하면 그 파일의 데이터 행은 모두 미해결입니다.

### 일시정지·중단

- 일시정지는 행 사이, 파일 사이에서 0.1초 간격으로 대기합니다.
- 중단은 진행 중인 요청을 끊지 않고, 다음 행 또는 다음 파일로 넘어가기 전에 멈춥니다. 실행하지 않은
  READY 행과 준비하지 않은 파일은 사유와 함께 미해결로 남습니다.
- 앱을 닫을 때도 중단을 요청하고 진행 중인 항목이 끝날 때까지 기다립니다.

### 결과와 재시도

- 결과는 `success_df`, `failed_df`, `unresolved_df`와 단계별(`insert`/`update`) 건수입니다. 결과 표에는
  `_row_id`와 함께 사용자가 찾을 수 있는 Excel 행 표시(`excel_row`)와 원본 파일 정보를 붙입니다.
- 실패·미해결 행 중 payload가 READY였던 행과 아직 만들지 못한 루트 항목은 세션 재시도 대상입니다.
  `실패 항목 재시도`는 이미 만든 item id를 이어 받아 그 행만 다시 실행합니다. 파일 준비·매핑·payload
  생성 오류는 자동 재시도 대상이 아니며 검증 단계로 돌아가야 합니다.
- 같은 준비 데이터로 실제 업로드를 다시 처음부터 실행하려 하면 중복 생성 경고를 띄우고 확인을 받습니다.
- 실패 보고서를 Excel로 내보낼 수 있습니다.

### 저장 산출물 (`save_state`)

중간 DataFrame(CSV), schema·option map·매핑 설정(JSON), `payload_preview.jsonl`, 결과 CSV,
`failed_responses.jsonl`, `created_map.json`을 설정한 출력 폴더 아래 파일별 하위 폴더에 저장합니다.

## 8. 주요 코드 위치

| 영역 | 위치 |
| --- | --- |
| 진입점 | `gui_main.py`, `cli_main.py`, `main.py` |
| 업로드 시작·일시정지·중단·재시도 UI | `src/gui/window_upload.py`, `src/gui/page_execution_run.py` |
| 백그라운드 실행 | `src/gui/worker.py` |
| GUI 서비스 façade | `src/gui/upload_service.py` |
| 다중 파일 검증 | `src/gui/batch_validation.py`, `src/gui/validation_presenter.py` |
| 다중 파일 업로드·재시도 | `src/gui/batch_upload.py`, `src/gui/upload_context.py` |
| 루트 항목 | `src/gui/root_item_service.py`, `src/wizard_payload.py` |
| 모드 정책 | `src/upload_policy.py` |
| 공통 준비·검증 시퀀스 | `src/upload_pipeline.py` |
| Excel 읽기 | `src/excel_reader.py` |
| 병합·계층 | `src/hierarchy_processor.py` |
| schema·매핑·option | `src/mapping_service.py`, `src/mapping_schema.py`, `src/mapping_option.py`, `src/mapping_reference.py` |
| 사용자·멤버·tracker item 조회 | `src/wizard_user_lookup.py`, `src/wizard_tracker_lookup.py` |
| 생성 payload·TableField | `src/wizard_item_builder.py`, `src/models/` |
| 수정 대상 판정·병합, `parent` 목적지 | `src/wizard_update_payload.py` |
| 업로드 템플릿 내보내기 | `src/gui/upload_workbook_tools.py` |
| payload cache | `src/wizard_payload_cache.py` |
| 업로드 실행·결과 저장 | `src/wizard_operations.py` |
| HTTP·재시도 | `src/codebeamer_client.py` |

## 9. 관련 테스트

아래는 파일 이름과 본문 검색으로 연관을 확인한 목록입니다. 각 테스트의 세부 단언까지 모두 읽지는 않았습니다.

| 영역 | 테스트 |
| --- | --- |
| 모드 정책 | `tests/test_upload_policy.py` |
| Excel 읽기 | `tests/test_excel_reader.py` |
| 병합·payload cache·create/update/upsert 실행 | `tests/test_input_and_payload_cache.py` |
| 수정 대상 판정·병합 | `tests/test_wizard_update_payload.py`, `tests/test_wizard_payload_cache.py` |
| 생성 payload·TableField | `tests/test_wizard_item_builder.py`, `tests/test_payload_preconstruction.py` |
| 매핑·option·조회 | `tests/test_mapping_service.py`, `tests/test_wizard_option_resolution.py`, `tests/test_wizard_user_lookup.py`, `tests/test_wizard_tracker_item_lookup.py` |
| 오프라인 통합 | `tests/test_offline_payload_integration.py` |
| GUI 검증·매핑 파이프라인 | `tests/test_gui_batch_validation.py`, `tests/test_gui_validation_pipeline.py`, `tests/test_gui_mapping_pipeline.py`, `tests/test_gui_validation_presenter.py` |
| GUI 배치 업로드·재시도 | `tests/test_gui_batch_upload.py`, `tests/test_gui_batch_pipeline.py`, `tests/test_gui_window_upload_retry.py` |
| 루트 항목 | `tests/test_gui_root_item_service.py`, `tests/test_gui_root_item_pipeline.py` |
| 업로드 템플릿 | `tests/test_gui_upload_workbook_tools.py` |
| 작업 스레드 | `tests/test_gui_worker_start_failures.py`, `tests/test_gui_worker_diagnostics.py` |
| HTTP 재시도 | `tests/test_codebeamer_client_retry.py` |

## 미확인 사항

이 문서를 쓰면서 실행하거나 실서버로 확인하지 않은 동작입니다.

- 실서버에서의 실제 생성·수정 결과, 서버 응답 형식, rate limit 재시도 동작
- `parent` 열로 정한 목적지 아래에 실서버가 실제로 만들어 주는지
- 구형 Excel 형식(`xlwings` 경로)의 읽기와 들여쓰기 판단
- `Status`를 생성 payload에 직접 넣을 때 workflow 전이 제약에 걸리는지(조사 정리 문서에 TODO로 남아 있음)
- 기본 필드 가운데 이름(Summary)·설명·상태 밖의 필드를 `PUT /v3/items/{itemId}/fields`로 고칠 때의 서버 응답
- 중단 요청 시 진행 중이던 요청이 서버에 반영됐는지의 판단(코드는 끝날 때까지 기다리기만 함)
- CLI 경로의 세부 대화 흐름(create 호출과 산출물 저장만 확인)
- 위 테스트 목록의 세부 단언과 이번 시점의 테스트 통과 여부(이번 작업에서는 테스트를 실행하지 않음)
