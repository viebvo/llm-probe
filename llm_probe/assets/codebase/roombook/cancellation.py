"""Cancellation fees: the earlier a booking is cancelled, the less of its price is charged."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from .errors import ValidationError
from .models import Booking
from .pricing import money


@dataclass(frozen=True)
class FeeTier:
    min_hours_before: int  # the tier applies if the booking is cancelled at least this long before it starts
    share: Decimal  # the part of the booking's total that is charged


DEFAULT_TIERS: tuple[FeeTier, ...] = (
    FeeTier(168, Decimal("0")),  # 7 days or more: free
    FeeTier(48, Decimal("0.25")),
    FeeTier(24, Decimal("0.5")),
    FeeTier(0, Decimal("1")),
)


def hours_before(booking: Booking, when: datetime) -> float:
    """How many hours before the start of the booking `when` is (negative once it has started)."""
    return (booking.interval.start - when).total_seconds() / 3600


def fee_share(booking: Booking, when: datetime, tiers: tuple[FeeTier, ...] = DEFAULT_TIERS) -> Decimal:
    """The share of the price charged for cancelling at `when`; a booking that has started is charged in full."""
    if not tiers:
        raise ValidationError("no cancellation tiers")
    hours = hours_before(booking, when)
    for tier in sorted(tiers, key=lambda t: t.min_hours_before, reverse=True):
        if hours >= tier.min_hours_before:
            return tier.share
    return Decimal("1")


def cancellation_fee(total: Decimal, booking: Booking, when: datetime,
                     tiers: tuple[FeeTier, ...] = DEFAULT_TIERS) -> Decimal:
    return money(total * fee_share(booking, when, tiers))


def _ahead(hours: int) -> str:
    if hours == 0:
        return "later"
    if hours % 24 == 0:
        days = hours // 24
        return f"at least {days} day{'s' if days != 1 else ''} before"
    return f"at least {hours} hours before"


def describe_policy(tiers: tuple[FeeTier, ...] = DEFAULT_TIERS) -> list[str]:
    """The policy as lines for customers, earliest tier first: 'at least 7 days before: free', ..."""
    lines = []
    for tier in sorted(tiers, key=lambda t: t.min_hours_before, reverse=True):
        share = "free" if tier.share == 0 else f"{(tier.share * 100).normalize():f} %"
        lines.append(f"{_ahead(tier.min_hours_before)}: {share}")
    return lines
