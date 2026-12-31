"""Hand freed memory back to the system.

Python frees memory all day, but glibc keeps it in case it is wanted again. On
a 1 GB server the process crept from 58 MB to 123 MB over four days that way
(Nov 2026 audit), with nothing leaking.
"""

from __future__ import annotations

import ctypes
import gc


def release_free_memory() -> None:
    """Collect garbage and trim the heap. Does nothing outside Linux/glibc."""
    gc.collect()
    try:
        ctypes.CDLL(None).malloc_trim(0)
    except (AttributeError, OSError, TypeError):
        pass
