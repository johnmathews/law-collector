// End-to-end tests against a real API serving the built app (web/README.md, "End-to-end").
// Nothing here starts the API: run it yourself (CI's `e2e` job does), then `npm run test:e2e`.
import { defineConfig, devices } from '@playwright/test'

const CI = !!process.env.CI

export default defineConfig({
  testDir: './e2e',
  // A stray test.only would silently skip the rest of the flow and its audits.
  forbidOnly: CI,
  // The flow shares one account and one key limit, so its steps run in order.
  fullyParallel: false,
  workers: 1,
  // No retries, in CI either: an axe finding or a broken step fails the same way every
  // time, and a retry would hide a flaky step behind a pass and double a failing run.
  retries: 0,
  // CI: annotations on the pull request, and an HTML report (with traces and the
  // failing screenshots) that the job uploads; never opened, as nobody is there to see it.
  reporter: CI
    ? [['list'], ['github'], ['html', { open: 'never', outputFolder: 'playwright-report' }]]
    : [['list']],
  timeout: 120_000,
  use: {
    baseURL: process.env.LAWC_E2E_BASE_URL ?? 'http://127.0.0.1:8111',
    colorScheme: 'light',
    locale: 'en-GB',
    viewport: { width: 1280, height: 900 },
    trace: 'retain-on-failure',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'], viewport: { width: 1280, height: 900 } } }],
})
