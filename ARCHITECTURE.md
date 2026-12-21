# 구조

MDO 구현: 수치 API는 `caelab/mdo/`, 실행·저장·출처·현재 설계 적용은 `MDOStudyService`가 소유한다. 독립 Studio는 Study Tree, Setup Dock, 설계점 표, 다섯 시각화 영역을 제공한다. 부모/보조 창 → Workbench → 독립 프로세스와 Studio → 서비스 → JobManager 경계를 유지한다. 실제 검증 결과와 미완료 인도 조건은 CURRENT_STATE에 구분한다.

기준은 이 저장소 DESIGN.md의 제품 정의와 5가지 결정입니다. 과거 변경·실행 기록은 [구현 이력](docs/history/implementation-history.md)에서 확인합니다. 목표 구조와 현재 구현을 구분하며, 기존 저장소의 문서는 이식 근거 자료로만 사용합니다.

## 설계 원칙 (목표)

- **연결이 본선입니다** (`caelab/connections`). FreeCAD는 CAD를 담당하고 STEP를 전문 전처리기로 넘깁니다. CalculiX는 PrePoMax 우선·FreeCAD FEM 호환, Code_Aster는 Salome-Meca 경로를 평가합니다. OpenRadioss/OpenCourant는 전처리 후보를 검증하며, 2026-12-14 승인된 4저장소 통합 구조에서는 독립 CAD 메셔 엔진(`caelab-mesher`, Stage 2 분리 중)과 단일 정식 공용 코어·전처리기(`caelab-prep`)로 역할을 분리하고 Workbench는 실행·결과·프로젝트·Windows 배포 허브(`Stage 7` 통합 예정)를 소유합니다(`REA-BeidPrep`은 원제품 비교·평가 기준 저장소로 전환). 워크벤치는 연결 프로그램들을 찾고, 상태를 보여주고, 파일을 넘겨 실행합니다.
- **자체 변환기는 보조입니다** (`caelab/solvers`). 네이티브 전처리기가 없는 솔버 경로에서만 쓰며, 지원표는 변환기 안에 한 곳에서 선언합니다.
- **자체 공통 형식은 작게 유지합니다.** 프로젝트·파일·작업 관계와 토론 근거로 쓸 결과 요약(`caelab/result_summary`)을 공통으로 둡니다. 기존 모델 스키마(`caelab/model`)는 보조 변환기와 검사·실행 경로의 내부 표현으로 제한할 대상이며, 현재 제품 경로에서의 분리는 아직 끝나지 않았습니다.
- 입력 검사만 하고 허용 목록은 없습니다 (`caelab/validate`). 검증 사례가 없다는 이유로 실행을 막지 않고, 결과에 검증 상태를 표시합니다.
- 실행 소유는 JobManager 하나, 명령 경로는 Workbench 하나로 모읍니다 (`caelab/jobs.py`, `caelab/workbench.py`). 프로젝트 화면의 외부 프로그램 열기와 네이티브 계산·취소도 이 경로를 사용합니다. 보조 솔버의 동기 실행은 남아 있습니다.
- 프로젝트를 여는 것만으로는 계산이나 LLM 호출이 일어나지 않습니다.

## 현재 범위

