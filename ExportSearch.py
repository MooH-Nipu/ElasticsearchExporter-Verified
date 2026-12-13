"""Elasticsearch queries and the paging loop that writes one group's pages."""

import json
import os
import sys
from collections import deque
from time import monotonic, sleep

from elasticsearch import NotFoundError

from ExportArtifacts import LoadCheckpoint, SaveCheckpoint, TruncateLines
from ExportLog import say, warn


def GetListGroups(es, index_name, settings):
    """Group values and doc counts for one field, capped at 500 buckets."""
    field = settings["field_name"]
    search_q = {
        "aggs": {
            field: {
                "terms": {
                    "field": field + ".keyword",
                    "order": {"_count": "desc"},
                    "size": 500,
                }
            }
        },
        "size": 0,
        "query": settings["query_filter"],
    }
    if "field_filter" in settings:
        search_q["query"]["bool"]["filter"] = [
            {"match_phrase": {field + ".keyword": settings["field_filter"]}}
        ]
    results = es.search(
        index=index_name,
        query=json.dumps(search_q["query"]),
        size=500,
        aggs=search_q["aggs"],
    )
    if results["timed_out"]:
        say("search timed out")
        return []
    buckets = results["aggregations"][field]
    if buckets["sum_other_doc_count"]:
        say("Group list for %s is incomplete" % field)
    return {item["key"]: item["doc_count"] for item in buckets["buckets"]}


def IndexExists(es, index_name):
    """HEAD /<index> is a body-less 400 on some clusters; cat.indices always answers."""
    try:
        return bool(
            es.cat.indices(
                index=index_name, format="json", h="index", expand_wildcards="open"
            )
        )
    except NotFoundError:
        return False


def _rate(samples, done, elapsed):
    """docs/second over the sample window, so slow pages stop poisoning the ETA."""
    if samples and len(samples) >= 2:
        (t0, n0), (t1, n1) = samples[0], samples[-1]
        return (n1 - n0) / (t1 - t0) if t1 > t0 else 0
    return done / elapsed if done and elapsed else 0


def _eta_text(done, total, rate):
    if not rate or done >= total:
        return "00:00"
    hours, rest = divmod(max(0, int((total - done) / rate)), 3600)
    minutes, seconds = divmod(rest, 60)
    return (
        "%02d:%02d:%02d" % (hours, minutes, seconds)
        if hours
        else "%02d:%02d" % (minutes, seconds)
    )


def progress_line(done, total, elapsed=0.0, width=30, samples=None):
    ratio = min(done / total, 1) if total else 1
    filled = int(width * ratio)
    rate = _rate(samples, done, elapsed)
    eta_text = _eta_text(done, total, rate)
    if samples is not None and len(samples) < 3:  # not enough data yet, do not guess
        eta_text = "--:--"
    suffix = ""
    if samples is not None and len(samples) >= 3 and rate:
        suffix = " | %s/s" % (f"{rate:,.0f}" if rate >= 10 else f"{rate:.1f}")
    return "Progress: [%s%s] %.1f%% | %s/%s | ETA %s%s" % (
        "#" * filled,
        "-" * (width - filled),
        ratio * 100,
        f"{done:,}",
        f"{total:,}",
        eta_text,
        suffix,
    )


def write_progress(line, final=False, stream=None):
    stream = stream or sys.stdout
    stream.write("\r\x1b[2K" + line + ("\n" if final else ""))
    stream.flush()


def _SortClause(settings):
    if settings["TimeSeries"] == False:  # no @timestamp
        return [{"_shard_doc": "desc"}]
    return [
        {
            settings["timestamp"]: {
                "order": "asc",
                "format": "strict_date_optional_time_nanos",
            }
        },
        {"_shard_doc": "asc"},
    ]


def _SearchQuery(settings, field_filter, ExcludeField, AllItems):
    """PIT search body for one group; AllItems skips the per-group match_phrase."""
    query = {"query": settings["query_filter"]}
    if settings["TimeSeries"] == False:
        say("Removing time")
    if "field_filter" in settings:
        query["query"]["bool"]["filter"] = [
            {
                "match_phrase": {
                    settings["field_name"] + ".keyword": settings["field_filter"]
                }
            }
        ]
    if ExcludeField:
        query["query"]["bool"]["must_not"] = [
            {"exists": {"field": settings["field_name"] + ".keyword"}}
        ]
    elif not AllItems:
        query["query"]["bool"]["filter"].append(
            {"match_phrase": {settings["field_name"] + ".keyword": field_filter}}
        )
    return query


