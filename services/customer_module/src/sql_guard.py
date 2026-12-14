"""Static validation layer: only allow single, read-only SELECT statements
over the known business tables.

Parser-based (sqlglot), not keyword regex: comments, string literals that
contain keywords, quoting and odd whitespace can't confuse it. Modelled on
the reference kiotel_chatbot_service guard. mcp-backend-service re-checks
the SQL, but this layer must stand on its own.

Checks, in order:
  1. exactly one statement, and it is a SELECT (WITH ... SELECT included)
  2. no write/DDL/session nodes anywhere, no SELECT INTO, no FOR UPDATE,
     no WITH RECURSIVE
  3. every function is on an ALLOW-list (pg_read_file, pg_sleep, dblink,
     set_config, query_to_xml ... are all refused); no schema-qualified calls
  4. every table is a known business table (schema_context.json), never a
     system catalog, never another schema, never on the deny-list
     (SQL_GUARD_DENY_TABLES: credentials, OAuth, guests' personal data)
  5. no whole-row references (t.* inside an expression, a bare table alias
     used as a value) -- they would smuggle every column past PII masking
  6. joins must be correlated by a column equality (no cartesian products),
     and at most SQL_GUARD_MAX_JOINED_TABLES tables
"""
import os
import re

import sqlglot
from sqlglot import exp

from src.schema_loader import load_schema

_DIALECT = "postgres"

MAX_JOINED_TABLES = int(os.getenv("SQL_GUARD_MAX_JOINED_TABLES", "6"))


class UnsafeSQLError(ValueError):
    pass


class UnparseableSQLError(UnsafeSQLError):
    pass


# ---- function allow-list -------------------------------------------------------
_ALLOWED_FUNC_NAMES = frozenset({
    "count", "sum", "avg", "min", "max", "string_agg", "array_agg",
    "now", "current_date", "current_timestamp", "date_trunc", "date_part",
    "extract", "age", "to_char", "to_date", "to_timestamp",
    "lower", "upper", "trim", "length", "concat", "substring", "replace",
    "split_part", "position", "left", "right", "coalesce", "nullif",
    "greatest", "least",
    "round", "abs", "ceil", "ceiling", "floor",
    "row_number", "rank", "dense_rank", "lag", "lead",
})

_ALLOWED_FUNC_CLASSES = tuple(
    getattr(exp, name)
    for name in (
        "And", "Or", "Xor", "Case", "If", "Cast", "TryCast", "Exists", "Array",
        "RegexpLike", "RegexpILike",
        "Count", "Sum", "Avg", "Min", "Max", "GroupConcat", "ArrayAgg",
        "CurrentTimestamp", "CurrentDate", "CurrentTime", "TimestampTrunc", "DateTrunc",
        "Extract", "TimeToStr", "StrToDate", "StrToTime", "UnixToTime",
        "Lower", "Upper", "Trim", "Length", "Concat", "Substring", "Replace",
        "SplitPart", "StrPosition", "Left", "Right", "Coalesce", "Nullif",
        "Greatest", "Least",
        "Round", "Abs", "Ceil", "Floor",
        "RowNumber", "Rank", "DenseRank", "Lag", "Lead",
    )
    if hasattr(exp, name)
)

_WRITE_NODE_TYPES = tuple(
    getattr(exp, name)
    for name in (
        "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "AlterColumn",
        "TruncateTable", "Command", "Copy", "Grant", "Revoke", "Set", "Use", "Transaction",
        "Commit", "Rollback", "LoadData", "Pragma", "Analyze", "Refresh", "Cache", "Uncache",
    )
    if hasattr(exp, name)
)

_SYSTEM_SCHEMAS = frozenset({"pg_catalog", "information_schema"})