- 연결 층: 프로그램 10종 등록(FreeCAD·PrePoMax·CAELab Prep·Salome·Gmsh·CalculiX·Code_Aster·OpenCourant·FEniCSx·ParaView), 명시 환경변수·설치 레지스트리·PATH 순 탐색과 실패 이유 표시. FreeCAD·PrePoMax·CAELab Prep·Gmsh·ParaView의 파일 열기 인자·작업 폴더·환경을 구성하고 Workbench가 JobManager에 실행을 요청합니다. 나머지 프로그램의 등록이 파일 열기·계산 지원 완료를 뜻하지 않습니다.
- 네이티브 프로젝트: `caelab/project.py`는 고유 노드 ID, 입력/출력 파일 참조와 SHA256 개정, 단위와 출처, 연결·위치를 `project.json`에 원자적으로 저장합니다. 내부 참조는 프로젝트 위치 기준의 상대 경로로, 외부 참조는 절대 경로로 저장합니다. 다른 이름으로 저장하면 소유 실행 저장소와 대화·자산은 복사하되 일반 CAD·INP 문서는 기존 원본 참조를 유지합니다. 입력 변경·누락·실패는 연결된 하위 출력을 오래된 상태로 표시합니다. 기존 `model.json`은 보조 구조 모델용으로 유지합니다.
- 부모와 Studio의 프로젝트 저장은 같은 파일 잠금 안에서 이전 개정과 대조합니다. 다른 창이 먼저 저장하면 뒤늦은 저장은 거절하고 해당 창의 미저장 편집은 유지합니다. 외부 편집기는 이 협력 잠금을 따르지 않을 수 있습니다.
- 프로그램 제거·복원: 제거한 노드는 `removed_nodes`에 원 ID로 보관하며 연결은 복원하지 않습니다. 연결 해제는 비활성 직접 입력까지 비우고 하위 출력을 무효화합니다. 구조 편집은 후보 모델의 파일 확인까지 성공한 후 적용하므로 읽기 실패로 부분 변경을 남기지 않습니다. 보관 노드에도 원본 덮어쓰기 방지·상대 경로·다른 이름 저장의 경로 재기준화를 적용합니다. 새 저장 형식은 버전 3이며 버전 1/2도 읽습니다. 구버전 프로그램은 새 형식을 거절해 보관 정보를 조용히 버리지 않습니다. 제거는 실행 저장소 잠금과 전체 진행 상태를 확인하며 파일·계산·대화를 삭제하거나 독립 프로세스를 종료하지 않습니다. 미저장 편집은 다른 창에 즉시 전달하지 않고 기존 저장 파일 변경 감지 계약을 유지합니다.
- 결과 요약: 결과의 solver_id와 선언 단위를 보존한다. 누락 수치는 null/미확인으로 남기며 단위를 추정하지 않는다. 미터·밀리미터 환산은 선언된 길이 단위에만 적용한다.
- 네이티브 계산: `caelab/native/input_snapshot.py`가 원 덱과 INCLUDE 원본을 바이트 그대로 수집하고 실행 복사본의 경로 토큰만 바꿉니다. 따옴표로 감싼 INCLUDE 파일명의 공백을 보존하며, 따옴표 없는 모호한 경로는 거부합니다. 작업 스레드가 해시·프로세스·판독을 수행하며 GUI 조회는 저장 상태를 읽습니다. `run_store.py`는 실행별 입력 개정·단위·명령·로그·종료 상태·출력 해시를 원자적으로 기록합니다. OS 파일 잠금으로 같은 기록 폴더의 계산 제어자를 하나로 제한하고, 잠금이 없는 미종료 작업은 interrupted로 복원합니다. 저장된 PID로 프로세스를 종료하거나 자동 재실행하지 않습니다. 취소는 소유한 프로세스 그룹/Windows Job과 판독 작업에만 적용합니다.
- 네이티브 결과: `caelab/native/results.py`가 FRD의 단계·증분·필드·성분과 노드/요소 ID를 보존해 VTU/PVD를 만듭니다. DAT의 마지막 프레임 집합별 값은 별도로 보존합니다. 부분 필드는 누락 값을 NaN으로 남기며 원 힘을 반력으로, 미선언 단위를 특정 단위로 바꾸지 않습니다. 프로세스 종료와 readable/partial/unsupported/missing/failed 판독 상태는 별개입니다.
- CalculiX 2.22의 알려진 복합재 FRD 호환: 형상 전에 단일 정규 생산자·버전 헤더가 확인되고 유효 요소 기록이 양수 선언 개수를 초과하면 모든 요소를 보존하되 경고와 partial 상태를 남깁니다. 요소 부족·잘못된 ID·연결·블록 종료 누락은 계속 거부합니다. 이 예외를 적용한 파일의 뒤늦거나 상충하는 헤더도 거부하며, 선언 개수가 맞는 일반 파일의 기존 메타데이터 허용 범위는 유지합니다.
- 결과 전달: `native/evidence.py`는 종료된 실행의 원본/실행 입력·INCLUDE·출력·로그를 별도 자산으로 복사하고 해시·단위 출처·선택 프레임을 고정합니다. 직접 고른 파일도 같은 저장 형식으로 읽지만 실행 대응은 미확인입니다. ParaView는 PVD와 모든 참조 VTU의 저장 해시를 확인한 뒤 실제 파일을 엽니다. 전체 시계열 열기와 전문가의 한 프레임 요약은 구분하며 DAT 값은 FRD와 합치지 않습니다.
- 독립 전문가: `apps/workbench_qt/expert_window.py` → Workbench → `assist/discussions.py` → 기존 Discussion/공급자/검색 경로입니다. `expert_chat.py`는 저장 원문을 바꾸지 않고 Markdown 대화·사람용 출처와 제안·입력 동작을 표시합니다. HTML과 외부 리소스를 불러오지 않으며 제품 내부 덤프는 화면에 표시하지 않습니다. 문서별 읽던 위치와 하단 따라가기 상태는 로컬 Qt 설정에 저장하며 대화 문서의 원문과 스키마는 변경하지 않습니다. 대화 JSON과 상대경로 자산은 질문별 근거·실제 제공자료·역할·공급자·인용 검사·미적용 제안을 유지합니다. 원자 저장·개정 대조·OS 잠금으로 동시 저장/질문을 제한하고, 일반 저장은 기존 발언·제안·근거를 변경하지 못합니다. 모델 호출은 명시적인 질문에서만 시작합니다.
- 전문가 요청의 정책 기본값은 자료 검증·검색·prompt 준비 20초, 공급자 응답 60초, 전체 관리 대기 85초입니다. caller의 단일 monotonic 시작점으로 준비 마감을 정하고, 준비·전환 비용이 공급자 응답 예산을 소모하지 않도록 합니다. 응답 수신 후에도 마감·취소를 재확인해 늦은 답변을 저장하지 않습니다. stage 알림은 Qt나 문서를 직접 쓰지 않으며 GUI QTimer가 현재 요청 token의 알림만 표시합니다. 취소·완료·이전 요청의 뒤늦은 알림은 표시하지 않습니다. 새 turn의 stage 기록은 준비/응답을 구분하고 legacy 기록에 stage가 없으면 추정하지 않습니다. 이 관리 상한은 초기 문서/설정 읽기나 블로킹 파일 IO·원격 서비스의 확실한 종료 시한을 보장하지 않습니다. 표준 HTTP의 소켓 제한과 공급자별 취소를 적용하되 임의 Python 공급자 스레드를 강제 종료하지는 않습니다.
- 제안 검토: 명시적인 원본 대조·거절만 제안 상태와 검토 이력을 갱신합니다. 대상은 보존 근거의 원본 input/include이며, 실행용 복사본을 편집 대상으로 삼지 않습니다. 원본 전체 입력/INCLUDE와 보존 자산이 유효해도 상태는 전용 프로그램 수정 필요이며 자동 적용은 지원하지 않습니다. 실제 파일 수정과 다음 계산은 별도 사용자 행동입니다. 과거 제안의 파일 출처는 프로젝트 이동이나 새 결과 첨부로 다시 쓰지 않습니다.
- 보조 변환기: CalculiX 1종. 입력·지원 검사 뒤 덱을 생성하고 ccx를 실행한다. 미방출 조건·옵션은 객체 위치와 함께 거부한다. FRD/DAT의 최종 프레임·요청 필드를 검사하며 실행·판독 오류는 failed와 디스크 로그로 남긴다. 이 지원표는 네이티브 덱 실행에 적용하지 않는다.
- 새 MDO 수치 엔진 (`caelab/mdo`): 변수·목적함수·제약·DOE·대리모델(Kriging/RBF/PRS)·최적화(SLSQP/DE/NSGA-II)·Pareto·민감도(Sobol/Morris) 8대 코어와 StudyManager, INP 파라메트릭 덱 바인딩(`TemplateDeck`), 결과 스칼라 축소 추출(`responses.py`)의 구현을 제공한다. API 존재와 GUI 연결·실제 솔버 검증 완료는 구분한다. Qt나 레거시 코드를 일절 가져오지 않으며, 선택적 라이브러리는 안전한 런타임 검사로 관리된다.
- 기존 수치 경로: 레거시 수치 구현과 `optimization_panel.py`는 제거되었다. `caelab/numerical`에는 보존용 `__init__.py`만 남아 있다. 새 MDO의 구현 소유자는 `caelab/mdo/`이며, 레거시 디렉터리 제거와 전체 기능 인도는 별도 판정이다.
- PDE 라인: `caelab/pde` — FEniCSx(dolfinx) 실행 환경. 공통 모델 스키마에 넣지 않고 자체 형식을 유지한다.
- GUI: PySide6 (`apps/workbench_qt`). 부모는 빈 프로젝트에서 사용자 파일과 여러 프로그램 상자를 등록·연결하는 화면입니다. `native_analysis`의 별도 프로세스에서 실제 INP를 읽기 전용으로 확인하고 비동기 계산·취소·실행 선택·로그·결과 프레임을 조회합니다. 현재 입력과 조회 중인 과거 실행은 구분하며 파일 선택이나 프로젝트 재열기로 계산하지 않습니다. `expert_window`는 별도 진입점과 대화 문서를 가지며 자료 미리보기와 질문 근거 선택을 분리합니다. MDO Studio(`apps/workbench_qt/mdo_studio/`)는 `--study`, `--project`/`--node`, `--read-only` 진입점을 제공합니다. Tree/Setup은 이름 있는 독, 중앙은 설계점 표와 Pareto·Parallel·Surface·Sensitivity·Convergence 탭입니다. 숫자 스냅샷과 ID 기반 프록시가 정렬·필터·선택을 연결하고, 계산·모델 학습·표면 예측은 작업 스레드에서 수행합니다. VTK를 사용할 수 없는 환경의 표면은 명시적인 2D 대체 표시이며 3D 검증 통과로 세지 않습니다.

