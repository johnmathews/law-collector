# Law, rules and guidance told apart: the API

The second half of [the data and publishing](270102-class-kind-extent-and-state.md): fields, filters, webhooks and guides.

**Decisions**

- **`class` is a field of every work**, in answers, events, webhooks and the web app. A filter on it works for works, search,
  the feed, publications and watches. It can change without an event, when `source.toml` changes. The guides say so.
- **An event keeps what it said.** `state`, `state_since` and `page_url` come from the event's `details` and not from the version,
  which can change later. Else the feed and a webhook would tell two stories of one event.
- **A mark counts from its day.** `state` with a past `in_force_on` leaves out a text that was current then.
- **Filters on a kind or an extent look only at sources that declare one**, so they never read the 15 million provisions of the others.
- **Three partial indexes** (migration `0019`), built without blocking anybody. They took a filter on a rare kind from 280 to 50 ms.
- **Postgres compiles no query of the API** (`jit = off`): that took up to 200 ms, more than the page itself.
- **A source whose package is gone** gives `class: null`, and its withdrawn events stay in the feed. Its other events still
  end in an error, as before: without the package nobody knows the licence to show with the text.
