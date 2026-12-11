import secrets
from dataclasses import dataclass
from datetime import datetime

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from sqlalchemy import select

from .config import Settings
from .database import AccessKey, Audit, Database, Record, Tenant, now
from .schema import KeySpec, Login, ProjectSpec, TenantSpec
from .state import State

PASSWORDS = PasswordHasher()
SESSION_TTL = 28_800


class GatewayError(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: int = 0):
        self.status = status
        self.code = code
        self.retry_after = retry_after
        super().__init__(message)

    def payload(self) -> dict:
        return {
            "error": {
                "message": str(self),
                "code": self.code,
                "type": {
                    401: "authentication_error",
                    403: "permission_error",
                    429: "rate_limit_error",
                }.get(
                    self.status, "invalid_request_error" if self.status < 500 else "server_error"
                ),
            }
        }


def bearer(value: str | None) -> str:
    prefix, _, token = (value or "").partition(" ")
    if prefix.lower() != "bearer" or not token or len(token) > 512 or " " in token:
        raise GatewayError(401, "invalid_key", "A bearer credential is required")
    return token


@dataclass(frozen=True)
class Principal:
    tenant: str
    username: str
    role: str


@dataclass(frozen=True)
class InferenceKey:
    tenant: str
    id: str
    spec: KeySpec
    tenant_spec: TenantSpec


async def authenticate_key(database: Database, settings: Settings, token: str) -> InferenceKey:
    if not token.startswith("mmk_"):
        raise GatewayError(401, "invalid_key", "Inference API key is invalid or expired")
    async with database.session.begin() as db:
        row = await db.scalar(
            select(AccessKey).where(AccessKey.digest == settings.digest("api", token))
        )
        if not row or row.revoked:
            raise GatewayError(401, "invalid_key", "Inference API key is invalid or expired")
        spec = KeySpec.model_validate(row.data)
        if spec.expires_at and spec.expires_at.timestamp() <= now():
            raise GatewayError(401, "invalid_key", "Inference API key is invalid or expired")
        if not row.last_used or row.last_used < now() - 30:
            row.last_used = now()
        tenant = await db.get(Tenant, row.tenant)
        if not tenant:
            raise GatewayError(401, "invalid_key", "Inference API key is invalid or expired")
        return InferenceKey(row.tenant, row.id, spec, TenantSpec.model_validate(tenant.data))


async def session_principal(
    database: Database, state: State, settings: Settings, token: str
) -> Principal:
    value = (
        await state.get("session:" + settings.digest("session", token))
        if token.startswith("mms_")
        else None
    )
    if not value:
        raise GatewayError(401, "invalid_session", "Sign in to use the administrative API")
    member = await database.get(value["tenant"], "member", value["username"])
    if not member or value["password"] != settings.digest("member", member["password"]):
        raise GatewayError(401, "invalid_session", "Sign in again to use the administrative API")
    return Principal(value["tenant"], value["username"], member["role"])


async def sign_in(
    database: Database, state: State, settings: Settings, login: Login, ip: str
) -> dict:
    limits = {f"login:{ip}": (15, 0, 0), f"login:{login.tenant}:{login.username}": (10, 0, 0)}
    permit, _, retry = await state.admit(limits, 0, 60)
    if not permit:
        raise GatewayError(429, "login_rate_limit", "Too many sign-in attempts", retry)
    member = await database.get(login.tenant, "member", login.username)
    fallback = await database.get("default", "member", settings.admin_user)
    import asyncio

    try:
        digest = (member or fallback or {})["password"]
        await asyncio.to_thread(PASSWORDS.verify, digest, login.password)
    except (KeyError, VerificationError) as exc:
        raise GatewayError(401, "invalid_credentials", "Invalid workspace or credentials") from exc
    if not member:
        raise GatewayError(401, "invalid_credentials", "Invalid workspace or credentials")
    token = "mms_" + secrets.token_urlsafe(32)
    await state.put(
        "session:" + settings.digest("session", token),
        {
            "tenant": login.tenant,
            "username": login.username,
            "password": settings.digest("member", member["password"]),
        },
        SESSION_TTL,
    )
    return {
        "token": token,
        "tenant": login.tenant,
        "username": login.username,
        "role": member["role"],
        "expires_in": SESSION_TTL,
    }


async def bootstrap(database: Database, settings: Settings) -> None:
    import asyncio

    from .schema import MockOptions, ModelSpec, Policy, ProviderSpec

    async with database.write() as db:
        if await db.get(Tenant, "default"):
            return
        db.add(
            Tenant(id="default", data=TenantSpec(label="Default workspace").model_dump(mode="json"))
        )
        await db.flush()
        db.add_all(
            [
                Record(
                    tenant="default",
                    kind="project",
                    id="default",
                    data=ProjectSpec(label="Default project").model_dump(mode="json"),
                ),
                Record(
                    tenant="default",
                    kind="member",
                    id=settings.admin_user,
                    data={
                        "role": "owner",
                        "password": await asyncio.to_thread(
                            PASSWORDS.hash, settings.admin_password
                        ),
                    },
                ),
            ]
        )
        if settings.demo:
            db.add(
                Record(
                    tenant="default",
                    kind="policy",
                    id="balanced",
                    data=Policy(cache_ttl=300).model_dump(mode="json"),
                )
            )
            for id, latency in (("mock-fast", 12), ("mock-steady", 40)):
                db.add(
                    Record(
                        tenant="default",
                        kind="provider",
                        id=id,
                        data=ProviderSpec(
                            kind="mock",
                            label=id,
                            local=True,
                            private=True,
                            mock=MockOptions(latency_ms=latency),
                        ).model_dump(mode="json"),
                    )
                )
                db.add(
                    Record(
                        tenant="default",
                        kind="model",
                        id=id,
                        data=ModelSpec(
                            provider=id,
                            upstream=id,
                            label=id,
                            streaming=True,
                            embeddings=True,
                            structured=True,
                            stop=True,
                            sampling=False,
                            latency_ms=latency,
                        ).model_dump(mode="json"),
                    )
                )


def audit(db, tenant: str, actor: str, action: str) -> None:
    db.add(Audit(tenant=tenant, actor=actor, action=action, created=now()))


def iso(value: float | None) -> str | None:
    from datetime import UTC

    return datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None
