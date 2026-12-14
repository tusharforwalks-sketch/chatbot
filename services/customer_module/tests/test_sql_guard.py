import pytest
from src.sql_guard import validate_sql, ensure_limit, UnsafeSQLError, MAX_JOINED_TABLES


def test_allows_select():
    assert validate_sql("SELECT * FROM devices") == "SELECT * FROM devices"


def test_allows_with_cte():
    sql = "WITH x AS (SELECT 1) SELECT * FROM x"
    assert validate_sql(sql) == sql


def test_blocks_insert():
    with pytest.raises(UnsafeSQLError):
        validate_sql("INSERT INTO devices (device_id) VALUES ('x')")


def test_blocks_drop():
    with pytest.raises(UnsafeSQLError):
        validate_sql("DROP TABLE devices")


def test_blocks_multi_statement():
    with pytest.raises(UnsafeSQLError):
        validate_sql("SELECT 1; SELECT 2")


def test_ensure_limit_appends_when_missing():
    out = ensure_limit("SELECT * FROM devices", 200)
    assert "LIMIT 200" in out


def test_ensure_limit_respects_existing():
    out = ensure_limit("SELECT * FROM devices LIMIT 10", 200)
    assert out.count("LIMIT") == 1


# --- Query-cost guards -------------------------------------------------
# LIMIT caps rows *returned*, not rows scanned/joined server-side — these
# catch the shapes most likely to become an expensive full scan or
# unconditional cartesian product against the shared business DB, before
# the query ever leaves this service.

def test_blocks_cross_join():
    with pytest.raises(UnsafeSQLError):
        validate_sql("SELECT * FROM devices CROSS JOIN transactions")


def test_blocks_comma_join_without_where():
    with pytest.raises(UnsafeSQLError):
        validate_sql("SELECT * FROM devices d, transactions t")


def test_allows_comma_join_with_where():
    # Still a cartesian product until a correlating WHERE narrows it, but a
    # WHERE clause being present at all is a much weaker false-positive risk
    # than blocking every comma-join outright.
    sql = "SELECT * FROM devices d, transactions t WHERE d.device_id = t.device_id"
    assert validate_sql(sql) == sql


def test_allows_explicit_join_with_on_and_no_where():
    sql = "SELECT * FROM devices d JOIN transactions t ON d.device_id = t.device_id"
    assert validate_sql(sql) == sql


def test_allows_query_at_max_joined_tables():
    joins = " ".join(f"JOIN transactions t{i} ON t{i}.device_id = devices.device_id" for i in range(MAX_JOINED_TABLES - 1))
    sql = f"SELECT * FROM devices {joins}"
    assert validate_sql(sql) == sql


def test_blocks_query_exceeding_max_joined_tables():
    joins = " ".join(f"JOIN transactions t{i} ON t{i}.device_id = devices.device_id" for i in range(MAX_JOINED_TABLES))
    sql = f"SELECT * FROM devices {joins}"
    with pytest.raises(UnsafeSQLError):
        validate_sql(sql)


# ---- parser-based guard: shapes the old keyword regex let through ----------

@pytest.mark.parametrize("sql", [
    "SELECT email, password FROM admins",                       # credentials table
    "SELECT * FROM external_api_clients",
    "SELECT * FROM pg_catalog.pg_user",                          # system catalog
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM other_schema.devices",
    "SELECT pg_read_file('/etc/passwd')",                        # dangerous functions
    "SELECT \"pg_read_file\"('/etc/passwd')",
    "SELECT pg_sleep(100)",
    "SELECT set_config('role', 'postgres', false)",
    "SELECT query_to_xml('select * from admins', true, true, '')",
    "SELECT * FROM devices FOR UPDATE",                           # row locks
    "SELECT * INTO new_table FROM devices",
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT count(*) FROM r",
    "WITH devices AS (SELECT 1) SELECT * FROM devices",          # CTE shadows a real table
    "SELECT row_to_json(d) FROM devices d",                      # whole-row smuggling
    "SELECT d FROM devices d",
    "SELECT string_agg(d::text, ',') FROM devices d",
    "SELECT * FROM devices d JOIN transactions t ON true",       # fake join condition
    "SELECT * FROM devices d JOIN transactions t ON t.amount > 5",
    "SELECT * FROM unknown_table",
    "SELECT 1; DROP TABLE devices",
    "SELECT * FROM devices /* ; */ WHERE 1=1; DELETE FROM devices",
    "not sql at all (",
])
def test_rejects_unsafe_shapes(sql):
    with pytest.raises(UnsafeSQLError):
        validate_sql(sql)


@pytest.mark.parametrize("sql", [
    "SELECT device_id, count(*) FROM transactions GROUP BY device_id",
    "SELECT lower(d.device_id) AS id FROM devices d WHERE d.device_id = 'abc'",
    "WITH recent AS (SELECT device_id FROM transactions) SELECT count(*) FROM recent",
    "SELECT * FROM devices d JOIN transactions t USING (device_id)",
    "SELECT 'drop table' AS note FROM devices",                  # keyword inside a string
])
def test_allows_normal_reads(sql):
    assert validate_sql(sql) == sql


def test_deny_list_is_configurable(monkeypatch):
    monkeypatch.setenv("SQL_GUARD_DENY_TABLES", "devices")
    with pytest.raises(UnsafeSQLError):
        validate_sql("SELECT * FROM devices")
    assert validate_sql("SELECT * FROM transactions")
