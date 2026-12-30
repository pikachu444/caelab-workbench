# 현재 상태

## Stage 2 WP-2A — 실행 5상태 분리·`loop_state`·비유한수 사전 기록 — 2026-12-30 (브랜치 검증 중)

- **비유한수 사전 감사 및 자동 채택 차단 (`caelab/result_summary.py`, `caelab/native/results.py`, `caelab/solvers/calculix.py`)**: `finite_summary()`가 `NaN`/`Inf`를 `null`로 바꾸기 전에 `NonfiniteAudit`(`nan_count`, `inf_count`, 상한 64개 위치, `truncated`)로 원시 수치를 기록하는 `inspect_nonfinite()`, `extract_result_nonfinite_audit()`, `classify_numerical_state()`(`not_run`/`valid`/`invalid_nan`/`invalid_inf`/`missing`), `is_auto_adoptable()`를 추가했습니다. FRD 필드(알려지지 않은 절점 포함)·변위 크기 오버플로·DAT 원시 행(`parse_dat()`에서 리터럴 `NaN`/`±Inf`를 행 폐기 전에 감사, `total force`/`total displacement` 시작 토큰 포함)·DAT 최대 변위(`NaN`과 오버플로 안내 문구 분리)에서 비유한수를 직결 기록하고 JSON 직렬화(`allow_nan=False`)를 보장합니다. `parse_state="partial"`, 비수치 `max_displacement`, 빈/메타데이터 전용(`num_*`·`*_count`) 프레임은 비유한수가 없어도 `valid`로 올리지 않고 `missing`으로 분류하며, `STRESS` 전용 FRD, DAT 전용 결과, 루트 `summary`를 쓰는 `Code_Aster`(`dict` `fields`)·`LS-DYNA` 결과는 계속 `valid`로 유지합니다.
- **실행별 5상태 및 `loop_state` 분리 (`caelab/native/run_store.py`)**: 기존 `parse_state` 값(`unparsed`/`reading`/`readable`/`partial`/`failed`/`missing`/`unsupported`)과 위치 인자 호환을 유지한 채 `NativeRun` 끝에 `numerical_state`, `numerical_audit`, `physics_gate_state`(`not_run`/`pass`/`fail`/`inconclusive`), `approval_state`(`unapproved`/`approved`/`rejected`), `approved_input_revision`을 추가했습니다. `process_state` 별칭, `canonical_parse_state()`, `_UNSET` 센티널로 명시적 `None`을 미승인 처리하는 `effective_approval_state()`/`invalidate_approval_if_revision_changed()`, 쓰기/읽기 enum 검증 및 JSON `parse_constant` 비유한 상수 거부를 추가했습니다. `ACTIVE_STATES`에 `cancel_requested`를 포함시켜 중단 복구 시 `interrupted`로 전환(자동 재실행 금지)하도록 했고, 별도 `loop_state.json`(`idle`/`running`/`paused`/`awaiting_input`/`stopped`) 저장·복구 API(`updated_at` 검증 포함)를 추가했습니다(`recover_unlocked()`는 파일이 없을 때 새로 생성하지 않으며 기존 `running` 상태만 `active_run_id`를 보존한 채 `stopped`로 전환).
- **실행·근거 연동 (`caelab/jobs.py`, `caelab/native/evidence.py`)**: `JobManager._run_native()`가 결과 직렬화 전에 `classify_numerical_state()`를 호출해 5상태와 `numerical_audit`을 저장하고, `cancel_native()`가 즉시 `cancel_requested`로 전환한 뒤 작업자 스레드가 이를 `queued`/`preparing`/`running`으로 덮어쓰거나 `completed`로 전이하지 못하게(`_NativeCancelled` 전환) `_native_lock` 아래에서 가드했습니다. `capture_run_evidence()`/`format_native_evidence()`는 기존 문구를 유지하면서 5상태 요약과 비유한수 기록을 함께 남기며, 리더 미지원(`reader is None`) 또는 파일 해시 불일치 시에도 원본 실행의 비유한수 감사와 경고 문구를 보존합니다.
- **검증 범위 구분**: 신규 단위·통합 테스트(`tests/test_wp2a_five_state_and_nonfinite.py`) 118건 및 관련 회귀 묶음(`test_calculix_converter`, `test_native_jobs`, `test_native_results`, `test_native_evidence`, `test_result_delivery`, `test_postprocessing_readers`, `test_model_execution`) **537 passed, 13 skipped**와 독립 QA(`cae-verifier` 3라운드 `VERDICT: PASS`)로 **단위·모의 어댑터·FRD/DAT 파서 수준**만 검증했습니다(실제 솔버·실제 LLM·Windows 실화면 검증은 미포함). 비-FRD 어댑터(`radioss`, `lsdyna`, `code_aster`)의 원시 비유한수 `NonfiniteAudit` 연동은 후속 범위로 남아 있습니다.
- **남은 2단계 작업**: `WP-2B`(단일 제어자 메일박스·Owner 무의존 긴급정지·크래시 인계), `WP-2C`(Headless CLI/JSON·GUI/Headless 재생 동등성), `WP-2D`(실행 계약·채팅 개입·스냅샷 롤백), `WP-2E`(멀티 AI 자격 증명 `keyring`·`provider_id` 누락 수정·전송 동의 UX·출력 3분리).

## Stage 1 단일 호환 버전 핀 통합 및 `#141` 아티팩트 검수 활성화 — 2026-12-29

- **단일 버전 핀 (`compatibility-pins.json`, `scripts/read_compatibility_pins.py`)**: `windows-release-package.yml`과 `product-tests.yml`(`calculix`, `prep-mesher-e2e`)에 흩어져 있던 구버전 하드코딩 핀(`cab52b4`, `bdc1bcb`, `c801917`)을 제거하고, `resolve-pins` 잡이 `compatibility-pins.json`(`caelab-prep@48d99d5`, `caelab-mesher@c80320a`, `gmsh@4.15.2`) 하나만 읽도록 통합했습니다. 계약 테스트 `tests/test_compatibility_pins.py`를 추가했습니다.
- **번들 수집 보강 (`scripts/workbench_bundle.spec`)**: `caelab_prep` 포함 빌드 시 `caelab_mesher` 서브모듈·`pyz+py`·메타데이터를 안전하게 함께 수집하도록 추가했습니다.
- **`#141` Actions 아티팩트 업로드 활성화 (`windows-release-package.yml`)**: `pull_request`와 `workflow_dispatch`에서 검수용 Actions 아티팩트(`CAELab_v1.0_Portable.zip`, `CAELab_v1.0_Setup.exe`, `GMSH_SOURCE_OFFER.txt` 등)를 업로드하도록 열었습니다. 공개 GitHub Release 게시와 `#141` 종료는 실제 CI 아티팩트 다운로드 및 깨끗한 Windows 설치·실화면·제거 육안 검수가 끝날 때까지 보류합니다.
- **Gmsh 대응 소스 접근 확인 (`THIRD_PARTY.md`)**: `https://gmsh.info/src/gmsh-4.15.2-source.tgz`의 `HEAD HTTP 200`(`18,496,049` bytes) 직접 내려받기 가능 여부를 확인해 기록했습니다.
- **`caelab-mesher` 핀 갱신 (`ffae5d0`)**: `caelab-mesher#27`(`gmsh>=4.13,<5` 상한 추가)과 `#26`(README Gmsh GPLv3 결합 의무·`Hex-Core` 실험 기능 표기) 병합분을 `compatibility-pins.json`에 반영했습니다. *(참고: `caelab-prep/pyproject.toml`은 아직 `c80320a` 고정)*

## 솔버별 실행·결과 처리 분리와 반력 3성분 요약 (`WB-10 #128`) — 2026-12-21

