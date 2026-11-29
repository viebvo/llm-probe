"""The room catalog: which rooms exist and which of them fit a request."""

from __future__ import annotations

from typing import Iterable

from .errors import ConflictError, NotFoundError
from .models import Room


class RoomCatalog:
    def __init__(self, rooms: Iterable[Room] = ()) -> None:
        self._rooms: dict[str, Room] = {}
        for room in rooms:
            self.add(room)

    def add(self, room: Room) -> Room:
        if room.id in self._rooms:
            raise ConflictError(f"room {room.id} exists already")
        self._rooms[room.id] = room
        return room

    def get(self, room_id: str) -> Room:
        try:
            return self._rooms[room_id]
        except KeyError:
            raise NotFoundError(f"no room {room_id!r}") from None

    def remove(self, room_id: str) -> Room:
        room = self.get(room_id)
        del self._rooms[room_id]
        return room

    def all(self) -> list[Room]:
        """All rooms, sorted by id."""
        return sorted(self._rooms.values(), key=lambda r: r.id)

    def find(self, attendees: int = 1, amenities: Iterable[str] = ()) -> list[Room]:
        """Bookable rooms for that many people with all the amenities, smallest and cheapest first."""
        wanted = [a.lower() for a in amenities]
        fits = [r for r in self._rooms.values() if r.bookable and r.capacity >= attendees and r.has(*wanted)]
        return sorted(fits, key=lambda r: (r.capacity, r.hourly_rate, r.id))

    def __len__(self) -> int:
        return len(self._rooms)

    def __contains__(self, room_id: object) -> bool:
        return room_id in self._rooms
