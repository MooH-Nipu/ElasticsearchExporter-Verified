"""Console output for the exporter CLI, in one place."""

import sys


def say(message):
    """Operator status line; stdout is what the CLI and the web job log capture."""
    sys.stdout.write(str(message) + "\n")
    sys.stdout.flush()


def warn(message):
    """Recoverable cleanup failure: stderr keeps it off the progress line."""
    sys.stderr.write(str(message) + "\n")
    sys.stderr.flush()
