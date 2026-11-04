"""Databases MCP server: read-only SQL guard, SQLite read/write separation and tool risk (no servers needed)."""

import logging
import sqlite3

import pytest

from backend.core.policy import resolve_risk
from backend.core.schemas import Risk
from mcp_servers.business import database_server

logger = logging.getLogger(__name__)


@pytest.mark.parametrize("sql", [
    "SELECT * FROM facturas",
    "  with t as (select 1 as x) select x from t;",
    "select 'DROP TABLE x' as texto",
    "SELECT a -- delete everything\nFROM b",
    "SELECT REPLACE(ruc, '-', '') FROM proveedores",
])
def test_read_only_sql_accepted(sql):
    """Single SELECT/WITH statements pass, even with write words inside strings or comments."""
    assert database_server.is_read_only_sql(sql)


@pytest.mark.parametrize("sql", [
    "DELETE FROM facturas",
    "SELECT 1; DROP TABLE facturas",
    "SELECT * INTO copia FROM facturas",
    "WITH x AS (SELECT 1) UPDATE t SET a = 1",
    "EXEC sp_who",
    "select * from openrowset('x','y','z')",
    "REPLACE INTO pagos VALUES (1)",
    "",
])
def test_write_sql_rejected(sql):
    """Writes, multiple statements, SELECT INTO and procedure calls are refused by query."""
    assert not database_server.is_read_only_sql(sql)


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    """A SQLite file inside a temp workspace."""
    monkeypatch.setenv("AUTOPILOT_WORKSPACE_ROOTS", str(tmp_path))
    path = tmp_path / "pagos.db"
    with sqlite3.connect(path) as conn:
        conn.execute("create table pagos (id integer primary key, monto real, ref text)")
        conn.execute("insert into pagos (monto, ref) values (120.5, 'F001')")
    return f"sqlite:{path}"


def test_sqlite_query_and_tables(sqlite_db):
    """Tables, columns and rows of a SQLite file are readable."""
    assert "pagos" in database_server.list_tables(sqlite_db)
    assert "monto" in database_server.describe_table(sqlite_db, "pagos")
    assert "120.5\tF001" in database_server.query(sqlite_db, "select monto, ref from pagos")


def test_query_refuses_writes_and_execute_writes(sqlite_db):
    """query never writes; execute (approval-gated) does."""
    with pytest.raises(database_server.ToolError):
        database_server.query(sqlite_db, "delete from pagos")
    assert "Filas afectadas: 1" in database_server.execute(sqlite_db, "delete from pagos")
    assert "(0 filas)" in database_server.query(sqlite_db, "select * from pagos")


def test_read_only_session_blocks_writes_even_if_validation_is_bypassed(sqlite_db):
    """The SQLite connection used for reads is opened read-only."""
    with pytest.raises(database_server.ToolError):
        database_server.run_sql(sqlite_db, "insert into pagos (monto) values (1)", read_only=True)


def test_unknown_connection_is_user_safe():
    """An unknown connection name explains the valid ones."""
    with pytest.raises(database_server.ToolError) as info:
        database_server.query("oracle", "select 1")
    assert "sqlserver" in str(info.value)


def test_database_risks():
    """Reads run alone; execute always asks."""
    assert resolve_risk(database_server.READ) is Risk.READ
    assert resolve_risk(database_server.DESTRUCTIVE) is Risk.DESTRUCTIVE
    assert resolve_risk(database_server.REVERSIBLE_WRITE) is Risk.WRITE
