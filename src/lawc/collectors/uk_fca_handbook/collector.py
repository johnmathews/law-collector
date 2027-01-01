"""The FCA Handbook, the technical standards and the glossary, a whole copy every day.

The API refuses a question about a past date, so a day without a copy is lost. This collector has
no reader yet: a run keeps the answers (`lawc.runs.collect_only`). Two trees name the chapters, and
one answer holds all below a chapter. docs/sources/uk-fca-handbook.md.
"""

import json
import logging
import re
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from lawc.collectors.base import (
    CollectorError,
    CollectorWithoutReader,
    DocRef,
    RawSnapshot,
    Route,
    SourceHttp,
)

if TYPE_CHECKING:
    from lawc.collectors.source_config import SourceConfig

log = logging.getLogger("lawc.collectors.uk_fca_handbook")

HOST = "api.handbook.fca.org.uk"
ROUTE = "api"
GLOSSARY = "glossary"
"""The endpoint, the field that holds the terms, and the name of the one document."""
PROVISIONS = "provision"

ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
"""The ids that the API takes, as its own page says."""
CONTAINERS = frozenset({"blocks", "sourcebook"})
"""The nodes above the chapters."""

NO_ID = "no id"
NOT_TAKEN = "an id that the API does not take"
TWICE = "listed twice"

Node = dict[str, Any]


class TreeError(CollectorError):
    """A list of chapters that is empty, broken or has a gap."""


@dataclass(frozen=True, slots=True)
class Tree:
    """A list of chapters: its endpoint, the field that holds it, and the endpoint that gives one
    of its chapters."""

    endpoint: str
    field: str
    chapters: str


TREES = (
    Tree("handbook_tree", "tree", "handbook_chapter"),
    Tree("standards_tree", "technical_standards", "standard"),
)


class FcaHandbookCollector(CollectorWithoutReader):
    emits_withdrawals = False  # a tree marks what is deleted; the reader will have to read it

    def __init__(self, config: "SourceConfig", http: SourceHttp) -> None:
        super().__init__(config, http)
        self._skipped: Counter[str] = Counter()
        self.skipped = self._skipped

    def routes(self) -> Sequence[Route]:
        return (Route(name=ROUTE, description="the FCA's Handbook API", hosts=(HOST,)),)

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        """Everything, whatever `since` is: whether the dates in a tree move with each change of a
        rule is not known yet.

        A tree that is broken ends the run as failed, but only after all others were asked: what
        they name today cannot be had tomorrow."""
        self.route(route)  # refuses an unknown route name
        yield self._ref(GLOSSARY, GLOSSARY)
        broken: list[str] = []
        for tree in TREES:
            try:
                answer = await self.http.post_json(self.config.endpoint(tree.endpoint), {})
                nodes = list(_walk(_entries(answer.require_body(), tree.field)))
                chapters = self._chapters(nodes)
            except CollectorError as error:
                broken.append(f"{self.config.endpoint(tree.endpoint)}: {error}")
                continue
            for chapter_id in chapters:
                yield self._ref(tree.chapters, chapter_id)
            if empty := [_name(node) for node in nodes if _has_a_gap(node)]:
                broken.append(
                    f"{self.config.endpoint(tree.endpoint)}: nothing is listed under "
                    f"{', '.join(empty)}, and the tree does not mark it as deleted"
                )
        if broken:
            raise TreeError("; ".join(broken))

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        assert ref.url is not None  # noqa: S101 - `_ref` gives each one its endpoint
        whole = ref.native_id == GLOSSARY and ref.url == self.config.endpoint(GLOSSARY)
        # The metadata names the instruments behind each rule. It goes when the rule is replaced.
        asked = {} if whole else {"chapter_id": ref.native_id, "is_metadata_required": True}
        snapshot = (await self.http.post_json(ref.url, asked)).snapshot(ref)
        _entries(snapshot.body, GLOSSARY if whole else PROVISIONS)
        return snapshot

    def _ref(self, endpoint: str, native_id: str) -> DocRef:
        return DocRef(native_id=native_id, url=self.config.endpoint(endpoint), route=ROUTE)

    def _chapters(self, nodes: list[Node]) -> list[str]:
        """The ids of a tree's chapters, each once. One that cannot be asked is counted and named.
        One that is marked as deleted is asked too: a 404 is an answer, and a gap is for good."""
        found: dict[str, None] = {}
        for node in nodes:
            if node.get("type") != "chapter":
                continue
            chapter_id = node.get("entityId")
            if chapter_id is None or chapter_id == "":
                reason = NO_ID
            elif not isinstance(chapter_id, str) or not ID.fullmatch(chapter_id):
                reason = NOT_TAKEN
            elif chapter_id in found:
                reason = TWICE
            else:
                found[chapter_id] = None
                continue
            self._skipped[reason] += 1
            log.warning("a chapter is left out (%s): %s", reason, _name(node))
        if not found:
            msg = "it names no chapter that can be asked"
            raise TreeError(msg)
        return list(found)


def _entries(body: bytes, name: str) -> list[Any]:
    """The list under `name` in an answer. One that is not there or is empty is an error: the copy
    would look complete. For a chapter without provisions the API answers 404."""
    try:
        answer = json.loads(body)
    except ValueError as error:
        msg = f"the answer is no JSON: {error}"
        raise CollectorError(msg) from error
    found = answer.get(name) if isinstance(answer, dict) else None
    if not isinstance(found, list) or not found:
        msg = f"the answer has no entries under {name!r}"
        raise CollectorError(msg)
    return found


def _walk(nodes: list[Any]) -> Iterator[Node]:
    """Every node of a tree, in its order."""
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("parts"), list):
            msg = "one of its nodes is broken"
            raise TreeError(msg)
        yield node
        yield from _walk(node["parts"])


def _has_a_gap(node: Node) -> bool:
    return node.get("type") in CONTAINERS and not node["parts"] and not node.get("isDeleted")


def _name(node: Node) -> str:
    """A node as the log and the run's error name it."""
    return f"{str(node.get('name'))[:80]!r} ({str(node.get('entityId'))[:80]!r})"
