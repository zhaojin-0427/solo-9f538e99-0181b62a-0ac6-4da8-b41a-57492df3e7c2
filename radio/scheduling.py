"""Pure scheduling logic: week math, DST handling and episode resolution.

Design notes
------------
* A show stores its IANA timezone, the Monday of its first week and how many
  weekly episodes it has.  Episode numbers are 1-based week numbers.
* Regular slots are local wall-clock times (weekday + hour + minute).  They are
  converted to UTC at query/build time, so DST is handled explicitly:
    - a wall time that does not exist because of a spring-forward gap means the
      episode is *skipped* (停播);
    - an ambiguous wall time during a fall-back uses the *earlier* moment
      (``fold=0``).
* Per-episode overrides (fixed UTC instant or cancellation) always take
  precedence over the regular slot and never change the episode number.
"""

from __future__ import annotations

import os
import zoneinfo
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAY_NAMES = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
WEEKDAY_NUMBER = {name: idx + 1 for idx, name in enumerate(WEEKDAY_NAMES)}

# Episode lifecycle states stored in the materialised ``episodes`` table.
STATUS_SCHEDULED = "scheduled"      # regular slot resolved to a UTC instant
STATUS_RESCHEDULED = "rescheduled"  # single-episode override fixed to a UTC instant
STATUS_CANCELLED = "cancelled"      # single-episode override: suspended
STATUS_SKIPPED = "skipped"          # regular local time vanished in a DST gap


def get_timezone(name: str) -> ZoneInfo:
    """Return a ZoneInfo for an IANA name, raising ValueError if unknown.

    When ``RADIO_TZPATH`` is configured it is *authoritative*: the zone file is
    loaded from that directory directly (``ZoneInfo.from_file``), so a missing
    or corrupt file is an error instead of silently falling back to the tzdata
    wheel.  Without it, the interpreter's normal search path (system zoneinfo
    or the bundled ``tzdata`` wheel) is used.
    """
    if not isinstance(name, str) or not name:
        raise ValueError("timezone must be a non-empty IANA timezone name")
    explicit = _explicit_tzpath()
    if explicit:
        return _load_from_explicit(name, explicit)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError(f"unknown IANA timezone: {name!r}") from exc


_explicit_cache: dict[tuple[tuple[str, ...], str], ZoneInfo] = {}
# Tests / the verification endpoint can force one build to use an alternate
# compiled zoneinfo directory without touching process-wide state.
_tzpath_override: ContextVar[tuple[str, ...] | None] = ContextVar(
    "radio_tzpath_override", default=None
)


def timezone_override(paths: tuple[str, ...] | None = None):
    """Context manager: build with ``paths`` instead of the active source."""
    if paths is None:
        raw = os.environ.get("RADIO_TZPATH", "")
        paths = tuple(p for p in raw.split(os.pathsep) if p)
    return _override_ctx(paths)


class _override_ctx:
    def __init__(self, paths: tuple[str, ...]):
        self._paths = paths
        self._token = None

    def __enter__(self):
        self._token = _tzpath_override.set(self._paths)
        return self._paths

    def __exit__(self, *exc):
        _tzpath_override.reset(self._token)
        return False


def _explicit_tzpath() -> tuple[str, ...]:
    override = _tzpath_override.get()
    if override is not None:
        return override
    return configured_tzpath()


def _valid_tz_name(name: str) -> bool:
    return (
        name not in (".", "..")
        and not name.startswith("/")
        and ".." not in name.split("/")
        and all(part not in ("", ".", "..") for part in name.split("/"))
    )


