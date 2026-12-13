"""Doc shaping for exported hits: projection and local-time timestamps."""

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone


def filter_hits(hits, field, expected):
    path = field.removesuffix(".keyword").split(".")

    def value(hit):
        return _source_value(hit.get("_source", {}), ".".join(path))[0]

    return [hit for hit in hits if value(hit) == expected]


def convert_timestamps(item, timestamp="@timestamp", utc_offset=7):
    item = json.loads(json.dumps(item))
    _shift_timestamps(item, timestamp, timezone(timedelta(hours=utc_offset)))
    return item


def _shift_timestamps(value, timestamp, tz):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == timestamp and isinstance(child, str):
                value[key] = _local_iso(child, tz)
            else:
                _shift_timestamps(child, timestamp, tz)
    elif isinstance(value, list):
        for child in value:
            _shift_timestamps(child, timestamp, tz)


def _local_iso(text, tz):
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return parsed.astimezone(tz).isoformat(timespec="milliseconds")


def source_search_kwargs(settings):
    fields = settings.get("export_fields")
    if not isinstance(fields, list):
        return {}
    guard = settings.get("output_filter_field")
    includes = [*fields, guard.removesuffix(".keyword")] if guard else fields
    return {"source_includes": list(dict.fromkeys(includes))}


def _source_value(source, field):
    if not isinstance(source, dict):
        return None, False
    if field in source:
        return source[field], True
    current = source
    for part in field.split("."):
        if not isinstance(current, dict) or part not in current:
            return None, False
        current = current[part]
    return current, True


def _set_source_value(target, field, value):
    parts = field.split(".")
    current = target
    for part in parts[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            child = {}
            current[part] = child
        current = child
    current[parts[-1]] = deepcopy(value)


def project_source(source, fields):
    if fields == "all":
        return deepcopy(source) if isinstance(source, dict) else {}
    projected = {}
    if not isinstance(source, dict):
        return projected
    for field in fields or []:
        value, found = _source_value(source, field)
        if found:
            _set_source_value(projected, field, value)
    return projected


def export_item(item, export_fields, timestamp="@timestamp", utc_offset=7):
    if export_fields is None:
        return convert_timestamps(item, timestamp, utc_offset)
    source = project_source(item.get("_source", {}), export_fields)
    return convert_timestamps(source, timestamp, utc_offset)
