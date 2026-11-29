"""Invoices: the charges of a customer as lines with a total."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from .models import Booking, Customer, Room
from .pricing import Quote, money
from .timeutil import format_minutes

LINE_WIDTH = 60


@dataclass(frozen=True)
class InvoiceLine:
    description: str
    amount: Decimal  # gross
    booking_id: str = ""


@dataclass
class Invoice:
    number: str
    customer: Customer
    issued: date
    lines: list[InvoiceLine] = field(default_factory=list)

    @property
    def total(self) -> Decimal:
        return money(sum((line.amount for line in self.lines), Decimal(0)))


def booking_line(room: Room, booking: Booking, price: Quote) -> InvoiceLine:
    text = f"{room.name}, {booking.interval} ({format_minutes(booking.interval.minutes)})"
    return InvoiceLine(text, price.total, booking.id)


def cancellation_line(room: Room, booking: Booking, fee: Decimal) -> InvoiceLine:
    return InvoiceLine(f"Cancellation fee: {room.name}, {booking.interval}", money(fee), booking.id)


def invoice_number(sequence: int, year: int) -> str:
    return f"INV-{year}-{sequence:04d}"


def render_invoice(invoice: Invoice) -> str:
    """The invoice as plain text, amounts right-aligned."""
    head = [f"Invoice {invoice.number}", f"Date: {invoice.issued.isoformat()}",
            f"Customer: {invoice.customer.name} <{invoice.customer.email}>", ""]
    body = []
    for line in invoice.lines:
        amount = f"{line.amount:.2f}"
        text = line.description[: LINE_WIDTH - len(amount) - 1]
        body.append(f"{text:<{LINE_WIDTH - len(amount)}}{amount}")
    total = f"{invoice.total:.2f}"
    foot = ["-" * LINE_WIDTH, f"{'Total':<{LINE_WIDTH - len(total)}}{total}"]
    return "\n".join(head + body + foot)
