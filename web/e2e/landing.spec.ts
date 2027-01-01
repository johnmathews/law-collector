// The landing, how-it-works and updates pages (docs/landing-page.md §6): the action's words
// for a visitor, with scripts off and after signing in; the pages in both languages
// audited with axe in light and dark at 1280px and 375px; no sideways scroll, no CSP
// violation, no request to another host.
// It creates no key and no watch, and the one sign-in runs in its own browser context and
// signs out, so flow.spec.ts passes whether this file runs before it or after it.
import { expect, test, type Page } from '@playwright/test'

import { audit, EMAIL, PASSWORD, SETTLE_MS, watchConsole } from './support'

/** Every request the page makes, to check that none leaves the API's origin. */
function watchRequests(page: Page): string[] {
  const urls: string[] = []
  page.on('request', (request) => urls.push(request.url()))
  return urls
}

function action(page: Page) {
  return page.locator('header a[data-account]')
}

for (const lang of ['en', 'nl'] as const) {
  const words = lang === 'en' ? { signIn: 'Sign in', headline: 'Dutch and EU law, as data' } : { signIn: 'Inloggen', headline: 'Nederlands en Europees recht, als data' }

  test(`a visitor sees the ${lang} page, its links and "${words.signIn}", and it passes the audit`, async ({ page, baseURL }) => {
    const problems = watchConsole(page)
    const requests = watchRequests(page)
    const session = page.waitForResponse((response) => response.url().endsWith('/app/api/session'))
    await page.goto(`/?lang=${lang}`)
    expect((await session).status()).toBe(401)
    await expect(page.locator('html')).toHaveAttribute('lang', lang)
    await expect(page.getByRole('heading', { level: 1 })).toHaveText(words.headline)
    await expect(action(page)).toHaveText(words.signIn)
    await expect(action(page)).toHaveAttribute('href', '/app/')
    for (const href of ['/docs', '/guides/', '/app/']) {
      await expect(page.locator(`main a[href="${href}"]`)).toHaveCount(1)
    }
    // The example shows all three kinds of change, and its number and licence are links.
    for (const tag of ['ins', 'del', 'mark']) await expect(page.locator(`.lp-law ${tag}`).first()).toBeVisible()
    await expect(page.locator('.lp-details a')).toHaveCount(2)
    await audit(page, `landing-${lang}`)
    const origin = new URL(baseURL ?? '').origin
    expect(requests.filter((url) => new URL(url).origin !== origin)).toEqual([])
    expect(problems).toEqual([])
  })
}

for (const lang of ['en', 'nl'] as const) {
  const words =
    lang === 'en'
      ? { nav: 'How it works', more: 'How Constanto works', headline: 'Official law, checked and kept current for you' }
      : { nav: 'Zo werkt het', more: 'Zo werkt Constanto', headline: 'Officieel recht, gecontroleerd en actueel voor je' }

  test(`the ${lang} how-it-works page opens from the landing page and passes the audit`, async ({ page, baseURL }) => {
    const problems = watchConsole(page)
    const requests = watchRequests(page)
    await page.goto(`/?lang=${lang}`)
    // The link under the hero's paragraph: the one phones see, as the top row's links hide.
    await page.locator('main').getByRole('link', { name: words.more }).click()
    await expect(page).toHaveURL(new RegExp(`/how-it-works\\?lang=${lang}$`))
    await expect(page.locator('html')).toHaveAttribute('lang', lang)
    await expect(page.getByRole('heading', { level: 1 })).toHaveText(words.headline)
    await expect(page.getByRole('navigation').getByRole('link', { name: words.nav })).toHaveAttribute('aria-current', 'page')
    await expect(page.locator('main ol li')).toHaveCount(4)
    await audit(page, `how-it-works-${lang}`)
    const origin = new URL(baseURL ?? '').origin
    expect(requests.filter((url) => new URL(url).origin !== origin)).toEqual([])
    expect(problems).toEqual([])
  })
}

for (const lang of ['en', 'nl'] as const) {
  const words =
    lang === 'en'
      ? { more: 'See our latest updates', headline: 'Dutch and EU law, and growing fast' }
      : { more: 'Bekijk onze laatste updates', headline: 'Nederlands en Europees recht, en het groeit snel' }

  test(`the ${lang} updates page opens from the landing page and passes the audit`, async ({ page, baseURL }) => {
    const problems = watchConsole(page)
    const requests = watchRequests(page)
    await page.goto(`/?lang=${lang}`)
    await page.locator('main').getByRole('link', { name: words.more }).click()
    await expect(page).toHaveURL(new RegExp(`/updates\\?lang=${lang}$`))
    await expect(page.locator('html')).toHaveAttribute('lang', lang)
    await expect(page.getByRole('heading', { level: 1 })).toHaveText(words.headline)
    await expect(page.getByRole('navigation').getByRole('link', { name: 'Updates' })).toHaveAttribute('aria-current', 'page')
    await audit(page, `updates-${lang}`)
    const origin = new URL(baseURL ?? '').origin
    expect(requests.filter((url) => new URL(url).origin !== origin)).toEqual([])
    expect(problems).toEqual([])
  })
}

