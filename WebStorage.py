"""Local output selection and sampled disk headroom (no credentials)."""
import json
import os
import shutil
import tempfile
from pathlib import Path

from WebFiles import InputError


RECOVERY = "Insufficient disk space. Partial files and any checkpoint kept; free space and recount the same query to retry."


def validate_root(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or "\0" in value:
        raise InputError("Invalid output folder.")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise InputError("Choose an absolute folder without parent traversal.")
    path = path.resolve(strict=True)
    if not path.is_dir() or not os.access(path, os.W_OK | os.X_OK):
        raise InputError("Output folder is not a writable directory.")
    return path


def persist_root(sidecar, root):
    file = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=sidecar.parent, delete=False)
    stage = Path(file.name)
    try:
        with file:
            json.dump({"output_root": str(root)}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(stage, sidecar)
    finally:
        stage.unlink(missing_ok=True)


def check_space(directory, remaining):
    if shutil.disk_usage(directory).free <= remaining:
        raise InputError(RECOVERY)
