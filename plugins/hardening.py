"""Per-connection SQLite limits for the public, anonymous Datasette instance.

sql_time_limit_ms can't stop a single expensive opcode: randomblob(1e9) or
zeroblob(1e9) allocates 1 GB in one VM step before the progress handler runs.
Capping string/blob length makes those fail instantly. The largest real cell
in my_database.db is ~5.5 KB (playoff_prediction_snapshots JSON).
"""

import sqlite3

import datasette.handle_exception
from datasette import hookimpl

# Datasette prints a ~60-line rich traceback (with locals: SQL + params) for
# every handled error, including each 400 "query took too long". Under abuse
# that is a log-volume amplifier. Real 500s still get traceback.print_exc().
# ponytail: module attribute patch; drop if Datasette makes this configurable.
datasette.handle_exception.rich = None

MAX_VALUE_BYTES = 100_000  # max string/blob/row size; also bounds 1000-row responses
MAX_SQL_BYTES = 20_000  # max SQL text length


@hookimpl
def prepare_connection(conn):
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_SQL_BYTES)
