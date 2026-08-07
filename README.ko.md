# transactional-boundary

[![PyPI](https://img.shields.io/pypi/v/transactional-boundary.svg)](https://pypi.org/project/transactional-boundary/)
[![Python](https://img.shields.io/pypi/pyversions/transactional-boundary.svg)](https://pypi.org/project/transactional-boundary/)
[![CI](https://github.com/nohchang/transactional-boundary/actions/workflows/ci.yml/badge.svg)](https://github.com/nohchang/transactional-boundary/actions/workflows/ci.yml)
[![License](https://img.shields.io/pypi/l/transactional-boundary.svg)](https://github.com/nohchang/transactional-boundary/blob/main/LICENSE)

[English](https://github.com/nohchang/transactional-boundary/blob/main/README.md)

SQLAlchemy 를 위한 Spring 스타일 선언적 트랜잭션 경계 — 관례가 아니라
런타임이 강제한다.

```
A write happened outside a transaction boundary (ORM write). Nothing will be saved.
  where: services/orders.py:20 (create_order)
  fix: Add @transactional to the function at the location above.
       If this helper only runs inside an existing boundary, decorate its caller instead.
  See: https://github.com/nohchang/transactional-boundary#boundaries
```

대부분의 트랜잭션 데코레이터는 "데코레이터를 기억하면 커밋된다"에서 멈춘다.
이 패키지는 나머지 반쪽을 채운다: 데코레이터를 **잊는 것**이 조용한 데이터
유실이 아니라 에러가 되게 하는 런타임 가드. 데이터베이스에 닿는 모든 쓰기가
선언된 경계와 대조되고 — 경계가 없으면 쓰기도 없다. 고쳐야 할 함수를
지목하는 `BoundaryError` 가 즉시 난다.

## 문제

`session.commit()` 호출이 코드베이스 곳곳에 흩어져 있으면, 모든 개발자가
세 가지를 동시에 기억해야 한다:

- **commit 누락은 조용한 유실이다.** `session.add()` 뒤에 commit 이 없어도
  아무것도 실패하지 않는다 — 행이 그냥 나타나지 않을 뿐이고, 잊은 함수를
  가리키는 것은 아무것도 없다.
- **예외를 잡는 것으로는 부족하다.** 데이터베이스 에러 이후 세션은 실패
  상태로 남는다. rollback 을 잊으면 이후 모든 작업이 실제 버그와 멀리
  떨어진 곳에서 `PendingRollbackError` 로 죽는다.
- **서비스를 조합하면 commit 이 늘어난다.** `ServiceA.do()` 가 커밋하고
  `ServiceB.do()` 가 자기 작업 전에 그것을 부르면, B 의 실패가 A 의 절반만
  영구히 커밋된 채로 남긴다.

선언적 경계는 이 셋을 규칙 하나로 접는다: **일하는 함수가 트랜잭션을
선언하고, 커밋과 롤백은 라이브러리가 한다**.

## 왜 데코레이터만으로는 안 되는가

데코레이터만으로는 정작 중요한 실패 양상이 고쳐지지 않기 때문이다. 커밋이
누군가 `@transactional` 을 기억한 곳에서만 일어난다면, 아무도 기억하지 못한
곳의 쓰기는 **여전히** 조용한 유실이다 — 관례를 옮겼을 뿐 강제한 것이 아니다.

txbound 는 세션에 이벤트 가드를 설치한다 (`install_boundary_guard`).
선언된 경계 밖에서 실행되는 flush, Core `insert()`/`update()`/`delete()`,
텍스트 DML 은 위에 보인 메시지와 함께 즉시 `BoundaryError` 를 낸다 — 그리고
거부된 상태는 폐기되므로, 나중의 무관한 커밋에 함께 실려 나가지 못한다.

## 설치

```bash
pip install transactional-boundary
```

import 이름은 `txbound` 다 (PyPI 이름보다 의도적으로 짧게):

```python
import txbound
```

## Quick start

```python
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

import txbound
from txbound import transactional


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str]


engine = create_engine("sqlite://")
Base.metadata.create_all(engine)
SessionLocal = sessionmaker(bind=engine)

# Once, at startup. Only @independent_transaction needs this — it opens its
# own sessions. Register a sessionmaker, not a scoped_session.
txbound.configure(session_factory=SessionLocal)


class OrderService:
    def __init__(self, session):
        self.session = session

    @transactional
    def place(self, label: str) -> int:
        order = Order(label=label)
        self.session.add(order)
        self.session.flush()          # assigns order.id
        return order.id

    @transactional(read_only=True)
    def count(self) -> int:
        return self.session.query(Order).count()


# The entrypoint (HTTP handler, worker, test) creates the session, owns its
# lifetime, and installs the guard.
session = SessionLocal()
txbound.install_boundary_guard(session)

service = OrderService(session)
service.place("first")     # committed when place() returns
assert service.count() == 1
session.close()
```

세션은 `self.session` (서비스 메서드) 또는 위치 인자들에서 왼쪽부터
차례로 찾는다 — 그래서 앞자리가 `cls` 인 `classmethod` 에서도 동작한다.
어느 쪽이든 위치 인자로 도착해야 한다: 키워드 인자는 찾지 않으므로
`place(session=s)` 는 여기서 보이지 않는다.

## 어휘

데코레이터 2개 × `read_only` 플래그 1개. 두 축은 직교한다: 데코레이터가
**세션을 어디서 가져오는지**를 정하고, 플래그가 **확정 여부**를 정한다.
따로 외울 조합이 없다.

|  | 쓰기 | 조회 (`read_only=True`) |
|---|---|---|
| `@transactional` | 바깥에 경계가 있으면 합류 — REQUIRED 전파 (Spring 용어로 "호출자의 트랜잭션을 재사용하고, 없으면 새로 연다") | 아무것도 커밋하지 않는다. 내부 쓰기는 예외 |
| `@independent_transaction` | 항상 별도 세션·별도 트랜잭션 — REQUIRES_NEW 전파 ("아무것도 미루지 않고 내 트랜잭션을 따로 돌린다") | 요청 스코프 밖의 순수 조회 |

## Boundaries

모든 런타임 에러가 이 절을 가리킨다. 가드가 강제하는 규칙들:

1. **모든 쓰기에는 선언된 경계가 필요하다.** `@transactional` /
   `@independent_transaction` 밖의 flush, Core DML, 텍스트 DML, `bulk_*`
   호출은 `BoundaryError` 를 내고, 거부된 미확정 상태는 되돌려진다 —
   나중의 무관한 경계가 그것을 커밋하는 일은 없다.
2. **가장 바깥 경계만 커밋한다.** 안쪽 `@transactional` 은 바깥 경계에
   합류하고 (REQUIRED 전파) savepoint 안에서 돈다.
   [서비스 조합](#서비스-조합) 참조.
3. **읽기 전용 경계는 아무것도 커밋하지 않는다.**
   `@transactional(read_only=True)` 안의 쓰기는 예외를 낸다 — 읽기 전용
   호출이 바깥의 쓰기 경계에 *합류한* 경우도 포함해서다. 그 구간 동안만
   쓰기 가능 플래그를 내렸다가 복원한다. flush 되지 않은 `session.add()` 는
   롤백으로 조용히 사라지는 대신 경계가 끝날 때 잡힌다.
4. **진입점이 세션 전체를 읽기 전용으로 선언할 수 있다.**
   `mark_read_only_entrypoint(session)` (예: HTTP GET/HEAD/OPTIONS 요청,
   조회 전용 워커) 이후에는 그 세션에 쓰기 경계를 여는 시도 자체가
   예외가 된다.
5. **경계는 새어 들어온 상태 위에 열리기를 거부한다.** 경계가 열리기
   *전에* 세션에 들어온 미확정 변경은 이 경계의 작업이 아니다 — 떠안는
   대신 예외를 낸다.
6. **`@independent_transaction` 은 별도 세션을, *별도 커넥션 위에서* 요구한다.**
   `scoped_session` 은 호출자 자신의 세션을 돌려주고, `SingletonThreadPool`
   이나 `StaticPool` 을 쓰는 엔진(`sqlite://` 이 그렇다)은 호출자 자신의
   *커넥션* 을 돌려준다. 둘 다 REQUIRES_NEW 를 조용히 무력화하므로, 호출자의
   작업을 실수로 커밋하는 대신 `ConfigurationError` 로 거부된다.
7. **동기 전용, 그러나 시끄럽게.** `AsyncSession` 은 await 되지 않은
   코루틴 뒤에서 아무것도 커밋하지 않는 대신 명확한 에러로 거부된다.
   **호출해도 본문이 돌지 않는 함수** — `async def`, 제너레이터,
   async 제너레이터 — 도 마찬가지다. 경계가 빈 세션을 커밋하고 본문이
   실행되기 전에 닫혀, 아무 예외 없이 쓰기가 사라지기 때문이다.
   셋 다 import 시점에 실패한다. [Async 지원](#async-지원) 참조.

## 서비스 조합

안쪽 `@transactional` 은 커밋하지 않는다 — 바깥 경계에 합류해, 두 서비스가
하나의 원자적 단위로 조합된다:

```python
class SignupService:
    def __init__(self, session):
        self.session = session
        self.orders = OrderService(session)

    @transactional
    def register(self, name: str) -> None:
        self.session.add(User(name=name))
        try:
            # joins register()'s boundary; runs inside a savepoint
            self.orders.place("welcome gift")
        except GiftUnavailable:
            pass  # optional step — signup must still go through
```

합류한 안쪽 호출은 **savepoint 안에서** 돈다. `place()` 가 실패하고
`register()` 가 그 예외를 삼켜도, 되돌려지는 것은 `place()` 가 쓴 것뿐이다
— `User` 행은 정상적으로 커밋된다. "바깥이 안쪽의 실패를 삼켰다"가
"안쪽의 부분 쓰기가 커밋됐다"로 바뀌는 일은 없다.

> **Spring 에서 오셨다면?** txbound 가 의도적으로 다르게 동작하는 유일한
> 지점이 여기다. Spring 의 REQUIRED 는 savepoint 를 열지 않는다 (그건
> NESTED 다): 삼켜진 안쪽 실패는 트랜잭션 전체를 rollback-only 로 표시하고,
> 바깥의 커밋이 `UnexpectedRollbackException` 을 던진다. txbound 는 안쪽
> 실패를 격리하고 바깥은 정상 커밋한다. Spring 의 "안쪽 실패 하나가 단위
> 전체를 오염시킨다" 동작에 의존하고 있었다면, 삼키지 말고 다시 던져라.

## `@independent_transaction`

REQUIRES_NEW: 함수가 항상 자기만의 세션과 트랜잭션에서 돌고, 바깥에서
무슨 일이 일어나든 독립적으로 커밋(또는 롤백)된다. 실패 사유 기록이 바로
이 모양이다 — 기록 대상인 그 실패가 일으킬 롤백에서 살아남아야 하는 쓰기:

```python
class AuditLog:
    @staticmethod
    @independent_transaction
    def record_failure(session, *, order_id: int, reason: str) -> None:
        session.add(FailureRecord(order_id=order_id, reason=reason))
```

SQLAlchemy 는 JPA 처럼 진행 중인 트랜잭션을 잠시 세워둘 수 없다. 따라서
새 트랜잭션은 곧 **별도 커넥션 위의 별도 세션**이고, 세 가지가 따라온다.
데코레이터가 시그니처를 강제하는 이유가 바로 이 셋을 피하게 하기 위해서다:

1. identity map 이 다르다 — 바깥에서 로드한 ORM 객체를 넘기면 안 된다.
   원시 id 를 넘겨라.
2. 바깥 트랜잭션의 미확정 행이 여기서는 보이지 않는다.
3. 바깥 트랜잭션이 이미 잠근 행을 갱신하는 것은 **데드락**이다.

함수는 `(session, *, keyword_only_args)` 모양이어야 한다 — 데코레이터가
세션을 만들어 첫 인자로 넘기고, 나머지는 전부 키워드 전용이어야 한다.
호출자가 세션을 건네거나 공유할 수 있는 문법 자체가 없다 — import 시점에
검사한다.

SQLite 주의사항이 둘 있다. 이 패턴을 처음 시험하는 곳이 대개 여기다.

**인메모리 SQLite 는 아예 거부된다.** `create_engine("sqlite://")` 는
`SingletonThreadPool` 을 쓰고, 테스트 스위트에서 인메모리 DB 하나를
공유할 때 흔히 쓰는 `poolclass=StaticPool` 도 마찬가지다. 둘 다 매
체크아웃에 *같은* 커넥션을 내주므로, "별도" 세션이 호출자의 열린 트랜잭션
위에 올라앉아 그 커밋이 호출자의 미확정 작업까지 커밋해 버린다 — 그리고
호출자가 나중에 롤백해도 되돌릴 것이 남아 있지 않다. 눈에 보이지 않는
실패라서 txbound 는 `ConfigurationError` 를 낸다. `@independent_transaction`
을 타는 테스트는 파일(`sqlite:///./test.db`)이나 실제 DB 를 가리켜라.

**SQLite 는 행이 아니라 파일 전체를 잠근다.** 파일 기반 DB 에서, 바깥
트랜잭션이 쓰기를 하나라도 flush 한 상태라면 독립 트랜잭션의 쓰기는 —
무관한 테이블이라도 — 그 락에 막혀 `database is locked` 로 죽는다.
행 충돌이 아니라 SQLite 의 단일 작성자 모델이다. 같은 코드가 PostgreSQL
에서는 정상 동작한다. 이 패턴은 배포할 엔진에서 개발하라.

PostgreSQL 에서는 `lock_timeout="3s"` 가 기본값이라, 3번 결과가 풀 타임아웃
까지 매달리는 대신 명확한 락 에러로 빠르게 실패한다. *기다리는 것이 목적인*
경로에는 `lock_timeout=None` 을 넘겨라 (`pg_advisory_xact_lock` 뒤에서
직렬화하는 배치 — PostgreSQL 의 `lock_timeout` 은 advisory lock 대기에도
적용된다). 다른 데이터베이스에서 기본값은 조용히 건너뛰고, 명시적으로 넘긴
값은 되는 척하는 대신 경고를 낸다.

`read_only=True` 는 다른 곳과 같은 의미인데, 규칙이 하나 더 붙는다:
**ORM 엔티티가 아니라 순수 값을 반환하라.** 반환과 함께 세션이 닫히고
읽기 전용 세션의 객체는 롤백 시점에 만료되므로, 반환된 엔티티는 첫 속성
접근에서 `DetachedInstanceError` 를 낸다. (쓰기 쪽은 엔티티를 반환해도
된다 — `expire_on_commit` 이 꺼져 있다.)

## 프레임워크 연동

txbound 는 의도적으로 프레임워크 글루를 싣지 않는다 — 이음새가 직접 가질
만큼 작다. FastAPI:

```python
from fastapi import Depends, Request
from sqlalchemy.orm import Session
from typing import Annotated, Generator
import txbound

READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def get_db_session(request: Request) -> Generator[Session, None, None]:
    session = SessionLocal()
    txbound.install_boundary_guard(session)
    if request.method in READ_ONLY_METHODS:
        txbound.mark_read_only_entrypoint(session)
    try:
        yield session
    finally:
        session.close()


DbSession = Annotated[Session, Depends(get_db_session)]
```

Flask 는 `before_request`/`teardown_request` 쌍에 같은 세 호출이면 된다
(요청 시작에 생성 + 가드, teardown 에 `close()`), `request.method` 를 보고
`mark_read_only_entrypoint` 를 거는 것까지 동일하다.

워커나 스케줄러는 더 작다: 세션을 만들고, 가드를 설치하고, 서비스를
부르고, 닫는다. 조회만 하는 워커라면 맨 위에서 읽기 전용으로 표시해 두라 —
슬쩍 끼어든 쓰기가 서프라이즈가 아니라 에러가 된다.

## 정적 검사

런타임 가드는 실행되지 않은 코드를 볼 수 없고, 세션의 이벤트 훅을 우회하는
쓰기는 구조적으로 볼 수 없다. 검사기가 그 지대를 맡는다:

```bash
python -m txbound.check          # or: txbound-check
```

| # | 규칙 | 잡는 것 | 설정 필요 |
|---|---|---|---|
| 1 | `manual-session-control` | `session.commit()` / `rollback()` / `close()` 직접 호출 — 함수가 커밋 시점을 스스로 정한다 | — |
| 2 | `missing-boundary` | 쓰기를 포함한 함수에 경계 선언이 없다 | `scan_roots` |
| 3 | `independent-orm-param` | `@independent_transaction` 함수가 ORM 모델 파라미터를 받는다 | `model_patterns` |
| 4 | `unguarded-session` | `install_boundary_guard` 없이 만들어진 세션 | `session_factories` |
| 5 | `raw-connection` | `engine.connect()` / `session.connection()` — 세션을 우회해 런타임 가드에 보이지 않는다 | — |
| 6 | `swallow-in-boundary` | 쓰기 경계 안에서 DB 예외를 삼킨다 (세션이 오염된 채 남는다; *savepoint* 를 둘러싼 삼킴은 안전하며 면제된다) | — |
| 7 | `async-boundary` | `async def` 에 경계 데코레이터가 붙어 있다 | — |
| — | `unused-ignore` | 아무것도 억제하지 않거나 규칙 이름을 지정하지 않은 ignore | — |

규칙 1 과 5–7 은 설정이 필요 없지만 *파일* 은 필요하다. 루트를 하나도
설정하지 않으면 체커는 아무 파일도 훑지 않으므로, 통과를 출력하는 대신
"아무것도 검사하지 않았다" 고 보고하고 **1 로 종료한다**. 0 개 파일을
스캔한 게이트가 초록불이어서는 안 된다.

규칙 2–4 는 추가로 코드가 어디 있는지 알아야 하며 **설정 전에는 꺼져
있다** — 통과가 아니라 건너뜀으로 보고된다:

```toml
[tool.txbound.check]
scan_roots = ["myapp/services"]         # rule 2: code that must declare boundaries
scan_files = ["myapp/tasks.py"]         # single files to scan, same rules
entrypoint_roots = ["myapp/api"]        # rules 1 & 4-7 additionally look here
model_patterns = ["myapp/**/models"]    # rule 3: model directories or .py files (glob)
session_factories = ["SessionLocal"]    # rule 4: what creates sessions
exempt_roots = ["myapp/migrations"]     # suppression — applies to every rule
extra_write_methods = []                # rule 2: custom query-builder write methods
unresolved_allowlist = []               # receivers confirmed not to be DB sessions
```

어떤 한 줄이든 규칙 하나를 지정해 예외 처리할 수 있다:

```python
session.commit()  # txbound: ignore[manual-session-control] — 워커가 소유한 세션
```

규칙 이름은 필수다. 규칙 이름 없는 `# txbound: ignore` 는 이후 릴리스에서 추가될
규칙까지 덮어버리므로, 적용되지 않고 보고된다. 줄 끝에 붙인 주석은 그 줄에만
적용되고, 한 줄을 통째로 차지한 주석은 바로 아랫줄까지 적용된다 — 여러 줄에
걸친 문장을 예외 처리할 수 있는 건 이 때문이다.

아무것도 억제하지 않은 ignore 는 그 자체가 `unused-ignore` 로 보고된다 — 오타이거나
알 수 없는 규칙 이름, 절대 억제될 수 없는 이름, 아니면 예외 처리하던 코드가
고쳐진 뒤에도 남은 주석이다. 다만 지정한 규칙이 그 파일에 아예 돌지 않은
경우 — 설정되지 않았거나 그 규칙이 훑는 루트 밖에 있는 파일 — 에는 그 사실을
알리고 주석을 지우지 말라고 안내한다. 그 줄이 검사되지 않은 건 주석이 죽어서가
아니라 규칙이 꺼져 있어서다.

`--list` 는 위반을 한 줄에 하나씩 출력하고 위반이 있으면 1 로 종료한다 —
사람용 포맷과 기계용 포맷 어느 쪽이든 빌드를 실패시킨다. pre-commit:

```yaml
- repo: local
  hooks:
    - id: txbound-check
      name: transaction boundary check
      entry: txbound-check
      language: system
      pass_filenames: false
```

## 다른 패키지와의 차이

PyPI 에 Spring 스타일 트랜잭션 패키지가 둘 더 있다. 서로 다른 것을 노리는
패키지들이다 — 사실만 적으니 직접 판단하라:

|  | `sqlalchemy-transactional` | `transactional-sqlalchemy` | **this package** |
|---|---|---|---|
| Session style | async only | sync + async | **sync only** |
| Propagation | REQUIRED, REQUIRES_NEW | REQUIRED, REQUIRES_NEW, NESTED | REQUIRED, REQUIRES_NEW |
| Write outside a boundary | silently lost | silently lost | **`BoundaryError`** |
| Joined inner boundary | — | opt-in via `NESTED` | **savepoint-isolated automatically** |
| Read-only boundaries | — | — | **writes rejected** |
| Static checks | — | — | **7 rules, pre-commit/CI** |

`sqlalchemy-transactional` 1.0.3, `transactional-sqlalchemy` 0.1.9 기준
(2026-08 비교).

## Async 지원

이번 릴리스는 동기 전용이다. `AsyncSession` 은 아직 지원하지 않는다 —
조용히 실패하는 대신 예외를 낸다. async 지원은 후속 릴리스로 계획돼 있다.
그때까지, 스택이 끝까지 async 라면 위 두 패키지가 오늘 `AsyncSession` 을
다루므로 그쪽이 맞다. async 가 가장자리에만 있다면 이벤트 루프 밖에서 도는
동기 세션 (`asyncio.to_thread`, 또는 동기 워커) 으로 txbound 를 그대로 쓸
수 있다.

## 요구사항

- Python 3.11+
- SQLAlchemy 2.0+

## License

MIT
