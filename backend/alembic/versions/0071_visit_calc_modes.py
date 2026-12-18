"""Режимы расчёта визита; visits.calc_mode_code; бэкап SELF без пересчёта сумм.

Revision ID: 0071_visit_calc_modes
Revises: 0070_visit_draft_photos
Create Date: 2026-12-18
"""

from __future__ import annotations

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "0071_visit_calc_modes"
down_revision = "0070_visit_draft_photos"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "visit_calc_modes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("salon_pct", sa.Float(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("allow_zero_amount", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.UniqueConstraint("code", name="uq_visit_calc_modes_code"),
    )
    op.create_table(
        "visit_calc_mode_audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "visit_calc_mode_id",
            sa.Integer(),
            sa.ForeignKey("visit_calc_modes.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
        sa.Column("changed_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("field_name", sa.String(length=120), nullable=False),
        sa.Column("old_value", sa.Text(), nullable=True),
        sa.Column("new_value", sa.Text(), nullable=True),
    )

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    op.execute(
        sa.text(
            """
            INSERT INTO visit_calc_modes
                (code, name, salon_pct, description, allow_zero_amount, position, created_at)
            SELECT :code, :name, :salon_pct, :description, :allow_zero, :position, :created_at
            WHERE NOT EXISTS (
                SELECT 1 FROM visit_calc_modes WHERE code = :code
            )
            """
        ).bindparams(
            code="SELF",
            name="Свой",
            salon_pct=0.0,
            description="Плетём друг друга без % салону",
            allow_zero=True,
            position=0,
            created_at=now,
        )
    )

    op.add_column("visits", sa.Column("calc_mode_code", sa.String(length=32), nullable=True))
    op.execute(
        sa.text(
            """
            UPDATE visits
            SET calc_mode_code = 'SELF'
            WHERE client_type = 'SELF'
              AND (calc_mode_code IS NULL OR calc_mode_code = '')
            """
        )
    )


def downgrade() -> None:
    op.drop_column("visits", "calc_mode_code")
    op.drop_table("visit_calc_mode_audit_logs")
    op.drop_table("visit_calc_modes")
