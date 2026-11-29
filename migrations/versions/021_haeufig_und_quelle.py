"""Häufige Beitragsarten und die Herkunft jedes Markers.

`marker_types.haeufig`: welche Beitragsarten beim Track-Start als große Kacheln stehen —
immer an derselben Stelle, damit der Griff sitzt. Gezählt über echte Gottesdienste:
Predigt, Chorlied, Orchester, Gruppenlied. Alles andere steht klein darunter.

`markers.quelle`: wer den Marker gesetzt hat.

    hand         der Tontechniker (auch ein bestätigter Vorschlag)
    automatik    der Automodus oder „Neu erkennen"
    luecke_auto  nach dem Stopp ergänzt, wo von Hand nichts markiert war — wird nie
                 exportiert, bis ein Mensch den Typ bestätigt

Fürs Nachtrainieren muss sich das später abfragen lassen; auto_markers sagt nur, was die
Automatik gesetzt hat, nicht, was sie nachgetragen hat. Bestehende Marker: was in
auto_markers steht, ist `automatik`, alles andere `hand`.

Revision ID: 021
Revises: 020
"""
import sqlalchemy as sa
from alembic import op

revision = "021"
down_revision = "020"
branch_labels = None
depends_on = None

HAEUFIG = ("Predigt", "Chorlied", "Orchester", "Gruppenlied")


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if "haeufig" not in {c["name"] for c in insp.get_columns("marker_types")}:
        with op.batch_alter_table("marker_types") as t:
            t.add_column(sa.Column("haeufig", sa.Boolean(), nullable=False, server_default=sa.false()))
        typen = sa.table("marker_types", sa.column("name", sa.String), sa.column("haeufig", sa.Boolean))
        op.execute(typen.update().where(typen.c.name.in_(HAEUFIG)).values(haeufig=True))

    if "quelle" not in {c["name"] for c in insp.get_columns("markers")}:
        with op.batch_alter_table("markers") as t:
            t.add_column(sa.Column("quelle", sa.String(), nullable=False, server_default="hand"))
        if "auto_markers" in insp.get_table_names():
            op.execute("UPDATE markers SET quelle = 'automatik' "
                       "WHERE id IN (SELECT marker_id FROM auto_markers)")


def downgrade() -> None:
    with op.batch_alter_table("markers") as t:
        t.drop_column("quelle")
    with op.batch_alter_table("marker_types") as t:
        t.drop_column("haeufig")
