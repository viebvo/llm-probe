"""The facade an application uses: customers, bookings with prices, cancellations, invoices and reports."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Callable

from .cancellation import cancellation_fee
from .errors import ConflictError, NotFoundError, ValidationError
from .invoices import Invoice, InvoiceLine, booking_line, cancellation_line, invoice_number
from .models import Booking, Customer
from .pricing import Quote, quote
from .reports import occupancy_report
from .rooms import RoomCatalog
from .schedule import Schedule
from .timeutil import Interval, parse_datetime


class BookingService:
    def __init__(self, catalog: RoomCatalog | None = None, clock: Callable[[], datetime] = datetime.now) -> None:
        self.catalog = catalog or RoomCatalog()
        self.schedule = Schedule(self.catalog)
        self.customers: dict[str, Customer] = {}
        self._clock = clock
        self._quotes: dict[str, Quote] = {}
        self._charges: list[tuple[str, date, InvoiceLine]] = []  # (customer id, day, line), not yet invoiced
        self._invoices = 0

    def register_customer(self, customer_id: str, name: str, email: str, member: bool = False) -> Customer:
        if customer_id in self.customers:
            raise ConflictError(f"customer {customer_id} exists already")
        customer = Customer(customer_id, name, email, member)
        self.customers[customer_id] = customer
        return customer

    def customer(self, customer_id: str) -> Customer:
        try:
            return self.customers[customer_id]
        except KeyError:
            raise NotFoundError(f"no customer {customer_id!r}") from None

    def _interval(self, start: str, end: str) -> Interval:
        interval = Interval(parse_datetime(start), parse_datetime(end))
        if interval.start < self._clock():
            raise ValidationError("bookings cannot start in the past")
        return interval

    def book(self, room_id: str, customer_id: str, start: str, end: str, attendees: int,
             note: str = "") -> tuple[Booking, Quote]:
        """Book a room ('YYYY-MM-DD HH:MM' times); returns the booking and its price."""
        customer = self.customer(customer_id)
        interval = self._interval(start, end)
        booking = self.schedule.add(room_id, customer_id, interval, attendees, created=self._clock(), note=note)
        price = quote(self.catalog.get(room_id), customer, interval)
        self._quotes[booking.id] = price
        self._charge(booking, booking_line(self.catalog.get(room_id), booking, price))
        return booking, price

    def move(self, booking_id: str, start: str, end: str) -> tuple[Booking, Quote]:
        """Give a booking a new time; it is priced again."""
        booking = self.schedule.move(booking_id, self._interval(start, end))
        price = quote(self.catalog.get(booking.room_id), self.customer(booking.customer_id), booking.interval)
        self._quotes[booking.id] = price
        self._drop_charges(booking.id)
        self._charge(booking, booking_line(self.catalog.get(booking.room_id), booking, price))
        return booking, price

    def cancel(self, booking_id: str) -> Decimal:
        """Cancel a booking; returns the fee (0 if it is free)."""
        when = self._clock()
        booking = self.schedule.cancel(booking_id, when)
        fee = cancellation_fee(self._quotes[booking_id].total, booking, when)
        self._drop_charges(booking_id)
        if fee > 0:
            self._charge(booking, cancellation_line(self.catalog.get(booking.room_id), booking, fee))
        return fee

    def price(self, booking_id: str) -> Quote:
        self.schedule.get(booking_id)
        return self._quotes[booking_id]

    def _charge(self, booking: Booking, line: InvoiceLine) -> None:
        self._charges.append((booking.customer_id, booking.interval.start.date(), line))

    def _drop_charges(self, booking_id: str) -> None:
        self._charges = [c for c in self._charges if c[2].booking_id != booking_id]

    def open_charges(self, customer_id: str) -> list[InvoiceLine]:
        return [line for cid, _, line in self._charges if cid == customer_id]

    def invoice(self, customer_id: str) -> Invoice:
        """An invoice of all open charges of the customer; they are no longer open afterwards."""
        customer = self.customer(customer_id)
        lines = self.open_charges(customer_id)
        if not lines:
            raise ValidationError(f"customer {customer_id} has nothing to invoice")
        today = self._clock().date()
        self._invoices += 1
        self._charges = [c for c in self._charges if c[0] != customer_id]
        return Invoice(invoice_number(self._invoices, today.year), customer, today, lines)

    def revenue(self) -> list[tuple[date, Decimal]]:
        """(day, amount) of all open charges, for reports.revenue_report."""
        return [(day, line.amount) for _, day, line in self._charges]

    def daily_report(self, day: date) -> str:
        return occupancy_report(self.schedule, self.catalog, day)
