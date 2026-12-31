"""The product's name, as visitors, subscribers and API clients read it.

Every text of the API, its pages, its webhooks and the daily email takes the name from here.
Copies that code cannot fill in are checked against it by `tests/api/test_product_name.py`,
which lists them: the web app's `app.name` and page title, the design system, and the guides.

The project itself is still called law-collector, and so are the identifiers that machines
and other people's configurations depend on: the `lawc` package, the authentication realm
(`lawc.api.auth.REALM`), the User-Agents, the metrics, the image and the repository.
"""

from typing import Final

PRODUCT: Final = "Constanto"
