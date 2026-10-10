from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path

from .domain import Model, Task, now

# Legacy payloads lack a relationship kind. Chat requests also identify replies
# without an idempotency key; do not turn those replies into outline children.
TASK_RELATION_SQL = """COALESCE(json_extract(t.payload,'$.parent_relation'), CASE
 WHEN json_extract(t.payload,'$.parent_task') IS NULL THEN NULL
 WHEN json_extract(t.payload,'$.recurring_origin') IS NOT NULL THEN 'recurrence'
 WHEN COALESCE(t.idempotency_key,'') LIKE 'explicit-retry:%' THEN 'retry'
 WHEN COALESCE(t.idempotency_key,'') LIKE 'chat:%'
   OR EXISTS(SELECT 1 FROM task_messages m WHERE m.reply_task_id=t.id AND m.task_id!=t.id) THEN 'chat'
 WHEN json_extract(t.payload,'$.proposal_action') IS NOT NULL THEN 'review'
 ELSE 'subtask' END)"""


SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO schema_version VALUES(1);
CREATE TABLE IF NOT EXISTS tasks(
 id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL,
 type TEXT NOT NULL, priority INTEGER NOT NULL, created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 blocked_reason TEXT, next_run_at TEXT, idempotency_key TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS task_queue ON tasks(status,type,priority);
CREATE TABLE IF NOT EXISTS dependencies(
 task_id TEXT REFERENCES tasks(id), depends_on TEXT REFERENCES tasks(id),
 PRIMARY KEY(task_id,depends_on));
CREATE TABLE IF NOT EXISTS task_runs(
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
 status TEXT NOT NULL, model TEXT, provider TEXT, started_at TEXT NOT NULL,
 finished_at TEXT, lease_until TEXT, decision TEXT NOT NULL,
 reserved_cost REAL NOT NULL DEFAULT 0, charged_cost REAL,
 reserved_tokens INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER,
 output_tokens INTEGER, latency REAL, quality_score REAL, result TEXT, error TEXT,
 background INTEGER NOT NULL, remote_started INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS runs_task ON task_runs(task_id,started_at);
CREATE INDEX IF NOT EXISTS runs_model_rate ON task_runs(model,started_at);
CREATE INDEX IF NOT EXISTS runs_provider_rate ON task_runs(provider,started_at);
CREATE TABLE IF NOT EXISTS usage(
 run_id TEXT PRIMARY KEY REFERENCES task_runs(id), task_type TEXT, model TEXT,
 provider TEXT,input_tokens INTEGER,output_tokens INTEGER,cost REAL,latency REAL,
 success INTEGER,quality_score REAL,created_at TEXT,usage_known INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS usage_routing ON usage(model,task_type);
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS models(id TEXT PRIMARY KEY,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS providers(id TEXT PRIMARY KEY,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS discoveries(
 id TEXT PRIMARY KEY,provider TEXT,resource TEXT,conditions TEXT,limits TEXT,
 estimated_value REAL,source TEXT,discovered_at TEXT,verified_at TEXT);
CREATE TABLE IF NOT EXISTS system_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT,created_at TEXT,kind TEXT,task_id TEXT,metadata TEXT);
CREATE TABLE IF NOT EXISTS memory(
 id TEXT PRIMARY KEY,scope TEXT NOT NULL,scope_id TEXT,content TEXT,
 tags TEXT,share_with_llm INTEGER NOT NULL DEFAULT 0,created_at TEXT);
CREATE TABLE IF NOT EXISTS attachments(
 id TEXT PRIMARY KEY,task_id TEXT REFERENCES tasks(id),name TEXT,uri TEXT,created_at TEXT);
CREATE TABLE IF NOT EXISTS approvals(
 id TEXT PRIMARY KEY,task_id TEXT REFERENCES tasks(id),action TEXT,status TEXT,
 created_at TEXT,decided_at TEXT);
CREATE TABLE IF NOT EXISTS project_permissions(
 approval_id TEXT PRIMARY KEY REFERENCES approvals(id),fingerprint TEXT NOT NULL,
 expires_at REAL,run_id TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_messages(
 id TEXT PRIMARY KEY,task_id TEXT NOT NULL REFERENCES tasks(id),role TEXT NOT NULL,
 content TEXT NOT NULL,created_at TEXT NOT NULL,reply_task_id TEXT REFERENCES tasks(id),
 client_key TEXT UNIQUE,run_id TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS messages_task ON task_messages(task_id,created_at);
CREATE TABLE IF NOT EXISTS assistant_messages(
 id TEXT PRIMARY KEY,scope TEXT NOT NULL,role TEXT NOT NULL,content TEXT NOT NULL,
 status TEXT NOT NULL,created_at TEXT NOT NULL,reply_to TEXT,
 source TEXT NOT NULL DEFAULT 'web',provider TEXT,owner_id INTEGER,
 client_key TEXT UNIQUE,telegram_sent INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS assistant_messages_scope ON assistant_messages(scope,created_at);
CREATE INDEX IF NOT EXISTS assistant_messages_queue ON assistant_messages(status,created_at);
CREATE TABLE IF NOT EXISTS assistant_usage(
 message_id TEXT PRIMARY KEY REFERENCES assistant_messages(id),provider TEXT NOT NULL,
 model TEXT NOT NULL,input_tokens INTEGER NOT NULL,output_tokens INTEGER NOT NULL,
 cost REAL NOT NULL,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS integration_secrets(id TEXT PRIMARY KEY,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS run_stages(
 id INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT REFERENCES task_runs(id),
 name TEXT,status TEXT,created_at TEXT,metadata TEXT);
CREATE TABLE IF NOT EXISTS artifacts(
 id TEXT PRIMARY KEY,task_id TEXT REFERENCES tasks(id),run_id TEXT REFERENCES task_runs(id),
 kind TEXT,path TEXT,metadata TEXT,created_at TEXT);
CREATE TABLE IF NOT EXISTS github_push_requests(
 id TEXT PRIMARY KEY,task_id TEXT NOT NULL,project_id TEXT NOT NULL,
 source_head TEXT NOT NULL,patch_hash TEXT NOT NULL,branch TEXT NOT NULL,
 status TEXT NOT NULL,created_at TEXT NOT NULL,expires_at TEXT NOT NULL,
 pushed_commit TEXT);
CREATE TABLE IF NOT EXISTS workflow_checkpoints(task_id TEXT PRIMARY KEY,payload TEXT,updated_at TEXT);
CREATE TABLE IF NOT EXISTS code_deliveries(
 id TEXT PRIMARY KEY,task_id TEXT NOT NULL,project_id TEXT NOT NULL,
 run_id TEXT NOT NULL,payload TEXT NOT NULL,updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS host_deploy_jobs(
 id TEXT PRIMARY KEY,target TEXT NOT NULL,action TEXT NOT NULL,payload TEXT NOT NULL,
 status TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,error TEXT);
CREATE TABLE IF NOT EXISTS notifications(
 id TEXT PRIMARY KEY,task_id TEXT REFERENCES tasks(id),owner_id INTEGER,kind TEXT,
 payload TEXT,status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
 created_at TEXT,sent_at TEXT);
CREATE TABLE IF NOT EXISTS resource_observations(provider TEXT PRIMARY KEY,payload TEXT,observed_at TEXT);
CREATE TABLE IF NOT EXISTS run_evaluations(
 run_id TEXT REFERENCES task_runs(id),source TEXT,score REAL,metadata TEXT,created_at TEXT,
 PRIMARY KEY(run_id,source));
CREATE TABLE IF NOT EXISTS file_index(
 project_id TEXT,path TEXT,size INTEGER,mtime REAL,category TEXT,indexed_at TEXT,
 PRIMARY KEY(project_id,path));
"""


class Repository:
    """SQLite persistence boundary. Short synchronous transactions; no network inside."""

    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, timeout=10, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("casefold", 1, lambda value: (value or "").casefold(), deterministic=True)
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=10000")
        if self.one("SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"):
            version = self.one("SELECT MAX(version) v FROM schema_version")["v"]
            if version != 1:
                self.conn.close()
                raise RuntimeError("Unsupported schema version")
        self.conn.executescript(SCHEMA)

    @contextmanager
    def transaction(self):
        with self.lock:
            from uuid import uuid4
            nested=self.conn.in_transaction
            savepoint='nested_'+uuid4().hex
            self.conn.execute('SAVEPOINT '+savepoint if nested else 'BEGIN IMMEDIATE')
            try:
                yield self.conn
                self.conn.execute('RELEASE SAVEPOINT '+savepoint if nested else 'COMMIT')
            except BaseException:
                if nested:
                    self.conn.execute('ROLLBACK TO SAVEPOINT '+savepoint)
                    self.conn.execute('RELEASE SAVEPOINT '+savepoint)
                else:self.conn.execute('ROLLBACK')
                raise

    def all(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args=()) -> dict | None:
        rows = self.all(sql, args)
        return rows[0] if rows else None

    def execute(self, sql: str, args=()):
        with self.lock:
            return self.conn.execute(sql, args)

    def get_setting(self, key: str, default=None):
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value):
        self.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def event(self, kind: str, task_id: str | None = None, **metadata):
        self.execute("INSERT INTO system_events(created_at,kind,task_id,metadata) VALUES(?,?,?,?)", (now(), kind, task_id, json.dumps(metadata)))

    def decode_task(self, row: dict) -> Task:
        data = json.loads(row["payload"])
        for k in ("id", "status", "created_at", "updated_at", "attempts", "blocked_reason", "next_run_at"):
            data[k] = row[k]
        if 'parent_relation' in row:
            data['parent_relation']=row['parent_relation']
        elif data.get('parent_task') and not data.get('parent_relation'):
            relation=self.one(f'SELECT {TASK_RELATION_SQL} parent_relation FROM tasks t WHERE t.id=?',(data['id'],))
            if relation:data['parent_relation']=relation['parent_relation']
        return Task.model_validate(data)

    def child_tasks(self, task_id: str) -> list[Task]:
        rows=self.all(f"SELECT t.*, {TASK_RELATION_SQL} parent_relation FROM tasks t WHERE json_extract(t.payload,'$.parent_task')=? ORDER BY t.priority DESC,t.created_at,t.id",(task_id,))
        return [self.decode_task(row) for row in rows]

    def task(self, task_id: str) -> Task | None:
        row = self.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        return self.decode_task(row) if row else None

    def tasks(self, status: str | None = None, limit: int = 200) -> list[Task]:
        rows = self.all("SELECT * FROM tasks " + ("WHERE status=? " if status else "") + "ORDER BY created_at DESC LIMIT ?", (status, limit) if status else (limit,))
        return [self.decode_task(r) for r in rows]

    def models(self) -> list[Model]:
        return [Model.model_validate_json(r["payload"]) for r in self.all("SELECT payload FROM models ORDER BY id")]

    def task_page(self, *, status: str, kind: str, project: str | None, search: str, sort: str, due: str, day_start: datetime, day_end: datetime, limit: int, offset: int, hierarchical: bool = False) -> dict:
        clauses, args = [], []
        if status == "active":
            clauses.append("status NOT IN ('done','cancelled','failed')")
        elif status != "all":
            clauses.append("status=?")
            args.append(status)
        if kind != "all":
            clauses.append("type='user'" if kind == "user" else "type!='user'")
        if project:
            clauses.append("json_extract(payload,'$.project')=?")
            args.append(project)
        if search:
            clauses.append("(casefold(json_extract(payload,'$.title')) LIKE ? ESCAPE '\\' OR casefold(json_extract(payload,'$.description')) LIKE ? ESCAPE '\\')")
            escaped = search.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            args.extend(["%" + escaped + "%"] * 2)
        deadline = "julianday(json_extract(payload,'$.deadline'))"
        if due == "overdue":
            clauses.extend(["status NOT IN ('done','cancelled','failed')", f"{deadline}<julianday(?)"])
            args.append(datetime.now(timezone.utc).isoformat())
        elif due == "today":
            clauses.extend(["status NOT IN ('done','cancelled','failed')", f"{deadline}>=julianday(?)", f"{deadline}<julianday(?)"])
            args.extend([day_start.isoformat(), day_end.isoformat()])
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        order = {"priority": f"priority DESC,{deadline} IS NULL,{deadline},created_at,id",
                 "deadline": f"{deadline} IS NULL,{deadline},priority DESC,created_at,id",
                 "created": "created_at DESC,id", "updated": "updated_at DESC,id"}[sort]
        depths={}
        if hierarchical:
            # Page whole root families; children cannot land on another page.
            # If a filter/project excludes a parent, its child becomes a visible root.
            families=f"""WITH RECURSIVE matched AS (
                SELECT t.*, {TASK_RELATION_SQL} parent_relation FROM tasks t{where}),
              roots AS (SELECT * FROM matched t WHERE COALESCE(parent_relation,'')!='subtask'
                OR NOT EXISTS(SELECT 1 FROM matched p WHERE p.id=json_extract(t.payload,'$.parent_task')))"""
            total=self.one(families+" SELECT COUNT(*) n FROM roots",args)['n']
            rows=self.all(families+f""", page AS (SELECT * FROM roots ORDER BY {order} LIMIT ? OFFSET ?),
              outline(id,depth,lineage) AS (
                SELECT id,0,','||id||',' FROM page
                UNION ALL SELECT c.id,o.depth+1,o.lineage||c.id||',' FROM matched c JOIN outline o
                  ON json_extract(c.payload,'$.parent_task')=o.id
                  WHERE c.parent_relation='subtask' AND instr(o.lineage,','||c.id||',')=0)
              SELECT m.*,(SELECT depth FROM outline o WHERE o.id=m.id) outline_depth
                FROM matched m WHERE id IN(SELECT id FROM outline) ORDER BY {order}""",(*args,limit,offset))
            children={}
            for row in rows:
                if row['outline_depth']:
                    children.setdefault(json.loads(row['payload'])['parent_task'],[]).append(row)
            stack=list(reversed([row for row in rows if row['outline_depth']==0]))
            rows=[]
            while stack:
                row=stack.pop();rows.append(row);depths[row['id']]=row['outline_depth']
                stack.extend(reversed(children.get(row['id'],[])))
        else:
            total = self.one("SELECT COUNT(*) n FROM tasks" + where, args)["n"]
            rows = self.all("SELECT * FROM tasks" + where + " ORDER BY " + order + " LIMIT ? OFFSET ?", (*args, limit, offset))
        summary = self.one(f"SELECT COALESCE(SUM(type='user' AND status NOT IN ('done','cancelled','failed')),0) active,COALESCE(SUM(type='user' AND status='done'),0) done,COALESCE(SUM(type!='user' AND status NOT IN ('done','cancelled','failed')),0) background,COALESCE(SUM(type='user' AND status NOT IN ('done','cancelled','failed') AND {deadline}<julianday(?)),0) overdue,COALESCE(SUM(type='user' AND status NOT IN ('done','cancelled','failed') AND {deadline}>=julianday(?) AND {deadline}<julianday(?)),0) today FROM tasks", (datetime.now(timezone.utc).isoformat(), day_start.isoformat(), day_end.isoformat()))
        return {"items": [self.decode_task(row) for row in rows], "total": total, "offset": offset, "limit": limit,
                "next_offset": offset + limit if offset + limit < total else None, "summary": summary,
                "depths": depths, "root_count": sum(depth==0 for depth in depths.values()) if hierarchical else len(rows)}

    def close(self):
        self.conn.close()
