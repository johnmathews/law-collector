"""The landing page's words, one dictionary per language (docs/landing-page.md §2).

The owner approved the English on 2026-12-17; the Dutch follows the design system's voice
(`brand/design-system/project/voice.md`): "je", and "(Engels)" beside every link to the
English-only guides and reference. The values are trusted, fixed HTML: a few carry a
`<code>` element or a link, and the page puts them in as they are.
"""

from typing import Final, Literal

type Language = Literal["en", "nl"]

LANGUAGES: Final[tuple[Language, ...]] = ("en", "nl")

COPY: Final[dict[Language, dict[str, str]]] = {
    "en": {
        "title": "law-collector: Dutch and EU law, as data",
        "description": (
            "law-collector collects Dutch and EU legislation and gazettes from the official "
            "sources every day and serves them through an API."
        ),
        "skip": "Skip to content",
        "nav_label": "Main",
        "switch_label": "Language",
        "nav_reference": "API reference",
        "nav_guides": "Guides",
        "action_signed_out": "Sign in",
        "action_signed_in": "Open your account",
        "kicker": "Invite-only beta",
        "headline": "Dutch and EU law, as data",
        "lead": (
            "We collect Dutch and EU legislation and gazettes from the official sources every "
            "day. We keep every version, track what changed article by article, and serve it "
            "all through an API."
        ),
        "start": "Start here",
        "card_reference": "API reference",
        "card_reference_text": "Every endpoint, parameter and response.",
        "card_guides": "Guides",
        "card_guides_text": (
            "Your first requests, then versions, changes, webhooks and where each text comes from."
        ),
        "card_account": "Your account",
        "card_account_text": (
            "Sign in to manage your API keys, see your usage and choose the laws you follow."
        ),
        "get": "What you get",
        "get_versions": "Every version",
        "get_versions_text": "Read a law as it stood on any date we hold, with <code>as_of</code>.",
        "get_changes": "Changes by article",
        "get_changes_text": "Follow the change feed, or have each change sent to your webhook.",
        "get_provenance": "Where each text came from",
        "get_provenance_text": (
            "Every answer names its source, its licence and where the authentic version is."
        ),
        "cover": "What we cover",
        "cover_nl": "Netherlands",
        "cover_nl_text": (
            "Consolidated legislation (BWB), the national gazettes and the parliamentary papers"
        ),
        "cover_eu": "European Union",
        "cover_eu_text": "Legislation and the Official Journal",
        "foot_beta": "law-collector is in an invite-only beta. Accounts are by invitation.",
        "foot_provenance": (
            'Our copy of a text is never the authentic version. <a href="/guides/provenance.html">'
            "Read about provenance</a>."
        ),
    },
    "nl": {
        "title": "law-collector: Nederlands en Europees recht, als data",
        "description": (
            "law-collector haalt elke dag Nederlandse en Europese wetgeving en officiële "
            "bekendmakingen op bij de bronnen zelf en levert ze via een API."
        ),
        "skip": "Naar de inhoud",
        "nav_label": "Hoofdmenu",
        "switch_label": "Taal",
        "nav_reference": "API-referentie (Engels)",
        "nav_guides": "Handleidingen (Engels)",
        "action_signed_out": "Inloggen",
        "action_signed_in": "Open je account",
        "kicker": "Bèta op uitnodiging",
        "headline": "Nederlands en Europees recht, als data",
        "lead": (
            "We halen elke dag Nederlandse en Europese wetgeving en officiële bekendmakingen op "
            "bij de bronnen zelf. We bewaren elke versie, houden per artikel bij wat er "
            "veranderde en leveren alles via een API."
        ),
        "start": "Begin hier",
        "card_reference": "API-referentie (Engels)",
        "card_reference_text": "Elk endpoint, elke parameter en elk antwoord.",
        "card_guides": "Handleidingen (Engels)",
        "card_guides_text": (
            "Je eerste verzoeken, daarna versies, wijzigingen, webhooks en waar elke tekst "
            "vandaan komt."
        ),
        "card_account": "Je account",
        "card_account_text": (
            "Log in om je API-sleutels te beheren, je gebruik te zien en te kiezen welke wetten "
            "je volgt."
        ),
        "get": "Wat je krijgt",
        "get_versions": "Elke versie",
        "get_versions_text": (
            "Lees een wet zoals die gold op elke datum die we hebben, met <code>as_of</code>."
        ),
        "get_changes": "Wijzigingen per artikel",
        "get_changes_text": (
            "Volg de wijzigingenfeed, of laat elke wijziging naar je webhook sturen."
        ),
        "get_provenance": "Waar elke tekst vandaan komt",
        "get_provenance_text": (
            "Elk antwoord noemt de bron, de licentie en waar de authentieke versie staat."
        ),
        "cover": "Wat we verzamelen",
        "cover_nl": "Nederland",
        "cover_nl_text": (
            "Geconsolideerde wetgeving (BWB), de landelijke publicatiebladen en de Kamerstukken"
        ),
        "cover_eu": "Europese Unie",
        "cover_eu_text": "Wetgeving en het Publicatieblad",
        "foot_beta": "Tijdens de bèta krijg je een account op uitnodiging.",
        "foot_provenance": (
            "Onze kopie van een tekst is nooit de authentieke versie. "
            '<a href="/guides/provenance.html" hreflang="en">Lees meer over herkomst (Engels)</a>.'
        ),
    },
}
