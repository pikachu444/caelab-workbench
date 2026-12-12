# 작업 재개

**새 PC나 새 세션은 이 문서부터 읽고 [남은 작업 순서](#remaining-order)의 첫 미완료 항목을 이어갑니다.** 기준일은 2026-12-12입니다. 시작할 때 원격 main, 열린 PR·이슈와 대조하고, 다르면 실제 상태를 따릅니다. 항목을 끝내면 이 문서의 진행표와 순서도 같은 PR에서 고칩니다.

[전체 개발 계획](docs/review/2026-10-23-codex-improvement-plan.md#execution-order)과 [D01~D39 작업표](docs/specs/cae-research/IMPLEMENTATION_TASKS_ko.md#whole-backlog), Prep의 [단계 계획](https://github.com/pikachu444/caelab-prep/blob/main/docs/execution-stages.md#execution-order)은 2026-11-12에 쓴 문서라 D01~D03부터 시작하라고 안내하지만 이미 끝난 일입니다. 상세 요구와 완료 조건은 그 문서들을, 진행 상태와 다음 순서는 이 문서와 두 저장소의 CURRENT_STATE를 따릅니다.

<a id="progress"></a>

## 진행표

v1.0 기반과 Windows 통합 패키징이 main에 있습니다. "구현됨"은 코드와 회귀 시험이 있다는 뜻이며 인수 완료가 아닙니다. 합성 자료나 모의 실행으로만 확인한 부분은 "남은 확인"에 적었습니다. 이 표는 요약이므로, 항목을 닫기 전에는 [작업표](docs/specs/cae-research/IMPLEMENTATION_TASKS_ko.md#whole-backlog)의 해당 D 항목 "최종 확인"을 실제 코드와 대조합니다.

| 분야 | v1.0에 구현됨 | 구현된 항목의 남은 확인 | 남은 구현 |
|---|---|---|---|
| 전문가 자문 | D01 프레임 전달, D08 이론·문헌 질문, D09 원문 검색·근거 판정, D20 중 AI 읽기 도구 | D09·D20의 실제 AI 공급자, 실제 문헌·직접 고른 파일로 도구 왕복 | D20 관련성 판단의 별도 공급자 호출과 호출 예산 반영(현재는 로컬 문자열 대조), D21 수치 인용과 답변의 독립 검토 |
| 재료 연구 | D02 공통 자료 계약, D04 동정 서비스, D05 Prony 2항 동정, D06 저장·복구, D07 동정 화면, D18 연구창·프로젝트 연결 | D05·D07의 실제 측정 CSV로 동정 → 별도 시험 확인 → 저장 → 새 프로세스 재열기 | D12 Prony 전체 온도·항 수, D13 LAW33 발포체, D14 Ogden, D15 Drucker–Prager, D16 직교이방·XBP, D17 Johnson–Cook·Chaboche |
| 결과와 RP | D10 결과 변환 작업, D11 OpenCourant 결과 판독, D22 중 RP 수동 파일 준비 | D22의 실제 RP 첫 화면과 시간·필드·층 | D22 중 RP 자동 연결 |
| 전처리 | D03 표시 일괄 갱신, D19 중 LAW1 탄성 값 적용, D23 메시 편집 6종, D25 중 삼각형 엣지 분할 | D19 저장한 Workbench 평가 결과로 적용한 뒤 실제 해석 응답, D23의 실제 Starter/Engine 확인 | D19 LAW1 이외 지원 카드의 동정 계수와 곡선·축 적용, D23 일반 CAD 재메시, D25 나머지 편집 연산, D24 100만 요소 성능, D31 8개 제품 비교, D38 대표 조립 종단 연결 |
| 메셔와 형상 | Mesher V3.0 | CI에서 제외한 산업·실무 CAD 메시의 품질 실패 | V3.1 자유곡면 자동 분할, D26 선·셸면, D27 중립면, D28 Quad 확대, D29 Sweep Hex 확대, D30 혼합 전이, D39 Auto-Tet·형상 정리 |
| 연계·배포·인수 | D32 CAD·PrePoMax·MDO 연계, D34 Windows 통합 패키징 | D32의 실제 CAD → PrePoMax → CalculiX → ParaView와 MDO 설계 적용·재해석·연구 재열기, 보조 해석 창의 이력 보존, D34 설치본의 저장·재열기·실제 솔버·업데이트·복구, D33 Windows 실화면 | [#141](https://github.com/pikachu444/caelab-workbench/issues/141) 번들 라이선스 고지, D35 Code_Aster·FEniCSx 연결, D36 전체 인수. D37 검증 환경 준비는 병행 |

[#118](https://github.com/pikachu444/caelab-workbench/issues/118)의 개선 과제 24건 중 WB-01~06, WB-08, WB-09, WB-13, WB-17과 PR-03, PR-04를 main에 반영했습니다. 이 가운데 #127(WB-09), #131(WB-13), #135(WB-17)는 이슈가 열려 있으므로 완료 조건을 대조한 뒤 사용자에게 확인하고 닫습니다.

<a id="remaining-order"></a>

## 남은 작업 순서

1. **[#141](https://github.com/pikachu444/caelab-workbench/issues/141) Windows 번들의 제3자 라이선스 의무.** Gmsh(GPL) 라이선스 전문과 대응 소스 제공 방법, Qt/PySide6 라이선스 전문, VTK 저작권 고지를 넣습니다. GPLv3 전용인 Qt Virtual Keyboard 플러그인을 번들에서 뺍니다(Prep `scripts/packaging/`에 제외 처리가 있습니다). `windows-release-package.yml`의 caelab-prep 고정 커밋은 LICENSE·NOTICE가 없는 옛 버전이므로 올립니다. Qt 라이브러리는 사용자가 교체할 수 있어야 하고, Gmsh 소스 제공 안내는 배포 페이지에도 있어야 합니다. 통합 Setup·Portable과 Prep 단독 포터블이 모두 대상이며, 새로 빌드한 결과물을 풀어 직접 확인해야 완료입니다. 전체 완료 조건은 이슈를 따릅니다. 그 전에는 같은 워크플로의 업로드 단계(`if: false`)를 풀지 않고 설치 파일을 공개하지 않습니다.
2. **작은 정리:** [#125](https://github.com/pikachu444/caelab-workbench/issues/125) Windows에서 실패하는 시험 코드, [#133](https://github.com/pikachu444/caelab-workbench/issues/133) 시험 머리말 정정, [#132](https://github.com/pikachu444/caelab-workbench/issues/132) 자가 진단의 10초 제한. 간헐 실패하는 `test_reopen_restores_document_specific_reading_anchor_and_tail` 조사: 2026-12-12 CI의 Linux·Windows Python 3.12에서 같은 값(`2207 == 149`)으로 실패했고 같은 코드의 다른 실행은 통과했습니다. 대화 창을 다시 열 때 읽던 위치 대신 다른 위치가 보이는 제품 결함인지, 시험이 복원을 충분히 기다리지 않는 것인지 확인해야 합니다.
3. **결과를 믿을 근거:** [#130](https://github.com/pikachu444/caelab-workbench/issues/130) Prep 7부품 볼트 조립체부터 Workbench 실행과 반력 평형까지의 끝단 시험, [#129](https://github.com/pikachu444/caelab-workbench/issues/129) 해석해·표준 문제 검증 묶음.
4. **Prep 후속:** [prep #98](https://github.com/pikachu444/caelab-prep/issues/98) 큰 기준 해석을 CalculiX 반복 해법으로 바꿔 CI에 되돌리기, [prep #92](https://github.com/pikachu444/caelab-prep/issues/92)~[#94](https://github.com/pikachu444/caelab-prep/issues/94), CI에서 제외한 메셔 품질 실패(실제 결함이며 Prep CURRENT_STATE에 기록).
5. **구현된 항목의 남은 확인:** 진행표의 "남은 확인" 열. 실제 자료·외부 프로그램·AI 공급자가 필요하므로 준비된 것부터 진행하고, 없는 것은 사용자에게 알립니다.
6. **v1.1 확장:** 진행표의 "남은 구현" 열과 [#128](https://github.com/pikachu444/caelab-workbench/issues/128), [#134](https://github.com/pikachu444/caelab-workbench/issues/134). 어느 분야부터 할지는 사용자에게 확인합니다.

## 확정된 결정

- 두 저장소의 라이선스는 Apache-2.0입니다.
- CalculiX 전처리 화면은 PrePoMax가 전담하고, Prep 메시는 헤드리스 `export-calculix`로만 넘깁니다.
- Salome과 FEniCSx는 모든 환경에서, Code_Aster는 Windows에서 프로그램 목록에 숨깁니다. 기존 프로젝트의 선택과 저장된 경로는 유지합니다.
- [REA-BeidPrep](https://github.com/pikachu444/REA-BeidPrep)은 별도 제품 저장소입니다. 메셔 기술을 선별해 가져올 때만 참고합니다.

## 새 PC 준비

Git, Python 3.11~3.13이 필요합니다. Prep의 V3 메셔에는 CMake 3.18 이상과 Visual Studio 2022 C++ 빌드 도구도 필요합니다. 두 저장소를 같은 상위 폴더에 나란히 받습니다.

```powershell
git clone https://github.com/pikachu444/caelab-workbench.git
git clone https://github.com/pikachu444/caelab-prep.git
cd caelab-workbench
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[gui,rag,mdo,dev]"
cd ..\caelab-prep
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[gui,cad,dev]"
```

먼저 설치가 됐는지 짧은 시험으로 확인합니다. 아래는 caelab-prep 폴더에서 이어서 실행합니다.

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe -m pytest -q tests/test_document_core.py tests/test_project_roundtrip.py tests/test_cli_workflow.py
cd ..\caelab-workbench
.\.venv\Scripts\python.exe -m pytest -q tests/test_wb13_program_listing.py tests/test_preprocessor_ui.py
```

전체 시험에는 이미 알려진 실패가 있습니다. 새 실패와 구분하십시오.

- **Prep:** 산업·실무 CAD 메시 시험의 품질 실패는 실제 결함이며 아직 고치지 않았습니다. CI가 제외한 목록은 [prep-tests.yml](https://github.com/pikachu444/caelab-prep/blob/main/.github/workflows/prep-tests.yml)의 `--deselect`와 [Prep CURRENT_STATE](https://github.com/pikachu444/caelab-prep/blob/main/CURRENT_STATE.md)에 있습니다. `test_real_solver_response`는 메모리를 많이 씁니다. 변경한 부분의 시험과 CI 작업 단위로 실행하는 편이 안전합니다.
- **Workbench:** 이전 Windows PC에서는 `test_installer.py::test_archive_install_and_idempotency`(#125)와 `test_stage2_unified_packaging.py`의 `test_prep_entry_*` 2건이 실패했고, `test_gui_dependencies.py`의 `PIP_CHECK` 시험은 실행에 따라 실패했습니다.
- **GitHub CI:** Windows 작업은 시간 초과로 가끔 실패하며 매번 다른 시험이 걸립니다. 로그로 원인을 확인한 뒤 재실행합니다. `test_expert_window.py::test_reopen_restores_document_specific_reading_anchor_and_tail`은 시간 초과와 다른 간헐 실패입니다(남은 작업 2번).

CalculiX·PrePoMax·OpenCourant 등 외부 프로그램은 저장소에 없으므로 필요할 때 설치하고 [경로를 지정](docs/tutorials/workbench_quickstart.md)합니다. 외부 프로그램이 없어 건너뛴 시험은 통과가 아니라 미확인으로 보고합니다.

## 시작할 때 지킬 것

[AGENTS](AGENTS.md)의 시작 순서·소유권·검증·게시 규칙을 따릅니다. 제품 판단은 [DESIGN](DESIGN.md), 현재 구현과 미해결 항목은 [CURRENT_STATE](CURRENT_STATE.md)가 정본입니다.

1. 현재 checkout의 미커밋 파일, 브랜치·worktree, 원격 main, 실행 중인 소유 작업을 확인합니다. 기존 파일·자산·실행을 보존합니다.
2. CURRENT_STATE의 미해결 결함과 인도 조건을 최신 코드·PR·실제 자료에 대조합니다. 과거 담당 이름이나 PASS 문구를 현재 활성 세션·승인으로 사용하지 않습니다.
3. 이미 끝난 계산·공급자 호출·전체 회귀의 증거를 재사용하고, 변경·실패·구체적인 미확인 동작에 필요한 검사만 수행합니다. 실제 Windows 확인 절차는 [WINDOWS_CHECK](apps/workbench_qt/WINDOWS_CHECK.md)에 있습니다.
4. 현재 작업의 단일 편집자와 검토 대상을 정하고, 지적을 수정한 뒤 원 비판자의 재검토를 회수합니다. 부분 통과를 전체 제품 완료로 확대하지 않습니다.

예전 프로젝트·대화 대조값, 외부 자료 위치, 팀 기록과 Git 복구 묶음은 [과거 인계 원문](docs/history/implementation-history.md#recovery)에서 찾습니다. 당시 개인 경로·런타임·실행 명령을 새 환경에 그대로 적용하지 않습니다. 현재 경로와 자산 존재를 먼저 확인합니다.

새 세션의 실행·게시 권한은 사용자의 유효한 지시를 따릅니다. 이 문서는 새 계산·다운로드·LLM 요청이나 병합 권한을 부여하지 않습니다.

기존 절 주소는 위 과거 인계 원문으로 이어집니다.

<a id="새-세션-시작"></a>
<a id="기준과-작업-방식"></a>
<a id="이어서-할-실제-작업"></a>
<a id="확인한-시작-환경과-재개-대조값"></a>
<a id="현재-구현과-남아-있는-자료"></a>
<a id="팀-운영회의비판-기록-보존-위치"></a>
<a id="이전-메인이-실제로-놓친-일과-금지할-완료-주장"></a>
<a id="다음-세션의-완료-판정"></a>
<a id="권한-범위"></a>
