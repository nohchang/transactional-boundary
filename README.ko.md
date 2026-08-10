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

세션 두 종류 모두를 다룬다: `Session` 은 `txbound`, `AsyncSession` 은
`txbound.asyncio` 로, 양쪽의 어휘는 동일하다 — [Async](#async) 참조.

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

# for txbound.asyncio — adds SQLAlchemy's asyncio extra, which is what pulls
# greenlet in. On a machine SQLAlchemy does not list greenlet unconditionally
# for (an Apple Silicon Mac reports arm64, which is not on that list), the
# plain install has no greenlet and the first awaited operation inside a
# boundary raises about it. Pick your own async driver: asyncpg, aiosqlite, ...
pip install "transactional-boundary[asyncio]"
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

위 엔진은 SQLite 다. 엔진 쪽 설정이 하나 더 필요하긴 하지만, 바깥 경계가 *자기
쓰기를 하기 전에* 안쪽 경계로 위임하는 경우에만 그렇다 — 위의 어느 코드도
그렇지 않고, 아래 [서비스 조합](#서비스-조합) 도 마찬가지다. 그 설정이 실제로
필요한 모양은
[SQLite: BEGIN 제어를 드라이버에게서 가져오기](#sqlite-begin-제어를-드라이버에게서-가져오기)
에 있다.

## 어휘

데코레이터 2개 × `read_only` 플래그 1개. 두 축은 직교한다: 데코레이터가
**세션을 어디서 가져오는지**를 정하고, 플래그가 **확정 여부**를 정한다.
따로 외울 조합이 없다.

|  | 쓰기 | 조회 (`read_only=True`) |
|---|---|---|
| `@transactional` | 바깥에 경계가 있으면 합류 — REQUIRED 전파 (Spring 용어로 "호출자의 트랜잭션을 재사용하고, 없으면 새로 연다") | 아무것도 커밋하지 않는다. 내부 쓰기는 예외 |
| `@independent_transaction` | 항상 별도 세션·별도 트랜잭션 — REQUIRES_NEW 전파 ("아무것도 미루지 않고 내 트랜잭션을 따로 돌린다") | 요청 스코프 밖의 순수 조회 |

## Async

extra 를 설치하라 — `greenlet` 을 끌고 오는 것이 이것이고, 없으면 경계 안의 첫
await 연산이 트랜잭션과 무관하게 `greenlet` 이야기를 하며 예외를 낸다:

```bash
pip install "transactional-boundary[asyncio]"
```

그러면 `AsyncSession` 은 짝을 이루는 별도의 데코레이터 두 개가 다룬다:

```python
from txbound.asyncio import independent_transaction, transactional
```

위의 어휘는 그대로다 — 데코레이터 2개 × `read_only` 플래그 1개, REQUIRED 와
REQUIRES_NEW, savepoint 로 격리되는 안쪽 합류 경계, 읽기 전용 경계 안의 쓰기
거부. 달라지는 것은 기계적인 부분뿐이다: 데코레이트되는 함수가 `async def`
이고, 그 본문이 경계 안에서 await 된다.

```python
import asyncio

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

import txbound
from txbound.asyncio import transactional


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str]


engine = create_async_engine("sqlite+aiosqlite://")
AsyncSessionLocal = async_sessionmaker(bind=engine)

# Once, at startup. Only @independent_transaction needs this — it opens its
# own sessions. Register an async_sessionmaker, not an async_scoped_session.
txbound.configure(async_session_factory=AsyncSessionLocal)


class OrderService:
    def __init__(self, session: AsyncSession):
        self.session = session

    @transactional
    async def place(self, label: str) -> int:
        order = Order(label=label)
        self.session.add(order)
        await self.session.flush()          # assigns order.id
        return order.id

    @transactional(read_only=True)
    async def count(self) -> int:
        return await self.session.scalar(select(func.count()).select_from(Order))


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # The entrypoint creates the session, owns its lifetime, and installs the
    # guard — on the AsyncSession itself.
    session = AsyncSessionLocal()
    txbound.install_boundary_guard(session)

    service = OrderService(session)
    await service.place("first")     # committed when place() returns
    assert await service.count() == 1
    await session.close()


asyncio.run(main())
```

`install_boundary_guard` 에는 `AsyncSession` 을 그대로 넘긴다 — 그 세션이
구동하는 평범한 `Session`, 즉 ORM 이벤트가 실제로 발생하는 쪽에 리스너를
건다. 패키지 루트의 나머지도 양쪽 세계를 함께 지원한다 —
`mark_read_only_entrypoint`, `configure`, `BoundaryError`. 중복되는 것은
데코레이터 두 개뿐이다.

위 엔진은 SQLite 이고, 조건도 동기 쪽과 같다: `BEGIN` 제어 설정은 바깥 경계가
*자기 쓰기를 하기 전에* 안쪽 경계로 위임할 때만 필요하며, `AsyncEngine` 이라면
`engine.sync_engine` 에 건다.
[SQLite: BEGIN 제어를 드라이버에게서 가져오기](#sqlite-begin-제어를-드라이버에게서-가져오기)
참조.

`configure` 는 세계마다 슬롯이 하나씩이고, 둘 다 키워드 전용이며, 최소 하나는
필요하다:

```python
txbound.configure(
    session_factory=SessionLocal,             # txbound's decorators
    async_session_factory=AsyncSessionLocal,  # txbound.asyncio's
)
```

두 슬롯은 서로 독립적이다 — 한쪽을 채우는 호출이 다른 쪽을 건드리지 않으므로,
async 로 이행 중인 코드베이스는 먼저 등록한 것을 잃지 않고 두 곳에서 각각
등록할 수 있다.

### 지원하지 않는 것

동기 데코레이터는 `AsyncSession` 을 구동할 수 없고, async 데코레이터는
`Session` 을 구동할 수 없다. **양방향 모두 조용히 물러나는 대신 예외를 낸다.**
메시지가 어느 모듈로 옮겨야 하는지 알려준다. 그대로 두면 앞쪽은 await 되지
않은 코루틴 뒤에서 아무것도 커밋하지 않고, 뒤쪽은 이 패키지 내부에서 `None`
을 await 한다는 `TypeError` 로 죽는다 — 어느 쪽도 물려받을 만한 실패가
아니다. 함수 모양도 같은 방식으로, import 시점에 검사한다: `async def` 에
붙은 `@transactional` 은 거부되고 (`txbound.asyncio` 를 써라), 평범한 `def`
에 붙은 `txbound.asyncio` 의 데코레이터도 거부된다 (`txbound` 를 써라).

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
   작업을 실수로 커밋하는 대신 `ConfigurationError` 로 거부된다 — 스코프
   레지스트리는 `configure()` 에서, 그 위에서 아무것도 돌기 전에. 커넥션을
   공유하는 풀은 첫 호출에서.
7. **각 세계는 자기 세션 타입만 구동한다, 그러나 시끄럽게.** 동기 쌍은
   `Session` 을, `txbound.asyncio` 의 쌍은 `AsyncSession` 을 구동한다.
   반대쪽 세션을 건네받은 데코레이터는 조용히 물러나는 대신 예외를 내고,
   메시지가 어느 모듈로 옮겨야 하는지 알려준다. **호출해도 본문이 돌지 않는
   함수** — 양쪽 데코레이터에 붙은 제너레이터·async 제너레이터, 그리고 동기
   데코레이터에 붙은 `async def` — 도 같은 방식으로 import 시점에 거부된다.
   경계가 빈 세션을 커밋하고 본문이 실행되기 전에 닫혀, 아무 예외 없이 쓰기가
   사라지기 때문이다. [Async](#async) 참조.

**`AsyncSession` 아래에서도 위의 어느 것 하나 달라지지 않는다.** 경계 상태는
`session.info` 에 산다. 그리고 `AsyncSession` 의 `info` 는 그것이 구동하는
`Session` 의 `info` 를 복사한 것이 아니라 **문자 그대로 같은 dict** 이므로,
어느 객체를 통해 접근하든 두 객체는 하나의 경계다. `install_boundary_guard`
에 `AsyncSession` 을 넘기면 리스너는 그 안쪽 `Session` 에 붙고, 네 가지 쓰기
형태가 전부 거기서 발생한다 — `await session.run_sync(...)` 로 닿는 `bulk_*`
까지 포함해서다. 본문이 await 되는 경계는 코루틴이 시작될 때 열려 반환될 때
정리되므로, 그 안의 모든 `await` 를 가로질러 트랜잭션을 붙들고 있다. 정적
검사기의 규칙 7 (`external-await-in-boundary`) 이 다루는 것이 바로 이것이다.

**모든 메시지는 위치를 함께 낸다.** 가드 이벤트는 쓰기를 만든 줄을 지목한다.
경계가 *열리는* 순간의 거부 — 읽기 전용 진입점, 새어 들어온 상태, 반대쪽
세션 타입 — 는 경계가 **선언된** 곳의 `path:line (Qualname)` 을 지목하고, 그
줄에 그렇다고 적는다. 데코레이터는 호출자의 줄 번호를 알 방법이 없기 때문이다.

### SQLite: BEGIN 제어를 드라이버에게서 가져오기

pysqlite 와 aiosqlite 는 DML 을 보기 전까지 `BEGIN` 을 내보내지 않는다. 첫 합류
호출 전까지 **자기 쓰기를 하나도 내지 않은** 바깥 `@transactional` 은 그래서
autocommit 상태로 안쪽 경계에 도착한다: `SAVEPOINT` 가 아무 트랜잭션 바깥에 놓이고, 그
`RELEASE` 가 그대로 커밋해 버리며, 바깥의 롤백은 되돌릴 것을 찾지 못한다 —
지워야 했던 실패에서 안쪽의 쓰기가 살아남는다. 위의 규칙 2 가 조용히 무너지게
두는 대신, 그 합류는 `ConfigurationError` 를 내고 고치는 법을 함께 건넨다:

```python
from sqlalchemy import event


@event.listens_for(engine, "connect")
def _disable_driver_begin(dbapi_connection, record):
    dbapi_connection.isolation_level = None


@event.listens_for(engine, "begin")
def _emit_begin(conn):
    conn.exec_driver_sql("BEGIN")
```

`AsyncEngine` 이라면 `engine.sync_engine` 에 걸어라 — Core 이벤트는 그 아래의
동기 엔진에 산다. PostgreSQL 을 비롯한 다른 방언에는 이 설정이 필요 없다.
드라이버가 첫 문장 전에 트랜잭션을 열기 때문이다.

이 거부는 들리는 것보다 좁고, 그 범위를 알아 둘 값어치가 있다:

- **SQLite 에서만, 그리고 *쓰기* 합류에서만.** 읽기 전용 합류는 아무것도 쓰지
  않으므로 그 `RELEASE` 가 잃을 것도 없고, 아예 검사하지 않는다.
- **바깥이 아직 자기 쓰기를 하나도 내지 않았을 때만.** `session.add(...)` 하나면
  이미 안전하다: savepoint 를 열 때 먼저 flush 가 일어나고, 그 flush 가
  트랜잭션을 시작하기 때문이다. 바깥이 이미 실행한 Core `insert()` 도
  마찬가지다. **조회는 쓰기가 아니다** — `SELECT` 를 돌린 뒤 위임한 바깥도
  그대로 거부된다. 이 드라이버에서 `SELECT` 는 트랜잭션을 열지 않기 때문이고,
  거부 메시지도 그렇게 말한다.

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

이 예제는 SQLite 에서도 쓰인 그대로 동작한다: `register()` 가 위임하기 전에
`User` 를 add 하고, 그 미확정 쓰기가 드라이버의 트랜잭션을 시작하기 때문이다.
자기 쓰기를 하기 *전에* 위임하는 바깥이라면 엔진이 먼저 `BEGIN` 을 제어해야
한다 — 위의 [SQLite](#sqlite-begin-제어를-드라이버에게서-가져오기) 참조.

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
을 타는 테스트는 파일(`sqlite:///./test.db`)이나 실제 DB 를 가리켜라. 그리고 그
파일 엔진에서 경계를 조합하기도 한다면
[위의](#sqlite-begin-제어를-드라이버에게서-가져오기) `BEGIN` 제어 리스너 둘을
함께 걸어라.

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

`txbound.asyncio` 에서는 같은 데코레이터를 await 하면 된다:

```python
from txbound.asyncio import independent_transaction


class AuditLog:
    @staticmethod
    @independent_transaction
    async def record_failure(
        session: AsyncSession, *, order_id: int, reason: str
    ) -> None:
        session.add(FailureRecord(order_id=order_id, reason=reason))
```

세션은 `async_session_factory` 슬롯에서 연다. 그리고 같은 이유로 같은 두 설정을
거부한다: `async_scoped_session` 은 호출자 자신의 세션을 돌려주고, 커넥션을
공유하는 풀은 호출자 자신의 커넥션을 돌려준다 — 인메모리
`sqlite+aiosqlite://` URL 이 주는 것이 바로 그것이다 (`StaticPool`). 둘 다
`ConfigurationError` 를 낸다. 스코프 레지스트리는 `configure()` 자체가 거부하므로
경계까지 도달하지 못한다.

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

async 의존성도 같은 네 호출이고, 필요한 자리에서만 await 한다:

```python
from collections.abc import AsyncGenerator
from sqlalchemy.ext.asyncio import AsyncSession


async def get_async_db_session(
    request: Request,
) -> AsyncGenerator[AsyncSession, None]:
    session = AsyncSessionLocal()
    # The AsyncSession itself — the guard attaches to the Session it drives,
    # and mark_read_only_entrypoint writes to the info dict they share.
    txbound.install_boundary_guard(session)
    if request.method in READ_ONLY_METHODS:
        txbound.mark_read_only_entrypoint(session)
    try:
        yield session
    finally:
        await session.close()


AsyncDbSession = Annotated[AsyncSession, Depends(get_async_db_session)]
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
| 2 | `missing-boundary` | 쓰기를 포함한 함수에 경계 선언이 없다 — ORM 쓰기, `session.execute()` 를 통한 Core `insert()`/`update()`/`delete()` (체이닝 포함), 리터럴 `execute(text("INSERT ..."))`, `bulk_*` 호출 | `scan_roots` |
| 3 | `independent-orm-param` | `@independent_transaction` 함수가 ORM 모델 파라미터를 받는다 | `model_patterns` |
| 4 | `unguarded-session` | `install_boundary_guard` 없이 만들어진 세션 | `session_factories` |
| 5 | `raw-connection` | `engine.connect()` / `session.connection()` — 세션을 우회해 런타임 가드에 보이지 않는다 | — |
| 6 | `swallow-in-boundary` | 쓰기 경계 안에서 DB 예외를 삼킨다 — 세션이 오염된 채 남는다. savepoint 가 걸려 있으면 (`try` 가 명시적 `session.begin_nested()` 를 감싸거나, 그 안에 들어 있으면 — async 세계에서는 `async with`) 면제된다. `try` 안의 유일한 DB 호출이 선언된 **쓰기** 경계 (합류든 독립이든 — 각자 자기 실패를 격리한다) 이고 경계 자신의 세션을 건드리는 것이 하나도 없을 때도 면제된다 | — |
| 7 | `external-await-in-boundary` | async 경계가 자기 세션이 아닌 것을 await 한다 (HTTP 호출, 큐 발행) — 왕복이 끝날 때까지 커넥션이 붙들려 있다. 스캔 대상 트리 어디엔가 선언된 **쓰기** 경계를 부르는 것은 면제된다 | — |
| 8 | `unawaited-session-call` | `await` 를 빠뜨려 아예 실행되지 않는 `AsyncSession` 호출 — `execute(...)` 라면 쓰기가 사라지고 호출자는 성공을 본다. 경계 안의 `flush()` 라면 행 자체는 커밋이 저장하지만, 그 호출이 가져왔어야 할 id 가 없다 | — |
| — | `unresolved-receiver` | `x.commit()` / `x.connection()` 인데 `x` 가 세션인지 검사기가 판단할 수 없다 — 조용히 넘어가는 대신 규칙 1 과 5 가 보고한다. 이름에 타입을 붙이거나 `unresolved_allowlist` 에 등록하라 | — |
| — | `unused-ignore` | 아무것도 억제하지 않거나 규칙 이름을 지정하지 않은 ignore | — |

**0.2.0 에서 올리는 중이라면**, 예전에 보고하지 않던 것을 보고하는 규칙이 여럿
있다. 코드를 그대로 두어도 초록불이던 빌드가 빨간불이 될 수 있다는 뜻이다.
할 말이 가장 많은 둘은 아래에 따로 적었고, 나머지는 한 줄씩:

- **규칙 2** 는 예전에 놓치던 쓰기 두 모양을 잡는다 — 체이닝된 Core DML 호출
  (`execute(insert(...).values(...))`, `update`/`delete` 도 같다) 과 리터럴
  `execute(text("INSERT ..."))`. 그리고 경계 데코레이터가 import 별칭으로
  들어온 함수를 더는 보고하지 않는다.
- **규칙 3** 은 그 별칭을 해석한다. 그래서 `from txbound import
  independent_transaction as sync_it` 뒤에 숨어 있던, ORM 파라미터를 받는
  `@independent_transaction` 이 이제 보고된다.
- **규칙 7** 은 스캔 대상 트리에 선언된 경계를 부르는 것을 면제한다. 조합된
  서비스 호출과 `@independent_transaction` 호출이 외부 왕복으로 보고되는 일이
  사라진다. 이 면제는 **쓰기** 경계에서만 수확하므로,
  `@transactional(read_only=True)` 접근자를 향한 `await self.repo.get(id)` 는
  예전에 보고되지 않던 것이 이제 보고된다.
- **규칙 6** 은 유일한 DB 호출이 선언된 쓰기 경계인 삼킴을 면제하고, 반대로
  읽기 전용 안쪽 호출을 둘러싼 삼킴이나 경계 자신의 세션을 직접 건드리는
  삼킴은 더 이상 면제하지 않는다.
- **규칙 8** 의 `flush()` 메시지는 더 이상 쓰기가 사라진다고 말하지 않는다 —
  경계 안이라면 행은 커밋이 저장하고, 깨지는 것은 그 호출이 가져왔어야 할
  id 다.

판정이 코드에 대해 틀렸다면 `# txbound: ignore[rule-name]` 주석이 탈출구다.
애노테이션은 만능이 아니다: 검사기가 어떤 수신자를 세션으로 알아보지 못한
경우에만 도움이 된다 — `self.repo: ReadRepo` 를 붙여도 규칙 7 은 조용해지지
않고, 규칙 2 와 3 의 답은 타입이 아니라 각각 경계와 스칼라 파라미터다.

> **규칙 8 — 빠뜨린 `await`.** 이 규칙이 보고하는 것은 실제로 일어나는
> 조용한 쓰기 유실이다: `await` 없는 `session.execute(...)` 는 코루틴을 만들어
> 그대로 버리므로 문장이 실행되지 않고, 경계는 빈 트랜잭션을 커밋하며,
> 호출자는 성공을 본다. 런타임 가드는 구조적으로 이것을 볼 수 없다 —
> 관측할 문장 자체가 없다 — 그래서 여기에 있다. 판정이 틀렸다면
> `# txbound: ignore[unawaited-session-call]` 이 그 줄만의 탈출구다.
>
> 커버리지는 검사기가 확신할 수 있는 지점에서 멈춘다. 수신자가 `AsyncSession`
> 으로 해석되어야 한다 — 그것으로 애노테이트된 파라미터나 속성이면 되고, 위의
> `AsyncDbSession` 같은 별칭을 거쳐도 된다. 모듈 수준 별칭은 그 모듈이 직접
> **정의**했거나 이름으로 **import** 한 경우 (`from .deps import
> AsyncDbSession`) 따라간다. 별칭이 사슬로 이어져 있어도, `__init__.py` 를 통해
> 재수출된 것이어도 따라간다. 따라가지 않는 것은 셋이다: 그 모듈이 정의하지도
> import 하지도 않은 이름, 그 모듈이 스스로 바인딩한 이름 (자기 `class`, `def`,
> 대입이 언제나 이긴다), 그리고 점으로 이어 쓴 참조 (`import app.deps` 뒤의
> `db: app.deps.AsyncDbSession`). 그리고 그 결과가 `async def` 안에서
> 버려져야 한다. 이 별칭 해석은 이 규칙만의 것이 아니다 — 규칙 1, 2, 5, 7 도
> 같은 표를 통해 수신자를 읽는다.
>
> 구체적으로 `AsyncSession` 임을 보일 수 없는 수신자는, 팩토리 호출로만
> 만들어진 것 (`db = AsyncSessionLocal()`) 을 포함해 **보고하지 않는다**:
> 동기 `Session` 의 `flush()`/`delete()` 는 `None` 을 돌려주고 이미 실행된
> 뒤이므로, 그것까지 잡으면 소음이 된다. 이 규칙은 소음보다 침묵 쪽으로
> 기울므로, 통과했다는 것이 빠뜨린 `await` 가 하나도 없다는 증명은 아니다.

> **규칙 7 — `async-boundary` 에서 이름이 바뀌었다.** 1.0.0 이전에는 `async def`
> 에 붙은 경계를 전부 잡았다. 이제 그 모양은 지원되므로, 규칙은 원래 대리하고
> 있던 위험 자체를 겨냥하도록 방향을 다시 잡고 이름도 함께 바뀌었다. 빨간불이던
> 빌드 일부가 초록불이 된다. 다만 0.2.0 에서 넘어온
> `# txbound: ignore[async-boundary]` 주석은 이제 없는 규칙 이름을 가리키며,
> 알 수 없는 규칙을 가리키는 ignore 는 `unused-ignore` 로 보고되고
> **1 로 종료한다** —
> 파일에 다른 위반이 하나도 없어도 그렇다. `async def` 에 붙은 경계를 봐주던
> 주석이라면 지워라. 그 줄이 정말로 자기 세션이 아닌 것을 await 한다면
> `external-await-in-boundary` 로 이름을 바꿔라.

규칙 1 과 5–8 은 설정이 필요 없지만 *파일* 은 필요하다. 루트를 하나도
설정하지 않으면 체커는 아무 파일도 훑지 않으므로, 통과를 출력하는 대신
"아무것도 검사하지 않았다" 고 보고하고 **1 로 종료한다**. 0 개 파일을
스캔한 게이트가 초록불이어서는 안 된다.

규칙 2–4 는 추가로 코드가 어디 있는지 알아야 하며 **설정 전에는 꺼져
있다** — 통과가 아니라 건너뜀으로 보고된다:

```toml
[tool.txbound.check]
scan_roots = ["myapp/services"]         # rule 2: code that must declare boundaries
scan_files = ["myapp/tasks.py"]         # single files to scan, same rules
entrypoint_roots = ["myapp/api"]        # rules 1 & 4-8 additionally look here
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

## 이 패키지가 하지 않는 것

어디서 멈추는지를 아는 것은 무엇을 하는지 아는 것만큼의 값어치가 있다.

- **전파 모드는 다섯이 아니라 둘이다.** REQUIRED와 REQUIRES_NEW. MANDATORY,
  SUPPORTS, NEVER, NOT_SUPPORTED는 없고, **명시적 NESTED도 없다** — 조인된 내부
  경계는 항상 savepoint 안에서 돌고, 그건 끌 수 있는 것이 아니다.
- **재시도하지 않는다.** 교착이나 직렬화 실패는 그대로 올라간다. 어떤 작업이
  반복해도 안전한지는 호출자의 판단이고, 데코레이터가 짐작해서 반복하면 데이터베이스
  밖의 부수효과까지 반복된다. MySQL과 MariaDB에서는 이 "그대로 올라간다"가 항상
  이 문장이 암시하는 곳에서 일어나지는 않는다 — 아래 InnoDB 교착 항목을 참고.
- **after-commit 훅이 없다.** 아웃박스 행과 이벤트 발행은 이 패키지의 일이 아니다.
  경계는 커밋에서 끝난다.
- **데이터베이스는 하나다.** 멀티 DB 라우팅도, 2단계 커밋도, 분산 트랜잭션도 없다.
- **세션은 당신 것이다.** 진입점이 만들고, 수명을 소유하고, 닫는다. 이 패키지가
  정하는 것은 *언제 커밋되는가*뿐이다.
- **세션을 우회하는 쓰기는 런타임 가드에 보이지 않는다.** 날 `engine.connect()`는
  가드가 듣는 ORM 이벤트를 하나도 발생시키지 않는다. 그 영역은 정적 검사기의 몫이다
  — rule 5, `raw-connection`.
- **MySQL과 MariaDB에서는 조인된 경계 안의 교착이 바깥의 작업까지 조용히
  잃는다.** InnoDB는 교착 시 트랜잭션 전체를 롤백하며 모든 savepoint를 함께
  파기한다. 그래서 정작 실패하는 것은 조인된 호출 자신의
  `ROLLBACK TO SAVEPOINT`이고 — 에러 1305, *SAVEPOINT … does not exist* —
  그것이 교착 에러를 덮어써서 바깥은 교착을 보지도 못한다. 이어지는 바깥의
  `commit()`은 아무것도 던지지 않는다. 커밋할 트랜잭션이 남아 있지 않기
  때문이고, **바깥이 직접 한 쓰기도 함께 사라진다.** 내부 실패를 삼킨 호출자는
  — 문서가 지원한다고 적어둔 바로 그 행동이다 — 자기 쓰기가 커밋됐다고 믿고
  떠난다. 어떤 라이브러리도 막을 수 없다: 이 패키지가 제어를 넘겨받기 전에
  savepoint가 이미 사라져 있다.
  `test_a_deadlock_in_a_joined_boundary_hollows_the_outer_commit`이 검증한다.
  [검증된 조합](#검증된-조합)을 참고.

같은 문제를 다르게 푸는 패키지가 둘 더 있다:
[`sqlalchemy-transactional`](https://pypi.org/project/sqlalchemy-transactional/),
[`transactional-sqlalchemy`](https://pypi.org/project/transactional-sqlalchemy/).
직접 읽고 판단하시길 — 남의 동작을 여기 적어두면 그쪽이 릴리스하는 순간 낡은 말이
되고, 이웃에 대한 낡은 주장은 없느니만 못하다.

## 요구사항

- Python 3.11+
- SQLAlchemy 2.0+
- `txbound.asyncio` 에는 `asyncio` extra
  (`pip install "transactional-boundary[asyncio]"`) 가 필요하다. SQLAlchemy
  자신의 `asyncio` extra 를, 따라서 `greenlet` 을 함께 끌고 온다. 여기에 원하는
  async 드라이버 (`asyncpg`, `aiosqlite`, …) 를 더하면 된다. 동기 전용 스택에는
  아무것도 필요 없다: 동기 쪽 코드는 `sqlalchemy.ext.asyncio` 를 import 하지
  않는다.

### 검증된 조합

아래 모든 행은 CI의 스텝 하나에 대응하고, 각 스텝은 자기 테스트가 skip되면
빌드를 실패시킨다 — SQLite 행은 예외다: 그 테스트들은 `skipif`가 전혀 없어서
처음부터 skip될 수가 없고, CI의 skip 감시가 실제로 지켜보는 것은 그 행 뒤에서
SQLite로 도는 조합 매트릭스 파일들이다. "될 것이다"를 근거로 올라간 행은 없다.

| 엔진 | 드라이버 | 동기 | 비동기 | 비고 |
|---|---|---|---|---|
| SQLite 3 | 내장 / `aiosqlite` | ✓ | ✓ | 드라이버에게서 BEGIN 제어를 가져와야 한다 — [SQLite](#sqlite-begin-제어를-드라이버에게서-가져오기) 참고. savepoint 계약이 여기서는 틀린 이유로 통과하므로 CI는 PostgreSQL로 증명한다 |
| PostgreSQL 16 | `psycopg2` | ✓ | — | |
| PostgreSQL 16 | `psycopg` (3) | ✓ | — | 동기 전용 — 비동기 계약은 이 드라이버가 아니라 `asyncpg`로 돈다 |
| PostgreSQL 16 | `asyncpg` | — | ✓ | |
| MySQL 8 | `PyMySQL` / `aiomysql` | ✓ | ✓ | 모든 경계 계약이 성립한다. 예외 하나 — 조인된 경계 안의 교착은 바깥의 쓰기를 조용히 잃는다: [이 패키지가 하지 않는 것](#이-패키지가-하지-않는-것) 참고. `lock_timeout`은 경고한다. 이를 지키는 것은 PostgreSQL뿐 |
| MariaDB 11 | `PyMySQL` / `aiomysql` | ✓ | ✓ | MySQL과 동일 |

- **Python:** 3.11, 3.12, 3.13, 3.14 — 각 버전의 상위 EOL까지 매트릭스에 남는다.
- **SQLAlchemy:** 2.x, 하한 `2.0`. 이 하한은 가정이 아니라 실측이다 — 다만
  **Python 3.11에서**, 그리고 **PostgreSQL과 MySQL에 대해서만**이다: CI가
  그 자리에서 정확히 `2.0.0`을 설치해 전체 스위트를 돌린다. MariaDB는 MySQL과
  같은 dialect를 쓰고 같은 잡 앞쪽 단계에서 이미 최신 SQLAlchemy로 전체 실행을
  거쳤으므로, 하한 스텝은 그것을 다시 하지 않는다. 프리릴리스 실행도 매
  빌드마다 하지만, 그것이 빌드를 막지는 않는다. 별개로: `2.0.16` 미만의
  SQLAlchemy는 Python 3.12 이상에서 import 시점에 `DeprecationWarning`을
  낸다 (`sqlalchemy.sql.sqltypes.Interval`이 클래스 정의 시점에 폐기된
  `datetime.utcfromtimestamp`를 호출한다) — 그 자체로는 무해하고, 경고를
  에러로 바꾸는 프로젝트에서만 치명적이다. 당신의 프로젝트가 그렇고 Python
  3.12 이상을 쓴다면 SQLAlchemy `2.0.16` 이상을 쓰시라. 그 밖의 경우는 실측된
  하한에 그대로 있어도 된다. 이것이 의존성 선언을 바꾸지는 않는다 — 여전히
  `sqlalchemy>=2.0`이다.

이 표에 없는 엔진은 지원하지 않는 것이라기보다 **측정되지 않은 것**이다 — 실패한다고
주장하지 않는다. 돌려보셨다면 무슨 일이 있었는지 이슈로 알려주시는 것이 가장 도움이
된다.

## 안정성

**SemVer가 무엇을 덮는가.** 공개 API는 `txbound`와 `txbound.asyncio`가 `__all__`로
내보내는 것이다. 밑줄 모듈(`txbound._core`, `txbound._guard`, …)을 통해 닿는 것은
내부 구현이고 어느 릴리스에서든 바뀔 수 있다.

**정적 검사기의 findings는 덮지 않는다.** 규칙이 더 보게 되면 바뀌지 않은 코드에서
초록이던 빌드가 빨개진다 — 0.2.0에서 1.0.0 사이에 실제로 그랬고, 네 개 규칙이
이전에 보고하지 않던 곳에서 보고하기 시작했다. 규칙 변경은 minor 릴리스로 나가며,
그때마다 무엇이 새로 보고되고 왜인지를 CHANGELOG에 별도로 적는다. 새 finding이
당신의 코드에서 틀렸다면 `# txbound: ignore[rule-name]`이 탈출구이고, 그에 대한
이슈는 받을 가치가 있다.

**폐기.** 없어질 것은 제거 전 최소 한 번의 minor 릴리스 동안 `DeprecationWarning`을
내고, CHANGELOG가 무엇이 대신하는지 적는다.

**지원 기간.** 각 파이썬 버전은 상위 EOL까지 테스트 매트릭스에 남는다. SQLAlchemy는
[검증된 조합](#검증된-조합)의 하한부터 2.x 전 범위를 지원한다.

**설치한 것을 검증하려면.** 릴리스는 GitHub Actions에서 PyPI의 trusted publishing으로
발행되며 — 유출될 API 토큰이 존재하지 않는다 — 아티팩트에는 PEP 740 provenance
attestation이 붙는다. 검증은
[`pypi-attestations`](https://pypi.org/project/pypi-attestations/) 도구로 한다
(`pip install pypi-attestations`):

```bash
python -m pypi_attestations verify pypi \
  --repository https://github.com/nohchang/transactional-boundary \
  <내려받은-파일>
```

## License

MIT
