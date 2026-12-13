"""Files, checkpoints, checksums and CSV artifacts produced by an export."""

import csv
import hashlib
import json
import os

from ExportLog import say

BLOCK_SIZE = 65536


def MakeFolders(settings):
    if not os.path.exists(settings["fullpath"]):
        say("making folder : %s" % settings["fullpath"])
        os.makedirs(settings["fullpath"])


def CountLines(filename):
    with open(filename, encoding="utf-8") as f:
        return sum(1 for _ in f)


def LoadCheckpoint(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        say("Unreadable checkpoint %s, starting that group over" % path)
        return None
    if not isinstance(state, dict) or "lines" not in state or not state.get("ts"):
        return None
    return state


def SaveCheckpoint(path, lines, ts, ids, by_index=None):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(
            {
                "lines": lines,
                "ts": ts,
                "ids": sorted(ids),
                "by_index": {k: sorted(v) for k, v in (by_index or {}).items()},
            },
            f,
        )
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def TruncateLines(filename, keep):
    """Drop a partially written trailing page. Returns the number of lines kept."""
    with open(filename, "r+b") as f:
        if keep <= 0:
            f.truncate(0)
            return 0
        offset = seen = 0
        for line in f:
            offset += len(line)
            seen += 1
            if seen >= keep:
                break
        f.truncate(offset)
        return seen


def CalcChecksum(filename):
    """sha1 + size of a finished artifact; OSError is the caller's to handle."""
    hasher = hashlib.sha1()
    with open(filename, "rb") as afile:
        for block in iter(lambda: afile.read(BLOCK_SIZE), b""):
            hasher.update(block)
    return hasher.hexdigest(), os.path.getsize(filename)


def _group_checksums(fullpath):
    checksums = {}
    for name in os.listdir(fullpath):
        if not name.endswith(".checksums"):
            continue
        with open(fullpath + "/" + name, encoding="utf-8") as f:
            checksums.update(json.loads(f.read()))
    return checksums


def FinishFolder(settings, TotalEventCount):
    all_checksums = settings["fullpath"] + "/all.checksums"
    if os.path.exists(all_checksums):
        say("found all.checksums, nothing to do")
        return
    checksums = _group_checksums(settings["fullpath"])
    all_count = sum(record["events"] for record in checksums.values())
    say("Total items : %s" % all_count)
    if all_count == TotalEventCount:
        say("Exported every item in the index")
        say(checksums)
        with open(all_checksums, "w", encoding="utf-8") as f:
            f.write(json.dumps(checksums))
    elif not settings["NoGroup"]:
        say("Exported filtered search")
        say("AllCount                : %s" % all_count)
    else:
        say(settings)
        say("AllCount != TotalEventCount")
        say("AllCount                : %s" % all_count)
        say("TotalEventCount (index) : %s" % TotalEventCount)


def CountExported(settings):
    total = 0
    if not os.path.exists(settings["fullpath"]):
        return total
    for filename in os.listdir(settings["fullpath"]):
        if filename.endswith(".checksums") and filename != "all.checksums":
            with open(
                os.path.join(settings["fullpath"], filename), encoding="utf-8"
            ) as f:
                total += sum(item["events"] for item in json.load(f).values())
    return total


def _csv_value(value):
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    return value


def convertCSV_FlattenDict(item, baseName):
    """{"ip": {"address": "x"}} -> {"ip.address": "x"}"""
    flat = {}
    for key, value in item.items():
        name = baseName + "." + key if baseName else key
        if isinstance(value, dict):
            flat.update(convertCSV_FlattenDict(value, name))
        else:
            flat[name] = _csv_value(value)
    return flat


def convertCSV_FlattenItem(item):
    flat = {}
    for key, value in item.items():
        if isinstance(value, dict):
            flat.update(convertCSV_FlattenDict(value, "" if key == "_source" else key))
        else:
            flat[key] = _csv_value(value)
    return flat


def convertCSV_WriteCSVFile(FileJSON, FileCSV, EventKeys):
    with open(FileCSV, "w", newline="", encoding="utf-8") as output_file:
        dict_writer = csv.DictWriter(
            output_file, fieldnames=EventKeys, restval="", extrasaction="ignore"
        )
        dict_writer.writeheader()
        with open(FileJSON, encoding="utf-8") as f:
            for line in f:
                dict_writer.writerow(convertCSV_FlattenItem(json.loads(line)))


def convertCSV_ReadJSONFile(FileName):
    event_keys = set()
    with open(FileName, encoding="utf-8") as f:
        for line in f:
            event_keys.update(convertCSV_FlattenItem(json.loads(line)))
    return sorted(event_keys)


def convertCSV(FileJSON, remove_source=False, event_keys=None):
    FileCSV = os.path.splitext(FileJSON)[0] + ".csv"
    say("converting file %s to csv" % FileJSON)
    keys = event_keys if event_keys is not None else convertCSV_ReadJSONFile(FileJSON)
    convertCSV_WriteCSVFile(FileJSON, FileCSV, keys)
    if remove_source:
        os.remove(FileJSON)
    return FileCSV
