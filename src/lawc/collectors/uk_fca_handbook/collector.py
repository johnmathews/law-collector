"""The FCA Handbook, the technical standards and the glossary, a copy every day.

The API refuses a question about a past date, so a day without a copy is lost. This collector has
no reader yet: a run keeps the answers (`lawc.runs.collect_only`). Two trees name the chapters, and
one answer holds all below a chapter. The first copy asks for every chapter, and a later one for
those that may have changed and a seventh of the others. docs/sources/uk-fca-handbook.md.
"""

import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from lawc.collectors.base import (
    CollectorError,
    CollectorWithoutReader,
    DocRef,
    Fetched,
    RawSnapshot,
    Route,
    SourceHttp,
)
from lawc.fetch.request import request_key

if TYPE_CHECKING:
    from lawc.collectors.source_config import SourceConfig

log = logging.getLogger("lawc.collectors.uk_fca_handbook")

HOST = "api.handbook.fca.org.uk"
ROUTE = "api"
GLOSSARY = "glossary"
"""The endpoint, the field that holds the terms, and the name of the one document."""
PROVISIONS = "provision"
NOT_THERE = frozenset({404, 410})

ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
"""The ids that the API takes, as its own page says."""
NO_LONGER = re.compile(r"\[(?:revoked|deleted)\b", re.IGNORECASE)
"""How a list says in a chapter's name that its text is gone: `[revoked by SI 2026/587 ...]`."""
CONTAINERS = frozenset({"blocks", "sourcebook"})
"""The nodes above the chapters."""

SLICES = 7
"""Days in which the slow pass reaches every chapter."""
DATE_LAG = timedelta(days=7)
"""How much older than our last answer a chapter's date may be, and the chapter is asked all the
same: a date in a tree is the day of a change, and the change can be entered later."""

NEVER = "without a text so far"
DATED = "with a new date"
AGAIN = "not there last time"
TURN = "in the slow pass"

NAMED = 3
"""How many chapters a reason names. The log names all."""

NO_ID = "no id"
NOT_TAKEN = "an id that the API does not take"
TWICE = "listed twice"

Node = dict[str, Any]


class TreeError(CollectorError):
    """A list of chapters that is empty, broken or has a gap."""


@dataclass(frozen=True, slots=True)
class Tree:
    """A list of chapters: what a person calls it, its endpoint, the field that holds it, the
    endpoint that gives one of its chapters, the fewest chapters that it names when it is whole,
    the most of them that can be without a text while the list does not say so, and whether an
    empty answer is how the API says that (else only a 404 is)."""

    name: str
    endpoint: str
    field: str
    chapters: str
    fewest: int
    most_not_there: int
    empty_is_an_answer: bool


# They named 979 and 1,357 chapters on 2027-01-01. One in twenty may go, or be without a text,
# before a copy has a gap. Some 24 of the Handbook's answer 404 for good, most of them old lists of
# powers. Of the standards some 76 answer with an empty list, and the names of all but two say why.
TREES = (
    Tree(
        "the Handbook's list",
        "handbook_tree",
        "tree",
        "handbook_chapter",
        fewest=930,
        most_not_there=49,
        empty_is_an_answer=False,
    ),
    Tree(
        "the list of standards",
        "standards_tree",
        "technical_standards",
        "standard",
        fewest=1290,
        most_not_there=67,
        empty_is_an_answer=True,
    ),
)


