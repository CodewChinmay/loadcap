"""A state.db that sqlite can't read, or not in full, must not keep loadcap from working for good."""
import glob
import os
import sqlite3

import pytest

from loadcap import db as db_mod
from loadcap.db import DB


def rubbish(path):
    with open(path, "wb") as f:
        f.write(b"\x5a" * 40000)


def damaged_in_the_middle(path):
    with open(path, "r+b") as f:
        f.seek(8192)
        f.write(b"\xff" * (os.path.getsize(path) // 2 - 8192))


@pytest.mark.parametrize("damage", [rubbish, damaged_in_the_middle])
def test_it_is_put_aside(tmp_path, caplog, damage):
    path = str(tmp_path / "state.db")
    db = DB(path)
    db.kv_set("a", 1)
    db.conn.close()
    damage(path)
    size = os.path.getsize(path)
    db = DB(path)
    assert db.kv_get("a") is None and db.q("SELECT * FROM jobs") == []
    aside = [p for p in glob.glob(path + ".damaged-*") if not p.endswith(("-wal", "-shm"))]
    assert [os.path.getsize(p) for p in aside] == [size]
    assert path in caplog.text and aside[0] in caplog.text


def test_a_good_one_stays_also_while_another_program_holds_it(tmp_path):
    path = str(tmp_path / "state.db")
    DB(path).kv_set("a", 1)
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    db_mod._put_aside_damaged(path)
    other.execute("ROLLBACK")
    assert DB(path).kv_get("a") == 1 and not glob.glob(path + ".damaged-*")
