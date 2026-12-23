"""Local, per-run notice conversations. No credentials are stored."""
import hashlib
import json
import sqlite3
from pathlib import Path
from contextlib import closing

def history_key(run_id, pid, scope):
    payload=[str(run_id),str(pid),sorted(scope.get("document_ids",[])),scope.get("document_rules",{})]
    return hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

class NoticeHistory:
    def __init__(self, path=None):
        self.path=Path(path) if path else Path.home()/".jippt"/"notice_history.sqlite3"

    def connect(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        db=sqlite3.connect(self.path,timeout=10)
        db.execute("CREATE TABLE IF NOT EXISTS chats (key TEXT PRIMARY KEY, messages TEXT NOT NULL)")
        return db

    def load(self,key):
        with closing(self.connect()) as db:
            row=db.execute("SELECT messages FROM chats WHERE key=?",(key,)).fetchone()
            return json.loads(row[0]) if row else []

    def save(self,key,messages):
        # Keep answer text and citations; omit bulky retrieval payloads.
        slim=[{k:v for k,v in m.items() if k not in ("hits","metadata")} for m in messages]
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO chats VALUES (?,?)",(key,json.dumps(slim,ensure_ascii=False,default=str)))

    def clear(self,key):
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM chats WHERE key=?",(key,))
