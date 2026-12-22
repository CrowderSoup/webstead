import uuid
from contextlib import contextmanager

from django.core.cache import cache


@contextmanager
def only_one(name: str, *, seconds: int):
    """Yield something true if no other run holds ``name``, else False.

    A lock in the cache: PgBouncer's transaction pool rules out Postgres's
    session locks. It lapses after ``seconds`` if a worker dies holding it.
    A long run can call what it was given to start those seconds again.
    """
    key, token = f"collector-lock:{name}", uuid.uuid4().hex
    if not cache.add(key, token, timeout=seconds):
        yield False
        return
    try:
        yield lambda: cache.touch(key, seconds)
    finally:
        if cache.get(key) == token:
            cache.delete(key)