## 새 솔버 추가 체크리스트

1. **실행 등록** — 이미 `ProgramStatus`가 있는 솔버라면 제품 코드의 최소 변경은 `caelab/native/adapter.py` 한 파일입니다. `solver_id`, `name`, `input_extensions`와 `build_run_request(status, workdir, input_path)`, `collect_results(workdir, *, check_cancelled)`, `expected_output_names()`를 구현하고 `_ADAPTERS`에 등록합니다. 외부 어댑터는 `register_solver_adapter(instance)`를 호출합니다. 새 프로그램의 설치 탐색·실행 명령이 필요할 때만 `caelab/connections.py`의 `ProgramSpec`과 명령을 추가합니다.
2. **입출력** — 기본 입력은 원래 이름과 바이트를 유지한 단일 파일입니다. 의존 파일이 있으면 `snapshot_input`에서 실행 사본과 `execution_input`을 기록합니다. 출력은 실행 폴더 기준 상대 경로를 대표 파일 순서로 반환합니다. 판독기는 `status`, `frames`, `exchange_files`, `summary`, `warnings`를 반환하고 가변 파일명은 `primary_native_output`과 `native_files`로 알립니다. 별도 판독기는 `caelab/native/<solver>.py`에 둘 수 있습니다.
3. **선택 기능** — `default_units`는 단위 선언이 없고 솔버 규약이 확정된 경우에만 씁니다. `reaction_components`의 기본값은 `("fx", "fy", "fz")`입니다. `viewer_formats`에 프로그램별 (형식, 파일명)을 지정하며 같은 형식은 한 파일만 가리켜야 합니다. 근거 역할은 기본적으로 확장자이며 `evidence_candidates(result)`로 바꿀 수 있습니다. 같은 역할이 여러 개면 수동 첨부는 파일명으로 하나를 식별해야 합니다. 복사본을 외부 실행 없이 읽는 `collect_evidence(workdir)`가 없으면 원본만 보존하고 판독은 `unsupported`로 남깁니다. 입력 발췌는 `model_text`로 바꿀 수 있습니다.
4. **검사** — `tests/test_wb10_solver_abstraction.py`처럼 제출·재열기·선택 결과·해시 불일치·근거·단위를 확인합니다. 보조 구조 모델까지 지원할 때만 `caelab/solvers/<solver>.py`와 `caelab/solvers/__init__.py`의 `CONVERTERS`를 추가합니다. 어댑터 등록과 실제 솔버·GUI·MDO 지원은 별도로 검증합니다.

