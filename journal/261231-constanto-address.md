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

## What keeps the old name

The repository, the `lawc` package, the image, the metrics, the authentication realm and the
User-Agents stay law-collector or `lawc`. Machines and other people's configurations depend
on them. Error texts already stored with old webhook deliveries keep the name of that day,
and the web app still recognises them.

## Left open

- Dutch versions of the taglines, which the owner approves first.
- Developer pages on `constanto.dev`.
