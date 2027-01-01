# The site moves to constanto.eu

The product has the name [Constanto](261231-product-name.md), so its site, web app and API
live at `https://constanto.eu`. The old address is `https://law.itsa-pizza.com`. The routing
is in the server's own repository, and [brand §1.1](../docs/brand.md#11-the-name-and-the-taglines)
lists what each address does.

## What was decided

- **Traefik does the redirects,** where tests cover them. Redirect rules in Cloudflare would
  be dashboard steps that no repository shows.
- **Redirects are temporary (302).** Browsers remember permanent ones, so a mistake
  would be hard to take back.
- **On the old address only pages redirect:** `/`, `/how-it-works`, `/docs`, `/guides` and
  `/app`. The API keeps answering there with no end date, because many clients drop their
  `Authorization` header when the host changes.
- **`constanto.eu` sends HSTS** for 180 days, without preload, from Traefik.
- **The pages say Constanto in the same move.** A constanto.eu page that said law-collector
  would name two products.
- **`constanto.dev` redirects** like the other domains, until it has developer pages.
- **No webhook goes to the product's own addresses.** Every one of them is on the refusal
  list ([operations §8](../docs/operations.md#8-owner-steps)).

## The switch, the same evening

The owner moved the switch forward from Friday to this evening. Times are CET.

- 23:08 the routes, 23:11 the tunnel: `constanto.eu` answers from outside. Every public site
  on the server was gone for 31 seconds.
- 23:21 the refusal list on the API and the worker, then the old address's page redirects.
- 23:25 the API and the worker run the commit with the name Constanto.

Checked from outside: the pages, the web app's sign-in page, `/healthz` and the API's own 401
at `constanto.eu`; `/metrics` is a 404; the other names redirect to the same path; the old
address answers the API without a redirect. Six pages opened in a browser one at a time gave
no error except the expected 401 of a visitor who isn't signed in.

Two surprises:

- **The uptime check failed at first.** The name had been looked up on the home network before
  it existed, and the resolver remembers that for up to 30 minutes.
- **Six pages opened at once from one address hit the rate limit** (429), and some of their
  styles didn't load. One page at a time makes 4 to 8 requests and never came near it.

## What keeps the old name

The repository, the `lawc` package, the image, the metrics, the authentication realm and the
User-Agents stay law-collector or `lawc`. Machines and other people's configurations depend
on them. Error texts already stored with old webhook deliveries keep the name of that day,
and the web app still recognises them.

## Left open

- A sign-in with a real account and an API call with a real key at `constanto.eu`: not
  checked in this switch. Both worked on 1 January 2027, with a new account.
- Dutch versions of the taglines, which the owner approves first.
- Developer pages on `constanto.dev`.