def _ResumeState(settings, field_filter, export_file, checkpoint_file):
    """Trim a torn trailing page and return the checkpoint to resume from."""
    resume = None
    if settings.get("resume", True) and settings["TimeSeries"] != False:
        resume = LoadCheckpoint(checkpoint_file)
    if resume and not os.path.isfile(export_file):
        resume = None
    if resume:
        resume = _trim_to_checkpoint(resume, export_file, checkpoint_file)
        if resume:
            say(
                "Resuming %s at %s lines (%s)"
                % (field_filter, f"{resume['lines']:,}", resume["ts"])
            )
    if not resume:
        for stale in (export_file, checkpoint_file):
            if os.path.exists(stale):
                os.remove(stale)  # no checkpoint, previous bytes are unusable
    return resume


def _trim_to_checkpoint(resume, export_file, checkpoint_file):
    kept = TruncateLines(export_file, resume["lines"])
    if kept >= resume["lines"]:
        return resume
    say(
        "Checkpoint says %s lines but %s only has %s, restarting that group"
        % (f"{resume['lines']:,}", export_file, f"{kept:,}")
    )
    os.remove(checkpoint_file)
    return None


def ResumeFilter(query, settings, resume, multi):
    """Re-enter at the last completed timestamp and skip the docs already on disk."""
    query = json.loads(json.dumps(query))
    filters = query["bool"].setdefault("filter", [])
    filters.append({"range": {settings["timestamp"]: {"gte": resume["ts"]}}})
    if multi and resume.get("by_index"):
        for idx, written in resume["by_index"].items():
            filters.append(_skip_index_ids(idx, written))
    elif resume.get("ids"):
        filters.append({"bool": {"must_not": [{"ids": {"values": resume["ids"]}}]}})
    return query


def _skip_index_ids(index, written):
    """must_not(term _index AND ids) so a sibling index keeps its docs."""
    return {
        "bool": {
            "must_not": [
                {
                    "bool": {
                        "filter": [
                            {"term": {"_index": index}},
                            {"ids": {"values": sorted(written)}},
                        ]
                    }
                }
            ]
        }
    }


def _OpenPit(es, index_name, keep_alive):
    return {
        "id": es.open_point_in_time(index=index_name, keep_alive=keep_alive)["id"],
        "keep_alive": keep_alive,
    }


def _ClosePit(es, pit):
    """Best-effort close: never let cleanup replace the failure that caused it."""
    try:
        es.close_point_in_time(body={"id": pit["id"]})
    except Exception as error:  # noqa: BLE001 - expiry is the documented fallback
        warn("Could not close PIT: %s" % error)


def _PageBroken(results):
    if results.get("timed_out"):
        return True
    shards = results.get("_shards")
    return bool(shards and shards.get("failed"))


def _FetchPage(ctx, search_after=None, totals=False):
    kwargs = {
        "query": ctx["query"],
        "pit": dict(ctx["pit"]),
        "size": ctx["settings"]["page_size"],
        "sort": ctx["sort"],
        "request_timeout": ctx["settings"]["request_timeout"],
    }
    kwargs.update(ctx["source"])
    if totals:
        kwargs.update(rest_total_hits_as_int=True, track_total_hits=True)
    else:
        kwargs["search_after"] = search_after
    results = ctx["es"].search(**kwargs)
    ctx["pit"]["id"] = results.get("pit_id", ctx["pit"]["id"])
    return results


def _ExactCount(total):
    if not isinstance(total, dict):
        return total
    if total.get("relation") == "gte":
        raise ValueError("Expected an exact PIT count")
    return total["value"]


def _EmptyGroup(ctx):
    if not ctx["resume"]:
        open(ctx["export_file"], "a", encoding="utf-8").close()
    elif os.path.exists(ctx["checkpoint_file"]):
        os.remove(ctx["checkpoint_file"])
    return {"failed": False, "message": "completed"}


