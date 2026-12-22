"""Mock payment ledger: the only source of truth about money in the demo. Moves none.

It has its own database, apart from the billing service. One operation has at most one entry
and one approval at most one entry (both are unique keys), so whatever goes wrong above it, a
second refund for the same approval cannot be recorded. ``void`` writes a tombstone for an
operation that never arrived: a refund that turns up late then finds its key taken.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import Integer, String, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from a2agw.store.db import sessionmaker, transaction
from refund_demo.trace import now_iso


class LedgerDeclined(Exception):
    """The ledger answered: nothing was recorded for this request."""


class LedgerTimeout(Exception):
    """No answer. The refund may or may not have been recorded."""


class Base(DeclarativeBase):
    pass


class PaymentRow(Base):
    __tablename__ = "demo_payment"
    payment_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    customer_id: Mapped[str] = mapped_column(String(128))
    amount_minor: Mapped[int] = mapped_column(Integer)
    refunded_minor: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(3))


class EntryRow(Base):
    __tablename__ = "demo_ledger_entry"
    operation_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    approval_id: Mapped[str] = mapped_column(String(128), unique=True)
    entry_id: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(16))
    payment_id: Mapped[str] = mapped_column(String(128), index=True)
    amount_minor: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3))
    recorded_at: Mapped[str] = mapped_column(String(40))


@dataclass(frozen=True, slots=True)
class Payment:
    payment_id: str
    customer_id: str
    amount_minor: int
    refunded_minor: int
    currency: str


@dataclass(frozen=True, slots=True)
class Entry:
    entry_id: str
    operation_id: str
    approval_id: str
    kind: str
    payment_id: str
    amount_minor: int
    currency: str
    recorded_at: str

    def to_doc(self) -> dict[str, Any]:
        return asdict(self)


def _entry(r: EntryRow) -> Entry:
    return Entry(
        r.entry_id,
        r.operation_id,
        r.approval_id,
        r.kind,
        r.payment_id,
        r.amount_minor,
        r.currency,
        r.recorded_at,
    )


class MockLedger:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._sessions = sessionmaker(engine)

    async def create(self, *payments: Payment) -> None:
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with transaction(self._sessions) as s:
            s.add_all([PaymentRow(**asdict(p)) for p in payments])

    async def refund(
        self,
        *,
        operation_id: str,
        approval_id: str,
        payment_id: str,
        amount_minor: int,
        currency: str,
    ) -> Entry:
        """Record one refund. Repeating the same operation returns the first entry."""
        row = EntryRow(
            operation_id=operation_id,
            approval_id=approval_id,
            entry_id=f"led_{uuid.uuid4().hex}",
            kind="refund",
            payment_id=payment_id,
            amount_minor=amount_minor,
            currency=currency,
            recorded_at=now_iso(),
        )
        entry = _entry(row)
        try:
            async with transaction(self._sessions) as s:
                s.add(row)
                await s.flush()  # takes the unique keys first: concurrent repeats stop here
                changed = await s.execute(
                    update(PaymentRow)
                    .where(
                        PaymentRow.payment_id == payment_id,
                        PaymentRow.currency == currency,
                        PaymentRow.refunded_minor + amount_minor <= PaymentRow.amount_minor,
                    )
                    .values(refunded_minor=PaymentRow.refunded_minor + amount_minor)
                )
                if changed.rowcount != 1:  # pyright: ignore[reportAttributeAccessIssue]
                    raise LedgerDeclined("more than the payment has left, or no such payment")
        except IntegrityError:
            existing = await self.entry(operation_id)
            if (
                existing is not None
                and existing.kind == "refund"
                and (existing.approval_id, existing.payment_id, existing.amount_minor)
                == (approval_id, payment_id, amount_minor)
                and existing.currency == currency
            ):
                return existing
            raise LedgerDeclined("operation or approval already has an entry") from None
        return entry

    async def void(
        self, *, operation_id: str, approval_id: str, payment_id: str, currency: str
    ) -> Entry:
        """The entry of the operation; if there is none, a tombstone that blocks a late one."""
        try:
            async with transaction(self._sessions) as s:
                s.add(
                    EntryRow(
                        operation_id=operation_id,
                        approval_id=approval_id,
                        entry_id=f"led_{uuid.uuid4().hex}",
                        kind="void",
                        payment_id=payment_id,
                        amount_minor=0,
                        currency=currency,
                        recorded_at=now_iso(),
                    )
                )
        except IntegrityError:
            pass
        entry = await self.entry(operation_id)
        if entry is None:
            raise LedgerDeclined("the approval has an entry of another operation")
        return entry

    # ---- read only (viewer, receipt verification) ----------------------------------------

    async def entry(self, operation_id: str) -> Entry | None:
        async with self._sessions() as s:
            row = await s.get(EntryRow, operation_id)
            return _entry(row) if row is not None else None

    async def entries(self, payment_id: str) -> list[Entry]:
        async with self._sessions() as s:
            rows = await s.scalars(
                select(EntryRow)
                .where(EntryRow.payment_id == payment_id)
                .order_by(EntryRow.recorded_at)
            )
            return [_entry(r) for r in rows]

    async def payment(self, payment_id: str) -> Payment | None:
        async with self._sessions() as s:
            r = await s.get(PaymentRow, payment_id)
            if r is None:
                return None
            return Payment(
                r.payment_id, r.customer_id, r.amount_minor, r.refunded_minor, r.currency
            )
