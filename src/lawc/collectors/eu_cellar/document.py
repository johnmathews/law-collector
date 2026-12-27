"""One CELLAR expression to a `NormalizedDocument` (docs/sources/eu-cellar.md §5).

`parse_document` is pure: it reads the raw bytes (a Formex ZIP, XHTML or a ZIP of XHTML) and the
reference's hints, where discovery put the CELLAR UUID and the work's SPARQL metadata as
`{key: [values]}`.

- Work: the CELLAR UUID, or for a consolidation its base act's series,
  `consolidated:<base CELEX>` (`classify.work_native_id`), so successive consolidations
  are versions of one work; the class as its type; the aliases (`cellar`, `celex`,
  `eli`, `oj`, `consolidation`; never checked against a shape, F23); the metadata for all
  24 languages (titles) and, for a series, its base act.
- Expression: `<uuid>.<language>`, the dates by class, and `authoritative`: true for an
  OJ act and a sector-3 act (the Official Journal has legal force), false for a
  consolidation, which has none (F17). `authentic_url` is the OJ PDF through ELI. A
  consolidation's own identifiers and amending acts are expression metadata.
- Provisions: from `formex.read_formex`, `xhtml.read_xhtml` or `xhtml.read_xhtml_zip`.
"""

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from pydantic import JsonValue

from lawc.collectors.base import (
    Alias,
    NormalizedDocument,
    NormalizedExpression,
    NormalizedWork,
    ParseError,
    RawSnapshot,
)
from lawc.collectors.eu_cellar.classify import (
    ACT_CONSOLIDATED,
    CLASSES,
    LANGUAGES,
    OJ_ACT,
    types_of,
    work_native_id,
)
from lawc.collectors.eu_cellar.formex import ZIP_MAGIC, declared_family, read_formex
from lawc.collectors.eu_cellar.sparql import CELLAR_URI, cellar_id
from lawc.collectors.eu_cellar.xhtml import is_xhtml_zip, read_xhtml, read_xhtml_zip

JURISDICTION = "EU"
XHTML = "xhtml"
OPEN_END = date(9999, 12, 31)
LEGAL_VALUE = (
    "none: a consolidated text is a documentation tool with no legal effect; the authentic "
    "acts are those published in the Official Journal"
)
_XHTML_STARTS = (b"<?xml", b"<!DOCTYPE html", b"<html")

Metadata = Mapping[str, Sequence[str]]


def _is_xhtml(body: bytes) -> bool:
    head = body.lstrip()[:200]
    return head.startswith(_XHTML_STARTS) and b"<html" in body[:4096]


def declared_schema(body: bytes) -> str | None:
    """The format version the file declares: `formex-05`/`formex-06`, `xhtml`, or None."""
    if body.startswith(ZIP_MAGIC):
        return XHTML if is_xhtml_zip(body) else declared_family(body)
    if _is_xhtml(body):
        return XHTML
    return None


def _first(metadata: Metadata, key: str) -> str | None:
    values = metadata.get(key) or ()
    return values[0] if values else None


def _date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _compact(value: str | None) -> date | None:
    """A Formex date, `YYYYMMDD`."""
    if not value or len(value) != 8 or not value.isdigit():
        return None
    try:
        return date(int(value[:4]), int(value[4:6]), int(value[6:]))
    except ValueError:
        return None


def _hints(raw: RawSnapshot) -> tuple[str, str, str, str, Metadata]:
    """The reference's CELLAR UUID, class, language code, format and SPARQL metadata."""
    hints: Mapping[str, Any] = raw.ref.hints
    uuid, cls, code, fmt, metadata = (
        hints.get("cellar_id"),
        hints.get("class"),
        hints.get("language_code"),
        hints.get("format"),
        hints.get("metadata"),
    )
    if not (
        isinstance(uuid, str)
        and cellar_id(CELLAR_URI + uuid) == uuid
        and cls in CLASSES
        and isinstance(code, str)
        and isinstance(fmt, str)
        and isinstance(metadata, dict)
    ):
        msg = (
            f"{raw.ref.native_id}: the reference's hints lack its CELLAR id, class, language "
            "code, format or SPARQL metadata (discovery puts them there)"
        )
        raise ParseError(msg)
    return uuid, str(cls), code, fmt, metadata


