"""Store the active discovery index and committed filter changes."""

import sqlalchemy as sa

from alembic import op

revision = "20261212_01"
down_revision = "20261027_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "discovery_batches",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "generation_id",
            sa.Integer(),
            sa.ForeignKey("catalog_generations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("data", sa.LargeBinary(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("discovery_batches")