def _load_from_explicit(name: str, paths: tuple[str, ...]) -> ZoneInfo:
    if not _valid_tz_name(name):
        raise ValueError(f"unknown IANA timezone: {name!r}")
    key = (paths, name)
    cached = _explicit_cache.get(key)
    if cached is not None:
        return cached
    for base in paths:
        candidate = os.path.join(base, name)
        if not os.path.isfile(candidate):
            continue
        try:
            with open(candidate, "rb") as fh:
                zone = ZoneInfo.from_file(fh, key=name)
        except (OSError, ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(
                f"timezone data for {name!r} is not readable in {base!r}: {exc}"
            ) from exc
        _explicit_cache[key] = zone
        return zone
    raise ValueError(
        f"timezone data unavailable for {name!r} under RADIO_TZPATH "
        f"({os.pathsep.join(paths)})"
    )


# --------------------------------------------------------------------------- #
# Timezone database selection
#
# The image ships IANA data from the ``tzdata`` wheel.  Deployments may point
# ``RADIO_TZPATH`` at another compiled zoneinfo directory (e.g. an updated
# tzdata release) without rebuilding.  The variable is a colon-separated list
# tried in order, exactly like ``PYTHONTZPATH``; when unset, the interpreter's
# default search path (TZPATH, built from the tzdata wheel / system zoneinfo)
# is used.  ZoneInfo caches lookups, so switching sources clears that cache.
# ``active_tzpath()`` is what /health and the startup self-check report.
# --------------------------------------------------------------------------- #


def configured_tzpath() -> tuple[str, ...]:
    raw = os.environ.get("RADIO_TZPATH", "")
    return tuple(p for p in raw.split(os.pathsep) if p)


def apply_tzpath(paths: tuple[str, ...] | None = None) -> tuple[str, ...]:
    """Select the timezone source and drop all cached ZoneInfo objects.

    ``paths=None`` re-reads ``RADIO_TZPATH``; when unset, the interpreter's
    default search path is restored (``reset_tzpath(None)``).
    """
    chosen = configured_tzpath() if paths is None else tuple(paths)
    zoneinfo.reset_tzpath(list(chosen) if chosen else None)
    zoneinfo.ZoneInfo.clear_cache()
    _explicit_cache.clear()
    return active_tzpath()


def active_tzpath() -> tuple[str, ...]:
    explicit = _explicit_tzpath()
    return explicit or tuple(zoneinfo.TZPATH)


def tzdata_version() -> str | None:
    """Best-effort tzdata release string of the active database.

    Reads the ``tzdata.zi`` header (``# version 2024a``) from the active
    directories when present, otherwise the bundled ``tzdata`` wheel version.
    ``None`` when neither is available.
    """
    for base in active_tzpath():
        try:
            with open(os.path.join(base, "tzdata.zi"), encoding="utf-8") as fh:
                first = fh.readline().strip()
            if first.startswith("# version "):
                return first.split("version", 1)[1].strip()
        except OSError:
            continue
    if not _explicit_tzpath():
        try:
            import importlib.metadata

            return importlib.metadata.version("tzdata")
        except Exception:  # pragma: no cover - metadata missing in slim images
            pass
    return None


def monday_of(day: date) -> date:
    """Monday of the ISO week containing ``day`` (Monday = 0 offset)."""
    return day - timedelta(days=day.weekday())


def week_monday(first_monday: date, episode_no: int) -> date:
    """Calendar Monday on which episode ``episode_no``'s week starts."""
    return first_monday + timedelta(weeks=episode_no - 1)


def episode_local_date(first_monday: date, episode_no: int, weekday: int) -> date:
    """Local calendar date of an episode given a Mon=1..Sun=7 weekday."""
    if not 1 <= weekday <= 7:
        raise ValueError("weekday must be between 1 (Monday) and 7 (Sunday)")
    return week_monday(first_monday, episode_no) + timedelta(days=weekday - 1)


def resolve_local_wall(day: date, hour: int, minute: int, tz: ZoneInfo) -> datetime | None:
    """Resolve a local wall-clock time to a real moment.

    Returns the timezone-aware datetime (fold=0, i.e. the earlier moment when
    the time is ambiguous during a fall-back), or ``None`` when the wall time
    does not exist because of a spring-forward DST gap.
    """
    naive = datetime(day.year, day.month, day.day, hour, minute)
    # fold=0 picks the earlier of the two interpretations on a fall-back.
    candidate = naive.replace(tzinfo=tz, fold=0)
    roundtrip = candidate.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)
    offset_earlier = candidate.utcoffset()
    offset_later = naive.replace(tzinfo=tz, fold=1).utcoffset()
    # zoneinfo semantics: the two folds differ in offset inside a spring gap
    # (and the round-trip wall clock is corrected away from the requested
    # value); during a fall-back the ambiguous time keeps the same offset and
    # fold=0 is exactly the earlier instant required by the spec.
    if offset_earlier != offset_later and roundtrip != naive:
        return None
    return candidate


def to_utc_z(dt: datetime) -> datetime:
    """Normalise an aware datetime to a UTC datetime."""
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(timezone.utc)


def to_iso_z(dt: datetime) -> str:
    """Render an aware datetime as a UTC ISO-8601 string ending in ``Z``."""
    return to_utc_z(dt).isoformat().replace("+00:00", "Z")


def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 string; requires an explicit timezone, returns UTC."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00")) if value.endswith("Z") \
        else datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("datetime must include a timezone offset (use UTC / Z)")
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class ShowSpec:
    id: int
    timezone: str
    first_monday: date
    num_weeks: int


@dataclass(frozen=True)
class SlotRule:
    valid_from_week: int
    weekday: int
    hour: int
    minute: int


@dataclass(frozen=True)
class EpisodeOverride:
    action: str            # "reschedule" | "cancel"
    air_utc: datetime | None


@dataclass(frozen=True)
class ResolvedEpisode:
    episode_no: int
    status: str
    air_utc: datetime | None       # None for cancelled / skipped
    local_date: date | None        # regular-slot local date, None for pure overrides info


def _active_rule(rules: list[SlotRule], episode_no: int) -> SlotRule:
    active = rules[0]
    for rule in rules:
        if rule.valid_from_week <= episode_no:
            active = rule
        else:
            break
    return active


def build_episodes(
    show: ShowSpec,
    rules: list[SlotRule],
    overrides: dict[int, EpisodeOverride],
) -> list[ResolvedEpisode]:
    """Resolve every episode of a show into its final status and UTC instant.

    Overrides win over regular slots; regular slots honor DST gaps/fold.
    """
    if not rules:
        raise ValueError("show must have at least one slot rule")
    tz = get_timezone(show.timezone)
    ordered = sorted(rules, key=lambda r: r.valid_from_week)
    result: list[ResolvedEpisode] = []
    for episode_no in range(1, show.num_weeks + 1):
        rule = _active_rule(ordered, episode_no)
        local_day = episode_local_date(show.first_monday, episode_no, rule.weekday)
        override = overrides.get(episode_no)
        if override is not None:
            if override.action == "cancel":
                result.append(ResolvedEpisode(episode_no, STATUS_CANCELLED, None, local_day))
                continue
            if override.action == "reschedule":
                if override.air_utc is None:
                    raise ValueError("reschedule override requires air_utc")
                result.append(
                    ResolvedEpisode(episode_no, STATUS_RESCHEDULED,
                                    to_utc_z(override.air_utc), local_day)
                )
                continue
            raise ValueError(f"unknown override action: {override.action!r}")

        moment = resolve_local_wall(local_day, rule.hour, rule.minute, tz)
        if moment is None:
            result.append(ResolvedEpisode(episode_no, STATUS_SKIPPED, None, local_day))
        else:
            result.append(
                ResolvedEpisode(episode_no, STATUS_SCHEDULED,
                                moment.astimezone(timezone.utc), local_day)
            )
    return result