## WB-10 공통 경로 점검 (#128)

아래 경로는 `caelab/` 기준입니다. 기본 제공 네이티브 어댑터 4종은 단위를 가정하지 않습니다.

| 구분 | 경로 | 변경 또는 유지 이유 |
|---|---|---|
| 공통 변경 | `native/adapter.py`, `native/run_store.py` | 결과 우선순위·근거 역할·뷰어·단위·반력 성분을 등록 정보로 조회합니다. 기존 API와 솔버 ID가 없는 과거 실행의 기본값은 `DEFAULT_SOLVER_ID`로 보존합니다. |
| 공통 변경 | `jobs.py`, `native/input_snapshot.py` | 단일 파일에 INP 문법을 적용하지 않습니다. 실행 사본·출력·교환 파일을 어댑터와 판독 결과에서 얻고 실행 종료 시점의 원본 보존과 변환 준비를 훅으로 분리했습니다. |
| 공통 변경 | `model_execution.py` | 보조 모델의 덱 작성 후 같은 어댑터로 입력을 보존합니다. 실행·판독은 기록한 덱을 사용하고 모델의 단위 선언을 기본값보다 우선합니다. |
| 공통 변경 | `workbench.py`, `native/code_aster.py` | 판독기가 선택한 파일을 해시가 기록된 출력에서 우선 찾습니다. Code_Aster는 실제 선택한 파일명을 반환합니다. 미등록 솔버에 FRD/DAT를 대입하지 않습니다. |
| 공통 변경 | `native/evidence.py`, `result_summary.py` | 근거 복사·판독·입력 발췌·뷰어 형식과 프레임 문구를 분리했습니다. 해시 불일치 파일은 판독에서 제외합니다. 구조 결과의 `reaction_totals`는 키를 유지하고 값이 있는 Fx·Fy·Fz만 0을 포함해 표시합니다. |
| 전용 유지 | `native/adapter.py`의 각 구현, `native/input_snapshot.py`, `native/results.py`, `native/evidence.py`, `result_summary.py`의 전용 함수 | CalculiX의 INP/INCLUDE, FRD/DAT 원문·집합 의미, 기존 근거 대조 문구와 `preserved_frd` 복구는 해당 형식에만 유효합니다. Radioss의 Starter/Engine 종료 검사·변환과 Code_Aster·LS-DYNA 판독도 전용입니다. |
| 전용 유지 | `solvers/calculix.py`, `solvers/__init__.py`, `solvers/pde_solver.py` | 보조 변환기는 덱·구속 조건을 알고 반력을 계산합니다. 원래 FORC/DAT 힘을 반력으로 간주하지 않습니다. 별도 PDE API의 같은 키는 절점 유속 합이므로 전용 요약을 씁니다. |
| 전용 유지 | `workbench.py`의 Studio 진입점, `mdo/service.py`, `mdo/{inp_binder,native_endpoint,native_responses,calculix_evaluator,responses,__init__}.py` | Studio의 네이티브 연구는 CalculiX INP 치환, STA 종료 판정, FRD/DAT 응답과 재실행 출처를 검증합니다. Code_Aster·OpenRadioss MDO는 지원하지 않습니다. |
| 전용 유지 | `native/result_adapters.py`, `assist/{experts,query_tools,dat_delivery,numeric_delivery,numeric_citations}.py` | 고정한 CalculiX 프레임·DAT 집합과 해시를 대조하는 수치 조회·인용·전달 계약입니다. 다른 형식에 같은 검증을 적용하지 않습니다. |
| 전용 유지 | `connections.py`, `materials/adapters/linear_elastic.py`, `assist/{knowledge,query_language,rag,provider_steps}.py` | 각각 실행 파일 탐색·프로그램별 인자, 전용 재료 카드, 매뉴얼 검색·별칭·합성 연결 검사입니다. 공통 실행의 결과 선택에 쓰이지 않습니다. |

