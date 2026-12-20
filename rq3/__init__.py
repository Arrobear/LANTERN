"""Expose the RQ3 runner when invoked from the replication package root."""

from pathlib import Path

__path__.append(str(Path(__file__).resolve().parent / "rq3"))
