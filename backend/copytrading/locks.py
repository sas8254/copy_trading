"""Postgres advisory locks: released by the database itself if a worker dies."""

from contextlib import contextmanager

from django.db import connection

ENGINE = 74201
PLACE_ORDER = 74202


@contextmanager
def try_lock(kind: int, obj_id: int = 0):
    """Yields True if the lock was free (and is now held), else False."""
    with connection.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s, %s)", [kind, obj_id])
        acquired = cur.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s, %s)", [kind, obj_id])