## MDO 입력·출처 경계

- 연구는 사용자 CalculiX 덱의 명시적 토큰을 바인딩한다. 토큰 치환으로 외부 CAD가 갱신되거나 재메시된다고 가정하지 않는다.
- GE 예제는 미계산 목표 사양이다. 합성 관측값·난수 시간과 암묵적 테스트 큐브 실행은 제품 결과 경로에 두지 않는다.
- 실제 설계점과 대리모델 후보를 구분한다. 제약 탐색은 저장된 모델을 사용하고 실제 확인은 별도 JobManager 실행이다. 현재 설계 재해석도 적용과 별도 명령이며 그 실행의 전체 필드 파일을 ParaView에 전달한다.
- 프로젝트에 연결된 현재 설계 재해석은 활성 입력, 단위, 상위 파일을 해석 노드와 공유한다. JobManager는 실행 직전 복사한 루트와 INCLUDE가 적용본과 같은지 검사하고, 실행 스냅샷의 `applied_design`에 연구·설계점·배치 ID를 기록한다. 중단 후 복구는 이 세 ID로 같은 노드의 다른 해석을 구별한다. 선택된 실행은 사용자가 바꿀 때까지 유지한다. 일반 설계점과 대리모델 후보 확인은 연구별 임시 덱을 사용한다.
- 서비스가 관리하는 실제 응답 판정은 종료 코드·원로그·최종 STA 단계/시간·완전한 FRD 필드·입출력 해시를 함께 확인한다. 현재 완료 판정으로 검증한 부분집합은 기본/단위 시간의 기계 정적 단계이며, 비단위 시간·다른 절차를 정상 완료로 추측하지 않는다. 원 솔버 실행 기록은 보존한다.
- 현재 설계 적용은 원본과 INCLUDE의 해시 확인, 각 파일 백업, 저널, 임시 파일과 원자적 치환, 메타데이터 커밋을 잠금 범위 안에서 수행한다. 다중 파일 시스템 전체의 원자성을 주장하지 않으며 중단 시 저널로 복구한다. 실패 시 이전 current-point와 current-rerun 관계도 보존한다.
- 프로젝트 연관 스터디의 실제 실행은 부모의 평평한 RunStore에 저장한다. 스터디 Save As는 부모 관계를 바꾸지 않는 독립 복사본이며 JSON과 `.mdo-data`가 소유 모델·실행을 함께 보존한다. 소유 경로는 상대 참조, 외부 INP는 원본 참조를 유지한다. 읽기 전용 열기는 저장·복구 쓰기를 수행하지 않는다.
- 실제 사용자 절차와 출력 단위는 [CalculiX MDO 가이드](docs/tutorials/01_end_to_end_calculix_mdo_guide.md), 검증 상태는 CURRENT_STATE를 따른다.

