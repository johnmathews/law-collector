# Voice

Constanto writes calmly, plainly and exactly, like a colleague who knows the law and the API and has time for you. Facts first, then the next step. It is sure of what it delivers, says so, and never raises its voice. The same voice serves a developer wiring up a webhook and a compliance officer choosing which laws to follow, so every sentence works for both: no jargon that only one of them knows, and no hand-holding the other would skip.

## Rules

- **"We" for the team, "you" for the reader.** "We send every change that matches to your URL." The product is not a person: write "Constanto" or "we", never "I".
- **Dutch uses "je", never "u".** The brief asks for warm and approachable, and "je" is how Monzo, Wise and most Dutch software speak today. This is a call the owner can overrule. If the audience turns out to be mostly formal legal teams, switch every Dutch string to "u" in one change, never a mix.
- **Plain words over legal or technical ones.** "Stops working at once", not "is invalidated with immediate effect". Where a technical word is the right one (webhook, URL, API key, UTC), use it and don't explain it twice.
- **One idea per sentence.** Two sentences beat one with a semicolon. No semicolons and no em dashes in interface copy.
- **Numbers in figures and in full.** "1,000 requests", "25 watches", "10 keys". Never "1k". Dutch uses a full stop for thousands: "1.000".
- **Dates written out.** "2 December 2026", "2 december 2026". Quotas and usage are counted per UTC day and say so. A time shows in the reader's own zone with the zone's name: "16:40 CET".
- **An error says what happened, then what to do.** Two sentences at most, no error code first, no blame. "We couldn't sign you in. Check your email address and password and try again."
- **Say what stays, not only what goes.** A confirm dialog names what stops and what keeps working: "Code that uses this key stops working at once. Your other keys keep working."
- **Lead with what we deliver.** We sell reliable access to official documents and their history, and every public page says so with confidence. See [Limits and disclaimers](#limits-and-disclaimers).
- **State a limit when it changes what the reader does next.** "The first one may take a day or more." "Guides (in English)." Say it once, where it matters, and stop.
- **Never translate law text.** The interface speaks the reader's language. An article is shown in the language it was published in, with `lang` set.
- **No exclamation marks, no hype.** Not "Success!", not "seamless", not "powerful". Quiet confirmation: "Watch created."
- **Sentence case everywhere**, buttons, headings, tabs and email subjects included. Contractions are welcome in English ("you'll", "can't").

## Name and taglines

The name is Constanto, always with a capital C, in plain type and never as a logo.

| Use | Copy |
| --- | --- |
| Main tagline | We handle upstream. |
| Headline for legal and compliance readers | Sources change. Constanto doesn't. |
| Description today | Constanto gives you Dutch and EU legislation through one reliable API, with every version kept and every change tracked, down to the article. |
| Description once it covers other public documents | Constanto gives you public documents from official sources through one reliable API, with every version kept and every change tracked. |
| What "upstream" means | Official sources go down, change format and publish quirks. We deal with that, so you don't have to. |

- **Claim only what is true today.** Use the first description until the product collects more than Dutch and EU law.
- **Never show "Sources change. Constanto doesn't." alone.** Put the description right under it, or it can read as if we miss changes.
- **Explain "upstream" to readers who don't write code**, or use the other headline.
- **"Reliable", not "guaranteed"**, until there are service levels we would pay out on.
- **The Dutch versions are not written yet.** Don't translate the taglines on the fly. The owner approves them first.

## Instead of / Write

The left column is what the API or a template says today. The right columns are what the web app shows.

| Instead of | Write (English) | Write (Dutch) |
| --- | --- | --- |
| Sign-in failed. The email address or password is not right, or the account cannot sign in. | We couldn't sign you in. Check your email address and password and try again. | We konden je niet inloggen. Controleer je e-mailadres en wachtwoord en probeer het opnieuw. |
| Too many sign-in attempts failed for this email address or from this network. Try again in 300 seconds (the Retry-After header). | Too many attempts to sign in. Try again in 5 minutes. | Te veel pogingen om in te loggen. Probeer het over 5 minuten opnieuw. |
| You are not signed in, or your session ended. Sign in again at /app. | You've been signed out. Sign in again to carry on. | Je bent uitgelogd. Log opnieuw in om verder te gaan. |
| Your account already has 10 active API keys, the most it may have. Revoke one you no longer use, then create the new one. | You have 10 keys, the most an account can have. Revoke one you no longer use to make room. | Je hebt 10 sleutels, het maximum per account. Trek er een in die je niet meer gebruikt om ruimte te maken. |
| The API key has made all the requests its daily quota allows. The quota resets at 00:00 UTC. | This key has used all 1,000 requests for today. It works again from 00:00 UTC. | Deze sleutel heeft vandaag alle 1.000 verzoeken gebruikt. Hij werkt weer vanaf 00:00 UTC. |
| The key lawc_k3v9qz2m8h1t already has 25 watches, the most a key may have. | This key has 25 watches, the most it can have. Delete one you no longer need, or choose another key. | Deze sleutel heeft 25 volgopdrachten, het maximum. Verwijder er een die je niet meer nodig hebt, of kies een andere sleutel. |
| This server has no webhook signing key of its own (its operator must set one), so it cannot sign deliveries and does not create or serve watches. | Watches are switched off on this server. The change feed still works. | Volgopdrachten staan uit op deze server. De wijzigingenfeed werkt wel. |
| Invalid URL | Enter a web address that starts with https://, like https://hooks.example.com/law. | Vul een webadres in dat begint met https://, zoals https://hooks.example.com/law. |
| Are you sure? OK / Cancel | Revoke Compliance dashboard? Code that uses this key stops working at once. You can't undo this. Revoke key / Cancel | Sleutel Compliance-dashboard intrekken? Code die deze sleutel gebruikt, werkt meteen niet meer. Je kunt dit niet ongedaan maken. Sleutel intrekken / Annuleren |
| Success! Your key has been generated! | Copy your new key now. You won't see this key again. | Kopieer je nieuwe sleutel nu. Je ziet deze sleutel hierna niet meer. |
| No data | No keys yet. Create one to make your first request. | Nog geen sleutels. Maak er een om je eerste verzoek te doen. |
| last_used: 2026-12-09 | Last used 9 December 2026 | Laatst gebruikt op 9 december 2026 |
| Watch disabled (consecutive failures) | Stopped on 9 December 2026. This URL failed every request for three days. Create a new watch to start again. | Gestopt op 9 december 2026. Deze URL weigerde drie dagen lang elk verzoek. Maak een nieuwe volgopdracht om opnieuw te beginnen. |

## Limits and disclaimers

The owner's rule of 1 January 2027, after the landing page and the provenance guide spent more words on what Constanto isn't than on what it does. It covers every text a visitor or customer reads: public pages, guides, API descriptions, the app, emails.

- **Don't tell readers what we are not.** Nobody mistakes Constanto for the government's portal. Say where the texts come from instead.
- **One calm sentence on errors is enough**, in the provenance guide: "In exceptional cases a text or an update can be wrong or late." Don't repeat it on other pages, widen it or put it in a footer.
- **Don't send readers elsewhere to check our work.** Link to the original as a service, never as a warning.
- **Don't add duties for customers** beyond what a source's licence asks: show the attribution, delete withdrawn texts.
- **Keep facts that code depends on**, and word them neutrally. `missing_versions`, `authoritative` and a law's known gaps stay documented where the field is explained.
- **Legal protection belongs in the terms of service**, not in product copy.
- **Confident is still true.** Never promise that the data is complete or free of errors.

| Instead of | Write |
| --- | --- |
| Our copy of a text is never the authentic version. | Every text comes from an official source, and every answer says which. |
| Onze kopie van een tekst is nooit de authentieke versie. | Elke tekst komt van een officiële bron, en elk antwoord zegt welke. |
| Before anyone relies on a text, check it against the authentic version. | Every answer links to the original file. |

Before you publish a page, read only its headings and first sentences. If they say more about what can go wrong than about what the reader gets, rewrite it.

## Words we use

| English | Dutch | Note |
| --- | --- | --- |
| API key, key | API-sleutel, sleutel | "Key" alone once the page is about keys. |
| watch | volgopdracht | A subscription that sends changes to a URL. "Volgopdracht" is a call the owner can veto. Never "abonnement" (sounds like billing) or "bewaking" (sounds like security). |
| change | wijziging | What the marker marks. |
| daily quota | daglimiet | Always per UTC day. |
| request | verzoek | An API call. |
| revoke | intrekken | Never "delete" for a key: a revoked key stays listed. |
| delete | verwijderen | For a watch, which leaves the list. |
| sign in, sign out | inloggen, uitloggen | Two words in English as verbs, never "log in" or "login". |
| jurisdiction | jurisdictie | Netherlands, European Union. Not "rechtsgebied", which means an area of law. |
| source | bron | Each named in plain words, with its short name in brackets: "Dutch consolidated legislation (BWB)". |
| work type | soort regeling | Plain words, with the source's own name in brackets: "Acts (wet)". |

## Surfaces

- **Buttons** are a verb and its object: "Create a key", "Copy key", "Revoke key", "Create watch". The confirm button repeats the dialog's verb.
- **Labels** are noun phrases with no colon: "Key name", "Webhook URL". An optional field says "(optional)" / "(niet verplicht)". Required is the default and isn't marked.
- **Page headers** say what the page is for in one sentence: "A key lets your code read Dutch and EU law from Constanto. Keep it secret, like a password."
- **Guides and the API reference** are in English. Dutch links to them say so: "Handleidingen (Engels)".

## Banned words

These are in `checks.json` `forbidden_words`, so the gate fails a preview that uses them.

- Hype: "seamless", "effortless", "powerful", "revolutionary", "cutting-edge", "real-time", "AI-powered", and in Dutch "naadloos", "moeiteloos", "krachtig". Constanto checks each source once a day, so "real-time" would also be false.
- Cute errors: "oops", "whoops", "uh-oh", "oeps". An error is not a joke to someone whose compliance depends on it.
- Unhelpful errors: "invalid input", "is invalid", "invalid email", "ongeldig". Say what to enter instead.
- "click here", "klik hier": a link says where it goes.
- The formal Dutch "alstublieft" and " uw ", because the product says "je".
- "lorem": previews use real copy.
- Disclaimers: "never the authentic", "not an official source", "nooit de authentieke", "geen officiële bron". `tests/api/test_product_voice.py` checks the landing pages, the guides and the API descriptions for these and a few more.
