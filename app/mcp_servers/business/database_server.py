"""Databases MCP server: the local SQL Server, Neon (Postgres) and SQLite files.

Connections: `sqlserver` (instances found in the registry, Windows authentication over the
ODBC driver), `neon` (AUTOPILOT_DATABASE_URL) and `sqlite:<path>` (a file inside the
workspace). `query` only runs read-only SQL, enforced twice: the statement is validated
and the session cannot write (SQL Server transaction rolled back, Postgres read-only,
SQLite opened read-only). `execute` runs anything and always needs approval.
"""

import os
import re
import sqlite3
import subprocess
from typing import Any

import psutil
import psycopg
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.core.module_config import module_value
from backend.core.settings import DATABASE_URL_ENV
from mcp_servers.shared.common import NO_WINDOW, confine, setup_server_logging

try:
    import winreg
except ImportError:  # SQL Server discovery is Windows-only; Neon and SQLite work anywhere
    winreg = None

try:
    import pyodbc
except ImportError:  # SQL Server needs the ODBC driver and pyodbc
    pyodbc = None

SQLSERVER_ENV = "AUTOPILOT_SQLSERVER"
"""Env var with the SQL Server to connect to (default: the first local instance found in the registry)."""

logger = setup_server_logging("databases")

DB_ERRORS: tuple[type[Exception], ...] = (psycopg.Error, sqlite3.Error) + ((pyodbc.Error,) if pyodbc is not None else ())
"""Driver errors a query can raise (pyodbc only when installed)."""

READ = ToolAnnotations(read_only_hint=True)
"""Annotation of tools that only read."""

