"""FastAPI application: editor endpoints and the UTC schedule query."""

from __future__ import annotations

import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

from . import db
from .db import (
    CHECK_COLLISION,
    CHECK_OK,
    CollisionError,
    connect,
    get_check_state,
    rebuild_episodes,
    scheduling_write_tx,
)
from .schemas import (
    EpisodeOut,
    OverrideUpsert,
    RecheckOut,
    RecheckRequest,
    ScheduleRow,
    ShowCreate,
    ShowOut,
    SlotRuleOut,
    SlotUpdate,
)
from .scheduling import (
    get_timezone,
    monday_of,
    parse_iso_utc,
    to_iso_z,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> Any:
    seed = os.environ.get("RADIO_SEED", "0") == "1"
    # Default: revalidate the whole station before serving (deployments see a
    # consistent state immediately).  RADIO_STARTUP_CHECK=background serves
    # the previous table right away and flags /health as "checking" until the
    # rebuild commits; writes are paused in both modes until it passes.
    if os.environ.get("RADIO_STARTUP_CHECK", "sync") == "background":
        db.init_db_in_background(seed=seed)
    else:
        db.init_db(seed=seed)
    yield


app = FastAPI(
    title="社区电台周播节目单 API",
    description=(
        "Manage weekly radio shows with IANA timezones, DST-aware scheduling "
        "(gap -> skip, fold -> earlier instant), per-episode overrides, "
        "transactional same-instant collision rejection, and a whole-station "
        "timezone self-check on every start (see /health). "
        "Try the demo flow in **Try it out** below."
    ),
    version="1.1.0",
    lifespan=lifespan,
)


def get_conn() -> sqlite3.Connection:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def require_writable(conn: sqlite3.Connection = Depends(get_conn)) -> sqlite3.Connection:
    """Gate scheduling writes on a successful startup self-check.

    While the phase is ``checking``/``collision``/``failed`` the previous
    materialised table is still served to readers, but no edit may build on
    stale timezone data.  ``db.scheduling_write_tx`` re-checks inside the
    write transaction; this early check exists to return a clear 503 before
    any parsing work.
    """
    state = get_check_state(conn)
    if state["phase"] != CHECK_OK:
        raise _writes_paused(state)
    return conn


def _writes_paused(state: dict) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "error": "schedule_check_" + state["phase"],
            "message": (
                "scheduling writes are paused until the startup timezone "
                "self-check passes; the previous schedule stays queryable"
            ),
            "check": state,
        },
        headers={"Retry-After": "5"},
    )


# --------------------------------------------------------------------------- #
# Health / docs
# --------------------------------------------------------------------------- #

