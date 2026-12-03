from __future__ import annotations

import contextlib
import math
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from typing import Any, Iterator


@dataclass(frozen=True, slots=True)
class DatabaseIdentityContext:
    subject_id: str = ""
    tenant_id: str = ""
    role: str = "anonymous"
    request_id: str = ""
    session_id: str = ""
    configuration_admin: bool = False
    oidc_registry_read: bool = False
    oidc_identity_authority: str = ""


CURRENT_DATABASE_IDENTITY: ContextVar[DatabaseIdentityContext] = ContextVar(
    "baloot_database_identity", default=DatabaseIdentityContext()
)
DATABASE_DEADLINE: ContextVar[float | None] = ContextVar("baloot_database_deadline", default=None)


class DatabaseUnavailable(RuntimeError):
    """The database operation could not complete within its request budget."""


def database_timeout(default: float) -> float:
    deadline = DATABASE_DEADLINE.get()
    if deadline is None:
        return default
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise DatabaseUnavailable("Database deadline expired")
    return min(default, remaining)


@contextlib.contextmanager
def postgres_connection(
    pool: Any, *, timeout: float | None = None, statement_timeout: float | None = None,
) -> Iterator[Any]:
    if DATABASE_DEADLINE.get() is None:
        connection_context = pool.connection() if timeout is None else pool.connection(timeout=timeout)
        with connection_context as connection:
            if statement_timeout is not None:
                connection.execute(
                    "SELECT set_config('statement_timeout', %s, true)", (str(math.ceil(statement_timeout * 1000)),),
                )
            yield connection
        return

    from psycopg import Error
    from psycopg_pool import PoolTimeout

    try:
        with pool.connection(timeout=database_timeout(timeout or math.inf)) as connection:
            remaining = database_timeout(math.inf)
            if connection.info.server_version >= 170000:
                connection.execute(
                    "SELECT set_config('transaction_timeout', %s, true)", (str(math.ceil(remaining * 1000)),),
                )
            milliseconds = math.ceil(database_timeout(statement_timeout or math.inf) * 1000)
            connection.execute("SELECT set_config('statement_timeout', %s, true)", (str(milliseconds),))
            yield connection
            database_timeout(math.inf)
    except (Error, PoolTimeout) as exc:
        raise DatabaseUnavailable("Database operation unavailable") from exc


def apply_postgres_identity_context(connection: Any, context: DatabaseIdentityContext | None = None) -> None:
    selected = context or CURRENT_DATABASE_IDENTITY.get()
    values = {
        "app.subject_id": selected.subject_id, "app.tenant_id": selected.tenant_id,
        "app.role": selected.role, "app.request_id": selected.request_id,
        "app.session_id": selected.session_id, "baloot.subject_id": selected.subject_id,
        "app.configuration_admin": "on" if selected.configuration_admin else "",
        "app.oidc_registry_read": "on" if selected.oidc_registry_read else "",
        "app.oidc_identity_authority": selected.oidc_identity_authority,
    }
    for key, value in values.items():
        connection.execute("SELECT set_config(%s,%s,true)", (key, str(value or "")))


@contextlib.contextmanager
def contextual_connection(
    pool: Any, context: DatabaseIdentityContext | None = None
) -> Iterator[Any]:
    with postgres_connection(pool) as connection:
        apply_postgres_identity_context(connection, context)
        yield connection
