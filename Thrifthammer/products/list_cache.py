"""The counter that expires every cached product-list page at once."""

import time

from django.core.cache import cache

GENERATION_KEY = 'product_list_generation'


def bump_list_generation():
    """
    Move the counter on, so list pages cached under the old number are no longer served.

    Never uses cache.incr(): the database cache throws out old entries when it is full, and
    incr() raises ValueError when its key has just gone, which crashed a whole price run.
    A missing counter restarts from the clock, a number no cached page can already carry.
    """
    current = cache.get(GENERATION_KEY)
    cache.set(GENERATION_KEY, int(time.time()) if current is None else current + 1, timeout=None)
