"""`lawc check-texts`: compare published texts with the source's files, by hand (W88).

    lawc check-texts <source> <document> [...]     these documents, whether they have an open row
    lawc check-texts <source> --open               every document with an open row
    lawc check-texts <source> --contradicts        every document whose file is at odds with itself
    lawc check-texts <source> --other-number       every document with another number than its title
    lawc check-texts <source> --not-checked        every document whose file nothing read again
    lawc check-texts <source> --unknown            the names in the files that nobody knows
    lawc check-texts <source> <document> --right --by WHO --why TEXT

It asks the source for nothing and changes no published text. What it finds goes into
`text_check`, where the daily email and the alert read it: a text that is right settles its rows,
and one that differs has an open row from now on. `--right` says that our text is right although
the comparison differs, or that a person compared it by hand because the comparison fails. That
counts for this file and this text only, and until the comparison finds another difference.
"""

import argparse
import json
import logging
import unicodedata
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource, Registry, UnknownSourceError
from lawc.config import Settings
from lawc.db.models import Source
from lawc.db.models.text_check import CheckState, SettledHow
from lawc.db.text_check import (
    Finding,
    OpenRow,
    Word,
    contradicting,
    open_rows,
    open_texts,
    settle,
    unknown_names,
    unread_texts,
    word_for,
    write_unsaved,
)
from lawc.runs.failures import storable
from lawc.runs.service import RunEnvironment
from lawc.runs.text_check import (
    MAX_DETAIL,
    MAX_NAMES,
    Live,
    compare_live,
    second_reader,
    write_down,
    wrong_in,
)

log = logging.getLogger("lawc.runs")

_STEERS = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_FINE = frozenset({"right", "said", CheckState.CONTRADICTS.value})
EXIT_OK, EXIT_DIFFERS, EXIT_USAGE = 0, 1, 2


