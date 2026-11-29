"""The exceptions of roombook. Every error the package reports is one of these, so callers can catch RoombookError."""

from __future__ import annotations


class RoombookError(Exception):
    """Base class of all errors raised by roombook."""


class ValidationError(RoombookError):
    """Input that is malformed or not allowed (a bad date, an interval outside the opening hours, ...)."""


class CapacityError(ValidationError):
    """More attendees than the room holds."""


class NotFoundError(RoombookError):
    """A room, customer or booking id that does not exist."""


class ConflictError(RoombookError):
    """The request clashes with existing data (a double booking, a duplicate id)."""
