"""SPARQL against CELLAR: the queries the collector sends and how it reads the answers.

Three queries, all SELECT, all answered as `application/sparql-results+json`:

- `metadata_query(ids)`: everything `parse` needs about a batch of works, in long form,
  one distinct row per `(work, key, value)`: CDM types, identifiers, dates, the base act
  and amending acts of a consolidation, the title in every language, and which of the
  four full-text languages has a Formex or XHTML manifestation. It asks for at most
  `METADATA_ROW_CAP` rows; an answer that reaches the cap may be cut short, so the
  collector never uses it and asks for the batch again in halves. `group_metadata`
  turns the rows into `{uuid: {key: [values]}}`, sorted, which discovery hands to
  `parse` in the reference's hints.
- `modified_query(start, end, after=)`: works of the three collected classes whose
  `cmr:lastModificationDate` is in `[start, end)`, ordered by URI and paged by key (the
  works after the last one of the page before): the sweep that covers gaps in the feed,
  and the backfill's day slices (F12).

The CELLAR ids in a query are checked against a strict pattern first, so nothing from a
feed or an earlier answer can change a query's meaning.
"""

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

from lawc.collectors.base import ParseError

CELLAR_URI = "http://publications.europa.eu/resource/cellar/"
PAGE_SIZE = 1000
METADATA_ROW_CAP = 10_000
"""The most rows the metadata query asks for, the endpoint's own cap. A batch of 40 works
needs a few thousand (24 titles, identifiers, dates and formats each, plus one row per
amending act of a consolidation); an answer with this many may have been cut by the
endpoint, and the collector halves the batch instead of using it."""
FULL_TEXT_LANGUAGES = ("NLD", "ENG", "DEU", "FRA")  # CELLAR's codes for nl, en, de, fr
TEXT_FORMATS = ("fmx4", "xhtml")
_CELLAR_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

PREFIXES = """PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
PREFIX cmr: <http://publications.europa.eu/ontology/cdm/cmr#>
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
PREFIX cellar: <http://publications.europa.eu/resource/cellar/>
"""

# (CDM property, key in the grouped metadata): direct properties of the work.
DIRECT = (
    ("rdf:type", "type"),
    ("cdm:resource_legal_id_celex", "celex"),
    ("cdm:resource_legal_eli", "eli"),
    ("cdm:resource_legal_id_sector", "sector"),
    ("cdm:work_id_document", "id_document"),
    ("cdm:work_date_document", "date_document"),
    ("cdm:resource_legal_date_entry-into-force", "date_entry_into_force"),
    ("cdm:resource_legal_date_end-of-validity", "date_end_of_validity"),
    ("cdm:official-journal-act_date_publication", "date_publication"),
    ("cdm:resource_legal_reference_oj-act", "oj_reference"),
    ("cdm:official-journal-act_part_of_collection_document", "oj_collection"),
    ("cdm:act_consolidated_date", "date_consolidated"),
    ("cdm:act_consolidated_based_on_resource_legal", "based_on"),
    ("cdm:act_consolidated_consolidates_resource_legal", "consolidates"),
    ("cmr:lastModificationDate", "modified"),
)
# (path from the work to a linked work's property, key).
LINKED = (
    ("cdm:act_consolidated_based_on_resource_legal/cdm:resource_legal_id_celex", "based_on_celex"),
    ("cdm:act_consolidated_based_on_resource_legal/cdm:resource_legal_eli", "based_on_eli"),
    (
        "cdm:act_consolidated_consolidates_resource_legal/cdm:resource_legal_id_celex",
        "consolidates_celex",
    ),
    (
        "cdm:resource_legal_published_in_official-journal/cdm:publication_general_date_publication",
        "issue_date",
    ),
    (
        "cdm:resource_legal_published_in_official-journal"
        "/cdm:official-journal_part_of_collection_document",
        "issue_collection",
    ),
)


def _check_ids(cellar_ids: Iterable[str]) -> list[str]:
    ids = list(cellar_ids)
    bad = [value for value in ids if not _CELLAR_ID.match(value)]
    if bad:
        msg = f"not a CELLAR id: {bad[0]!r}"
        raise ValueError(msg)
    return ids


