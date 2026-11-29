"""Reports for the staff: occupancy of the rooms and revenue."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Iterable

from .pricing import money
from .rooms import RoomCatalog
from .schedule import Schedule


@dataclass(frozen=True)
class OccupancyRow:
    room_id: str
    room_name: str
    bookings: int
    booked_minutes: int


def occupancy(schedule: Schedule, catalog: RoomCatalog, day: date) -> list[OccupancyRow]:
    """For every room (by id): the number of active bookings on that day and how long it is booked."""
    rows = []
    for room in catalog.all():
        todays = [b for b in schedule.for_room(room.id) if b.interval.on_day(day)]
        rows.append(OccupancyRow(room.id, room.name, len(todays), sum(b.interval.minutes for b in todays)))
    return rows


def occupancy_report(schedule: Schedule, catalog: RoomCatalog, day: date) -> str:
    lines = [f"Occupancy {day.isoformat()}", f"{'Room':<20} {'Bookings':>8} {'Hours':>6}"]
    for row in occupancy(schedule, catalog, day):
        lines.append(f"{row.room_name[:20]:<20} {row.bookings:>8} {row.booked_minutes / 60:>6.1f}")
    return "\n".join(lines)


def revenue_by_month(entries: Iterable[tuple[date, Decimal]]) -> dict[str, Decimal]:
    """{'YYYY-MM': sum} of (day, amount) pairs, months in order."""
    sums: dict[str, Decimal] = defaultdict(Decimal)
    for day, amount in entries:
        sums[f"{day.year:04d}-{day.month:02d}"] += amount
    return {month: money(sums[month]) for month in sorted(sums)}


def revenue_report(entries: Iterable[tuple[date, Decimal]]) -> str:
    months = revenue_by_month(entries)
    lines = ["Revenue"] + [f"{month}  {amount:>10.2f}" for month, amount in months.items()]
    lines.append(f"{'total':<7}  {sum(months.values(), Decimal(0)):>10.2f}")
    return "\n".join(lines)


def top_customers(schedule: Schedule, n: int = 3) -> list[tuple[str, int]]:
    """The n customers with the most booked minutes (active bookings): [(customer id, minutes), ...]."""
    minutes: dict[str, int] = defaultdict(int)
    for booking in schedule.all():
        minutes[booking.customer_id] += booking.interval.minutes
    return sorted(minutes.items(), key=lambda item: (-item[1], item[0]))[:n]
