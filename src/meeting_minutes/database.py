"""Short transactions on the local SQLite database."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path


def connect(path: Path, *, timeout: float = 5) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=timeout)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


@contextmanager
def transaction(
    path: Path, *, write: bool = False, timeout: float = 5
) -> Iterator[sqlite3.Connection]:
    with closing(connect(path, timeout=timeout)) as db, db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