프로그램 노드의 `mdo_study` 파일 역할은 저장된 스터디 관계를 나타냅니다. 프로젝트 재열기에서 이를 보존하고, 메타데이터의 변경·누락은 `issues`로 알리되 솔버 입력·결과와 연결된 후속 프로그램을 무효화하지 않습니다. 이 역할을 물리 입력·출력 연결로 지정할 수는 없습니다.

프로젝트의 다른 이름 저장은 복사할 각 MDO 스터디의 편집 잠금을 함께 얻습니다. 편집 중인 Studio가 있으면 창을 닫은 뒤 다시 저장하도록 안내하고, 복사 중 추가·제거된 스터디도 검사하여 불완전한 대상 저장소를 남기지 않습니다.

## 아직 없는 것

- 사용자 네이티브 입력부터 결과 열기·토론·저장/재개까지의 본선 연결은 진행 중입니다. 개별 프로그램 설치·연기 테스트를 전체 연결 완료로 세지 않습니다.
- 기존 `autonomous-cae-lab/apps/research/expert_window.py`와 대화 문서의 진입점·저장·늦은 응답 처리 방식을 조사했습니다. 기존 MaterialDocuments/CoSTORM/Client 서비스 전체를 복사하지 않고 이 저장소의 Discussion·공급자·검색·atomic_json·FileLock을 재사용해 독립 창을 연결했습니다. 실제 로컬 OpenAI 호환 LLM 요청은 60초 제한으로 답변 없이 종료됐고, 실패 기록의 저장·재개를 확인했습니다. OpenScience 공급자는 원본 host의 실행 방식을 재사용해 기존 Windows 로그인·고정 실행 파일을 읽고, 도구를 허용하지 않는 임시 설정에서 질문만 전송합니다. 원본 설정과 인증 파일은 변경하지 않으며, 요청별 취소 훅을 통해 소유 CLI를 정리합니다. 공개 FreeCAD A/B 사례에서 기존 구독의 실제 수렴·재료 답변과 원자료 대조, 같은 대화의 저장·재열기를 확인했습니다. 연구팀 흐름 전체의 품질과 남은 GUI 검증 범위는 CURRENT_STATE.md에 구분합니다.
- Windows 실화면 검증 여부는 별도로 기록합니다. 아래 플랫폼 정보와 Linux 개발 환경 기록만으로 Windows 사용 가능 또는 전체 GUI 완료를 선언하지 않습니다.

