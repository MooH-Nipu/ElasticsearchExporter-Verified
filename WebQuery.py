"""Bounded field:value expressions for the web UI, not the full Kibana KQL grammar."""

import re
from datetime import datetime

import ElasticExporterCLI as cli

# ponytail: support field values and boolean groups only; extend grammar/tests before advertising KQL.
TOKEN = re.compile(r'\s+|"(?:[^"\\\x00-\x1f]|\\["\\])*"|[():]|[^\s():"\\\x00-\x1f]+')


def tokenize(expression):
    if not isinstance(expression, str) or len(expression) > 8192:
        raise ValueError("Query must be text of at most 8192 characters.")
    tokens, cursor = [], 0
    while cursor < len(expression):
        match = TOKEN.match(expression, cursor)
        if not match:
            raise ValueError(
                'Invalid query character or unfinished quote. Escape quotes as \\" and backslashes as \\\\.'
            )
        token = match.group()
        if not token.isspace():
            tokens.append(token)
        cursor = match.end()
    if len(tokens) > 512:
        raise ValueError("Query is too complex; use at most 512 tokens.")
    return tokens


def value_clause(field, raw, fields):
    quoted = raw.startswith('"')
    value = re.sub(r'\\(["\\])', r"\1", raw[1:-1]) if quoted else raw
    if not value:
        raise ValueError("Query values cannot be empty.")
    if not quoted and any(c in value for c in "<>=[]{}~^/!&|"):
        raise ValueError(
            "Unsupported query syntax. Use field:value; quote literal punctuation."
        )
    if field not in fields:
        raise ValueError(
            "Unknown searchable field: "
            + field
            + ". Choose a field from this index; names are not corrected automatically."
        )
    if value == "*" and not quoted:
        return {"exists": {"field": field}}
    kinds = set(fields[field])
    if not quoted and ("*" in value or "?" in value):
        if not kinds & {
            "keyword",
            "constant_keyword",
            "wildcard",
            "text",
            "match_only_text",
        }:
            raise ValueError("Wildcards require a text or keyword field: " + field)
        return cli._field_filter_clause(field, value, fields)
    if field + ".keyword" in fields or kinds & {
        "keyword",
        "constant_keyword",
        "wildcard",
        "ip",
        "boolean",
        "byte",
        "short",
        "integer",
        "long",
        "unsigned_long",
        "float",
        "half_float",
        "double",
        "scaled_float",
        "date",
        "date_nanos",
    }:
        target = field + ".keyword" if field + ".keyword" in fields else field
        return {"term": {target: value}}
    return {"match_phrase": {field: value}}


def compile_query(expression, fields):
    tokens = tokenize(expression)
    if not tokens:
        return None
    position = 0

    def peek():
        return tokens[position] if position < len(tokens) else ""

    def combine(operator, clauses):
        if len(clauses) == 1:
            return clauses[0]
        return (
            {"bool": {"filter": clauses}}
            if operator == "and"
            else {"bool": {"should": clauses, "minimum_should_match": 1}}
        )

    def disjunction(depth):
        nonlocal position
        clauses = [conjunction(depth)]
        while peek().lower() == "or":
            position += 1
            clauses.append(conjunction(depth))
        return combine("or", clauses)

    def conjunction(depth):
        nonlocal position
        clauses = [primary(depth)]
        while peek().lower() == "and":
            position += 1
            clauses.append(primary(depth))
        return combine("and", clauses)

    def primary(depth):
        nonlocal position
        if depth > 20:
            raise ValueError("Query nesting exceeds 20 levels.")
        if peek().lower() == "not":
            position += 1
            return {"bool": {"must_not": [primary(depth + 1)]}}
        if peek() == "(":
            position += 1
            clause = disjunction(depth + 1)
            if peek() != ")":
                raise ValueError("Close the query group with ).")
            position += 1
            return clause
        field = peek()
        if not re.fullmatch(r"[\w@.-]{1,255}", field) or field.lower() in (
            "and",
            "or",
            "not",
        ):
            raise ValueError(
                "Expected field:value. Use AND, OR, NOT and parentheses between clauses."
            )
        position += 1
        if peek() != ":":
            raise ValueError("Expected : after field " + field + ".")
        position += 1
        value = peek()
        if (
            not value
            or value in ("(", ")", ":")
            or value.lower() in ("and", "or", "not")
        ):
            raise ValueError(
                "Expected a value after "
                + field
                + ":. Quote values with spaces or boolean words."
            )
        position += 1
        return value_clause(field, value, fields)

    result = disjunction(0)
    if position != len(tokens):
        raise ValueError(
            "Unexpected token. Separate field:value clauses with AND or OR."
        )
    return result


def apply_advanced(settings, advanced):
    if not isinstance(advanced, dict) or set(advanced) - {
        "page_size",
        "request_timeout",
        "page_delay",
        "local_utc_offset",
        "export_utc_offset",
        "timestamp",
        "pit_keepalive",
        "TimeSeries",
        "resume",
    }:
        raise ValueError("Unknown advanced setting.")
    for key, value in advanced.items():
        if key in ("TimeSeries", "resume"):
            ok = type(value) is bool
        elif key == "timestamp":
            ok = isinstance(value, str) and bool(re.fullmatch(r"[\w@.-]{1,255}", value))
        elif key == "pit_keepalive":
            ok = isinstance(value, str) and bool(
                re.fullmatch(r"[1-9][0-9]{0,4}(ms|s|m|h|d)", value)
            )
        else:
            low, high = {
                "page_size": (100, 10000),
                "request_timeout": (1, 3600),
                "page_delay": (0, 60),
                "local_utc_offset": (-14, 14),
                "export_utc_offset": (-14, 14),
            }[key]
            ok = (
                type(value)
                in ((int,) if key in ("page_size", "request_timeout") else (float, int))
                and low <= value <= high
            )
        if not ok:
            raise ValueError("Invalid value for " + key)
        settings[key] = value


def apply_expression(settings, expression, start, end):
    if start and end:
        bounds = [
            datetime.fromisoformat(
                cli.to_utc(t, settings["local_utc_offset"]).replace("Z", "+00:00")
            )
            for t in (start, end)
        ]
        if bounds[0] > bounds[1]:
            raise ValueError("Start must not be later than end.")
    if not (expression or start or end):
        return
    try:
        caps = cli.searchable_field_capabilities(settings["es"], settings["index_name"])
    except Exception as exc:
        raise ValueError(
            "Cannot validate query or timestamp fields. Check field metadata access for this index."
        ) from exc
    if (start or end) and not set(caps.get(settings["timestamp"], {})) & {
        "date",
        "date_nanos",
    }:
        raise ValueError(
            "Choose a mapped date field for the time range: " + settings["timestamp"]
        )
    clause = compile_query(expression, caps)
    if clause is not None:
        settings["query_filter"]["bool"]["filter"] = [clause]


def apply_exclusive_end(settings, exclusive, start, end):
    if type(exclusive) is not bool or exclusive and not (start and end):
        raise ValueError(
            "Exclusive end requires both date bounds and a boolean setting."
        )
    if exclusive:
        bounds = next(
            c["range"][settings["timestamp"]]
            for c in settings["query_filter"]["bool"]["filter"]
            if "range" in c and settings["timestamp"] in c["range"]
        )
        bounds["lt"] = bounds.pop("lte")
