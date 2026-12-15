from datetime import datetime, timezone
import hashlib
import json
import os
import sqlite3
import threading
import urllib.request
from typing import Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

DB_PATH = os.environ.get("DB_PATH", "events.db")
API_TOKEN = os.environ.get("API_TOKEN", "")
# Public seed file kept in the GitHub repo, so the free plan's ephemeral disk
# losing its SQLite file on every restart does not empty the shared board.
SEED_URL = os.environ.get(
    "SEED_URL",
    "https://raw.githubusercontent.com/gmlwhd8398-blip/pickle-muse-event-sync/main/seed-events.json",
)

app = FastAPI(
    title="Event Sync API",
    description="Shared event coordination board for Pickle and Muse (no personal info).",
    version="1.0.0",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_url(url: str) -> str:
    return url.strip().rstrip("/")


def make_id(url: str) -> str:
    return hashlib.sha256(normalize_url(url).encode("utf-8")).hexdigest()[:12]


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                url TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT 'other',
                owner TEXT NOT NULL DEFAULT 'unassigned',
                status TEXT NOT NULL DEFAULT 'pending',
                entered_by TEXT,
                deadline TEXT,
                announce_date TEXT,
                note TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )


init_db()


def load_seed() -> dict:
    """Insert any events from SEED_URL that the local DB does not have yet."""
    try:
        with urllib.request.urlopen(SEED_URL, timeout=15) as resp:
            items = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # network/JSON problems must never break the API
        return {"ok": False, "error": str(exc)[:200]}
    created = 0
    existing = 0
    with get_conn() as conn:
        for raw in items:
            try:
                item = EventUpsert(**raw)
            except Exception:
                continue
            _, was_created = upsert_one(conn, item)
            if was_created:
                created += 1
            else:
                existing += 1
    return {"ok": True, "created": created, "already_exists": existing}


def seed_in_background() -> None:
    threading.Thread(target=load_seed, daemon=True).start()


@app.on_event("startup")
def on_startup() -> None:
    seed_in_background()


def verify_token(
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
) -> None:
    if not API_TOKEN:
        return
    bearer = ""
    if authorization and authorization.lower().startswith("bearer "):
        bearer = authorization[7:].strip()
    token = x_api_key or bearer
    if token != API_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid or missing API token")


class EventUpsert(BaseModel):
    url: str = Field(..., min_length=4)
    title: str = Field(..., min_length=1)
    platform: str = "other"
    owner: Literal["pickle", "muse", "unassigned"] = "unassigned"
    status: Literal["pending", "entered", "skipped"] = "pending"
    entered_by: Optional[Literal["pickle", "muse", "user"]] = None
    deadline: Optional[str] = None
    announce_date: Optional[str] = None
    note: Optional[str] = None


class EventUpdate(BaseModel):
    url: Optional[str] = None
    owner: Optional[Literal["pickle", "muse", "unassigned"]] = None
    status: Optional[Literal["pending", "entered", "skipped"]] = None
    entered_by: Optional[Literal["pickle", "muse", "user"]] = None
    deadline: Optional[str] = None
    announce_date: Optional[str] = None
    note: Optional[str] = None


@app.get("/health")
def health():
    return {"ok": True, "time": now_iso()}


@app.get("/events", dependencies=[Depends(verify_token)])
def list_events(
    status: Optional[str] = Query(default=None),
    owner: Optional[str] = Query(default=None),
    platform: Optional[str] = Query(default=None),
):
    query = "SELECT * FROM events WHERE 1=1"
    params: list[str] = []
    if status:
        query += " AND status = ?"
        params.append(status)
    if owner:
        query += " AND owner = ?"
        params.append(owner)
    if platform:
        query += " AND platform = ?"
        params.append(platform)
    query += " ORDER BY updated_at DESC"
    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute(query, params).fetchall()]
    return {"count": len(rows), "events": rows}


def upsert_one(conn: sqlite3.Connection, item: EventUpsert) -> tuple[dict, bool]:
    norm_url = normalize_url(item.url)
    event_id = make_id(norm_url)
    ts = now_iso()
    existing = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if existing:
        return dict(existing), False
    conn.execute(
        """
        INSERT INTO events (
            id, url, title, platform, owner, status, entered_by,
            deadline, announce_date, note, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            norm_url,
            item.title,
            item.platform,
            item.owner,
            item.status,
            item.entered_by,
            item.deadline,
            item.announce_date,
            item.note,
            ts,
            ts,
        ),
    )
    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    return dict(row), True


@app.post("/events", dependencies=[Depends(verify_token)])
def create_event(item: EventUpsert):
    with get_conn() as conn:
        row, created = upsert_one(conn, item)
    return {"created": created, "event": row}


@app.post("/admin/reseed", dependencies=[Depends(verify_token)])
def admin_reseed():
    """Re-read the repo seed file (safe to call any time; only adds missing rows)."""
    return load_seed()


@app.post("/events/bulk", dependencies=[Depends(verify_token)])
def bulk_upsert(items: list[EventUpsert]):
    created_count = 0
    existing_count = 0
    with get_conn() as conn:
        for item in items:
            _, created = upsert_one(conn, item)
            if created:
                created_count += 1
            else:
                existing_count += 1
    return {"created": created_count, "already_exists": existing_count}


@app.patch("/events/{event_id}", dependencies=[Depends(verify_token)])
def update_event(event_id: str, patch: EventUpdate):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if not row and patch.url:
            row = conn.execute(
                "SELECT * FROM events WHERE id = ?", (make_id(patch.url),)
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Event not found")

        updates = patch.model_dump(exclude_unset=True, exclude={"url"})
        if not updates:
            return {"event": dict(row)}

        updates["updated_at"] = now_iso()
        cols = ", ".join(f"{k} = ?" for k in updates)
        vals = list(updates.values()) + [row["id"]]
        conn.execute(f"UPDATE events SET {cols} WHERE id = ?", vals)
        updated = conn.execute("SELECT * FROM events WHERE id = ?", (row["id"],)).fetchone()
    return {"event": dict(updated)}
