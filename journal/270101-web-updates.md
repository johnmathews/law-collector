# The web app's updates, without TypeScript 7

Dependabot's #101 held 14 updates for `web/` and could not merge: typescript-eslint refuses TypeScript 7, so
the lint step stopped.

- **Taken:** 12 of the 14, with two big steps among them, vitest 4 to 5 and jsdom 29 to 31. Neither needed a
  change in the app or its tests.
- **Held back:** TypeScript stays on 6.0, because typescript-eslint 8.79 allows it below 6.1 only. `@types/node`
  stays on 22, the Node release that `web/.nvmrc` names: types of Node 26 would let code use what 22 lacks.
- **The rule** is in `.github/dependabot.yml`, with when to look again. Dependabot puts all web updates in one
  pull request, so one that cannot merge holds up the rest.
