"""roombook - bookings, prices, cancellations, invoices and reports for rentable meeting rooms.

The modules build on each other: timeutil (parsing, intervals) -> models -> rooms (the catalog) -> schedule (bookings
and conflicts) -> pricing / cancellation -> invoices / reports -> service (the facade an application uses).
"""

__version__ = "1.4.2"