## 플랫폼별 실행 전제

| 경로 | 현재 코드·매니페스트 범위 | 남은 확인·구현 |
|---|---|---|
| Linux 설치 도우미 | AppImage·압축 파일·micromamba·수동 파일 등록 경로. Code_Aster는 .sif와 Apptainer 래퍼 | 개발자 설치 기록과 새 환경의 실제 실행 확인을 구분 |
| Windows 설치 도우미 | 배포 검증 상태와 installer_support=not-implemented를 구분. 설치 요청은 not-implemented·종료 코드 1, 레지스트리·셸 스크립트를 만들지 않음 | Windows 네이티브 설치·실행·검증 구현. Linux 대상으로 강제 지정해도 Windows 호스트에서 실행하지 않음 |
| Windows의 Code_Aster | 검증하지 못한 MSI 파일명을 제거하고 배포 안내 페이지만 유지. execution_environment=unresolved. .sif 래퍼는 Linux 경로에만 있음 | 네이티브 배포 또는 WSL2 경로 선택·확인. 현재 WSL 호출·경로 변환 구현 없음 |
| Windows의 FEniCSx | 매니페스트에 WSL2에서 Linux 항목을 사용한다는 안내 | Windows 앱에서 WSL 실행 환경·파일·작업을 연결하는 구현 |
| 연결 층 | 환경변수·설치 레지스트리·PATH 탐색, 네이티브 GUI별 파일 인자·cwd/env, 호스트와 실행 환경 진단, CalculiX 비동기 실행·취소·결과 회수 | Windows↔WSL 경로 교환, 실제 Windows 솔버 검증 |

매니페스트에는 설치 구현 여부(`installer_support`), 실행 환경(`execution_environment`), 전제(`requires`)와 배포 검증 상태를 구분해 기록했습니다. 연결 층은 호스트와 실행 환경을 확인하며 지원하지 않는 WSL·미결정 환경은 실행하지 않습니다. 메타데이터와 실패 상태 처리는 해당 플랫폼 실행 지원 자체를 뜻하지 않습니다.

## CAD·전처리 문서 연결 (2026-10-29)

`geometry`는 CAD, `preprocessor`는 전문 전처리 노드입니다. 프로그램은 역할에 맞게 선택하며 `input`(STEP 등), `document`(PMX 등 편집 원본), `output`(INP 등)을 별도로 보존합니다. document는 연결 입력을 대체하지 않으며 연결선은 input/output만 전달합니다. 문서 변경은 출력과 하류 계산을 무효화하고 계산 준비 시 원본 문서도 확인합니다. 다른 이름 저장·제거/복원도 이 참조를 보존합니다.

