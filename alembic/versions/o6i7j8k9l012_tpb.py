"""Optional TPB assembly. No library or config changes."""

import sqlalchemy as sa

from alembic import op

revision = "o6i7j8k9l012"
down_revision = "n5h6i7j8k901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tpb_plans",
        sa.Column(
            "series_id",
            sa.Integer(),
            sa.ForeignKey("series.id", ondelete="CASCADE"),
            unique=True,
            nullable=False,
        ),
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(20)),
        sa.Column("books", sa.JSON(), nullable=False),
    )
    op.create_table(
        "tpb_state",
        sa.Column("key", sa.String(100), unique=True, nullable=False),
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("value", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("tpb_state")
    op.drop_table("tpb_plans")
