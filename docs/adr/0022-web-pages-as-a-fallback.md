# ADR-0022: Web pages are a fallback, behind the official interface

**Status:** Accepted. **Date:** 2027-01-01. **Deciders:** the owner. **Replaces:** the rule that
collectors never read web pages, in [ADR-0005](0005-httpx-fetch-layer-official-apis.md) §2. The
fetch layer stays in force.

> Purpose
>
> Records when law-collector may read a portal's web pages, and what has to be built before it does.

## 1. Context

[ADR-0005](0005-httpx-fetch-layer-official-apis.md) allowed official machine interfaces only,
because both first websites answered automated clients with bot challenges. Some portals that may
come later offer no official interface. On 2027-01-01 the owner decided that reading web pages
should be a fallback when an official interface "isnt available or is inconsistent".

## 2. Decision

**The official interface comes first.** A collector reads web pages only when the portal has no
official interface, or the interface it has is inconsistent.

- **Never get around bot protection, a login, a captcha or a firewall.**
- **Follow `robots.txt` for the pages.**
- **Never collect what a licence or the terms of use forbid.**
- **On a block or a challenge, stop with that host and tell the owner.**
- **A person decides on each page route.** The repair agent may not add one.

## 3. Consequences

No code for page routes exists yet, and no source reads web pages. The first page route brings its
own checks ([issue #154](https://github.com/johnmathews/law-collector/issues/154)):

- **A mark on the route, with the reason.** A page route looks like any other route today, so
  self-healing could not tell them apart.
- **A `robots.txt` check for page routes only.** Two Dutch API hosts answer `Disallow: /` to
  everybody and are official interfaces.
- **A login page recognised.** The fetch layer stops recognising one when a request asks for HTML.
- **An alert.**

Pages cost more to keep than an interface: a layout can change without notice.

## 4. Alternatives

| Alternative | Why not |
| --- | --- |
| Keep official interfaces only | a portal without one could never be collected |
| Let self-healing fall back to pages by itself | each page route needs a person to read the terms and `robots.txt` |
| Build the checks now | none of the three UK portals needs a page route |
