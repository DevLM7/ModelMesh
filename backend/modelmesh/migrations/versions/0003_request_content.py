"""Store encrypted chat content separately from required request metadata."""

import sqlalchemy as sa
from alembic import op

revision = "0003_request_content"
down_revision = "0002_benchmark_jobs"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "request_contents",
        sa.Column(
            "request",
            sa.String(63),
            sa.ForeignKey("requests.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("tenant", sa.String(63), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("created", sa.Double, nullable=False),
        sa.Column("expires", sa.Double, nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
    )
    op.create_index("ix_request_contents_tenant", "request_contents", ["tenant"])
    op.create_index("ix_request_contents_expires", "request_contents", ["expires"])


def downgrade():
    op.drop_table("request_contents")
