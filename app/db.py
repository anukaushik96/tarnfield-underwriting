"""Postgres access. Plain SQL, one short connection per piece of work, which suits Vercel."""
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import config


@contextmanager
def connect():
    # prepare_threshold=None: Supabase's shared connection pool does not support prepared statements.
    with psycopg.connect(config.DATABASE_URL, row_factory=dict_row, prepare_threshold=None) as conn:
        yield conn      # commits when the block ends, rolls back on an error


def set_up():
    """Creates the tables if they aren't there, and the stand-in policy system's old records."""
    with connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(41)")
        if c.execute("SELECT to_regclass('public.policy_record') AS t").fetchone()["t"]:
            return
        c.execute((Path(__file__).parent / "schema.sql").read_text())
        from . import policy_system
        policy_system.add_old_records(c)


def one(c, sql, *args):
    return c.execute(sql, args).fetchone()


def many(c, sql, *args):
    return c.execute(sql, args).fetchall()


def insert(c, table, **values):
    columns = ", ".join(values)
    marks = ", ".join(["%s"] * len(values))
    args = [Jsonb(v) if isinstance(v, (dict, list)) else v for v in values.values()]
    return c.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks}) RETURNING *", args).fetchone()


def update(c, table, row_id, **values):
    sets = ", ".join(f"{k} = %s" for k in values)
    args = [Jsonb(v) if isinstance(v, (dict, list)) else v for v in values.values()]
    c.execute(f"UPDATE {table} SET {sets} WHERE id = %s", [*args, row_id])


def log(c, submission_id, who, actor, did, received="", passed_on="", **data):
    """Adds one line to the submission's timeline. The database refuses to change it later."""
    insert(c, "event", submission_id=submission_id, who=who, actor=actor, did=did,
           received=received, passed_on=passed_on, data=data)
