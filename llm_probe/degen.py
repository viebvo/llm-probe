"""Spotting an answer that has gone into a loop while it streams, so the request can stop early.

A model with a broken setup (a too coarse KV cache, a wrong chat template, a tiny model at its limit) often repeats
the same few tokens until max_tokens or the time limit ends the request - minutes of waiting for nothing. Repeated
text compresses extremely well: the tail of normal prose, code or reasoning keeps at least about 15 % of its size
under zlib, a loop falls below 5 %. Two windows catch short loops ("2 2 2 ...") and long ones (a paragraph that
comes back again and again). Answer and reasoning are watched separately: a loop in either one stops the request.

Calibrated on the stored answers of the example runs: every answer below the limits was a real loop (number
loops, a repeated code line, a reasoning that kept coming back to the same sentences); the lowest normal answer
kept 15 % (3000 characters) and 16 % (8000 characters).
"""
from __future__ import annotations

import zlib

# (tail length in characters, compressed share below which the tail counts as a loop)
WINDOWS = ((3000, 0.06), (8000, 0.08))
STEP = 1000  # characters between two checks of one stream (a check of 8000 characters takes well below a millisecond)
KEEP = max(w for w, _ in WINDOWS)


def packed_share(text: str) -> float:
    """The share of its size that `text` keeps under zlib (1.0 for empty text)."""
    data = text.encode()
    return len(zlib.compress(data, 6)) / len(data) if data else 1.0


def looping(tail: str) -> bool:
    """True if the end of a text is a loop (see WINDOWS)."""
    return any(len(tail) >= size and packed_share(tail[-size:]) < limit for size, limit in WINDOWS)


class LoopWatch:
    """Fed with every streamed piece; feed() turns True once the answer or the reasoning loops."""

    def __init__(self) -> None:
        self._tail = {"answer": "", "reasoning": ""}
        self._due = {"answer": STEP, "reasoning": STEP}
        self._seen = {"answer": 0, "reasoning": 0}
        self.where = ""  # "answer" or "reasoning" once a loop was found

    def feed(self, content: str, think: str = "") -> bool:
        for key, part in (("answer", content), ("reasoning", think)):
            if not part:
                continue
            self._tail[key] = (self._tail[key] + part)[-KEEP:]
            self._seen[key] += len(part)
            if self._seen[key] >= self._due[key]:
                self._due[key] = self._seen[key] + STEP
                if looping(self._tail[key]):
                    self.where = key
                    return True
        return False
