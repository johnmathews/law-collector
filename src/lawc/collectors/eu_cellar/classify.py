"""Which CELLAR works the collector takes, and in which languages.

A work is in scope when its CDM types (from SPARQL) make it one of three classes:

- `act_consolidated`: a consolidated version of an act (sector 0). Only one with a
  CELEX: CELLAR also keeps production variants of a consolidation without one
  (`consolidation:2023D2682/20261116_0010010`), which EUR-Lex does not publish.
- `official-journal-act`: an act published in the OJ, L or C series.
- `resource_legal` of sector 3: legislation, including acts published before the OJ
  went act by act (the GDPR).

It is collected in each full-text language (nl, en, de, fr) that has a Formex or XHTML
manifestation, Formex first. Skipped works get a reason and a label from a small fixed
set (`bucket`), for the shared skipped-items counter.

`work_native_id` names the law-collector work a CELLAR work belongs to: its own UUID,
or for a consolidation the series of its base act, `consolidated:<base CELEX>`
(docs/sources/eu-cellar.md §5). Discovery and `parse` both call it, on the same
metadata, so they agree.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date

ACT_CONSOLIDATED = "act_consolidated"
OJ_ACT = "official-journal-act"
RESOURCE_LEGAL = "resource_legal"
CLASSES = (ACT_CONSOLIDATED, OJ_ACT, RESOURCE_LEGAL)
SCOPE_HINTS = frozenset(CLASSES)  # a feed entry with none of these classes is skipped

OUT_OF_SCOPE = "out_of_scope_class"
NO_CELEX = "no_celex"
NO_TEXT = "no_text_language"
NO_METADATA = "no_metadata"
NO_BASE_ACT = "no_base_act"
NO_START_DATE = "no_start_date"
"""CELLAR's answers leave out the dates of some acts for a time (eu-cellar.md §3.1)."""
SERIES_PREFIX = "consolidated:"
DELETE_NOTIFICATION = "delete_notification"

# CELLAR's language codes for the four full-text languages, in collection order.
LANGUAGES: dict[str, str] = {"nl": "NLD", "en": "ENG", "de": "DEU", "fr": "FRA"}
FORMATS = ("fmx4", "xhtml")  # preference order
CDM = "http://publications.europa.eu/ontology/cdm#"

_BUCKETS: tuple[tuple[str, str], ...] = (
    (ACT_CONSOLIDATED, ACT_CONSOLIDATED),
    (OJ_ACT, OJ_ACT),
    ("procurement", "procurement"),
    ("case-law", "case-law"),
    ("preparatory", "preparatory"),
    ("publication_general", "publication"),
    ("signature", "signature"),
)


def bucket(classes: Iterable[str]) -> str:
    """The metric label for a set of CDM class names (local names, no namespace)."""
    names = set(classes)
    for marker, label in _BUCKETS:
        if any(marker in name for name in names):
            return label
    if RESOURCE_LEGAL in names:
        return RESOURCE_LEGAL
    return "other"


def types_of(metadata: Mapping[str, Sequence[str]]) -> frozenset[str]:
    """The work's CDM types as local names."""
    return frozenset(value.removeprefix(CDM) for value in metadata.get("type", ()))


@dataclass(frozen=True, slots=True)
class Classified:
    """The decision for one work: its class and languages, or why it is skipped."""

    cellar_id: str
    cls: str | None
    bucket: str
    skip_reason: str | None = None
    languages: dict[str, str] = field(default_factory=dict)  # "en" -> "fmx4" or "xhtml"
    formats: dict[str, tuple[str, ...]] = field(default_factory=dict)  # "en" -> available


def base_celex(metadata: Mapping[str, Sequence[str]]) -> str | None:
    """The CELEX of a consolidation's base act, when the metadata names exactly one."""
    values = {value.strip() for value in metadata.get("based_on_celex", ()) if value.strip()}
    return values.pop() if len(values) == 1 else None


def work_native_id(cls: str, cellar_id: str, metadata: Mapping[str, Sequence[str]]) -> str | None:
    """The native id of the work a CELLAR work is part of: its UUID, or for a
    consolidation its base act's series. None for a consolidation without one base act."""
    if cls != ACT_CONSOLIDATED:
        return cellar_id
    base = base_celex(metadata)
    return f"{SERIES_PREFIX}{base}" if base is not None else None


def read_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _first_date(metadata: Mapping[str, Sequence[str]], *keys: str) -> date | None:
    dates = (read_date(next(iter(metadata.get(key, ())), None)) for key in keys)
    return next((found for found in dates if found is not None), None)


def publication_date(cls: str, metadata: Mapping[str, Sequence[str]]) -> date | None:
    """The day an act was published. An act of the Official Journal by act has one
    `date_publication`; an older one has the `issue_date` of each issue it was in."""
    if cls == OJ_ACT:
        return _first_date(metadata, "date_publication")
    return _first_date(metadata, "issue_date", "date_publication")


def act_date(cls: str, metadata: Mapping[str, Sequence[str]]) -> date | None:
    """The date an act's text starts from: its publication, else the date of the document."""
    published = publication_date(cls, metadata)
    return published or _first_date(metadata, "issue_date", "date_document")


def _class(types: frozenset[str], metadata: Mapping[str, Sequence[str]]) -> str | None:
    if ACT_CONSOLIDATED in types:
        return ACT_CONSOLIDATED
    if OJ_ACT in types:
        return OJ_ACT
    if RESOURCE_LEGAL in types and "3" in metadata.get("sector", ()):
        return RESOURCE_LEGAL
    return None


def text_formats(metadata: Mapping[str, Sequence[str]]) -> dict[str, tuple[str, ...]]:
    """Per full-text language, the text formats CELLAR lists, in preference order."""
    listed = {tuple(value.split("|", 1)) for value in metadata.get("format", ()) if "|" in value}
    out: dict[str, tuple[str, ...]] = {}
    for language, code in LANGUAGES.items():
        available = tuple(name for name in FORMATS if (code, name) in listed)
        if available:
            out[language] = available
    return out


def classify(cellar_id: str, metadata: Mapping[str, Sequence[str]]) -> Classified:
    """Decide what to collect of one work from its grouped SPARQL metadata."""
    types = types_of(metadata)
    cls = _class(types, metadata)
    if cls is None:
        return Classified(cellar_id, None, bucket(types), OUT_OF_SCOPE)
    if cls == ACT_CONSOLIDATED and not metadata.get("celex"):
        return Classified(cellar_id, None, cls, NO_CELEX)
    if cls == ACT_CONSOLIDATED and base_celex(metadata) is None:
        return Classified(cellar_id, None, cls, NO_BASE_ACT)
    formats = text_formats(metadata)
    if not formats:
        return Classified(cellar_id, None, cls, NO_TEXT)
    # A consolidation is taken without a date: its file can hold it.
    if cls != ACT_CONSOLIDATED and act_date(cls, metadata) is None:
        return Classified(cellar_id, None, cls, NO_START_DATE)
    languages = {language: available[0] for language, available in formats.items()}
    return Classified(cellar_id, cls, cls, None, languages, formats)
