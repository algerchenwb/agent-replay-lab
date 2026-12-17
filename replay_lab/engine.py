"""Single-worker, single-action event stream. No cross-database transactions."""
import hashlib
import json
from contextlib import closing
import os
import sqlite3
from pathlib import Path
from uuid import uuid4

SAMPLE = Path(__file__).with_name("sample.json")
EDGES = {
    "new": {"plan": "pending"},
    "pending": {"approve": "ready", "reject": "rejected"},
    "ready": {"dispatch": "in_flight"},
    "in_flight": {"dispatch": "in_flight", "result": "done", "pause": "uncertain", "timeout": "in_flight"},
    "uncertain": {"confirm": "done", "abandon": "abandoned"},
}


def digest(previous, kind, data):
    wire = json.dumps([previous, kind, data], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(wire.encode()).hexdigest()


def project(events):
    state = "new"
    attempts = 0
    for name, data in events:
        if name not in EDGES.get(state, {}):
            raise ValueError(f"illegal transition: {state} -> {name}")
        if name == "plan":
            plan = data
            model = plan["model"]
            if not isinstance(plan.get("key"), str) or not isinstance(plan.get("idempotent"), bool):
                raise ValueError("invalid action metadata")
            if model.get("tool") != "ticket.create" or not isinstance(model.get("title"), str):
                raise ValueError("unsupported model output")
        if name in ("approve", "dispatch") and data != plan["key"]:
            raise ValueError("action key changed")
        if state == "in_flight" and name == "dispatch" and not plan["idempotent"]:
            raise ValueError("unsafe retry")
        if name == "dispatch":
            attempts += 1
            if attempts > plan.get("max_attempts", attempts):
                raise ValueError("attempt budget exceeded")
        if name in ("reject", "abandon") and not (isinstance(data, str) and data.strip()):
            raise ValueError("a reason is required")
        if name == "confirm" and not data["reason"].strip():
            raise ValueError("a reconciliation reason is required")
        if name in ("result", "confirm") and (data["title"] != model["title"] or
                                 type(data["ticket_id"]) is not int or data["ticket_id"] < 1):
            raise ValueError("tool returned a different ticket")
        state = EDGES[state][name]
    return state


def crash(actual, point):
    if actual == point:
        os._exit(86)  # intentionally skip Python cleanup


def create_ticket(path, plan):
    # Simulated remote service: commit deduplication, write and audit together.
    key = plan["key"] if plan["idempotent"] else None
    title = plan["model"]["title"]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO tickets(k,title) VALUES (?,?) ON CONFLICT(k) DO NOTHING",
                   (key, title))
        if key is None:
            row = db.execute("SELECT id,title FROM tickets WHERE id=last_insert_rowid()").fetchone()
        else:
            row = db.execute("SELECT id,title FROM tickets WHERE k=?", (key,)).fetchone()
        if row[1] != title:
            raise ValueError("idempotency key reused for another payload")
        db.execute("INSERT INTO calls VALUES (?)", (row[0],))
    return {"ticket_id": row[0], "title": row[1]}