REVERSIBLE_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Starting the local SQL Server service (Windows asks for elevation; it can be stopped again)."""

DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)
"""Statements that change data or schema (policy: approval)."""

MAX_ROWS = module_value("database_server", "max_rows")
"""Upper bound of rows returned by one query."""

CELL_CHARS = module_value("database_server", "cell_chars")
"""Cells longer than this are truncated in results."""

CONNECT_TIMEOUT_SECONDS = module_value("database_server", "connect_timeout_seconds")
"""Timeout to open a database connection."""

SQLSERVER_DRIVERS = tuple(module_value("database_server", "sqlserver_drivers"))
"""ODBC drivers tried in order for SQL Server."""

READ_PREFIXES = ("select", "with", "explain", "show", "values", "table")
"""First keyword of statements `query` accepts."""

WRITE_KEYWORDS = re.compile(
    r"\b(insert|update|delete|merge|upsert|drop|alter|create|truncate|exec|execute|call|grant|revoke|deny|into|attach|detach|"
    r"vacuum|reindex|backup|restore|dbcc|kill|shutdown|bulk|openrowset|opendatasource|openquery|copy|lock|set|use|declare|"
    r"xp_\w+|sp_\w+)\b",
    re.IGNORECASE,
)
"""Keywords that disqualify a statement from read-only `query`."""

SAFE_NAME = re.compile(r"^[\w\-\. ]{1,128}$")
"""Database, schema and table names accepted in generated SQL."""

server = MCPServer("databases", instructions="The user's databases: local SQL Server, Neon (Postgres) and SQLite files.")


def strip_sql(sql: str) -> str:
    """Remove comments and string literals so keyword checks only see SQL code."""
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"'(?:''|[^'])*'", "''", sql)
    return re.sub(r'"(?:""|[^"])*"', '""', sql)


def is_read_only_sql(sql: str) -> bool:
    """True for a single SELECT-like statement without write keywords."""
    code = strip_sql(sql).strip().rstrip(";").strip()
    if not code or ";" in code:
        return False
    if not code.lower().startswith(READ_PREFIXES):
        return False
    return not WRITE_KEYWORDS.search(code)


def _safe_name(name: str) -> str:
    """Validate a database/schema/table name before it goes into generated SQL."""
    if not SAFE_NAME.match(name or ""):
        raise ToolError(f"Nombre no válido: {name!r}")
    return name


def sqlserver_instances() -> list[dict[str, str]]:
    """Return local SQL Server instances with their ODBC server name and service status."""
    instances: list[dict[str, str]] = []
    if winreg is None:
        logger.info("SQL Server discovery skipped: not on Windows")
        return instances
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Microsoft SQL Server\Instance Names\SQL") as key:
            for index in range(winreg.QueryInfoKey(key)[1]):
                name, _value, _type = winreg.EnumValue(key, index)
                service = "MSSQLSERVER" if name == "MSSQLSERVER" else f"MSSQL${name}"
                try:
                    status = psutil.win_service_get(service).status()
                except (psutil.Error, OSError) as exc:
                    logger.warning("Service %s status unknown: %s", service, exc)
                    status = "desconocido"
                server_name = "localhost" if name == "MSSQLSERVER" else f"localhost\\{name}"
                instances.append({"instance": name, "server": server_name, "service": service, "status": status})
    except OSError:
        logger.info("No SQL Server instances in the registry")
    return instances


def _sqlserver_driver() -> str:
    """Return the best installed SQL Server ODBC driver."""
    if pyodbc is None:
        raise ToolError("SQL Server necesita pyodbc y el driver ODBC de Microsoft en este equipo.")
    installed = set(pyodbc.drivers())
    for driver in SQLSERVER_DRIVERS:
        if driver in installed:
            return driver
    raise ToolError("No hay driver ODBC de SQL Server instalado.")


def _sqlserver(database: str = "") -> Any:
    """Open a Windows-authenticated connection to the local SQL Server (autocommit off)."""
    server_name = os.getenv(SQLSERVER_ENV, "").strip() or (sqlserver_instances() or [{"server": "localhost"}])[0]["server"]
    parts = [f"DRIVER={{{_sqlserver_driver()}}}", f"SERVER={server_name}", "Trusted_Connection=yes", "TrustServerCertificate=yes"]
    if database:
        parts.append(f"DATABASE={_safe_name(database)}")
    try:
        return pyodbc.connect(";".join(parts), timeout=CONNECT_TIMEOUT_SECONDS, autocommit=False)
    except pyodbc.Error as exc:
        stopped = [i for i in sqlserver_instances() if i["status"] != "running"]
        hint = f" El servicio {stopped[0]['service']} está {stopped[0]['status']}: usa start_sql_server." if stopped else ""
        logger.error("SQL Server connection failed: %s", exc)
        raise ToolError(f"No pude conectar a SQL Server ({server_name}).{hint}") from exc


def connect_sqlserver(database: str = "") -> Any:
    """Windows-authenticated local SQL Server connection for other servers (documents' reconciliation sources).

    Raises:
        ToolError: pyodbc/driver missing or the server is unreachable.
    """
    return _sqlserver(database)


def _neon(read_only: bool) -> Any:
    """Open a Neon connection (read-only session when asked)."""
    url = os.getenv(DATABASE_URL_ENV, "").strip()
    if not url:
        raise ToolError("Neon no está configurado (AUTOPILOT-DATABASE-URL).")
    try:
        conn = psycopg.connect(url, connect_timeout=CONNECT_TIMEOUT_SECONDS)
    except psycopg.Error as exc:
        logger.error("Neon connection failed: %s", exc)
        raise ToolError("No pude conectar a Neon.") from exc
    conn.read_only = read_only
    return conn


def _sqlite(path: str, read_only: bool) -> sqlite3.Connection:
    """Open a SQLite file inside the workspace (read-only URI when asked)."""
    target = confine(path)
    if not target.is_file():
        raise ToolError(f"No existe {target}.")
    mode = "ro" if read_only else "rw"
    try:
        return sqlite3.connect(f"file:{target.as_posix()}?mode={mode}", uri=True, timeout=CONNECT_TIMEOUT_SECONDS)
    except sqlite3.Error as exc:
        logger.error("Cannot open SQLite %s: %s", target, exc)
        raise ToolError(f"No pude abrir {target.name}: {exc}") from exc


def _open(connection: str, database: str, read_only: bool) -> tuple[Any, str]:
    """Return (DB-API connection, kind) for a connection name."""
    name = connection.strip()
    if name == "sqlserver":
        return _sqlserver(database), "sqlserver"
    if name == "neon":
        return _neon(read_only), "neon"
    if name.startswith("sqlite:"):
        return _sqlite(name[len("sqlite:"):], read_only), "sqlite"
    raise ToolError("Conexión desconocida. Usa 'sqlserver', 'neon' o 'sqlite:<ruta del archivo>'.")


def format_rows(columns: list[str], rows: list[tuple], limit: int) -> str:
    """Render a result set as tab-separated text with a row count."""
    def cell(value: Any) -> str:
        """Render one cell, truncated."""
        text = "NULL" if value is None else str(value)
        return text if len(text) <= CELL_CHARS else text[:CELL_CHARS] + "…"

    lines = ["\t".join(columns)] + ["\t".join(cell(v) for v in row) for row in rows[:limit]]
    more = f"\n… (mostrando {limit} filas; hay más)" if len(rows) > limit else ""
    return "\n".join(lines) + more + f"\n({min(len(rows), limit)} filas)"


def run_sql(connection: str, sql: str, database: str = "", params: tuple = (), max_rows: int = 200, read_only: bool = True) -> str:
    """Execute SQL on a connection and return rows (or the affected row count)."""
    limit = max(1, min(max_rows, MAX_ROWS))
    conn, kind = _open(connection, database, read_only)
    try:
        cursor = conn.cursor()
        cursor.execute(sql, params) if params else cursor.execute(sql)
        if cursor.description:
            columns = [col[0] for col in cursor.description]
            rows = cursor.fetchmany(limit + 1)
            result = format_rows(columns, [tuple(row) for row in rows], limit)
        else:
            result = f"Filas afectadas: {cursor.rowcount}"
        if read_only and kind == "sqlserver":
            conn.rollback()
        elif not read_only:
            conn.commit()
        return result
    except DB_ERRORS as exc:
        conn.rollback()
        logger.warning("SQL on %s failed: %s", kind, exc)
        raise ToolError(f"{kind} rechazó la consulta: {str(exc)[:400]}") from exc
    finally:
        conn.close()


@server.tool(annotations=READ)
def list_connections() -> str:
    """List the databases Autopilot can reach on this PC: SQL Server instances, Neon and how to use SQLite files."""
    lines = []
    for item in sqlserver_instances():
        lines.append(f"sqlserver · instancia {item['instance']} ({item['server']}) · servicio {item['service']}: {item['status']}")
    if not lines:
        lines.append("sqlserver · no hay instancias locales")
    lines.append(f"neon · {'configurado' if os.getenv(DATABASE_URL_ENV) else 'sin configurar'} (base de los agentes)")
    lines.append("sqlite:<ruta> · cualquier archivo .db/.sqlite dentro de tus carpetas")
    return "\n".join(lines)


@server.tool(annotations=READ)
def list_databases(connection: str = "sqlserver") -> str:
    """List databases (SQL Server) or schemas (Neon) of a connection."""
    if connection == "sqlserver":
        return run_sql("sqlserver", "SELECT name, state_desc, create_date FROM sys.databases ORDER BY name")
    if connection == "neon":
        return run_sql("neon", "SELECT schema_name FROM information_schema.schemata WHERE schema_name NOT LIKE 'pg_%' AND schema_name <> 'information_schema' ORDER BY 1")
    return "SQLite tiene una sola base por archivo; usa list_tables."


@server.tool(annotations=READ)
def list_tables(connection: str = "sqlserver", database: str = "") -> str:
    """List tables and views (with schema) of a connection / database."""
    if connection.startswith("sqlite:"):
        return run_sql(connection, "SELECT type, name FROM sqlite_master WHERE type IN ('table','view') ORDER BY name")
    return run_sql(
        connection,
        "SELECT table_schema, table_name, table_type FROM information_schema.tables "
        "WHERE table_schema NOT IN ('pg_catalog','information_schema','sys') ORDER BY 1, 2",
        database,
    )


@server.tool(annotations=READ)
def describe_table(connection: str, table: str, database: str = "") -> str:
    """Show the columns of a table ('schema.table' or 'table')."""
    if connection.startswith("sqlite:"):
        return run_sql(connection, f"PRAGMA table_info('{_safe_name(table)}')")
    schema, _, name = table.rpartition(".")
    sql = "SELECT column_name, data_type, is_nullable, character_maximum_length FROM information_schema.columns WHERE table_name = ?"
    params: tuple = (_safe_name(name),)
    if schema:
        sql += " AND table_schema = ?"
        params += (_safe_name(schema),)
    if connection == "neon":
        sql = sql.replace("?", "%s")
    return run_sql(connection, sql + " ORDER BY ordinal_position", database, params)


@server.tool(annotations=READ)
def query(connection: str, sql: str, database: str = "", max_rows: int = 200) -> str:
    """Run one read-only SELECT (or WITH … SELECT) and return the rows."""
    if not is_read_only_sql(sql):
        raise ToolError("query solo acepta una consulta de lectura (SELECT/WITH). Para cambiar datos usa execute (pide aprobación).")
    return run_sql(connection, sql, database, max_rows=max_rows)


@server.tool(annotations=DESTRUCTIVE)
def execute(connection: str, sql: str, database: str = "") -> str:
    """Run a statement that changes data or schema (INSERT/UPDATE/DELETE/CREATE…); always needs approval."""
    logger.info("execute on %s: %s", connection, sql[:200])
    return run_sql(connection, sql, database, read_only=False)


@server.tool(annotations=REVERSIBLE_WRITE)
def start_sql_server() -> str:
    """Start the local SQL Server service; Windows shows its admin (UAC) prompt to the user."""
    stopped = [i for i in sqlserver_instances() if i["status"] != "running"]
    if not stopped:
        return "SQL Server ya está corriendo." if sqlserver_instances() else "No hay SQL Server instalado."
    service = stopped[0]["service"]
    command = f"Start-Process powershell -Verb RunAs -WindowStyle Hidden -ArgumentList '-NoProfile','-Command','Start-Service ''{service}'''"
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", command], check=False, timeout=120, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ToolError(f"No pude pedir el inicio de {service}: {exc}") from exc
    status = next((i["status"] for i in sqlserver_instances() if i["service"] == service), "desconocido")
    return f"Pedí iniciar {service} (acepta el aviso de Windows). Estado ahora: {status}."


if __name__ == "__main__":
    server.run()
