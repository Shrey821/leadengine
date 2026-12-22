"""Flow ids: 'fl_' + a 26-character ULID (Crockford base32), stdlib only.

48 bits of millisecond time + 80 random bits. Within one millisecond (or if the wall clock steps back)
the random part is incremented, so ids made by this process are strictly increasing and never repeat.
The real wall clock is used on purpose (not the fake clock): ids must stay unique even when the demo
rewinds time."""
from __future__ import annotations

import os
import threading
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_lock = threading.Lock()
_last_ms = -1
_last_rand = 0


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(out))


def new_ulid() -> str:
    global _last_ms, _last_rand
    with _lock:
        ms = time.time_ns() // 1_000_000
        if ms <= _last_ms:
            ms = _last_ms
            _last_rand += 1
            if _last_rand >= 1 << 80:      # overflow inside one millisecond: borrow the next one
                ms += 1
                _last_rand = int.from_bytes(os.urandom(10), "big") >> 1
        else:
            _last_rand = int.from_bytes(os.urandom(10), "big") >> 1   # headroom for increments
        _last_ms = ms
        return _encode(ms, 10) + _encode(_last_rand, 16)


def new_flow_id() -> str:
    return "fl_" + new_ulid()


def is_flow_id(value: str) -> bool:
    return (isinstance(value, str) and len(value) == 29 and value.startswith("fl_")
            and all(ch in _ALPHABET for ch in value[3:]))
