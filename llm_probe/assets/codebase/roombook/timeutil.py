"""Time helpers: parsing and formatting, half-open intervals, opening hours."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Iterator

from .errors import ValidationError

DATE_FORMAT = "%Y-%m-%d"
DATETIME_FORMAT = "%Y-%m-%d %H:%M"
OPENING = time(7, 0)  # rooms can be booked from 07:00 ...
CLOSING = time(22, 0)  # ... until 22:00 on the same day
BILLING_STEP = 15  # minutes; a started step is billed in full


def parse_date(text: str) -> date:
    """'YYYY-MM-DD' as a date."""
    try:
        return datetime.strptime(text.strip(), DATE_FORMAT).date()
    except (ValueError, AttributeError) as e:
        raise ValidationError(f"not a date: {text!r}") from e


def parse_datetime(text: str) -> datetime:
    """'YYYY-MM-DD HH:MM' or 'YYYY-MM-DDTHH:MM' as a naive datetime (seconds are not accepted)."""
    if not isinstance(text, str):
        raise ValidationError(f"not a date and time: {text!r}")
    value = text.strip().replace("T", " ", 1)
    try:
        return datetime.strptime(value, DATETIME_FORMAT)
    except ValueError as e:
        raise ValidationError(f"not a date and time: {text!r}") from e


def format_datetime(value: datetime) -> str:
    return value.strftime(DATETIME_FORMAT)


def format_minutes(minutes: int) -> str:
    """90 -> '1:30 h'."""
    return f"{minutes // 60}:{minutes % 60:02d} h"


@dataclass(frozen=True)
class Interval:
    """A span of time from start (inclusive) to end (exclusive)."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.start, datetime) or not isinstance(self.end, datetime):
            raise ValidationError("an interval needs two datetimes")
        if self.end <= self.start:
            raise ValidationError("an interval must end after it starts")

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)

    @property
    def billed_hours(self) -> Decimal:
        """The duration in hours, rounded up to whole billing steps."""
        steps = -(-self.minutes // BILLING_STEP)
        return Decimal(steps * BILLING_STEP) / Decimal(60)

    def overlaps(self, other: Interval) -> bool:
        """True if the two intervals share any time."""
        return self.start <= other.end and other.start <= self.end

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment < self.end

    def shifted(self, delta: timedelta) -> Interval:
        return Interval(self.start + delta, self.end + delta)

    def extended(self, minutes: int) -> Interval:
        """The interval with its end moved by `minutes` (negative values shorten it)."""
        return Interval(self.start, self.end + timedelta(minutes=minutes))

    def on_day(self, day: date) -> bool:
        return self.start.date() <= day <= (self.end - timedelta(microseconds=1)).date()

    def __str__(self) -> str:
        if self.start.date() == self.end.date():
            return f"{format_datetime(self.start)}-{self.end:%H:%M}"
        return f"{format_datetime(self.start)} - {format_datetime(self.end)}"


def day_bounds(day: date) -> Interval:
    """The opening hours of a day as an interval."""
    return Interval(datetime.combine(day, OPENING), datetime.combine(day, CLOSING))


def within_opening_hours(interval: Interval) -> bool:
    """The interval lies on one day, inside the opening hours."""
    bounds = day_bounds(interval.start.date())
    return bounds.start <= interval.start and interval.end <= bounds.end


def opening_minutes() -> int:
    return day_bounds(date(2000, 1, 3)).minutes


def daterange(first: date, last: date) -> Iterator[date]:
    """Every day from first to last, both included."""
    if last < first:
        raise ValidationError("the range ends before it starts")
    day = first
    while day <= last:
        yield day
        day += timedelta(days=1)


def is_weekend(day: date) -> bool:
    return day.weekday() >= 5
