"""Minimal ULID generator (time-sortable 26-char ids) for run and attempt ids; no dependency."""

from __future__ import annotations

import os
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32
_TIME_CHARS, _RANDOM_BYTES, _BITS = 10, 10, 5  # due: allow-literal — ULID format: 48-bit ms + 80-bit random
_MS = 1000  # due: allow-literal — definitional
_BITS_PER_BYTE = 8  # due: allow-literal — definitional


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        value, rem = divmod(value, len(_ALPHABET))
        out.append(_ALPHABET[rem])
    return "".join(reversed(out))


def new_ulid(now: float | None = None) -> str:
    ms = int((time.time() if now is None else now) * _MS)
    rand = int.from_bytes(os.urandom(_RANDOM_BYTES), "big")
    return _encode(ms, _TIME_CHARS) + _encode(rand, _RANDOM_BYTES * _BITS_PER_BYTE // _BITS)
