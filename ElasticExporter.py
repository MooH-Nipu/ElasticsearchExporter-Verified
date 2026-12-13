#!/usr/bin/env python3
"""Export one Elasticsearch index (or wildcard) to NDJSON, resumably.

Paging lives in ExportSearch, file/CSV artifacts in ExportArtifacts, hit shaping
in ExportSource. Every public name below stays importable from here, so the CLI,
the web layer and the existing tests keep calling `ElasticExporter.<name>`.
"""

import json
import os
import traceback

from ExportArtifacts import (
    CalcChecksum,
    CountExported,
    CountLines,
    FinishFolder,
    MakeFolders,
    convertCSV,
)
from ExportArtifacts import (
    LoadCheckpoint as LoadCheckpoint,
)
from ExportArtifacts import (
    SaveCheckpoint as SaveCheckpoint,
)
from ExportArtifacts import (
    TruncateLines as TruncateLines,
)
from ExportArtifacts import (
    convertCSV_FlattenDict as convertCSV_FlattenDict,
)
from ExportArtifacts import (
    convertCSV_FlattenItem as convertCSV_FlattenItem,
)
from ExportArtifacts import (
    convertCSV_ReadJSONFile as convertCSV_ReadJSONFile,
)
from ExportArtifacts import (
    convertCSV_WriteCSVFile as convertCSV_WriteCSVFile,
)
from ExportSearch import (
    GetListGroups,
    IndexExists,
    ResumeFilter,
    RunExport,
    _ClosePit,
    _OpenPit,
    _ResumeState,
    _SearchQuery,
    _SortClause,
)
from ExportSearch import (
    _rate as _rate,
)
from ExportSearch import (
    progress_line as progress_line,
)
from ExportSearch import (
    write_progress as write_progress,
)

# Re-exported for callers that reach these through `ElasticExporter.<name>`.
from ExportSource import convert_timestamps as convert_timestamps
from ExportSource import export_item, filter_hits, source_search_kwargs
from ExportSource import project_source as project_source

__all__ = [
    "CalcChecksum",
    "CountExported",
    "CountLines",
    "FinishFolder",
    "LoadCheckpoint",
    "MakeFolders",
    "SaveCheckpoint",
    "TruncateLines",
    "convertCSV",
    "convertCSV_FlattenDict",
    "convertCSV_FlattenItem",
    "convertCSV_ReadJSONFile",
    "convertCSV_WriteCSVFile",
    "convert_timestamps",
    "export_item",
    "filter_hits",
    "project_source",
    "source_search_kwargs",
    "GetListGroups",
    "IndexExists",
    "ResumeFilter",
    "RunExport",
    "_ClosePit",
    "_OpenPit",
    "_ResumeState",
    "_SearchQuery",
    "_SortClause",
    "_rate",
    "progress_line",
    "write_progress",
    "SearchGroup",
    "WriteResults",
    "ProcessGroup",
    "ExportIndex",
    "ProcessIndex",
    "ProcessMultipleIndexes",
]


def SearchGroup(
    es,
    index_name,
    settings,
    field_filter,
    TotalExported=0,
    ExcludeField=False,
    AllItems=False,
):
    print("Exporting : %s for index %s" % (field_filter, index_name))
    export_file = settings["fullpath"] + "/" + field_filter + ".ndjson"
    checkpoint_file = export_file + ".checkpoint"
    resume = _ResumeState(settings, field_filter, export_file, checkpoint_file)
    multi = any(c in index_name for c in "*?,") or index_name == "_all"
    pit = _OpenPit(es, index_name, settings.get("pit_keepalive", "5m"))
    try:
        query = _SearchQuery(settings, field_filter, ExcludeField, AllItems)["query"]
        if resume:
            # a fresh PIT means the old search_after cursor is worthless: re-enter at
            # the last completed timestamp and drop the docs already on disk.
            query = ResumeFilter(query, settings, resume, multi)
        return RunExport(
            {
                "es": es,
                "settings": settings,
                "query": query,
                "pit": pit,
                "sort": _SortClause(settings),
                "source": source_search_kwargs(settings),
                "group": field_filter,
                "export_file": export_file,
                "checkpoint_file": checkpoint_file,
                "resume": resume,
                "multi": multi,
                "exclude": ExcludeField,
                "write": WriteResults,
            }
        )
    finally:
        _ClosePit(es, pit)