PrePoMax는 `CAELAB_PREPOMAX` 또는 설치 레지스트리/PATH로 찾고 Windows GUI에 `-f <file>`로 PMX 열기 또는 형상 가져오기를 요청합니다. 설치 자동화·카드 변환·메시 재생성은 이 호출의 기능이 아닙니다. PMX 기본 열기와 STEP 가져오기 요청을 구분합니다. Salome의 현재 미구현 파일 열기나 다른 솔버의 미완성 결과 판독은 프로그램 선택만으로 지원 상태가 바뀌지 않습니다.

후처리 상자에서 PrePoMax를 고르면 선택 실행의 원본 `model.frd`를 기록된 결과와 대조한 뒤 전달합니다. ParaView는 기존 PVD/VTU 경로를 사용합니다. 형식 변환이나 다른 실행의 결과로 자동 대체하지 않습니다.

### CAELab Prep 연결과 선택적 위젯 재사용 (2026-11-01)

`caelab/connections.py`의 `caelab_prep` 프로그램은 `CAELAB_PREP`/설치 레지스트리/PATH로 실행 파일을 찾고 `gui <file>`을 기존 JobManager에 전달합니다. RAD 원본은 input, RAD 작업 문서 `.caeprep`는 document, 내보낸 RAD는 output입니다. 기본 열기는 document를 우선하고 명시적 입력 열기는 input을 유지합니다. manifest의 `format=caelab-prep-project`만 제한된 크기로 확인하여 같은 확장자의 중립 문서를 구분하며 payload·문서 버전·모델 수정은 Prep 소유입니다. 프로젝트 스키마와 실행 소유를 추가하지 않았고, 이 파일 전달은 RAD 솔버 실행 구현이 아닙니다.

`StudyConfigEditor`는 선택 의존성 Prep이 설치된 경우 Continuous 변수 Lower·Upper·Initial에 같은 `caelab_prep.ui.widgets.numeric.NumericEdit` 클래스를 사용합니다. 위젯은 유효성 표시·초안·Escape를 맡고 MDO 서비스는 단위/도메인 검증, revision, 저장과 현재 설계 파일 변경을 계속 소유합니다. 성공한 configure 뒤에만 위젯의 Escape 기준값을 갱신하며 오래된 revision의 편집은 보존한 채 거절합니다. Revert는 최신 서비스 snapshot으로 다시 구성합니다. 미설치 환경에서는 기존 Qt table 경로이며 실제 재사용 검증과 구분합니다. 공용 Prep 문서나 전역 history를 Workbench에 추가하지 않았습니다.


### RAD W3 입력 보존과 두 단계 실행 (2026-11-02)

`OpenRadiossAdapter.snapshot_input`은 기존 INP snapshot과 구분한 `snapshot_radioss_input`을 사용한다. Starter/Engine과 solver cwd 기준 상대 INCLUDE를 원래 이름/bytes로 보존하며 원본 SHA·통계·실행 사본 SHA를 기록한다. `build_run_stages`가 Starter/Engine 요청을 반환하고 기존 `JobManager._run_native`가 하나의 run/timeout/cancel/lease 안에서 순서대로 실행한다. Starter 정상 listing과 비어 있지 않은 restart가 없으면 Engine은 `not_started`로 남는다. 공용 run 저장·프로세스 소유를 복제하지 않는다.

설치 home 계약을 Starter·Engine·필수 runtime 경로로 풀며 실제 binary 이름의 결과를 원본 해시/경로와 함께 수집한다. `.source` 입력과 `job.json` 자체는 출력 inventory에서 제외한다. 결과 노드는 고정 `A001` 대신 해당 run의 실제 primary native output을 등록한다. 현재 binary decoder의 `partial`은 유지한다. Prep의 작업문서/모델 Undo와 Workbench의 실행 수명은 별도다. Windows 실제 GUI/설치와 전체 후처리 확대는 W3 코드 연결의 완료 근거로 보고하지 않는다.
