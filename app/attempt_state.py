"""Durable assessment checkpoints; callers own the transaction."""
import json
from dataclasses import asdict
from datetime import datetime, timezone
from app.models import Question
from app.engine import QuizEngine

def now():
    return datetime.now(timezone.utc).isoformat()

def encode(session):
    engine = session["engine"]
    data = {k: session.get(k) for k in ("quiz_id","quiz_mode","selection_mode","domain_counts","selection_warnings")}
    data.update(questions=[asdict(q) for q in engine.questions], answers=engine.answers, marked=sorted(engine.marked))
    return json.dumps(data)

def load(conn, username):
    row = conn.execute("SELECT * FROM active_attempts WHERE username=?", (username,)).fetchone()
    if row is None:
        return None
    data = json.loads(row["payload"])
    engine = QuizEngine([Question(**q) for q in data.pop("questions")])
    engine.answers = data.pop("answers")
    engine.marked = set(data.pop("marked"))
    data.update(engine=engine, attempt_key=row["attempt_key"], started_at=row["started_at"], position=row["position"], saved=False)
    return data

def create(conn, username, key, session):
    stamp = now()
    conn.execute("INSERT INTO active_attempts VALUES (?,?,?,?,?,?)", (username,key,stamp,stamp,0,encode(session)))

def checkpoint(conn, username, key, position, session):
    return conn.execute("UPDATE active_attempts SET position=?,payload=?,updated_at=? WHERE username=? AND attempt_key=? AND position=?", (position+1,encode(session),now(),username,key,position)).rowcount == 1