def _Anchor(page):
    """Highest timestamp on the page plus every _id sharing it, for resume."""
    if not page or not isinstance(page[-1].get("sort"), list):
        return None, []
    anchor_ts = page[-1]["sort"][0]
    same = [
        hit
        for hit in page
        if isinstance(hit.get("sort"), list) and hit["sort"][0] == anchor_ts
    ]
    return anchor_ts, [hit["_id"] for hit in same]


def _AppendPage(settings, field_filter, hits):
    path = settings["fullpath"] + "/" + field_filter + ".ndjson"
    with open(path, "a", encoding="utf-8") as out:
        for hit in hits:
            item = export_item(
                hit,
                settings.get("export_fields"),
                settings.get("timestamp", "@timestamp"),
                settings.get("export_utc_offset", 7),
            )
            out.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
            out.write("\n")


def _CountMismatch(total, expected, IgnoreCount, ExcludeField):
    if total == expected or IgnoreCount or ExcludeField:
        return None
    print("Got a different count of results")
    print(total)
    print(expected)
    return {"failed": True, "message": "Got a different number of results"}


def WriteResults(
    settings, field_filter, expected, results, IgnoreCount=False, ExcludeField=False
):
    if results["timed_out"]:
        print("search timed out")
        return {"failed": True, "message": "search timed out"}
    if results["_shards"]["failed"]:
        print("some shards failed")
        return {"failed": True, "message": "some shards failed"}
    total = results["hits"]["total"]
    total = total["value"] if isinstance(total, dict) else total
    mismatch = _CountMismatch(total, expected, IgnoreCount, ExcludeField)
    if mismatch:
        return mismatch

    page = results["hits"]["hits"]
    hits = page
    if settings.get("output_filter_field"):
        hits = filter_hits(
            hits, settings["output_filter_field"], settings["output_filter_value"]
        )
    _AppendPage(settings, field_filter, hits)

    anchor_ts, anchor_ids = _Anchor(page)
    message = {
        "failed": False,
        "message": "completed",
        "written": len(hits),
        "ts": anchor_ts,
        "ids": anchor_ids,
    }
    if page and isinstance(page[-1].get("sort"), list):
        message["sort"] = page[-1]["sort"]
    return message


def ProcessGroup(es, index_name, settings, group, ExcludeField=False, AllItems=False):
    message = SearchGroup(
        es, index_name, settings, group, ExcludeField=ExcludeField, AllItems=AllItems
    )
    source = settings["fullpath"] + "/" + group + ".ndjson"
    if message["failed"]:
        print(message)
        # keep the partial ndjson + checkpoint so the next run continues instead of restarting
        _KeepPartial(source)
        return
    if message["message"] == "search returned 0 results":
        return
    _WriteGroupChecksum(settings, group, source)


def _KeepPartial(source):
    if os.path.exists(source) and os.path.getsize(source):
        print("Keeping partial file %s, rerun to resume" % source)


def _WriteGroupChecksum(settings, group, source):
    file_sha1, filesize = CalcChecksum(source)
    file_lc = CountLines(source)
    checksums = {
        group + ".ndjson": {"sha1": file_sha1, "size": filesize, "events": file_lc}
    }
    print("Exported file stats : %s" % checksums)
    with open(
        settings["fullpath"] + "/" + group + ".checksums", "w", encoding="utf-8"
    ) as f:
        f.write(json.dumps(checksums))


def _ExportOne(es, settings, group, ExcludeField=False, AllItems=False):
    """Export + checksum one group unless its checksums file already exists."""
    file_ndjson = settings["fullpath"] + "/" + group + ".ndjson"
    file_sha = settings["fullpath"] + "/" + group + ".checksums"
    if os.path.exists(file_sha):
        return
    if os.path.exists(file_ndjson) and not os.path.exists(file_ndjson + ".checkpoint"):
        print("Removing file %s and re-exporting results" % file_ndjson)
        os.remove(file_ndjson)
    ProcessGroup(
        es,
        settings["index_name"],
        settings,
        group,
        ExcludeField=ExcludeField,
        AllItems=AllItems,
    )
    _ConvertIfCSV(settings, file_ndjson, file_sha)


