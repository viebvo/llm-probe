"""The data of roombook: rooms, customers and bookings."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import Enum

from .errors import ValidationError
from .timeutil import Interval

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


def check_id(value: str, what: str) -> str:
    if not isinstance(value, str) or not _ID.match(value):
        raise ValidationError(f"invalid {what} id: {value!r}")
    return value


def to_decimal(value: object, what: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as e:
        raise ValidationError(f"{what} is not a number: {value!r}") from e
    if not result.is_finite():
        raise ValidationError(f"{what} is not a number: {value!r}")
    return result


class BookingStatus(str, Enum):
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"


@dataclass
class Room:
    id: str
    name: str
    capacity: int
    hourly_rate: Decimal
    amenities: frozenset[str] = frozenset()
    bookable: bool = True

    def __post_init__(self) -> None:
        check_id(self.id, "room")
        if not self.name or not self.name.strip():
            raise ValidationError("a room needs a name")
        if not isinstance(self.capacity, int) or self.capacity < 1:
            raise ValidationError(f"invalid capacity for room {self.id}: {self.capacity!r}")
        self.hourly_rate = to_decimal(self.hourly_rate, "hourly rate")
        if self.hourly_rate < 0:
            raise ValidationError("the hourly rate cannot be negative")
        self.amenities = frozenset(a.strip().lower() for a in self.amenities if a.strip())

    def has(self, *amenities: str) -> bool:
        return all(a.lower() in self.amenities for a in amenities)


@dataclass
class Customer:
    id: str
    name: str
    email: str
    member: bool = False

    def __post_init__(self) -> None:
        check_id(self.id, "customer")
        if not self.name or not self.name.strip():
            raise ValidationError("a customer needs a name")
        if not _EMAIL.match(self.email or ""):
            raise ValidationError(f"invalid e-mail address: {self.email!r}")


@dataclass
class Booking:
    id: str
    room_id: str
    customer_id: str
    interval: Interval
    attendees: int
    status: BookingStatus = BookingStatus.CONFIRMED
    created: datetime | None = None
    cancelled_at: datetime | None = None
    note: str = ""
    history: list[str] = field(default_factory=list)  # what happened to the booking, oldest first

    @property
    def active(self) -> bool:
        return self.status is BookingStatus.CONFIRMED
