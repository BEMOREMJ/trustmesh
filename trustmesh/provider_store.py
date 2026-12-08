"""PostgreSQL transactions for the hosted quote and report tables."""

from contextlib import contextmanager
from dataclasses import dataclass, field

@dataclass(frozen=True)
class PostgresProviderStore:
    dsn: str = field(repr=False)

    def require_available(self) -> None:
        import psycopg

        try:
            with psycopg.connect(self.dsn, connect_timeout=5, options="-c statement_timeout=5000") as connection:
                connection.execute("SELECT 1 FROM provider_settlements LIMIT 1")
        except psycopg.Error:
            raise RuntimeError("paid routes require reachable provider storage") from None

    @contextmanager
    def transaction(self):
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(
            self.dsn, row_factory=dict_row, connect_timeout=5,
            options="-c lock_timeout=5000 -c statement_timeout=5000",
        ) as connection:
            # Match SQLite's BEGIN IMMEDIATE semantics for this single-provider
            # demo, including the multi-statement receipt and replay checks.
            connection.execute("SELECT pg_advisory_xact_lock(4538716367183632946)")
            yield ProviderTransaction(connection)


class ProviderTransaction:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement: str, parameters: tuple = ()):
        # Provider SQL is static and uses '?' only for parameter placeholders.
        return self.connection.execute(statement.replace("?", "%s"), parameters)
