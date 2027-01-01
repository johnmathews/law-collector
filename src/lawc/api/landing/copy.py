"""The words of the landing, how-it-works and updates pages, one dictionary per language
(docs/landing-page.md §2).

The owner approved the landing page's English on 2026-12-17 (the words on provenance changed
on 2027-01-01, at the owner's request: docs/landing-page.md §2) and the how-it-works page's
(the `how_` keys) on 2026-12-21, without naming AI, and its Dutch on the live page the same
day. The updates page's words (`updates_`, `coverage_` and `portal_`) were approved in both
languages on 2027-01-01. The Dutch follows the design system's voice
(`brand/design-system/project/voice.md`): "je", and "(Engels)" beside every link to the
English-only guides and reference. The values are trusted, fixed HTML: a few carry a
`<code>` element or a link, and the page puts them in as they are.
"""

from typing import Final, Literal

from lawc.product import PRODUCT

type Language = Literal["en", "nl"]

LANGUAGES: Final[tuple[Language, ...]] = ("en", "nl")

COPY: Final[dict[Language, dict[str, str]]] = {
    "en": {
        "title": f"{PRODUCT}: Dutch and EU law, as data",
        "description": (
            f"{PRODUCT} collects Dutch and EU legislation and gazettes from the official "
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
        "get_provenance_text": "Every answer names its official source and its licence.",
        "cover": "What we cover",
        "cover_nl": "Netherlands",
        "cover_nl_text": (
            "Consolidated legislation (BWB), the national gazettes and the parliamentary papers"
        ),
        "cover_eu": "European Union",
        "cover_eu_text": "Legislation and the Official Journal",
        # The updates page (docs/landing-page.md §7): `coverage.py` fills in the numbers.
        "coverage_title": "Dutch and EU law, and growing fast",
        "coverage_intro": (
            "{portals} official portals, collected once a day, every source. From an empty "
            "database to <strong>{documents} documents</strong> in {days} days."
        ),
        "coverage_documents": "Documents we hold",
        "coverage_documents_label": (
            "Documents we hold, by portal: from 0 on {start} to {documents} on {end}"
        ),
        "coverage_pins": "The day each portal went live:",
        "coverage_reading": "{day}: {documents} documents, {portals} of {all} portals live.",
        "coverage_portals": "Portals collected every day",
        "coverage_portals_label": (
            "Portals collected every day: {portals} on {day}. Planned next: {country}"
        ),
        "coverage_planned": "planned",
        "coverage_planned_country": "United Kingdom",
        "coverage_fields": "Metadata fields",
        "coverage_fields_text": "on a law, its versions and its articles. {first} on day one.",
        "coverage_checks": "Checks before publishing",
        "coverage_checks_text": "passed by each day's collection. {first} on day one.",
        "coverage_tests": "Automated tests",
        "coverage_tests_text": "on the service itself. {first} on day one.",
        "coverage_updates": "Updates shipped",
        "coverage_updates_text": "since {start}.",
        "coverage_texts": "{texts} texts",
        "coverage_texts_text": "Each version of a document, in each language we hold.",
        "coverage_kinds": "{kinds} kinds of document",
        "coverage_kinds_text": "From acts and treaties to parliamentary questions.",
        "coverage_languages": "4 languages",
        "coverage_languages_text": "EU law in Dutch, English, German and French.",
        "coverage_format": "1 format",
        "coverage_format_text": "The same fields for every source and country.",
        "coverage_table": "Show as a table",
        "coverage_col_day": "Day",
        "coverage_col_portals": "Portals",
        "coverage_col_documents": "Documents",
        "coverage_col_checks": "Checks",
        "coverage_col_tests": "Tests",
        "coverage_col_updates": "Updates",
        "coverage_counted": (
            'Counted on {counted}. <a href="/guides/coverage/">See the coverage guide</a> for '
            "every source, its licence and how each number is counted."
        ),
        "portal_nl_bwb": "Dutch laws and regulations",
        "portal_nl_bwb_short": "Dutch laws",
        "portal_nl_op": "Dutch gazettes and papers",
        "portal_nl_op_short": "Dutch gazettes",
        "portal_eu_cellar": "EU law and Official Journal",
        "portal_eu_cellar_short": "EU law",
        "nav_updates": "Updates",
        "updates_more": "See our latest updates",
        "updates_title": f"{PRODUCT} updates",
        "updates_description": (
            "Dutch and EU law, and growing fast: the documents we hold, the portals we collect "
            "every day and the updates we ship."
        ),
        "nav_how": "How it works",
        "how_more": f"How {PRODUCT} works",
        "how_title": f"How {PRODUCT} works",
        "how_description": (
            f"How {PRODUCT} collects Dutch and EU law from the official sources every day, "
            "checks it before it goes live and keeps it current."
        ),
        "how_kicker": "How it works",
        "how_headline": "Official law, checked and kept current for you",
        "how_lead": (
            "Government portals publish law in many formats, and they change without warning. "
            "We collect Dutch and EU law from the official sources every day, check it before "
            "it goes live, and give you one feed you can rely on."
        ),
        "how_do": "What we do for you",
        "how_do_one": "One place for Dutch and EU law",
        "how_do_one_text": (
            "Legislation and gazettes from the Netherlands and the European Union, in one "
            "format and from one service."
        ),
        "how_do_versions": "Every version, kept",
        "how_do_versions_text": (
            "Read a law as it stood on any date we hold. Nothing we publish is overwritten."
        ),
        "how_do_changes": "Know what changed",
        "how_do_changes_text": (
            "See which articles changed and when. Have each change sent to your own systems "
            "the day we find it."
        ),
        "how_day": "What happens every day",
        "how_day_intro": "Once a day, for each source, the same four steps.",
        "how_step_ask": "We ask each source what changed",
        "how_step_ask_text": (
            "Every day we ask the official services of the Dutch government and the EU for "
            "new and changed texts. We use the data services they publish for this, never "
            "their web pages."
        ),
        "how_step_keep": "We keep the original",
        "how_step_keep_text": (
            "We store an exact copy of every document we collect, so we can always show where "
            "a text came from."
        ),
        "how_step_check": "We check before we publish",
        "how_step_check_text": (
            "We compare each day with the four weeks before it. If something looks wrong, "
            "like far more changes than usual, we hold it back for a person to look at."
        ),
        "how_step_publish": "We publish and tell you",
        "how_step_publish_text": (
            "Changes that pass go live, article by article. The change feed lists them in "
            "order, and your watches send them to you."
        ),
        "how_breaks": "When a source breaks",
        "how_breaks_intro": (
            "Government portals change their formats, go offline or send bad data. This is "
            "what happens then."
        ),
        "how_breaks_last": "You keep the last good data",
        "how_breaks_last_text": (
            "A day that fails its checks is never published. The service keeps serving what "
            "we last checked."
        ),
        "how_breaks_route": "We switch to another official route",
        "how_breaks_route_text": (
            "Where a source offers a second official way in, we use it. We never fall back to "
            "copying web pages."
        ),
        "how_breaks_fix": "A fix is prepared, and a person approves it",
        "how_breaks_fix_text": (
            "We prepare a fix, with the evidence for it. It is tested against known-good "
            "examples, and we review it before it goes live."
        ),
        "how_breaks_alert": "We hear about it at once",
        "how_breaks_alert_text": (
            "We get an alert when a source is blocked, when a fix is waiting, or when a source "
            "has gone 36 hours without a good update."
        ),
        "how_count": "What you can count on",
        "how_count_official": "Official sources only",
        "how_count_official_text": (
            "We collect only through the interfaces governments publish for this. We never "
            "scrape a website or work around its protection."
        ),
        "how_count_source": "Every text names its source",
        "how_count_source_text": (
            "Each answer says where the text came from, its licence and where the authentic "
            "version is."
        ),
        "how_count_record": "A record you can show",
        "how_count_record_text": (
            "Every change is kept with the date we found it, so you can show what a law said "
            "and when."
        ),
        "how_who": "Who it's for",
        "how_who_compliance": "Compliance and legal teams",
        "how_who_compliance_text": (
            "Follow the laws that matter to you and hear the day one of them changes."
        ),
        "how_who_software": "Legal software",
        "how_who_software_text": (
            "Build on clean, versioned law instead of keeping your own collectors running."
        ),
        "how_who_research": "Research and public bodies",
        "how_who_research_text": (
            "Study how the law changes over time, with every version and its source."
        ),
        "foot_beta": f"{PRODUCT} is in an invite-only beta. Accounts are by invitation.",
        "foot_provenance": (
            "Every text comes from an official source. "
            '<a href="/guides/provenance/">Read about provenance</a>.'
        ),
    },
    "nl": {
        "title": f"{PRODUCT}: Nederlands en Europees recht, als data",
        "description": (
            f"{PRODUCT} haalt elke dag Nederlandse en Europese wetgeving en officiële "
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
        "get_provenance_text": "Elk antwoord noemt de officiële bron en de licentie.",
        "cover": "Wat we verzamelen",
        "cover_nl": "Nederland",
        "cover_nl_text": (
            "Geconsolideerde wetgeving (BWB), de landelijke publicatiebladen en de Kamerstukken"
        ),
        "cover_eu": "Europese Unie",
        "cover_eu_text": "Wetgeving en het Publicatieblad",
        "coverage_title": "Nederlands en Europees recht, en het groeit snel",
        "coverage_intro": (
            "{portals} officiële portalen, elke bron één keer per dag opgehaald. Van een lege "
            "database naar <strong>{documents} documenten</strong> in {days} dagen."
        ),
        "coverage_documents": "Documenten in onze collectie",
        "coverage_documents_label": (
            "Documenten in onze collectie, per portaal: van 0 op {start} naar {documents} op {end}"
        ),
        "coverage_pins": "De dag waarop elk portaal live ging:",
        "coverage_reading": "{day}: {documents} documenten, {portals} van {all} portalen live.",
        "coverage_portals": "Portalen die we elke dag ophalen",
        "coverage_portals_label": (
            "Portalen die we elke dag ophalen: {portals} op {day}. Hierna gepland: {country}"
        ),
        "coverage_planned": "gepland",
        "coverage_planned_country": "Verenigd Koninkrijk",
        "coverage_fields": "Metadatavelden",
        "coverage_fields_text": "over een wet, de versies en de artikelen. {first} op dag één.",
        "coverage_checks": "Controles vóór publicatie",
        "coverage_checks_text": "voor alles wat we op een dag ophalen. {first} op dag één.",
        "coverage_tests": "Automatische tests",
        "coverage_tests_text": "van de dienst zelf. {first} op dag één.",
        "coverage_updates": "Updates uitgebracht",
        "coverage_updates_text": "sinds {start}.",
        "coverage_texts": "{texts} teksten",
        "coverage_texts_text": "Elke versie van een document, in elke taal die we hebben.",
        "coverage_kinds": "{kinds} soorten documenten",
        "coverage_kinds_text": "Van wetten en verdragen tot Kamervragen.",
        "coverage_languages": "4 talen",
        "coverage_languages_text": "EU-recht in het Nederlands, Engels, Duits en Frans.",
        "coverage_format": "1 formaat",
        "coverage_format_text": "Dezelfde velden voor elke bron en elk land.",
        "coverage_table": "Toon als tabel",
        "coverage_col_day": "Dag",
        "coverage_col_portals": "Portalen",
        "coverage_col_documents": "Documenten",
        "coverage_col_checks": "Controles",
        "coverage_col_tests": "Tests",
        "coverage_col_updates": "Updates",
        "coverage_counted": (
            'Geteld op {counted}. <a href="/guides/coverage/" hreflang="en">Lees de handleiding '
            "(Engels)</a> voor elke bron, de licentie en hoe elk getal is geteld."
        ),
        "portal_nl_bwb": "Nederlandse wetten en regels",
        "portal_nl_bwb_short": "Nederlandse wetten",
        "portal_nl_op": "Publicatiebladen en Kamerstukken",
        "portal_nl_op_short": "Publicatiebladen",
        "portal_eu_cellar": "EU-recht en Publicatieblad",
        "portal_eu_cellar_short": "EU-recht",
        "nav_updates": "Updates",
        "updates_more": "Bekijk onze laatste updates",
        "updates_title": f"Updates van {PRODUCT}",
        "updates_description": (
            "Nederlands en Europees recht, en het groeit snel: de documenten in onze collectie, "
            "de portalen die we elke dag ophalen en de updates die we uitbrengen."
        ),
        "nav_how": "Zo werkt het",
        "how_more": f"Zo werkt {PRODUCT}",
        "how_title": f"Zo werkt {PRODUCT}",
        "how_description": (
            f"Hoe {PRODUCT} elke dag Nederlands en Europees recht ophaalt bij de officiële "
            "bronnen, het controleert voordat het live gaat en het actueel houdt."
        ),
        "how_kicker": "Zo werkt het",
        "how_headline": "Officieel recht, gecontroleerd en actueel voor je",
        "how_lead": (
            "Overheidsportalen publiceren wetgeving in veel formaten, en die veranderen zonder "
            "waarschuwing. Wij halen elke dag Nederlands en Europees recht op bij de officiële "
            "bronnen, controleren het voordat het live gaat en geven je één feed waar je op "
            "kunt bouwen."
        ),
        "how_do": "Wat we voor je doen",
        "how_do_one": "Eén plek voor Nederlands en Europees recht",
        "how_do_one_text": (
            "Wetgeving en officiële bekendmakingen uit Nederland en de Europese Unie, in één "
            "formaat en bij één dienst."
        ),
        "how_do_versions": "Elke versie bewaard",
        "how_do_versions_text": (
            "Lees een wet zoals die gold op elke datum die we hebben. Wat we publiceren, "
            "overschrijven we nooit."
        ),
        "how_do_changes": "Weet wat er veranderde",
        "how_do_changes_text": (
            "Zie welke artikelen veranderden en wanneer. Laat elke wijziging naar je eigen "
            "systemen sturen op de dag dat we die vinden."
        ),
        "how_day": "Wat er elke dag gebeurt",
        "how_day_intro": "Eén keer per dag, voor elke bron, dezelfde vier stappen.",
        "how_step_ask": "We vragen elke bron wat er veranderde",
        "how_step_ask_text": (
            "Elke dag vragen we de officiële diensten van de Nederlandse overheid en de EU "
            "naar nieuwe en gewijzigde teksten. We gebruiken de datadiensten die ze hiervoor "
            "publiceren, nooit hun webpagina's."
        ),
        "how_step_keep": "We bewaren het origineel",
        "how_step_keep_text": (
            "We bewaren een exacte kopie van elk document dat we ophalen, zodat we altijd "
            "kunnen laten zien waar een tekst vandaan komt."
        ),
        "how_step_check": "We controleren voordat we publiceren",
        "how_step_check_text": (
            "We vergelijken elke dag met de vier weken ervoor. Klopt er iets niet, zoals veel "
            "meer wijzigingen dan normaal, dan houden we het tegen tot iemand ernaar kijkt."
        ),
        "how_step_publish": "We publiceren en laten het je weten",
        "how_step_publish_text": (
            "Wijzigingen die door de controle komen, gaan live, artikel voor artikel. De "
            "wijzigingenfeed zet ze op volgorde, en je volgopdrachten sturen ze naar je toe."
        ),
        "how_breaks": "Als een bron hapert",
        "how_breaks_intro": (
            "Overheidsportalen veranderen hun formaat, gaan offline of sturen foute gegevens. "
            "Dit gebeurt er dan."
        ),
        "how_breaks_last": "Je houdt de laatste goede gegevens",
        "how_breaks_last_text": (
            "Een dag die niet door de controle komt, publiceren we nooit. De dienst blijft "
            "leveren wat we het laatst controleerden."
        ),
        "how_breaks_route": "We stappen over op een andere officiële route",
        "how_breaks_route_text": (
            "Heeft een bron een tweede officiële toegang, dan gebruiken we die. We vallen nooit "
            "terug op het kopiëren van webpagina's."
        ),
        "how_breaks_fix": "We maken een oplossing, en een mens keurt die goed",
        "how_breaks_fix_text": (
            "We stellen een oplossing op, met het bewijs erbij. Die testen we op bekende goede "
            "voorbeelden, en we controleren hem voordat hij live gaat."
        ),
        "how_breaks_alert": "We horen het meteen",
        "how_breaks_alert_text": (
            "We krijgen een melding als een bron geblokkeerd is, als er een oplossing klaarstaat "
            "of als een bron 36 uur geen goede update had."
        ),
        "how_count": "Waar je op kunt rekenen",
        "how_count_official": "Alleen officiële bronnen",
        "how_count_official_text": (
            "We halen alleen op via de koppelingen die overheden hiervoor publiceren. We "
            "scrapen nooit een website en omzeilen nooit de beveiliging ervan."
        ),
        "how_count_source": "Elke tekst noemt zijn bron",
        "how_count_source_text": (
            "Elk antwoord zegt waar de tekst vandaan komt, onder welke licentie en waar de "
            "authentieke versie staat."
        ),
        "how_count_record": "Een spoor dat je kunt laten zien",
        "how_count_record_text": (
            "We bewaren elke wijziging met de datum waarop we die vonden, zodat je kunt laten "
            "zien wat een wet zei en wanneer."
        ),
        "how_who": "Voor wie",
        "how_who_compliance": "Compliance- en juridische teams",
        "how_who_compliance_text": (
            "Volg de wetten die voor jou belangrijk zijn en hoor het op de dag dat er een "
            "verandert."
        ),
        "how_who_software": "Juridische software",
        "how_who_software_text": (
            "Bouw op schoon recht met elke versie, in plaats van zelf verzamelaars draaiend te "
            "houden."
        ),
        "how_who_research": "Onderzoek en overheid",
        "how_who_research_text": (
            "Bestudeer hoe het recht door de tijd verandert, met elke versie en de bron ervan."
        ),
        "foot_beta": "Tijdens de bèta krijg je een account op uitnodiging.",
        "foot_provenance": (
            "Elke tekst komt van een officiële bron. "
            '<a href="/guides/provenance/" hreflang="en">Lees meer over herkomst (Engels)</a>.'
        ),
    },
}
