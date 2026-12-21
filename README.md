# caelab-workbench

## Windows에서 바로 시작

저장소를 받은 뒤 **[CAELab_Install_And_Run.bat](CAELab_Install_And_Run.bat)을 더블클릭**하세요. 처음 실행할 때 Python 3.11–3.13을 찾아 실행 환경을 설치하고 Workbench를 엽니다. 다음부터는 설치 정보와 실행 환경이 정상일 때 바로 열립니다.

왼쪽 **프로그램** 목록에서 CAELab Prep, OpenCourant 등 작업에 필요한 프로그램을 추가합니다. 상단 **허브 명령 리본**(`프로젝트 | 전처리·CAD 연결 | 해석 실행·모니터 | 결과·후처리 | 재료 연구실 | MDO 스튜디오 | 전문가 자문 | 시스템 진단`)과 **도구** 메뉴에서 **외부 프로그램 경로 설정...**, **재료 연구실**, **MDO 스튜디오**, **보조 결과 뷰어**, **시스템/번들 진단 실행**을 바로 열 수 있습니다. 외부 솔버와 전처리기는 별도로 설치합니다.

**지금까지의 진행표와 다음에 할 일은 [작업 재개](NEXT_SESSION.md)를 먼저 읽으세요.** 요구와 완료 조건은 [전체 개발 계획](docs/review/2026-10-23-codex-improvement-plan.md#execution-order)과 [작업별 파일·선행·다음 단계](docs/specs/cae-research/IMPLEMENTATION_TASKS_ko.md#whole-backlog)에 있습니다.

**외부 CAE 프로그램의 입력·실행·결과와 전문가 대화를 프로젝트로 관리하는 Windows용 Qt 워크벤치입니다.** CAD·메시·해석 조건의 정밀 편집은 각 전용 프로그램에서 수행합니다. Workbench는 파일 연결, 실행별 입력 사본·로그·결과의 출처, 저장과 재개를 관리합니다.

## 저장소 역할과 소유 범위 (2026-12-14 통합 방향)

| 저장소 | 정식 소유 범위 (목표 구조) | 현재 단계 / 상태 |
|---|---|---|
| [caelab-mesher](https://github.com/pikachu444/caelab-mesher) | Qt·Radioss·Prep 비의존 독립 CAD 메셔 백엔드 (`STEP`/`BREP` → `MSH`, 보고서 JSON, INP 등) | **Stage 2 진행 중** (`CLEAN` 메셔 분리 PR #2 드래프트) |
| [caelab-prep](https://github.com/pikachu444/caelab-prep) | 단일 정식 공용 CAE 코어·8개 프로그램 방식 GUI·OpenRadioss/OpenCourant 전처리기·메시 채택/솔버 게이트/Undo 계층 | **활성** (Stage 3~6에서 메셔 소비 전환 및 기능 통합 예정) |
| **caelab-workbench** (이 저장소) | 프로젝트·솔버 실행·결과 허브, 전문가 자문, MDO 스튜디오, Windows 통합 배포 묶음 | **현재 구현 기준** (Stage 7에서 `caelab-mesher` 포함 Windows 배포 통합 예정) |
| [REA-BeidPrep](https://github.com/pikachu444/REA-BeidPrep) | 원제품 동등성 비교·평가 기준 저장소 (`docs/reconstruction`, `scripts/evaluation`, 벤치마크 근거) | **Stage 1 출처 감사 완료** (Stage 3~6 이후 비교 기준 저장소로 전환) |

## 설계 변경을 해석하고 같은 결과로 자문받기

1. 전처리기에서 만든 CalculiX 입력 덱을 프로젝트의 해석 노드에 연결하고 단위를 확인합니다. Windows에서 [PrePoMax의 동봉 솔버](docs/tutorials/cad-file-handoff.md)를 쓰려면 PrePoMax.exe 경로를 지정하고 검색된 CalculiX 경로를 확인하세요. 기준 해석을 실행한 뒤 그 노드에서 [MDO Studio](docs/tutorials/01_end_to_end_calculix_mdo_guide.md)를 엽니다.
2. 실험계획에 따라 계산한 응답으로 대리모델을 학습합니다. 후보를 실제 솔버로 확인하고 변경 파일을 검토한 뒤 적용합니다. **현재 설계 재해석**을 따로 실행하면 이 계산이 원래 해석 노드의 이력에 남습니다.
3. 프로젝트를 다시 열고 해석 이력에서 새 실행을 직접 선택합니다. 설계를 바꾸거나 재계산해도 기존에 선택한 실행은 유지됩니다. ParaView에서는 전체 시계열을, PrePoMax에서는 같은 실행의 FRD를 엽니다.
4. 연결된 전문가 창에서 **첨부 자료 → 계산 결과 가져오기…**를 누릅니다. 전달받은 계산의 파일명·시각과 원하는 프레임을 확인합니다. 기존 대화는 이전 첨부를 유지하므로 필요하면 **이번 질문에 첨부**를 누릅니다. 질문을 보내기 전에 표시된 경로·프레임·단위와 **연결 설정**의 공급자를 확인하세요.
5. [문헌으로 질문할 때](docs/tutorials/workbench_quickstart.md#local-literature) **관련성 판정**에서 AI 판정을 선택하면 현재 답변 공급자에게 질문과 문헌 후보를 별도로 보냅니다. **AI 문헌 관련성 판정 (v2)**은 인용문이 원문에 한 번만 나타나는지 확인해 위치를 찾습니다. 판정과 답변을 합쳐 최대 4회 요청합니다. 기존 로컬 판정 설정은 추가 요청을 보내지 않습니다.

판정 도중 요청을 취소하거나 시간이 초과돼도 검색을 마친 문헌은 대화에 남습니다. **도구·근거 추적**에서 질문을 고르면 저장한 발췌문과 출처를 다시 읽을 수 있습니다. 보관 파일의 무결성을 확인할 수 없으면 본문을 표시하지 않습니다. 판정이 끝나지 않은 자료는 답변을 뒷받침하는 근거로 승인되지 않습니다.

## 재료 연구·전문가 자문·후처리 개발 현황

새 기능의 진행상태는 [사용자용 설명](docs/specs/cae-research/USER_PROGRESS_ko.md)에서 확인할 수 있습니다. 어떤 기능은 기존 코드에 있고, 어떤 계산은 별도로 시험했으며, 무엇을 앞으로 구현해야 하는지 구분했습니다.

개발을 맡길 때는 [작업표](docs/specs/cae-research/IMPLEMENTATION_TASKS_ko.md)와 [상세 명세서 안내](docs/specs/cae-research/README.md)를 이용하세요. 이 문서들은 개발 방법을 설명하며 새 기능 전체의 구현 완료를 뜻하지 않습니다.

## 현재 지원 범위 (`v1.0 Baseline` 1·2단계 통합)

- **재료 연구 v4 (`D18`)**: `MaterialStudyWindow`에서 선형탄성(`B-ELAS-1`, 전단 변형률 규약 `engineering`/`tensor` 검증) 및 점탄성(`B-VIS-TRS-1`) 동정·검증과 v4 프로젝트 영속 저장·Prep 라이브 적용(`MPa`/`Mg/mm^3` 정규화)을 지원합니다.
- **근거 기반 전문가 자문 (`D20`) 및 Prep→Workbench RP 실행 연결 (`D22`)**: `ExpertWindow`에서 근거 질의 도구(`cae-read-v1`), 오프라인 문헌 검색(취소·비밀 마스킹·유효 JSON 예산 절단 보장)과 대소문자 무감각 RP 입력 스테이징을 지원합니다.
- **통합 Windows v1.0 배포 (`Stage 2`)**: `scripts/build_v1_release.py` 및 `.github/workflows/windows-release-package.yml`을 통해 `CAELabWorkbench.exe` + `CAELabPrep.exe` + `caelab_v3_kernel.dll` + 상대 경로 `caelab-install-registry.json`이 통합된 **`CAELab_v1.0_Portable.zip`** 과 Inno Setup 6 기반 **`CAELab_v1.0_Setup.exe`** 를 생성하며, FHD(1920×1080)·QHD(2560×1440) 최대화 화면 기준 한국어 레이아웃을 검증했습니다.
- CalculiX 입력 실행·결과 전달, FreeCAD FEM 호환 경로와 FreeCAD CAD → PrePoMax → CalculiX 연결을 제공합니다. PrePoMax Windows GUI부터 솔버까지의 전체 흐름은 미검증입니다.
- 독립 전처리기 [CAELab Prep](https://github.com/pikachu444/caelab-prep)의 RAD·작업 문서 연결과 OpenRadioss/OpenCourant Starter→Engine 실행을 제공합니다. `anim_to_vtk`가 있으면 A### 결과의 형상과 출력된 절점 변위를 **선택 프레임 보기**에 전달합니다. 판독할 수 없는 프레임은 원본을 보존하고 해당 파일명을 표시합니다.
- 독립 전문가 창은 사용자가 선택한 입력·로그·결과로 대화합니다. 공급자 설정이 필요하며 제안만으로 원본 수정이나 계산을 실행하지 않습니다.
- 선택 도구인 MDO Studio는 CalculiX 덱의 스칼라 변수 연구를 지원합니다. 설계 적용은 INP 토큰 치환이며 CAD 재생성·재메시는 수행하지 않습니다.

네이티브 해석 창의 **선택 프레임 보기**에서 저장 VTU의 변위 크기 `|U|`·축 성분과 6성분 응력의 Von Mises를 선택할 수 있습니다. 범례에는 선언된 길이·응력 단위를 표시합니다. 원형(0x), 실변형(1x), 자동 배율과 등각·정면·평면·화면 맞춤을 한 줄에서 조작하며 원본 결과는 변경하지 않습니다. 변형에는 `mm` 또는 `m` 길이 선언과 원 좌표계에 맞는 D1/D2/D3 벡터가 필요합니다. 자동 배율은 최대 변위를 모델 최장축의 25%로 맞춥니다. 부모 **도구 → 보조 모델 / C3D10 결과 뷰어**는 별도 보조 창을 엽니다.

프로그램이 목록에 있다는 사실과 실제 파일 교환·계산·결과 판독 지원은 다릅니다. 확인한 환경과 남은 조건은 [CURRENT_STATE.md](CURRENT_STATE.md)를 확인하세요. 계산 완료나 최적화 결과가 구조 안전성을 보증하지는 않습니다.

네이티브 해석 창의 **도구 → AI 전문가와 결과 토론… (Ctrl+E)**, 툴바 **전문가 토론** 또는 로그·결과 아래 버튼으로 독립 전문가 창을 엽니다. 조회 중인 실행·프레임의 기존 판독 요약, 선언 단위, 실행·판독 상태와 최근 오류·경고를 질문 초안으로 전달합니다. 같은 실행·프레임의 열린 창은 작성 중인 질문을 보존하며, 다른 실행·프레임은 새 창으로 구분합니다. 원본 입력·로그·결과의 첨부는 전문가 창의 **계산 결과 가져오기…**에서 실행과 프레임을 확인해 선택하고, 질문 전송은 별도로 누릅니다.

## 수동/개발자용

Python 3.11 이상과 Git이 필요합니다. PowerShell에서 가상환경의 Python을 직접 실행하므로 환경 활성화나 실행 정책 변경이 필요하지 않습니다.

```powershell
git clone https://github.com/pikachu444/caelab-workbench.git
cd caelab-workbench
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[gui,rag,mdo]"
.\.venv\Scripts\python.exe -m apps.workbench_qt
```

**프로그램 추가**로 상자를 추가하고 프로젝트를 저장한 뒤 입력 파일과 연결을 지정합니다. FreeCAD·PrePoMax·CalculiX·ParaView·Prep·OpenCourant는 필요한 것만 별도로 설치합니다. 위 명령은 이 외부 프로그램이나 LLM 공급자를 설치·설정하지 않습니다.

원클릭 스크립트는 `-InstallOnly`(설치만), `-DryRun`(환경 점검), `-CreateShortcut`(사용자 바탕 화면에 바로가기), `-ForceReinstall`(의존성 재설치), `-Console`(콘솔과 함께 실행)을 받습니다. 자세한 실행·저장·재개는 [워크벤치 시작 가이드](docs/tutorials/workbench_quickstart.md)를 따르세요.

## 내장 SciPy 2D PDE API

FEniCSx 설치 없이 직사각형 영역의 정상 열전도/Poisson 문제
`-div(k grad(u)) = f`와 일반화 고유값 `K phi = lambda M phi`를 계산할 수 있습니다.
설치는 `python -m pip install -e ".[numerical]"`입니다. `nx`, `ny`는 방향별 셀 수이며
각 셀을 선형 삼각형(T3) 두 개로 나눕니다. 확산계수와 질량계수는 양의 상수입니다.

```python
import math
from caelab.pde.scipy_solver import solve_poisson_2d, solve_eigenmodes_2d
from caelab.solvers.pde_solver import SciPyPDESolver

rhs = lambda x, y: 2 * math.pi**2 * math.sin(math.pi*x) * math.sin(math.pi*y)
solution = solve_poisson_2d(nx=32, ny=32, rhs_func=rhs)
print(solution.values, solution.flux)  # q = -k grad(u), 면적 가중 절점 평균
result = SciPyPDESolver().solve_poisson_2d(rhs_func=rhs)
print(result.summary())
modes = solve_eigenmodes_2d(num_modes=3)  # M-정규화 모드, 일반적인 lambda
```

소스 기본값은 0, 경계 기본값은 전체 `u=0`입니다. `dirichlet_bc`에는 상수,
`f(x, y)` 함수 또는 `{"left": 1, "right": 0}`처럼 면별 값을 지정할 수 있습니다.
`neumann_bc={"top": g}`는 **`g=k du/dn`**이며 바깥 방향 열유속은 `-g`입니다.
미지정 면은 자연경계 `g=0`이고 순수 Neumann·상충하는 모서리 값은 거부합니다.
고유모드는 동차 Dirichlet 조건만 받으며 모드 수는 자유 절점 수보다 작아야 합니다.
고유값의 물리 의미는 확산·질량계수에 따르며 Hz로 자동 해석하지 않습니다.

`ResultSet` 호환 어댑터는 1부터 시작하는 절점 ID로 `u→displacements[0]`,
`qx,qy→stresses[0:2]`, `max(abs(u))→max_displacement`를 담고 PDE 전용 요약을 제공합니다.
`reaction_totals.fx/fy`는 **절점 flux 성분의 단순 합**으로 메시 의존 진단값이며
반력이나 경계 열수지가 아닙니다. 실제 스칼라 FEM 경계 반응은 `solution.reactions`입니다.
단위는 호출자가 일관되게 정하고 어댑터의 `units`에 선언하며 기본값은 미선언입니다.
이 슬롯을 구조 변형·Von Mises 계산에 사용하면 안 됩니다.

현재 범위는 2D 정상 계산 Python API입니다. 3D·시간적분·Workbench 작업 등록·VTU 생성과
`NativeResultView` 화면 연결은 포함하지 않습니다. 기존 FEniCSx 경로는 유지합니다.
`python -m pytest tests/test_pde_scipy_solver.py tests/test_pde_line.py -v`로 검증합니다.

`SciPyPDEEvaluator`는 외부 솔버 없이 순수 Python에서 DoE → PDE 해석 →
목적·제약 평가 → Pareto 선정을 연결합니다. `__call__`은 `StudyManager`에,
`evaluate_batch`는 `optimize`에 연결하며 변수 ID와 PDE 인자는 `variable_mapping`으로 지정합니다.
응답은 `max_temp`, `min_temp`, 절점 산술평균 `mean_temp`, 절점 열유속 크기 최댓값 `max_flux`와
`max_u`·`min_u`·`mean_u` 별칭입니다. 실패한 배치 관측은 빈 응답과 `valid=False`·이유를 보존합니다.

```python
from caelab.mdo import ContinuousVariable, VariableSpace, ObjectiveSpec, ConstraintSpec
from caelab.mdo import SciPyPDEEvaluator, StudyManager
from caelab.mdo.doe import DOEConfig, generate_design

space = VariableSpace(variables=(
    ContinuousVariable(id="k", name="Conductivity", unit="", lower=1, upper=5, initial=2),
))
evaluator = SciPyPDEEvaluator(variable_mapping={"k": "diffusion"}, default_rhs=100, nx=16, ny=16)
study = StudyManager(space=space,
    objectives=(ObjectiveSpec(id="cooler", response_id="max_temp", sense="MIN"),),
    constraints=(ConstraintSpec(id="cap", response_id="max_temp", kind="UPPER", limit=3),))
for point in generate_design(space, DOEConfig(method="lhs", n_samples=12, seed=42)).points:
    record = study.add_point(point.values)
    study.evaluate_point_with_evaluator(record, evaluator)
print(study.update_pareto_front())
```

동일 환경·동일 seed에서 DoE와 최적화의 수치·Pareto 결과를 정확히 재현합니다.
면별 `dirichlet_*` 매핑은 기본 `None`을 지정 면만의 Dirichlet 조건으로 바꾸고 나머지는 자연경계로 둡니다.
균일 상수·함수 기본값은 다른 면에도 유지하며, Dirichlet/Neumann 중복·모서리 충돌은 오류입니다.

## 문서

| 목적 | 문서 |
|---|---|
| 설치·프로그램 연결·해석·결과·전문가·저장 | [워크벤치 시작 가이드](docs/tutorials/workbench_quickstart.md) |
| 선택적 MDO 설치·연구·적용·재해석 | [MDO 실습 가이드](docs/tutorials/01_end_to_end_calculix_mdo_guide.md) |
| 실제 수행한 벤치마크와 입력·재현 조건 | [Sizing 벤치마크](docs/benchmarks/01_sizing_optimization_benchmarks.md) |
| WB-11 정확도 검증 묶음 · 해석해와 실제 솔버 결과 비교 | [CalculiX 5문제와 OpenCourant 탄성봉 충돌](docs/verification/accuracy_benchmarks.md) |
| 아직 실측하지 않은 산업 모델 목표와 후보 | [벤치마크 목표 사양](docs/benchmarks/commercial_mdo_benchmark_calculix.md) |
| 제품 정의·코드 구조·현재 상태 | [DESIGN](DESIGN.md), [ARCHITECTURE](ARCHITECTURE.md), [CURRENT_STATE](CURRENT_STATE.md) |
| 화면·차트의 의미 | [MDO 화면 참고자료](docs/tutorials/visual_mdo_guide.md) |
| 과거 구현·실패·정정의 원문 | [구현 이력](docs/history/implementation-history.md) |

## 개발과 문제 보고

[개발 규칙](AGENTS.md)을 먼저 확인하세요. GUI는 `apps/workbench_qt/`, 프로그램 연결은 `caelab/connections.py`, 실행 기록은 `caelab/native/`, 전문가 기능은 `caelab/assist/`, MDO는 `caelab/mdo/`에 있습니다.

MDO의 `MDOStudioWindow`는 Workbench를 통해 `caelab.mdo`의 `VariableSpace`(변수), `StudyManager`(연구·설계점), `TemplateDeck`(덱 치환)을 사용합니다. 독립 진입점은 `python -m apps.workbench_qt.mdo_studio`이며 위 가상환경에서는 다음처럼 실행합니다.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[mdo]"
.\.venv\Scripts\python.exe -m apps.workbench_qt.mdo_studio
```

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[gui,mdo,rag,dev]"
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe scripts/check_doc_sync.py --mode pre-push
```

문서 동기화의 `pre-push` 검사는 커밋된 브랜치 차이를 대상으로 하므로 미커밋 diff도 확인해야 합니다. Qt offscreen 검사는 실제 화면 조작·외부 솔버 검증과 구분합니다. [Issues](https://github.com/pikachu444/caelab-workbench/issues)에 버전·환경·재현 순서와 비밀정보를 제거한 로그를 첨부해 문제를 보고할 수 있습니다. CAELab Workbench는 [Apache License 2.0](LICENSE)으로 배포합니다([NOTICE](NOTICE)). 함께 쓰는 외부 프로그램·라이브러리의 라이선스와 Gmsh 결합 배포물의 GPL-3.0 서면 소스 제공은 [THIRD_PARTY.md](THIRD_PARTY.md)를 확인하세요. Windows 번들에도 LICENSE, NOTICE, THIRD_PARTY.md, 제3자 라이선스 및 Gmsh 서면 소스 제공서를 함께 넣습니다.
