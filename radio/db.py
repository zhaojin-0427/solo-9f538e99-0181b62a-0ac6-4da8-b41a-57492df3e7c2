"""SQLite persistence layer.

Two kinds of tables:

* *source-of-truth* tables (``shows``, ``slot_rules``, ``episode_overrides``)
  hold exactly what editors submit;
* the *materialised* ``episodes`` table is rebuilt transactionally for the
  affected show after every edit.  It stores each episode's resolved status and
  actual UTC instant, so schedule range queries are a single indexed range
  scan -- no per-week expansion from the first week, and no timezone math at
  read time.

Concurrency: WAL mode lets readers keep serving the old table while a writer
validates and installs a new schedule.  A partial unique index on
``air_utc`` makes same-instant collisions impossible to commit; the offending
transaction is rolled back and the old rows remain untouched.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from collections.abc import Iterator
from datetime import datetime, timezone

from .scheduling import (
    EpisodeOverride,
    ShowSpec,
    SlotRule,
    build_episodes,
    tzdata_version,
    active_tzpath,
    to_iso_z,
)

DEFAULT_DB_PATH = os.environ.get("RADIO_DB_PATH", "/data/radio.db")

# Startup self-check lifecycle.  ``checking`` is committed *before* the full
# rebuild starts, so any reader (or a second process) can tell that the
# materialised table it is being served is the previous, not-yet-revalidated
# one.  Writes wait for the result; only ``ok`` allows scheduling edits.
CHECK_CHECKING = "checking"
CHECK_OK = "ok"
CHECK_COLLISION = "collision"
CHECK_FAILED = "failed"

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS shows (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE,
    timezone      TEXT NOT NULL,
    first_monday  TEXT NOT NULL,          -- ISO date of the first week's Monday
    num_weeks     INTEGER NOT NULL CHECK (num_weeks > 0)
);

CREATE TABLE IF NOT EXISTS slot_rules (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    show_id           INTEGER NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    valid_from_week   INTEGER NOT NULL CHECK (valid_from_week >= 1),
    weekday           INTEGER NOT NULL CHECK (weekday BETWEEN 1 AND 7),
    hour              INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
    minute            INTEGER NOT NULL CHECK (minute BETWEEN 0 AND 59),
    UNIQUE (show_id, valid_from_week)
);

CREATE TABLE IF NOT EXISTS episode_overrides (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    show_id      INTEGER NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    episode_no   INTEGER NOT NULL CHECK (episode_no >= 1),
    action       TEXT NOT NULL CHECK (action IN ('reschedule', 'cancel')),
    air_utc      TEXT,                    -- UTC ISO-8601 ('Z' suffix) when rescheduled
    note         TEXT,
    UNIQUE (show_id, episode_no)
);

CREATE TABLE IF NOT EXISTS episodes (
    show_id      INTEGER NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    episode_no   INTEGER NOT NULL CHECK (episode_no >= 1),
    status       TEXT NOT NULL CHECK (status IN
                     ('scheduled', 'rescheduled', 'cancelled', 'skipped')),
    air_utc      TEXT,                    -- actual broadcast instant; NULL unless on air
    local_date   TEXT,                    -- regular-slot local calendar date
    PRIMARY KEY (show_id, episode_no)
);

-- Only episodes that actually go on air participate in collision detection.
CREATE UNIQUE INDEX IF NOT EXISTS ux_episodes_air_utc
    ON episodes(air_utc) WHERE air_utc IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_episodes_air_utc_range
    ON episodes(air_utc);

-- Singleton row describing the last full-station timezone self-check.
CREATE TABLE IF NOT EXISTS check_state (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    phase       TEXT NOT NULL CHECK (phase IN
                    ('checking', 'ok', 'collision', 'failed')),
    detail      TEXT NOT NULL DEFAULT '{}',
    checked_at  TEXT,
    tz_path     TEXT,
    tz_version  TEXT
);

INSERT OR IGNORE INTO check_state (id, phase, detail) VALUES (1, 'checking', '{}');
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DEFAULT_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def prepare_db(db_path: str | None = None, *, seed: bool = False,
               mark_check_pending: bool = False) -> str:
    """Create the schema and optionally seed; return the database path.

    With ``mark_check_pending`` the stored phase is immediately set to
    ``checking`` (used by the app before it hands the rebuild to a background
    thread), so the very first /health call after boot reports that the
    materialised table has not been revalidated yet.
    """
    from . import seed as seed_module
    from .scheduling import apply_tzpath

    apply_tzpath()
    path = db_path or DEFAULT_DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
        if seed and conn.execute("SELECT COUNT(*) FROM shows").fetchone()[0] == 0:
            seed_module.seed_demo(conn)
        if mark_check_pending:
            mark_checking(conn)
        return path
    finally:
        conn.close()


def init_db(db_path: str | None = None, *, seed: bool = False) -> str:
    """Prepare the schema, optionally seed, then run the self-check synchronously.

    Every process start revalidates all shows against the *currently active*
    timezone database -- the materialised table is never trusted across a
    tzdata change.  Returns the resulting check phase.
    """
    path = prepare_db(db_path, seed=seed)
    conn = connect(path)
    try:
        return run_startup_check(conn)
    finally:
        conn.close()


def init_db_in_background(db_path: str | None = None, *, seed: bool = False):
    """Prepare synchronously, then revalidate on a daemon thread.

    Returns ``(thread, path)``.  Serving starts immediately: readers see the
    previous materialised table (flagged ``checking`` in /health) while
    scheduling writes wait for the result.  The check itself uses the same
    WAL reader/writer separation as any other write transaction.
    """
    import threading

    path = prepare_db(db_path, seed=seed, mark_check_pending=True)

    def _run() -> None:
        conn = connect(path)
        try:
            run_startup_check(conn)
        finally:
            conn.close()

    thread = threading.Thread(target=_run, name="tz-self-check", daemon=True)
    thread.start()
    return thread, path


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Serialize writers; readers are never blocked (WAL)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


@contextmanager
def scheduling_write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Writer transaction that refuses to run unless the self-check passed.

    The phase is re-read *inside* ``BEGIN IMMEDIATE``, so a concurrent
    self-check that flips the station to ``checking`` cannot interleave with an
    edit built on the previous materialised table.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        if get_check_state(conn)["phase"] != CHECK_OK:
            raise PermissionError("startup timezone self-check has not passed")
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


class CollisionError(Exception):
    """Raised when two episodes would occupy the same UTC instant."""

    def __init__(self, conflicts: list[sqlite3.Row]):
        self.conflicts = conflicts
        instants = sorted({row["air_utc"] for row in conflicts})
        super().__init__(
            "schedule conflict at UTC instant(s): " + ", ".join(instants)
        )


def _load_show(conn: sqlite3.Connection, show_id: int) -> ShowSpec:
    row = conn.execute(
        "SELECT id, timezone, first_monday, num_weeks FROM shows WHERE id = ?",
        (show_id,),
    ).fetchone()
    if row is None:
        raise KeyError(f"show {show_id} not found")
    from datetime import date

    return ShowSpec(
        id=row["id"],
        timezone=row["timezone"],
        first_monday=date.fromisoformat(row["first_monday"]),
        num_weeks=row["num_weeks"],
    )


def _load_rules(conn: sqlite3.Connection, show_id: int) -> list[SlotRule]:
    rows = conn.execute(
        "SELECT valid_from_week, weekday, hour, minute "
        "FROM slot_rules WHERE show_id = ? ORDER BY valid_from_week",
        (show_id,),
    ).fetchall()
    return [SlotRule(r["valid_from_week"], r["weekday"], r["hour"], r["minute"])
            for r in rows]


def _load_overrides(conn: sqlite3.Connection, show_id: int) -> dict[int, EpisodeOverride]:
    from .scheduling import parse_iso_utc

    rows = conn.execute(
        "SELECT episode_no, action, air_utc FROM episode_overrides "
        "WHERE show_id = ?",
        (show_id,),
    ).fetchall()
    return {
        r["episode_no"]: EpisodeOverride(
            action=r["action"],
            air_utc=parse_iso_utc(r["air_utc"]) if r["air_utc"] else None,
        )
        for r in rows
    }


def _row_values(show_id: int, episodes) -> list[tuple]:
    return [
        (
            show_id,
            e.episode_no,
            e.status,
            to_iso_z(e.air_utc) if e.air_utc else None,
            e.local_date.isoformat() if e.local_date else None,
        )
        for e in episodes
    ]


def _find_collisions(rows: list[dict]) -> list[dict]:
    """Group on-air rows by UTC instant and return every colliding side.

    Duplicates can be within one show (two overrides pinned to one instant) or
    across shows (one show's new UTC time landing on another show's old one).
    """
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        if row["air_utc"] is None:
            continue
        grouped.setdefault(row["air_utc"], []).append(row)
    conflicts: list[dict] = []
    for instant, group in grouped.items():
        if len(group) > 1:
            conflicts.extend(group)
    return conflicts


def rebuild_episodes(conn: sqlite3.Connection, show_id: int) -> None:
    """Re-materialise a show's episodes and detect same-instant collisions.

    Runs inside the caller's open transaction.  Any IntegrityError or
    pre-detected conflict rolls the whole transaction back, leaving the old
    materialised table in place.
    """
    show = _load_show(conn, show_id)
    rules = _load_rules(conn, show_id)
    overrides = _load_overrides(conn, show_id)
    episodes = build_episodes(show, rules, overrides)

    # Explicit pre-check so the API can return a descriptive 409.  The partial
    # unique index remains the hard guarantee against races.  Duplicates can be
    # cross-show (an existing row of another show) or within the rebuilt show
    # itself (e.g. two rescheduled episodes pinned to one instant).
    candidate = [
        {
            "show_id": show_id,
            "episode_no": e.episode_no,
            "status": e.status,
            "air_utc": to_iso_z(e.air_utc),
        }
        for e in episodes
        if e.air_utc is not None
    ]
    instants = sorted({row["air_utc"] for row in candidate})
    if instants:
        placeholders = ",".join("?" for _ in instants)
        candidate.extend(
            dict(row) for row in conn.execute(
                f"SELECT show_id, episode_no, status, air_utc FROM episodes "
                f"WHERE air_utc IN ({placeholders}) AND show_id <> ?",
                (*instants, show_id),
            ).fetchall()
        )
    conflicts = _find_collisions(candidate)
    if conflicts:
        raise CollisionError(conflicts)

    conn.execute("DELETE FROM episodes WHERE show_id = ?", (show_id,))
    conn.executemany(
        "INSERT INTO episodes (show_id, episode_no, status, air_utc, local_date) "
        "VALUES (?, ?, ?, ?, ?)",
        _row_values(show_id, episodes),
    )


# --------------------------------------------------------------------------- #
# Full-station startup self-check
# --------------------------------------------------------------------------- #

@contextmanager
def _state_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Write one check_state transition in its own short transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


def _write_state(conn: sqlite3.Connection, phase: str, detail: dict | None,
                 *, checked: bool = False, update_source: bool = False) -> None:
    """Persist one check-state transition.

    ``checked`` advances ``checked_at`` (a complete check ran, whatever the
    outcome).  ``update_source`` records ``tz_path``/``tz_version`` -- only a
    successful rebuild may claim the table was built with the current source;
    a failed candidate keeps describing the source of the table still served,
    while the rejected directory lives in ``detail``.
    """
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    conn.execute(
        "UPDATE check_state SET phase = ?, detail = ?, "
        "checked_at = CASE WHEN ? THEN ? ELSE checked_at END, "
        "tz_path = CASE WHEN ? THEN ? ELSE tz_path END, "
        "tz_version = CASE WHEN ? THEN ? ELSE tz_version END WHERE id = 1",
        (
            phase,
            json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
            1 if checked else 0,
            now,
            1 if update_source else 0,
            os.pathsep.join(active_tzpath()),
            1 if update_source else 0,
            tzdata_version(),
        ),
    )


def mark_checking(conn: sqlite3.Connection) -> None:
    """Publish 'checking' before the rebuild so readers know the table is stale."""
    with _state_tx(conn):
        _write_state(conn, CHECK_CHECKING, {})


def record_failed_check(conn: sqlite3.Connection, detail: dict) -> None:
    """Record a collision/timezone failure without touching the episodes table."""
    phase = CHECK_COLLISION if detail.get("reason") == "collision" else CHECK_FAILED
    with _state_tx(conn):
        _write_state(conn, phase, detail, checked=True)


def enrich_conflicts(conn: sqlite3.Connection, conflicts: list[dict]) -> list[dict]:
    return _enrich_conflicts(conn, conflicts)


def get_check_state(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT phase, detail, checked_at, tz_path, tz_version "
        "FROM check_state WHERE id = 1"
    ).fetchone()
    if row is None:
        return {"phase": CHECK_CHECKING, "detail": {},
                "checked_at": None, "tz_path": None, "tz_version": None}
    try:
        detail = json.loads(row["detail"] or "{}")
    except json.JSONDecodeError:  # pragma: no cover - defensive
        detail = {}
    return {
        "phase": row["phase"],
        "detail": detail,
        "checked_at": row["checked_at"],
        "tz_path": row["tz_path"],
        "tz_version": row["tz_version"],
    }


def full_station_rebuild(conn: sqlite3.Connection) -> int:
    """Recompute every show's episodes with the active timezone rules.

    All shows are built in memory first, then validated as one station-wide
    set (so a collision *between* two shows is caught), and only then is the
    whole ``episodes`` table replaced inside the caller's transaction.  If any
    show cannot be built (missing/corrupt timezone data) or the combined set
    has a collision, ``CollisionError`` / ``ValueError`` is raised before a
    single row is deleted -- the previous table keeps serving unchanged.

    Returns the number of shows rebuilt.
    """
    show_rows = conn.execute(
        "SELECT id, timezone, first_monday, num_weeks FROM shows ORDER BY id"
    ).fetchall()
    all_episodes, rows = _build_all(conn)
    conflicts = _find_collisions(rows)
    if conflicts:
        raise CollisionError(conflicts)

    conn.execute("DELETE FROM episodes")
    conn.executemany(
        "INSERT INTO episodes (show_id, episode_no, status, air_utc, local_date) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (
                show_id,
                e.episode_no,
                e.status,
                to_iso_z(e.air_utc) if e.air_utc else None,
                e.local_date.isoformat() if e.local_date else None,
            )
            for show_id, e in all_episodes
        ],
    )
    return len(show_rows)


def preview_full_station(conn: sqlite3.Connection) -> tuple[list, list[dict]]:
    """Build the whole station without writing; return (episodes, conflicts)."""
    all_episodes, rows = _build_all(conn)
    return all_episodes, _find_collisions(rows)


def _build_all(conn: sqlite3.Connection) -> tuple[list[tuple[int, object]], list[dict]]:
    show_rows = conn.execute(
        "SELECT id, timezone, first_monday, num_weeks FROM shows ORDER BY id"
    ).fetchall()
    from datetime import date

    all_episodes: list[tuple[int, object]] = []
    for row in show_rows:
        spec = ShowSpec(
            id=row["id"],
            timezone=row["timezone"],
            first_monday=date.fromisoformat(row["first_monday"]),
            num_weeks=row["num_weeks"],
        )
        all_episodes.extend(
            (spec.id, e)
            for e in build_episodes(
                spec, _load_rules(conn, spec.id), _load_overrides(conn, spec.id)
            )
        )
    rows = [
        {
            "show_id": show_id,
            "episode_no": e.episode_no,
            "status": e.status,
            "air_utc": to_iso_z(e.air_utc) if e.air_utc else None,
        }
        for show_id, e in all_episodes
    ]
    return all_episodes, rows


def run_startup_check(conn: sqlite3.Connection) -> str:
    """Check the station against the active timezone rules and record the result.

    Returns the final phase.  ``checking`` is committed first; a successful
    whole-station rebuild commits the new table and ``ok`` together.  On a
    collision or an unavailable timezone the transaction rolls back, the old
    ``episodes`` table stays queryable, and the phase/detail are committed
    separately so /health can explain what blocked the refresh.
    """
    mark_checking(conn)
    try:
        with write_tx(conn):
            rebuild_count = full_station_rebuild(conn)
            _write_state(conn, CHECK_OK, {"shows": rebuild_count},
                         checked=True, update_source=True)
        return CHECK_OK
    except CollisionError as exc:
        detail = {
            "reason": "collision",
            "message": str(exc),
            "conflicts": _enrich_conflicts(conn, exc.conflicts),
        }
        with _state_tx(conn):
            _write_state(conn, CHECK_COLLISION, detail, checked=True)
        return CHECK_COLLISION
    except ValueError as exc:
        # Unreadable/unknown IANA data: the wall-clock rules cannot be trusted.
        detail = {"reason": "timezone_data", "message": str(exc)}
        with _state_tx(conn):
            _write_state(conn, CHECK_FAILED, detail, checked=True)
        return CHECK_FAILED
    except Exception as exc:  # pragma: no cover - defensive
        detail = {"reason": "error", "message": str(exc)}
        with _state_tx(conn):
            _write_state(conn, CHECK_FAILED, detail, checked=True)
        return CHECK_FAILED


def _enrich_conflicts(conn: sqlite3.Connection, conflicts: list[dict]) -> list[dict]:
    """Add show names and group colliding episodes by UTC instant."""
    names = {
        row["id"]: row["name"]
        for row in conn.execute("SELECT id, name FROM shows").fetchall()
    }
    by_instant: dict[str, list[dict]] = {}
    for row in conflicts:
        item = dict(row)
        item["show_name"] = names.get(item["show_id"])
        by_instant.setdefault(item["air_utc"], []).append(item)
    ordered = []
    for instant in sorted(by_instant):
        ordered.append({
            "air_utc": instant,
            "episodes": sorted(
                by_instant[instant],
                key=lambda r: (r["show_id"], r["episode_no"]),
            ),
        })
    return ordered
