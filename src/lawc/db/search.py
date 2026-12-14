"""The Postgres text-search configuration for each language (F21).

Every provision version stores its configuration in `search_config`, and its
`text_search` vector is generated from it, so each row is stemmed in its own language.
Postgres 17 has no stemmer for nine of the 24 EU languages (Bulgarian, Croatian, Czech,
Estonian, Latvian, Maltese, Polish, Slovak, Slovenian); those, and any language not
listed here, use `simple`: lower-cased words with no stemming.

A search must build its query with the same configuration as the rows it searches,
for example `to_tsquery('dutch', ...)` for Dutch text.
"""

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
