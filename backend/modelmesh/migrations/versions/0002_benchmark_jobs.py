"""Store resumable benchmark jobs and their checkpoints."""

import sqlalchemy as sa
from alembic import op

revision = "0002_benchmark_jobs"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_attempts_tenant_key", "attempts", ["tenant", "key"])
    op.create_table(
        "benchmark_jobs",
        sa.Column("id", sa.String(63), primary_key=True),
        sa.Column("tenant", sa.String(63), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created", sa.Double, nullable=False),
        sa.Column("expires", sa.Double, nullable=False),
        sa.Column("started", sa.Double),
        sa.Column("completed", sa.Double),
        sa.Column("lease_owner", sa.String(63)),
        sa.Column("lease_until", sa.Double, nullable=False),
        sa.Column("payload", sa.Text),
        sa.Column("catalog_revision", sa.String(64)),
        sa.Column("spending_limit", sa.Numeric(24, 12)),
        sa.Column("report", sa.JSON),
        sa.Column("error", sa.String(160)),
    )
    op.create_index(
        "ix_benchmark_jobs_ready", "benchmark_jobs", ["status", "lease_until", "created"]
    )
    op.create_index("ix_benchmark_jobs_tenant_created", "benchmark_jobs", ["tenant", "created"])
    op.create_table(
        "benchmark_checkpoints",
        sa.Column(
            "job",
            sa.String(63),
            sa.ForeignKey("benchmark_jobs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("policy", sa.String(32), primary_key=True),
        sa.Column("ordinal", sa.Integer, primary_key=True),
        sa.Column("request_id", sa.String(63), nullable=False),
        sa.Column("started", sa.Double, nullable=False),
        sa.Column("completed", sa.Double),
        sa.Column("result", sa.JSON),
    )


def downgrade():
    op.drop_table("benchmark_checkpoints")
    op.drop_table("benchmark_jobs")
    op.drop_index("ix_attempts_tenant_key", table_name="attempts")
