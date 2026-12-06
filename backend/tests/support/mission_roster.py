"""Purpose: configure the institution processes available to the local funded mission.
Behavior: validate operator-owned provider profiles and persist additions across launches.
Refs: main_implementation plan.md P09/P13 and api design.md §3.10. Phase: P09/P13.
"""

import argparse
import re
import sqlite3
from contextlib import closing
from pathlib import Path

DEFAULTS = (
    ("Coast Lab", "analyst", 10),
    ("Harbor Lab", "analyst", 10),
    ("Shelf Lab", "reviewer", 10),
)


def register(path: Path, name: str, role: str, fee_minor: int) -> None:
    if (
        not re.fullmatch(r"[A-Za-z][A-Za-z0-9 .'-]{1,39}", name)
        or name != name.strip()
        or name.casefold() in {"coordinator", *(p[0].casefold() for p in DEFAULTS)}
        or role not in {"analyst", "reviewer"}
        or type(fee_minor) is not int
        or not 1 <= fee_minor <= 100
    ):
        raise ValueError(
            "Choose a distinct lab name, an analyst or reviewer role, and 1–100 cents."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS providers(name TEXT PRIMARY KEY COLLATE NOCASE, role TEXT, fee INTEGER)"
        )
        record = db.execute("SELECT role,fee FROM providers WHERE name=?", (name,)).fetchone()
        if record == (role, fee_minor):
            return
        if record or db.execute("SELECT count(*) FROM providers").fetchone()[0] >= 5:
            raise ValueError("Name already registered or local process limit reached.")
        db.execute("INSERT INTO providers VALUES(?,?,?)", (name, role, fee_minor))


def load_roster(path: Path | None = None) -> list[dict]:
    rows = list(DEFAULTS)
    if path is not None and path.is_file():
        with closing(sqlite3.connect(path)) as db:
            rows.extend(db.execute("SELECT name,role,fee FROM providers ORDER BY rowid"))
    return [dict(name=n, role=r, fee_minor=f) for n, r, f in sorted(rows, key=lambda row: row[1])]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--role", choices=["analyst", "reviewer"], required=True)
    parser.add_argument("--fee-minor", type=int, required=True)
    args = parser.parse_args()
    register(args.registry, args.name, args.role, args.fee_minor)
    print(f"Registered local demonstration provider {args.name} ({args.role}).")
