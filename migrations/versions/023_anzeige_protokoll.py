"""Tontechnik-Liedanzeige: was am Chorbildschirm stand, und die vollen App-Programme.

`anzeige_protokoll` hält mit Uhrzeit fest, was am Chorbildschirm zu sehen war — daraus
bekommen die Tracks ihre Namen. `chor_programme.roh` ist das App-Programm, wie die App es
geschickt hat, mit allen Angaben je Punkt.

Die Tabellen legt auch die API beim Start an (create_all) — deshalb nur anlegen, wenn sie
noch fehlen.

Revision ID: 023
Revises: 022
"""
import sqlalchemy as sa
from alembic import op

revision = "023"
down_revision = "022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    vorhanden = insp.get_table_names()
    if "chor_programme" in vorhanden and "roh" not in {c["name"] for c in insp.get_columns("chor_programme")}:
        with op.batch_alter_table("chor_programme") as t:
            t.add_column(sa.Column("roh", sa.String(), nullable=True))
    if "anzeige_protokoll" not in vorhanden:
        op.create_table(
            "anzeige_protokoll",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("am", sa.DateTime(), nullable=False, index=True),
            sa.Column("ansicht", sa.String(), nullable=False),
            sa.Column("modus", sa.String(), nullable=True),
            sa.Column("text", sa.String(), nullable=False, server_default=""),
            sa.Column("programm_id", sa.Integer(), nullable=True),
            sa.Column("punkt_index", sa.Integer(), nullable=True),
        )


def downgrade() -> None:
    op.drop_table("anzeige_protokoll")
    with op.batch_alter_table("chor_programme") as t:
        t.drop_column("roh")
