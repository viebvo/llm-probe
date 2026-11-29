"""Bookings of the rooms: adding, moving and cancelling them without double bookings."""

from __future__ import annotations

import itertools
from datetime import date, datetime

from .errors import CapacityError, ConflictError, NotFoundError, ValidationError
from .models import Booking, BookingStatus
from .rooms import RoomCatalog
from .timeutil import Interval, day_bounds, format_datetime, within_opening_hours

MIN_SLOT_MINUTES = 30


class Schedule:
    def __init__(self, catalog: RoomCatalog) -> None:
        self._catalog = catalog
        self._bookings: dict[str, Booking] = {}
        self._ids = itertools.count(1)

    def _next_id(self) -> str:
        return f"B{next(self._ids):05d}"

    def _check(self, room_id: str, interval: Interval, attendees: int, ignore: str | None = None) -> None:
        """Raise if the room cannot be booked for that interval and that many people."""
        room = self._catalog.get(room_id)
        if not room.bookable:
            raise ValidationError(f"room {room_id} cannot be booked")
        if attendees < 1:
            raise ValidationError("a booking needs at least one attendee")
        if attendees > room.capacity:
            raise CapacityError(f"room {room_id} holds {room.capacity} people, not {attendees}")
        if not within_opening_hours(interval):
            raise ValidationError(f"{interval} is outside the opening hours")
        clash = self.conflicts(room_id, interval, ignore=ignore)
        if clash:
            raise ConflictError(f"room {room_id} is already booked at that time ({clash[0].id}, {clash[0].interval})")

    def add(self, room_id: str, customer_id: str, interval: Interval, attendees: int,
            created: datetime | None = None, note: str = "") -> Booking:
        self._check(room_id, interval, attendees)
        booking = Booking(self._next_id(), room_id, customer_id, interval, attendees, created=created, note=note)
        booking.history.append(f"booked {interval}")
        self._bookings[booking.id] = booking
        return booking

    def get(self, booking_id: str) -> Booking:
        try:
            return self._bookings[booking_id]
        except KeyError:
            raise NotFoundError(f"no booking {booking_id!r}") from None

    def conflicts(self, room_id: str, interval: Interval, ignore: str | None = None) -> list[Booking]:
        """The active bookings of the room that overlap the interval (except the booking `ignore`)."""
        return [b for b in self.for_room(room_id) if b.id != ignore and b.interval.overlaps(interval)]

    def move(self, booking_id: str, interval: Interval) -> Booking:
        """Give an active booking a new time in the same room."""
        booking = self.get(booking_id)
        if not booking.active:
            raise ValidationError(f"booking {booking_id} is cancelled")
        self._check(booking.room_id, interval, booking.attendees, ignore=booking_id)
        booking.history.append(f"moved from {booking.interval} to {interval}")
        booking.interval = interval
        return booking

    def cancel(self, booking_id: str, when: datetime) -> Booking:
        booking = self.get(booking_id)
        if not booking.active:
            raise ValidationError(f"booking {booking_id} is cancelled already")
        booking.status = BookingStatus.CANCELLED
        booking.cancelled_at = when
        booking.history.append(f"cancelled at {format_datetime(when)}")
        return booking

    def for_room(self, room_id: str, active_only: bool = True) -> list[Booking]:
        found = [b for b in self._bookings.values() if b.room_id == room_id and (b.active or not active_only)]
        return sorted(found, key=lambda b: b.interval.start)

    def for_customer(self, customer_id: str, active_only: bool = True) -> list[Booking]:
        found = [b for b in self._bookings.values() if b.customer_id == customer_id and (b.active or not active_only)]
        return sorted(found, key=lambda b: b.interval.start)

    def on_day(self, day: date) -> list[Booking]:
        """The active bookings of all rooms on that day, by start time."""
        found = [b for b in self._bookings.values() if b.active and b.interval.on_day(day)]
        return sorted(found, key=lambda b: (b.interval.start, b.room_id))

    def all(self, active_only: bool = True) -> list[Booking]:
        return sorted((b for b in self._bookings.values() if b.active or not active_only), key=lambda b: b.id)

    def free_slots(self, room_id: str, day: date, min_minutes: int = MIN_SLOT_MINUTES) -> list[Interval]:
        """The times of the day in which the room is free, each at least min_minutes long."""
        self._catalog.get(room_id)
        bounds = day_bounds(day)
        cursor = bounds.start
        slots: list[Interval] = []
        for booking in self.for_room(room_id):
            if not booking.interval.on_day(day):
                continue
            start = booking.interval.start
            if start > cursor and (start - cursor).total_seconds() >= min_minutes * 60:
                slots.append(Interval(cursor, start))
            cursor = max(cursor, booking.interval.end)
        if (bounds.end - cursor).total_seconds() >= min_minutes * 60:
            slots.append(Interval(cursor, bounds.end))
        return slots
