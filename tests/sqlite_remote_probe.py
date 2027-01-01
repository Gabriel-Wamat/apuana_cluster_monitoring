"""Isolated rollback-journal locking/crash probe; leaves evidence directory."""
import json
import multiprocessing as mp
import os
from pathlib import Path
import sqlite3
import tempfile
import sys


def writer(path, crash=False):
    db = sqlite3.connect(path, timeout=20)
    with db:
        for _ in range(100):
            db.execute('INSERT INTO probe(value) VALUES (1)')
        if crash:
            os._exit(9)
    db.close()


if __name__ == '__main__':
    directory = Path(tempfile.mkdtemp(prefix='apuana-sqlite-probe-', dir=sys.argv[1] if len(sys.argv)>1 else str(Path.home())))
    path = str(directory / 'probe.sqlite3')
    db = sqlite3.connect(path)
    assert db.execute('PRAGMA journal_mode=DELETE').fetchone()[0] == 'delete'
    db.execute('CREATE TABLE probe(value INTEGER)')
    db.commit()
    children = [mp.Process(target=writer, args=(path,)) for _ in range(4)]
    for child in children:
        child.start()
    for child in children:
        child.join(30)
        assert child.exitcode == 0, child.exitcode
    child = mp.Process(target=writer, args=(path, True))
    child.start()
    child.join(30)
    assert child.exitcode == 9
    assert db.execute('SELECT COUNT(*) FROM probe').fetchone()[0] == 400
    assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    print(json.dumps({'ok': True, 'concurrent_writers': 4, 'crash_rollback': True, 'directory': str(directory)}))
