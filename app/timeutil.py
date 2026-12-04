"""Time zone helpers. Owned by T12. Pure module: no imports from the rest of app.

All slots are stored as UTC ISO-8601 strings ("YYYY-MM-DDTHH:MM:SSZ"). Employers
enter a local date/time plus an IANA zone name; local_to_utc converts (rejecting
local times that do not exist because of a DST jump), utc_to_local converts back
for display. The entry zone is documented per slot (interview_slots.created_tz).
"""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Zones offered in the select box (task card step 2).
COMMON_TIMEZONES: tuple[str, ...] = (
    "UTC",
    "Asia/Hong_Kong",
    "Asia/Shanghai",
    "Asia/Jakarta",
    "Asia/Singapore",
    "Europe/London",
    "America/New_York",
)

_UTC_ISO = "%Y-%m-%dT%H:%M:%SZ"


def validate_tz(name: str) -> str:
    """Return the zone name if it is a valid IANA zone; ValueError otherwise.

    OSError is caught too (audit #70): on Python 3.12 a tzdata directory name
    such as 'America' raises IsADirectoryError, and a very long name can raise
    ENAMETOOLONG — both are invalid zones, not 500s.
    """
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError(f"Unknown time zone: {name!r}") from exc
    return name


def local_to_utc(date_str: str, time_str: str, tz_name: str, *, fold: int = 0) -> str:
    """Convert a local date ("YYYY-MM-DD") and time ("HH:MM") in tz_name to a
    UTC ISO string ("YYYY-MM-DDTHH:MM:SSZ"). Fold 1 chooses the later occurrence
    of an ambiguous local time.

    ValueError for a bad date/time or zone, a UTC result outside the datetime
    range, or a local time that does not exist because of a DST gap.
    """
    validate_tz(tz_name)
    try:
        naive = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
    except ValueError as exc:
        raise ValueError(f"Invalid date or time: {date_str} {time_str}") from exc
    zone = ZoneInfo(tz_name)
    local = naive.replace(tzinfo=zone, fold=fold)
    try:
        utc = local.astimezone(timezone.utc)
        round_trip = utc.astimezone(zone).replace(tzinfo=None)
    except OverflowError as exc:
        raise ValueError("The local time is outside the supported UTC range") from exc
    if round_trip != naive:
        # The wall clock never shows this time (spring-forward gap).
        raise ValueError(f"{date_str} {time_str} does not exist in {tz_name}")
    return utc.isoformat(timespec="seconds").replace("+00:00", "Z")


def utc_to_local(utc_iso: str, tz_name: str) -> datetime:
    """Convert a stored UTC ISO string to an aware datetime in tz_name."""
    return parse_iso(utc_iso).astimezone(ZoneInfo(validate_tz(tz_name)))


def format_local(utc_iso: str, tz_name: str) -> str:
    """One time point as "Mon 30 Nov 2026, 10:00 (Asia/Hong_Kong)"."""
    return utc_to_local(utc_iso, tz_name).strftime("%a %d %b %Y, %H:%M") + f" ({tz_name})"


def format_slot_range(starts_at: str, ends_at: str, tz_name: str) -> str:
    """Show a slot in the requested zone, or in UTC if its local time overflows."""
    try:
        start = utc_to_local(starts_at, tz_name)
        end = utc_to_local(ends_at, tz_name)
    except OverflowError:
        start = parse_iso(starts_at)
        end = parse_iso(ends_at)
        tz_name = "UTC"
    full_format = "%a %d %b %Y, %H:%M"
    end_format = "%H:%M" if start.date() == end.date() else full_format
    start_offset = start.utcoffset()
    end_offset = end.utcoffset()
    if (
        start_offset != end_offset
        or start.replace(fold=1 - start.fold).utcoffset() != start_offset
        or end.replace(fold=1 - end.fold).utcoffset() != end_offset
    ):
        full_format += " %z"
        end_format += " %z"
    return f"{start:{full_format}} – {end:{end_format}} ({tz_name})"


def parse_iso(utc_iso: str) -> datetime:
    """Parse a stored UTC ISO string into an aware UTC datetime."""
    return datetime.strptime(utc_iso, _UTC_ISO).replace(tzinfo=timezone.utc)
