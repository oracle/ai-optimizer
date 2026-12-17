"""Translate bounded five-field cron schedules to Oracle Scheduler calendars."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import oracledb

_DAYS = ("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT")
_ITEM = re.compile(r"^(\*|\d+)(?:-(\d+))?(?:/(\d+))?$")


@dataclass(frozen=True)
class CronCalendar:
    expressions: tuple[str, ...]


def _field(text: str, minimum: int, maximum: int) -> tuple[set[int], bool]:
    values: set[int] = set()
    for item in text.split(","):
        match = _ITEM.fullmatch(item)
        if match is None:
            raise ValueError("Cron fields accept numeric values, ranges, lists, wildcards, and steps")
        first, end, step_text = match.groups()
        step = int(step_text or "1")
        if step < 1:
            raise ValueError("Cron step must be positive")
        if first == "*":
            if end is not None:
                raise ValueError("Cron wildcard cannot have a range endpoint")
            start, stop = minimum, maximum
        else:
            start = int(first)
            stop = int(end) if end is not None else (maximum if step_text else start)
        if start < minimum or stop > maximum or start > stop:
            raise ValueError("Cron field is outside its allowed range")
        values.update(range(start, stop + 1, step))
    return values, text.startswith("*")


def parse_cron(expression: str) -> CronCalendar:
    """Translate numeric cron fields, retaining cron's day-of-month/day-of-week OR rule."""
    fields = expression.split()
    if len(fields) != 5 or len(expression) > 255:
        raise ValueError("A schedule requires five cron fields: minute hour day month weekday")
    minute, _ = _field(fields[0], 0, 59)
    hour, _ = _field(fields[1], 0, 23)
    monthday, monthday_star = _field(fields[2], 1, 31)
    month, _ = _field(fields[3], 1, 12)
    weekday, weekday_star = _field(fields[4], 0, 7)
    weekday = {day % 7 for day in weekday}

    def join(values: set[int]) -> str:
        return ",".join(str(value) for value in sorted(values))

    base = f"FREQ=MINUTELY;BYSECOND=0;BYMINUTE={join(minute)};BYHOUR={join(hour)};BYMONTH={join(month)}"
    day_of_month = ";BYMONTHDAY=" + join(monthday)
    day_of_week = ";BYDAY=" + ",".join(_DAYS[value] for value in sorted(weekday))
    if not monthday_star and not weekday_star:
        return CronCalendar((base + day_of_month, base + day_of_week))
    return CronCalendar((base + day_of_month + day_of_week,))


async def next_fire(conn: oracledb.AsyncConnection, expression: str, timezone: str, after: datetime) -> datetime:
    """Ask Oracle Scheduler for the first occurrence after an instant, returning UTC."""
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("Schedule timezone must be an IANA timezone") from exc
    if after.tzinfo is None or after.utcoffset() is None:
        raise ValueError("Schedule reference time must include a timezone")
    calendar = parse_cron(expression)
    instant = after.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    candidates = []
    async with conn.cursor() as cursor:
        for calendar_expression in calendar.expressions:
            value = cursor.var(oracledb.DB_TYPE_VARCHAR, size=40)
            await cursor.execute(
                """
                DECLARE
                    next_run TIMESTAMP WITH TIME ZONE;
                BEGIN
                    DBMS_SCHEDULER.EVALUATE_CALENDAR_STRING(
                        :calendar,
                        FROM_TZ(TIMESTAMP '2000-01-01 00:00:00', :zone),
                        FROM_TZ(TO_TIMESTAMP(:instant, 'YYYY-MM-DD HH24:MI:SS.FF'), 'UTC'),
                        next_run
                    );
                    :result := TO_CHAR(next_run AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.FF6');
                END;
                """,
                {"calendar": calendar_expression, "zone": timezone, "instant": instant, "result": value},
            )
            raw = value.getvalue()
            if not raw:
                raise ValueError("Schedule does not have a future occurrence")
            candidates.append(datetime.strptime(raw, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=UTC))
    return min(candidates)
