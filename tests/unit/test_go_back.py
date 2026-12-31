"""An earlier version works with this version's database (docs/faq.md: How do I go back to an earlier version?)."""
import re

from loadcap import db


def test_migrations_only_add():
    for sql in db.MIGRATIONS:
        assert re.match(r"ALTER TABLE \w+ ADD COLUMN |CREATE INDEX IF NOT EXISTS ", sql), sql


def test_an_earlier_version_can_leave_out_every_column(tmp_path):
    """It inserts rows without the columns that it doesn't know."""
    d = db.DB(str(tmp_path / "state.db"))
    tables = [t["name"] for t in d.q("SELECT name FROM sqlite_master WHERE type='table'")]
    assert "jobs" in tables and "leases" in tables
    for t in tables:
        needed = [c["name"] for c in d.q("PRAGMA table_info(%s)" % t) if c["notnull"] and c["dflt_value"] is None]
        assert needed == [], t
    d.conn.close()
