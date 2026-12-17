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
    "pending": {"approve": "ready"},
    "ready": {"dispatch": "in_flight"},
    "in_flight": {"dispatch": "in_flight", "result": "done", "pause": "uncertain"},
}


def digest(previous, kind, data):
    wire = json.dumps([previous, kind, data], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(wire.encode()).hexdigest()


def project(events):
    state = "new"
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
        if name == "result" and (data["title"] != model["title"] or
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
    with sqlite3.connect(path) as db:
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


def execute(args):
    root = args.state
    if args.action in ("record", "replay"):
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
        model = fixture(args.fixture)["model"]
        plan = dict(model=model, key=uuid4().hex, idempotent=not args.unsafe)
        project([("plan", plan)])
        root.mkdir(parents=True, exist_ok=True)
        if remote.exists() or local.exists():
            raise ValueError("state exists: choose a fresh --state directory")
        with sqlite3.connect(remote) as db:
            db.execute("CREATE TABLE tickets(id INTEGER PRIMARY KEY,k TEXT UNIQUE,title TEXT)")
            db.execute("CREATE TABLE calls(ticket INTEGER)")
        with sqlite3.connect(local) as db:
            db.execute("CREATE TABLE events(seq INTEGER PRIMARY KEY,kind TEXT NOT NULL,data TEXT NOT NULL,digest TEXT NOT NULL)")
            db.execute("INSERT INTO events(kind,data,digest) VALUES ('plan',?,?)",
                       (json.dumps(plan), digest("", "plan", plan)))

    if not local.is_file():
        raise ValueError("initialize first")
    mode = "ro" if action in ("status", "replay", "record") else "rw"
    log = sqlite3.connect(local.resolve().as_uri() + "?mode=" + mode, uri=True)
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

    if action == "record":
        if state != "done":
            raise ValueError("cannot export incomplete history")
        return {"model": plan["model"], "response": events[-1][1]}

    if action == "replay":
        recorded = fixture(args.fixture)
        if state != "done" or recorded != {"model": plan["model"], "response": events[-1][1]}:
            raise ValueError("incomplete history or fixture mismatch")
        return {"state": state, "replay": "match", "events": events}

    if not remote.is_file():
        raise ValueError("downstream database missing")
    if action == "approve" and state == "pending":
        record("approve", plan["key"])
        crash(args.crash, "after-approval")
    if action == "run" and state in ("ready", "in_flight"):
        if state == "in_flight" and not plan["idempotent"]:
            record("pause", "Check downstream manually; automatic retry disabled")
        else:
            crash(args.crash, "before-call")
            record("dispatch", plan["key"])
            crash(args.crash, "after-dispatch")
            response = create_ticket(remote, plan)
            crash(args.crash, "after-commit")
            record("result", response)

    with sqlite3.connect(remote.resolve().as_uri() + "?mode=ro", uri=True) as db:
        calls = db.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        tickets = db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    return dict(state=project(events), calls=calls, tickets=tickets, events=events)