class FcaHandbookCollector(CollectorWithoutReader):
    emits_withdrawals = False  # a tree marks what is deleted; the reader will have to read it

    def __init__(self, config: "SourceConfig", http: SourceHttp) -> None:
        super().__init__(config, http)
        self._skipped: Counter[str] = Counter()
        self.skipped = self._skipped
        self._left_out: list[str] = []
        self._not_there: Counter[str | None] = Counter()
        self._no_longer = 0
        self._can_be_empty = {
            config.endpoint(tree.chapters) for tree in TREES if tree.empty_is_an_answer
        }
        self._no_glossary = False

    def routes(self) -> Sequence[Route]:
        return (Route(name=ROUTE, description="the FCA's Handbook API", hosts=(HOST,)),)

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        """The glossary, both trees, and of their chapters those that are due (`_due`). With a
        `since` before the oldest date in the trees that is every one.

        A tree that is broken ends the run as failed, but only after all others were asked: what
        they name today cannot be had tomorrow. What else a copy can lack without a failed
        request goes in `gaps`, also at the end: by then the run has fetched every document."""
        self.route(route)  # refuses an unknown route name
        yield self._ref(GLOSSARY, GLOSSARY)
        broken: list[str] = []
        had, again = await self.http.last_answers(), await self.http.to_ask_again()
        asked: Counter[str] = Counter()
        for tree in TREES:
            try:
                answer = await self.http.post_json(self.config.endpoint(tree.endpoint), {})
                nodes = list(_walk(_entries(answer.require_body(), tree.field)))
                chapters = self._chapters(nodes)
            except CollectorError as error:
                broken.append(f"{self.config.endpoint(tree.endpoint)}: {error}")
                continue
            if len(chapters) < tree.fewest:
                self.gaps.append(
                    f"{tree.name} names {len(chapters)} chapters, and at least {tree.fewest} are "
                    "expected"
                )
            for chapter_id, (name, dated) in chapters.items():
                last = had.get(self._key(tree, chapter_id))
                if (why := self._due(chapter_id, dated, last, since, again)) is not None:
                    asked[why] += 1
                    yield self._ref(tree.chapters, chapter_id, name)
            if empty := [_name(node) for node in nodes if _has_a_gap(node)]:
                broken.append(
                    f"{self.config.endpoint(tree.endpoint)}: nothing is listed under "
                    f"{', '.join(empty)}, and the tree does not mark it as deleted"
                )
        self.counted = {
            "chapters asked": dict(asked),
            "chapters without a text": {
                "as the list says": self._no_longer,
                "others": self._not_there.total(),
            },
        }
        log.info("chapters asked: %s", json.dumps(asked, sort_keys=True))
        self._note_what_is_missing()
        if broken:
            raise TreeError("; ".join(broken))

    def _due(
        self,
        chapter_id: str,
        dated: date | None,
        last: datetime | None,
        since: datetime,
        again: Mapping[str, str],
    ) -> str | None:
        """Why a chapter is asked today, or None. `dated` is the newest date that the tree has for
        it, and `last` is when a complete copy last had its text.

        The tree's dates do not show every change, so the slow pass asks for the others in turn.
        A chapter that missed its turn, as that day's copy was not complete, is asked the next
        day. All goes by the day on which the copy began, never by the clock: a later reading has
        to ask the same."""
        began = self.http.copy_began
        if last is None or began is None:
            return NEVER
        zone = ZoneInfo(self.config.schedule.timezone)
        today, had_on, start = (at.astimezone(zone).date() for at in (began, last, since))
        if dated is None or dated >= min(start, had_on - DATE_LAG):
            return DATED
        if chapter_id in again:
            return AGAIN
        missed = today - had_on > timedelta(days=SLICES)
        return TURN if missed or slice_of(chapter_id) == today.toordinal() % SLICES else None

    def _key(self, tree: Tree, chapter_id: str) -> str:
        """What `last_answers` calls the question for a chapter."""
        return request_key(self.config.endpoint(tree.chapters), _question(chapter_id))

    def _note_what_is_missing(self) -> None:
        if self._no_glossary:
            self.gaps.append("the glossary is not there")
        for tree in TREES:
            missing = self._not_there[self.config.endpoint(tree.chapters)]
            if missing > tree.most_not_there:
                self.gaps.append(
                    f"{missing} chapters of {tree.name} are not there, and at most "
                    f"{tree.most_not_there} are expected"
                )
        if count := len(self._left_out):
            more = f" and {count - NAMED} more" if count > NAMED else ""
            self.gaps.append(
                f"{count} chapter{'' if count == 1 else 's'} cannot be asked, as the id is missing "
                f"or wrong: {', '.join(self._left_out[:NAMED])}{more}"
            )

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        assert ref.url is not None  # noqa: S101 - `_ref` gives each one its endpoint
        whole = ref.native_id == GLOSSARY and ref.url == self.config.endpoint(GLOSSARY)
        # The metadata names the instruments behind each rule. It goes when the rule is replaced.
        asked = {} if whole else _question(ref.native_id)
        name = GLOSSARY if whole else PROVISIONS
        can_be_empty = ref.url in self._can_be_empty
        no_longer = NO_LONGER.search(ref.name or "") is not None

        def usable(had: Fetched) -> bool:
            return _is_good(had, name) or (can_be_empty and no_longer and _is_empty(had))

        answer = await self.http.post_json(ref.url, asked, usable=usable)
        empty = can_be_empty and _is_empty(answer)
        if empty and no_longer:
            self._no_longer += 1
        elif empty or answer.result.status in NOT_THERE:
            self._no_glossary |= whole
            self._not_there[ref.url] += 1
            self.ask_again[ref.native_id] = ""
        snapshot = answer.snapshot(ref)
        if not empty:
            _entries(snapshot.body, name)
        return snapshot

    def _ref(self, endpoint: str, native_id: str, name: str | None = None) -> DocRef:
        url = self.config.endpoint(endpoint)
        return DocRef(native_id=native_id, url=url, route=ROUTE, name=name)

    def _chapters(self, nodes: list[Node]) -> dict[str, tuple[str | None, date | None]]:
        """The ids of a tree's chapters, each once, with the name that the tree gives and the newest
        date in or below it. One that cannot be asked is counted and named. One that is marked as
        deleted is asked too: a 404 is an answer, and a gap is for good."""
        found: dict[str, tuple[str | None, date | None]] = {}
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
                name = node.get("name")
                found[chapter_id] = (name if isinstance(name, str) else None, _newest(node))
                continue
            self._skipped[reason] += 1
            if reason != TWICE:
                self._left_out.append(_name(node))
            log.warning("a chapter is left out (%s): %s", reason, _name(node))
        if not found:
            msg = "it names no chapter that can be asked"
            raise TreeError(msg)
        return found


