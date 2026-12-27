"""add attendance_changes table (what Undo puts back)

Revision ID: 0011_attendance_changes
Revises: 0009_shopping_list
Create Date: 2026-12-27
"""
from alembic import op
import sqlalchemy as sa

revision = "0011_attendance_changes"
down_revision = "0009_shopping_list"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "attendance_changes",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("batch_id", sa.String(length=64), nullable=False, index=True),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("meal_type", sa.String(length=32), nullable=False),
        sa.Column("mealie_user_id", sa.String(length=64), nullable=False),
        sa.Column("old_status", sa.String(length=16), nullable=True),
        sa.Column("old_batch_id", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("attendance_changes")
