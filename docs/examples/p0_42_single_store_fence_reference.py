"""Standalone design reference only; not an Alphora application test or runtime."""
import multiprocessing as mp
import os
import sqlite3
import tempfile
from decimal import Decimal as D
from pathlib import Path


def connect(path):
    db = sqlite3.connect(path, timeout=3, isolation_level=None)
    db.execute("PRAGMA busy_timeout=3000")
    db.execute("PRAGMA synchronous=FULL")
    return db


def setup(path):
    db = connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(
        "CREATE TABLE gate(id INTEGER PRIMARY KEY CHECK(id=1), guard TEXT, loss INTEGER, epoch INTEGER);"
        "INSERT INTO gate VALUES(1,'CLEAR',0,1);"
        "CREATE TABLE admission(id TEXT PRIMARY KEY, side TEXT, epoch INTEGER);"
        "CREATE TABLE local_venue(id TEXT PRIMARY KEY, side TEXT, epoch INTEGER);"
    )
    db.close()


def change(path, guard, ready=None, release=None):
    db = connect(path)
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE gate SET guard=? WHERE id=1", (guard,))
    if ready is not None:
        ready.set()
        assert release.wait(5)
    db.execute("COMMIT")
    db.close()


def admit(path, ident, side, epoch=1, ready=None, release=None, crash=None, out=None):
    # The SELL case assumes separately validated reduce-only eligibility.
    db = connect(path)
    db.execute("BEGIN IMMEDIATE")
    prior = db.execute("SELECT side,epoch FROM admission WHERE id=?", (ident,)).fetchone()
    if prior is not None:
        assert prior == (side, epoch)
        assert db.execute("SELECT side,epoch FROM local_venue WHERE id=?", (ident,)).fetchone() == prior
        db.execute("COMMIT")
        result = "REPLAY"
    else:
        guard, loss, current = db.execute("SELECT guard,loss,epoch FROM gate").fetchone()
        if guard != "CLEAR" or epoch != current or (loss and side == "BUY"):
            db.execute("ROLLBACK")
            result = "REFUSED"
        else:
            db.execute("INSERT INTO admission VALUES(?,?,?)", (ident, side, epoch))
            db.execute("INSERT INTO local_venue VALUES(?,?,?)", (ident, side, epoch))
            if ready is not None:
                ready.set()
                assert release.wait(5)
            if crash == "pre":
                os._exit(91)
            db.execute("COMMIT")
            if crash == "post":
                os._exit(92)
            result = "ADMITTED"
    db.close()
    if out is not None:
        out.put(result)
    return result


def counts(path):
    db = connect(path)
    result = tuple(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                   for table in ("admission", "local_venue"))
    db.close()
    return result


def main():
    ctx = mp.get_context("spawn")
    with tempfile.TemporaryDirectory() as directory:
        def new():
            path = str(Path(directory) / (str(len(list(Path(directory).glob("*.sqlite")))) + ".sqlite"))
            setup(path)
            return path

        for side in ("BUY", "SELL"):
            for guard in ("CHECKING", "FATAL"):
                path = new()
                ready, release, out = ctx.Event(), ctx.Event(), ctx.Queue()
                g = ctx.Process(target=change, args=(path, guard, ready, release))
                g.start()
                assert ready.wait(5)
                a = ctx.Process(target=admit, args=(path, "x", side, 1, None, None, None, out))
                a.start()
                release.set()
                g.join(5)
                a.join(5)
                assert g.exitcode == a.exitcode == 0
                assert out.get(timeout=2) == "REFUSED" and counts(path) == (0, 0)
                print("PASS guard-first", side, guard)

        path = new()
        ready, release, out = ctx.Event(), ctx.Event(), ctx.Queue()
        a = ctx.Process(target=admit, args=(path, "x", "BUY", 1, ready, release, None, out))
        a.start()
        assert ready.wait(5)
        g = ctx.Process(target=change, args=(path, "FATAL"))
        g.start()
        release.set()
        a.join(5)
        g.join(5)
        assert a.exitcode == g.exitcode == 0
        assert out.get(timeout=2) == "ADMITTED" and counts(path) == (1, 1)
        assert admit(path, "y", "BUY") == "REFUSED"
        assert admit(path, "x", "BUY") == "REPLAY" and counts(path) == (1, 1)
        print("PASS admission-first then FATAL; historical replay only")

        for phase, code, expected in (("pre", 91, (0, 0)), ("post", 92, (1, 1))):
            path = new()
            a = ctx.Process(target=admit, args=(path, "x", "BUY", 1, None, None, phase))
            a.start()
            a.join(5)
            assert a.exitcode == code and counts(path) == expected
            change(path, "FATAL")
            assert admit(path, "x", "BUY") == ("REFUSED" if phase == "pre" else "REPLAY")
            assert counts(path) == expected
            print("PASS hard process death", phase, "commit")

        path = new()
        db = connect(path)
        db.execute("UPDATE gate SET loss=1")
        db.close()
        assert admit(path, "buy", "BUY") == "REFUSED"
        assert admit(path, "sell", "SELL") == "ADMITTED"
        assert admit(path, "stale", "SELL", 0) == "REFUSED"
        print("PASS loss-only distinction and stale epoch")

        for opening, above, boundary, below in (
            ("105000", "102900.01", "102900", "102000"),
            ("95000", "93100.01", "93100", "93099.99"),
        ):
            floor = D(opening) * D(".98")
            assert D(above) > floor and D(boundary) == floor and D(below) < floor
            print("PASS exact Decimal threshold", opening, floor)


if __name__ == "__main__":
    main()
