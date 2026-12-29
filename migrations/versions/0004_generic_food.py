"""Editable simplified catalog, separate from official Ciqual references."""
from alembic import op
import sqlalchemy as sa

revision = "0004_generic_food"
down_revision = "0003_search_priority"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.create_table(
        "generic_food",
        sa.Column("slug", sa.String(80), primary_key=True),
        sa.Column("display_name", sa.String(300), nullable=False),
        sa.Column("aliases", sa.JSON(), nullable=False),
        sa.Column("ciqual_codes", sa.JSON(), nullable=False),
        sa.Column("carbs_override", sa.Float(), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_generic_food_active", "generic_food", ["active"])

def downgrade() -> None:
    op.drop_index("ix_generic_food_active", table_name="generic_food")
    op.drop_table("generic_food")
