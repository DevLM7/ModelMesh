"""Initial ModelMesh gateway schema."""

import sqlalchemy as sa
from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tenants",
        sa.Column("id", sa.String(63), primary_key=True),
        sa.Column("data", sa.JSON, nullable=False),
    )
    op.create_table(
        "catalog",
        sa.Column("tenant", sa.String(63), sa.ForeignKey("tenants.id"), primary_key=True),
        sa.Column("kind", sa.String(20), primary_key=True),
        sa.Column("id", sa.String(63), primary_key=True),
        sa.Column("data", sa.JSON, nullable=False),
    )
    op.create_table(
        "access_keys",
        sa.Column("id", sa.String(63), primary_key=True),
        sa.Column("tenant", sa.String(63), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False, unique=True),
        sa.Column("data", sa.JSON, nullable=False),
        sa.Column("revoked", sa.Boolean, nullable=False),
        sa.Column("last_used", sa.Double),
    )
    op.create_index("ix_access_keys_tenant", "access_keys", ["tenant"])
    op.create_table(
        "requests",
        sa.Column("id", sa.String(63), primary_key=True),
        sa.Column("tenant", sa.String(63), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("project", sa.String(63), nullable=False),
        sa.Column("key", sa.String(63), nullable=False),
        sa.Column("created", sa.Double, nullable=False),
        sa.Column("latency_ms", sa.Double),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("model", sa.String(63)),
        sa.Column("provider", sa.String(63)),
        sa.Column("data", sa.JSON, nullable=False),
    )
    op.create_index("ix_requests_tenant_created", "requests", ["tenant", "created"])
    op.create_table(
        "attempts",
        sa.Column("id", sa.String(63), primary_key=True),
        sa.Column(
            "request",
            sa.String(63),
            sa.ForeignKey("requests.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tenant", sa.String(63), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("project", sa.String(63), nullable=False),
        sa.Column("key", sa.String(63), nullable=False),
        sa.Column("model", sa.String(63), nullable=False),
        sa.Column("provider", sa.String(63), nullable=False),
        sa.Column("created", sa.Double, nullable=False),
        sa.Column("amount", sa.Numeric(24, 12), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("data", sa.JSON, nullable=False),
    )
    op.create_index("ix_attempts_tenant_created", "attempts", ["tenant", "created"])
    op.create_index("ix_attempts_request", "attempts", ["request"])
    op.create_table(
        "audit_events",
        sa.Column("id", sa.String(63), primary_key=True),
        sa.Column("tenant", sa.String(63), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("actor", sa.String(63), nullable=False),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("created", sa.Double, nullable=False),
    )
    op.create_index("ix_audit_events_tenant_created", "audit_events", ["tenant", "created"])


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP TABLE IF EXISTS semantic_cache")
    for table in ("audit_events", "attempts", "requests", "access_keys", "catalog", "tenants"):
        op.drop_table(table)
