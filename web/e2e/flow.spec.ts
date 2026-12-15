// The subscriber's path through the app against a real API: sign in, create a key, see
// its usage, create a watch, then clean up and sign out. Every screen on the way is
// audited with axe in light and dark, at 1280px and 375px (support.ts).
import { expect, test, type Page } from '@playwright/test'

import { audit, cleanUp, EMAIL, PASSWORD, SETTLE_MS, setTheme, watchConsole } from './support'

test.describe.configure({ mode: 'serial' })

// Even after a failure, leave no e2e key or watch behind: the account allows ten keys.
test.afterAll(async ({ playwright, baseURL }) => cleanUp(playwright, baseURL!))

const nav = (page: Page, name: string) =>
  page.getByRole('navigation').getByRole('link', { name, exact: true })

test('switching to dark changes the page (the .dark selector matches tokens.css)', async ({ page }) => {
  await page.goto('/app/sign-in')
  const canvas = () =>
    page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--canvas').trim())
  await setTheme(page, 'light')
  const light = await canvas()
  await setTheme(page, 'dark')
  expect(await canvas(), '--canvas is identical in both themes').not.toBe(light)
})

test('the focus ring is a solid 2px outline at a 2px offset', async ({ page }) => {
  await page.goto('/app/sign-in')
  await page.keyboard.press('Tab')
  await page.waitForTimeout(SETTLE_MS)
  const ring = await page.evaluate(() => {
    const s = getComputedStyle(document.activeElement as Element)
    return `${s.outlineStyle} ${s.outlineWidth} ${s.outlineOffset}`
  })
  expect(ring).toBe('solid 2px 2px')
})

