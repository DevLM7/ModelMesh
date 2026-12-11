from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Double,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    case,
    func,
    select,
    text,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.sql.elements import ColumnElement

from .schema import BudgetSpec


class Base(DeclarativeBase):
    pass


class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(63), primary_key=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class Record(Base):
    __tablename__ = "catalog"
    tenant: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), primary_key=True)
    id: Mapped[str] = mapped_column(String(63), primary_key=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class AccessKey(Base):
    __tablename__ = "access_keys"
    id: Mapped[str] = mapped_column(String(63), primary_key=True)
    tenant: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    digest: Mapped[str] = mapped_column(String(64), unique=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)
    revoked: Mapped[bool] = mapped_column(default=False)
    last_used: Mapped[float | None] = mapped_column(Double)


class RequestLog(Base):
    __tablename__ = "requests"
    __table_args__ = (Index("ix_requests_tenant_created", "tenant", "created"),)
    id: Mapped[str] = mapped_column(String(63), primary_key=True)
    tenant: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    project: Mapped[str] = mapped_column(String(63))
    key: Mapped[str] = mapped_column(String(63))
    created: Mapped[float] = mapped_column(Double)
    latency_ms: Mapped[float | None] = mapped_column(Double)
    status: Mapped[str] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(63))
    provider: Mapped[str | None] = mapped_column(String(63))
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class RequestContent(Base):
    __tablename__ = "request_contents"
    __table_args__ = (Index("ix_request_contents_tenant", "tenant"),)
    request: Mapped[str] = mapped_column(
        ForeignKey("requests.id", ondelete="CASCADE"), primary_key=True
    )
    tenant: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    created: Mapped[float] = mapped_column(Double)
    expires: Mapped[float] = mapped_column(Double, index=True)
    payload: Mapped[str] = mapped_column(Text)


class Attempt(Base):
    __tablename__ = "attempts"
    __table_args__ = (
        Index("ix_attempts_tenant_created", "tenant", "created"),
        Index("ix_attempts_request", "request"),
        Index("ix_attempts_tenant_key", "tenant", "key"),
    )
    id: Mapped[str] = mapped_column(String(63), primary_key=True)
    request: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"))
    tenant: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    project: Mapped[str] = mapped_column(String(63))
    key: Mapped[str] = mapped_column(String(63))
    model: Mapped[str] = mapped_column(String(63))
    provider: Mapped[str] = mapped_column(String(63))
    created: Mapped[float] = mapped_column(Double)
    amount: Mapped[Decimal] = mapped_column(Numeric(24, 12))
    status: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class Audit(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_tenant_created", "tenant", "created"),)
    id: Mapped[str] = mapped_column(String(63), primary_key=True, default=lambda: uuid4().hex)
    tenant: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    actor: Mapped[str] = mapped_column(String(63))
    action: Mapped[str] = mapped_column(Text)
    created: Mapped[float] = mapped_column(Double)


class BenchmarkJob(Base):
    __tablename__ = "benchmark_jobs"
    __table_args__ = (
        Index("ix_benchmark_jobs_ready", "status", "lease_until", "created"),
        Index("ix_benchmark_jobs_tenant_created", "tenant", "created"),
    )
    id: Mapped[str] = mapped_column(String(63), primary_key=True)
    tenant: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    mode: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(16))
    created: Mapped[float] = mapped_column(Double)
    expires: Mapped[float] = mapped_column(Double)
    started: Mapped[float | None] = mapped_column(Double)
    completed: Mapped[float | None] = mapped_column(Double)
    lease_owner: Mapped[str | None] = mapped_column(String(63))
    lease_until: Mapped[float] = mapped_column(Double, default=0)
    payload: Mapped[str | None] = mapped_column(Text)
    catalog_revision: Mapped[str | None] = mapped_column(String(64))
    spending_limit: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    report: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(String(160))

    def owned_by(self, lease: str | None) -> bool:
        return bool(
            lease
            and self.lease_owner == lease
            and self.status == "running"
            and self.lease_until > now()
            and self.expires > now()
        )


class BenchmarkCheckpoint(Base):
    __tablename__ = "benchmark_checkpoints"
    job: Mapped[str] = mapped_column(
        ForeignKey("benchmark_jobs.id", ondelete="CASCADE"), primary_key=True
    )
    policy: Mapped[str] = mapped_column(String(32), primary_key=True)
    ordinal: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[str] = mapped_column(String(63))
    started: Mapped[float] = mapped_column(Double)
    completed: Mapped[float | None] = mapped_column(Double)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)


def now() -> float:
    return datetime.now(UTC).timestamp()


def period_start(period: str, timestamp: float) -> float:
    point = datetime.fromtimestamp(timestamp, UTC)
    return point.replace(
        day=1 if period == "monthly" else point.day, hour=0, minute=0, second=0, microsecond=0
    ).timestamp()


