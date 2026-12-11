import json
import logging
import re

from sqlalchemy.exc import SQLAlchemyError

from .config import Settings
from .database import Database, RequestContent, RequestLog, Tenant, now
from .schema import Chat, TenantSpec, TextPart
from .security import InferenceKey

MAX_TEXT = 16_384
DAY = 86_400
# Bound long alternatives and start token searches only at token boundaries.
SENSITIVE = re.compile(
    r"-----BEGIN [^\r\n]{0,48}PRIVATE KEY-----[\s\S]*?(?:-----END [^\r\n]{0,48}PRIVATE KEY-----|\Z)"
    r"""|\b(?:authorization["']?\s*[:=]\s*["']?)?(?:bearer|basic)\s+[a-z0-9._~+/=-]+"""
    r"|\b(?:mm[ks]_|sk[-_]|gsk_|AIza|gh[pousr]_|github_pat_|xox[baprs]-)[a-z0-9_-]{12,}"
    r"|(?<![a-z0-9_-])eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+"
    r"""|\b(?:authorization|api[-_ ]?key|password|passwd|secret|token|credential)["']?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}]+)"""
    r"|(?<=://)[^\s/@:]+:[^\s/@]+(?=@)"
    r"|(?<![a-z0-9._%+-])[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,253}\.[a-z]{2,63}\b",
    re.IGNORECASE,
)


class ChatCapture:
    def __init__(self, request: Chat):
        self.messages: list[tuple[str, str]] = []
        self.reply: list[str] = []
        self.remaining = MAX_TEXT
        for message in request.messages:
            if message.role in {"tool", "function"}:
                continue
            value = message.content
            if isinstance(value, list):
                value = "\n".join(part.text for part in value if isinstance(part, TextPart))
            if value:
                self.remaining -= len(value)
                if self.remaining < 0:
                    break
                self.messages.append((message.role, value))

    @classmethod
    def start(cls, request: Chat, access: InferenceKey) -> "ChatCapture | None":
        if access.tenant_spec.log_chat_content and not (
            request.mesh.private or access.spec.private
        ):
            return cls(request)
        return None

    def append(self, frame: dict, field: str) -> None:
        for choice in frame.get("choices") or []:
            content = (choice.get(field) or {}).get("content")
            if isinstance(content, str) and content:
                self.remaining -= len(content)
                if self.remaining >= 0:
                    self.reply.append(content)

    async def save(self, database: Database, config: Settings, tenant: str, request: str) -> None:
        if self.remaining < 0 or not (self.messages or self.reply):
            return
        payload = {
            "messages": [
                {"role": role, "content": SENSITIVE.sub("[redacted]", content)}
                for role, content in self.messages
            ],
            "response": SENSITIVE.sub("[redacted]", "".join(self.reply)),
        }
        encrypted = config.cipher("request-content").encrypt(json.dumps(payload).encode()).decode()
        try:
            async with database.write(tenant) as db:
                owner = await db.get(Tenant, tenant)
                if owner is None or not owner.data.get("log_chat_content"):
                    return
                row = await db.get(RequestLog, request)
                if (
                    row is None
                    or row.tenant != tenant
                    or row.status != "success"
                    or row.data.get("constraints", {}).get("private")
                ):
                    return
                stamp = now()
                settings = TenantSpec.model_validate(owner.data)
                db.add(
                    RequestContent(
                        request=request,
                        tenant=tenant,
                        created=stamp,
                        expires=stamp + settings.content_retention_days * DAY,
                        payload=encrypted,
                    )
                )
        except SQLAlchemyError:
            logging.getLogger("modelmesh").warning("Chat content could not be stored")