@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["meta"])
def health(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Service and startup-self-check status.

    Only ``status: ok`` (self-check phase ``ok``) means scheduling writes are
    accepted.  While ``checking`` the previous schedule is still queryable but
    it may reflect older timezone data; after a ``collision`` or ``failed``
    check the previous schedule remains queryable and writes are paused.
    """
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    state = get_check_state(conn)
    phase = state["phase"]
    body: dict[str, Any] = {
        "status": "ok" if phase == CHECK_OK else "degraded",
        "journal_mode": str(mode).lower(),
        "check": {
            "phase": phase,
            "checked_at": state["checked_at"],
            "tz_path": state["tz_path"],
            "tz_version": state["tz_version"],
            "writes_allowed": phase == CHECK_OK,
        },
    }
    if phase == CHECK_COLLISION:
        body["check"]["reason"] = state["detail"].get("reason", "collision")
        body["check"]["message"] = state["detail"].get("message")
        body["check"]["conflicts"] = state["detail"].get("conflicts", [])
    elif phase != CHECK_OK:
        body["check"]["reason"] = state["detail"].get("reason", phase)
        body["check"]["message"] = state["detail"].get("message")
    return body


@app.post("/admin/recheck", response_model=RecheckOut, tags=["meta"])
def recheck(payload: RecheckRequest | None = None,
            conn: sqlite3.Connection = Depends(get_conn)) -> RecheckOut:
    """Re-run the whole-station check, optionally against another tz database.

    Recovery path with a preserved SQLite volume: after the timezone data is
    fixed (e.g. a newer tzdata directory mounted into the container) an
    operator can validate it without restarting.  A passing check replaces the
    whole ``episodes`` table and makes that directory the active source,
    re-enabling writes.  A failing check changes nothing: the old schedule
    stays queryable and writes stay paused.

    If another check (startup or another request) currently holds the write
    transaction, this returns ``409`` with phase ``checking``; retry later.
    """
    from .scheduling import apply_tzpath, timezone_override, tzdata_version

    requested = (payload.tz_path if payload else None) or None
    paths = tuple(p for p in (requested or "").split(os.pathsep) if p) or None
    if paths:
        for path in paths:
            if not os.path.isdir(path):
                raise HTTPException(
                    422, f"timezone directory not found: {path!r}"
                )
    try:
        if paths:
            # Readers keep the previous table while this runs; /health
            # advertises the check so no one mistakes it for fresh data.
            db.mark_checking(conn)
            # Build the whole station against the candidate directory without
            # touching the live table or the active source.  Only a passing
            # build is installed process-wide.
            try:
                with timezone_override(paths):
                    _, conflicts = db.preview_full_station(conn)
                    candidate_version = tzdata_version()
            except ValueError as exc:
                db.record_failed_check(conn, {
                    "reason": "timezone_data",
                    "message": str(exc),
                    "candidate_tz_path": os.pathsep.join(paths),
                })
            else:
                if conflicts:
                    db.record_failed_check(conn, {
                        "reason": "collision",
                        "message": (
                            "candidate timezone data collides at "
                            + ", ".join(sorted({c["air_utc"] for c in conflicts}))
                        ),
                        "conflicts": db.enrich_conflicts(conn, conflicts),
                        "candidate_tz_path": os.pathsep.join(paths),
                        "candidate_tz_version": candidate_version,
                    })
                else:
                    os.environ["RADIO_TZPATH"] = os.pathsep.join(paths)
                    apply_tzpath(paths)
                    db.run_startup_check(conn)
        else:
            db.mark_checking(conn)
            apply_tzpath()
            db.run_startup_check(conn)
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
            raise
        raise HTTPException(
            status_code=409,
            detail={"error": "check_in_progress",
                    "message": "another timezone self-check is running",
                    "phase": db.get_check_state(conn)["phase"]},
            headers={"Retry-After": "2"},
        )

    active = db.get_check_state(conn)
    checked = list(paths) if paths else list(db.active_tzpath())
    detail = active["detail"]
    return RecheckOut(
        phase=active["phase"],
        applied=(
            active["phase"] == CHECK_OK
            and (not paths or list(db.active_tzpath()) == list(paths))
        ),
        message=detail.get("message"),
        checked_tz_path=os.pathsep.join(checked),
        checked_tz_version=detail.get("candidate_tz_version") or active["tz_version"],
        active_tz_path=list(db.active_tzpath()),
        tz_version=active["tz_version"] or tzdata_version(),
        shows=detail.get("shows"),
        conflicts=detail.get("conflicts", []),
    )


# --------------------------------------------------------------------------- #
# Shows
# --------------------------------------------------------------------------- #

@app.post("/shows", response_model=ShowOut, status_code=201, tags=["shows"])
def create_show(payload: ShowCreate,
                conn: sqlite3.Connection = Depends(require_writable)) -> ShowOut:
    try:
        get_timezone(payload.timezone)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    first_monday = monday_of(payload.first_week_start)
    try:
        with scheduling_write_tx(conn):
            cur = conn.execute(
                "INSERT INTO shows (name, timezone, first_monday, num_weeks) "
                "VALUES (?, ?, ?, ?)",
                (payload.name, payload.timezone,
                 first_monday.isoformat(), payload.num_weeks),
            )
            show_id = cur.lastrowid
            conn.execute(
                "INSERT INTO slot_rules (show_id, valid_from_week, weekday, hour, minute) "
                "VALUES (?, 1, ?, ?, ?)",
                (show_id, payload.weekday_number, payload.hour, payload.minute),
            )
            rebuild_episodes(conn, show_id)
    except sqlite3.IntegrityError as exc:
        _raise_integrity(exc)
    return _get_show(conn, show_id)


@app.get("/shows", response_model=list[ShowOut], tags=["shows"])
def list_shows(conn: sqlite3.Connection = Depends(get_conn)) -> list[ShowOut]:
    rows = conn.execute(
        "SELECT id, name, timezone, first_monday, num_weeks FROM shows ORDER BY id"
    ).fetchall()
    return [ShowOut(**dict(row)) for row in rows]


@app.get("/shows/{show_id}", response_model=ShowOut, tags=["shows"])
def get_show(show_id: int, conn: sqlite3.Connection = Depends(get_conn)) -> ShowOut:
    return _get_show(conn, show_id)


def _get_show(conn: sqlite3.Connection, show_id: int) -> ShowOut:
    row = conn.execute(
        "SELECT id, name, timezone, first_monday, num_weeks FROM shows WHERE id = ?",
        (show_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"show {show_id} not found")
    return ShowOut(**dict(row))


# --------------------------------------------------------------------------- #
# Regular slot changes (from a given week onward)
# --------------------------------------------------------------------------- #

@app.put("/shows/{show_id}/slot", response_model=list[SlotRuleOut],
         tags=["editor: regular slot"])
def update_slot(show_id: int, payload: SlotUpdate,
                conn: sqlite3.Connection = Depends(require_writable)) -> list[SlotRuleOut]:
    _ensure_show(conn, show_id)
    if payload.valid_from_week < 1:
        raise HTTPException(422, "valid_from_week must be >= 1")
    try:
        with scheduling_write_tx(conn):
            conn.execute(
                "INSERT INTO slot_rules (show_id, valid_from_week, weekday, hour, minute) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (show_id, valid_from_week) DO UPDATE SET "
                "weekday = excluded.weekday, hour = excluded.hour, minute = excluded.minute",
                (show_id, payload.valid_from_week,
                 payload.weekday_number, payload.hour, payload.minute),
            )
            try:
                rebuild_episodes(conn, show_id)
            except CollisionError as exc:
                raise HTTPException(status_code=409, detail=_conflict_detail(exc))
    except sqlite3.IntegrityError as exc:
        _raise_integrity(exc)
    return list_slot_rules(show_id, conn)


@app.get("/shows/{show_id}/slot-rules", response_model=list[SlotRuleOut],
         tags=["editor: regular slot"])
def list_slot_rules(show_id: int,
                    conn: sqlite3.Connection = Depends(get_conn)) -> list[SlotRuleOut]:
    _ensure_show(conn, show_id)
    rows = conn.execute(
        "SELECT valid_from_week, weekday, hour, minute FROM slot_rules "
        "WHERE show_id = ? ORDER BY valid_from_week",
        (show_id,),
    ).fetchall()
    return [SlotRuleOut(**dict(row)) for row in rows]


# --------------------------------------------------------------------------- #
# Per-episode overrides (fixed UTC instant or suspension); number never changes
# --------------------------------------------------------------------------- #

@app.put("/shows/{show_id}/episodes/{episode_no}", response_model=EpisodeOut,
         tags=["editor: single episode"])
def upsert_override(show_id: int, episode_no: int, payload: OverrideUpsert,
                    conn: sqlite3.Connection = Depends(require_writable)) -> EpisodeOut:
    show = _ensure_show(conn, show_id)
    if not 1 <= episode_no <= show.num_weeks:
        raise HTTPException(
            422,
            f"episode_no {episode_no} out of range 1..{show.num_weeks}",
        )
    if payload.action == "reschedule" and payload.air_utc is None:
        raise HTTPException(422, "air_utc is required when action is 'reschedule'")

    try:
        with scheduling_write_tx(conn):
            if payload.action == "clear":
                conn.execute(
                    "DELETE FROM episode_overrides WHERE show_id = ? AND episode_no = ?",
                    (show_id, episode_no),
                )
            else:
                air_utc = (
                    to_iso_z(payload.air_utc) if payload.air_utc is not None else None
                )
                conn.execute(
                    "INSERT INTO episode_overrides (show_id, episode_no, action, air_utc, note) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (show_id, episode_no) DO UPDATE SET "
                    "action = excluded.action, air_utc = excluded.air_utc, "
                    "note = excluded.note",
                    (show_id, episode_no, payload.action, air_utc, payload.note),
                )
            try:
                rebuild_episodes(conn, show_id)
            except CollisionError as exc:
                raise HTTPException(status_code=409, detail=_conflict_detail(exc))
    except sqlite3.IntegrityError as exc:
        _raise_integrity(exc)

    row = conn.execute(
        "SELECT e.show_id, s.name AS show_name, e.episode_no, e.status, e.air_utc, e.local_date "
        "FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE e.show_id = ? AND e.episode_no = ?",
        (show_id, episode_no),
    ).fetchone()
    return EpisodeOut(**_with_utc(row))


@app.get("/shows/{show_id}/episodes", response_model=list[EpisodeOut],
         tags=["editor: single episode"])
def list_episodes(show_id: int,
                  conn: sqlite3.Connection = Depends(get_conn)) -> list[EpisodeOut]:
    _ensure_show(conn, show_id)
    rows = conn.execute(
        "SELECT e.show_id, s.name AS show_name, e.episode_no, e.status, e.air_utc, e.local_date "
        "FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE e.show_id = ? ORDER BY e.episode_no",
        (show_id,),
    ).fetchall()
    return [EpisodeOut(**_with_utc(row)) for row in rows]


# --------------------------------------------------------------------------- #
# Schedule query: half-open UTC range [start, end), one indexed range scan
# --------------------------------------------------------------------------- #

@app.get("/schedule", response_model=list[ScheduleRow], tags=["schedule"])
def get_schedule(
    start: datetime = Query(description="Range start (inclusive), timezone-aware"),
    end: datetime = Query(description="Range end (exclusive), timezone-aware"),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[ScheduleRow]:
    if start.tzinfo is None or end.tzinfo is None:
        raise HTTPException(422, "start and end must be timezone-aware ISO-8601 datetimes")
    if not end > start:
        raise HTTPException(422, "end must be strictly after start")
    start_utc = to_iso_z(start)
    end_utc = to_iso_z(end)
    # Only episodes that actually go on air have an air_utc and are indexed.
    rows = conn.execute(
        "SELECT e.show_id, s.name AS show_name, e.episode_no, e.status, "
        "       e.air_utc, e.local_date "
        "FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE e.air_utc >= ? AND e.air_utc < ? "
        "ORDER BY e.air_utc, e.show_id, e.episode_no",
        (start_utc, end_utc),
    ).fetchall()
    return [ScheduleRow(**_with_utc(row)) for row in rows]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _ensure_show(conn: sqlite3.Connection, show_id: int):
    row = conn.execute(
        "SELECT id, name, timezone, first_monday, num_weeks FROM shows WHERE id = ?",
        (show_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"show {show_id} not found")
    from .scheduling import ShowSpec
    from datetime import date as date_type

    return ShowSpec(
        id=row["id"], timezone=row["timezone"],
        first_monday=date_type.fromisoformat(row["first_monday"]),
        num_weeks=row["num_weeks"],
    )


def _with_utc(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    if data.get("air_utc"):
        data["air_utc"] = parse_iso_utc(data["air_utc"])
    return data


def _conflict_detail(exc: CollisionError) -> dict[str, Any]:
    return {
        "error": "collision",
        "message": str(exc),
        "conflicts": [dict(row) for row in exc.conflicts],
    }


def _raise_integrity(exc: sqlite3.IntegrityError) -> None:
    message = str(exc)
    if "ux_episodes_air_utc" in message:
        raise HTTPException(status_code=409,
                            detail="collision: another episode already occupies that UTC instant")
    if "UNIQUE" in message and "shows.name" in message:
        raise HTTPException(status_code=409, detail="a show with that name already exists")
    raise HTTPException(status_code=409, detail=message)