def _ConvertIfCSV(settings, file_ndjson, file_sha):
    if not (settings["export-csv"] and os.path.isfile(file_sha)):
        return
    fields = settings.get("export_fields")
    convertCSV(
        file_ndjson,
        remove_source=True,
        event_keys=fields if isinstance(fields, list) else None,
    )


def ExportIndex(
    es, settings, TimeSeries, ExcludeField=False, AllItems=True, Debug=False
):
    if settings.get("NoGroup"):
        print("No time field - based on NoGroup in settings")
        ExcludeField = False  # all in one export
        AllItems = True
    if not IndexExists(es, settings["index_name"]):
        print("Index does not exist : %s" % settings["index_name"])
    if settings["debug"]:
        print("ExportIndex : %s" % settings)
    MakeFolders(settings)
    if not AllItems:
        _ExportGroups(es, settings)
    # again for results with no group
    _ExportOne(
        es,
        settings,
        settings["FileNameOther"],
        ExcludeField=ExcludeField,
        AllItems=AllItems,
    )


def _ExportGroups(es, settings):
    group_list = GetListGroups(es, settings["index_name"], settings)
    if settings["debug"]:
        print(len(group_list))
    for group in group_list:
        if settings["debug"]:
            print("%s : %s" % (group, f"{group_list[group]:,}"))
        _ExportOne(es, settings, group)


def _PreparePaths(settings):
    settings["output_name"] = settings.get("output_name") or settings[
        "index_name"
    ].replace("*", "all")
    index_folder = settings["index_name"].replace("*", "all")
    settings["fullpath"] = (
        settings["backup_folder"] + "/" + index_folder + "/" + settings["output_name"]
    )
    settings["all_checksum"] = settings["fullpath"] + "/all.checksums"


def _VerifyExport(settings, matched):
    exported = CountExported(settings)
    if exported == matched:
        print(
            "VERIFIED: exported %s of %s matched documents"
            % (f"{exported:,}", f"{matched:,}")
        )
    else:
        print(
            "MISMATCH: exported %s of %s matched documents"
            % (f"{exported:,}", f"{matched:,}")
        )


def _ExportAndVerify(es, settings, AllItems):
    matched = es.count(index=settings["index_name"], query=settings["query_filter"])[
        "count"
    ]
    print("Query matched %s documents" % f"{matched:,}")
    if input("Continue export? [y/N]: ").strip().lower() not in ("y", "yes"):
        print("Export cancelled")
        return
    try:
        ExportIndex(es, settings, "none", AllItems=AllItems)
        # writes 'all.checksums' so a rerun does not export the same folder twice
        FinishFolder(settings, matched)
        _VerifyExport(settings, matched)
    except Exception as error:  # noqa: BLE001 - one bad index must not abort the batch
        print(f"Export failed in ProcessIndex: {error}")
        traceback.print_exc()


def ProcessIndex(settings, AllItems=True):
    """Count, confirm, export and verify one index; a done folder is skipped."""
    es = settings["es"]
    _PreparePaths(settings)
    if not IndexExists(es, settings["index_name"]):
        print("Index does not exist : %s" % settings["index_name"])
    elif os.path.exists(settings["all_checksum"]):
        print("found an all.checksums file, skipping folder %s" % settings["fullpath"])
    else:
        _ExportAndVerify(es, settings, AllItems)


def ProcessMultipleIndexes(settings):
    res = settings["es"].indices.get(index=settings["index_name"])
    print("Selected %s indices to export" % len(res.keys()))
    for index_name in res:
        count = settings["es"].count(index=index_name)["count"]
        print("Found index %s which contains %s documents" % (index_name, f"{count:,}"))
    for index_name in res:
        settings["index_name"] = index_name
        ProcessIndex(settings)


if __name__ == "__main__":
    print(
        "This is the ElasticExporter library - please use ElasticExporterCLI.py instead"
    )
