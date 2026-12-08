"""Prediger am Stimmklang erkennen: ein Eintrag je Predigt-Marker.

Die Tabelle legt auch die API beim Start an (create_all) — deshalb nur anlegen, wenn sie
noch fehlt.

Revision ID: 024
Revises: 023
"""
import sqlalchemy as sa
from alembic import op

revision = "024"
down_revision = "023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "sprecher_erkennung" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "sprecher_erkennung",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("session_id", sa.Integer(), nullable=False, index=True),
        sa.Column("marker_id", sa.Integer(), nullable=False, unique=True),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("kandidat", sa.String(), nullable=True),
        sa.Column("aehnlichkeit", sa.Float(), nullable=True),
        sa.Column("zweit", sa.Float(), nullable=True),
        sa.Column("versuche", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("geprueft_bis_s", sa.Float(), nullable=False, server_default="0"),
        sa.Column("fehler", sa.String(), nullable=True),
        sa.Column("am", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("sprecher_erkennung")
