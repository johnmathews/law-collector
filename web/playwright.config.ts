// End-to-end tests against a real API serving the built app (web/README.md, "End-to-end").
// Nothing here starts the API: run it yourself, then `npm run test:e2e`.
import { defineConfig, devices } from '@playwright/test'

export default defineConfig({
  testDir: './e2e',
  // The flow shares one account and one key limit, so its steps run in order.
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [['list']],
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
