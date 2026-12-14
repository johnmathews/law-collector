"""A toy source that proves the collector framework: tests only, never scheduled.

It speaks a tiny JSON API on `toy.example.test`: a change feed (`/changes?since=`) with
added and withdrawn items, a full listing for backfill (`/all?from=&to=`), and one JSON
file per document in two schema versions (`toy-1`, `toy-2`).
"""

from .collector import ToyCollector

COLLECTOR = ToyCollector
