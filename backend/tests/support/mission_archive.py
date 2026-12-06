"""Purpose: persist the local Mission Control timeline and recover interrupted sandbox work.
Behavior: archive signed checkpoints, replay confirmed funds and keep ambiguous reservations held.
Refs: main_implementation plan.md P05/P09 and the funded mission brief. Phase: P09/P13.
"""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from orca.application.mission_settlement import SandboxMissionLedger


class MissionArchive:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.db_path = root / "missions.sqlite"
        self.ledger = SandboxMissionLedger(root / "ledger.sqlite")
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs(
                    id TEXT PRIMARY KEY, scenario TEXT, status TEXT, error TEXT, report TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS one_active ON runs(status) WHERE status='running';
                CREATE TABLE IF NOT EXISTS events(
                    run_id TEXT, sequence INTEGER, body TEXT, PRIMARY KEY(run_id, sequence));
            """)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.db_path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def begin(self, run_id, scenario):
        with self.db() as db:
            db.execute("INSERT INTO runs VALUES(?,?,'running',NULL,NULL)", (run_id, scenario))

    def observe(self, event):
        with self.db() as db:
            db.execute(
                "INSERT INTO events VALUES(?,?,?)",
                (event["run_id"], event["sequence"], json.dumps(event)),
            )

    def checkpoint(self, report):
        with self.db() as db:
            db.execute(
                "UPDATE runs SET report=? WHERE id=?", (json.dumps(report), report["run_id"])
            )

    def list(self, status=None):
        with self.db() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT id AS run_id,scenario,status FROM runs WHERE (? IS NULL OR status=?) ORDER BY rowid DESC LIMIT 100",
                    (status, status),
                )
            ]

    def get(self, run_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise KeyError("Unknown mission")
            events = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT body FROM events WHERE run_id=? ORDER BY sequence", (run_id,)
                )
            ]
        try:
            finance = self.ledger.get(run_id)
        except KeyError:
            finance = None
        report = json.loads(row["report"]) if row["report"] else None
        if report:
            report.update(events=events, finance=finance)
        return dict(
            run_id=run_id,
            status=row["status"],
            error=row["error"],
            scenario=row["scenario"],
            events=events,
            finance=finance,
            report=report,
        )

    def finish(self, run_id, status, error=None, action=None, finance=None):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if action:
                seq = db.execute(
                    "SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE run_id=?", (run_id,)
                ).fetchone()[0]
                ev = dict(
                    run_id=run_id,
                    sequence=seq,
                    time=datetime.now(UTC).isoformat(),
                    actor="Coordinator",
                    action=action,
                )
                if finance:
                    ev.update(category="finance", financial_state=finance["state"], finance=finance)
                db.execute("INSERT INTO events VALUES(?,?,?)", (run_id, seq, json.dumps(ev)))
            db.execute("UPDATE runs SET status=?,error=? WHERE id=?", (status, error, run_id))

    def reconcile(self, run_id, error):
        state = self.get(run_id)
        finance = state["finance"]
        if finance:
            if state["report"] and finance["state"] in {
                "executing",
                "reconciliation_required",
                "challenged",
                "settled",
            }:
                finance = self.ledger.settle(run_id, state["report"])
            elif finance["state"] in {"proposed", "reserved"}:
                finance = self.ledger.cancel(run_id)
            elif finance["state"] == "executing":
                finance = self.ledger.hold(run_id)
        status = finance["state"] if finance else "failed"
        self.finish(
            run_id,
            "complete" if status == "settled" else status,
            error,
            "Reconciled with sandbox ledger" if finance else "Mission stopped",
            finance,
        )