def _ResumeSets(resume):
    if not resume:
        return set(), {}
    return set(resume.get("ids", [])), {
        key: set(value) for key, value in resume.get("by_index", {}).items()
    }


def _RunState(ctx, total):
    resume = ctx["resume"]
    already = resume["lines"] if resume else 0
    ids, by_index = _ResumeSets(resume)
    return {
        "already": already,
        "total": total,
        "done": 0,
        "on_disk": already,
        "anchor": resume["ts"] if resume else None,
        "ids": ids,
        "by_index": by_index,
        "started": monotonic(),
        "samples": deque([(0.0, 0)], maxlen=10),
    }


def RunExport(ctx):
    """Export every page of one group; ctx is built by SearchGroup."""
    results = _FetchPage(ctx, totals=True)
    ctx["expected"] = _ExactCount(results["hits"]["total"])
    already = ctx["resume"]["lines"] if ctx["resume"] else 0
    total = already + ctx["expected"]
    say("Total items to export : %s" % f"{total:,}")
    if _PageBroken(results):
        return {"failed": True, "message": "Search timed out or a shard failed"}
    if not ctx["expected"]:
        return _EmptyGroup(ctx)
    return _PageLoop(ctx, results, total)


def _PageLoop(ctx, results, total):
    settings = ctx["settings"]
    state = _RunState(ctx, total)
    search_after = False
    message = {"failed": False, "message": "completed"}
    while True:
        if not results["hits"]["hits"]:
            break  # guard against a server that returns an empty tail page
        message = _WritePage(ctx, state, results)
        if message["failed"]:
            return message
        if state["done"] >= ctx["expected"]:
            break
        search_after = message["sort"] if "sort" in message else search_after
        if settings["page_delay"]:
            sleep(settings["page_delay"])
        results = _FetchPage(ctx, search_after)
        if _PageBroken(results):
            return {"failed": True, "message": "Search timed out or a shard failed"}
    if state["done"] != ctx["expected"]:
        return {"failed": True, "message": "Search ended before every match was read"}
    if not settings.get("on_progress"):
        write_progress(
            progress_line(
                state["on_disk"],
                total,
                monotonic() - state["started"],
                samples=state["samples"],
            ),
            final=True,
        )
    if os.path.exists(ctx["checkpoint_file"]):
        os.remove(ctx["checkpoint_file"])
    return message


def _WritePage(ctx, state, results):
    settings = ctx["settings"]
    hits = results["hits"]["hits"]
    state["done"] += len(hits)
    elapsed = monotonic() - state["started"]
    state["samples"].append((elapsed, state["done"]))
    if not settings.get("on_progress"):
        write_progress(
            progress_line(
                state["already"] + state["done"],
                state["total"],
                elapsed,
                samples=state["samples"],
            )
        )
    message = ctx["write"](
        settings,
        ctx["group"],
        ctx["expected"],
        results,
        IgnoreCount=True,
        ExcludeField=ctx["exclude"],
    )
    if message["failed"]:
        return message
    state["on_disk"] += message.get("written", 0)
    _Checkpoint(ctx, state, message, hits)
    if settings.get("on_progress"):
        settings["on_progress"](
            state["on_disk"],
            state["total"],
            progress_line(
                state["on_disk"], state["total"], elapsed, samples=state["samples"]
            ),
        )
    return message


def _Checkpoint(ctx, state, message, hits):
    settings = ctx["settings"]
    if not (
        settings["TimeSeries"] and settings.get("resume", True) and message.get("ts")
    ):
        return
    current = message["ts"]
    if current != state["anchor"]:
        state["anchor"], state["ids"], state["by_index"] = current, set(), {}
    state["ids"].update(message["ids"])
    if ctx["multi"]:
        _GroupIndexIds(hits, state["anchor"], state["by_index"])
    SaveCheckpoint(
        ctx["checkpoint_file"],
        state["on_disk"],
        state["anchor"],
        state["ids"],
        state["by_index"],
    )


def _GroupIndexIds(hits, anchor, by_index):
    """Remember ids per index so a wildcard resume never skips a sibling index."""
    for hit in hits:
        if hit["sort"][0] == anchor:
            by_index.setdefault(hit["_index"], set()).add(hit["_id"])
    return by_index