- **실행·결과·근거** — 입력 사본과 결과 파일, 뷰어 형식, 단위·반력 성분을 솔버 어댑터에서 조회합니다. [새 솔버 추가 체크리스트와 점검표](ARCHITECTURE.md#새-솔버-추가-체크리스트)에 공통 경로와 전용 처리를 구분했습니다.
- **반력 합** — `reaction_totals`의 기존 키를 유지하고 값이 있는 성분만 `반력 합 Fx 0.0 N, Fy 1,000.0 N, Fz -2.5 N`처럼 표시합니다. 사용자 정의 솔버의 실행·재열기·근거 전달은 Python 모의 실행으로 확인했습니다. Studio의 네이티브 MDO는 계속 CalculiX 전용입니다.

## WB-11 정확도 검증 묶음 (#129) — 2026-12-21 로컬 검증

- `tests/test_wb11_accuracy_benchmarks.py`에서 입력 덱을 생성하고 WSL CalculiX 2.21로 원공 평판·두꺼운 원통·외팔보·단순지지 평판·기둥 좌굴을, Windows OpenCourant 20261011로 탄성봉 충돌을 계산했다. 여섯 문제 모두 [해석해와 허용 오차](docs/verification/accuracy_benchmarks.md)를 충족했다.
- 원공 응력집중계수는 메시 세분화에 따라 2.77177 → 2.92285 → 2.97907로 수렴했다. 충돌 중 운동에너지와 내부에너지 합의 최대 상대 편차는 0.258814%였다. 벽 충격량과 봉의 운동량 변화는 원본 T01에서 각각 읽어 대조했다.
- 기존 제품 CI의 두 실제 솔버 작업에 검사를 추가했다. 이 기록은 로컬 네이티브 계산과 결과 판독에 한정한다. 원격 CI 및 GUI 검증은 포함하지 않는다.

## Windows 번들 제3자 라이선스·Gmsh 소스 제공 보강 (`#141`) — 2026-12-21

- **Gmsh 서면 소스 제공 파일 추가 (`scripts/windows_bundle_licenses.py`, `THIRD_PARTY.md`)**: `_internal/licenses/Gmsh/SOURCE_OFFER.txt`를 스테이징·검증하도록 추가하고, Apache-2.0 코드와 GPL-2.0-or-later Gmsh `4.15.2`의 결합 배포물을 Gmsh 결합 부분에 대해 GPL-3.0 조건으로 제공하는 점과 3년 서면 제공 조항·원본 아카이브 URL/SHA-256을 `_internal/THIRD_PARTY.md` 및 저장소 루트 `THIRD_PARTY.md`에 명시했습니다.
- **Qt Virtual Keyboard 훅 필터 강화 (`scripts/pyi_hooks/hook-PySide6.QtGui.py`)**: `qtvirtualkeyboardplugin.dll`뿐 아니라 `binaries`/`datas`의 모든 `*virtualkeyboard*` 항목을 수집 단계에서 제외합니다.
- **릴리스 워크플로 검증 (`windows-release-package.yml`)**: `caelab-prep` 핀(`cab52b4408f9ff574d208423759b9b7068d5ddf9`)은 이미 `LICENSE`·`NOTICE`를 포함하고 있음을 확인해 유지했고, `CAELab_v1.0_Portable.zip` 내 필수 고지·`SOURCE_OFFER.txt`·Virtual Keyboard 배제 검증 및 `GMSH_SOURCE_OFFER.txt` 요약 기록 단계를 추가했습니다. 공개 바이너리 업로드는 실제 Windows CI 추출물 검수 전까지 계속 비활성화(`if: false`)합니다.

## Phase UI-1/UI-2 엔지니어링 크롬 및 8모드 허브 리본 고도화 (`#154`) — 2026-12-16

- **공용 2px 엔지니어링 Qt 크롬 (`apps/workbench_qt/theme.py`, `icons.py`)**: `caelab-prep`과 정합된 다크 기본(`#141920`/`#1d242e`/`#151b23` 입력창) + 라이트 전환 팔레트, `12px` 기본 폰트, `2px` 모서리(`0px` 플러시 뷰/탭 팬), `22–26px` 콤팩트 컨트롤, `1px` 포커스 테두리, SVG 캐시 체크박스·드롭다운·독 타이틀 아이콘, 24단위 테마 반응형 스트로크 아이콘(`new`, `open`, `save`, `connect`, `refresh`, `mdo`, `diagnostics`, `units`, `import`, `viewer`, `settings`, `theme`, `history` 등) 적용.
- **8모드 허브 명령 리본 (`apps/workbench_qt/project_window.py`)**: 상단 빠른 실행 스트립(`새 프로젝트`·`열기`·`저장`·`새로고침`) + `QTabBar#workbenchRibbonTabs` 8모드(`프로젝트 | 전처리·CAD 연결 | 해석 실행·모니터 | 결과·후처리 | 재료 연구실 | MDO 스튜디오 | 전문가 자문 | 시스템 진단`) + 우측 테마 전환/`작업 기록` 토글과 1행 `QToolBar#workbenchContextBar`(`<= 62px` 헤더, `960px` 폭 반응형) 구성. `재료 연구실 열기`·`MDO 스튜디오 열기`·`보조 결과 뷰어 열기`·`외부 프로그램 경로 설정`·`시스템/번들 진단 실행`(`SystemDiagnosticsDialog` + `bundle_diagnostics`)을 상단 명령 바에 직접 배치.
- **인스펙터·툴박스·경로 표시 정돈 (`project_window.py`, `cad_connection_editor.py`, `main_window.py`)**: `_ToolboxItemDelegate` `40px` 콤팩트 행(`16×16` 아이콘), `선택 설정` 카드 여백 축소(`6px`/`4px`) 및 `[파일 경로] [단위 chip] [변경…]` 인라인 배치·중복 `[변경…]` 정리·테두리형 `연결` 버튼, `CadConnectionEditor` 경로 시작 위치 고정(`setCursorPosition(0)`)·전체 경로 툴팁·파일명 요약 표기 적용.
- **회귀 검사**: `tests/test_workbench_ribbon_and_chrome_ui.py` 및 UI 회귀 묶음(`tests/test_workbench_stage67_ui.py` 등) 오프스크린 실행으로 다크/라이트 WCAG AA 대비, 8모드 리본 아이콘/동작, `960×700` 가로 오버플로 없음 확인.

## Stage 6/7 Prep–Mesher 연동 및 번들 진단 개선 — 2026-12-16

- **`prep_entry.py`에 `caelab_mesher` 워커 모듈 7종 등록** (`gmsh_worker`, `hybrid_hex_core_worker`, `msh_worker`, `field_hex_worker`, `joint_tet_worker`, `pyramid_free_worker`, `netgen_hybrid_worker`). 진단에 `caelab_mesher` 가져오기 확인을 추가했습니다.
- **`connections.py` `caelab_prep` 설명에 `caelab-mesher` 범용 CAD 메싱 연동 반영**.
- **`bundle_diagnostics.py` 느린 PC 처리 개선** (`WB-14 #132`): `--timeout` / `CAELAB_DIAGNOSTICS_TIMEOUT` (기본 120초 하드 행 가드, 외부 타임아웃 180초)과 `--soft-timeout` / `CAELAB_DIAGNOSTICS_SOFT_TIMEOUT` (기본 10초 소프트 경고)로 분리. 소프트 초과 시 기능 통과이면 `status=passed`, `slow_warning=true`를 기록하고 종료 코드 0을 반환합니다.
- **WB-12 E2E CI 추가** (`prep-mesher-e2e` 작업): `calculix-ccx` + `caelab-mesher` (커밋 `c801917a`) + `caelab-prep` (커밋 `bdc1bcbf`)를 설치하고 `tests/test_prep_mesher_workbench_e2e.py` (3부품 정합 STEP → `caelab-prep` + `caelab-mesher` → `write_calculix_mesh_include` → CalculiX → `ΣF=0`)를 `CAELAB_REQUIRE_WB12_E2E=1`로 실행합니다.
- **Windows 테스트 호환 수정** (`WB-07 #125`, `WB-15 #133`): Linux 전용 인스톨러 테스트에 `skipif(win32)`, `test_preprocessor_routing.py`에 `encoding="utf-8"`, `test_multipart_assembly_usecases.py` 모듈 독스트링 정확도 개선.
- **Workbench 프로젝트·연결 GUI/UX 고도화** (`#152`, `tests/test_workbench_stage67_ui.py`): 960px 좁은 창 우측 인스펙터 가로 클리핑 해소, `CAELab Prep · caelab-mesher` 및 `PrePoMax`(`WB-09`) 역할 구분 명확화, `ExternalProgramsDialog`/`CadConnectionEditor` 상태 배지·대비 보강.

## 4저장소 역할 정리 및 문서 동기화 — 2026-12-14

- **통합 방향 반영**: 전처리기·공용 CAE 코어·메시 채택 계층은 `caelab-prep`, 독립 CAD 메셔 엔진(`CLEAN` 모듈)은 `caelab-mesher`(Stage 2 추출 PR #2 드래프트 진행 중), 프로젝트·실행·결과·배포 허브는 `caelab-workbench`, 원제품 동등성 비교·평가 자료는 `REA-BeidPrep`으로 소유 범위를 정리했습니다. `Stage 3~7`(소비 전환·메셔 통합·코어 병합·Windows 배포 묶음 포함)은 후속 단계로 열어 둡니다.

<a id="native-windows-check"></a>

## Windows에서 설계를 계산하고 같은 실행을 다시 열기 — 2026-12-13

### 프로그램 연결과 조립체 검산

Windows에서 [PrePoMax 경로를 명시](docs/tutorials/cad-file-handoff.md)하고 별도 CalculiX 경로와 PATH 등록을 제거한 프로세스에서 동봉된 CalculiX 2.22를 확인했다. 아래 세 실험의 메시가 다르므로 각각의 입력과 결과를 짝지어 비교했다.

| 실험 | 실제로 확인한 범위 |
|---|---|
| Prep 조립체 설계 탐색 | 13,146절점. 기준 해석, 설계점 6개, 예측 후보 확인, 적용 후 재해석의 실행 기록 9개 모두 같은 동봉 솔버를 사용했다. 개스킷 탄성계수 3,998.94 MPa에서 하중부 평균 Z 변위는 예측 −0.00269425 mm, 확인 −0.00269316 mm였다. 원본을 보존하고 적용한 뒤 다시 계산한 값이 확인값과 일치했다. |
| FreeCAD → PrePoMax → CalculiX → 후처리 | FreeCAD 26.3에서 7개 솔리드를 FCStd로 저장해 다시 연 뒤 STEP을 내보냈다. PrePoMax 3.0.0에서 형상을 다시 열고, 같은 STEP을 Prep·Gmsh로 메시한 INP를 가져왔다. 첫 가져오기에서 모델 수준의 지지 구속이 사라져 해당 덱은 계산하지 않았다. 두 정적 단계에 동일한 지지를 명시한 사본으로 PMX를 저장하고 다시 내보냈다. 저장 전후 INP 해시가 같았다. 13,135절점·57,114개 C3D4에서 기준 및 재출력 덱의 두 단계 모두 최대 힘 평형 잔차 6.784×10⁻⁶ N, 원점 기준 모멘트 평형 잔차 9.912×10⁻⁵ N·mm였다. 허용차는 각각 0.001 N과 0.05 N이다. |
| 별도 폴더에서 설계 비교 | 기존 Linux 실험의 13,155절점 입력 두 벌과 상대 INCLUDE를 새 프로젝트에 연결했다. 빈 실행 폴더와 함께 한글·공백 경로로 옮겨 Windows에서 두 설계를 새로 계산했다. 2단계 하중부 23개 절점 평균 Z 변위는 기준 −0.003631745 mm, 적용 −0.002701112 mm였다. 기존 Linux 결과와 10⁻⁸ mm 이내에서 일치했다. 원래 실행 이력은 이식하지 않았다. |

두 번째 실험에서 같은 실행의 FRD를 PrePoMax로, PVD를 Ubuntu의 ParaView 5.13과 Windows의 ParaView 5.13.3으로 읽었다. 두 단계의 평균 Z 변위는 −0.00181123, −0.00362246 mm였다. CAD와 PrePoMax는 명령행·스크립트, ParaView는 각각 Xvfb와 pvpython 오프스크린 렌더링으로 검증했다. 세 실험은 공유 절점으로 연결한 선형 정적 모델이다. 마찰 접촉과 볼트 예압은 포함하지 않는다.

프로젝트의 연결 상자와 세부 정보는 각 프로그램이 실제로 여는 파일을 표시한다. ParaView에는 해당 실행의 PVD 또는 VTU, PrePoMax에는 FRD가 연결된다. 변환 취소나 시간 초과 뒤 남은 FRD는 기존 크기·수정 시각으로 확인할 수 있지만 SHA-256 검증이 없다는 경고가 유지된다. 연결 파일이 바뀌면 프로젝트 편집 없이도 표시와 경고 수가 갱신된다.

PrePoMax 재출력 사례와 별도 폴더의 기준·적용 두 사례에서 Workbench가 만든 실행 인자를 독립 전문가 창에 전달했다. Qt offscreen의 실제 첨부 대화상자에서 프레임 2를 고르고 각각 새 프로세스에서 열었다. 세 대화 모두 실행 ID·단위·프레임과 첨부 무결성이 유지됐다. Windows 대면 조작 인수는 남아 있다.

### 문헌 질문과 실제 실행을 대상으로 한 로컬 AI 확인

추가 검색도 원 질문의 솔버·판본 범위 안에서 수행한다. 비교 질문에서는 각 솔버에 해당하는 판본을 유지한다. [v2 문헌 판정](docs/tutorials/workbench_quickstart.md#local-literature)은 원문에서 유일하게 찾을 수 있는 인용 구간을 확인한다. 판정 요청과 답변 요청은 별도이며 총 4회·공급자 60초 한도를 공유한다.

통합 코드 `5849031`에서 로컬 Qwen2.5 1.5B Q4_K_M으로 다음을 확인했다.

- 포아송 방정식 질문은 판정과 답변에 총 20.4초가 걸렸다. 발췌문에서 계수를 포함한 수식 전체가 판정 근거로 남았고 답변의 식이 일치했다. 답변이 덧붙인 설명은 별도로 검증되지 않았다.
- 굽힘 예제는 8.8초에 두 요청을 마쳤다. 문헌 판정 형식이 유효하지 않아 근거 불충분으로 남았다. 끝단 변위 0.072 mm는 맞았지만 변위식을 잘못 옮기고 다른 하중 조건의 변위 0.012 mm를 응력으로 잘못 해석했다. 두 질문 모두 답변에서 검증한 출처 ID는 0개다.
- 적용 설계의 실제 2단계 첨부를 복사한 별도 대화에서는 좌우 지지 반력을 물었다. 수치가 DAT 요약에 있었지만 모델이 지원되지 않는 응력 자료를 요청했고 반력을 답하지 못했다. 원본 대화는 유지했다. 모델이 답변을 끝냈다는 기록만으로 공학적 검토를 통과시키지 않는다.

이후 전문가의 절점 조회는 첨부한 FRD·VTU의 해시, 선택 프레임의 좌표와 실행에 저장된 요약을 대조한다. CalculiX 집합별 절점력 합계는 별도 DAT의 마지막 출력에서 읽는다. 첨부·실행·원자료를 대조하고 역할이 허용하는 범위에서 제공한다. 현재 DAT 읽기 한도는 32 MiB, 표시 한도는 16개 집합이다. 선택한 변위 프레임과 DAT의 마지막 출력 시점이 같다고 가정하지 않는다.

**도구·근거 추적**은 수집한 문헌과 답변 요청에 실제로 포함한 구간을 구분한다. DAT 원값을 보낸 경우 질문·답변과 함께 실행 ID, DAT 단계와 증분, 단위, 축별 합계, 요청 회차와 파일 해시를 대조할 수 있다. 별도 폴더의 적용 설계에서 왼쪽 508.9764 N과 오른쪽 491.0236 N을 더하면 전체 지지 집합 1,000 N과 일치했다. 기존 대화의 사본으로 로컬 Qwen에 두 차례 이 표를 보냈지만 모델은 FRD에서 지원하지 않는 힘 합계를 요청했고 답을 내지 못했다. 전송 확인만으로 수치 인용이나 독립 검토가 완료되지는 않는다.

보존한 DAT와 전달 기록이 일치하면 집합명과 값의 원문 행을 표시한다. 세 집합과 전역축을 고른 뒤 **합계 비교**를 누르면 원문을 다시 확인하고 출력된 십진수로 (A+B)−C를 계산한다. 자료를 잃거나 내용이 바뀌면 당시 전달값만 읽을 수 있다. 계산은 대화와 답변을 바꾸거나 AI를 호출하지 않는다.

위 실행 `f929f58d16d843dda3e4b2f10380b3a4`의 질문을 다시 열어 LEFT(1704행), RIGHT(1708행), SUPPORT(1700행)를 선택했다. DAT 2단계 1증분의 X, Y, Z 차이는 각각 −1.737286×10⁻¹² N, 2.456363×10⁻¹¹ N, 0 N이었다. 같은 절점이 여러 집합에 속할 수 있고, [CalculiX의 RF](https://www.dhondt.de/ccx_2.22.pdf#page=562)에는 하중 기여도 포함될 수 있다. 세 값의 차이로 반력이나 평형을 판정하지 않는다.

새 CalculiX 결과 질문에서는 명시한 단일 절점의 전역 DISP 한 성분이 최종 답변 요청에 온전히 전달되면 원문과 절점·축·프레임·단위, 조회 기록과 수치 결과 JSON을 대조할 수 있다. 과거 기록에 인용을 소급하지 않는다. 원래 실행의 영수증과 필요한 입력 목록을 대화 자산으로 보존한다. 원본 경로가 포함될 수 있어 이 자료는 로컬 검증용이다. 대화 사본은 실행 폴더 없이도 보존한 근거를 검증할 수 있다. 누락과 손상은 구별한다.

같은 조립체의 2단계에서 절점 65의 Z 변위를 질문했다. 로컬 Qwen은 처음에 호출용 JSON만 답변했다. 지원하는 도구의 인수를 안내한 뒤 같은 한국어 질문에서 한 번 조회하고 −0.00313352 mm를 영어로 답했다. 보존된 표시문과 FRD 원문이 일치했다. 답변에 지정된 형식의 수치 ID는 없었다. 질문 표현을 바꾼 별도 요청은 60초에 시간 초과됐다. 도구 사용이나 답변의 정확성을 보장하지 않는다. 해당 조회 권한이 있던 회차에서 원본 실행과 첨부가 모두 남아 있으면 **변위 확인**으로 직접 대조할 수 있다. 이 확인으로 AI 전달 기록이나 검토 판정은 바뀌지 않는다.

질문을 다시 열 때 마지막으로 보던 첫 줄과 화면 안의 높이를 복원한다. 답변 문단 사이의 여백을 클릭한 것처럼 읽으면 Qt가 다른 문단의 끝을 가리킬 수 있었다. 열자마자 스크롤하거나 닫는 경우를 포함해 첫 표시 줄·화면 위치와 끝 따라가기를 구분해 검사한다.

### 이론·문헌 답변을 별도 요청으로 검토하기

[전문가 창에서 원답변을 선택](docs/tutorials/workbench_quickstart.md#과거-답변을-당시-문헌과-대조하기)해 당시 전달된 문헌과 대조할 수 있다. 검토는 한 번의 명시적 요청이다. 문헌은 당시 색인의 원본·표시 구간·판본·고지를 대조한다. 출처가 승인되고 재배포가 허용된 경우에만 원본을 보관한다. 일부만 보낸 문헌의 인용 위치는 그 구간 안에서 확인한다. 원본이 없는 자료에 의존하는 주장은 미확인이다.

원답변을 보존한 채 주장과 모델링 8개 항목, 근거 부족 사유와 이견을 저장한다. 원답변에서 직접 인용한 자료의 원문을 확인할 수 없으면 검토자가 다른 출처를 제시해도 해당 주장은 미확인으로 둔다. 추적 창에서의 원문 대조와 이견 판단 저장은 별도 스레드로 처리하며, 사용자가 다른 회차로 이동하면 이전 판독 결과를 버린다. 이견에 답한 새 질문에서 재검토할 항목을 직접 고른다. 사용자가 남긴 판단과 근거는 순서대로 쌓이며 새 답변만으로 과거 이견을 닫지 않는다. Qt offscreen과 모의 공급자로 요청·이견 응답·재검토·해결·재열기를 확인했다.

실제 로컬 Qwen2.5 1.5B Q4_K_M이 포아송 방정식에 답한 뒤 같은 모델에 검토를 한 번 요청했다. 검토 응답은 형식 오류로 거부됐고 원답변이 보존됐다. 같은 입력의 별도 재현에서 모델은 원답변 515자를 그대로 돌려줬다. 실험용 JSON Schema를 추가한 비교에서도 답변 구간이 겹치고 인용 좌표가 뒤집혔다. 이 결과는 별도 공급자 요청과 오류 처리만 확인한다. 실제 모델의 유효한 독립 검토, 구독 공급자와 수치 인용은 남아 있다.

### 공개 시험 자료로 재료 동정과 보류 시험 비교

[Commins와 Siviour의 공개 데이터](https://doi.org/10.6084/m9.figshare.23635998.v1)와 [논문 그림 19](https://doi.org/10.1098/rspa.2022.0830)를 사용했다. 그림 6b와 19b의 첫 702쌍이 같아 한 번만 사용했다. 저자가 작성한 20 °C 기준 3점 굽힘 마스터 곡선에서 0.001~1,000초의 166점을 골랐다. 로그 값을 t = 10ˣ 초, E = 10^(y−6) MPa로 변환했다. E₀ 탐색 범위를 100~5,000 MPa로 바꾸고 Prony 2항을 SLSQP로 동정했다. 기준 온도에서만 계산해 WLF 온도 의존성은 확인하지 않았다.

| 선택 후 비교한 곡선 | 표본 수 | 비가중 RMSE (MPa) | 최대 절대 오차 (MPa) |
|---|---:|---:|---:|
| 동정에 사용한 마스터 곡선 | 166 | 51.47 | 121.35 |
| 보류한 압축 시험 1 | 99 | 72.67 | 77.03 |
| 보류한 압축 시험 2 | 95 | 74.37 | 78.02 |
| 보류한 압축 시험 3 | 94 | 74.33 | 77.94 |

동정 손실 0.002709는 오차를 1,000 MPa로 나누고 로그 시간 간격으로 가중한 평균제곱값이다. 가중 RMS는 52.05 MPa다. E₀는 1,382.41 MPa, 첫 항의 비율은 상한 0.475에 도달했다. 두 항의 합이 0.95 이하라 장시간 탄성계수는 순간값의 최소 5%다. 관측 곡선 양 끝값의 비는 1.67%여서 두 끝값을 함께 맞출 수 없다. 선택된 모델은 장시간 탄성계수를 90.38 MPa로 과대예측한다. 최적화는 수렴했지만 압축 시험은 하중 방식과 변형률도 다르고 사전 허용 기준이 없어 적합성은 미판정이다.

계수 선택 뒤 캐시를 쓰지 않고 세 보류 시험을 평가했다. Windows에서 별도 프로세스로 다시 열어 원자료에서 오차를 재계산했다. Linux에서 독립적으로 재계산한 연구 파일과 동반 데이터 폴더를 한글·공백 경로에 풀고 Windows 재료 연구창의 **평가 이력 · 잔차 요약**에서 평가 99건과 최종 네 곡선을 확인했다. 창 검사는 Qt offscreen에서 수행했다.

### 탄성 물성을 동정해 열린 Prep 문서에 적용하고 다시 계산하기

프로젝트의 빈 재료 연구 상자와 독립 창의 **새 연구**에서 등록 모델을 선택할 수 있다. 이미 저장한 연구는 동일한 연구와 평가를 다시 연다. 단축 시험의 축응력과 횡방향 변형률은 별도의 척도와 그래프를 사용한다. CSV 가져오기에서 응력 단위를 바꿔도 척도의 물리적 크기는 유지한다. 기존 연구에 저장된 척도는 바꾸지 않는다.

합성 단축 시험으로 등방 선형 탄성 모델 `A-ELA-ISO-1`의 영률을 동정했다. 학습 12점과 겹치지 않는 보류 9점, 고정 포아송비 0과 밀도 10⁻⁶ Mg/mm³를 사용했다. SLSQP가 선택한 후보를 새로 평가한 `eval-49065a8de4984ba9`의 영률은 1,999.999994 MPa였다. 적합·보류·식별성 검사는 통과했다. 검증 시험과 물성의 실사용 적합성은 판정하지 않았다.

Windows에서 별도 프로세스로 실행한 Prep `cab52b4`의 두 부품 중 `/MAT/LAW1/2` 한 장만 바꿨다. Starter는 25행의 영률만 달라졌고 Engine은 기존 파일을 그대로 동봉했다. OpenCourant의 600요소 모델은 길이 6 mm, 단면적 1 mm²인 두 부품을 비정합 접합면에서 연결하고 끝에 −0.012 mm를 부여했다. 마지막 VTU에서 접합면 양쪽의 X 변위 평균을 비교했고, 내부에너지는 Engine 출력 파일 `model_0001.out`의 마지막 기록에서 읽었다. 적용 사례의 마지막 VTU는 0.012502초, Engine 출력은 0.01249초다.

| 입력의 영률 (왼쪽 / 오른쪽, MPa) | 접합면 변위 (mm) | 내부에너지 (N·mm) |
|---|---:|---:|
| 기준 1,000 / 1,000 | −0.006001 | 0.006003 |
| 연구 결과 적용 1,000 / 2,000 | −0.008001 | 0.008005 |
| 직접 작성한 대조군 1,000 / 2,000 | −0.008001 | 0.008005 |

적용 실행 `571f202e118b43f2b5bf8ac280e5cf96`의 직렬 탄성 이론값은 −0.008 mm와 0.008 N·mm다. 두 Qt 창을 offscreen으로 연결한 별도 검사에서는 최초 적용 응답을 유실시킨 뒤 원 요청의 영수증을 회수했다. 실제 문서 변경은 1회였고 두 출력 파일의 SHA-256이 위 계산 입력과 일치했다. 이 검사에서는 Prep의 3D 뷰포트를 끄고 솔버를 다시 실행하지 않았다.

원래 세션에서 한 번 실행 취소하자 기준 Starter 전체가 복원됐다. 한 번 다시 실행한 뒤 프로젝트를 저장하고 새 프로세스에서 열어 문서 개정 3과 변경된 영률을 확인했다. 새 세션의 실행 취소·다시 실행 이력은 비어 있었다. 다시 내보낸 Starter와 별도 동봉한 Engine은 각각 위 OpenCourant 실행 입력과 바이트 단위로 일치했다.

연결이 끊기면 연구에 카드와 요청별 미확인 기록을 남긴다. 같은 세션·문서·세대에서 개정이 증가했을 때만 원래 요청으로 영수증을 확인한다. 응답 캐시가 사라지거나 원 연결을 잃으면 미확인 상태가 남는다. 되돌리기 이후의 현재 값은 과거 영수증으로 판정하지 않는다. 읽기 전용 연구는 저장된 이력만 표시하며 전처리 세션에 접근하지 않는다.

### 보강판을 모핑하고 같은 하중으로 다시 계산하기

Prep `cab52b4`의 보강판 예제 사본에 단위계(Mg·mm·s), 셸 속성의 필드 폭, 하중과 Engine을 준비했다. 7부품·1,075절점·1,008셸이다. 최초 Starter의 경고 1084는 LAW1 셸의 두께 적분점 5개 요청을 전역 적분으로 바꿨다. 두 비교 입력에 실제 사용된 `N=0`을 명시하자 경고가 사라졌다. 기준판의 애니메이션과 VTU 13개씩은 최초 계산과 바이트 단위로 일치했다.

Prep의 Qt 창에서 절점 538을 중심으로 3링, Z 방향 0.25 mm를 지정했다. 미리보기 취소, 적용, 내보내기 차단, 실행 취소로 기준 입력 복원, 다시 실행을 확인했다. 고정 절점 31개와 하중점 1개를 두 집합에 다시 연결했다. 저장 후 별도 프로세스에서 개정 7을 열고 내보낸 Starter는 절점 20개의 Z 좌표만 달랐다. 검사는 3D 뷰포트를 끈 offscreen 환경에서 수행했다.

동일한 Engine으로 기준판과 모핑판을 각각 Workbench에서 OpenCourant로 계산했다. 절점 538의 전역 Z 하중을 10 ms까지 0에서 −10 N으로 증가시킨 뒤 30 ms까지 유지했다. 아래 변위는 각 형상의 초기 위치를 기준으로 T01을 공통 시각에 선형 보간한 값이다.

| 형상과 직접 실행 ID | 5 ms의 Z 변위 (mm) | 20 ms의 Z 변위 (mm) |
|---|---:|---:|
| 기준판 `a9a1781232bb406cae3d4079d6cdfcfe` | −0.00622562 | −0.01265300 |
| 모핑판 `576e5ab4149b46f58d41153acb3972c5` | −0.00622473 | −0.01265733 |

검산용 사본에만 `/TH/NODE`로 절점 1·507·538의 변위 이력을 추가했다. 각 형상에서 직접 내보낸 입력으로 계산한 애니메이션·VTU와 3,000시점의 전역 이력은 검산용 결과와 일치했다. 하중점의 힘과 변위 증분으로 적분한 일과 솔버가 기록한 외부 일의 최대 차이는 최대 외부 일의 0.000043% 미만이었다. 변환기 출력에서 변위를 빼서 복원한 VTU 기준 좌표는 Starter와 최대 약 0.000503 mm 차이가 났다. 형상 변경은 Starter로 판별했다. 시점에 따라 변위 차이의 부호가 바뀌므로 정적 강성이나 설계 우열을 판정하지 않았다.

비교 묶음의 두 PVD를 Windows ParaView 5.13.3에서 다시 열었다. 두 형상 각각 13프레임의 절점·요소 수와 절점 1·507·538의 Z 변위를 기록과 대조했다.

5부품 충돌 조립체의 `/INTER/TYPE2/503`은 고정 Prep의 모핑 미리보기에서 지원하지 않는 참조로 거부됐다. 이 연결을 제거하지 않았다. 보강판 검사는 이 조립체의 모핑이나 나머지 메시 편집 연산을 검증하지 않는다.

### Windows 설치와 복구

한글이 없는 Windows 코드 페이지에서 시작 메뉴 바로가기를 읽을 때 대상 경로가 물음표로 변할 수 있다. 설치 확인은 Windows Shell의 유니코드 경로를 읽고, 설치본과 제거 프로그램의 실제 대상·작업 폴더·실행 인자를 각각 대조한다. 설치 경로나 인자 원문을 로그에 남기지 않고 실패한 항목과 이유를 기록한다.

릴리스 요약에서 빌드 PC의 경로를 제거하고 로컬 설치 경로가 남는 패키지 메타데이터를 제외한다. 설치·제거 단계에서 Workbench와 Prep 실행 여부를 모두 확인한다. GitHub 호스팅 Windows 전용 검사에 설치 거부, 업데이트 실패 후 재실행, 복구, 제거·재설치와 프로젝트·설정 보존을 추가했다. A는 같은 버전 B에 시험 표식을 넣은 것이므로 과거 출시판에서의 이행은 별도 검증이 필요하다. 로컬에서는 Inno 컴파일과 임시 INI를 통한 별도 프로세스 재열기를 확인했다. 사용자 PC에 설치하지 않았다. [#141](https://github.com/pikachu444/caelab-workbench/issues/141)의 공개 업로드 보류를 유지한다.

## 설계 변경부터 결과 검토까지 — 2026-12-13 PR #144 검증 이력

원격 `main`의 `04ab9be`에서 시작했다. 아래 표는 로컬 검증 범위다. Windows 실화면 인수와 설치본 공개는 남아 있다.

PR #144의 첫 Windows CI에서 시스템 tar가 한글 설치 경로를 잃는 문제가 재현됐다.
Windows 호스트는 Python의 `tarfile`과 `data` 필터로 압축을 풀며 필터가 없으면 중단한다.
Linux 벤더 패키지 처리와 Windows 자동 설치 미지원 범위는 그대로다.
Python 3.12에서 입력 변경 감지 배치의 종료 통지가 10초를 넘긴 사례도 있어
이 검사의 대기에 기존 CI 배율을 적용했다. 실패 상태와 프로세스 미실행, 원본 변경 검사는 유지한다.
문헌 판정과 답변의 HTTP 대기 시간은 전송 직전 남은 시간과 60초 중 작은 값으로 정한다.
Windows Python 3.11에서 재현한 부동소수점 오차와 잔여 시간이 0.2초보다 짧은 경우를 함께 검사한다.

### 통합 후보 `a45c5fb` 검증

| 환경 | 확인한 결과 |
|---|---|
| Windows, Python 3.13.5, Qt offscreen | 전체 4,366건 중 4,328건 통과, 실패·오류 0건, 38건 건너뜀. UC1 6부품 체결, UC2 5부품 충돌 3가지 출력 간격, UC3 재료 동정, UC4 4변수 최적화가 모두 실행됐다. 건너뛴 항목에는 Windows용 CalculiX, 별도 Linux OpenRadioss, FEniCSx·Code_Aster·Salome, 심볼릭 링크 권한 등이 필요하다. |
| Ubuntu 24.04, Python 3.12, WSL | Windows에서 건너뛴 검사 중 같은 19건을 실행해 모두 통과했다. 7부품 조립체, CalculiX 최적화·변환·실행·결과 전달, POSIX 실행과 심볼릭 링크가 포함된다. 별도로 Xvfb에서 첫 질문과 판정을 모의 공급자로 확인한 5건이 통과했다. |
| Windows 통합 배포 후보 | Portable ZIP과 Inno Setup 7.1.1로 만든 설치 파일을 따로 풀었다. 각각 8,823개 파일의 해시와 고지를 대조했고 두 실행 파일에 포함된 코드 각 116개를 원본과 비교했다. 두 추출본 모두 Prep 작업자·등록 정보·Workbench Qt 및 VTK 진단을 통과했다. VTK에는 테스트용 Mesa를 사용했다. 실제 설치·업데이트·복구, Prep 단독판, 배포 페이지에서 대응 소스를 제공하는 절차는 미확인이다. |

두 환경에서 모두 남은 19건은 별도 OpenRadioss 설치가 필요한 15건과 FEniCSx, Code_Aster, Salome, OpenCourant 비틀림 예제 각 1건이다. Windows의 38건 건너뜀은 원래대로 집계했다.

[OpenCourant 검사](tests/test_radioss_runs.py)는 Windows에서 실행·GUI·판독 관련 54건을 별도로 확인했고 최종 전체 회귀에도 포함했다. 전문가 창을 수정하기 전 Ubuntu에서 CI에 고정된 Linux용 20261011 배포본의 해시를 확인한 뒤 `-k actual_radioss` 5건이 통과했다. 이 중 2건은 Xvfb의 Qt 창에서 해석을 시작하고 프로젝트를 다시 연 검사다.

### 주요 동작과 한계

- **최적화와 결과 전달(D32, #130)**. 프로젝트에서 적용본을 별도로 재해석하면 기존 CalculiX 노드에 실행이 남는다. 설계점 일반 실행으로 현재 재해석을 덮어쓸 수 없다. 대기 중 원본·INCLUDE가 바뀌면 실행을 중단하고, 상위 문서·단위·프로젝트 연결이 달라지면 이력 조회와 현재 결과 열기를 구분한다. 이전에 선택한 실행은 유지된다.
- **실제 계산**. Ubuntu에서 Prep `cab52b4`와 Gmsh 4.15.2로 만든 7부품 조립체를 CalculiX 2.21로 해석했다. 6개 설계점으로 다항 응답면을 학습하고 차분 진화로 찾은 개스킷 탄성계수 3,998.94 MPa 후보를 실제로 계산했다. 하중부 평균 변위 D3는 예측 −0.0027022 mm, 확인 −0.00270111 mm였다. 적용·재해석·프로젝트 재열기 후 같은 실행의 PVD와 자문용 프레임을 확인했다. 접합면 10개를 공유 절점으로 연결한 검산 모델이다. 볼트 예압과 마찰 접촉은 포함하지 않았다.
- **후처리**. 재열기 후 직접 선택한 실행의 PVD를 Ubuntu의 ParaView 5.13(`pvpython`, Xvfb)으로 읽어 렌더링했다. 두 단계 모두 13,155절점, 57,216요소였다. 하중부 23개 절점의 평균 D3는 각각 −0.0013505561, −0.0027011117 mm로 최종 단계는 MDO 기록과 일치했다. Windows에서 실제 CAD·PrePoMax 창과 ParaView 창을 거치는 전 과정은 아직 확인하지 않았다.
- **설계 재현**. 기준 및 적용 실행의 입력 덱·상대 INCLUDE, FRD·DAT, PVD·VTU를 각각 실행 기록의 SHA-256과 대조했다. 로컬 결과 ZIP에서 각 설계의 입력 두 파일만 빈 폴더에 풀어 Ubuntu의 CalculiX 2.21로 재실행했다. 두 설계 모두 DAT 1,708행과 FRD에서 날짜·시각을 뺀 153,934행이 원래 결과와 일치했다. 두 단계 모두 LEFT와 RIGHT 반력의 합은 SUPPORT와 일치하며 총 하중을 상쇄했다(허용 오차 0.001 N).
- **전문가 자문(D20)**. 기존 로컬 판정 방식은 유지한다. 사용자가 AI 판정을 선택하면 답변과 같은 공급자·모델에 별도 요청하고 그 호출도 예산에 포함한다. 검색을 마친 뒤 판정 중 취소하거나 시간이 초과돼도 완료된 도구 호출과 근거를 보존한다. 로컬 HTTP 모의 공급자로 판정과 답변을 각각 한 번씩 요청했다. 별도 회귀 검사에서는 저장된 판정 기록을 변경하면 무결성 오류가 표시됐다. 실제 Ollama 0.40.16의 기본 `qwen3:4b`는 공개 README의 Poisson 설명을 이용한 3회 모두 판정 요청 중 60초를 소진했다. 답변 호출은 없었고 근거는 미승인 상태로 남았다.
- **Windows**. 통합 패키지에서 고지와 라이선스 원문을 수집하고 Qt Virtual Keyboard를 제외한다. 공개 업로드는 차단한 상태다(#141). 자가 진단은 10초 이상 소요를 별도 표시하고, Qt 이벤트 루프의 120초 제한과 호출 측 180초 제한을 구분한다(#132). 한글 경로와 CP949 환경의 인코딩 문제를 수정하고 조립체 시험 설명을 정정했다(#125, #133).

- **출력 한도**. 실제 로컬 Qwen3 4B와 llama.cpp에서 512토큰으로 제한한 답변이 인용 ID를 포함한 채 중간에 끊기는 경우를 재현했다. 같은 요청 5개를 수정 전후에 대조했다. 수정 후에는 모두 중단 사유·호출 횟수·토큰 사용량을 기록했고, 잘린 답변이나 승인된 인용은 남지 않았다. 출력 한도에서 끊긴 도구 호출도 실행하지 않는다. 실제 모델이 문헌 판정과 답변을 끝까지 마치는 경로와 답변 품질은 아직 미확인이다.
- <a id="local-assessment-check"></a>**첫 질문의 문헌 판정**. 빈 전문가 창에서 첫 질문을 저장할 때 사용자가 선택한 판정 방식이 초기화되는 문제를 수정했다. Qt offscreen과 모의 공급자로 첫 저장 취소·재시도, 판정 선택 시 2회와 해제 시 1회 호출, 대화 재열기를 확인했다. [색인 연결과 예제 질문](docs/tutorials/workbench_quickstart.md#local-literature)에 재현용 원문과 출처를 함께 제공한다.
- **실제 로컬 답변**. `a45c5fb`에서 [Qwen2.5 1.5B Instruct Q4_K_M](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/blob/91cad51170dc346986eccefdc2dd33a9da36ead9/qwen2.5-1.5b-instruct-q4_k_m.gguf)와 llama.cpp b12977을 임시로 연결했다. 내장 템플릿, 문맥 8,192, 온도 0.2, 시드 42로 Workbench에서 4건 모두 답변을 끝내고 대화를 다시 열었다. 기본 질문에는 k=1인 특수형을, AI 판정을 선택한 질문에는 원문의 −div(k∇u) = f를 답했다. 별도 관련성 판정 1회는 응답 검증에 실패했다. 두 도구 요청에서 모델이 문서 제목을 판본으로 지정해 검색 결과가 없었다. 처음 제공된 발췌문과 답변은 보존됐고 검증된 인용은 0건이다. 답변 생성과 근거 검증을 구분해야 한다.
- **Qwen3 4B의 시간 초과**. `Workbench.open_expert_discussion`으로 새 파일을 만들고 `ask_expert_discussion`에 이론 질문과 `cae-provider-relevance-v1`을 지정했다. 이 시험은 독립 창을 거치지 않았다. `local_llm`으로 별도 루프백 포트의 llama.cpp b12977과 Qwen3 4B를 사용했다. 512토큰 제한을 풀고 문맥 8,192, 온도 0.2, 판정과 답변 합계 4회·60초로 설정했다. 네 경우 모두 첫 판정에서 시간이 초과됐다. 재열기 후 원문과 해시가 일치했고 승인된 인용은 없었다.
  - 임시 대화 템플릿 네 조합은 빈 사고 블록을 닫고 reasoning off·budget 0, 닫힌 블록과 시스템 메시지의 `/no_think` 및 reasoning off, 열린 블록과 `/no_think` 및 reasoning on·deepseek·budget 0, 블록 없는 assistant 접두어와 `/no_think` 및 reasoning off다. 일반 Ollama 설정의 시험 결과와 구분한다.
  - 별도 서버 시험에서 JSON 형식만 강제하자 원문의 첫 글자만 인용했다. 직접 인용문을 요구한 한 응답도 문제 이름만 골랐다. 수식을 뒷받침하는 완결된 답변은 확인하지 못했다.
- **외부 프로그램 실행**. Ubuntu의 가상 화면에서 저장된 프로젝트를 다시 열고 Workbench의 `open_native_results`로 실제 ParaView를 실행했다. 선택된 재해석의 `results.pvd`를 불러온 뒤 Apply와 두 번째 단계 표시, 정상 종료를 확인했다. 이 검사는 Windows 데스크톱 인수와 별개다.

<a id="solver-controls"></a>

### 실제 솔버 검산 결과 (#129, #130)

| 문제와 출처 | 기준값과 허용 오차 | 로컬 실행 결과 |
|---|---|---|
| CalculiX 2.21, 두꺼운 원통의 내압. [Lamé 평면변형률 해](https://www.opengeosys.org/docs/benchmarks/small-deformations/pressure_bc/pressure_bc.pdf#page=1), [C3D8의 P6 면](https://github.com/Dhondtguido/CalculiX/blob/99ef753d0903cd3cb2ac090080085740ff422222/doc/CalculiX.tex#L17797) | 내·외반경 10, 20 mm, 내압 10 MPa, E = 210,000 MPa, ν = 0.3. 내·외면 반경 방향 변위는 각각 0.000907936508, 0.000577777778 mm. 모든 경계 절점의 상대 오차 0.5% 이내 | 1/4 원통의 VTU에서 내면 0.000907184059~0.000907185198 mm, 외면 0.000577401508~0.000577402347 mm. 최대 오차 0.083% 미만 |
| OpenCourant 20261011, 두 판의 접촉 전 운동. [절점 하중](https://www.2023.help.altair.com/2023/hwsolvers/rad/topics/solvers/rad/cload_starter_r.htm), [T01 전역 이력](https://help.altair.com/hwsolvers/rad/topics/solvers/rad/time_histories_overview_starter_r.htm) | 상판 질량 m = 7.8×10⁻⁸ Mg, 시간 t의 단위는 s. Pz = −7.8×10⁻⁵ − 30t², K = Pz²/(2m), 외력 일 W = K − 0.039. 절대 오차 한도는 운동량 10⁻¹⁰ Mg·mm/s, 에너지와 일 각각 10⁻⁷ N·mm | 0.5 ms 이전 5개 표본 통과. 0.40097 ms에서 Pz = −8.282331×10⁻⁵ Mg·mm/s, K = 0.04397244 N·mm, W = 0.004972438 N·mm |
| [Prep 조립체](https://github.com/pikachu444/caelab-prep/blob/cab52b4408f9ff574d208423759b9b7068d5ddf9/tests/test_mesher_complex_3d_benchmarks.py), [CalculiX RF와 집합별 합계](https://github.com/Dhondtguido/CalculiX/blob/99ef753d0903cd3cb2ac090080085740ff422222/doc/CalculiX.tex#L26579-L26626) | 13,155절점 중 고정 833개와 하중 23개를 분리. 2단계의 하중 (0, 0, −1,000) N과 두 지지부 반력의 벡터 잔차 및 각 집합의 절점 합과 DAT 합계 차이가 모두 0.001 N 미만 | 기준 Z 반력 508.1552 + 491.8448 N, 적용 후 508.9764 + 491.0236 N. 두 경우 모두 X·Y 성분이 상쇄되며 DAT 출력 정밀도에서 잔차 0 N |

**두 판의 충돌 후 에너지 오차는 남아 있다.** [원본](tests/fixtures/radioss_runs/shell_include)에서 상판의 운동량은 음에서 양으로 바뀐다. 0.1 ms 간격으로 저장된 T01 표본 20개는 탄성 접촉에너지 펄스를 놓쳤다. 별도 사본에서 `/TFILE/4` 간격만 0.1 µs로 요청하니 실제 기록 간격은 약 1.09~1.46 µs였다. 1,373개 중 0.8311~0.8344 ms의 4개 표본에서 접촉을 검출했다. 표본 최대는 0.040777 N·mm다.

- [비교 시험](tests/test_radioss_runs.py)은 실제 T01 시각을 사용한다. 0.5 ms부터 h = t − 0.0005 s라 두면 누적 하중 충격량은 −7.5×10⁻⁶ − 0.03h − (10/3)h² N·s다. 접촉 전(≤0.81 ms)과 반동 후(≥0.90 ms) 각각에서 운동량 변화와 하중 충격량 차이를 10⁻¹⁰ N·s 이내로, 운동에너지 변화와 외력 일의 차이를 10⁻⁷ N·mm 이내로 대조했다. 두 출력 간격에서 추정한 접촉 충격량은 모두 +1.73713×10⁻⁴ N·s였다.
- 반동 후 K − W − K₀는 약 −0.019986 N·mm로 유지됐다. 반동 방향과 반대로 작용하는 하중 때문에 [Engine 오차율](https://github.com/OpenCourant/OpenCourant/blob/cb760c206e346eff12161a2268b134ef9d48a4ef/engine/source/output/ecrit.F#L498-L509)의 분모 K₀ + W가 작아져 1.894 ms에 −66.2%가 됐다. 1.5 ms 부근에서 법선 감쇠 계수만 0.05에서 10⁻¹⁰으로 낮추면 잔차는 −0.007049 N·mm, 시간 증분 배율만 0.025로 낮추면 −0.012067 N·mm, 두 조건을 함께 바꾸면 −0.000430 N·mm였다. [TYPE7 이력 변수](https://help.altair.com/hwsolvers/rad/topics/solvers/rad/th_inter_starter_r.htm)의 CE_DAMP가 0이어도 법선 감쇠 손실이 없다고 판단할 수 없다.

**TYPE7 접촉 이력과 전역 운동량의 시간 간격 대조.** [OpenCourant 20261011](https://github.com/OpenCourant/OpenCourant/releases/tag/latest-20261011)의 두 판 입력에 `/TH/INTER/98`을 추가했다. [접촉 처리](https://github.com/OpenCourant/OpenCourant/blob/cb760c206e346eff12161a2268b134ef9d48a4ef/engine/source/engine/resol.F#L3855)는 [DT12 갱신](https://github.com/OpenCourant/OpenCourant/blob/cb760c206e346eff12161a2268b134ef9d48a4ef/engine/source/engine/resol.F#L6497-L6505)보다 먼저 실행된다. [주면의 FNZ 누적](https://github.com/OpenCourant/OpenCourant/blob/cb760c206e346eff12161a2268b134ef9d48a4ef/engine/source/interfaces/int07/i7for3.F#L1453-L1471)과 [전역 운동량 계산](https://github.com/OpenCourant/OpenCourant/blob/cb760c206e346eff12161a2268b134ef9d48a4ef/engine/source/output/ecrit.F#L190-L225)에 쓰인 시간 간격이 다르다.

두 입력의 T01 기록 요청은 10⁻⁸ s로 같고 `/DT/NODA`만 다르다. 매 사이클을 기록했는지 이진 시각과 TIME STEP으로 대조한 뒤 0.81 ms 이하 마지막 표본에서 0.90 ms 이상 첫 표본까지 상판의 +Z 방향을 비교했다. 전역 값은 운동량 변화에서 CLOAD 충격량을 뺀 값이다. 원시 값은 주면 누적량 변화의 부호를 바꿨다.

| 시간 증분 | T01 표본 | 전역 값 (N·s) | 원시 값 (N·s) | 원시 값과 전역 값 차이 | 간격 정렬 후 절대 잔차 (N·s) |
|---|---:|---:|---:|---:|---:|
| 기본 | 1,373 | 0.000173712979 | 0.000190620267 | +9.73289% | 5.43×10⁻¹² |
| 배율 0.025 | 49,534 | 0.000181312832 | 0.000181442418 | +0.07147% | 6.00×10⁻¹² |

[검산 코드](tests/test_radioss_runs.py)는 현재 사이클 i에서 직전 두 시간 증분의 평균으로 FNZ 누적량 차분을 나눠 상판에 작용하는 힘을 부호까지 복원한다. 이어 이웃 두 힘의 평균에 해당 구간의 실제 증분을 곱한다. 구간 전체와 각 사이클의 오차가 모두 10⁻¹⁰ N·s 미만이다. 한 사이클 앞이나 뒤의 증분을 대입하면 이 조건을 만족하지 않는다. 이 판정은 이 버전의 두 판 입력과 식별한 이력 변수에만 적용한다. 원본 이력과 제품 판독기는 그대로다. **시간 증분을 바꾸자 전역 접촉 충격량 자체는 4.375% 증가했다.** 시간 수렴과 충돌 후 에너지 손실은 추가 검증이 필요하다.

같은 두 판에서 더 작은 시간 증분 네 조건을 비교했다. 배율 0.025는 앞의 기록을 재사용했고 나머지 세 조건은 10⁻⁹ s 간격을 요청했다. 네 기록 모두 매 사이클 표본을 확인했다. 마지막 열은 접촉력과 상판 속도의 곱을 사다리꼴 적분한 일과 ΔK − ΔW외력 사이의 절대 차이다.

| /DT/NODA 배율 | T01 표본 | 전역 접촉 충격량 (N·s) | ΔW외력 − ΔK (N·mm) | 일의 차이 (N·mm) |
|---|---:|---:|---:|---:|
| 0.1 | 12,360 | 0.000181374830 | 0.0119962 | 1.52×10⁻⁶ |
| 0.05 | 24,734 | 0.000181432924 | 0.0119342 | 2.68×10⁻⁶ |
| 0.025 | 49,534 | 0.000181312832 | 0.0120668 | 1.81×10⁻⁶ |
| 0.0125 | 99,374 | 0.000181349147 | 0.0120277 | 1.12×10⁻⁶ |

최대와 최소의 차이를 마지막 조건 값으로 나누면 충격량은 약 0.066%, 에너지 차이는 약 1.10%다. 변화가 단조롭지 않고 같은 해석의 이력끼리 대조했으므로 수렴 차수나 감쇠 기여분을 확정하지 않았다.

별도 [5부품 충돌 조립체(UC2)](tests/test_multipart_assembly_usecases.py)는 3,456요소 모델을 실제 OpenCourant로 계산했다. 저장 프레임 수를 2, 6, 11개로 달리해도 최종 최대 변위는 24.4863 mm, 에너지 오차는 −0.7%였다. 서로 다른 입력이므로 두 판 예제의 충돌 후 오차는 여전히 조사 대상이다.

재현 절차는 [제품 CI](.github/workflows/product-tests.yml)의 실제 솔버 작업을 따른다. [원통](tests/test_native_results.py)과 [두 판](tests/test_radioss_runs.py)은 각각 `actual_ccx`, `actual_radioss`로 선택한다. [조립체](tests/test_prep_calculix_study.py)는 `CAELAB_PREP_SOURCE`가 가리키는 동일한 Prep 체크아웃의 CAD 확장을 설치하고 `CAELAB_CCX`에 실제 실행 파일을 지정한다. 이 작업은 JUnit 결과에서 건너뛴 사례도 실패로 처리한다.

## CI 간헐 실패에서 찾은 결함 2건 수정 — 2026-12-12

- **전문가 대화 창의 읽던 위치**: 대화를 다시 연 직후 첨부 확인 같은 상태 갱신으로 화면을 다시 그리면, 읽던 글 대신 이전 픽셀 위치로 돌아가 몇 줄 밀렸습니다. 사용자가 스크롤하거나 새 질문을 보내기 전까지는 읽던 문단을 유지합니다. 앞쪽에 경고 문구가 추가되거나 창 크기를 바꿔도 같습니다. 저장할 때 읽던 문단이 아니라 그 위 제목을 기준으로 잡던 문제도 고쳤습니다.
- **Windows 외부 프로그램 실행**: 배포판에서 프로그램 실행 확인 파일이 막 만들어진 순간 Windows가 읽기를 잠깐 거부하면 실행 실패로 처리하고 프로그램을 종료했습니다. 기존 10초 제한 안에서 다시 읽습니다. 확인 파일을 쓰고 바로 끝난 경우도 원래 실패 이유를 표시합니다.
- 두 동작의 회귀 시험을 추가했고, 실행 시험이 결과 파일을 내용이 쓰이기 전에 읽던 문제도 고쳤습니다. 로컬 Windows에서 부하를 준 반복 실행으로 확인했습니다(읽던 위치 시험 3개 48회, 실행 시험 18회 모두 통과). 실제 화면과 설치본에서는 확인하지 않았습니다.

## v1.0 결정 반영 — 프로그램 목록 정리(`WB-13`)·라이선스(`WB-17`) — 2026-12-12

- 프로젝트 상자의 프로그램 선택과 외부 프로그램 경로 설정에서 실행할 수 없는 프로그램을 숨겼습니다. Salome(열기 연결 없음)과 FEniCSx(해석 상자 실행기 없음)는 모든 환경에서, Code_Aster는 Windows에서 숨기고 Linux에서는 그대로 보입니다. LS-DYNA는 원래 목록에 없습니다. 이 프로그램을 이미 쓰는 저장 프로젝트는 그대로 열리고 선택도 유지되며, 이미 저장한 경로는 경로 설정 화면에 보이지 않아도 저장 시 지워지지 않습니다. API(`Workbench.set_node_program`)와 `caelab.pde`는 바꾸지 않았습니다. [목록 정책 시험](tests/test_wb13_program_listing.py)
- `WB-09` v1.0 결정에 따라 CalculiX 전처리는 화면에서 PrePoMax가 전담합니다. 제품 코드 어디에서도 쓰지 않던 Workbench의 MSH→C3D10 변환기(`caelab/adapters/msh_c3d10.py`, 약 1,200줄)와 그 전용 시험 2개를 폐기했습니다. Prep 메시를 CalculiX로 넘기는 경로는 Prep의 헤드리스 `export-calculix` 하나로 모았습니다(Prep PR #97). 화면 연동은 v1.1에서 C3D8I/C3D20R 지원, 경계 세트, 실제 PrePoMax 가져오기 검증 등 조건을 충족한 뒤 엽니다.
- 두 저장소를 Apache License 2.0으로 지정했습니다. `LICENSE`·`NOTICE`를 추가하고 패키지 메타데이터(`License-Expression: Apache-2.0`)와 휠에 포함했으며, Windows 번들에도 함께 넣습니다. 외부 프로그램·라이브러리는 각자의 라이선스를 따릅니다. 번들의 Gmsh·Qt·VTK 고지와 Gmsh 소스 제공이 갖춰질 때까지([#141](https://github.com/pikachu444/caelab-workbench/issues/141)) CI는 Windows 설치 파일을 빌드·설치 검사만 하고 업로드하지 않습니다.

## Wave 2 — OpenRadioss/OpenCourant 백엔드 (`WB-01`, `WB-03`)

- Starter와 Engine에 사용자가 지정한 계산 제한 시간을 적용합니다. 정상 종료 후 원본 A### 해시 등록과 자동 변환·판독·출력 해시에 별도 120초를 공유합니다. 먼저 등록된 원본은 자동 변환이 시간 제한을 넘겨도 수동 변환에 사용할 수 있습니다. 애니메이션과 T01은 실행당 하나의 JobManager 소유 게이트에서 순서대로 변환합니다. Windows에서는 정상 종료한 변환기의 하위 프로세스까지 작업을 마치면 다음 파일을 처리하며, 크기 제한을 넘긴 변환은 해당 트리를 종료합니다. 시간 초과나 취소 후에는 원본 출력을 보존하고 추가 해시를 계산하지 않습니다. CalculiX가 정상 종료한 뒤 결과 판독이 중단되면, 종료 시점의 파일 정보와 일치하는 원본 FRD를 SHA-256 미검증 경고와 함께 PrePoMax에서 열 수 있습니다.
- VTU에는 절점 변위와 속도, 요소 부품 ID, 1D·셸·솔리드·SPH 요소 등가응력, GPS1·GPS2 절점 등가응력과 출력된 응력 텐서 성분을 기록합니다. 셸 층의 유효 범위는 보관된 입력의 요소별 적분점 수로 확인합니다. `/NODE/unit_ID`를 포함한 입력도 자동 판독에 사용할 수 있습니다. 필요한 층 정보를 확인하지 못하면 경고와 부분 판독 상태를 기록합니다. 저장 실행을 다시 판독하면 번호가 붙은 기존 VTU보다 사용 가능한 네이티브 변환을 우선합니다. 여러 프레임의 `results/results.pvd`에는 실제 애니메이션 시간을 넣으며, 시간 목록이 불완전하거나 증가하지 않으면 프레임 번호를 사용합니다. ParaView 실행 전 PVD와 각 VTU의 SHA-256을 확인합니다.
- T01이 있으면 `th_to_csv`를 자동 실행합니다. 원본 T01, CSV와 변환된 시계열을 실행 기록에서 함께 확인할 수 있습니다. 열 이름에 이스케이프되지 않은 따옴표와 쉼표가 있어도 수치 행의 열 수로 시계열을 읽고 전역 에너지 열을 보존합니다. 경계가 모호한 지역 열의 이름은 열 번호로 표시합니다. [OpenCourant 결과 백엔드 계약](docs/tutorials/opencourant_result_contract.md)에 필드 및 시계열 스키마를 정리했습니다.
- Windows OpenCourant 20261011에서 5파트 충돌 모델의 2·6·11프레임 모두 변환 게이트가 한 번만 실행됐습니다. 원 VTK 및 T01 변환 CSV와 저장한 수치를 대조했고, PVD의 프레임 시간과 ParaView 전달 경로를 검사했습니다.
- 결과 화면 요약은 요소 필드(`PART_ID`, 요소 응력)의 판독 개수를 `판독 요소 / 메시 요소`로, 절점 필드는 `판독 절점 / 메시 절점`으로 구분해 표시합니다. 취소된 변환의 임시 폴더는 Windows에서 종료된 변환기의 파일 핸들이 닫힐 때까지 최대 5초 재시도해 지웁니다.
- Windows 변환기가 정상 종료하면 자식 프로세스가 출력 쓰기를 마칠 때까지 기다리고, 실패 종료하면 남은 프로세스 트리를 즉시 종료하고 다음 단계로 넘어갑니다. 변환 제한 시간 초과 뒤 보존된 CalculiX FRD는 솔버 종료 시 기록한 크기·수정 시각과 일치할 때만 PrePoMax로 열며, 내용 해시는 확인하지 못했다는 경고를 함께 표시합니다.

## Wave 2 — Windows 연구 저장 경로와 제품 CI (`WB-02`, `WB-05`) — 2026-12-08

- **`WB-02` (`#120`)** — 재료 연구의 CSV·배열·개정 기록 및 MDO 입력 스냅숏·대리모델·민감도 보고서를 깊은 Windows 경로에 저장하고 다시 엽니다. 원자적 쓰기는 동일 폴더에 짧은 임시 파일을 만들고, 긴 경로의 파일 I/O에는 Win32 확장 경로를 사용합니다. 새 내부 디렉터리 이름을 줄이면서 기존 v1.0 산출물의 경로와 해시 검증을 지원합니다. 246·247·266·320자 파일과 118자 pytest 임시 루트에서 저장·다른 이름으로 저장·재열기 회귀를 검사합니다.
- **`WB-05` (`#123`)** — Ubuntu와 Windows 제품 CI에서 Python 3.11·3.12·3.13을 검사합니다. Windows 제품 검사는 Qt offscreen에서 작업자 4개를 사용하며 OpenBLAS와 MKL의 스레드를 각 1개로 제한합니다. Python 3.11과 3.12에서 Prony 최적화 중 120초 진단 스택을 출력할 때 접근 오류가 발생했습니다. 직접 원인은 미확정입니다. 전체 회귀와 긴 경로 검사 모두 네 대기 구간의 합계 780초 이후인 900초에 진단 스택을 출력합니다. Windows 설치 스크립트 시험도 기존 대기 배율을 따릅니다. 제품의 시간 제한과 전체 회귀 45분, 긴 경로 검사 25분의 제한은 유지합니다. 별도 Windows 작업이 정확히 118자인 임시 루트에서 재료·MDO와 UC3 개스킷 회귀를 실행합니다. `CAELAB_TEST_TIMEOUT_SCALE`의 기본값은 1.0이며 CI는 2.0을 사용합니다. 이 설정은 검사에서 사용하는 대기 상한을 늘리고 만료 자체를 검증하는 시간은 유지합니다.
- **`WB-05` 보강 (2026-12-11)** — GPU 없는 Windows 러너는 OpenGL 1.1만 제공해 VTK 화면 검사가 접근 위반으로 중단되고 작업이 40분 제한에 걸렸습니다. CI가 SHA-256으로 확인한 Mesa 24.3.4 소프트웨어 OpenGL을 `python.exe` 옆에 두어 해결했고, Windows 전체 회귀가 약 20분에 끝납니다(제한 45분). Windows 글꼴에서 전문가 창 최소 폭이 942px로 넓어지던 문제는 `관련성 판정` 선택을 다음 줄로 옮겨 611px로 줄였습니다. 변환 작업 잠금 대기 시간은 남은 시간을 계산할 때 생기는 부동소수 오차로 예산을 넘지 않도록 예산값으로 상한을 둡니다.
- **로컬 검증** — Windows Python 3.13에서 장경로 매니페스트를 뺀 별도 인터프리터로 246·247·266·320자 파일과 118자 임시 루트의 MDO 서비스·Qt offscreen 검사를 실행했습니다. 기존 코드는 같은 설정의 MDO 검사에서 43건 실패했고, 수정 후 86건 모두 통과했습니다. 로컬 샌드박스에서는 `taskkill /T`가 소유한 자식 프로세스에도 접근을 거부해 OpenScience 프로세스 정리 검사에 영향이 있습니다.

## Wave 1 — 결과 판독 UX 보정 (`WB-04`) · 모달 테스트 가드 (`WB-06`) · Windows 설치기 Gmsh 포함 (`WB-08`) — 2026-12-07

1. **`WB-04` (`#122`) — 결과 뷰어 판독 오인 위험 4건 해소 (`apps/workbench_qt/native_result_view.py`, `native_analysis.py`)**
   - VTK 컬러바 LookupTable을 파랑(최소)→시안→초록→노랑→빨강(최대)(`SetHueRange(0.667, 0.0)`) 및 NaN 회색으로 정렬하고, 스칼라바 표시 형식·여백을 정리했습니다.
   - `최대 응력` KPI 카드와 `메시 규모` 카드를 분리하고 `_RECOGNIZED_STRESS_COMPONENTS` 필터링을 적용했으며, Radioss·미완전 판독·VTU 미요약 응력 배열에 `'응력 요약 없음'`을, 검증된 비-Radioss 완전 판독에만 `'응력 출력 없음'`을 표시하고 스칼라 `최대 Von Mises 응력` vs `최대 응력 성분 절대값` 측정량을 구분했습니다.
   - `결과` 탭에서 시간·온도를 포함한 전체 정규화 단위 dict(`_canonical_units`)와 배지 문구가 모두 일치할 때만 상단 중복 `unit_badge`를 숨기고(`show_units_in_source=False`·요약 중복 제거), HiDPI 물리 픽셀 동기화(`devicePixelRatioF()`), 8코너 무클리핑 투영 맞춤(`_safe_zoom_to_fit`), 동일 실행 내 프레임 전환 시 카메라 시점(정면/평면/사용자 회전) 보존 및 요약 도크 폭(`[890, 470]`, 최소 `410px`)을 보정했습니다.

2. **`WB-06` (`#124`) & `WB-08` (`#126`) — GUI 모달 멈춤 가드 및 Windows 소스 설치기 Prep `[gui,cad]` 통합**
   - `tests/conftest.py`에 예상치 못한 블로킹 `QMessageBox`(`aboutQt`·`pytest.skip()` 이전 호출·teardown 상세 보존 포함)를 즉시 반환·실패 처리하는 autouse 가드를 추가했습니다(`tests/test_wb06_modal_guard.py`, `monkeypatch` 명시 테스트 보존).
   - `scripts/install_and_run_windows.ps1`에서 형제 `caelab-prep` 설치 대상을 `[gui,cad]`로 상향하고 `gmsh==4.15.2` 버전 일치 상태 검사 및 환경 해시 스탬프를 연동해 Gmsh 누락·버전 불일치 환경을 자동 복구하도록 개선했습니다(`tests/test_wb08_windows_install.py`).

## v1.0 2단계 — 통합 Windows 단일 패키징 · FHD/QHD 최대화 GUI 점검 — 2026-12-07

1. **통합 Windows 단일 배포 파이프라인 (`CAELab_v1.0_Portable.zip` + `CAELab_v1.0_Setup.exe`)**
   - **구현**: `pyproject.toml`(`version = "1.0.0"`), `apps/workbench_qt/prep_entry.py` (`CAELabPrep.exe` 콘솔 CLI 스트림 지원 진입점 및 `--caelab-prep-diagnostics` VTK/네이티브 C++ 커널 `caelab_v3_kernel.dll`/Gmsh STEP/`pipeline.generate`/`PrepSession.adopt_mesh_candidate` 자가 진단), `apps/workbench_qt/desktop_entry.py` (`--caelab-registry-check` 인접 `caelab-install-registry.json` 자동 탐색 검증), `scripts/workbench_bundle.spec` (`CAELabWorkbench.exe` GUI + `CAELabPrep.exe` 콘솔 공유 `_internal/` 번들, `caelab_v3_kernel.dll` · `vcomp140.dll` · `gmsh-4.15.dll` · `vtk` · `pyvisco` 포함), `scripts/build_windows_bundle.py` (`write_unified_install_registry` 상대 경로 `CAELabPrep.exe` 등록 및 `unified_prep_checks` 매니페스트 실패 판정 통합), `scripts/build_v1_release.py` (`CAELab_v1.0_Portable.zip` + `.sha256` + Inno Setup 6 `AppVersion=1.0.0` 검증 기반 `CAELab_v1.0_Setup.exe` + `.sha256` 오케스트레이션), `.github/workflows/windows-release-package.yml` (`caelab-prep` 검증 SHA 고정, `windows-latest` Inno Setup 6 설치본 빌드·`CAELab_v1.0_Setup.exe /VERYSILENT` 한글 공백 실설치 및 격리 실행·아티팩트 업로드).
   - **한글·공백 격리 실행 및 계약 검증**: `tests/test_windows_bundle_archive.py`, `tests/test_windows_installer.py`, `tests/test_desktop_entry.py`, `tests/test_bundle_external_launch.py`, `tests/test_stage2_unified_packaging.py` 순차 실행 통과(Windows 환경 `80 passed, 1 skipped`), 로컬 통합 포터블 번들 빌드 후 한글·공백 격리 디렉터리(`PYTHONPATH`/`PYTHONHOME`/`CAELAB_PREP`/`CAELAB_INSTALL_REGISTRY` 제거, `PYTHONNOUSERSITE=1`)에서 `CAELabPrep.exe` 및 `CAELabWorkbench.exe` 자가 진단과 실설치 레지스트리 연결 확인.

2. **FHD(1920×1080) · QHD(2560×1440) 최대화 한국어 GUI 전수 시각 점검 및 레이아웃 보완**
   - **수정**: `apps/workbench_qt/expert_window.py` (`column` 최대폭 `1280px` 상한으로 QHD 과도 여백 제거, `role` / `retrieval_profile_combo` 최소 내용 폭 보정으로 `"미평가 (선택 안 함)"` 등 잘림 해소), `apps/workbench_qt/material_study.py` (좌측 `control_dock` 최대폭 `330px` 제한 및 실험 미리보기 표 `Stretch` 비율 분배), `apps/workbench_qt/native_analysis.py` (`timeout` 스핀박스 최소폭 `112px`로 `"3600 초"` 잘림 해소 및 `result_main_split` `7:3` 비율 조정).
   - **검증**: 6종 주요 창(`ProjectWindow`, `PrepWindow` 9-파트 어셈블리 다크/라이트, `MaterialStudyWindow`, `NativeAnalysisWindow`, `ExpertWindow`, `MDOStudioWindow`) 1920×1080 및 2560×1440 최대화 PNG 12종 시각 점검 완료; GUI 회귀 스위트 오프스크린 실행 검증(동일 해상도 개선은 실화면 확인 대신 오프스크린 캡처 시각 검증으로 기록).

3. **`v1.1+ Extension Packs` 이관 범위(유지)**
   - 추가 재료 모델(`D12`–`D17`), Mesher `V3.1+` (Cases 1/4/5 캐비티, Case 8B 브래킷 저온 축척 쌍, Auto-MultiZone, `REA-BeidPrep` 선별 이식), `D21`, `D22-auto`, `D24`–`D31`, `D35`, 전체 `D36`은 v1.0 Baseline(`Stage 1 + Stage 2`) 완료 이후 후속 범위로 유지합니다.

## v1.0 1단계 통합 — 재료 v4 (D18) · 전문가 도구·문헌 검증 (D20) · RP 실행 연결 (D22) — 2026-12-07

### CAELab v1.0 Production Baseline 통합 요약 (`W1` + `W2`)
1. **`W1` — 재료 연구 v4 (`D18`: `B-ELAS-1`, `B-VIS-TRS-1`, 영속 v4 프로젝트 연동, Prep 라이브 바인딩)**
   - **구현**: `caelab/materials/adapters/linear_elastic.py` (공학/텐서 전단 규약 검증 및 표준 `MPa` / `Mg/mm^3` 내보내기·적용 페이로드 정규화), `caelab/materials/experiments.py`·`prep_live.py`·`service.py`·`registry.py` (`evaluate()` 개정별 단위·실험 이력 격리, 지문 무결성, entry-point 클래스 인스턴스화), `caelab/project.py` (v4 프로젝트 영속 스냅숏), `apps/workbench_qt/material_study.py` (`shear_strain`/`gamma` CSV 축 추론 및 프로젝트 스터디 참조 검증).
   - **검증**: `tests/test_project_v4_d18.py`, `tests/test_material_study_gui.py`, `tests/test_material_contracts.py`, `tests/test_p0_launcher_and_ux.py` 오프스크린 실행 **46 passed** + 독립 Codex read-only QA **`W1: PASS`** (`576baad`).

2. **`W2` — AI 전문가 도구·오프라인 문헌 검색 (`D20`) 및 Prep→Workbench RP 실행 연결 (`D22`)**
   - **구현**: `caelab/assist/query_tools.py`·`provider_steps.py`·`corpus.py`·`discussions.py`·`experts.py` (Gate 1 projection 접근 제한, 비밀값 마스킹, `knowledge_search`·코퍼스 취소 전파, 다중 라운드 프롬프트 문자 예산 초과 시 비시스템 텍스트 우선 축약 및 `to_bounded_json()` 구조적 오류 축약으로 유효 JSON 보장), `caelab/native/rp_consumer.py` (NTFS 대소문자 무감각 파일명 충돌 방지 RP 스테이징), `apps/workbench_qt/expert_window.py`·`native_analysis.py` (`minimumSizeHint().width() <= 860` 컴팩트 레이아웃).
   - **검증**: `tests/test_assist_d20_tools.py`, `tests/test_rp_consumer_d22.py`, `tests/test_expert_window.py`, `tests/test_native_analysis_expert_bridge.py`, `tests/test_connections_summary.py` 오프스크린 실행 **110 passed, 1 skipped** (`CAELAB_CCX` 미설정) + 독립 Codex read-only QA **`W2: PASS`** (`d78d24d`).

3. **`v1.1+ Extension Packs` 이관 범위(미포함)**
   - 추가 재료 모델(`D12`–`D17`), Mesher `V3.1+` (Cases 1/4/5 캐비티, Case 8B 브래킷 저온 축척 쌍, Auto-MultiZone, `REA-BeidPrep` 선별 이식), `D21`, `D22-auto`, `D24`–`D31`, `D35`, 전체 `D36` 및 Windows 통합 단일 패키징(`Stage 2`)은 v1.0 1단계 통합 이후 별도 범위로 유지합니다.

## M3-F0 2차 요소 및 접합부 — 2026-11-27

CalculiX 2.21에서 C3D20/C3D20R, C3D15, C3D10, S8, S6와 2차 hex–wedge–tet 연결부를 검증했다. 길이 12 mm의 보에 끝 모멘트를 가했을 때 같은 분할의 C3D4 끝 처짐은 0.0246172 mm였고 C3D10과 C3D20은 해석값 0.072 mm를 재현했다. 독립 절점을 가진 hex–tet 접합부는 선형·2차에서 하중을 전달했다. 선형 접합 보의 굽힘 오차와 2차 결과는 [실제 덱·응력·반력·변위 비교](docs/mesher-solver-f0-matrix.md#calculix-bending-and-tie)에 기록했다.

OpenCourant 20261011과 GNU OpenRadioss는 올바른 /BRIC20 및 /TETRA10으로 압축을 계산했고, 중간 절점을 서로 바꾼 입력은 Starter 단계에서 거부했다. 선형 /INTER/TYPE2 접합부의 내부에너지는 두 빌드에서 0.006003 N·mm였다(해석값 0.006). OpenCourant의 VTU 변환은 중간 절점 변위를 유지하지만 요소 연결에는 꼭짓점만 기록한다. [빌드별 지원 범위와 원문 진단](docs/mesher-solver-f0-matrix.md#round-2-on-windows-and-ubuntu-wsl)

## M3-F0 메시 솔버 호환 확인 — 2026-11-27

- CalculiX 2.21은 공유 절점으로 연결한 Hex8–Pyr5–Tet4 덱에서 `C3D5`를 거부했습니다. OpenCourant Windows 20261011과 OpenRadioss Ubuntu WSL도 같은 연결성의 `/PYRA5`를 거부했습니다. 세 실행 모두 혼합 메시의 물리 결과를 생성하기 전에 중단되었습니다.
- 독립 기준에서는 CalculiX의 Hex8·Wedge6·Tet4·Tet10·Quad4/Tri3 shell 상수 변형률과 강체 운동, C3D8I 굽힘 수렴·tie, C3D8 마찰 없는 접촉 평형을 실제 계산했습니다. OpenCourant/OpenRadioss는 `/BRICK`, `/TETRA4`, `/SHELL`, `/SH3N`과 TYPE20 두꺼운 셸 `/PENTA6`의 강체 병진 및 에너지 출력이 확인되었습니다. 일반 솔리드 속성의 `/PENTA6`와 `/SH4N`은 Starter가 거부했습니다.
- CalculiX에서 면 절점을 공유하는 Hex8–Wedge6–Tet4 덱을 별도로 계산했습니다. 축 인장과 자유 포아송 수축에서 11개 적분점의 축응력 1 MPa와 축변형률 0.001을 확인했고, 같은 메시의 강체 회전·병진에서는 최대 응력이 `9.22e-16 MPa`였습니다.
- [F0 솔버 매트릭스와 재현 명령](docs/mesher-solver-f0-matrix.md)에 빌드 해시, 시험 덱 코드, 정량 결과를 연결했습니다. 이 판정은 생성 메시의 솔버 전달 호환성을 다루며, Workbench 원본 네이티브 덱의 실행 정책은 DESIGN §1을 따릅니다.

## Wave 1 MDO Studio 한국어 공학 모드 · 실시간 언어/테마 전환 · 다크 툴바 아이콘 보정 — 2026-11-26 로컬 후보

- 공용 UI 테마·언어 설정(`apps/workbench_qt/theme.py`)에 `resolved_ui_language`, `current_ui_language`, `set_ui_language` 및 `CAELAB_THEME_MODE` 환경변수 연동을 추가했습니다. 명시 인자(`"ko"`/`"en"`) → `CAELAB_UI_LANGUAGE` → 저장된 `QSettings("ui/language")` → 기본값 순으로 결정되며, 기존 테스트의 직접 `MDOStudioWindow()` 호출은 `"en"` 기본값을 유지하고 `ProjectWindow`에서 실행하는 자식 프로세스(`MDO Studio`, `CAELab Prep`)에는 `CAELAB_THEME_MODE`와 `CAELAB_UI_LANGUAGE="ko"`를 스코프 전달합니다(`apps/workbench_qt/project_window.py`).
- `MDOStudioWindow` 및 하위 위젯(`apps/workbench_qt/mdo_studio/window.py`, `setup_dock.py`, `study_tree.py`, `design_points_model.py`, `views/plot_base.py`, `views/pareto_view.py`)에 표준 CAE 한국어 공학 모드(`CAELab MDO 최적설계 스튜디오`, 메뉴·툴바, `연구 탐색`/`상세 설정` 도크, `설계점 상세`·`실행 상태 · 적합성`·`설계 변수`·`해석 응답`·`공학 작업`, 설계점 표 한국어 헤더·상태/적합성/구분 표시 및 `SortRole` 보존, `표본 Pareto 투영` 한국어 범례·노트, `Malgun Gothic` Qt/Matplotlib 글꼴 등록으로 `□` 누락 글리프 방지)와 `보기` 메뉴 실시간 한/영 전환(`act_language`)을 구현했습니다. 또한 1440×900 해상도에서 트리 항목이 잘리지 않도록 기본 좌우 도크 폭을 `[265, 295]`로 확장했습니다.
- `PlotWidget.mpl_toolbar`(`apps/workbench_qt/mdo_studio/views/plot_base.py`)에 다크(`#e2e8f0` 아이콘 / `#1e293b` 배경) · 라이트(`#0f172a` 아이콘 / `#f1f5f9` 배경) 테마 연동 아이콘 틴팅(`_tinted_icon`)과 QSS를 적용해 다크 모드에서 플롯 내비게이션 아이콘이 어둡게 묻히던 현상을 해소했습니다. 신규 오프스크린 GUI 회귀 스위트(`tests/test_mdo_korean_and_theme_gui.py`)로 기본 영어 호환성, 한국어 글리프 무결성, 다크/라이트 및 한/영 실시간 전환, `ProjectWindow` 환경변수 전달을 검증합니다.

## Phase P0.5 네이티브 해석 작업창 3탭 재구성 및 다중 파트 어셈블리 검산 UX — 2026-11-24 로컬 후보

- `NativeAnalysisWindow`(`apps/workbench_qt/native_analysis.py`)의 기존 상하 50:50 분할을 제거하고, 상단 입력·실행 요약 헤더 아래 전체 높이를 활용하는 3탭 작업 공간(`입력 덱` · `로그` · `결과`, 기본 크기 `1360×860`, 최소 `800×650` `minimumSizeHint` 대응)으로 개편했습니다. 실행 선택 변경이나 진행 중→종료 전환 시에만 탭을 자동 전환하며, 동일 실행 폴링 중에는 사용자의 탭 선택을 덮어쓰지 않습니다. `caelab/workbench.py`의 솔버 완료 상태 문구를 객관적 단문(`솔버 실행이 정상 종료되었습니다.`)으로 정리했습니다.
- `결과` 탭을 좌우 분할(`QSplitter(Qt.Horizontal)`, `[820, 520]`)로 통합하여 좌측 3D 변형·응력 컨투어 뷰어(`NativeResultView`, VTK 스칼라바 `%.4g` 포맷·제목 여백 분리)와 우측 공학 검산 요약을 한 화면에서 대조할 수 있게 했습니다. 공학 표준 물리량 용어(`변위 (U)`, `응력 (S)`, `절점 하중 (F)`, `총 변형률 (E)`, `등가 소성변형률 (PEEQ)`, `온도 (T)`), 한국어 단위·출처 라벨(`질량`, `입력 덱 명시`, `Mg · mm · s (MPa)` 응력 단위 추론), 행 번호 헤더 숨김을 적용했고, `? / ?` 및 `'집합별 원 절점값'` 중복 행을 제거했습니다.
- CalculiX `.dat` 다중 절점 집합에서 집합별 합력(`합력 (Fx, Fy, Fz)`)과 다중 집합 평형 합산 행(`전체 합계 (∑F)`, `'반력'` 자동 단정 배제) 및 유한성 검사를 포함한 평형 KPI(`평형 확인 (∑F ≈ 0)`)를 표시하고, OpenCourant/OpenRadioss 동해석 실행에서는 `동해석 에너지 수지 · 사이클 검산` 표(`총 사이클 수`, `내부 에너지 (IE)`, `운동 에너지 (KE)`, `외부 일 (Ext. Work)`, `아워글래스 비 (HG / IE)`, `에너지 오차율`, `질량 오차율`)를 표시합니다. 원문 요약 텍스트는 기본 접힘(`텍스트 요약 보기` 토글)으로 두되 `ExpertWindow`(`Ctrl+E`) 초안 전달 계약을 그대로 유지합니다.
- 공용 다크/라이트 테마(`apps/workbench_qt/theme.py`)에 `QHeaderView`, `QTableCornerButton::section`, `QScrollBar` 시맨틱 스타일을 추가했고, `MDOStudioWindow`(`setup_dock.py`, `window.py`)의 `Status && Feasibility` 니모닉 이스케이프·단어 단위 줄바꿈(`WordWrap`)·기본 좌우 도크 폭(`[230, 295]`), `caelab/mdo/variables.py`의 C6 `_UNITS` 계약 보존 `Mg` 별칭(`_UNIT_ALIASES`) 지원 및 `caelab/mdo/inp_binder.py`의 CalculiX 20자 수치 필드 한계 내 스칼라 포맷(`<= 19`자, `.12g` 기본값), `MaterialStudyWindow`(`material_study.py`) 실험 미리보기 독립변수 열 한국어 라벨(`주파수 (Hz)`, `시간 (s)` 등)을 반영했습니다.
- 다중 파트 볼트 체결 브래킷·개스킷 정해석, 범퍼·크래시박스·폼 코어 충돌 동해석, 다온도 점탄성 재료 동정, 다중 파트 4변수 MDO 폐루프 시나리오와 네이티브·재료·MDO GUI 회귀 스위트(`QT_QPA_PLATFORM=offscreen`)로 검증하며, 물리 Windows 데스크톱 실화면 인수 확인 범위와는 구분해 기록합니다.

## P0 Track A1 Windows 진입점과 결과 연결 — 2026-11-23 로컬 후보

- 루트 `CAELab_Install_And_Run.bat`이 Python 3.11–3.13 환경을 준비하고 실행합니다. 의존성 선언의 SHA256과 필수 모듈 import로 기존 환경을 재사용하며, 손상 환경은 별도 경로에 보관한 뒤 재생성합니다. 형제 Prep 소스가 있으면 위젯 선택 의존성을 설치합니다. 외부 프로그램 탐색 결과는 저장소의 설치 레지스트리에 기록하며 사용자가 지정한 값과 런타임 설정을 보존합니다. `caelab-workbench` 콘솔 명령과 번들의 재료 연구 진입점을 추가했습니다.
- 프로젝트 왼쪽 프로그램 도크는 처음부터 열립니다. CAELab Prep과 OpenCourant를 프로그램 추가 메뉴와 도크에서 선택할 수 있습니다. 도구 메뉴의 외부 프로그램 경로 설정은 저장 직후 연결 상태를 갱신합니다. 재료 연구실은 별도 창에서 열리고 차트에 한국어 글꼴을 적용합니다. 출처 창은 연구명, 재료 모델, 계산 엔진, 내보내기·적용 지원 여부를 보여 줍니다. 번들은 확인에 필요한 pyvisco 소스를 포함하고, 소스 경로가 없는 경우 바이트코드 해시를 기록합니다.
- OpenCourant Windows Starter를 탐색합니다. 솔버 실행이 끝나면 JobManager가 관리하는 `anim_to_vtk` 또는 대응하는 기존 VTK/VTU에서 형상과 출력된 변위를 판독합니다. 프레임 VTU는 확인된 시간, 절점·요소 ID와 전역 변위를 전달합니다. 변환기의 변형 좌표에서 변위를 빼고 저장해 선택 프레임 뷰어의 1배 변형을 복원합니다. 원본 ID가 없는 보조 항목에는 VTU 행을 구분할 ID를 부여하고 원본 값은 별도 배열에 보존합니다. 판독 실패 시 원본과 경고가 남습니다. 결과 탭은 원본 파일명만 보이며 DAT 표의 최대 높이를 168로 늘렸습니다.
- 이 후보의 범위는 Phase 1 원클릭 런처, 프로젝트 화면과 애니메이션 프레임입니다. T01 시계열 GUI, RP 연계, Windows 배포 설치 프로그램은 기존 계획에서 추적합니다.
- Windows에서 한글과 공백을 포함한 별도 경로로 최초 설치, 환경 재사용, PySide6 누락 복구, 강제 재설치 후 기존 레지스트리 보존을 확인했습니다. 외부 인장 쿠폰은 복사본의 `/RUN` 말미 구분자만 기존 입력 검사 형식에 맞춰 계산했습니다. 프로젝트를 재열어 A005의 4.00009 ms, 절점 920개, 최대 변위 3.00007 mm와 1배 뷰어 좌표를 기존 변환 결과와 대조했습니다. DAT 다중 행 화면은 별도의 표시용 입력으로 캡처했습니다.

## 실행할 전체 개발 순서 — 2026-11-12 재개정

[전체 개발 계획](docs/review/2026-10-23-codex-improvement-plan.md#execution-order)과 [실행 작업표](docs/specs/cae-research/IMPLEMENTATION_TASKS_ko.md#whole-backlog)에 기존 미완료와 신규 연구를 함께 배치했습니다. 초기 착수 3건(`D01`, `D02`, `D03`)에 이어, 1단계 완료 트랙인 재료 연구(`D04`·`D05`·`D06`·`D07`), 후처리·변환 소유권(`D10`·`D11`), 팀 운영 프리셋(`Orchestrator Neon + Hydrogen/Neon`)을 통합했습니다. 문서 수정이나 오프스크린 검사만으로 N분류·물리 Windows 인수를 완료 처리하지 않으며, 실제 미확인 범위와 후속 트랙(`D08`/`D09`/`D32`, `caelab-prep` `D23`/`D25`/`D19`)은 그대로 분리 유지합니다.

## 1단계 통합 현황 (D04–D07 · D10–D11 · 팀 프리셋) — 2026-11-21 통합

1. **`D04`–`D07` (`caelab-workbench`) — 재료 동정 서비스(`CORE02`), `B-VIS-TRS-1`, 영속 저장(`STORE01`), 독립 연구 창(`MaterialStudyWindow`)**
   - **구현**: `caelab/materials/experiments.py`, `registry.py`, `residuals.py`, `evaluator.py`, `service.py`(`CalibrationStudyService`), `caelab/materials/adapters/prony_trs.py`(`pyvisco==2.1.3` 기반 2-term Prony + WLF), `apps/workbench_qt/material_study.py`(`MaterialStudyWindow`), `pyproject.toml`(`pyvisco==2.1.3` 선택 의존성)을 구현했습니다.
   - **검증 및 미확인 경계**: `pytest`(`tests/test_material_contracts.py`, `test_material_prony_trs.py`, `test_material_service.py`, `test_material_study_gui.py`) 및 `QT_QPA_PLATFORM=offscreen` 통합 회귀와 독립 QA를 통과했습니다. 물리 Windows 데스크톱 실화면 확인과 `D32` 전체 E2E 연동은 후속 범위로 남깁니다.

2. **`D10`–`D11` (`caelab-workbench`) — `JobManager` 변환 소유권 및 `OC-ANIM-1`/`OC-TH4-1`/VTU 수치 판독**
   - **구현**: `caelab/jobs.py`, `caelab/workbench.py`, `caelab/native/converters.py`, `operations.py`, `result_adapters.py`, `run_store.py`, `input_snapshot.py`, `windows_gate.py` 및 `caelab/result_readers/opencourant_history.py`(`OC-TH4-1`), `vtk_fields.py`(`OC-ANIM-1`/VTU)를 구현했습니다.
   - **검증 및 미확인 경계**: `tests/test_postprocessing_readers.py` 및 통합 회귀와 독립 QA를 통과했습니다. 실제 Windows 데스크톱 RP 실화면·모두 통합 후 전체 회귀 검증은 후속 단계로 남깁니다.

3. **팀 프리셋 문서 동기화** (`.agents/skills/caelab-team-hybrid-codex/SKILL.md`, `.agents/skills/caelab-team-native/SKILL.md`, `docs/GEMINI_LEAD_METHODOLOGY.md`)
   - Orchestrator Neon + Gemini 4 Hydrogen / Neon + Codex CLI(`gpt-6.2-sol` / `gpt-6.2-astra`) 운영 기준으로 갱신했습니다.

- **Workbench 1단계 통합 브랜치 검증 (`QT_QPA_PLATFORM=offscreen`)**: `test_material_contracts.py`, `test_material_prony_trs.py`, `test_material_service.py`, `test_material_study_gui.py`, `test_postprocessing_readers.py`, `test_program_boundaries.py` 실행 결과 **`282 passed` (383.39s)**, `check_handoff.py` exit `0`, `scripts/check_doc_sync.py --mode pre-push` 통과.

## 초기 착수 3건 통합 현황 (D01 · D02 · D03) — 2026-11-18 구현·독립 QA·통합

1. **`D01` (`caelab-workbench`) — 전문가 창의 프레임·검증 상태 수정** (`apps/workbench_qt/expert_window.py`, `apps/workbench_qt/native_analysis.py`, `tests/test_expert_window.py`, `tests/test_native_analysis_expert_bridge.py`)
   - **구현**: CLI `--frame-index` 및 `ExpertWindow(requested_frame_index=...)`에서 0-based `frame_index == 0`을 누락 없이 전달·보존하고, `NativeAnalysisWindow.request_expert_debate` 핸드오프와 `capture_run`의 1-based `프레임 N` 라벨을 통일했습니다. 요청 프레임이 실행 결과에 없을 때는 경고 배지(`capture_missing_hint`)와 한국어 버튼(`가져오기`/`취소`)으로 명시 안내·차단하며, `source_kind='manual'` 수동 파일·다른 실행·프레임 차이를 구분해 표시합니다. `_unit_summary_tag()`로 단위 출처를 구분하고 `단위 미확인` 중복 출력을 제거했으며, 무결성 검증 중/실패(`ok=False`) 시 전송 차단·`[다시 확인]` 버튼(`reverify_assets_button`)·동적 툴팁·`wait_label` 한 줄 표시·`_sync_composer_layout()` 및 늦은 비동기 응답 토큰 격리를 구현했습니다.
   - **검증 및 미확인 경계**: `qa-chief-reviewer` 코드·회귀 테스트 재감사 PASS 및 `qa-cae-user-expert` 1440×900(오프스크린, Malgun Gothic 로드) 캡처 3종·UX 재검토·반론 토의 PASS를 받았습니다. 물리 Windows 데스크톱 실화면 확인(`#45`)은 실행 작업표 계획대로 `D33` 단계의 미확인 과제로 남깁니다.

2. **`D02` (`caelab-workbench`) — 시험·결과·단위의 공통 자료 구현 (`CORE01`)** (`caelab/artifact_refs.py`, `caelab/materials/__init__.py`, `caelab/materials/units.py`, `caelab/materials/contracts.py`, `tests/test_material_contracts.py`)
   - **구현**: GUI·VTK·솔버 비의존(`PySide6`/`vtk`/솔버 미임포트) 순수 계약·단위 계층을 구축했습니다. `caelab/artifact_refs.py`와 함께 `parse_material_unit`, `validate_unit_string`, `convert_values`, `convert_frequency_angular`, `QuantityUnitSpec`, `ModelDescriptorV1`, `ParameterSpec`, `ExperimentSpec`, `ExperimentChannelSpec`, `ScalarResponseSpecV1`, `ExperimentPredictionV1`, `PredictedChannelV1`, `PredictionBundle`, `PredictionBundleV1`, `ComparisonSpec`, `SelectionRecordV1`, `AssessmentResultV1`, `StudySnapshot` 계약을 구현했습니다.
   - **검증 및 미확인 경계**: `qa-chief-reviewer`가 지적한 5건의 결함 수정 후 재감사를 PASS했습니다. 후속 `CalibrationStudyService`·GUI 연결은 `D04`~`D07` 범위입니다.

3. **`D03` (`pikachu444/caelab-prep`, `PREP:N17`) — 숨김·표시 갱신 원자화** (`caelab-prep` PR `#80` → `main` `879088e`)
   - `MeshViewport.set_hidden_parts`, delta-only `_apply_visibility()`, `PrepController._apply_display_state` 일괄 갱신을 반영했고 원격 `main` 신규 클론에서 트리 SHA 일치 및 관련 UI·가시성 회귀 `101 passed, 1 skipped`(`test_egl_render_and_pick_visible_cells`는 Windows EGL 미지원 스킵)로 검증했습니다. 물리 Windows 데스크톱 GUI 확인(`N12`)은 `D33` 범위로 남깁니다.

- **Workbench 통합 브랜치 검증 (`QT_QPA_PLATFORM=offscreen`)**: 12개 회귀 스위트(`test_material_contracts.py`, `test_mdo_variables.py`, `test_mdo_constraints.py`, `test_mdo_imports.py`, `test_native_analysis_expert_bridge.py`, `test_expert_window.py`, `test_native_runs_gui.py`, `test_expert_chat.py`, `test_program_boundaries.py`, `test_expert_view_settings.py`, `test_native_evidence.py`, `test_native_discussions.py`) 실행 결과 **`282 passed, 2 warnings`**(경고 2건은 기존 NumPy 2.5 `vtkmodules/util/numpy_support.py:240` `DeprecationWarning`).

## WT-ASSIST 로컬 수정 후보 (D08 · D09 · D32)

- 전문가 창에서 실행 첨부 없이 이론·문헌을 질문할 수 있습니다. 계산 결과 분석에서 이론 전용 역할을 선택하면 전송을 막습니다. 네이티브 해석 창에서 전달한 자동 초안을 제외한 뒤 이론 질문을 작성할 수 있습니다. 기존 v1 대화를 열어 보기만 하면 원본을 보존하며, 첫 저장은 읽은 원본의 해시를 확인하고 같은 바이트의 백업을 남깁니다. 저장된 요청 문맥과 도구 기록은 다시 열 때 무결성을 확인합니다.
- 한국어·영어 문헌 검색은 원질문의 조건과 수식을 보존합니다. 오프라인 코퍼스는 고정 원문의 판본·구간·해시를 인용에 기록하고 인덱스 바이트, 벡터, 라이선스 고지 파일을 검증합니다. 의미 평가와 해당 원문에 연결된 승인 기록이 있어야 검색 근거를 충분하다고 판정합니다.
- D32는 합성 CAD/PMX/INP/FRD/DAT 자료로 프로그램 연결과 실행 인자, 입력 변경에 따른 기존 결과 무효화, 재출력·재실행·재열기, MDO 스터디 복사를 확인합니다. Windows의 실제 외부 프로그램 구동과 다분야 연성 해석은 별도 범위입니다.

2차 수정에서는 첨부 선택을 취소한 v1 문서를 보존하고, 편집된 자동 초안도 이론 질문에 들어가지 않게 합니다. 실제 조회한 색인 개정·해시를 요청 자료에 저장하고 출처가 손상된 발언을 다음 질문 문맥에서 제외합니다. 프로젝트 복사도 요청 자료와 추적 파일을 검사합니다.

코퍼스 CLI는 벡터를 검증하는 `--with-vectors`와 어휘 전용 `--no-vectors`를 지원합니다. 벡터 색인은 `vector_meta.json`이 필요하므로 이전 빌더로 만든 색인은 다시 생성해야 합니다. 출처 검토나 추출 검증이 끝나지 않은 원문은 검증 제한을 표시합니다. D32는 실제 VTU 판독값과 두 보조 창의 이력을 합성 자료로 확인합니다.

3차 수정에서는 이론 범위로 바꿀 때 자동으로 채워진 해석 질문 칸을 비웁니다. 전문가 요청은 공급자 호출 전에 검색 색인과 근거 파일을 확정해 대화 파일에 저장합니다. 재열기와 복사는 요청 스키마, 사례 근거, 종료 이벤트를 검증합니다. 코퍼스는 인용문을 동봉 원문과 대조하고 라이선스 고지를 해시로 검증합니다. 검증 전용 CLI는 파일을 쓰지 않습니다.

D32는 POST의 고정 커밋 `6e2b357`에 포함된 변환기와 결과 판독기를 사용합니다. 합성 사면체에서 불변 CalculiX 입력 스냅숏부터 변환 기록과 노드별 수치까지 확인합니다. MDO는 INCLUDE를 펼친 순서에 따라 활성 카드를 판단하고 후보 덱의 연결성이 바뀌면 실행을 거절합니다.

4차 수정에서는 재열기·대화 이력·복사 전에 공급자에게 제공한 근거 목록과 해시를 대조합니다. 색인 로딩은 요청 제한 시간에 포함됩니다. 문헌 검증은 인용 페이지 범위와 재배포하지 않는 자료 조각의 해시를 확인합니다. 여러 솔버나 판본을 비교하는 질문은 각 조건에 맞는 후보를 따로 검증합니다.

5차 수정에서는 시작 문맥의 해시를 공급자 호출부터 기록 완료까지 유지하고, 색인 로딩 중 취소나 시간 초과에 응답합니다. 판본은 해당 솔버에 연결해 검색과 인용을 검증합니다. PDF 인용은 실제 페이지의 텍스트 범위와 대조합니다. 재배포하지 않는 자료의 인용 위치까지 검증하려면 기존 색인을 원본으로 다시 생성해야 합니다.

6차 수정에서는 취소되거나 시간이 지난 검색이 다음 임베딩 요청을 시작하거나 색인을 캐시에 저장하지 않도록 합니다. 검색 판정은 추적 형식, 필수 조건, 후보 식별자를 확인합니다. 여러 페이지의 PDF 자료는 인용 구간을 해당 페이지와 대조합니다. 재배포하지 않는 자료의 기존 색인은 제목과 페이지 경계까지 확인할 수 있도록 원본에서 다시 생성해야 합니다.

7차 수정에서는 임베딩 작업자가 취소 신호를 직접 확인하고 호출에 남은 시간만 사용합니다. 저장된 검색 추적과 공급자 응답의 인용을 같은 규칙으로 검증하며, PDF 페이지와 문서의 절 경로를 후보와 대조합니다. 검색은 절점 번호와 솔버 판본을 구분하고, MDO는 별표 사이에 공백이 있는 CalculiX 주석도 원문 그대로 보존합니다.

8차 수정에서는 검색 추적의 종료 여부를 확인하고, 판정에 사용한 후보와 인용 구간을 기록된 선택·검토 결과와 대조합니다. 여러 페이지를 인용하면 양 끝의 페이지를 각각 확인하며, 절·그림·식 번호를 솔버 판본으로 해석하지 않습니다. CalculiX 정적 해석 카드 뒤에 공백을 포함한 주석이 있어도 MDO는 해석 시간 행을 검사합니다.

9차 수정에서는 검색 중 인용한 문장이 최종 검토에서 선택한 인용을 대신할 수 없도록 하고, 후보를 하나만 선택한 기록도 판정에 적용합니다. 추적은 결과 단계로 끝나야 하며, 후보 목록의 순위 변경은 허용합니다. 여러 절 번호를 나열하거나 범위로 적어도 솔버 판본 필터가 생기지 않습니다.

10차 수정에서는 마지막 검토에 기록된 인용을 사용하고, 검색 추적 안에 중첩된 후보 선택과 단계 순서도 검증합니다. 절 번호를 앰퍼샌드로 연결해 질문해도 해당 솔버의 문헌 검색에 판본 필터가 생기지 않습니다.

11차 수정에서는 최종 인용을 요약에서 반복해도 각 요구사항에 연결된 근거를 보존합니다. 중첩된 검색 추적은 JSON 키 순서와 관계없이 이력을 먼저 읽고 최종 응답을 적용합니다. 중간 검토의 후보는 이후 완료 응답으로 갱신되며, 절 번호를 `vs` 또는 `versus`로 비교해도 솔버 판본 필터가 생기지 않습니다.

12차 수정에서는 완료 이벤트와 추적 최상위의 요약이 같은 인용을 반복해도 응답의 요구사항별 근거를 보존합니다. 검색 이력과 선택 결과에 기록된 후보 제한도 최종 인용을 검증할 때 적용합니다.

13차 수정에서는 완료 이벤트의 요약이 인용을 반복하거나 추가해도 내부 응답의 후보 제한을 적용합니다. 검색 추적에 단계와 종류가 모두 기록되어 있으면 명시된 단계로 후보 선택과 검토를 구분합니다.

14차 수정에서는 검색 추적의 단계 목록과 중첩 기록에 명시된 단계 이름을 검증합니다. 상위 요약이 인용을 추가하거나 후보를 지정해도 내부 검토의 요구사항별 근거와 후보 제한을 적용합니다. 별도의 최종 검토가 후보만 지정하면 앞선 검토의 인용과 요구사항 검사를 대체합니다.

15차 수정에서는 검토가 후보 선택 단계의 인용을 대체한 뒤 최종 검토가 후보만 지정해도 이전 선택 단계의 인용과 검사를 다시 적용하지 않습니다. 검토에서 인용을 제공한 적이 없으면 선택 단계의 근거를 계속 확인합니다.

16차 수정에서는 빈 인용 목록이 최종 검토에 남아 있으면 근거를 승인하지 않습니다. 이후 검토가 후보만 지정하면 선택 단계의 근거를 다시 확인하며, 실제 인용으로 검토가 완료된 뒤 새 선택 근거가 기록되면 그 근거부터 확인합니다.

17차 수정에서는 새 선택 근거가 기록되면 이전 검토의 인용, 요구사항 검사, 후보 제한을 지웁니다. 중첩된 완료 기록은 새 선택 근거와 완료 후보를 함께 확인하며, 이후 검토가 인용을 제공하면 그 검토를 적용합니다.

18차 수정에서는 내부 검토를 감싸는 요약과 빈 선택 기록이 검토 결과를 지우지 않습니다. 별도의 선택 단계에서 실제 인용이나 요구사항 검사를 기록하면 이전 검토와 이전 선택 근거를 대체합니다.

19차 수정에서는 검색과 후보 선택 기록의 요약이 자체 이력의 검토를 이어받습니다. 요약에 명시된 인용 목록으로 허용 범위를 갱신하며, 요약이 요구사항 검사나 검토 후보를 생략하면 이력에 기록된 제한을 적용합니다.

22차 수정에서는 같은 이력을 요약하는 기록이 여러 개여도 인용과 후보 제한을 함께 적용합니다. 후속 요약에 빈 인용 목록이 있으면 근거를 승인하지 않으며, 공통 이력에 검토가 없으면 최종 응답이 중간 검토를 대체합니다.

23차 수정에서는 요약에 인용이 포함된 후보 선택 기록이 반복되어도 공통 검토 이력을 이어받습니다. 후속 요약의 빈 인용 목록과 앞선 요약의 후보 제한을 적용하며, 새 검색 회차의 후보 선택은 이전 검토를 초기화합니다.

24차 수정에서는 요약이 후보 선택까지만 다시 기록해도 기존 검토의 요구사항별 근거와 후보 제한을 유지합니다. 후속 요약에 인용이 추가되어도 기존 요구사항과 근거의 연결을 검증합니다.

25차 수정에서는 요약에서 반복한 검색 이력을 다시 적용하지 않습니다. 요약에 후속 검색 회차가 포함되면 새 후보 선택과 검토를 적용하고, 변경된 인용과 요구사항 검사는 다시 검증합니다.

26차 수정에서는 다시 기록된 검토가 기존 요구사항과 근거의 연결을 바꾸면 근거를 승인하지 않습니다. 완료된 회차와 같은 검색 및 후보 선택이 이후 회차에 나타나도 새로운 검토 흐름으로 처리합니다.

27차 수정에서는 검색 후 후보 ID만 지정한 새 회차도 검토가 기록되면 이전 회차의 근거를 갱신합니다. 이력을 다시 기록하면서 인용이 충돌하면 후속 요약에도 좁혀진 인용 범위를 적용합니다. 일반 최종 응답은 중간 검토의 인용을 대체할 수 있습니다.

28차 수정에서는 일부 검색 단계가 생략된 반복 기록도 기존 이력과 대조합니다. 다시 기록된 검색 응답이 요구사항별 근거를 바꾸면 판정을 거부하며, 기존 검토를 인용만으로 요약할 때는 요구사항별 근거를 유지합니다.

29차 수정에서는 종료 단계 이름이 달라도 같은 검색 이력을 대조합니다. 인용만 추가한 종료 기록은 기존 요구사항 검사를 유지하며, 새 검색 회차의 응답이 요구사항별 근거를 제시하면 해당 근거를 적용합니다.

30차 수정에서는 새 검토가 어느 후보 선택 기록에 이어지는지 확인합니다. 인용만 추가한 요약은 기존 후보 제한을 유지하고, 같은 검색 회차의 응답에 요구사항별 검사가 기록되면 새 검토를 적용합니다.

31차 수정에서는 중첩된 검색 이력도 원래 기록과 대조합니다. 요약만으로 기존 후보 제한이나 인용 충돌을 지울 수 없으며, 새 회차의 선택과 검토가 중첩 기록에 있어도 같은 회차의 근거로 연결합니다.

32차 수정에서는 중첩 이력을 해당 검색 기록의 식별 정보와 함께 비교합니다. 이전 검토를 바꾼 재생 기록은 새 검토로 인정하지 않으며, 새 회차의 요구사항별 검사가 후보를 명시하면 별도 후보 목록 없이도 검토를 적용합니다.

33차 수정에서는 검색 단계와 이벤트 ID로 중첩 이력을 대조합니다. 같은 검색의 축약 기록은 기존 검토를 보존하며, 새 검색 회차는 이어서 검토합니다. 검토가 응답 아래에 있어도 그 응답을 감싼 이벤트 ID로 이전 검토와 대조합니다.

34차 수정에서는 상태 갱신이나 중복 ID가 있어도 같은 기록을 알아보고, ID가 없는 검색은 질의 내용으로 구분합니다. 종료 기록의 ID는 중첩 검토에도 적용하며, 축약된 이력 뒤에 별도 기록으로 묶인 새 검색 회차도 검토합니다.

35차 수정에서는 반복 기록을 건너뛰기 전에 원본 검색 이력 전체를 검증합니다. 검토 이벤트 ID는 회차가 바뀌어도 유지하고, 응답에 포함된 새 회차는 이전 이벤트 ID를 재사용하지 않고 실제 검색을 실행한 기록이 있을 때 적용합니다.

36차 수정에서는 이전 검토의 인용과 요구사항별 검사를 이벤트 ID에 연결해 보존합니다. 같은 검토를 다시 보내면 현재 회차의 근거를 유지하고, 내용이 바뀌면 거부합니다. 새 검색 회차가 이전 이력을 그대로 포함하면 반복 부분을 제외하고 새 검색을 확인합니다.

37차 수정에서는 검색·선택의 결과 필드에도 원래 이벤트 ID를 적용하고, 검토 이벤트별 인용·후보·요구사항 검사를 기록된 순서대로 대조합니다. 이전 이력의 변경을 거부하며, 새 회차는 그대로 반복된 이력 뒤에 실제 검색으로 시작할 때 적용합니다.

38차 수정에서는 종료 기록과 하위 검토가 같은 이벤트 ID를 사용해도 검토 근거를 적용하며, 마지막 검토가 빠진 종료 기록의 반복은 거부합니다. 새 준비 단계나 중첩 검색 기록을 거쳐 실제 검색이 시작되는 경우도 새 회차로 인정합니다.

39차 수정에서는 다시 제출된 검토에 포함된 검색과 선택이 현재 회차의 결론을 바꾸지 않도록 합니다. 종료 기록의 중첩 이력은 각 필드와 순서를 대조하며, 근거가 없는 준비 단계는 건너뛰되 하위 검토가 바뀐 경우는 거부합니다. 중첩 검색에 인용 요약이 있어도 새 검색 회차를 확인합니다.

40차 수정에서는 같은 이벤트 ID로 다시 제출된 선택과 검토를 원래 이력의 필드·단계·근거와 대조합니다. 같은 요구사항에 대한 상충하는 검사를 거부하며, 준비 기록에 포함된 검색도 새 회차의 시작으로 인식합니다.

46차 수정에서는 중간 인용 평가 뒤에 최종 응답을 적용하고, 후보 선택에 딸린 중첩 인용 요약의 제한을 유지합니다. 반복된 검토 이력은 처음 기록할 때와 같은 방식으로 처리하며, 검색 문구·단계·하위 응답 ID의 변경을 검증합니다. 공백으로만 된 질문이나 이벤트 ID는 새 검색 회차의 근거로 사용하지 않습니다.

47차 수정에서는 중첩 후보 선택의 인용 제한을 목록 형태의 요약에도 적용하고, 최종 응답을 다른 보고서 뒤에 처리합니다. 반복 검토에서 중간 결과의 삭제·이동이나 검색 문구 변경은 검증 오류로 처리합니다. 동일한 이벤트 ID 별칭과 부모·자식이 공유하는 ID를 유지한 최종 요약은 허용합니다.

48차 수정에서는 중복 이력을 재검증에만 사용합니다. 후보 선택 이력만 담은 응답에도 빈 인용 요약을 적용합니다. 검색 회차는 실제 검색을 실행한 질의로 구분하고, 재검증 시 중간 판정과 소유자 ID 집합, 중첩 검색의 문구·입력값을 대조합니다.

49차 수정에서는 응답 이력 안의 검토 근거를 인용 요약보다 우선 적용합니다. 이미 실행한 질의는 기존 회차에 속하며, 검색 결과 필드의 변경도 재검증에서 확인합니다. 최종 응답만 다시 제출하는 경우에도 원래 완료 기록의 ID 집합을 대조합니다.

50차 수정에서는 후보 선택에 속한 근거와 새 검색으로 대체된 검토를 구분해 인용 요약의 적용 순서를 정합니다. 검색 응답에 기록된 질의와 검색을 감싸는 검색 단계도 재검증에 포함합니다. 최종 응답을 다시 제출하면 하위 응답의 근거와 상위 완료 기록의 인용·ID를 함께 대조합니다.

51차 수정에서는 응답 이력을 순서대로 읽어 후보 ID만 고른 단계와 중첩 검토의 근거를 보존합니다. 후속 검색 제안과 실행 질의를 구분하며, retrieval 기록의 질의도 재검증합니다. 최종 응답만 제출하면 기록된 하위 근거를 대조하고, 상위 기록과 함께 제출하면 양쪽 근거를 모두 확인합니다.

52차 수정에서는 최종 응답을 다시 제출해도 상위 검토의 후보·검사 제한을 적용합니다. 빈 후보 선택 근거 뒤에도 기존 검토를 유지하고, 후보 선택 보고서에 포함된 검토 이력을 읽습니다. 재검증에서는 검색 자식 기록과 검토 단계까지 대조하고, 평가에 적힌 질의는 실행된 검색 질의와 구분합니다.

53차 수정에서는 최종 응답을 하나로 합쳐 다시 제출할 때 상위·하위 검토에서 일치하는 근거와 후보 제한을 대조합니다. 인용이나 검사가 없는 후보 선택 뒤에도 기존 검토를 유지합니다. 평가 응답에 중첩된 질의를 실행 질의와 구분하고, 식별자가 있는 이력에서는 근거가 없는 단계도 대조합니다.

54차 수정에서는 종료 표지가 있어도 마지막 하위 검토를 찾아 검사를 보존하고, 상위 기록의 더 좁은 후보 제한을 재응답에 적용합니다. 새 검색 뒤의 평가와 종료 표지를 구분하며, 실행 단계가 있는 검색만 실행 질의로 처리합니다. 식별자가 있는 이력에서는 근거를 담은 단계의 종류도 대조합니다.

55차 수정에서는 빈 평가 뒤에도 직전 검토를 유지하고, 새 검색 뒤 후보 제한만 담은 응답은 검토 갱신으로 처리합니다. 최종 응답을 합쳐 다시 제출할 때 적용 중인 하위 검토의 인용·검사·후보 제한이 빠지면 거절합니다. 평가와 결정에 적힌 질의는 실행 질의에서 제외하며, 중첩 단계 목록을 가진 이벤트의 종류를 대조하고 요구사항 검사 행은 ID로 비교합니다.

56차 수정에서는 응답 안에 중첩된 후보 제한을 검토에 반영하고, 후보 선택이나 요약 뒤에도 유효한 검토는 응답을 합쳐 다시 제출할 때 보존합니다. 실행 기록이 없는 응답의 질의는 검색 이력에서 제외합니다. 요구사항 검사 안의 인용 구간과 후보 ID는 순서와 관계없이 대조하며, 검색에서 반환한 후보 순위와 이벤트 순서는 기록대로 확인합니다.

57차 수정에서는 검색 응답에 담긴 후보 목록이 기존 검토를 초기화하지 않도록 했습니다. 응답을 합쳐 다시 제출할 때 새 검색과 근거가 있는 선택으로 대체된 검토는 제외하고, 같은 회차에 남아 있는 후보 제한은 확인합니다. 응답 컨테이너에 붙인 질의와 실제 검색 단계에서 실행한 질의를 구분하며, 후보 선택의 인용 목록은 순서와 관계없이 대조합니다.

58차 수정에서는 응답을 합쳐 다시 제출할 때 최종 검토나 인용이 있는 후보 선택으로 대체된 근거는 제외하고, 검색만 수행한 회차에서는 기존 후보 제한을 유지합니다. 검색 결과에 포함된 검사와 질의 표시는 별도 검토나 실행 검색으로 집계하지 않습니다. 완료된 `steps`와 `events`에는 같은 순서 검사를 적용하며, 상위 이력에 포함된 짧은 후보 선택 기록도 계속 읽습니다.

59차 수정에서는 검토 이력을 합쳐 다시 제출할 때 최초 평가에서 대체되거나 초기화된 근거를 기준으로 재검증합니다. 같은 선택 이벤트가 반복되어도 유효한 후보 제한을 확인하며, 실제 검색의 결과 보고서에 담긴 `steps`는 그 검색의 연속으로 검증합니다.

60차 수정에서는 보고서에 명시한 단계에 따라 검색 범위를 시작하거나 끝냅니다. 반복 이벤트는 전체 이력을 대조할 때 보존하되, 근거를 합쳐 다시 제출할 때는 최초 평가에서 적용된 근거와 최종 검토가 대체한 범위를 기준으로 검증합니다.

61차 수정에서는 단계가 없는 중첩 보고서에도 실행 검색의 범위를 이어 적용합니다. 근거를 합쳐 다시 제출할 때는 식별자가 있는 반복 이벤트와 복사된 이력에서 적용되지 않은 근거를 제외하고, 마지막으로 유효한 근거를 대조합니다.

62차 수정에서는 상위 인용 요약이 하위 보고서에서 제외한 근거를 다시 허용하지 않습니다. 근거를 합쳐 다시 제출할 때 상위 기록에 인용이 없어도 유효한 후보 제한을 확인하며, 여러 하위 기록에 나뉜 인용·검사·후보 범위를 함께 대조합니다.

63차 수정에서는 목록이나 하위 보고서에 담긴 최종 응답을 해당 중간 평가와 연결하고, 완료된 보고서에서 제외한 인용은 상위 요약에서도 제외합니다. 상위 인용이 없는 이력도 합쳐 다시 제출할 수 있으며, 후보 선택 제한과 독립 검토 식별자는 재검증에 반영합니다.

64차 수정에서는 식별자가 있거나 목록으로 감싼 최종 응답의 인용과 최상위 `result`·`output`의 인용 및 검사 근거를 검토에 반영했습니다. 당시 재현 사례에서 요약 재제출 시 후보 선택 제한과 중첩 검토의 독립 식별자를 확인했습니다.

65차 수정에서는 바깥 완료 보고서가 안쪽 보고서의 중간 평가 연결을 덮어쓰지 않도록 했습니다. 최상위 `result`와 `output`의 후보 제한을 적용하고, 하위 검토 이력이 있는 선택 단계의 후보 제한도 요약 재제출 시 확인합니다. 각 동작을 `events`와 `steps`, 메모리와 저장 파일에서 불러온 평가로 검사합니다.

66차 수정에서는 당시 재현한 중첩 응답이 범위 안의 중간 평가 인용을 갱신하도록 했습니다. `candidate_id`와 `candidate_ids`의 교집합을 적용하고, 검색 단계의 `selected_chunk_ids`도 요약 재제출 시 확인했습니다.

67차 수정에서는 당시 재현한 중첩 완료 보고서에서 최종 응답에 앞선 중간 인용과 검사를 처리하고, 형제 인용 보고서 앞의 후보 교집합을 확인했습니다.

68차 수정에서는 당시 재현한 감싼 결정과 바깥 선택의 인용 제한을 확인하고, 같은 식별자를 가진 최종 응답과 형제 중간 평가의 교체 범위를 바로잡았습니다.

69차 수정에서는 당시 재현한 결정 하위 보고서의 인용 제한과, 응답으로 다시 제출한 요약에서 빠진 후보·인용·검토 제한을 검사했습니다.

70차 수정에서는 당시 재현한 목록으로 감싼 결정의 인용과 형제 보고서의 요구사항별 검사를 반영했습니다. 새 검색 회차를 판별할 때 준비 단계와 실제 검색을 구분했습니다. 기존 제한을 보존하는 상위 요약에서 중복 하위 보고서를 생략하는 경우를 확인했습니다.

71차 수정에서는 `decision` 필드가 암시하는 결정 경계를 보존하고, 검토나 결정이 닫히면 이전 검색 표시를 지웁니다. 하위 검색의 단순 완료 표시 뒤에 후보 선택이 이어질 수 있으므로 이때는 검색 표시를 유지합니다. 새 회차가 열리지 않은 경우에는 요약을 다시 제출할 때도 후보 선택의 인용과 요구사항별 검사를 대조합니다. `events`와 `steps`, 메모리와 저장 평가의 집중 검사 28건으로 이 동작을 확인했습니다.

## TRACK-3 MDO × 내장 SciPy PDE 솔버 폐루프 — 2026-11-10 구현 (2026-11-17 main 리베이스·통합)

기준 SHA는 `1c1cacb`(리베이스 대상 `b82e445`), 작업 브랜치는 `feature/wb-mdo-pde-closed-loop`입니다.
`caelab.mdo.SciPyPDEEvaluator`는 외부 솔버·GUI 없이 기존 `solve_poisson_2d`를 사용합니다.
`variable_mapping`으로 확산계수·소스·균일/면별 Dirichlet·면별 Neumann·영역 크기·격자를 연결하고,
`__call__`은 `StudyManager`, `evaluate_batch`는 `optimize`의 요청 ID별 관측 계약을 따릅니다.
응답은 `max_temp`, `min_temp`, `mean_temp`(절점 산술평균), `max_flux`(절점 열유속 크기 최댓값)와
`max_u`, `min_u`, `mean_u` 별칭이며 단위는 호출자가 일관되게 정합니다.
비양수 k·NaN/Inf·솔버 예외는 가짜 수치로 바꾸지 않고 배치에서 빈 응답·`valid=False`·실패 이유로,
StudyManager에서는 `FAILED`·`NOT_ASSESSED`로 보존하여 Pareto 후보에서 제외합니다.

실제 SciPy 호출 기반 신규 테스트는 LHS 12점 → 해석 → 목적 2개·온도 상한 제약 → Pareto 선정과
NSGA-II 20회 평가를 검사합니다. 같은 환경·seed 42로 전체 흐름을 재실행해 설계점·응답·목적값·
Pareto/선택 ID의 정확한 재현성을 비교합니다. 온도의 q/k 비례·열유속의 k 독립성 및 혼합 경계의
해석해도 검사하며 mock은 사용하지 않습니다. 공개 export는 평가기 사용 시 불러오므로
기존 MDO 기본 계약을 SciPy 등 선택 의존성 없이 import하는 경계를 유지합니다.

Windows Python 3.13.5·NumPy 2.5.2·SciPy 1.18.0·pymoo 0.6.2에서 지정 신규+SciPy PDE 검사는
**33 passed**, 선택 의존성 import 검사까지 포함하면 **34 passed**입니다. MDO 전체 회귀는
**368 passed, 2 skipped, 268 warnings / 572.42초**입니다(skip 2건은 기존 CalculiX 실행 파일 부재).
MDO Studio GUI 연결 및 실화면 UX 감수는 별도 후속 아이템 대상입니다.

## 기존 개발 계획과 새 명세의 연결 — 2026-11-12

이번 갱신은 기존 계획과 새 12개 작업의 부모 항목·재사용분·추가 구현·선행·완료 기준을 연결한 **문서 변경**이다. 새 제품 기능 12개는 모두 구현 예정이며 문서 병합으로 구현 진도를 올리지 않는다. 세부 작업의 현재 배정은 미정이고 달력 날짜도 아직 없다.

[기존 전체 계획](docs/review/2026-10-23-codex-improvement-plan.md#plan-integration)에서 WB P1–P7/WBS/AC와 Prep G/P/N의 관계, #45 잔여 승계, 공통 파일 담당 경계, 분야별 병렬 순서와 전체 인수를 확인한다. [작업표](docs/specs/cae-research/IMPLEMENTATION_TASKS_ko.md)는 그 세부 구현이다. 현재 코드·검증·실패 기록은 아래 상태를 유지한다. 첫 모델 성공과 11개 프로필, 새 기능 전체와 기존 두 제품의 전체 완료를 구분한다.

별도 간트 원본은 확보하지 못했다. 과거 존재·열람 기록은 보존하고, 날짜를 임의 복원하지 않은 현재의 의존 단계표를 기존 계획에 반영했다. 실제 Windows·새 설치와 기존 독립 입력/접촉/비선형 등 남은 조건도 유지한다.


## 2026-11-12 전체 재료 연구·자문·후처리 구현 명세 갱신

재료 모델링과 계수 동정, 전문가 자문과 별도 검토, OpenCourantRP 후처리를 어떻게 개발할지 정리했다. [사용자용 현황](docs/specs/cae-research/USER_PROGRESS_ko.md)에는 무엇을 했고 무엇이 남았는지 설명하고, [개발 안내](docs/specs/cae-research/README.md)와 [작업표](docs/specs/cae-research/IMPLEMENTATION_TASKS_ko.md)에는 구현할 파일과 순서, 완료 확인 방법을 연결했다.

이번에 마친 일은 조사와 개발 명세 작성, 일부 계산 방법의 시험, 계획과 현황의 갱신이다. 새 재료 연구 화면, 실제 AI의 문헌·결과 조회와 답변 검토, 열린 Prep 모델에 여러 계수를 한 번에 적용하는 기능, RP 자동 연결과 Windows 전체 사용 과정을 구현한 상태는 아니다.

[실제 재실행](https://github.com/pikachu444/caelab-workbench/actions/runs/43140439077)에서는 공식 Linux용 OpenCourant로 LAW33 Ka1의 작은 모델을 두 시간간격으로 계산해 비교했다. 점탄성 계산과 기존 최적화 도구의 연결, 계수 동정에 쓰지 않은 곡선과의 비교, 압축성 초탄성 모델의 수치해와 제약조건 처리도 검사했다. 이 결과가 실제 재료시험이나 전체 제품 사용 과정을 검증한 것은 아니다. NEML을 이용한 계산은 실행 환경을 갖추지 못해 완료하지 못했으며, 종료 코드 `20`을 별도로 기록했다.

앞선 명세 작성은 작성자 4명과 독립 검토자 2명이 문제를 지적하고 수정본을 다시 확인하는 방식으로 진행했다. 작업 환경이 끊기기 전의 토론 17개 항목과 결과파일 전체는 회수하지 못했다. 회수한 원본, 새로 작성한 파일, 다시 실행한 결과는 [파일별 자료 목록](docs/specs/cae-research/recovery-assets.json)에서 구분한다. 한국어 편집은 그 기록의 사실과 계산 기준을 바꾸지 않고 설명을 고치는 작업이다.

## 사용자 기능 점검 — 2026-11-12

DP와 Xia는 사용자가 든 예시다. 목표는 여러 재료 모델에 대해 계수를 정의하고 시험자료로 동정·최적화하는 기능이다. 특정 예제가 미구현이라고 해서 전체 목표를 그 예제에 한정하지 않는다. 정확한 데이터 형식과 함수, 저장·오류 처리, 작업별 완료 기준은 [전체 구현 명세](docs/specs/spec-cae-research-implementation.md)에 정의한다.

아래 코드 점검의 기준은 Workbench main `1c1cacb85018fd080c42f4d475812669b71cae90`와 Prep `f40bfea307e4c2134cb8c4ae61864b629fda5c60`이다. 날짜별 로컬 실행 기록은 당시 환경과 실패를 남긴 이력이며, 원격 반영 여부와 구분해서 읽어야 한다.

PR93의 CAD 연결, PR95의 컨투어·변형 표시, PR99의 선택 결과에서 전문가 창으로 질문하는 기능, PR100의 SciPy PDE는 main에 병합됐다. [당시 main 자동 검사](https://github.com/pikachu444/caelab-workbench/actions/runs/42567284741)는 Python 3.11·3.12 제품 검사와 실제 CalculiX·OpenCourant 실행의 4개 작업을 통과했다. Ubuntu에서의 성공이 아래 Windows 실패 기록이나 새 Windows 설치 환경에서 남은 검사를 해소한 것은 아니다.

| 사용자가 하려는 일 | 기존 기능과 확인한 범위 | 남은 기능과 확인 |
|---|---|---|
| CAD·전처리·해석·결과를 연결하기 | CAD 문서를 연결하고 Prep의 RAD 입력파일을 전달하는 기능이 있다. CalculiX·OpenCourant의 실행과 로그, 저장 후 다시 열기, CalculiX VTU 결과의 성분·Von Mises 응력·변형 표시를 지원한다. | PrePoMax의 전체 Windows 작업, 새 설치 환경의 사용 과정, RAD 애니메이션 결과의 물리량을 완전히 읽는 기능은 확인을 마치지 않았다. |
| 재료 상수를 찾고 최적화하기 | 기존 최적화 창인 MDO Studio에서 CalculiX INP의 스칼라 값을 바꾸고, 실험계획·대리모델·최적화·실제 재계산을 수행하는 경로가 있다. | 선택한 DP·Xia 모델을 편집하고 여러 시험곡선의 오차를 비교하며 OpenCourant 계산으로 계수를 찾는 새 재료 연구 기능은 없다. 기존 최적화 계산 코드가 있다는 사실과 구분한다. |
| 해석 결과를 바탕으로 전문가와 토론하기 | 독립 전문가 창 `ExpertWindow`가 있다. 선택한 실행과 결과 시점으로 질문 초안을 만들고 자료를 명시적으로 첨부하며, 역할별 자료 제한·AI 연결·대화 저장을 처리한다. | 현재 화면은 선택한 근거자료가 있어야 전송할 수 있다. 결과 없이 시작하는 일반 CAE 이론 질문의 별도 진입점이 필요하다. 이번 검사 환경에는 AI 연결 설정이 없어 새 답변을 검증하지 못했다. |
| 문헌을 찾고 답변을 검토하기 | 솔버별 로컬 검색, 인용 자료 ID 확인, 제안에 첨부한 파일의 변경 여부 검사와 사용자 검토 기능이 있다. | 기본 자료는 CalculiX 요약 노트 7개다. 근거가 충분한지, 원문이 답변의 주장을 지지하는지, 별도 검토자가 답변을 확인하는지, AI가 직접 자료 조회 도구를 호출하는지는 아직 구현하지 않았다. |
| OpenCourantRP로 후처리하기 | 외부 앱을 별도로 실행하고 프로젝트 폴더를 수동으로 여는 경로를 평가했다. | RP 등록과 선택한 해석의 자동 열기, 결과 재등록은 없다. 원 애니메이션 결과를 일부만 읽는 상태도 그대로 남겨 둔다. |

과거 Windows A/B 시험에는 실제 OpenScience의 수렴·재료 답변을 받고 저장 후 다시 연 기록이 있다. 그 과거 실행을 이번 재실행이나 독립 전문가 검토의 완료로 취급하지 않는다.

검색에서는 `calculix` 범위의 Xia 질문이나 관련 없는 이론 질문에 기본 노트를 충분한 자료처럼 `ok`로 반환하는 반례를 확인했다. 검색 순위가 나왔거나 인용 ID가 맞는다는 이유만으로 근거가 충분하거나 공학적으로 타당하다고 표시하면 안 된다.

전문가 첨부 검증 이슈 #45는 여전히 **OPEN**이다. PR82·87의 비동기 처리 분리와 P2 수정은 반영됐지만, 검증 중임을 화면에 표시하는 기능, 닫힌 창에 늦게 도착한 결과의 처리 검사, Windows 확인은 남아 있다.

후속 개발의 담당·순서·완료 조건은 [기존 개선 계획](docs/review/2026-10-23-codex-improvement-plan.md#material-expert-rp-followup)을 따른다. 이 점검으로 위 미구현 기능이나 전체 제품 사용 과정을 완료 처리하지 않는다.

## TRACK-2 내장 SciPy 2D PDE — 2026-11-09 로컬 구현

`feature/wb-scipy-pde-solver`의 기준 `8f709451`에서 구현한 Python API입니다.
`caelab/pde/scipy_solver.py`는 직사각형 T3 요소의 COO→CSR 조립, 정상
Poisson/열전도 `-div(k grad(u))=f`, 비영 Dirichlet lifting·혼합 Neumann,
`spsolve`, 면적 가중 절점 flux, consistent mass와 `eigsh` 고유모드를 제공합니다.
확산·질량계수는 양의 상수이며 순수 Neumann은 지원하지 않습니다.

`caelab/solvers/pde_solver.py`의 `SciPyPDESolver`는 스칼라·flux를 기존
`ResultSet` 배열 모양으로 제공하고 `PDEResultSet.summary()`에서 PDE 의미로 표시합니다.
`reaction_totals.fx/fy`는 메시 의존 절점 flux 단순 합이며 반력·열수지가 아닙니다.
단위는 호출자 선언을 복사하고 추정하지 않습니다. 임의 입력의 오차가 MMS 검증값과
같다고 주장하지 않습니다. [사용법과 필드 의미](README.md#내장-scipy-2d-pde-api)를 따릅니다.

Windows Python 3.13.5·NumPy 2.5.2·SciPy 1.18.0에서 지정 PDE 검사 명령은
**36 passed, 1 skipped**입니다. skip은 기존 FEniCSx 인터프리터 부재입니다.
실제 SciPy MMS의 요소 내부 적분 L2 오차는 16×16에서 `0.0053774901`,
32×32에서 `0.0013504397`(<0.003), 수렴 차수 `1.99350`입니다.
독립 Duffy 적분과 비교하며 비영 Dirichlet·Neumann 부호, flux 평균,
질량 정규화·고유쌍 잔차·입력 거절·ResultSet 형식도 검사했습니다.
독립 CAE 검토자는 같은 staged 소스의 API/화면 경계·flux 합 의미·고유값 해석에
대한 지적 C1–C3를 수정 계약과 실제 구현으로 종결하고 PDE 범위를 수용했습니다.
별도 실제 계산에서도 네 방향 혼합 affine patch와 소스가 있는 포물선 문제의
2차 수렴·혼합 경계 고유값·질량 직교·잔차를 확인했습니다.

전체 제품 회귀는 Qt offscreen·xdist 4 workers/worksteal에서 **5 failed,
1581 passed, 25 skipped, 383 warnings, 1441.44s**, exit 1입니다.
JUnit은 설치기 assertion 실패 3개와 native GUI worker crash 2개로 구분합니다.
설치기 `test_manual_entry_skips_with_reason`, `test_manual_entry_registers_placed_file`,
`test_archive_install_and_idempotency`는 기준 `8f709451`의 임시 Git archive에서도
동일한 세 실패 메시지를 재현했습니다(**3 failed**, 별도 실행).
GUI의 `test_empty_node_delete_needs_no_confirmation_and_cancelled_removal_is_unchanged`와
`test_natural_scene_dock_clamp_restores_user_scroll[end-closed0-restored0]`는 전체 병렬
실행 중 worker 종료로 기록됐고 Windows access violation 로그도 있습니다.
같은 두 테스트의 격리 xdist 4 실행은 기준 소스 **2 passed/25.26s**, 현재 변경본
**2 passed/19.91s**이며, 전체 실행의 crash 원인은 미확정입니다. PDE 변경에는
Qt·환경변수·전역 fixture 변경이나 기존
앱의 새 API 호출이 없지만, 병렬 수집·순서·부하 영향까지 배제한 것은 아닙니다.
전체 회귀를 통과로 표시하지 않습니다. 개별 실행의 통과 수를 합산하지 않습니다.

이 범위는 2D 정상 계산 API이며 3D·시간적분·Workbench 등록·VTU 출력·
`NativeResultView` 연결과 OS 실화면 확인은 포함하지 않습니다. 기존 FEniCSx 코드는
유지합니다. 당시 로컬 확인 뒤 PR100으로 main `1c1cacb`에 반영됐습니다. 위 실행 수치와 미확인 범위는 당시 기록입니다.

문서 기준은 main `54d62f4f1c93f7a6cc220ded13a017cf0f08d8f5`와 그 위에 결합한 native 프레임 표시 `a3ea9bd80bcdbcf192e6236fdd34165cc522515a`·번들 진단 `14a495c1fc861fa50f620ce6c3f817ac9f7f1d33` 소스입니다. 두 단위의 원 QA 판정은 아래에 구분합니다. 문서 합성 시점에는 이 문서를 포함한 통합 후보의 최종 QA·회귀·CI·병합이 미완료였으며, 원격 반영은 해당 후보의 PR·정확 head CI·main tree 확인과 대조해야 합니다. 이 문서는 구현 상태와 확인 범위를 소유합니다. 제품 기준은 [DESIGN](DESIGN.md), 계약은 [ARCHITECTURE](ARCHITECTURE.md), 사용 절차는 [시작 가이드](docs/tutorials/workbench_quickstart.md)를 따릅니다. 날짜별 실행·실패·정정·복구 위치는 [구현 이력](docs/history/implementation-history.md)에서 고정 원문으로 찾습니다.

## TRACK-1-EXPERT-BRIDGE — 2026-11-09 로컬 구현

기준 `8f709451548b3269c055c740be448520f7c61b24`, 브랜치 `feature/wb-expert-bridge`에서 네이티브 해석 창의 **도구 → AI 전문가와 결과 토론… (Ctrl+E)**, 툴바와 로그·결과 아래 버튼을 독립 `ExpertWindow`에 연결합니다. 현재 조회 실행의 실제 solver_id·종료 코드·실행/판독 상태, 기록 시각의 경과 시간, 선택 프레임의 기존 판독 요약·선언 단위, 최근 로그 오류·경고 최대 5줄을 빈 질문에 채웁니다. 미선언 단위를 mm로 가정하거나 미판독 값을 만들지 않습니다. Von Mises 극값을 새로 계산하는 기능은 추가하지 않습니다.

열린 창은 프로젝트·노드·실행·프레임별로 재사용하고 작성 중 질문과 첨부를 보존합니다. 닫힌 창은 폐기 후 다시 생성합니다. 공유 Workbench를 주입받은 전문가 창은 닫을 때 계산 관리자를 종료하지 않으며, 해석 창을 닫을 때 전문가 창의 종료 거절을 존중합니다. 원자료는 전달된 실행 참조를 **계산 결과 가져오기…**에서 확인해 명시적으로 첨부합니다. 창 열기는 첨부·LLM 호출·계산을 시작하지 않습니다. 당시 로컬 확인 뒤 PR99로 main `c9626db`에 반영됐습니다.

작성자 신규 연결 검사 **14 passed**, 신규 연결+기존 전문가 창 검사 **48 passed**를 확인했습니다. 별도 QA도 신규 **14 passed**와 실제 Workbench/JobManager의 공유·단독 창 종료를 offscreen에서 확인하고 맥락 혼선·공유 실행 취소·닫힌 창 타이머 재사용 지적을 종결했습니다. 지정한 `test_native_analysis_expert_bridge.py`·`test_native_runs_gui.py` 조합은 offscreen 진단 실행(`-vv -o faulthandler_timeout=30`)에서 **42 passed / 676.89초**로 정상 종료했습니다. 초기 조합 실행에서 Qt 이벤트 처리 접근 위반이 한 번 있었으나 현재 단독·전체 조합과 별도 QA의 기준 SHA 실행 창 전체 **28 passed / 643.82초**에서 재현되지 않았으며 최초 원인은 미확정입니다. 긴 대기는 현재·기준 모두 기존 테마 갱신과 프로그램 탐색의 `shutil.which()`에서 관측했습니다.

전체 제품 회귀는 `QT_QPA_PLATFORM=offscreen`, `PYTHONUTF8=1`, xdist 4 workers/loadfile로 **3 failed, 1569 passed, 25 skipped, 383 warnings / 1489.75초**, 초기화 오류 0입니다. 실패는 `test_installer.py`의 `test_manual_entry_skips_with_reason`·`test_manual_entry_registers_placed_file`·`test_archive_install_and_idempotency`이며 별도 QA가 격리한 동일 기준 `8f70945`에서도 세 실패를 모두 재현했습니다. 설치기 코드는 변경하지 않았고 전체 회귀를 통과로 표시하지 않습니다. Windows 임시 모의 프로젝트의 프로세스는 Qt 이벤트 루프에 진입했으나 지원 UI 도구의 창 목록에 노출되지 않아 실화면 조작을 확인하지 못했습니다. 해당 시험 프로세스는 정리했습니다. 이번 연결의 실제 솔버·LLM 토론 검증은 수행하지 않았으며 전체 제품/GUI 인도 완료로 확대하지 않습니다.

## WBS-B1-B2 표시명·DAT 요약 후속 수정 — 2026-11-09

기준은 `d74a43e48ae7ee7ded55bfae76d7c70df2666534`, 작업 브랜치는 `feat/wb-gui-density`입니다. 전달된 `cae-user-expert` 비판을 수용해 NativeAnalysis 결과 표와 요약의 `DISP`/`D1` 등 단독 코드를 `변위 (DISP)`·`Ux (D1)` 및 `응력 (STRESS)`·`Sxx` 등으로 표시합니다. 미지 필드·성분은 원 이름을 유지하며 필드별 행 수·최솟값/최댓값·coverage와 원 metadata는 보존합니다. 성분별 summary가 없으면 기존 한 행에 표시명을 나열하고 새 크기/응력 행은 추가하지 않습니다.

기존 로그·결과·선택 프레임 보기 탭은 같은 순서로 유지하고 `NativeAnalysisWindow.output_tabs`로 직접 선택할 수 있습니다. DAT 상세 요약도 표 제목의 같은 필터링 문구를 재사용해 없는 단계·증분은 생략하고 0은 보존합니다. MainWindow의 초기 안내는 `파일 > 열기(Ctrl+O)`로 정리했습니다. 검토에서 Ctrl+O가 미연결인 점을 추가 확인해 파일 메뉴 열기 QAction 한 곳에만 표준 Open 단축키를 등록하고 기존 실행 중 잠금 목록을 유지했습니다.

지정한 `test_native_runs_gui.py`·`test_native_result_view.py`·`test_native_project_gui.py`의 전체 선택 범위는 pytest-xdist 4 workers/worksteal에서 **182 passed, 114 warnings, 618.78s**, 실패·오류·skip 0입니다. 경고는 기존 VTK/NumPy deprecation입니다. 필드별 표시명·unknown fallback·summary 유무의 행 수/수치/coverage·원 metadata 불변·DAT None/0·실제 Qt Ctrl+O 호출 경로를 검사했습니다. 별도 작성자 focused **3 passed/4.86s** 및 독립 focused **3 passed/5.91s**는 182건에 합산하지 않습니다.

같은 모의 실행 자료·창 크기로 변경 전후 NativeAnalysis의 결과 탭과 MainWindow 초기 안내를 1280/1000 폭·다크/라이트 Qt offscreen에서 확인했습니다. 표를 스크롤한 상태에서 STRESS 성분과 DAT 상세의 None 제거도 확인했습니다. OS 실화면/물리 키 입력 검수나 실제 솔버 재실행을 뜻하지 않습니다. 독립 검토자가 전달된 UX 범위와 추가 Ctrl+O 지적의 수정을 수용했습니다.

전체 제품 회귀는 xdist 4 workers/worksteal에서 **4 failed, 1554 passed, 25 skipped, 382 warnings, 1012.64s**, 초기화 오류 0입니다. 실패는 아래 선행 WBS 검증에서 기준 소스에도 재현한 설치기 3개와 `test_preprocessor_routing.py`의 기본 cp949 JSON 읽기 1개이며, 이전 JUnit과 네 failure message가 모두 같습니다. 전체 회귀를 통과로 표시하지 않습니다. pytest 부모는 `python -X utf8`로 시작했으나 xdist worker의 해당 읽기는 cp949였으며, 앞선 독립 단일 프로세스 UTF-8 통과와 구분합니다. 검사 중 120초 faulthandler 스택은 기존 테마 갱신/프로그램 경로 검색에서 관측됐고 검사 중단이나 추가 실패는 없었습니다.

문서 동기화의 staged `--mode pre-commit`은 이번 코드 2개·문서 1개, 커밋 후 요청한 `--mode pre-push`는 브랜치 전체 코드 8개·문서 3개로 통과했습니다. 독립 검토자는 정확 후속 후보의 코드·요구사항 범위를 수용했습니다. 이 수정의 범위는 표시명·탭 선택·열기 단축키이며 계산 결과를 변경하지 않습니다.

## WBS-B1-B2 고밀도 GUI 로컬 후보 — 2026-11-09

기준 `fa56b883105e2d50a608e31063cf6e804c369103`, 브랜치 `feat/wb-gui-density`의 로컬 변경입니다. 원격 게시·main 반영은 이 작업 범위가 아닙니다.

- NativeResultView는 저장 VTU의 이름 기준 성분을 표시하며 `|U|`와 완전한 6성분의 Von Mises를 파생 표시합니다. 단위는 기존 helper로 `mm`/`m`, `MPa`/`Pa`를 판정하며 미선언이면 단위를 붙이지 않습니다. 저장 배열·좌표·절점/요소 ID는 보존합니다.
- 한 줄 도구 모음에서 원형 0x(기본), 실변형 1x, 자동(모델 최장축 25%)과 카메라를 조작합니다. 길이 선언·3성분 D1/D2/D3가 있는 경우에만 변형을 허용하고 비유한 변위 절점은 원 좌표에 둡니다. 성분·배율 변경은 카메라를 유지하며 새 프레임·오류는 기존 표시와 배율을 초기화합니다.
- Native 결과의 좌표·변위는 같은 선언 길이 단위와 원 좌표계 기준이라는 전제입니다. FRD의 로컬 축 출력(`*NODE FILE, GLOBAL=NO`와 `*TRANSFORM`)을 자동 판별·변환하지 않습니다. Ux/Uy/Uz는 D1/D2/D3의 표시 이름이며 별도 좌표 변환을 뜻하지 않습니다. [CalculiX frdvector.c](https://github.com/Dhondtguido/CalculiX/blob/master/src/frdvector.c)의 출력 축 분기를 확인했습니다.
- 범례는 물리량·단위 한 줄, 일정값은 눈금 2개, 전값 결측은 숫자 범례 없음으로 표시합니다. VTK의 수식용 세로선 구분은 이스케이프해 실제 `|U|` 막대를 보존하고 범례 글꼴·테마 대비를 고정합니다. frame/판독/오래됨/단위 및 유효 절점 수는 짧게 유지하며 실행 UUID·내부 enum·출처 문구는 화면에서 제외했습니다.
- NativeAnalysis 단위 배지는 실제 선언값을 표시합니다. 중복 안내 배너·검증 미실시 배지·DAT의 None 표기를 제거했습니다. 보조 MainWindow 3D 범례도 한 줄로 정리하고 기존 2D 상태·단위 미선언 실변형 억제는 유지합니다.
- 부모 geometry의 CAD 실행 오류는 편집기 한 곳에 표시하고 도구 메뉴에 보조 모델 / C3D10 결과 뷰어를 추가했습니다. 보조 창의 잘리는 콤보와 빈 안내 버튼을 정리하고, Expert·MDO는 기능 문구를 유지한 채 간격을 줄였습니다.

검증 환경은 Windows·Python 3.13.5·PySide6 6.9.1·VTK 9.4.2입니다. 최종 컨투어 관련 검사는 **32 passed, 114 warnings**(VTK/NumPy deprecation), 실패·오류·skip 0입니다. 원 독립 검토자는 미매핑 성분 단위, 극대 유한값 overflow, 보조 창 폭 확장, 부적절한 캡처 문맥과 추가 VTK 제목 렌더 문제를 각각 수정 후 재검토하여 종결했습니다. 독립 focused **9 passed/23 deselected**는 별도 실행이며 32건에 합산하지 않습니다.

다크·라이트 Qt offscreen 캡처에서 실제 NativeAnalysis 프레임 탭, 선택 geometry, Expert, 설계점 선택과 MDO SetupDock를 확인했습니다. 보조 MainWindow는 실제 1000×700, NativeAnalysis는 같은 1000×700 요청에서 기존 탭 최소 크기로 변경 전 1000×866·변경 후 1000×816입니다. Windows Qt/VTK 프로세스의 별도 렌더 버퍼에서는 nondegenerate 합성 tetra·`|U| (mm)`·일정값 눈금 2개·다크 0x와 라이트 등각 1x 표시를 확인했습니다. Qt buffer에서 embedded VTK는 검게 캡처됐고 컴퓨터 사용 도구에는 시험 창이 노출되지 않았으므로 OS 실화면·입력 인수로 확대하지 않습니다. 각 시험 프로세스는 타이머 후 정상 종료했으며 실제 솔버는 재실행하지 않았습니다.

명세의 `tests/test_expert_chat_gui.py`는 기준 소스에 없어 지정 명령은 수집 오류(exit 4)입니다. 실제 expert 검사 `test_expert_chat.py`·`test_expert_window.py`와 MDO 하위 지침의 `test_mdo_deck_and_responses.py`로 보완합니다. `check_doc_sync.py --mode WorkingTree`도 현재 지원 모드가 아니어서 argparse 오류(exit 2)이며, 동일 검사 함수에 실제 `git diff HEAD` 목록을 넣은 검사와 지원되는 staged `--mode pre-commit`은 코드 8개·문서 3개 동기화로 통과했습니다.

관련 9모듈 검사(`test_native_result_view`, `test_native_runs_gui`, `test_viewport_contour`, `test_native_project_gui`, `test_cad_connection_editor`, 실제 expert 2모듈, `test_mdo_studio_gui`, `test_mdo_deck_and_responses`)는 xdist 2 workers/loadfile에서 **289 passed, 138 warnings, 977.92s**, 실패·오류·skip 0입니다. 최종 VTK magnitude 제목 보완은 별도 최신 소스 컨투어 32검사(9.27s)로 다시 확인했습니다. 전체 회귀의 최초 실행은 xdist 4 workers/worksteal에서 **20 failed, 1532 passed, 25 skipped, 358 warnings, 5 errors, 582.27s**입니다. 실행자가 추가한 `CAELAB_MDO_SETTINGS_PATH`와 기존 테스트의 `QSettings` lambda 대체가 충돌해 MDO 16실패·prep 5초기화 오류가 났습니다. 이 환경변수를 제거한 동일 21개 nodeid 재검사는 **21 passed, 24 warnings, 34.73s**이며 제품/검사 기대값은 변경하지 않았습니다. 기준 소스에서도 동일 환경변수를 넣은 대표 사례의 `IniFormat` 오류를 재현했고 해당 `mdo_studio/window.py`는 기준과 동일한 Git blob입니다. 최초 실행과 재검사 수를 합쳐 단일 전체 통과로 표시하지 않습니다.

전체 회귀에서 발견된 설치기 세 실패(`test_manual_entry_skips_with_reason`, `test_manual_entry_registers_placed_file`, `test_archive_install_and_idempotency`)는 격리한 기준 `fa56b883`에서도 동일하게 **3 failed/7 passed**로 재현했습니다. 추가 한 실패 `test_preprocessor_routing.py::test_exchange_document_and_deck_survive_save_copy_remove_restore`는 UTF-8 JSON을 `Path.read_text()` 기본 cp949로 읽는 검사 전제이며, 기준 소스에서 동일 **1 failed**를 확인했고 현재 소스의 `python -X utf8` 실행은 **1 passed**입니다. 남은 네 실패는 기준에서도 재현되는 이 항목과 설치기 세 항목입니다. 설치기·라우팅 코드/기대값은 변경하지 않았고 전체 회귀는 통과로 표시하지 않습니다.

문서 동기화는 실제 작업 트리 목록을 이용한 동일 검사 함수, 지원되는 `--mode pre-commit` 및 커밋 후 `--mode pre-push`에서 각각 코드 8개·문서 3개로 통과했습니다. 독립 검토자는 코드·요구사항 범위를 수용했습니다. 이 변경은 로컬 축 변환·물리 적격성·전체 제품 E2E 인수를 뜻하지 않습니다.

## 구현 범위

### 상용 CAE 대조 통합 GUI 상세 명세서 (8차 개정 정본)

상용 CAE 도구(Altair HyperMesh, Dassault Abaqus/CAE, PrePoMax)의 공식 매뉴얼(PrePoMax 2.0.0 p.14/18/49, HyperMesh 2025.1 등) 및 Prep DESIGN R2 필수 8제품 벤치마크에 대조한 통합 GUI 상세 명세서 [docs/gui/commercial-cae-gui-spec.md](docs/gui/commercial-cae-gui-spec.md) 8차 개정을 완료했습니다.
- 전처리기 소유권 및 호출 계약: OpenRadioss는 Prep 소유(`.caeprep` $\rightarrow$ `_0000.rad`), CalculiX는 PrePoMax/FreeCAD FEM 소유(`.pmx` $\rightarrow$ `.inp`). 호출은 `Workbench.open_program(project, node_id, use_input=False)`([workbench.py L509+](caelab/workbench.py))을 사용하며, 등록 ID(`caelab_prep`, `prepomax`), `node.files["document"]` 우선 바인딩, `_file_status` stat 캐시 및 변경 감지 시점, 명시적 새로고침(`project.refresh()`), 파일 mtime/해시 감지 기반 하류 결과 `STALE` 전파, 저장 취소 시 0 run 보존, 무실행 재열기 라이프사이클 및 저장 실패(기존 보존) vs 노드/해석 실패(`failed` 전이) 복구 계약 규정.
- 취소 정리 계약: `activity is not None and not activity.active and activity.cleanup_error == ""`를 검증하여 비정상 종료 시 보존 상태 및 오류 안내 규정.
- 8제품 자료 목록 및 일부 대응: Prep 8개 presentation adapter 및 native 명령 연결 코드 실체([reference_components.py L393](https://github.com/pikachu444/caelab-prep/blob/f18739cb5ff8e9b52c5a81e6ccd901d6aff82b3f/src/caelab_prep/ui/reference_components.py#L393), [reference_workspace.py L34](https://github.com/pikachu444/caelab-prep/blob/f18739cb5ff8e9b52c5a81e6ccd901d6aff82b3f/src/caelab_prep/ui/reference_workspace.py#L34))와 공개 원본 관측 한계/locator 미확인 및 BeidPrep 원제품 관측(우리 구현 PR40과 별개)을 분리 대조하고, 원제품 동일 과업 비교 미완료(과업 비교 예정) 상태를 명시.
- 품질 지표 및 3D 솔리드: TRI3 skew는 대변 중점 방향 벡터와 인접 변 중점 연결선 사잇각($|90^\circ - \theta_{\min}|$, 정삼각형 $0^\circ$), QUAD4 skew는 대변 중점 연결선 사잇각($|90^\circ - \phi| \le 60^\circ$), Warpage는 CAELab 제안 정책(두 분할 중 최대 이면각 $\le 15^\circ$), Jacobian은 가우스 적분점(TRI3 1점, QUAD4 4점) 행렬식 비율($\ge 0.6$) 규정. 직선 Tet10은 8-ULP 및 실제 10절점 양의 야코비안 인증(`certify_straight_tet10`)을 명시하고, 곡면 Tet10 및 고급 스윕을 신규 제안 범위로 분리.
- 3D 가시화 및 솔리드 자유도 엄밀화: C3D10 솔리드 병진 1~3자유도 엄밀 한정(회전 자유도 배제), Von Mises 응력의 적분점/절점 외삽 메타데이터 분리, 미확인 시 `[위치 미확인]` 경고, 선언된 단위계 기반 유도 단위(MPa/Pa) 표기, 결측치 `NaN` 회색 마스킹, 실변형 1배($S=1.0$)와 자동 맞춤 배율($S=S_{\text{auto}}$) 수식 분리, 과거 run의 메시/단위/프레임 보존 원칙 명시.
- Windows 환경 및 IME: Qt 6 공식 High-DPI 가이드, 시스템 기본 폰트(Segoe UI/맑은 고딕), `collections.py` 계승 `QInputMethodEvent` 조합 텍스트 유실 방지 규격 및 1440x900/1024x768/High-DPI 통과 기준 명시 (검증 계획 제안, 담당/시점 미정, P7 단계 연계). Prep 기존 1920x1080/100%, 3840x2160/200%, 960x640 기준 및 Prep CURRENT_STATE 잔여(N03–N10/N12) 연계 명시.
- WBS 및 정본 계획(P1~P7) 연계: 정본 계획 `docs/review/2026-10-23-codex-improvement-plan.md` §4 및 Muse(Kavi)의 제안 매핑을 수용하여 WBS-1(P2 문서 정합성), WBS-2(P1+P4 Phase 4-B Step 2 구현 후보, 선행 조건으로 원 지적자 재검토 통과 명시), WBS-3(P4 기존 FRD/VTU 경로 재사용+P5 가시화 표시), WBS-4(Issue #45 P5 독립 프로그램 기여 한정), WBS-5(Phase 3.7 제안)로 매핑하고 확정 근거 없는 회신·검수 담당/시점 미정 명시. DESIGN G1 대표 과업을 AC-5로 정식 편입.

### Gmsh MSH 4.1 straight Tet10 → CalculiX C3D10 변환 (Phase 4-B 1·2단계)

독립 어댑터 `caelab/adapters/msh_c3d10.py`와 검증 테스트 `tests/test_msh_c3d10.py`, `tests/test_calculix_c3d10_deck.py`를 구현 및 독립 검토 피드백(S1/S2/R1~R5)과 R3 생산자 기하 계약 일치, CalculiX 마스터 덱 조립·솔버 연동을 완료했습니다.
- 입력: Gmsh MSH 4.1 ASCII 파일 및 `caelab.standalone-msh` v1 sidecar JSON (`length_unit=mm`, `element_profile=straight_tet10`).
- 헤더 및 무결성(R5, R2): `$MeshFormat`의 `4.1 0 8`(ASCII, data-size 8) 엄격 검증. 단일 메모리 버퍼(`read_bytes()`)에서 SHA256 대조와 파싱을 함께 수행해 TOCTOU 간극 배제.
- 절점 및 요소 검증(R4): 블록 내·외 절점 중복 태그 감지, 유효 양의 정수 비연속 ID 보존, Tri6 경계 요소의 양수 ID/중복/미정의 절점 참조 및 Tet10 ↔ Tri6 요소 태그 전역 충돌 검증.
- 직선 프로파일 형상 검증(R3): 생산자(`caelab-prep`)의 엄격한 기하 계약과 일치하도록 임의 상대 편차/체적 하한을 배제하고, 정확한 8-ULP 중간점 잔차 예산(`math.ulp` 기반) 및 코너 사면체 섭동 행렬 놈(matrix-norm perturbation bound) 기반 전역 야코비안 양성 인증(`certify_straight_tet10`)을 직접 수행하여 비직선·음수/미인증 요소를 수학적으로 엄격 거부.
- 노드 순서 변환: raw Gmsh type 11 `(12, 23, 31, 14, 34, 24)` midside 노드를 CalculiX C3D10 `(12, 23, 31, 14, 24, 34)`로 슬롯 9와 10을 단 1회 스왑.
- 무손실 좌표 보존 및 원본 보호(S2, R1): MSH 원본 좌표 문자열을 무손실(lossless) 보존 출력하여 IEEE-754 재파싱 오차 0 보장. 출력 경로가 원본 MSH 또는 메타데이터 JSON과 동일하거나 별칭(alias)인 경우 쓰기 전 즉시 거부(`MshC3D10Error`)하여 원본 불변성 보장.
- Tri6 경계 절점 추출(`extract_boundary_nodes`): `mesh.tri6_boundary`에 등록된 2차 삼각형 경계 어노테이션에서 고유 절점 추출 및 기하 조건자(`predicate(x, y, z)`) 필터링 지원.
- 마스터 덱 조립(`assemble_c3d10_master_deck`): C3D10 include 덱(`*INCLUDE, INPUT=<path>`)을 참조하는 완성형 CalculiX `.inp` 마스터 덱 문자열 생성. `*HEADING`, `*NSET`(한 줄당 최대 16개 ID 줄바꿈 규격 준수), `*MATERIAL`, `*ELASTIC`, `*DENSITY`, `*SOLID SECTION`(ELSET=EL_C3D10), `*STEP`, `*STATIC`, `*BOUNDARY`(구속 절점 DOFs 1~3), `*CLOAD`(하중 절점 총 하중 분배), `*NODE FILE`(U, RF), `*EL FILE`(S), `*NODE PRINT`(선택적 NSET RF 반력합 출력) 카드를 표준 Abaqus/CalculiX 문법으로 완결.
- 구속·하중 절점 배타성 검증: 구속 절점 집합과 하중 절점 집합의 교집합(충돌) 발생 시 하중-반력 왜곡 방지를 위해 즉시 거부(`MshC3D10Error`)하는 fail-closed 보호.
- StructuralModel 변환(`build_c3d10_structural_model`): `ConvertedMesh`를 Workbench 표준 스키마 문서(`caelab.model.schema.StructuralModel`)로 직접 변환하여 `validate_model` 및 `CalculiXConverter().validate` 적합성 검증 통과.
- 단위계 보존: `unit_system`에 `mm` 및 `mm-t-s` 지정 시 `CalculiXConverter` 및 `ResultSet.units`에 `{"length": "mm", "force": "N"}` 보존 및 `summarize_result`에서 `max_displacement_mm` / `max_displacement_m` 자동 산출.
- 실물 검증 및 환경 격리: 외부 검증 자산은 `CAELAB_FIXED_L_ASSET_DIR` 환경변수 또는 표준 로컬 캐시를 참조하며 자산 부재 시 CI에서는 skip으로 격리. Prep 생성 고정 L 실물 자산(`045acf69...` / `52fc715c...`, 87개 절점, 36개 Tet10 요소, 28개 Tri6 경계) 로컬 검증에서 include 덱 생성, 바닥면(z=0) 구속 21절점, 상단면(z=1.0) 하중 21절점을 분리 추출하여 실제 CalculiX 2.21 솔버 계산(DAT 반력합 $F_z=100.0\text{ N}$ 및 FRD $99.999918\text{ N}$ 대조), 결과 요약(`summarize_result`), 어댑터 검사 17건 및 덱/실행 검사 9건(총 26건) 전건 통과 확인. 솔버 부재 환경에서는 예외 없이 안전한 진단 메시지와 함께 실패(`success=False`)로 격리.
- 계약 강화 및 검토 의견 반영(P2 6건 R76-1~R76-6):
  1. R76-1 (단위계 오표기 방지): `length_unit='mm'`인 MSH에 대해 좌표 환산 없이 `unit_system='si'`로 라벨링하는 요청을 엄격 차단(`MshC3D10Error`).
  2. R76-2 (하중·물성·노드 무결성): `load_vector` 성분 개수(정확히 3개: fx, fy, fz) 엄격 검증. 비영 하중 벡터 지정 시 `loaded_nodes`가 비어있으면 하중 유실 방지를 위해 즉시 거부. 유한 수치($E > 0$, $-1 < \nu < 0.5$, $\rho > 0$) 및 메시에 존재하지 않는 노드 참조 거부.
  3. R76-3 (모델-덱 물리조건 전체 대응 및 엄격한 부동소수점 일치): 지원하는 단일 정적 조립 범위에서 솔버 실행 전 덱의 `FIXED_NODES` 및 `LOAD_NODES` 절점 집합 일치뿐 아니라, 모델 내 모든 BC/하중 성분의 유한성 사전 검증 및 상충 중복 정의 엄격 차단(동일 유한값만 수용), 그리고 `(절점, DOF) -> 구속값` 및 `(절점, DOF) -> 하중값`의 전단사 대응을 임의의 공학 허용오차 없이 엄격한 부동소수점 일치(float equality)로 대조 검증. 절점별 하중 재분배, 대상 절점 오류, 추가 하중 성분/방향, 미세한 지정변위 변경($5\times 10^{-12}$, $10^{-8}$ 포함), 미세한 하중 변경($-50.000000000005$ 포함), 중복 BC 상충 정의($1.0$ vs $1.0000000005$), 미정의 추가 구속, 모델/덱 내 비유한 수치(NaN/Inf) 및 집계 오버플로를 fail-closed 거부(`MshC3D10Error`).
  4. R76-4 (작업 디렉토리 격리): `CalculiXConverter.run` 및 `run_c3d10_simulation`에서 `deck` 파일이 `workdir` 직하에 위치하도록 강제하여 cwd/basename 충돌 및 임의 파일 덮어쓰기 방지.
  5. R76-5 (실행 이력 단위 일관성): `JobManager.submit_model`에서 `mm` 및 `mm-t-s` 모델 제출 시 `NativeRun.units={"length": "mm", "force": "N"}` 및 `unit_source="StructuralModel.unit_system"` 기록.
  6. R76-6 (검사 격리 및 자원 정리 검증): `tests/test_calculix_c3d10_deck.py`의 솔버 실행 검사에서 `monkeypatch.setenv`로 `CAELAB_CCX` 환경변수 누출을 차단하고, 순수 메타데이터 검사는 워커 실행을 격리한 후 `JobManager.close() is True`로 스레드 종료 및 lease 해제를 확인. 전용 회귀 검사 7건 추가 (어댑터 17건 + 덱/솔버/단위 17건 = 총 34건 통과).
- 범위 한정: Phase 4-B는 단일 컴포넌트 C3D10 선형 정해석 조립·계산·요약에 한정하며 다중 컴포넌트 어셈블리/접촉 해석은 미포함.

### Workbench 3D 응력 컨투어 뷰어 및 변형 배율 제어 (Phase 2 WBS-3, AC-3, AC-4)

통합 GUI 상세 명세서 [docs/gui/commercial-cae-gui-spec.md](docs/gui/commercial-cae-gui-spec.md) §8, AC-3, AC-4에 따라 `apps/workbench_qt/viewport.py`, `apps/workbench_qt/main_window.py`, `caelab/solvers/base.py`, `caelab/solvers/calculix.py`, `caelab/model_execution.py`에 3D 응력 컨투어 가시화 및 변형 배율 제어 기능을 구현하고 검증 테스트 `tests/test_viewport_contour.py` (10건)를 추가했습니다.
- Von Mises 등가 응력 계산 (`compute_von_mises`): 6성분 응력($S_{xx}, S_{yy}, S_{zz}, S_{xy}, S_{yz}, S_{zx}$)으로부터 불변량 등가 응력 수식을 엄밀 계산. 일축 인장, 순수 전단, 정수압 응력 검증 통과.
- 결측치 및 비유한치 마스킹 (AC-3): 계산 대상 노드의 응력 데이터 누락 또는 `NaN`/`Inf` 포함 시 `np.nan`으로 마스킹하고, VTK `lut.SetNanColor(0.55, 0.55, 0.55)`를 적용하여 회색 중립색으로 렌더링.
- 단위계 기반 유도 단위 계약 (`deduce_stress_unit`, AC-3): 결과 단위계가 `length: mm`, `force: N`인 경우 `MPa`, `length: m`, `force: N`인 경우 `Pa`로 유도 표기. 단위 미선언 또는 부분 선언 시 응력 표시를 보류하고 `[단위 미선언: 파생 응력 보류]` 경고를 범례에 표시.
- 외삽 출처 및 신뢰도 고지 (AC-3): CalculiX FRD `STRESS` 판독 결과를 절점 외삽값으로 명시하고 범례/스칼라바에 `[절점 외삽]` 라벨 표시 (CalculiX 2.21 공식 매뉴얼 §6.13, §7.51 부합).
- 실변형 1배 및 자동 맞춤 배율 분리 (AC-4): $\mathbf{x}_{\text{display}} = \mathbf{x}_{\text{orig}} + S \cdot \mathbf{u}$ 수식에서 `real` 모드($S=1.0 \times \text{factor}$)와 `auto` 모드($S=S_{\text{auto}} \times \text{factor}$, 모델 바운딩 박스 최장축의 25% 기준 맞춤)를 분리하고 뷰포트 툴바 콤보박스 연동.
- 필드 전환 콤보박스: `변위 (크기)`, `변위 X`, `변위 Y`, `변위 Z`, `Von Mises 응력` 간 실시간 전환 및 스칼라바/범례 텍스트 동기화.
- 피어 리뷰(Codex) 지적 반영 및 결함 보완 (PR80-WB1~WB4):
  1. PR80-WB1 (저장 결과 응력 키 정수 복원): `caelab/model_execution.py` 역직렬화 시 `stresses` 딕셔너리의 절점 ID를 정수(`int`)로 복원하도록 보완하여, 과거 실행 재열기 및 저장 후 표시 시 문자열 키로 인한 `NaN` 결측 방지 (`test_model_execution_stresses_restoration_roundtrip`).
  2. PR80-WB2 (변형 벡터 명시 선택): `viewport.py`에서 `grid.GetPointData().SetActiveVectors("U")` 및 `warp.SetInputArrayToProcess(...)`를 명시하여 `vtkWarpVector`가 변위 벡터 `U`를 입력으로 정확히 참조함을 보장하고, 실제 warp 출력 좌표 $\mathbf{x}_{\text{orig}} + S \cdot \mathbf{u}$ 일치 검증 (`test_warp_vector_active_vectors_and_actual_coordinates`).
  3. PR80-WB3 (SI/mm 길이 단위 일관성, 스칼라-범례 정합 및 미확인 단위 경계 방어): `deduce_length_unit`을 도입하여 모델 메시 좌표계(`model.unit_system`: exact `si`, `mm`, `mm-t-s`)와 결과 변위 길이 단위(`result.units["length"]`: exact `m`, `mm`)를 엄밀 대조(임의 대소문자/별칭 승격 차단). SI($\text{m}$)와 $\text{mm}$ 간 warp 좌표계 일관성뿐 아니라 VTK 스칼라 배열값, 스칼라바 제목, MainWindow Qt 범례 라벨 간 1000배 불일치를 완전 해소. 미선언/임의 단위 입력 시 명시 scale 전달 여부와 무관하게 실제 배율 변형을 억제($S=0.0$)하고, Von Mises 응력 필드 선택 시에도 `[절점 외삽 · 변형 단위 미선언: 실제 변형 억제]` 상태를 당시 두 범례에 보존했고, WBS-B1-B2에서는 2D 상태 띠에 유지하고 3D 제목은 물리량·단위 한 줄로 정리합니다 (`test_deduce_length_unit_contract`, `test_unit_consistency_scalars_and_legends_si`, `test_unit_consistency_scalars_and_legends_cross_mm_and_m`, `test_undeclared_units_suppresses_real_scale_and_indicates_status`).
  4. PR80-WB4 (본선 연결 범위 구분): 보조 `MainWindow`의 3D 컨투어/배율 제어 구현과 기본 `ProjectWindow` $\rightarrow$ `NativeAnalysisWindow`의 native 선택 run(표/로그 및 ParaView VTU 연동) 경로를 명확히 분리 기록.
  5. PR80-P2 (TypeError 은폐 제거 및 런타임 호환): `MainWindow._load_run_result`에서 `show_results` 내부 TypeError를 기본 표시로 fallback 은폐하던 경로를 제거하여 실제 예외를 드러내도록 교정하고, 테스트 픽스처 인자 계약 일치. 아울러 리눅스/CI 환경에서 `vtkOpenGLRenderer`의 `AddActor2D` 부재 결함을 `AddActor` 표준 호출로 교정하고, 부분 변위 시 `_last_result=None` 초기화를 보완하여 전체 회귀 검사 113 passed, 1 skipped 통과.

N13 Windows 패키징 [PR69](https://github.com/pikachu444/caelab-workbench/pull/69)는 별도 진입점, 외부 프로세스 DLL/Qt 환경 격리, 독립 창의 상대 INI 경로 보존과 소스·의존 버전 기록을 구현합니다. 실행 진입점·manifest·설정 경계 53검사와 worker 후속 영향 24검사가 각각 통과했으며 실제 솔버 사례는 재실행하지 않았습니다. source gate의 변경 cwd 실패와 외부 프로그램 시작 실패의 `opened` 오표시를 고쳤습니다. 생성 확인은 최대 10초의 동기 대기이고 UI 무차단 보증은 아닙니다.

고정 source `2887d4417e3f68cf9caae05583e2618fda70fc4d`의 후보 E는 1회 로컬 빌드에서 종료 코드 0·필수 정적 검사 12항목을 충족했습니다(6,831파일·1,073,840,754 bytes). 소스 104파일·패키징 해시·Python/의존 버전을 빌드 전후 대조했습니다. 새 EXE의 gate를 소스 밖 작업 폴더·PYTHONPATH 없는 자식 환경으로 실행해 Python 콘솔 probe의 생성 성공/실패 전달, 번들 PATH 제거와 caller/sibling 보존, Qt 원값 복원을 확인했습니다. 이 검사는 GUI나 vendor solver 실행이 아닙니다. 이후 [운영 보고](https://github.com/pikachu444/caelab-workbench/issues/56#issuecomment-6588867386)는 같은 E의 Windows MDO·Expert 실화면, 정상 종료(exit 0), 새 PID의 별도 INI 복원을 확인했습니다. Expert는 합성 로컬 대화만 사용했습니다. 원본 B/D와 고정 E를 구분하며 이 보고를 최신 소스 전체의 EXE·VTK 렌더링 검증으로 확대하지 않습니다. 공개 바이너리 릴리스는 하지 않았습니다.

E에는 SciPy의 선택적 array API 경로와 PyInstaller hook을 통해 Torch·torchvision도 수집됐습니다. 이들은 기존 13개 고정 의존 버전 기록에 없으며 별도 LICENSE/NOTICE·배포 메타데이터 수집도 확인되지 않았습니다. 외부 배포 전에 실제 수집 의존성의 버전·고지 경계를 정리해야 합니다. 선택 경로라는 이유만으로 제거가 안전하다고 판정하거나 임의 exclude·재빌드를 하지 않았습니다.

후속 패키징 소스는 Torch·torchvision의 등록된 설치 파일과 Analysis 전체 source를 대조해 평탄화된 목적지의 파일도 추적하고, metadata 버전·선언된 License-File을 확인해 dist-info를 비재귀 수집합니다. 다른 배포판의 내부 Torch 호환 코드를 이름만 보고 Torch로 분류하지 않습니다. 최종 번들에서 metadata·고지 bytes의 SHA를 대조하고, 누락·다른 설치본·Windows 목적지 충돌·빌드 중 의존 버전 변경은 성공으로 처리하지 않습니다. 기존 13개 빌드 도구 버전과 선택적 설치 입력 버전, 실제 동봉 증거는 별도로 기록합니다. 전체 동봉 의존성·native 라이선스 조건 검토 완료를 뜻하지 않습니다. 기존 E의 Analysis를 읽은 음성 검사에서는 Torch 4,649·torchvision 364개의 Analysis 참조가 해당 설치본에 귀속되고 각각 고지 107·1개가 선언됐으나 E의 metadata 누락으로 거절됐습니다. E를 수정하지 않았으며 새 source의 바이너리는 아직 빌드하지 않았습니다.

E 이후 source 후속은 생성 실패 ACK의 원 예외 접두부를 보존해 기존 파일 누락·권한 안내 분류로 전달합니다. 중간 RuntimeError 접두부로 분류가 사라지는 반례를 재현하고 해당 생성 실패 검사를 교정했습니다. 이 후속은 E에 포함되지 않으며 E를 최신 소스 전체의 EXE 검증으로 세지 않습니다.

보조 창 #42/#43의 선행 판독 분리는 PR70으로 main에 통합됐습니다. 기존 CalculiX 판독을 실행 없는 `read_result`로 분리해 동기 실행과 공유하며 출력 요청·집합·프레임·반력 보류·단위의 기존 의미를 유지합니다. 합성 결과·모의 실행 61검사가 통과했고 실제 solver 3사례는 재실행하지 않았습니다.

보조 창 #42/#43의 PR71은 최초 저장/실행 전에 영구 폴더를 선택하고 `model.json`과 기존 `runs/` 저장소·lease·원자 쓰기를 재사용합니다. 저장 계층의 bool `run_store_expected`는 내부 StructuralModel 스키마에 추가하지 않습니다. marker가 true인데 저장소가 없으면 열기/저장 모두 오류로 남기며 재생성하지 않습니다. legacy 열기는 파일을 만들지 않고 명시 저장 때 이행합니다. 활성 lease는 다른 저장을 거절합니다. 창이 읽은 모델의 semantic revision을 저장 lease 안에서 재검사해 다른 창이 저장한 모델을 덮지 않습니다. 실패 때 이전 모델·이력을 보존합니다. 자유도 키는 같은 값의 int/str 별칭만 합치며 충돌 값은 위치를 포함한 오류로 거절합니다.

같은 구현은 기존 JobManager의 worker·소유 프로세스 취소·시간 제한을 재사용합니다. 실행별 모델 사본·단위 선언·결과 JSON을 보존하고, 재열기 때 기록된 artifact 전체와 최초 입력 사본의 해시를 검증하며 실패·취소 기록도 유지합니다. 실행 도중 INP가 바뀌면 원 모델의 정상 결과로 게시하지 않습니다. 과거 결과는 그 실행의 메시와 단위로 표시하고 현재 모델로 돌아오면 표시 상태를 함께 초기화합니다. 늦은 완료는 사용자가 선택한 과거 실행을 덮지 않습니다. 창 닫기는 그 창의 실행만 취소하고 QTimer로 worker·lease 정리를 기다리며 다른 실행은 유지합니다. 저장·owner·모델 전송·Qt·합성 출력 연결의 관련 검사를 수행합니다. Python probe와 합성 출력 검사는 실제 vendor solver 실행이나 OS 실화면·VTK 렌더링 검증이 아니며 PR의 검토·CI·병합 상태와 구분합니다.

| 사용자 작업 | main의 구현 | 남은 조건 |
|---|---|---|
| 프로그램과 파일 연결 | 런처형 프로젝트, 역할별 프로그램 추가·연결, 입력/편집 문서/출력 구분, stale, 제거·복원, 저장·다른 이름 저장 | 프로그램 등록을 실제 교환 형식·계산 지원으로 확대하지 않음. PrePoMax Windows GUI 끝단은 미검증 |
| CalculiX 계산·후처리 | 원 덱/INCLUDE snapshot, JobManager 실행·취소·로그·이력, FRD/DAT 판독·VTU/PVD·ParaView 전달. 아래 후보는 독립 해석 창의 선택 run/frame을 원 VTU로 표시 | 선언 단위·프레임·partial을 유지. 새 후보의 frozen·OS 실화면과 모든 카드·물리 모델의 정확성 보증은 별도 |
| CAELab Prep 연결 | 독립 Prep에 RAD input/document 전달, 내보낸 덱 output, 선택적 NumericEdit 재사용 | Prep 모델·Undo·문서 버전은 별도 저장소 소유. 위젯 사용이 독립 앱 배포 검증은 아님 |
| 전문가 대화 | 독립 창, 선택 자료의 사본·출처·대화 저장과 재개, 공급자 연결·취소 | 실제 공급자/검색 품질과 실패 처리는 해당 실행 증거로 판정. 열기만으로 요청하지 않음 |
| MDO Studio | 독립 연구 창, 스칼라 INP 토큰 변수, DoE·실제 관측·대리모델·최적화·민감도·적용/Undo | CAD 재생성·재메시 없음. 예측과 실제 해석, 제약 충족과 공학 승인은 구별 |

<a id="rad-w3"></a>

## OpenRadioss·OpenCourant

Starter→Engine을 하나의 실행 이력·timeout·취소 범위에서 순서대로 실행합니다. 원본·실행 입력, 상대 INCLUDE, 단계별 로그·종료 상태, restart와 실제 결과 이름/해시를 보존하고 저장본을 다시 읽습니다. 현재 native binary animation의 필드 판독은 `partial`이며 빈 프레임을 완전한 후처리로 취급하지 않습니다.

공식 OpenCourant `latest-20261011`(source `cb760c206e346eff12161a2268b134ef9d48a4ef`) Windows ZIP의 공식 SHA256을 확인한 환경에서 저장소 tetra·shell/INCLUDE 실제 서비스 2건이 통과했습니다. Starter/Engine 0/0, 해시·저장·재열기 확인이며 GUI 전체·물리 oracle 검증은 아닙니다. 코드와 배포본을 함께 바꾼 결과이므로 PATH 수정만의 효과로 단정하지 않습니다. [환경·실패 원문](docs/history/implementation-history.md#rad-w3-구현과-확인-상태-2026-11-02)

<a id="ui-schematic-radioss-kpi"></a>
<a id="mdo-calculix-evaluator-41"></a>
<a id="mdo-sensitivity-cache-integrity-followup"></a>
<a id="mdo-studio-민감도-분석-캐시-키-계약-및-전체-sha-256-무결성-보완-2026-11-02"></a>

## 기존 수정 이력과 현재 인도 잔여

이 표에는 병합 완료된 수정 이력도 포함합니다. PR64/65/83/93 등의 기존 수정을 다시 개발하지 않습니다. 지금 배정할 미완료 작업은 위 전체 실행 목록을 따르며, 각 행의 남은 Windows·전체 흐름 조건은 보존합니다.

| 항목 | 확인된 상태·다음 판정 |
|---|---|
| 선택 geometry의 CAD·편집 문서 연결 | [PR93](https://github.com/pikachu444/caelab-workbench/pull/93)은 원 QA·필수 CI 뒤 main `54d62f4`에 정상 병합됐고 새 clone에서 tree와 관련 7검사를 확인했습니다. FreeCAD/SolidCraft/CADCraft 선택, `document` 등록·문서 우선 열기·누락 문서 재지정과 기존 FreeCAD input-only 경로를 연결하며 CADCraft 교환 출력은 DXF/SVG로 구분합니다. [사용·소유 경계](docs/tutorials/cad-file-handoff.md#cad-연결-편집-모듈과-소비자-경계)와 [검사 범위](#cad-gui-integration-candidate)를 따릅니다. 제한된 portable 등록·저장·새 프로세스 재열기 관측은 실제 외부 CAD 실행·교환·전체 Windows 검수가 아닙니다. |
| 전문가 오류 안내 분류 | [PR65](https://github.com/pikachu444/caelab-workbench/pull/65)에서 `user_error()`의 개정 충돌·문서 잠금·무결성·파일 누락을 예외 타입 및 정밀 어휘로 우선 분류하여 '없' 오분류를 교정했습니다 (#48). main에 병합 완료되었습니다. |
| 설치 매니페스트 예외 처리 | [PR64](https://github.com/pikachu444/caelab-workbench/pull/64)에서 매니페스트 누락·파손·구조 결함 시 전체 상태 조회가 중단되지 않고 안전하게 연결 불가로 진단하도록 교정했습니다 (#50). main에 병합 완료되었습니다. |
| 전문가 대화 시간 예산·단계 표시 | [PR73](https://github.com/pikachu444/caelab-workbench/pull/73)은 main `009d96211c496ced3269763da82975cce642a1f9`에 병합됐습니다 (#46). 준비 20초(정책 기본값)·공급자 응답 60초·전체 관리 대기 85초를 분리하며, 원 독립 QA의 기존 8반례에서 늦은 응답·취소·전환 경계를 확인했습니다. 후속 GUI 후보는 현재 요청의 준비/응답 단계를 표시하고 취소·완료·이전 요청의 늦은 알림을 무시합니다. 관련 Qt offscreen 32검사가 통과했습니다. 후속 PR의 재검토·CI 결과는 해당 PR을 따르며, 실제 공급자·OS 실화면 검증과 전체 제품 완료로 확대하지 않습니다. |
| 전문가 대화 첨부 무결성 백그라운드 검증 (P2 반례 보완) | [PR82](https://github.com/pikachu444/caelab-workbench/pull/82)에서 `ExpertWindow._load` 및 `attach` 동기 해시 검증을 백그라운드 워커와 큐로 분리했습니다 (#45). [PR87](https://github.com/pikachu444/caelab-workbench/pull/87)에서 검증 대상 자산(`target_assets`) 동등성 대조 및 자산 변경 시 재검증 로직을 도입하여 원 지적자(Codex)의 P2 반례 고착을 완전히 해결했습니다. 비자산 편집(초안 저장 등) 중에도 유효한 자산 검증 결과가 안전하게 적용되어 `_asset_verifying`이 정상 해제되고 Ask 버튼이 활성화되며, 검증 중 자산이 변조된 경우 stale 결과를 폐기하고 신규 검증을 재개합니다. 관련 Qt offscreen 34검사가 통과했습니다. 원 지적자의 재검토 판정을 확인하며 실제 공급자·OS 실화면 검증과 전체 P5 완료로 확대하지 않습니다. |
| RAD 요약의 에너지 출처·시간·손상 행 | [PR61](https://github.com/pikachu444/caelab-workbench/pull/61)에서 에너지 번들 분리·동적 헤더·손상 행 처리와 footer 부재 시간 표기를 교정했습니다. 실제 `NativeAnalysisWindow.show_result()`의 footer 부재·사이클 불일치·일치 3사례가 통과했고 원 비판자가 수용했습니다. main 반영 여부는 PR61의 병합 상태로 확인합니다. |
| MDO 민감도 캐시 무결성 | [PR62](https://github.com/pikachu444/caelab-workbench/pull/62)에서 원본 INP/INCLUDE 변경·삭제와 대형 산출물 동일 크기/mtime 변조 시 캐시를 무효화하고 원본·증거를 재검증하도록 교정했습니다. 실제 캐시 경로의 원본 4사례 통과와 기대 메시지 정정 후 대형 출력 1사례 통과를 구분하며 원 비판자가 수용했습니다. main 반영 여부는 PR62의 병합 상태로 확인합니다. |
| Starter 경고 종료 | [PR83](https://github.com/pikachu444/caelab-workbench/pull/83)에서 OpenCourant/OpenRadioss Starter 실행 시 오류 0·경고 양수 종료 및 유효 restart 생성을 정상 수용하고, 기존 출력 충돌 방지 및 Engine 진입 전 진단 보존을 구현했습니다. 가이드 문서(`docs/tutorials/radioss-warning-diagnostics.md`) 동기화 및 11개 회귀 검사 통과를 확인하였으며 main에 병합 완료되었습니다. |
| Windows 전체 사용 흐름 | 저장·전체 재개, 부모 전체 조작·복구, 실제 IME·창 크기·DPI의 각 증거를 DESIGN 종료 조건과 대조해야 함. 일부 화면·Qt offscreen 통과로 전체 승인하지 않음 |
| 독립 입력과 검색 평가 | 과거 현황의 PASS 표와 잔여·독립성 판정이 상충함. [종료 표](docs/history/implementation-history.md#1단계-종료-조건별-판정)와 [입력 적격성](docs/history/implementation-history.md#독립-입력-적격성)의 원자료·시점·서명 범위를 대조하기 전 전체 완료를 확정하지 않음 |
| Windows 포터블 배포 후보 (1단계 진행 중) | [PR84](https://github.com/pikachu444/caelab-workbench/pull/84)에서 Prep PR66 호환 포터블 아카이브 CLI(`scripts/archive_windows_bundle.py`)를 구현·통합했습니다. 실물 로컬 패키징을 통해 13개 핵심 의존성 정적 검사 통과(`build_windows_bundle.py`, `built_static_only`), 6,945개 멤버 파일 CRC 및 SHA-256 검증, `CAELabWorkbench-portable.zip` (381,565,354 bytes, SHA-256 `4f0acfff2163ce7a0065356a1826f49c0d785b0b7254e7139440fb3ac6ff6c83`) 및 `.sha256` 체크섬 발행, 독립 바이너리 스모크 테스트(`CAELabWorkbench.exe --help`, `--caelab-solver-gate`, `--caelab-module`) 정상 통과를 확인했습니다. 단, 이는 정적 번들 후보 생성 단계이며 실제 clean Windows 환경에서의 Qt/VTK GUI 실화면 렌더링, CalculiX/OpenRadioss 실물 솔버 구동 및 E2E 전체 과업 검증은 아직 미완료 잔여입니다. 1단계 포터블 배포는 2026-11-05 18:00 KST 목표로 추진하며 2단계 Windows Installer(`caelab-workbench-setup.exe`)는 조건부 목표(2026-11-08 18:00 KST)로 유지합니다. |
| 보조 StructuralModel 창 | [PR67](https://github.com/pikachu444/caelab-workbench/pull/67)의 #44 단위 표시 교정은 main에 통합됐습니다. 정확한 `si`만 SI 환산·기호를 적용하고 다른 선언·미선언은 원값과 단위 미확인 안내를 유지합니다. 계산 비동기화·소유 취소와 영구 실행 이력은 [PR71](https://github.com/pikachu444/caelab-workbench/pull/71)의 범위이며 위 설명과 해당 PR의 상태를 따릅니다. Windows 실화면·본선 실행의 완료로 확대하지 않습니다. |
| Windows 설치형 준비·컴파일·현재 PC 부분 관측 | [PR89](https://github.com/pikachu444/caelab-workbench/pull/89)의 준비 도구·Inno 템플릿은 main `549b2adb`에 통합됐습니다. 기존 prepare-only와 2026-11-05 실제 compile 1회 exit 0은 별도 기록입니다. 앱 source `b8266199`·installer 코드 `a1ccf8b`로 생성한 EXE는 257,711,146 bytes이며 컴파일 당시 manifest 상태 `compiled_not_installed`, 정확한 SHA256·입력 연결과 같은 원 QA의 산출물 읽기 인수 범위는 [컴파일 관측](docs/tutorials/windows-installer.md#2026-11-05-실제-컴파일-관측)에 기록합니다. 설치 registry/console 7.1.1과 PE resource 0.0.0.0, unsigned EXE·로그 경고를 보존합니다. 추가 승인된 현재 개발 PC 시험에서 설치 로그·HKCU 등록·시작 메뉴 2링크를 확인했고 직접 설치 exit code는 미회수(null)입니다. 새 설치 payload 6,946파일/1,069,940,374 bytes의 목록·크기·SHA256은 compiled inventory와 전부 일치했습니다. 시작 메뉴 링크의 target·작업 폴더를 대조했고 실제 시험은 같은 경로의 직접 실행입니다. 설치 앱 live/responding·초기 Qt 접근성 트리까지 관측했으나 black capture와 첫 Save 입력의 활성화 실패로 저장·정상 닫기·재열기·실화면은 미확인입니다. 같은 QA는 1차 설치·직접 실행 증거만 수용했습니다. 별도 새 프로세스의 공식 Raise 1회도 같은 활성화 오류로 실패했으며 후속 QA 해석은 미회수입니다. 각 빈 시험 프로세스의 강제 정리 4294967295와 모니터 종료를 정상 닫기/crash로 세지 않습니다. 설치 앱·원 사용자 자료/설정은 보존했고 비지원 입력 주입·보안 우회·합성 저장은 하지 않았습니다. [현재 PC 관측](docs/tutorials/windows-installer.md#2026-11-05-현재-pc-부분-관측)은 환경 입력/관측 차단과 제품 결함 미확정을 구분합니다. 제거·업그레이드는 미승인·미실시이며 clean Windows·WMI 차단 경계·Qt/VTK 품질·솔버·rollback·전체 E2E 검수는 남습니다. 전체 설치형 납품은 미완료이고 2026-11-08 18:00 KST는 조건부 목표입니다. |
| 미구현 실행 환경 | WSL 파일/작업 연결, 일부 솔버별 전처리·결과 판독은 [플랫폼 계약](ARCHITECTURE.md#플랫폼별-실행-전제)에 명시 |

<a id="cad-gui-integration-candidate"></a>

## CAD GUI 통합과 기존 검증 이력 — 2026-11-05

통합 후보 `f5652c7984c39143e1c9a735ff2743e23e07d4a3`는 기존 G 소비자
`6cdead6`와 모듈 `6bf1fbb`의 결합 `465073c896c69fc2ed62488866cf61c316bc4a3f`를
계승합니다. 선택 geometry의 편집기와 기본 문서 등록 경로 모두 프로젝트·선택
노드·프로그램 문맥을 확인하며, 파일 선택 중 문맥이 바뀌거나 취소되면 등록·실행하지
않습니다. backend가 변경 후 실패하면 실제 모델을 다시 표시하고 남은/불확실한
변경과 기존 dirty를 보존합니다. 부모 상자에는 소유 문서·변경/누락 상태를 표시하되
실행/실패 상태를 파일 경고로 덮지 않습니다. 공통 core/schema·설정·의존성 변경은 없습니다.
runtime와 CAD 가이드는 `570dd26` 및 이전 결합 `2f6b805`와 동일하며,
이번 복구 변경은 `tests/test_native_project_gui.py`의 창 정리 절차에 한정합니다.
등록 후 지속 읽기 실패로 새 참조가 남으면 해당 경로의 이전 캐시를 무효화하고,
실제 문서 경로·확인 불가·dirty와 원 오류 안내를 유지하도록 보완했습니다. 실패한
읽기는 캐시하지 않으며 같은 metadata로 접근이 복구돼도 다시 확인합니다.

작성자는 runtime 수정 `570dd26`에서 Python 3.13.5·Qt offscreen으로 CAD·지속 읽기 실패·
정상 캐시 관련 **31건**의 실패·오류·skip 0, exit 0과 외부 audit 이벤트 0을 보고했습니다.
이전 `54d6481`의 CAD **27건**과 input-only·누락 파일 기본 버튼·연결 저장/Save As
호환성 **8건**은 각각의 당시 실행이며 31건에 합산하거나 현재 코드 전체 검사로 바꾸지 않습니다.
실제 Workbench·프로젝트 저장 및 다른 `ProjectWindow` 인스턴스 재열기를 사용하되
jobs 실행 경계는 기록 대역으로 두고, 호스트 프로그램 availability는 검사 fixture로
고정했습니다. 이는 실제 CAD 실행·export·OS 화면 검수가 아닙니다. 수정 전 중간
22건을 최종 결과에 합산하지 않습니다.

같은 원 QA는 이전 문서 후보 `65ebe7d`를 지속 읽기 실패의 실제 오류 안내 차단과
Ubuntu에서 Windows argv를 검사하는 fixture 전제 두 P2로 인도 보류했습니다.
후자는 소스 반례이며 실제 Ubuntu 실행 실패와 구분합니다. 그 외 지적의 명시 종결과
별도 공존 그래프·새 창 probe 1건 통과도 두 P2의 종결은 아닙니다. 이번 수정은 Windows
host 모델을 해당 flow에 명시하고, document-only 첫 열기 뒤 서로 다른 input/document/output·
연결·단위·stale의 저장/새 창 복원과 문서 우선 열기를 같은 영구 검사에 보완했습니다.
지속 읽기 실패는 신규 경로·동일 경로 ready 캐시·누락 문서 기본 등록 경로에서 확인하고,
metadata 불변 복구를 포함했습니다. 같은 원 비판자는 결합 `2f6b805`에서 두 P2를
각각 종결하고 새 P1/P2가 없다고 판정했습니다. 독립 delta 8건/skip 0과 지속 읽기
probe의 경고 1·Qt 미처리 예외 0·실제 경로/dirty 보존을 확인했으며 다른 실행과 합산하지 않습니다.

이후 `2f6b805`의 [CI41944510227](https://github.com/pikachu444/caelab-workbench/actions/runs/41944510227)에서
Product Python 3.11은 1488 passed/46 skipped, 실제 CalculiX·OpenCourant 작업은
성공했습니다. Product Python 3.12는 전체 회귀 79% 이후 job 15분 제한으로 취소됐고
최종 pytest 요약은 없습니다. 이를 CI 통과나 특정 제품 assertion 실패로 표시하지 않습니다.
두 환경의 Qt·SciPy 버전도 달라 timeout의 전체 원인은 미확정입니다.

기존 WB·원 QA의 격리 4검사 baseline/비교에서는 닫힌 소유 Qt 창의 잔존을 관측했고,
대상별 삭제 완료 시 7개에서 0개가 됐습니다. 단일 Windows 관측 pair를 일반 개선율이나
Linux CI 복구로 확대하지 않습니다. 이번 테스트 수정은 정상 닫기 수락 뒤 소유 대상에만
DeferredDelete를 완료하며, 이미 삭제된 Qt wrapper를 다시 읽지 않도록 Workbench 참조를
먼저 보관합니다. global 삭제·GC·제품 탐색·workflow·timeout·skip은 바꾸지 않았습니다.
작성자는 수정된 native GUI 모듈을 Python 3.13.5·Qt 6.9.1 offscreen·격리 INI로 한 번
실행해 **136 passed, 0 failed/error/skipped**, exit 0·외부 audit 이벤트 0을 보고했습니다.
실제 프로그램 탐색과 기존 검증·params를 유지한 이 로컬 결과를 이전 실행에 합산하거나
새 Linux 전체 CI 결과로 바꾸지 않습니다. 당시 문서 합성 시점에는 새 최종 head의
원 QA 확인과 필수 CI가 미완료였습니다.

[PR93](https://github.com/pikachu444/caelab-workbench/pull/93)의 원 QA 모듈
17건과 [CI 4작업 성공](https://github.com/pikachu444/caelab-workbench/actions/runs/41882182590)은
모듈 `6bf1fbb`의 기존 증거입니다. 소비자·이 현황 문서를 포함한 최종 결합 head의
원 QA 재검토나 CI로 바꿔 표시하지 않습니다.

그 뒤 최종 `db2b29a`는 같은 원 QA의 비판 종결과 문서·fixture delta 수용을 받았고,
[후보 CI41951900733](https://github.com/pikachu444/caelab-workbench/actions/runs/41951900733)의
4작업이 성공했습니다. Product Python 3.11·3.12는 각각 **1488 passed/46 skipped**이며
실제 CalculiX·OpenCourant 작업도 성공했습니다. 정상 병합 main `54d62f4`의
[자동 CI41953137200](https://github.com/pikachu444/caelab-workbench/actions/runs/41953137200)도
4작업 성공, 두 Product 환경은 각각 **1488 passed/46 skipped**입니다. 별도 실행을 합산하지 않습니다.
병합 후 새 clone의 전체 tree가 검토 후보와 일치했고 관련 **7 passed/0 skipped**를
Python 3.13.5·PySide6 6.9.1·offscreen·격리 INI에서 확인했습니다. 기존 frozen r2에는
이 CAD GUI 코드가 없습니다. 외부 CAD 실행·교환·전체 CAD→해석 과업 인수는 남아 있습니다.

## Native 선택 프레임 표시·번들 진단 통합 후보 — 2026-11-05

native 소스 `a3ea9bd`는 독립 `NativeAnalysisWindow`에서 선택한 run/frame의
기록된 VTU를 읽어 원 메시·절점/요소 ID·저장 scalar 성분을 그대로 표시합니다.
`Workbench.read_native_frame`과 기존 evidence 검증으로 실행 소유 경로·기록 프레임·
실제 소비 bytes의 SHA256을 확인하며 보조 `StructuralModel`로 재구성하지 않습니다.
해당 2026-11-05 후보에서는 새 응력·변형량·변형 배율을 계산하지 않고 원 components·NaN·partial·stale·선언 단위와
위치 미확인을 유지합니다. 기존 ParaView 전체 PVD 열기와 같은 실행의 전문가 자료 전달은 유지합니다.

읽기는 run 사본과 요청 token으로 백그라운드 처리하고 선택 변경·오류 때 이전 표시를
비우며 늦은 완료를 폐기합니다. 정상 poll은 같은 프레임을 반복 판독하지 않습니다.
기존 ‘프로젝트 다시 읽기’는 같은 run의 유효한 선택 frame을 유지한 채 한 번 재조회하고,
run이 달라지거나 프레임이 없으면 기존 기본/마지막 frame 선택을 따릅니다. 유한값이 없는
성분에는 숫자 범례를 표시하지 않고 ‘유한값 없음’을 안내합니다.

원 QA는 초기 `ea19c3f`에서 전값 결측의 0–1 범례와 일시 읽기 오류 뒤 같은 선택 복구 불가
두 P2를 재현했습니다. 작성자는 반박 근거 없음·수용으로 수정했으며 `fe61ee9`의 단일 frame
복구만으로는 복수 frame의 선택 보존을 충족하지 못한다는 재지적도 수용했습니다.
같은 원 비판자는 `a3ea9bd`에서 원 반례의 frame 0 유지·읽기 한 번 추가를 확인해
잔여 P2를 명시 종결했고 새 P1/P2가 없다고 판정했습니다. 마지막 독립 회귀 **2 passed**와
앞선 `fe61ee9` 영향 **6 passed**·`ea19c3f` 독립 **20 passed**는 각 실행의 범위입니다.
작성자 최종 관련 검사는 **84 passed/12 deselected**, 실패·오류·skip 0입니다.
외부 probe·실제 ccx·부모 창 관련 항목은 이 작성자 실행에서 제외했으며 전체 회귀로 쓰지 않습니다.
이 근거는 source/offscreen·실제 mapper 자료 검사이고 새 frozen·OS 실화면·전체 P4/P5 또는
same-frame 외부 API 인수가 아닙니다.

진단 소스 `14a495c`는 기존 desktop entry에 고정 명령
`--caelab-diagnostics --output ABS_NEW_DIR`를 추가합니다. 기존 출력 경로와 임의 module/script/code를
허용하지 않으며 기존 네 desktop module·solver gate를 유지합니다. 별도 자식 프로세스가
offscreen Qt paint와 고정 VTK primitive를 PNG로 저장하고 signature·decode·크기·비단일 픽셀을
검사합니다. VTK Finalize·소유 Qt 창 close·app.exec 반환 뒤에만 성공 JSON을 기록하며
인자/경로 거절은 exit 2, 진단 실패는 1, 성공은 0입니다. 내부 10초와 호출자 30초 제한을
구분하고 timeout·강제 종료를 정상 종료로 세지 않습니다. 작성자 source **19 passed**와
원 QA의 순수 **18 passed**·guard 정정 뒤 source-child **1 passed**는 별도 실행입니다.
같은 원 QA는 이 source 범위를 수용했으며 실제 frozen 진단 검증은 통합 후 새 build에서 남아 있습니다.

문서 합성 시점에는 두 단위와 이 현황을 결합한 후보의 정확 SHA에 대한 원 QA·관련/전체
회귀·필수 CI가 미완료였습니다. 이 새 source는 아래 기존 `54d62f4` 바이너리에 들어 있지 않습니다.

### 기존 54d62f4 로컬 시험 산출물과 인도 범위

source `54d62f4`의 기존 로컬 portable ZIP은 **384,668,555 bytes**,
SHA256 `9cd80948d66d2c2d4ae639c4c5ca1c790218d8d1087b98752406c609d215666c`이며
setup EXE는 **259,175,067 bytes**,
SHA256 `c7b820ef4a1514ad539c5bb66630aa8974c3353043b898e5b51ff317b24ec435`입니다.
이 산출물은 앞선 포터블·설치 compile 관측과 별도 후보이며 기존 r2를 설치·업그레이드하지 않았습니다.
같은 원 QA는 제한된 portable CAD 등록·저장·정상 종료·새 프로세스 재열기 기록을 수용했습니다.
CAD 열기 버튼은 해당 관측에서 비활성이고 샘플 등록은 vendor 파일 해석·외부 실행·교환 성공이
아닙니다. 마지막 선택 자동 복원·일반 INI 지속·clean Windows·VTK 검수도 이 근거로 승인하지 않습니다.

기존 54d 후보의 Tier1은 CLI 7/7·harness exit 0까지이며 제공된 Qt/VTK 진단 진입점이 없어
전체 Tier1 완료가 아닙니다. 다른 PC용 Tier2 체크리스트 최종 **10,003 bytes**,
SHA256 `b13a83f5e92aac47334705e6d9f8197be3b75092de6fdd1bb281900c281ca6c4`는
같은 원 QA의 문서 지적 두 건을 종결하고 인수됐지만 실제 19개 항목은 미실행입니다.
원 설치·프로젝트·설정은 보존하며 새 후보 build·전체 Tier1·후보에 맞춘 체크리스트 확인과
실물 PC 검수, 공개 릴리스는 별도로 남아 있습니다.

## 검사 결과의 범위

- PR57 후보 `fc10c84`의 [필수 CI 4종](https://github.com/pikachu444/caelab-workbench/actions/runs/41390631184)이 성공했고, 병합 `fc1626a`의 새 clone tree 일치와 관련 18검사를 확인했습니다. 이후 PR58–60의 전체 Windows 검증으로 합산하지 않습니다.
- 오래 실행한 Windows 전체 검사 결과는 **1160 passed, 20 skipped, 10 failed**입니다. 시작 snapshot과 실행 중 일부 subprocess 소스가 달라 최종 main의 고정 검증이 아닙니다. 최종 JUnit/log에는 실제 시작 명령·인터프리터 경로·고정 소스 SHA를 연결한 메타데이터가 없어 그 파일만으로 실행 환경을 독립 확정할 수 없습니다. 실패는 installer 3건, pythonw stream timeout 2건, UTF-8 프로젝트를 기본 cp949로 읽은 검사 1건, 기존 May 솔버 환경의 실제 RAD 4건입니다. 환경 부족·테스트 전제·제품 결함을 구별해 후속 처리합니다.
- 같은 pythonw 2건의 별도 실행은 통과했지만 장기 실행의 timeout 원인은 확정되지 않았습니다. 작은 재실행 통과만으로 전체 실패를 삭제하지 않습니다.
- 자동·합성 프로세스·Qt offscreen·실제 솔버·OS 화면 조작은 서로 다른 근거입니다. 종료 코드 0과 읽을 수 있는 결과도 물리 타당성·최종 제품 인도와 구별합니다.

## 과거 주소

기존 현황 항목의 링크는 아래 위치에서 유지합니다. 날짜별 수치·개인 환경·옛 재개 지시는 [항목별 고정 원문](docs/history/implementation-history.md#checkpoint)을 읽고 당시 기록으로 해석합니다.

<a id="calculixevaluator-동적-탐색-및-미사용-인자-정리-2026-11-02"></a>
<a id="스키매틱-자동-그리드-배치-및-openradioss-요약아웃라인-연동-2026-11-02"></a>
<a id="rad-w3-구현과-확인-상태-2026-11-02"></a>
<a id="windows-로컬-후속-확인-2026-11-02"></a>
<a id="prep-공용-위젯과-rad-파일-연결-2026-11-01"></a>
<a id="독립-전처리기-개발과-기존-연결-병합-2026-10-29"></a>
<a id="cad와-솔버별-전처리-분리-2026-10-29"></a>
<a id="mdo-doe-기법별-설정생성-예정-점-수연속-변수-수준값-및-민감도-중복-재분석-방지-38-39-40-2026-11-02"></a>
<a id="mdo-phase-3-구현수치-검증-windows-최종-인도-대기-2026-10-28"></a>
<a id="calculix-네이티브-치수-최적화sizing-optimization-벤치마크-완료-2026-10-27"></a>
<a id="mdo-정직화-작업-2026-10-27-task-codex-honest-remediation-001"></a>
<a id="mdo-수치-api-로컬-구현-2026-10-27"></a>
<a id="새-mdo-설계-2026-10-26-후속-요청"></a>
<a id="최신-확인과-남은-작업-2026-10-26"></a>
<a id="새-세션에서-이어갈-작업"></a>
<a id="1단계-종료-조건별-판정"></a>
<a id="독립-입력-적격성"></a>
<a id="다음-실행에-지정한-미사용-원-덱-후보"></a>
<a id="개선-계획-p1p7의-복구-현황"></a>
<a id="코드에서-확인한-범위와-남은-결함"></a>
<a id="stage-4-1-최적화-대시보드--로컬-구현"></a>
<a id="p1에서-바뀐-동작"></a>
<a id="p2-의존성시작-진단-수정"></a>
<a id="p2-프로그램-경계-정정"></a>
<a id="p3-사용자-파일저장프로그램-열기"></a>
<a id="p4-네이티브-실행결과-이력"></a>
<a id="p5-결과-전달독립-전문가와-검색-자료"></a>
<a id="p6-제안-검토같은-연구-재개"></a>
<a id="p7-보충-입력-확인과-ci"></a>
<a id="전문가-대화-화면-개선-중"></a>
<a id="부모-창-정보-표시-개선-중"></a>
<a id="앞선-정합성-변경에서-확인한-것"></a>
<a id="개발자-환경의-과거-실행-기록-이번-변경에서-재실행하지-않음"></a>
<a id="다음-순서"></a>