def _aliases(uuid: str, metadata: Metadata) -> tuple[Alias, ...]:
    pairs: list[tuple[str, str]] = [("cellar", uuid)]
    pairs += [("celex", value) for value in metadata.get("celex", ())]
    pairs += [("eli", value) for value in metadata.get("eli", ())]
    for value in metadata.get("id_document", ()):
        scheme, _, rest = value.partition(":")
        if scheme in ("oj", "consolidation") and rest:
            pairs.append((scheme, rest))
    pairs += [("oj", value) for value in metadata.get("oj_reference", ())]
    unique = list(dict.fromkeys(pairs))
    return tuple(Alias(scheme=scheme, value=value) for scheme, value in unique)


def _titles(metadata: Metadata) -> dict[str, str]:
    titles: dict[str, str] = {}
    for value in metadata.get("title", ()):
        code, _, title = value.partition("|")
        if code and title.strip() and code not in titles:
            titles[code] = " ".join(title.split())
    return titles


def _collection(metadata: Metadata) -> str | None:
    uri = _first(metadata, "oj_collection") or _first(metadata, "issue_collection")
    return uri.rpartition("/")[2] if uri else None


def _json(values: Sequence[str]) -> list[JsonValue]:
    """A list of strings as JSON (`list` is invariant, so `list[str]` is not one)."""
    return list(values)


def _dated(metadata: Metadata) -> dict[str, JsonValue]:
    """The CELEX, document date and entry-into-force dates: one act's, or one version's."""
    out: dict[str, JsonValue] = {}
    for key in ("celex", "date_document"):
        if value := _first(metadata, key):
            out[key] = value
    if entry := list(metadata.get("date_entry_into_force", ())):
        out["dates_entry_into_force"] = _json(entry)
    return out


def _work_metadata(cls: str, metadata: Metadata) -> dict[str, JsonValue]:
    """What every version of the work shares. For a consolidation series that is the base
    act; which consolidation an expression is goes in `_version_metadata`."""
    titles = _titles(metadata)
    out: dict[str, JsonValue] = {
        "class": cls,
        "cdm_types": _json(sorted(types_of(metadata) - {"work"})),
        "titles": dict(sorted(titles.items())),
        "languages": _json(sorted(titles)),
    }
    if value := _first(metadata, "sector"):
        out["sector"] = value
    if cls != ACT_CONSOLIDATED:
        out.update(_dated(metadata))
        if collection := _collection(metadata):
            out["oj_collection"] = collection
        return out
    base: dict[str, JsonValue] = {}
    if (uri := _first(metadata, "based_on")) and (base_id := cellar_id(uri)):
        base["cellar"] = base_id
    if value := _first(metadata, "based_on_celex"):
        base["celex"] = value
    if value := _first(metadata, "based_on_eli"):
        base["eli"] = value
    if base:
        out["base_act"] = base
    out["legal_value"] = LEGAL_VALUE
    return out


def _version_metadata(uuid: str, metadata: Metadata) -> dict[str, JsonValue]:
    """Which consolidation an expression of a series is: its own identifiers and acts."""
    out: dict[str, JsonValue] = {"cellar": uuid, **_dated(metadata)}
    if value := _first(metadata, "eli"):
        out["eli"] = value
    for value in metadata.get("id_document", ()):
        scheme, _, rest = value.partition(":")
        if scheme == "consolidation" and rest:
            out["consolidation_number"] = rest
            break
    if value := _first(metadata, "date_consolidated"):
        out["consolidation_date"] = value
    base_celex = set(metadata.get("based_on_celex", ()))
    out["amending_acts"] = _json(sorted(set(metadata.get("consolidates_celex", ())) - base_celex))
    return out


def _valid_from(
    cls: str, metadata: Metadata, consolidation: Mapping[str, str]
) -> tuple[date, bool]:
    if cls == ACT_CONSOLIDATED:
        start = _date(_first(metadata, "date_consolidated")) or _compact(consolidation.get("start"))
        if start is not None:
            return start, True
    else:
        for key in (
            ("date_publication", "issue_date")
            if cls == OJ_ACT
            else ("issue_date", "date_publication")
        ):
            if (found := _date(_first(metadata, key))) is not None:
                return found, False
    if (document_date := _date(_first(metadata, "date_document"))) is not None:
        return document_date, False
    msg = "the metadata gives no date to start the expression's validity"
    raise ParseError(msg)


