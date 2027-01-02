"""The Postgres text-search configuration for each language (F21).

Every provision version stores its configuration in `search_config`, and its
`text_search` vector is generated from it, so each row is stemmed in its own language.
Postgres 17 has no stemmer for nine of the 24 EU languages (Bulgarian, Croatian, Czech,
Estonian, Latvian, Maltese, Polish, Slovak, Slovenian); those, and any language not
listed here, use `simple`: lower-cased words with no stemming.

A search must build its query with the same configuration as the rows it searches,
for example `to_tsquery('dutch', ...)` for Dutch text.
"""

from collections.abc import Sequence

from sqlalchemy import TextClause, bindparam
from sqlalchemy import text as sql_text

SIMPLE = "simple"

# ISO 639-1 code -> a configuration shipped with Postgres 17. A test checks each one
# exists on the server.
SEARCH_CONFIGS: dict[str, str] = {
    "da": "danish",
    "de": "german",
    "el": "greek",
    "en": "english",
    "es": "spanish",
    "fi": "finnish",
    "fr": "french",
    "ga": "irish",
    "hu": "hungarian",
    "it": "italian",
    "lt": "lithuanian",
    "nl": "dutch",
    "pt": "portuguese",
    "ro": "romanian",
    "sv": "swedish",
}


def search_config_for(language: str) -> str:
    """The text-search configuration for an ISO 639-1 language code; `simple` if none."""
    return SEARCH_CONFIGS.get(language.lower(), SIMPLE)


def _reading(column: str, left_out: str, signs: str) -> str:
    """SQL for a marked text (`lawc.marked_text`) with one kind of words and no signs. In two
    steps, because Postgres takes the longest match of a pattern with a choice in it."""
    return f"regexp_replace(regexp_replace({column}, '{left_out}', '', 'g'), '{signs}', '', 'g')"


_OLD = (r"\{\+.*?\+\}", r"\[-|-\]")
_NEW = (r"\[-.*?-\]", r"\{\+|\+\}")
# A marked text is found by its old words and by its new ones, and by a phrase in either.
MARKED_SEARCH_SQL = " || ".join(
    f"setweight(to_tsvector(search_config, {_reading(column, *kind)}), '{weight}')"
    for kind in (_OLD, _NEW)
    for column, weight in (("coalesce(heading, '')", "A"), ("text", "B"))
)


def index_marked(ids: Sequence[int]) -> TextClause:
    """Fill `marked_search` of these provision versions of a marked text, where a sign is."""
    statement = f"""
        UPDATE provision_version SET marked_search = {MARKED_SEARCH_SQL}
        WHERE id = ANY(:ids) AND marked_search IS NULL
          AND concat(heading, text) ~ '\\[-|\\{{\\+'"""  # noqa: S608 (constants of this module)
    return sql_text(statement).bindparams(bindparam("ids", list(ids)))
