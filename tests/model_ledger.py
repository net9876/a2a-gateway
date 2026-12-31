"""A stand-in for the shared ledger, for tests only (ADR 0020: this service has none)."""

from __future__ import annotations

from sqlalchemy import BigInteger, Column, MetaData, String, Table, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from modelgw.budget import BudgetRefused, Reservation

META = MetaData()
MONEY = Table(
    "test_money",
    META,
    Column("scope", String(200), primary_key=True),
    Column("left_micro_usd", BigInteger, nullable=False),
)
RESERVED = Table(
    "test_reserved",
    META,
    Column("id", String(200), primary_key=True),
    Column("scope", String(200), primary_key=True),
    Column("micro_usd", BigInteger, nullable=False),
    Column("state", String(20), nullable=False),
)


class TestLedger:
    __test__ = False

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def open(self, **left: int) -> TestLedger:
        """``caller=100``: every caller scope starts with this much. Unnamed kinds are free."""
        async with self.engine.begin() as c:
            await c.run_sync(META.drop_all)
            await c.run_sync(META.create_all)
            for scope, money in left.items():
                await c.execute(insert(MONEY).values(scope=scope, left_micro_usd=money))
        return self

    async def reserve(self, r: Reservation) -> None:
        async with self.engine.begin() as c:
            if (await c.execute(select(RESERVED).where(RESERVED.c.id == r.id))).first():
                return
            for kind in sorted({s.partition(":")[0] for s in r.scopes}):
                if not (await c.execute(select(MONEY).where(MONEY.c.scope == kind))).first():
                    continue
                took = await c.execute(
                    update(MONEY)
                    .where(MONEY.c.scope == kind, MONEY.c.left_micro_usd >= r.micro_usd)
                    .values(left_micro_usd=MONEY.c.left_micro_usd - r.micro_usd)
                )
                if took.rowcount != 1:
                    raise BudgetRefused(kind)  # and everything above is rolled back
                row = {"id": r.id, "scope": kind, "micro_usd": r.micro_usd, "state": "open"}
                await c.execute(insert(RESERVED).values(**row))

    async def settle(self, id: str, micro_usd: int | None) -> None:
        await self._close(id, micro_usd, "unknown" if micro_usd is None else "settled")

    async def release(self, id: str) -> None:
        await self._close(id, 0, "released")

    async def _close(self, id: str, cost: int | None, state: str) -> None:
        async with self.engine.begin() as c:
            found = select(RESERVED).where(RESERVED.c.id == id, RESERVED.c.state == "open")
            for row in (await c.execute(found)).all():
                back = 0 if cost is None else row.micro_usd - cost
                await c.execute(
                    update(MONEY)
                    .where(MONEY.c.scope == row.scope)
                    .values(left_micro_usd=MONEY.c.left_micro_usd + back)
                )
            await c.execute(update(RESERVED).where(RESERVED.c.id == id).values(state=state))

    async def left(self, kind: str) -> int:
        async with self.engine.connect() as c:
            query = select(MONEY.c.left_micro_usd).where(MONEY.c.scope == kind)
            return int((await c.execute(query)).scalar_one())

    async def states(self) -> list[str]:
        async with self.engine.connect() as c:
            query = select(RESERVED.c.state).order_by(RESERVED.c.id)
            return [str(s) for s in (await c.execute(query)).scalars()]