def _authentic_url(cls: str, metadata: Metadata, code: str) -> str | None:
    eli = _first(metadata, "based_on_eli" if cls == ACT_CONSOLIDATED else "eli")
    if not eli or not eli.endswith("/oj"):
        return None
    return f"{eli}/{code.lower()}/pdf"


def _gazette_ref(cls: str, metadata: Metadata) -> str | None:
    if cls == ACT_CONSOLIDATED:
        return None
    if reference := _first(metadata, "oj_reference"):
        return reference
    for value in metadata.get("id_document", ()):
        if value.startswith("oj:"):
            return value.removeprefix("oj:")
    return None


def parse_document(raw: RawSnapshot, *, schema_versions: Sequence[str]) -> NormalizedDocument:
    """Parse one expression. ParseError for a file or reference it cannot read."""
    uuid, cls, code, fmt, metadata = _hints(raw)
    native_id = work_native_id(cls, uuid, metadata)
    if native_id is None:
        msg = f"{uuid}: a consolidation whose metadata names no single base act CELEX"
        raise ParseError(msg)
    language = raw.ref.language
    if language not in LANGUAGES or LANGUAGES[language] != code:
        msg = f"{raw.ref.native_id}: the reference's language {language!r} is not collected"
        raise ParseError(msg)
    consolidation: dict[str, str] = {}
    expression_metadata: dict[str, JsonValue] = {"format": fmt}
    if cls == ACT_CONSOLIDATED:
        expression_metadata.update(_version_metadata(uuid, metadata))
    zipped = raw.body.startswith(ZIP_MAGIC)
    zipped_xhtml = zipped and is_xhtml_zip(raw.body)
    if zipped and not zipped_xhtml:
        formex = read_formex(raw.body)
        declared, title, units = formex.family, formex.title, formex.units
        source_format, file_language = "formex", formex.language
        consolidation = formex.consolidation
        if formex.schema_file:
            expression_metadata["schema_file"] = formex.schema_file
        if consolidation:
            expression_metadata["consolidation_period"] = dict(consolidation)
    elif zipped_xhtml or _is_xhtml(raw.body):
        xhtml = read_xhtml_zip(raw.body) if zipped_xhtml else read_xhtml(raw.body)
        declared, title, units = XHTML, xhtml.title, xhtml.units
        source_format, file_language = XHTML, xhtml.language
    else:
        msg = "the file is neither a Formex ZIP nor XHTML"
        raise ParseError(msg)
    if declared is None or declared not in schema_versions:
        msg = (
            f"the file declares schema {declared!r}, which source.toml does not list "
            f"({', '.join(schema_versions)})"
        )
        raise ParseError(msg)
    if file_language is not None and file_language.lower() != language:
        msg = f"the file is in language {file_language!r}, but the reference asked for {language!r}"
        raise ParseError(msg)
    provisions = units.provisions()
    if not provisions:
        msg = f"{raw.ref.native_id}: the file has no text"
        raise ParseError(msg)

    valid_from, declared_dates = _valid_from(cls, metadata, consolidation)
    end = _date(_first(metadata, "date_end_of_validity"))
    valid_to = None
    if cls != ACT_CONSOLIDATED and end is not None and end != OPEN_END and end >= valid_from:
        valid_to = end + timedelta(days=1)
    published_on = None
    if cls != ACT_CONSOLIDATED:
        published_on = _date(_first(metadata, "date_publication") or _first(metadata, "issue_date"))
    work = NormalizedWork(
        jurisdiction=JURISDICTION,
        native_id=native_id,
        type=cls,
        aliases=_aliases(uuid, metadata),
        metadata=_work_metadata(cls, metadata),
    )
    expression = NormalizedExpression(
        native_id=f"{uuid}.{language}",
        language=language,
        title=_titles(metadata).get(code) or title,
        valid_from=valid_from,
        valid_to=valid_to,
        published_on=published_on,
        gazette_ref=_gazette_ref(cls, metadata),
        source_declared=declared_dates,
        authoritative=cls != ACT_CONSOLIDATED,
        authentic_url=_authentic_url(cls, metadata, code),
        source_url=raw.source_url,
        retrieved_at=raw.retrieved_at,
        raw_sha256=raw.sha256,
        source_format=source_format,
        schema_version=declared,
        metadata=expression_metadata,
    )
    return NormalizedDocument(work=work, expression=expression, provisions=tuple(provisions))
