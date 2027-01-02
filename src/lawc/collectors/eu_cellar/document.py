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
from typing import Any, cast

from pydantic import JsonValue

from lawc.collectors.base import (
    DELETED_KEY,
    Alias,
    DocRef,
    KnownVersion,
    NormalizedDocument,
    NormalizedExpression,
    NormalizedProvision,
    NormalizedWork,
    ParseError,
    RawSnapshot,
)
from lawc.collectors.eu_cellar.classify import (
    ACT_CONSOLIDATED,
    CLASSES,
    LANGUAGES,
    OJ_ACT,
    act_date,
    publication_date,
    read_date,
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
_OF_THE_FILE = ("format", "schema_file", "consolidation_period", DELETED_KEY)
"""What an expression's metadata says about the file that its text was read from."""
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
    # An answer can leave the sector out. It is also the first character of the CELEX number.
    if sector := _first(metadata, "sector") or (_first(metadata, "celex") or "")[:1]:
        out["sector"] = sector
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
        start = read_date(_first(metadata, "date_consolidated"))
        if (start := start or _compact(consolidation.get("start"))) is not None:
            return start, True
        found = read_date(_first(metadata, "date_document"))
    else:
        found = act_date(cls, metadata)
    if found is not None:
        return found, False
    msg = "the metadata gives no date to start the expression's validity"
    raise ParseError(msg)


def known_version(ref: DocRef) -> KnownVersion | None:
    """The start and the CELEX number of the version a reference is, from its metadata."""
    cls, metadata = ref.hints.get("class"), ref.hints.get("metadata")
    if not isinstance(cls, str) or not isinstance(metadata, dict):
        return None
    return version_from(cls, cast(Metadata, metadata))


def version_from(cls: str, metadata: Metadata) -> KnownVersion | None:
    """None without a sure date. A consolidated text whose consolidation date is left out gets
    none: the date of the document, which the reader falls back on, can be another day."""
    try:
        valid_from, declared = _valid_from(cls, metadata, {})
    except ParseError:
        return None
    if cls == ACT_CONSOLIDATED and not declared:
        return None
    return KnownVersion(valid_from, _first(metadata, "celex"))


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


def _unstated(
    cls: str, metadata: Metadata, code: str, work: NormalizedWork, expression: NormalizedExpression
) -> tuple[str, ...]:
    """The fields that CELLAR's answer left out: for a time it lacks parts of a work
    (docs/sources/eu-cellar.md §3.1). A list can be short without a sign of it. So titles and
    the acts of a consolidation are always named, and publishing joins them. So is the date of
    an act that can have been in more than one issue of the Official Journal, of which the
    first counts."""
    consolidated = cls == ACT_CONSOLIDATED
    own, own_name = (
        (expression.metadata, "expression.metadata")
        if consolidated
        else (work.metadata, "work.metadata")
    )
    keys = ["celex", "date_document", "dates_entry_into_force"]
    keys += ["eli", "consolidation_number", "consolidation_date"] if consolidated else []
    names = ["work.metadata.titles", "work.metadata.languages"]
    names += [f"{own_name}.{key}" for key in keys if key not in own]
    if not _first(metadata, "sector"):
        names.append("work.metadata.sector")
    if code not in _titles(metadata):
        names.append("expression.title")
    if expression.source_format == XHTML:  # taken only for want of the Formex file
        names.append("expression.text")
        names += [f"expression.metadata.{key}" for key in _OF_THE_FILE]
    if not _first(metadata, "based_on_eli" if consolidated else "eli"):
        names.append("expression.authentic_url")
    if consolidated:
        if not (_first(metadata, "based_on") and _first(metadata, "based_on_eli")):
            names.append("work.metadata.base_act")
        names.append("expression.metadata.amending_acts")
        if read_date(_first(metadata, "date_consolidated")) is None:
            names += ["expression.valid_from", "expression.source_declared"]
        return tuple(names)
    if cls != OJ_ACT or expression.published_on is None:
        names += ["expression.published_on", "expression.valid_from"]
    end = read_date(_first(metadata, "date_end_of_validity"))
    if end is None or (end != OPEN_END and expression.valid_to is None):
        # Not given, or before the answer's own start. 9999-12-31 says that there is no end.
        names.append("expression.valid_to")
    if not _first(metadata, "oj_reference") and (cls == OJ_ACT or expression.gazette_ref is None):
        names.append("expression.gazette_ref")
    if "oj_collection" not in work.metadata:
        names.append("work.metadata.oj_collection")
    return tuple(names)


def stored_provisions(body: bytes) -> Sequence[NormalizedProvision]:
    """The provisions of a stored file, as `parse_document` reads them."""
    if not body.startswith(ZIP_MAGIC):
        units = read_xhtml(body).units
    elif is_xhtml_zip(body):
        units = read_xhtml_zip(body).units
    else:
        units = read_formex(body).units
    provisions = units.provisions()
    if not provisions:
        msg = "the file has no text"
        raise ParseError(msg)
    return provisions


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
    remarks: list[str] = []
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
        remarks = formex.remarks
        if formex.schema_file:
            expression_metadata["schema_file"] = formex.schema_file
        if cls == ACT_CONSOLIDATED:
            expression_metadata[DELETED_KEY] = dict(formex.deleted)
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
    end = read_date(_first(metadata, "date_end_of_validity"))
    valid_to = None
    if cls != ACT_CONSOLIDATED and end is not None and end != OPEN_END and end >= valid_from:
        valid_to = end + timedelta(days=1)
    published_on = None if cls == ACT_CONSOLIDATED else publication_date(cls, metadata)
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
    return NormalizedDocument(
        work=work,
        expression=expression,
        provisions=tuple(provisions),
        unstated=_unstated(cls, metadata, code, work, expression),
        remarks=tuple(remarks),
    )
