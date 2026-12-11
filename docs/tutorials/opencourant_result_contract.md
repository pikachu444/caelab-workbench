# OpenRadioss/OpenCourant 결과 백엔드 계약

Workbench의 Starter → Engine 실행은 사용자가 지정한 계산 제한 시간을 공유합니다. 솔버 종료 후 별도 120초 안에서 원본 A###의 SHA-256을 먼저 등록하고 자동 변환·판독·출력 해시를 이어서 수행합니다. 이미 등록한 원본으로 수동 변환을 계획할 수 있습니다. 변환이 필요한 A### 프레임과 T01은 실행당 하나의 소유 배치 안에서 순서대로 처리합니다. Windows에서는 정상 종료한 변환기의 하위 프로세스까지 작업을 마치면 다음 파일을 처리합니다. 개별 변환 출력이 크기 제한을 넘으면 그 변환의 프로세스 트리를 종료한 뒤 다음 파일을 처리합니다. 변환 제한 시간을 넘으면 `state="completed"`, `returncode=0`, `parse_state="failed"`와 결과 변환 제한 시간 메시지를 기록합니다. 변환 중 취소하면 소유 프로세스 트리를 종료하고 `state="cancelled"`로 기록합니다. 시간 초과나 취소 후에는 원본 파일을 보존하고 추가 해시를 계산하지 않습니다. 개별 변환 실패는 `result["conversion_errors"]`에 기록하며 앞뒤의 읽을 수 있는 결과와 원본 파일을 보존합니다.

## 애니메이션 프레임

`run.result["frames"]`는 프레임 순서대로 정렬한 목록입니다. 각 프레임의 `index`는 0부터 시작합니다. `time`과 `value`는 VTK에 기록된 실제 해석 시간 또는 `null`입니다. `vtu_file`과 `vtu`는 실행 폴더 기준 VTU 경로입니다. 변위가 있는 네이티브 애니메이션의 VTU 좌표는 기준 형상이며, 뷰어가 `DISP`를 적용해 변형 형상을 표시할 수 있습니다.

저장 실행을 다시 판독할 때 A### 원본과 변환기가 있으면 번호가 붙은 기존 `results/frame-*.vtu`를 사용하기 전에 네이티브 변환을 시도합니다. 변환기를 사용할 수 없거나 변환이 실패하면 읽을 수 있는 기존 VTU를 사용합니다.

| VTU 배열 및 `fields[].name` | 위치 | `components[].name` |
| --- | --- | --- |
| `DISP` | `point` | `D1`, `D2`, `D3` |
| `Velocity` | `point` | `V1`, `V2`, `V3` |
| `PART_ID` | `cell` | `ID` |
| `EROSION_STATUS` | `cell` | `STATUS` |
| `VON_MISES`, `1DELEM_Von_Mises`, `2DELEM_Von_Mises`, `3DELEM_Von_Mises`, `SPHELEM_Von_Mises` | `cell` | `VM` |
| `VON_MISES_NODAL`, `GPS1_Von_Mises`, `GPS2_Von_Mises` | `point` | `VM` |
| 출력된 응력 텐서의 원래 배열 이름 | 원래 위치 | 원래 성분 이름 또는 행 우선 9성분 `SXX`, `SXY`, `SXZ`, `SYX`, `SYY`, `SYZ`, `SZX`, `SZY`, `SZZ` |

`fields`의 항목에는 `name`, `association`, `components`(각 항목은 `{name, exist: 0}`), `coverage`(`record_count`와 `mesh_node_count` 또는 `mesh_element_count`), `summary`가 있습니다. `summary.components`는 성분별 `{name, minimum, maximum}` 목록입니다. 유효한 값이 없는 범위는 `null`입니다. 변위와 속도의 `summary.max_magnitude`는 벡터 크기의 최댓값입니다.