def slice_of(chapter_id: str) -> int:
    """The day in the slow pass on which a chapter has its turn: the same in every process, which
    Python's own `hash` is not."""
    return int.from_bytes(hashlib.sha256(chapter_id.encode()).digest()[:8]) % SLICES


def _question(chapter_id: str) -> dict[str, Any]:
    return {"chapter_id": chapter_id, "is_metadata_required": True}


def _newest(node: Node) -> date | None:
    """The newest date of a node and all below it, or None when no date can be read."""
    dates = []
    for each in (node, *_walk(node["parts"])):
        try:
            dates.append(date.fromisoformat(str(each.get("lastmodifieddate"))[:10]))
        except ValueError:
            continue
    return max(dates, default=None)


def _entries(body: bytes, name: str) -> list[Any]:
    """The list under `name` in an answer. One that is not there or is empty is an error: the copy
    would look complete. Of the standards an empty one is an answer, and never gets here."""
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


def _is_empty(had: Fetched) -> bool:
    """Whether an answer is whole and names no provision, which is how the API says of a standard
    that it has no text (docs/sources/uk-fca-handbook.md §4.1)."""
    if had.result.status in NOT_THERE:
        return False
    try:
        answer = json.loads(had.require_body())
    except (ValueError, CollectorError):
        return False
    return isinstance(answer, dict) and answer.get(PROVISIONS) == []


def _is_good(had: Fetched, name: str) -> bool:
    """Whether an answer from earlier that day needs no second question. A 404 gets one too: a
    fault of the API can look like it, and few chapters have one for good."""
    try:
        _entries(had.require_body(), name)
    except CollectorError:
        return False
    return True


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
