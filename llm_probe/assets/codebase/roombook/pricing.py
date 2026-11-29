"""Prices of bookings. All amounts are Decimal, rounded to cents (half up)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from .models import Customer, Room
from .timeutil import Interval, is_weekend

CENT = Decimal("0.01")
TAX_RATE = Decimal("0.19")
WEEKEND_SURCHARGE = Decimal("0.20")  # on Saturdays and Sundays
MEMBER_DISCOUNT = Decimal("0.10")
LONG_BOOKING_HOURS = Decimal(6)
LONG_BOOKING_DISCOUNT = Decimal("0.15")  # from LONG_BOOKING_HOURS billed hours on


def money(value: Decimal | int | str) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Quote:
    base: Decimal  # hourly rate x billed hours
    surcharge: Decimal
    discount: Decimal
    net: Decimal
    tax: Decimal
    total: Decimal

    def as_dict(self) -> dict[str, str]:
        return {k: str(v) for k, v in self.__dict__.items()}


def base_price(room: Room, interval: Interval) -> Decimal:
    return money(room.hourly_rate * interval.billed_hours)


def discount_rate(customer: Customer, interval: Interval) -> Decimal:
    """The discount that applies: the larger of the member and the long-booking discount (they do not add up)."""
    rates = [Decimal(0)]
    if customer.member:
        rates.append(MEMBER_DISCOUNT)
    if interval.billed_hours >= LONG_BOOKING_HOURS:
        rates.append(LONG_BOOKING_DISCOUNT)
    return max(rates)


def quote(room: Room, customer: Customer, interval: Interval) -> Quote:
    base = base_price(room, interval)
    surcharge = money(base * WEEKEND_SURCHARGE) if is_weekend(interval.start.date()) else money(0)
    discount = money((base + surcharge) * discount_rate(customer, interval))
    net = base + surcharge - discount
    tax = money(net * TAX_RATE)
    return Quote(base, surcharge, discount, net, tax, net + tax)
