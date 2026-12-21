# Cloudflare's analytics beacon allowed on the landing page and web app

**2026-12-21.** The home server's apps page (`apps.itsa-pizza.com`) gained a Law Collector tile
(home-server #647), and with it `law` joined the home server's visitor counts. Those counts come
from two places: Traefik's access log, and Cloudflare Web Analytics, whose beacon Cloudflare
adds to every HTML page of itsa-pizza.com. Our policy (`script-src 'self'`) blocked the beacon,
so Cloudflare counted nothing for `law.`.

## The change

`WEBAPP_CSP` (`src/lawc/api/app.py`), the policy of the landing page at `/` and of `/app`, now
reads `script-src 'self' https://static.cloudflareinsights.com`. Nothing else changes:

- `connect-src` stays `'self'`. On a site Cloudflare proxies, the injected beacon reports to the
  site's own `/cdn-cgi/rum` (home-server `documentation/site-analytics.md`).
- `/docs` and `/guides` keep their own policies, which allow no other host. Their tests say so
  on purpose. Visits there are still counted from Traefik's log.

## Why the extra host is acceptable

Any script on this origin can act as the signed-in subscriber, so the origin runs no inline
script (issue #37, ADR-0017 §4). Allowing Cloudflare's script host adds no new trust:
Cloudflare proxies the origin and can already change any response it serves. The injected
tag also carries an integrity hash. It was seen live on 2026-12-21 with
`curl -H 'Accept: text/html' https://law.itsa-pizza.com/`, and the browser blocked it.

## Checks

The landing and web-app tests assert the new `script-src`, and that `connect-src` and
`default-src` are still `'self'` alone. Putting the old line back makes both tests fail.