요소 등가응력은 요소 종류에 맞는 배열에서 가져옵니다. 해당 종류가 아니거나 침식된 요소의 응력과 유효 범위 밖의 절점 속도는 VTU에 NaN으로 기록하며, 요약 범위와 유효 개수에서 제외합니다. `VON_MISES_NODAL`은 네이티브 절점 `VON_MISES`, 저장된 네이티브 대표값, `GPS1_Von_Mises`, `GPS2_Von_Mises` 순으로 선택하며 `source`는 `native`입니다. 네이티브 값이 없으면 인접 요소의 유효한 등가응력 산술평균을 `cell_mean`으로 표시합니다. GPS1과 GPS2는 원래 배열에도 각각 보존합니다.

텐서에는 출력된 배열 이름, 셸 층과 성분 이름을 보존합니다. 번호가 붙은 셸 층은 보관 입력의 요소별 유효 적분점 수를 적용합니다. 자동 판독은 `/NODE/unit_ID`의 절점 ID로 요소 연결을 확인합니다. 적분점 수를 확인할 수 없는 네이티브 VTK에서는 두 번째 층부터 명시적 유효 범위가 없는 값을 NaN으로 기록하고, 경고와 부분 판독 상태를 남깁니다. 네이티브 솔리드 텐서는 변환기의 XZ/YZ 저장 순서를 실제 성분 순서로 복원합니다. 성분 이름이 없는 6성분 배열은 `C1`~`C6`으로 기록합니다.

프레임의 `summary`에는 `mesh_node_count`, `mesh_element_count`, `displacement_node_count`, `max_displacement`, `max_velocity`, `max_von_mises`, `max_cell_von_mises`, `max_nodal_von_mises`가 있습니다. `max_von_mises`는 사용 가능한 요소 및 절점 최댓값 중 큰 값입니다. 물리량은 원본 솔버 단위를 사용합니다.

판독한 프레임이 두 개 이상이면 `results/results.pvd`를 `exchange_files`의 맨 앞에 등록합니다. 프레임의 `pvd_timestep`은 PVD에 기록한 좌표입니다. `pvd_coordinate`는 실제 시간이 모두 있고 엄격히 증가하면 `native_value`, 그 밖에는 `frame_index`입니다. `snapshot["artifacts"]`는 실행 폴더 기준 경로를 SHA-256에 연결합니다.

## T01 시계열

`run.result["history"]`는 다음 구조를 사용합니다.

```json
{
  "sources": [
    {
      "source_file": "crash_assemblyT01",
      "csv_file": "results/history-000000.csv",
      "time": [0.0, 0.00005046387],
      "series": [
        {"column_index": 1, "name": "INTERNAL ENERGY", "values": [0.0, 0.0]}
      ]
    }
  ]
}
```

각 항목은 T01 하나에 해당합니다. `time`은 CSV의 0번 열이며 `series`의 각 배열은 원래 행 순서에 맞춰 정렬되어 있습니다. `column_index`는 CSV 전체에서 0부터 센 열 번호입니다. 첫 수치 행의 열 수를 기준으로 헤더를 해석하며, 열 이름의 따옴표와 쉼표 때문에 지역 열의 경계가 모호하면 전역 이름을 보존하고 지역 열은 `Column 3`처럼 열 번호로 표시합니다. UTF-8로 읽을 수 없는 이름의 바이트는 대체 문자로 표시합니다. 전역 출력만 있는 경우 변환기가 헤더 뒤에 붙이는 빈 구분자는 시계열 열에서 제외합니다. 이름이 있는 열의 빈 샘플 값은 `null`로 전달합니다. 원본 CSV 바이트는 그대로 보존합니다. 성공한 변환이 없으면 `sources`는 빈 목록입니다.

시계열은 T01의 샘플 시간을 사용합니다. 애니메이션 프레임 시간과 간격·마지막 시각이 다를 수 있습니다. 열 이름과 출력 형식은 [OpenCourant 변환기 원본](https://github.com/OpenCourant/Tools/blob/1b6bb9200ee7dca899e61c18bd982c3fb1c72fd1/output_converters/th_to_csv/src/th_to_csv.c#L1159-L1218)에 정의되어 있습니다.