test('a subscriber signs in, makes a key, sees its usage, adds a watch and signs out', async ({ page, request }) => {
  const problems = watchConsole(page)
  const label = `e2e ${Date.now()}`

  // Sign in. A page that needs a session sends the reader here and back afterwards.
  await page.goto('/app/keys')
  await expect(page).toHaveURL(/\/app\/sign-in\?next=(%2F|\/)keys$/)
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible()
  await audit(page, '01-sign-in')
  await page.getByLabel('Email address').fill(EMAIL)
  await page.getByLabel('Password').fill(PASSWORD)
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page).toHaveURL(/\/app\/keys$/)
  await expect(page.getByTestId('signed-in-as').first()).toHaveText(EMAIL)

  // Create a key: the whole key shows once.
  await page.getByRole('button', { name: 'Create a key' }).first().click()
  await page.getByLabel('Key name').fill(label)
  await audit(page, '02-new-key')
  await page.getByRole('button', { name: 'Create key' }).click()
  const reveal = page.getByTestId('reveal')
  await expect(reveal).toBeVisible()
  const key = (await reveal.getByTestId('copy-value').innerText()).trim()
  expect(key).toMatch(/^lawc_[a-z0-9]{12}_\S+$/)
  const prefix = key.split('_')[1]!
  await audit(page, '03-key-reveal')
  await page.getByRole('button', { name: 'Back to your keys' }).click()
  await expect(reveal).toHaveCount(0)
  await expect(page.locator('body')).not.toContainText(key)
  await audit(page, '04-keys')

  // Use the key a few times, then read its usage.
  for (let i = 0; i < 5; i += 1) {
    const response = await request.get('/v1/works?limit=1', { headers: { Authorization: `Bearer ${key}` } })
    expect(response.status()).toBe(200)
  }
  await page.goto(`/app/usage/${prefix}`)
  await expect(page.getByTestId('usage-chart')).toBeVisible()
  await expect(page.getByTestId('usage-card')).toContainText(`${label} · 5 of 1,000 today`)
  await page.getByText('Show as a table').click()
  await expect(page.getByTestId('usage-row')).toHaveCount(30)
  await audit(page, '05-usage')

  // The overview counts it.
  await nav(page, 'Overview').click()
  await expect(page.getByTestId('today-row').filter({ hasText: label })).toContainText('5 of')
  await audit(page, '06-overview')

  // Create a watch: the form catches a plain http address first.
  await nav(page, 'Watches').click()
  await expect(page.getByRole('heading', { level: 1, name: 'Watches' })).toBeVisible()
  await page.getByRole('link', { name: 'Create a watch' }).first().click()
  await page.getByLabel('Key', { exact: true }).selectOption(prefix)
  await page.getByLabel('Webhook URL').fill('http://hooks.example.com/law')
  await page.getByRole('button', { name: 'Create watch' }).click()
  await expect(page.getByRole('alert')).toBeFocused()
  await audit(page, '07-watch-form-errors')
  await page.getByLabel('Webhook URL').fill('https://hooks.example.com/law')
  await page.getByLabel(/^Description/).fill(`${label} watch`)
  await page.getByLabel('Jurisdiction').selectOption('NL')
  await page.getByRole('button', { name: 'Create watch' }).click()
  // The new watch's notice shows once; the URL loses ?created= so a reload does not repeat it.
  await expect(page.getByTestId('live-notice')).toContainText('Watch created')
  await expect(page).toHaveURL(/\/app\/watches$/)
  const row = page.getByTestId('watch-row').filter({ hasText: `${label} watch` })
  await expect(row).toContainText('https://hooks.example.com/law')
  await expect(row).toContainText(`lawc_${prefix}`)
  await expect(row.getByTestId('verify')).toHaveAttribute('open', '')
  await expect(row).toContainText('whpk_')
  await audit(page, '08-watches')

  // Clean up so the next run stays under the key and watch limits.
  await row.getByRole('button', { name: `Delete watch ${label} watch` }).click()
  await expect(page.getByRole('alertdialog')).toBeVisible()
  await audit(page, '09-delete-watch-dialog')
  await page.getByRole('alertdialog').getByRole('button', { name: 'Delete watch' }).click()
  await expect(page.getByRole('alertdialog')).toHaveCount(0)
  await expect(page.getByTestId('watch-row').filter({ hasText: `${label} watch` })).toHaveCount(0)

  await nav(page, 'API keys').click()
  await page.getByRole('button', { name: `Revoke key ${label}` }).click()
  await expect(page.getByRole('alertdialog')).toBeVisible()
  await audit(page, '10-revoke-dialog')
  await page.getByRole('alertdialog').getByRole('button', { name: 'Revoke key' }).click()
  await expect(page.getByTestId('notice-done')).toContainText(`${label} no longer works.`)
  const revoked = await request.get('/v1/works?limit=1', { headers: { Authorization: `Bearer ${key}` } })
  expect(revoked.status()).toBe(401)

  // Sign out: back to sign-in, and the pages need a session again.
  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(page).toHaveURL(/\/app\/sign-in\?reason=signed-out/)
  await expect(page.getByText("You're signed out")).toBeVisible()
  await audit(page, '11-signed-out')
  await page.goto('/app/')
  await expect(page).toHaveURL(/\/app\/sign-in/)

  expect(problems, 'console errors or CSP violations').toEqual([])
})

test('the language switch turns the app Dutch, and the choice survives a reload', async ({ page }) => {
  const problems = watchConsole(page)
  await page.goto('/app/sign-in')
  await page.getByRole('button', { name: 'NL Nederlands' }).click()
  await expect(page.locator('html')).toHaveAttribute('lang', 'nl')
  await page.reload()
  await expect(page.locator('html')).toHaveAttribute('lang', 'nl')
  await expect(page.getByRole('button', { name: 'Inloggen' })).toBeVisible()
  await page.getByLabel('E-mailadres').fill(EMAIL)
  await page.getByLabel('Wachtwoord').fill(PASSWORD)
  await page.getByRole('button', { name: 'Inloggen' }).click()
  await expect(page).toHaveURL(/\/app\/$/)
  await audit(page, '12-overview-nl')
  await nav(page, 'Volgopdrachten').click()
  await audit(page, '13-watches-nl')
  await page.getByRole('button', { name: 'Uitloggen' }).click()
  await expect(page).toHaveURL(/\/app\/sign-in/)
  await page.getByRole('button', { name: 'EN English' }).click()
  expect(problems, 'console errors or CSP violations').toEqual([])
})