def add_check_texts(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    parser = commands.add_parser(
        "check-texts",
        help="compare published texts with the source's stored files a second time; asks the "
        "source for nothing and changes no text",
    )
    parser.add_argument("source")
    parser.add_argument(
        "documents", nargs="*", metavar="DOCUMENT", help="a document's `expression.native_id`"
    )
    parser.add_argument(
        "--open", action="store_true", help="every document that is not settled yet"
    )
    parser.add_argument(
        "--contradicts",
        action="store_true",
        help="every document whose file is at odds with itself; that is no difference",
    )
    parser.add_argument(
        "--other-number",
        action="store_true",
        help="every document with an annex or recital that we give another number than its title "
        "has, by a rule of the reader; that is no difference",
    )
    parser.add_argument(
        "--not-checked",
        action="store_true",
        help="every document whose file nothing read a second time, as it is too large or of "
        "another kind; nobody knows whether these texts are right",
    )
    parser.add_argument(
        "--unknown",
        action="store_true",
        help="compare nothing: the names in the published files that the code does not know",
    )
    parser.add_argument(
        "--right",
        action="store_true",
        help="our text of this one document is right, although it differs from the file or cannot "
        "be compared",
    )
    parser.add_argument("--by", help="with --right: who looked")
    parser.add_argument("--why", help="with --right: how it is known that our text is right")


def _mistake(args: argparse.Namespace, source: RegisteredSource) -> str | None:
    if second_reader(source) is None:
        return f"{source.key} has no second way of reading its files, so nothing can be compared"
    lists = args.open, args.contradicts, args.other_number, args.not_checked, args.unknown
    if sum((*lists, bool(args.documents))) != 1:
        return (
            "name the documents, or give --open for all that are not settled, --contradicts for "
            "all whose file is at odds with itself, --other-number for all with a number that is "
            "not the title's, --not-checked for all whose file nothing read again, or --unknown "
            "for the names that are not known"
        )
    if not args.right:
        return "--by and --why go with --right" if args.by or args.why else None
    if len(args.documents) != 1:
        return "--right is for one document: look at each one"
    if not (args.by or "").strip() or not (args.why or "").strip():
        return "--right needs --by (who looked) and --why (how it is known)"
    return None


def plain(line: str) -> str:
    """`line` with every character that a terminal acts on, or that has no shape, by its JSON
    escape: names and texts come from the source's files."""
    return "".join(
        json.dumps(letter)[1:-1] if unicodedata.category(letter) in _STEERS else letter
        for letter in line
    )


def _why(failure: Exception) -> str:
    return storable(f"{type(failure).__name__}: {failure}")[:MAX_DETAIL]


_HOW = {SettledHow.RIGHT: "our text is right", SettledHow.BY_HAND: "compared by hand"}


def _said(word: Word) -> dict[str, str]:
    at = word.at.isoformat(timespec="seconds")
    return {"how": _HOW[word.how], "by": word.by, "why": word.why, "at": at}


def _shown(document: str, live: Live, finding: Finding | None) -> dict[str, Any]:
    look: dict[str, Any] = {"title": live.title, "page": live.page, "number": live.number}
    if live.by_name:
        look["signs_by_name"] = live.by_name
    if finding is None:
        return {"document": document, "state": "right", **look}
    return {
        "document": document,
        "state": finding.state.value,
        "kinds": finding.kinds,
        "detail": finding.detail,
        **look,
        "raw_sha256": finding.raw_sha256,
    }


async def _check(
    env: RunEnvironment, source: RegisteredSource, source_id: int, document: str
) -> dict[str, Any]:
    """Compare one document, write down what came of it, and say it."""
    async with env.session_factory() as session:
        rows = await open_rows(session, source_id, document)
    live = await compare_live(env.session_factory, env.blobstore, source, document)
    if not live:
        return {"document": document, "state": "not_live"}
    settled, word = await write_down(env.session_factory, source_id, document, rows, live)
    if wrong := wrong_in(live):
        text = next(text for text in live if text.finding == wrong[0])
        shown = _shown(document, text, wrong[0])
        return shown if word is None else {**shown, "said": _said(word)}
    odd = next((text for text in live if text.finding is not None), live[0])
    return {**_shown(document, odd, odd.finding), "settled": settled}


async def _say_right(
    env: RunEnvironment,
    source: RegisteredSource,
    source_id: int,
    document: str,
    by: str,
    why: str,
) -> dict[str, Any] | str:
    """Settle one document by a person's word; or why that is refused."""
    async with env.session_factory() as session:
        rows = await open_rows(session, source_id, document)
        if not rows:
            return f"nothing is open for {document}, so there is nothing to settle"
    try:
        live = await compare_live(env.session_factory, env.blobstore, source, document)
    except Exception as failure:
        return f"the file of {document} cannot be had ({_why(failure)}), so nothing is settled"
    wrong = wrong_in(live)
    if not wrong:
        return f"{document} does not differ any more: `lawc check-texts` without --right settles it"
    refusal, how = _what_it_covers(document, rows, wrong)
    if refusal is not None:
        return refusal
    finding = wrong[0]
    text = next(text for text in live if text.finding == finding)
    async with env.session_factory.begin() as session:
        settled = await settle(
            session, [row.id for row in rows], how, by=by, why=why, finding=finding
        )
        word = await word_for(session, source_id, finding)
    if not settled or word is None:
        return f"{document} was settled by someone else just now"
    return {**_shown(document, text, finding), "settled": settled, "said": _said(word)}


def _what_it_covers(
    document: str, rows: Sequence[OpenRow], wrong: Sequence[Finding]
) -> tuple[str | None, SettledHow]:
    """Why a person's word cannot count for what the comparison says now, or what it says."""
    differs = [finding for finding in wrong if finding.state is CheckState.DIFFERS]
    if differs:
        if len({(finding.raw_sha256, finding.shown_sha256) for finding in wrong}) > 1:
            return (
                f"{document} has {len(wrong)} live texts that are not right, and one word cannot "
                "cover them all: correct our reader and read them again (`lawc reparse`), or mend "
                "the comparison. Then `lawc check-texts` without --right settles it"
            ), SettledHow.RIGHT
        if any(finding != rows[0].finding for finding in wrong):
            return (
                f"{document} differs in another way than what was written down, or our text has "
                "changed since: look at it with `lawc check-texts` without --right, and then say "
                "it again"
            ), SettledHow.RIGHT
        return None, SettledHow.RIGHT
    files = {finding.raw_sha256 for finding in wrong}
    if any(
        row.finding.state is CheckState.DIFFERS and row.finding.raw_sha256 in files for row in rows
    ):
        return (
            f"{document} could not be compared now ({wrong[0].detail}), and has a difference that "
            "was written down: mend the comparison first"
        ), SettledHow.BY_HAND
    seen = next((row.finding for row in rows if row.finding.raw_sha256 in files), None)
    if seen is not None and seen.shown_sha256 not in {finding.shown_sha256 for finding in wrong}:
        return (
            f"our text of {document} is not known to be the one that was written down: look at it "
            "with `lawc check-texts` without --right, and then say it again"
        ), SettledHow.BY_HAND
    return None, SettledHow.BY_HAND


async def _unknown(env: RunEnvironment, source: RegisteredSource) -> list[dict[str, Any]]:
    """The names that the code does not know, as the runs wrote them down."""
    async with env.session_factory() as session:
        names, left_out = await unknown_names(session, source.key)
    reader = second_reader(source)
    lines: list[dict[str, Any]] = [
        {"unknown_name": name, "texts": found.texts, "first_document": found.first}
        for name, found in names.items()
        if reader is not None and not reader.is_known(name)
    ]
    if left_out:
        why = f"a run keeps {MAX_NAMES} names; so often a text had another one"
        lines.append({"left_out": left_out, "detail": why})
    return lines


async def run_check_texts(
    args: argparse.Namespace,
    settings: Settings,
    registry: Registry,
    open_environment: Callable[[Settings], RunEnvironment],
    error: Callable[[str], None],
) -> int:
    """Prints a JSON line for each document. Exit code 0: all are right or settled."""
    try:
        source = registry.get(args.source)
    except UnknownSourceError as unknown:
        error(str(unknown.args[0]))
        return EXIT_USAGE
    if (mistake := _mistake(args, source)) is not None:
        error(mistake)
        return EXIT_USAGE
    env = open_environment(settings)
    try:
        async with env.session_factory() as session:
            source_id = await session.scalar(select(Source.id).where(Source.key == source.key))
            if source_id is None:
                error(f"{source.key} has never run, so it has no texts")
                return EXIT_USAGE
        if args.unknown:
            lines = await _unknown(env, source)
            for line in lines:
                print(plain(json.dumps(line, ensure_ascii=False)))
            return EXIT_DIFFERS if lines else EXIT_OK
        documents = list(dict.fromkeys(args.documents))
        kind = "number" * args.contradicts or "other_number" * args.other_number
        async with env.session_factory.begin() as session:
            if args.open:
                await write_unsaved(session, source.key, source_id)
                documents = [text.native_id for text in await open_texts(session, source_id)]
            elif args.not_checked:
                documents = await unread_texts(session, source.key)
            elif kind:
                documents = await contradicting(session, source_id, kind)
        if args.right:
            [document] = documents
            said = await _say_right(
                env, source, source_id, document, args.by.strip(), args.why.strip()
            )
            if isinstance(said, str):
                error(plain(said))
                return EXIT_USAGE
            print(plain(json.dumps(said, ensure_ascii=False)))
            return EXIT_OK
        states = []
        for document in documents:
            try:
                result = await _check(env, source, source_id, document)
            except Exception as failure:  # its row stays as it was; the next one may do
                log.warning("%s could not be compared", document, exc_info=True)
                result = {"document": document, "state": "no_answer", "detail": _why(failure)}
            if (kind or args.not_checked) and result["state"] == "right":
                continue  # the source has mended its file, or our code can read it by now
            states.append("said" if "said" in result else result["state"])
            print(plain(json.dumps(result, ensure_ascii=False)), flush=True)
    finally:
        await env.aclose()
    fine = _FINE | ({CheckState.NOT_CHECKED.value} if args.not_checked else set())
    return EXIT_OK if all(state in fine for state in states) else EXIT_DIFFERS


__all__ = ["add_check_texts", "run_check_texts"]