# Credentials/auth tables and guests' personal data. Override with
# SQL_GUARD_DENY_TABLES (comma-separated; replaces this list).
_DEFAULT_DENY_TABLES = (
    "admins", "agents", "external_api_clients", "external_api_scopes",
    "external_api_client_devices", "ext_oauth_codes", "device_oauth",
    "login_history", "admin_activity_log",
    "id_scanjobs", "t_session_info", "guest_msg_input",
    "legal_document_submissions", "legal_document_prefills",
)


def deny_tables() -> frozenset:
    raw = os.getenv("SQL_GUARD_DENY_TABLES", "")
    names = {t.strip().lower() for t in raw.split(",") if t.strip()}
    return frozenset(names or _DEFAULT_DENY_TABLES)


def _schema_tables() -> dict:
    return {t.lower(): {c.lower() for c in cols} for t, cols in load_schema()["tables"].items()}


# ---- parsing -----------------------------------------------------------------

def _parse_single_select(sql: str) -> exp.Expression:
    try:
        statements = [s for s in sqlglot.parse(sql, read=_DIALECT) if s is not None]
    except Exception as e:
        raise UnparseableSQLError("Could not parse SQL.") from e
    if not statements:
        raise UnparseableSQLError("No SQL statement found.")
    if len(statements) != 1:
        raise UnsafeSQLError("Multiple statements are not allowed.")
    parsed = statements[0]
    if not isinstance(parsed, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise UnsafeSQLError("Only SELECT / WITH...SELECT statements are allowed.")
    return parsed


def _function_name(func: exp.Func) -> str:
    if isinstance(func, exp.Anonymous):
        this = func.this
        if isinstance(this, exp.Expression):
            return this.name.lower()
        return str(this).strip('"').lower()
    return (func.sql_name() or type(func).__name__).lower()


def _check_function_allowlist(parsed: exp.Expression) -> None:
    for func in parsed.find_all(exp.Func):
        name = _function_name(func)
        parent = func.parent
        if isinstance(parent, exp.Dot) and parent.expression is func:
            raise UnsafeSQLError(f"Schema-qualified function '{name}' is not allowed.")
        if isinstance(func, exp.Anonymous):
            if name not in _ALLOWED_FUNC_NAMES:
                raise UnsafeSQLError(f"Function '{name}' is not allowed.")
        elif not isinstance(func, _ALLOWED_FUNC_CLASSES):
            raise UnsafeSQLError(f"Function '{name}' is not allowed.")


def _cte_names(parsed: exp.Expression) -> set:
    return {cte.alias_or_name.lower() for cte in parsed.find_all(exp.CTE)}


def _check_tables(parsed: exp.Expression) -> set:
    """Returns the real business tables the query reads."""
    allowed = _schema_tables()
    ctes = _cte_names(parsed)
    shadowing = sorted(ctes & set(allowed))
    if shadowing:
        raise UnsafeSQLError(f"CTE name(s) {shadowing} shadow real tables.")
    denied = deny_tables()
    real: set = set()
    for table in parsed.find_all(exp.Table):
        name = table.name.lower()
        schema = (table.db or "").lower()
        catalog = (table.catalog or "").lower()
        if not name:
            if isinstance(table.this, exp.Func):
                continue  # table-valued function: the function allow-list decides
            raise UnsafeSQLError("Unrecognized table reference.")
        if schema in _SYSTEM_SCHEMAS or schema.startswith("pg_") or name.startswith("pg_") or name in _SYSTEM_SCHEMAS:
            raise UnsafeSQLError("System catalog tables are not allowed.")
        if catalog or (schema and schema != "public"):
            raise UnsafeSQLError("Tables outside the public schema are not allowed.")
        if not schema and name in ctes:
            continue
        if name not in allowed:
            raise UnsafeSQLError(f"Table '{name}' is not an allowed table.")
        if name in denied:
            raise UnsafeSQLError(f"Table '{name}' is not available through this assistant.")
        real.add(name)
    return real


def _reject_whole_row_references(parsed: exp.Expression, real_tables: set) -> None:
    for star in parsed.find_all(exp.Star):
        node = star.parent if isinstance(star.parent, exp.Column) else star
        holder = node.parent
        if isinstance(holder, exp.Select) and node.arg_key == "expressions":
            continue  # SELECT * / SELECT t.*: expands to named columns
        if node is star and isinstance(holder, exp.Count):
            continue  # count(*)
        raise UnsafeSQLError("A whole-row reference (t.* inside an expression) is not allowed; select named columns.")

    relations: set = set()
    for table in parsed.find_all(exp.Table):
        relations.update(n.lower() for n in (table.name, table.alias) if n)
    relations |= _cte_names(parsed)
    for sub in parsed.find_all(exp.Subquery):
        if sub.alias:
            relations.add(sub.alias.lower())
    if not relations:
        return
    tables = _schema_tables()
    # Names a bare column could legitimately resolve to: real columns of the
    # tables used, and every alias defined in the query.
    visible = set().union(*(tables.get(t, set()) for t in real_tables)) if real_tables else set()
    visible |= {a.alias.lower() for a in parsed.find_all(exp.Alias) if a.alias}
    for column in parsed.find_all(exp.Column):
        if column.table or isinstance(column.this, exp.Star):
            continue
        name = column.name.lower()
        if name in relations and name not in visible:
            raise UnsafeSQLError(f"'{name}' refers to a whole table row, which is not allowed; select named columns.")


# ---- joins -------------------------------------------------------------------

def _qualifiers(node) -> set:
    if node is None:
        return set()
    return {(c.table or "").lower() for c in node.find_all(exp.Column)}


def _is_correlating(cond, joined, other) -> bool:
    if cond is None:
        return False
    if isinstance(cond, exp.Paren):
        return _is_correlating(cond.this, joined, other)
    if isinstance(cond, exp.And):
        return _is_correlating(cond.this, joined, other) or _is_correlating(cond.expression, joined, other)
    if isinstance(cond, exp.Or):
        return _is_correlating(cond.this, joined, other) and _is_correlating(cond.expression, joined, other)
    if not isinstance(cond, (exp.EQ, exp.NullSafeEQ)):
        return False
    left, right = _qualifiers(cond.this), _qualifiers(cond.expression)

    def hits(quals, side):
        return any(side(q) for q in quals)

    return (hits(left, joined) and hits(right, other)) or (hits(left, other) and hits(right, joined))


def _check_join_conditions(parsed: exp.Expression) -> None:
    for join in parsed.find_all(exp.Join):
        if (join.kind or "").upper() == "CROSS":
            raise UnsafeSQLError("CROSS JOIN (unconditional cartesian product) is not allowed.")
        if join.args.get("using"):
            continue
        select = join.parent
        ref = (join.this.alias_or_name or "").lower()
        joined = lambda q, ref=ref: q in (ref, "")
        other = lambda q, ref=ref: q != ref
        on = join.args.get("on")
        if on is not None and _is_correlating(on, joined, other):
            continue
        if on is None and isinstance(select, exp.Select) and select.args.get("where") is not None:
            if _is_correlating(select.args["where"].this, joined, other):
                continue
        raise UnsafeSQLError(
            "Every join needs an equality between a column of the joined table and a column of "
            "another table; this one looks like a cartesian product."
        )


def validate_sql(sql: str) -> str:
    """Raises UnsafeSQLError if the SQL is not a safe single read-only SELECT.
    Returns the trimmed SQL text unchanged."""
    cleaned = sql.strip().strip(";").strip()
    parsed = _parse_single_select(cleaned)

    for node in parsed.walk():
        if isinstance(node, _WRITE_NODE_TYPES):
            raise UnsafeSQLError(f"{type(node).__name__} is not allowed in a read-only query.")
    for select in parsed.find_all(exp.Select):
        if select.args.get("into"):
            raise UnsafeSQLError("SELECT ... INTO is not allowed.")
        if select.args.get("locks"):
            raise UnsafeSQLError("FOR UPDATE / FOR SHARE is not allowed in a read-only query.")
    for with_ in parsed.find_all(exp.With):
        if with_.args.get("recursive"):
            raise UnsafeSQLError("WITH RECURSIVE is not allowed.")

    _check_function_allowlist(parsed)
    real_tables = _check_tables(parsed)
    _reject_whole_row_references(parsed, real_tables)
    _check_join_conditions(parsed)

    table_refs = len(list(parsed.find_all(exp.Table)))
    if table_refs > MAX_JOINED_TABLES:
        raise UnsafeSQLError(f"Query uses {table_refs} tables, exceeding the {MAX_JOINED_TABLES}-table limit.")

    return cleaned


_TIMESTAMP_PRIORITY = [
    "created_at", "posted_date", "start_time", "login_time",
    "submitted_at", "upload_date", "last_active_at", "updated_at",
]
# Matches: FROM table  |  FROM table alias  |  FROM table AS alias
_TABLE_PATTERN = re.compile(r'\bFROM\s+"?(\w+)"?(?:\s+(?:AS\s+)?(\w+))?', re.IGNORECASE)
_KEYWORDS_NOT_ALIASES = {
    "WHERE", "GROUP", "ORDER", "LIMIT", "JOIN", "ON", "INNER", "LEFT",
    "RIGHT", "FULL", "CROSS", "UNION", "HAVING",
}
_AGGREGATE_PATTERN = re.compile(r"\b(COUNT|SUM|AVG|MIN|MAX)\s*\(", re.IGNORECASE)
_GROUP_BY_PATTERN = re.compile(r"\bGROUP BY\b", re.IGNORECASE)


def _has_aggregation(sql: str) -> bool:
    """True if the query aggregates (COUNT/SUM/AVG/MIN/MAX, or GROUP BY).

    In either case, blindly ordering by an arbitrary timestamp column risks
    a "column must appear in the GROUP BY clause" error, since there's no
    reliable way here to verify that column is part of the grouped/
    aggregated set — so ensure_limit skips adding ORDER BY entirely rather
    than guess.
    """
    return bool(_AGGREGATE_PATTERN.search(sql)) or bool(_GROUP_BY_PATTERN.search(sql))


def _find_order_column(table: str) -> str | None:
    """Picks the best timestamp-like column on `table` to sort "most recent first"."""
    cols = load_schema()["tables"].get(table, [])
    for candidate in _TIMESTAMP_PRIORITY:
        if candidate in cols:
            return candidate
    for col in cols:
        if col.endswith(("_at", "_date", "_time")):
            return col
    return None


def _extract_table_and_ref(sql: str) -> tuple[str, str] | None:
    """Returns (real_table_name, name_to_reference_in_this_query) — the
    reference is the alias if the query aliased the table, otherwise the
    table name itself.
    """
    match = _TABLE_PATTERN.search(sql)
    if not match:
        return None
    table, alias = match.group(1), match.group(2)
    if alias and alias.upper() in _KEYWORDS_NOT_ALIASES:
        alias = None
    return table, (alias or table)


def ensure_limit(sql: str, default_limit: int) -> str:
    """If the question didn't imply a row count, order by the most recent
    row (when the table has a timestamp-like column) and cap at
    `default_limit`. If the model already produced its own LIMIT, that's
    treated as an implied limit and left untouched.
    """
    if re.search(r"\bLIMIT\s+\d+\b", sql, re.IGNORECASE):
        return sql

    if not re.search(r"\bORDER BY\b", sql, re.IGNORECASE) and not _has_aggregation(sql):
        found = _extract_table_and_ref(sql)
        if found:
            table, ref = found
            order_col = _find_order_column(table)
            if order_col:
                sql = f'{sql}\nORDER BY "{ref}"."{order_col}" DESC'

    return f"{sql}\nLIMIT {default_limit}"