def fixture(path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_snapshot(path):
    value = fixture(path)
    if not isinstance(value, dict) or type(value.get("schema_version", 1)) is not int or value.get("schema_version", 1) != 1:
        raise ValueError("unsupported snapshot schema version")
    return {k: v for k, v in value.items() if k != "schema_version"}


def verify_trace(path):
    value = fixture(path)
    if value.get("schema_version") != 1 or not value["events"]:
        raise ValueError("missing events or unsupported trace version")
    previous = ""
    for kind, data in value["events"]:
        previous = digest(previous, kind, data)
    state = project(value["events"])
    if (previous, state) != (value["head"], value["state"]):
        raise ValueError("trace integrity mismatch")
    return {"state": state, "events_verified": len(value["events"]), "head": previous}


def execute(args):
    root = args.state
    if args.action in ("record", "replay", "trace", "preview"):
        return execute_locked(args)
    if args.action == "init":
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise ValueError("initialize first")
    # Separate mutex DB: hold the lock while the event DB commits independently.
    # An OS process exit releases SQLite's lock without erasing committed events.
    with closing(sqlite3.connect(root / "worker.db", timeout=10)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        return execute_locked(args)


def execute_locked(args):
    root = args.state
    local, remote = root / "events.db", root / "tickets.db"
    action = args.action
    if action == "init":
        model = load_snapshot(args.fixture)["model"]
        if args.max_attempts is not None and args.max_attempts < 1:
            raise ValueError("--max-attempts must be positive")
        plan = dict(model=model, key=uuid4().hex, idempotent=not args.unsafe)
        if args.max_attempts is not None:
            plan["max_attempts"] = args.max_attempts
        project([("plan", plan)])
        root.mkdir(parents=True, exist_ok=True)
        if remote.exists() or local.exists():
            raise ValueError("state exists: choose a fresh --state directory")
        with closing(sqlite3.connect(remote)) as db, db:
            db.execute("CREATE TABLE tickets(id INTEGER PRIMARY KEY,k TEXT UNIQUE,title TEXT)")
            db.execute("CREATE TABLE calls(ticket INTEGER)")
        with closing(sqlite3.connect(local)) as db, db:
            db.execute("CREATE TABLE events(seq INTEGER PRIMARY KEY,kind TEXT NOT NULL,data TEXT NOT NULL,digest TEXT NOT NULL)")
            db.execute("INSERT INTO events(kind,data,digest) VALUES ('plan',?,?)",
                       (json.dumps(plan), digest("", "plan", plan)))

    if not local.is_file():
        raise ValueError("initialize first")
    mode = "ro" if action in ("status", "replay", "record", "trace", "preview") else "rw"
    with closing(sqlite3.connect(local.resolve().as_uri() + "?mode=" + mode, uri=True)) as log:
        events = []
        previous = ""
        for seq, kind, data, fingerprint in log.execute("SELECT seq,kind,data,digest FROM events ORDER BY seq"):
            value = json.loads(data)
            if seq != len(events) + 1 or fingerprint != digest(previous, kind, value):
                raise ValueError("event log failed integrity check")
            previous = fingerprint
            events.append((kind, value))
        state = project(events)
        if state == "new":
            raise ValueError("plan missing")
        plan = events[0][1]

        def record(kind, value):
            nonlocal previous
            events.append((kind, value))
            project(events)
            previous = digest(previous, kind, value)
            with log:
                log.execute("INSERT INTO events(kind,data,digest) VALUES (?,?,?)",
                            (kind, json.dumps(value), previous))

        if action == "trace":
            return dict(schema_version=1, state=state, events=events, head=previous)
        if action == "preview":
            budget = plan.get("max_attempts", float("inf"))
            would_call = state == "ready" or (state == "in_flight" and plan["idempotent"]
                                              and sum(k == "dispatch" for k, _ in events) < budget)
            return dict(state=state, would_call=would_call, model=plan["model"])

        def outcome():
            value = events[-1][1]
            return {k: value[k] for k in ("ticket_id", "title")}

        if action == "record":
            if state != "done":
                raise ValueError("cannot export incomplete history")
            return {"model": plan["model"], "response": outcome()}

        if action == "replay":
            recorded = load_snapshot(args.fixture)
            if state != "done" or recorded != {"model": plan["model"], "response": outcome()}:
                raise ValueError("incomplete history or fixture mismatch")
            return {"state": state, "replay": "match", "events": events}

        if not remote.is_file():
            raise ValueError("downstream database missing")
        if action == "approve" and state == "pending":
            record("approve", plan["key"])
            crash(args.crash, "after-approval")
        if action == "reject":
            record("reject", args.reason)
        if action == "resolve":
            if state != "uncertain":
                raise ValueError("only uncertain runs can be resolved")
            if not args.reason.strip():
                raise ValueError("resolution requires a reason")
            if args.ticket_id is None:
                record("abandon", args.reason)
            else:
                with closing(sqlite3.connect(remote.resolve().as_uri() + "?mode=ro", uri=True)) as db, db:
                    row = db.execute("SELECT title FROM tickets WHERE id=?", (args.ticket_id,)).fetchone()
                if row is None or row[0] != plan["model"]["title"]:
                    raise ValueError("ticket not found or title mismatch")
                record("confirm", dict(ticket_id=args.ticket_id, title=row[0], reason=args.reason))
        if action == "run" and state in ("ready", "in_flight"):
            if state == "in_flight" and not plan["idempotent"]:
                record("pause", "Check downstream manually; automatic retry disabled")
            elif sum(k == "dispatch" for k, _ in events) >= plan.get("max_attempts", float("inf")):
                record("pause", "Attempt budget exhausted; reconcile manually")
            else:
                crash(args.crash, "before-call")
                record("dispatch", plan["key"])
                crash(args.crash, "after-dispatch")
                if args.timeout == "before-tool":
                    record("timeout", args.timeout)
                    return dict(state="in_flight", timed_out=True)
                response = create_ticket(remote, plan)
                crash(args.crash, "after-commit")
                if args.timeout == "after-tool":
                    record("timeout", args.timeout)
                    return dict(state="in_flight", timed_out=True)
                record("result", response)

        with closing(sqlite3.connect(remote.resolve().as_uri() + "?mode=ro", uri=True)) as db, db:
            calls = db.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
            tickets = db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        return dict(state=project(events), calls=calls, tickets=tickets, events=events)