test('the updates page is complete with scripts off', async ({ browser }) => {
  const context = await browser.newContext({ javaScriptEnabled: false })
  try {
    const page = await context.newPage()
    await page.goto('/updates?lang=en')
    const section = page.locator('main')
    await expect(section.getByRole('heading', { level: 1 })).toBeVisible()
    await expect(section.getByRole('img', { name: /^Documents we hold, by portal/ })).toBeVisible()
    await expect(section.getByRole('img', { name: /^Portals collected every day/ })).toBeVisible()
    await section.getByText('Show as a table').click()
    await expect(section.getByRole('row').nth(1)).toBeVisible()
  } finally {
    await context.close()
  }
})

test("pointing at the documents chart reads out that day, and leaving it restores the line", async ({ page }) => {
  await page.goto('/updates?lang=en')
  const plot = page.locator('[data-cov-climb] .cov-plot')
  const note = page.locator('[data-cov-note]')
  const resting = (await note.textContent()) ?? ''
  const rows = page.locator('.cov-data [data-read]')
  await plot.hover({ position: { x: 1, y: 100 } })
  await expect(note).toHaveText((await rows.first().getAttribute('data-read')) ?? '')
  const width = (await plot.boundingBox())?.width ?? 0
  await plot.hover({ position: { x: width - 1, y: 100 } })
  await expect(note).toHaveText((await rows.last().getAttribute('data-read')) ?? '')
  await expect(page.locator('.cov-hair')).toHaveClass(/is-on/)
  await page.getByRole('heading', { level: 1 }).hover()
  await expect(note).toHaveText(resting)
  await expect(page.locator('.cov-hair')).not.toHaveClass(/is-on/)
})

test("on a phone the documents chart's numbers stay beside it, where no day can cover them", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 800 })
  for (const lang of ['en', 'nl']) {
    await page.goto(`/updates?lang=${lang}`)
    const climb = page.locator('[data-cov-climb]')
    const axis = (await climb.locator('.cov-base').boundingBox())?.x ?? 0
    const card = (await page.locator('.cov-card', { has: climb }).boundingBox())?.x ?? 0
    const ticks = await climb.locator('.cov-tick').all()
    expect(ticks.length).toBeGreaterThan(1)
    for (const tick of ticks) {
      const box = await tick.boundingBox()
      expect(box?.x).toBeGreaterThan(card)
      expect((box?.x ?? 0) + (box?.width ?? 0)).toBeLessThan(axis)
    }
  }
})

test('the language switch is a plain link that works without the browser setting', async ({ page }) => {
  await page.goto('/')
  await expect(page.locator('html')).toHaveAttribute('lang', 'en')
  await page.getByRole('group', { name: 'Language' }).getByRole('link', { name: 'Nederlands' }).click()
  await expect(page).toHaveURL(/\/\?lang=nl$/)
  await expect(page.locator('html')).toHaveAttribute('lang', 'nl')
  await expect(page.getByRole('group', { name: 'Taal' }).getByRole('link', { name: 'Nederlands' })).toHaveAttribute('aria-current', 'true')
})

test('with scripts off the action reads "Sign in", in light and dark', async ({ browser }) => {
  for (const colorScheme of ['light', 'dark'] as const) {
    const context = await browser.newContext({ javaScriptEnabled: false, colorScheme })
    try {
      const page = await context.newPage()
      await page.goto('/')
      await expect(action(page)).toHaveText('Sign in')
      await expect(action(page)).toHaveAttribute('href', '/app/')
    } finally {
      await context.close()
    }
  }
})

test('a signed-in visitor sees "Open your account", and "Sign in" again after signing out', async ({ browser }) => {
  // A context of its own: the session's cookie never reaches another test.
  const context = await browser.newContext()
  try {
    const signIn = await context.request.post('/app/api/session', { data: { email: EMAIL, password: PASSWORD } })
    expect(signIn.status()).toBe(200)
    const csrf = (await signIn.json()).csrf_token as string
    const page = await context.newPage()
    const problems = watchConsole(page)

    await page.goto('/')
    await expect(action(page)).toHaveText('Open your account')
    await expect(action(page)).toHaveAttribute('href', '/app/')
    await page.goto('/?lang=nl')
    await expect(action(page)).toHaveText('Open je account')

    await action(page).click()
    await expect(page).toHaveURL(/\/app\/$/)
    await expect(page.getByRole('heading', { level: 1 })).toBeVisible()

    const signOut = await context.request.delete('/app/api/session', { headers: { 'X-CSRF-Token': csrf } })
    expect(signOut.status()).toBe(204)
    // The server always sends "Sign in", so wait for the script's answer before reading it.
    const after = page.waitForResponse((response) => response.url().endsWith('/app/api/session'))
    await page.goto('/')
    const answer = await after
    expect(answer.status()).toBe(401)
    // Give the script's callback its turn (it never reads the body, so response.finished()
    // would not resolve): a script that swapped the words on any answer has done it by now.
    await page.waitForTimeout(SETTLE_MS)
    await expect(action(page)).toHaveText('Sign in')
    expect(problems).toEqual([])
  } finally {
    await context.close()
  }
})
