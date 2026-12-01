"""Programme aus der Gemeinde-App für den Chorbildschirm.

`chor_programme` bekommt die Herkunft (pdf/app) und für App-Programme deren Kennung, den
Stand der App, den Gottesdiensttag und das ganze Programm für die Automatik. Neu sind die
Schritte des Dirigenten (`anzeige_zeiger`) und der Ausgang der Rückmeldungen an die App
(`app_rueckmeldungen`).

Die Tabellen legt auch die API beim Start an (create_all) — deshalb nur anlegen, wenn sie
noch fehlen.

Revision ID: 022
Revises: 021
"""
import sqlalchemy as sa
from alembic import op

revision = "022"
down_revision = "021"
branch_labels = None
depends_on = None

SPALTEN = (
    ("herkunft", lambda: sa.Column("herkunft", sa.String(), nullable=False, server_default="pdf")),
    ("app_id", lambda: sa.Column("app_id", sa.Integer(), nullable=True)),
    ("app_geaendert", lambda: sa.Column("app_geaendert", sa.String(), nullable=True)),
    ("datum", lambda: sa.Column("datum", sa.Date(), nullable=True)),
    ("zeit", lambda: sa.Column("zeit", sa.String(), nullable=True)),
    ("ablauf", lambda: sa.Column("ablauf", sa.String(), nullable=True)),
)


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    vorhanden = insp.get_table_names()
    if "chor_programme" in vorhanden:
        da = {c["name"] for c in insp.get_columns("chor_programme")}
        fehlend = [neu for name, neu in SPALTEN if name not in da]
        if fehlend:
            with op.batch_alter_table("chor_programme") as t:
                for neu in fehlend:
                    t.add_column(neu())
        if "ix_chor_programme_app_id" not in {i["name"] for i in insp.get_indexes("chor_programme")}:
            op.create_index("ix_chor_programme_app_id", "chor_programme", ["app_id"])
    if "anzeige_zeiger" not in vorhanden:
        op.create_table(
            "anzeige_zeiger",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("programm_id", sa.Integer(), nullable=False),
            sa.Column("index", sa.Integer(), nullable=False),
            sa.Column("app_programm_id", sa.Integer(), nullable=True),
            sa.Column("punkt_id", sa.Integer(), nullable=True),
            sa.Column("am", sa.DateTime(), nullable=False, index=True),
        )
    if "app_rueckmeldungen" not in vorhanden:
        op.create_table(
            "app_rueckmeldungen",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("session_id", sa.Integer(), nullable=False),
            sa.Column("app_programm_id", sa.Integer(), nullable=False),
            sa.Column("nutzlast", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False, server_default="offen"),
            sa.Column("versuche", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("fehler", sa.String(), nullable=True),
            sa.Column("gesendet_am", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("session_id", "app_programm_id"),
        )


def downgrade() -> None:
    op.drop_table("app_rueckmeldungen")
    op.drop_table("anzeige_zeiger")
    op.drop_index("ix_chor_programme_app_id", "chor_programme")
    with op.batch_alter_table("chor_programme") as t:
        for name, _ in reversed(SPALTEN):
            t.drop_column(name)
