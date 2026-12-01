"""Add generic search priority for curated catalog ranking."""

from alembic import op
import sqlalchemy as sa

revision = "0003_search_priority"
down_revision = "0002_admin_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "food",
        sa.Column("search_priority", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_food_search_priority", "food", ["search_priority"])


def downgrade() -> None:
    op.drop_index("ix_food_search_priority", table_name="food")
    op.drop_column("food", "search_priority")