def metadata_query(cellar_ids: Sequence[str], *, limit: int = METADATA_ROW_CAP) -> str:
    """The metadata of a batch of works, one distinct `(work, k, v)` row per value, at
    most `limit` rows."""
    values = " ".join(f"cellar:{value}" for value in _check_ids(cellar_ids))
    direct = " ".join(f'({prop} "{key}")' for prop, key in DIRECT)
    linked = "\n  } UNION {\n".join(
        f'    ?work {path} ?v . BIND("{key}" AS ?k)' for path, key in LINKED
    )
    languages = ", ".join(f'"{code}"' for code in FULL_TEXT_LANGUAGES)
    formats = ", ".join(f'"{name}"' for name in TEXT_FORMATS)
    return f"""{PREFIXES}SELECT DISTINCT ?work ?k ?v WHERE {{
  VALUES ?work {{ {values} }}
  {{
    VALUES (?p ?k) {{ {direct} }}
    ?work ?p ?v .
  }} UNION {{
{linked}
  }} UNION {{
    ?e cdm:expression_belongs_to_work ?work ; cdm:expression_uses_language ?l ;
       cdm:expression_title ?t .
    BIND("title" AS ?k) BIND(CONCAT(STRAFTER(STR(?l), "language/"), "|", STR(?t)) AS ?v)
  }} UNION {{
    ?e cdm:expression_belongs_to_work ?work ; cdm:expression_uses_language ?l .
    ?m cdm:manifestation_manifests_expression ?e ; cdm:manifestation_type ?mt .
    BIND(STRAFTER(STR(?l), "language/") AS ?code)
    FILTER(?code IN ({languages}) && STR(?mt) IN ({formats}))
    BIND("format" AS ?k) BIND(CONCAT(?code, "|", STR(?mt)) AS ?v)
  }}
}} LIMIT {limit}"""


def _datetime(value: datetime) -> str:
    return f'"{value.astimezone(UTC).isoformat()}"^^xsd:dateTime'


def modified_query(start: datetime, end: datetime | None, *, after: str | None = None) -> str:
    """Works of the three collected classes last modified in `[start, end)`, one page:
    the first `PAGE_SIZE` by URI, or those after the work `after` (a CELLAR UUID).

    Keyset paging: unlike an offset, the key does not shift when a work enters or
    leaves the window between two pages, so no work is skipped or read twice.
    """
    window = f"?modified >= {_datetime(start)}"
    if end is not None:
        window += f" && ?modified < {_datetime(end)}"
    key = ""
    if after is not None:
        [last] = _check_ids([after])
        key = f'\n  FILTER(STR(?work) > "{CELLAR_URI}{last}")'
    return f"""{PREFIXES}SELECT DISTINCT ?work ?modified WHERE {{
  {{ ?work a cdm:act_consolidated }}
  UNION {{ ?work a cdm:official-journal-act }}
  UNION {{ ?work a cdm:resource_legal ; cdm:resource_legal_id_sector "3"^^xsd:string }}
  ?work cmr:lastModificationDate ?modified .
  FILTER({window}){key}
}} ORDER BY STR(?work) LIMIT {PAGE_SIZE}"""


def parse_select(body: bytes) -> list[dict[str, str]]:
    """The rows of a SPARQL JSON answer, each `{variable: value}`. ParseError otherwise."""
    try:
        data: Any = json.loads(body)
        bindings = data["results"]["bindings"]
        if not isinstance(bindings, list):
            raise TypeError
        return [{name: str(cell["value"]) for name, cell in row.items()} for row in bindings]
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        msg = f"not a SPARQL JSON answer: {type(error).__name__}: {error}"
        raise ParseError(msg) from error


def cellar_id(uri: str) -> str | None:
    """The UUID of a CELLAR work URI, or None for any other URI."""
    if not uri.startswith(CELLAR_URI):
        return None
    candidate = uri.removeprefix(CELLAR_URI)
    return candidate if _CELLAR_ID.match(candidate) else None


def group_metadata(rows: Iterable[dict[str, str]]) -> dict[str, dict[str, list[str]]]:
    """`{uuid: {key: [values]}}` from metadata rows, values sorted and unique."""
    grouped: defaultdict[str, defaultdict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for row in rows:
        work = cellar_id(row.get("work", ""))
        key, value = row.get("k"), row.get("v")
        if work is None or not key or value is None:
            continue
        grouped[work][key].add(value)
    return {
        work: {key: sorted(values) for key, values in sorted(keys.items())}
        for work, keys in sorted(grouped.items())
    }


def parse_work_list(rows: Iterable[dict[str, str]]) -> list[tuple[str, datetime | None]]:
    """`(uuid, last modified)` from sweep rows; rows naming no CELLAR work are dropped."""
    works: list[tuple[str, datetime | None]] = []
    for row in rows:
        work = cellar_id(row.get("work", ""))
        if work is None:
            continue
        modified: datetime | None = None
        if text := row.get("modified"):
            try:
                parsed = datetime.fromisoformat(text)
                modified = (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
            except ValueError:
                modified = None
        works.append((work, modified))
    return works