class Database:
    def __init__(self, url: str):
        self.sqlite = url.startswith("sqlite")
        self.engine = create_async_engine(url, pool_pre_ping=True, hide_parameters=True)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def write(self, tenant: str | None = None) -> AsyncIterator[AsyncSession]:
        async with self.session() as db, db.begin():
            if self.sqlite:
                await db.execute(text("BEGIN IMMEDIATE"))
            elif tenant is None:
                await db.execute(text("SELECT pg_advisory_xact_lock(71736413)"))
            else:
                await db.execute(select(Tenant.id).where(Tenant.id == tenant).with_for_update())
            yield db

    async def get(self, tenant: str, kind: str, id: str) -> dict[str, Any] | None:
        async with self.session() as db:
            row = await db.get(Record, (tenant, kind, id))
            return row.data if row else None

    async def catalog(self, tenant: str, *kinds: str) -> dict[str, dict[str, dict[str, Any]]]:
        result: dict[str, dict[str, dict[str, Any]]] = {kind: {} for kind in kinds}
        async with self.session() as db:
            rows = await db.scalars(
                select(Record)
                .where(Record.tenant == tenant, Record.kind.in_(kinds))
                .order_by(Record.id)
            )
            for row in rows:
                result[row.kind][row.id] = row.data
        return result

    async def start_request(self, row: RequestLog) -> None:
        async with self.session.begin() as db:
            db.add(row)

    async def finish_request(
        self, id: str, status: str, latency: float, data: dict[str, Any]
    ) -> None:
        async with self.session.begin() as db:
            row = await db.get(RequestLog, id)
            if row:
                row.status = status
                row.latency_ms = latency
                row.data = data
                row.model = data.get("selected_model")
                row.provider = data.get("selected_provider")

    async def balances(
        self,
        db: AsyncSession,
        tenant: str,
        project: str | None = None,
        key: str | None = None,
    ) -> list[dict[str, Any]]:
        budgets = await db.scalars(
            select(Record).where(Record.tenant == tenant, Record.kind == "budget")
        )
        summaries = []
        instant = now()
        for row in budgets:
            spec = BudgetSpec.model_validate(row.data)
            if project is not None and spec.scope == "project" and spec.subject != project:
                continue
            if key is not None and spec.scope == "key" and spec.subject != key:
                continue
            start = period_start(spec.period, instant)
            filters = [
                Attempt.tenant == tenant,
                Attempt.created >= start,
            ]
            if spec.scope == "project":
                filters.append(Attempt.project == spec.subject)
            if spec.scope == "key":
                filters.append(Attempt.key == spec.subject)
            amounts = await self.usage_amounts(db, *filters)
            reserved, actual, estimated = (amounts[k] for k in ("reserved", "actual", "estimated"))
            total = reserved + actual + estimated
            summaries.append(
                {
                    "id": row.id,
                    **spec.model_dump(),
                    "reserved": reserved,
                    "actual": actual,
                    "estimated": estimated,
                    "remaining": max(Decimal(0), spec.limit - total),
                    "period_started": start,
                    "warning_reached": total >= spec.limit * Decimal(str(spec.warning)),
                }
            )
        return summaries

    @staticmethod
    async def usage_amounts(db: AsyncSession, *filters: ColumnElement[bool]) -> dict[str, Decimal]:
        states = ("reserved", "actual", "estimated")
        amounts = (
            await db.execute(
                select(
                    *[
                        func.coalesce(
                            func.sum(case((Attempt.status == status, Attempt.amount), else_=0)), 0
                        )
                        for status in states
                    ]
                ).where(*filters)
            )
        ).one()
        return {
            status: Decimal(str(amount)).quantize(Decimal("0.000000000001"))
            for status, amount in zip(states, amounts)
        }

    async def reserve(
        self,
        attempt: Attempt,
        expected: dict[tuple[str, str], dict | None],
        benchmark_lease: str | None = None,
    ) -> str | None:
        async with self.write(attempt.tenant) as db:
            access = await db.get(AccessKey, attempt.key)
            if not access or access.revoked:
                return "invalid_key"
            expires = access.data.get("expires_at")
            if expires and datetime.fromisoformat(expires).timestamp() <= now():
                return "invalid_key"
            records = await db.scalars(
                select(Record).where(
                    Record.tenant == attempt.tenant,
                    tuple_(Record.kind, Record.id).in_(list(expected)),
                )
            )
            current = {(row.kind, row.id): row.data for row in records}
            if any(current.get(key) != original for key, original in expected.items()):
                return "routing_changed"
            budgets = await self.balances(db, attempt.tenant, attempt.project, attempt.key)
            if any(b["hard"] and attempt.amount > b["remaining"] for b in budgets):
                return "budget_exhausted"
            if benchmark_lease is not None:
                job = await db.get(BenchmarkJob, attempt.key, with_for_update=not self.sqlite)
                if (
                    not job
                    or job.tenant != attempt.tenant
                    or job.mode != "live"
                    or not job.owned_by(benchmark_lease)
                    or job.spending_limit is None
                ):
                    return "experiment_lease_lost"
                amounts = await self.usage_amounts(
                    db, Attempt.tenant == attempt.tenant, Attempt.key == job.id
                )
                if sum(amounts.values()) + attempt.amount > job.spending_limit:
                    return "experiment_budget_exhausted"
            if attempt.amount:
                for budget in budgets:
                    used = budget["actual"] + budget["estimated"] + budget["reserved"]
                    threshold = budget["limit"] * Decimal(str(budget["warning"]))
                    if used + attempt.amount < threshold:
                        continue
                    reference = f"{attempt.tenant}:{budget['id']}:{budget['period']}:{budget['period_started']}"
                    event_id = "budget-" + sha256(reference.encode()).hexdigest()[:48]
                    if not await db.get(Audit, event_id):
                        db.add(
                            Audit(
                                id=event_id,
                                tenant=attempt.tenant,
                                actor="gateway",
                                action="budget.warning " + budget["id"],
                                created=now(),
                            )
                        )
            db.add(attempt)
        return None

    async def settle(
        self, attempt: Attempt, status: str, amount: Decimal, data: dict[str, Any]
    ) -> None:
        async with self.write(attempt.tenant) as db:
            row = await db.get(Attempt, attempt.id)
            if row and row.status == "reserved":
                row.amount = amount
                row.status = status
                row.data = {**row.data, **data}
