# Intent Lineage

목표나 입력이 바뀌면 어떤 결과를 다시 계산해야 할까? Intent Lineage는 업무 사이의 의존 관계를 기록하고, 변경의 영향을 받은 결과를 표시하는 Python 라이브러리다. 이전 결과는 이력에 남는다. Python 3.12 이상에서 실행하며 런타임 의존성이 없다.

## 설치

[GitHub Releases](https://github.com/ctype-lab/intent-lineage/releases/tag/v0.8.1)에서 설치 파일과 체크섬을 받을 수 있다.

```sh
python -m pip install https://github.com/ctype-lab/intent-lineage/releases/download/v0.8.1/intent_lineage-0.8.1-py3-none-any.whl
```

## 입력이 달라진 결과 찾기

배송 시간 세 건의 중앙값을 계산한 뒤, 표본 한 건을 정정해 보자.

```python
from statistics import median
from intent_lineage import Lineage

project = Lineage("delivery")
project.set_goal("sample", "배송 시간 수집")
project.set_goal("median", "중앙값 계산", needs=["sample"])
project.record(project.begin("sample"), [5, 7, 48], evidence=["sheet-1"])
ticket = project.begin("median")
project.record(ticket, median(ticket.values["sample"]), evidence=["calc-1"])

project.record(project.begin("sample"), [5, 12, 48], evidence=["sheet-2"])
state = project.state("median")
assert state.status == "stale"
assert state.last.value == 7
assert state.current is None
assert state.changed_inputs == ("sample",)
```

`begin()`은 작업을 시작한 시점의 목표와 입력을 고정한다. 도중에 목표나 입력이 바뀌면 `record()`는 `StaleResult`를 발생시킨다. 호출자는 의존 관계를 선언하고, 실제 계산을 수행하며, 근거 참조를 제공한다. 라이브러리가 근거의 사실 여부를 판별하지는 않는다.

| 상태 | 의미 |
| --- | --- |
| `ready` | 입력이 갖춰졌고 아직 결과가 없다 |
| `current` | 현재 목표와 입력에 맞는 결과가 있다 |
| `blocked` | 필요한 선행 결과가 없다 |
| `stale` | 이전 결과가 있고 현재 목표나 입력으로 다시 계산해야 한다 |
| `withdrawn` | 업무가 철회됐다 |

## 작업을 재개할 때 필요한 항목만 읽기

0.8.0부터 `focus()`로 시작 업무와 여기에 직간접적으로 필요한 입력을 한 시점에 고정할 수 있다. 다음 예제는 배송 시간의 정정 전후를 비교한다. 앞의 예제와 독립적으로 실행할 수 있다.

```python
from intent_lineage import Lineage

delivery = Lineage("delivery")
delivery.set_goal("time", "배송 시간 확인")
delivery.set_goal("notice", "안내문 작성", needs=["time"])
delivery.set_goal("ask", "수령 장소 확인")
delivery.record(delivery.begin("time"), 11, evidence=["schedule-1"])
roots = ["notice", "ask"]
before = delivery.focus(roots).index()

delivery.record(delivery.begin("time"), 13, evidence=["schedule-2"])
now = delivery.focus(roots)
diff = now.compare(before)
assert diff.updated == ("time",)
assert diff.open_roots == ("ask", "notice")

part = now.select(["notice", "time"], snapshot=now.snapshot)
print(part.render(limit=2048))
hour = now.resolve("time", snapshot=part.snapshot)[1].value
delivery.record(
    delivery.begin("notice"), f"{hour}시 배송", evidence=["notice-1"],
    focus=part.checked_focus(now),
)
```

- `now.render(limit=...)`에는 범위 안의 모든 지시와 상태가 들어간다. `select()`는 지정한 행과 생략된 시작점·입력의 상태별 수를 제공한다. 시작점에 넣지 않고 의존 관계로도 연결하지 않은 업무는 범위에서 빠진다.
- 한도는 기본적으로 출력의 UTF-8 바이트 수다. 전체 질문과 본문을 함께 세려면 `measure=lambda body: len(encode(question + body))`처럼 사용할 토크나이저를 넘긴다. 한도는 호출자가 정한다. 필수 지시와 상태가 들어가지 않으면 `FocusTooSmall.required`로 필요한 비용을 확인한다. 결과가 크면 값과 근거를 함께 생략하고 `result`에 `omitted`를 표시한다. 같은 시점의 `resolve()`로 다시 읽을 수 있다.
- 선택한 시점의 전체 `Focus`를 `record(..., focus=...)`에 넘기면 화면에서 생략한 관련 항목의 변경도 검사한다. 다른 업무의 변경으로 `StaleResult`가 발생하면 최신 내용을 다시 읽고 계산한다. 이 검사는 기록할 때만 적용된다. 이후에도 결과를 무효화해야 하는 입력은 `needs`에 선언한다.

### 반복 조회에서 지문 위치 고르기

0.8.1부터 `Focus.render()`와 `Selection.render()`에 `snapshot_last=True`를 지정하면 최상위 `snapshot`을 `rows` 뒤에 둔다. 기본값은 `False`이고 기존 출력 순서를 유지한다.

```python
import json

for context in (now, part):
    original = context.render(limit=2048)
    reordered = context.render(limit=2048, snapshot_last=True)
    assert json.loads(original) == json.loads(reordered)
    assert list(json.loads(reordered))[-1] == "snapshot"
```

지문이 바뀌어도 앞쪽 행이 같으면 공통 접두어가 더 길어질 수 있다. 실제 계산량은 입력 앞부분을 재사용하는 실행 환경과 변경 위치에 따라 달라진다. 기본 바이트 한도에서 두 배치의 길이는 같다. 사용자 지정 `measure`는 최종 순서로 비용을 계산하므로 토큰 한도에서 본문에 들어가는 결과가 달라질 수 있다.

### 일부만 확인한 뒤 이어 읽기

위 예제에 이어 실행한다. 저장한 색인에 목표나 결과의 본문은 남지 않는다. `compare()`는 두 시점의 차이를 알려 준다. 각 편집의 이력이 필요하면 `history()`를 사용한다.

```python
view = delivery.focus(roots)
progress = view.review(before)
seen = view.select(["time"], snapshot=progress.snapshot)
assert seen.items[0].current.value == 13
progress = progress.acknowledge(seen)

# 다른 작업을 마친 뒤 새로 읽어도 미확인 업무가 남는다.
latest = delivery.focus(roots)
progress = latest.review(progress)
assert set(progress.pending) == {"ask", "notice"}
remaining = latest.select(progress.pending, snapshot=progress.snapshot)
assert {t.key: t.status for t in remaining.items} == {"ask": "ready", "notice": "current"}
progress = progress.acknowledge(remaining)
baseline = progress.completed()
```

이미 읽은 선택을 확인할 때는 그 `Selection`을 그대로 넘긴다. 필요한 값이나 근거를 읽지 못했으면 확인을 미룬다. 새 판본에서 이전 선택을 확인하려 하면 `StaleResult`가 발생한다. 범위에서 빠진 키는 `progress.removed`에 남는다. 이탈을 확인한 뒤에는 목록을 읽은 시점의 지문으로 `progress = progress.acknowledge_removed(keys, snapshot=seen_snapshot)`를 호출한다.

두 목록이 비어야 `completed()`가 다음 비교의 기준 색인을 돌려준다. 위 예제의 `ask`는 확인 후에도 결과를 기다리는 상태다. 진척과 색인은 메모리에만 남는다. 프로세스를 종료하면 마지막으로 확인한 판본을 복원하여 다시 검토한다.

## 이력은 보관하고 현재 업무만 읽기

다음 코드는 첫 번째 중앙값 예제에 이어 실행한다. 같은 파일에 새 판본을 추가한 후 이전 영수증으로 당시 화면을 다시 연다.

```python
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from intent_lineage import export_history, read_overview, restore, save

with TemporaryDirectory() as folder:
    path = Path(folder) / "delivery.sqlite3"
    before = export_history(project)
    receipt = save(project, path)

    ticket = project.begin("median")
    project.record(ticket, median(ticket.values["sample"]), evidence=["calc-2"])
    save(project, path)
    assert export_history(project).startswith(before)
    assert export_history(restore(path, receipt)) == before

    view = read_overview(path, receipt)
    offset = 0
    while offset is not None:
        page = view.page(max_bytes=1024, offset=offset)
        for row in json.loads(page.data)["rows"]:
            print(row["key"], row["status"])
        offset = page.next_offset
```

- `project.overview()`로 현재 목록을 고정한다. 보관본은 `read_overview(path)`로 최신 목록을 읽고, 영수증을 함께 주면 특정 시점을 읽는다. 목록을 넘길 때는 같은 객체를 사용한다.
- 페이지 한도는 헤더와 행을 포함한 UTF-8 JSON 전체에 적용된다. 한 행도 들어가지 않으면 `PageTooSmall.required`로 필요한 최소 바이트 수를 확인할 수 있다. 철회한 업무는 상태별 건수에만 포함된다.
- `read_overview()`는 파일 전체의 체크섬을 검증하고 같은 읽기 트랜잭션에서 선택한 시점까지 재생한다. 과거 본문을 전부 보유하지 않지만 읽기 시간은 이력 길이에 따라 늘어난다. 페이지 크기가 프로세스의 메모리 상한을 뜻하지는 않는다.
- 장기 보관에는 영구 경로를 사용하고 영수증은 별도로 보관한다. `restore()`로 전체 프로젝트를 복원할 수 있다. 이전 판본에서 갈라진 이력을 저장할 때는 새 파일을 사용한다.

## 영수증으로 원본 확인하기

한 번에 조회할 ID를 알고 있다면 `read_entries`를 쓴다. 같은 판본을 여러 번 살펴보려면 `open_entries`로 임시 사본을 만들 수 있다. 앞의 배송 예제에 이어 실행한다.

```python
from intent_lineage import open_entries, read_entries

with TemporaryDirectory() as folder:
    archive = Path(folder) / "later.sqlite3"
    edition = save(project, archive)
    current = project.state("median").current
    sample_id = dict(current.inputs)["sample"]
    result, sample = read_entries(archive, edition, [current.id, sample_id])
    assert result.event.value == 12 and result.is_current
    assert sample.event.evidence == ("sheet-2",)

    with open_entries(archive, edition) as lookup:
        saved, = lookup([current.id])
        source, = lookup([dict(saved.event.inputs)["sample"]])
        assert (saved, source) == (result, sample)
```

조회 결과는 요청 순서대로 반환된다. `position`은 1부터 세는 사건 위치이고 `is_current`는 해당 판본에서의 유효 여부다. 요청 안에서 중복된 ID와 형식 오류는 `ValueError`, 해당 판본에 없는 ID는 `KeyError`가 발생한다. 일부만 반환하지 않는다.

임시 사본은 검증을 마치고 원본을 닫은 뒤 같은 스레드의 `with` 블록 안에서만 조회할 수 있다. 원본에 새 결과를 추가해도 사본은 그대로다. 선택한 판본 전체와 색인을 임시 파일에 기록하며, tmpfs에서는 이 파일도 메모리를 사용한다. 블록이 끝나면 정리하지만 강제 종료 시에는 파일이 남을 수 있다. 암호화나 안전 삭제가 필요하면 임시 사본을 만들지 않는 `read_entries`를 이용한다.

`open_entries`는 판본 전체에서 ID 중복을 검사한다. `read_entries`는 요청한 ID의 중복을 확인한다. 0.7.1부터는 임시 사본마다 다른 키로 위치와 본문의 지문을 계산해 조회할 때 확인한다. 이 지문이 원본 자체의 출처나 사실 여부를 보증하지는 않는다.

## 예제와 테스트

저장소 루트에서 다음 명령을 실행한다. [예제](examples/intent_workflows.py)는 회의 일정, 시간 표시 코드, 통계 계산을 다룬다.

```sh
python -m pip install . pytest
python examples/intent_workflows.py
python -m pytest -q
```

## 라이선스

Intent Lineage는 [Apache License 2.0](LICENSE)으로 배포한다. 휠과 소스 배포본에도 라이선스 원문을 포함한다.
