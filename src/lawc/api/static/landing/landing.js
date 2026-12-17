/*
 * The landing page at / (docs/landing-page.md). Loaded in <head>, so the theme is set
 * before the page paints.
 * - The theme: `.dark` on <html> from prefers-color-scheme, as the web app does.
 * - The action: the page is served saying "Sign in". If the web app's own session
 *   endpoint answers 200, the visitor is signed in and the action takes the words in its
 *   data-signed-in attribute. Only the status is read; any failure leaves "Sign in".
 */
(() => {
  const root = document.documentElement
  const dark = window.matchMedia('(prefers-color-scheme: dark)')
  const applyTheme = () => root.classList.toggle('dark', dark.matches)
  applyTheme()
  dark.addEventListener('change', applyTheme)

  const checkSession = () => {
    const action = document.querySelector('[data-account]')
    if (!action || !action.dataset.signedIn) return
    fetch('/app/api/session', { credentials: 'same-origin', headers: { Accept: 'application/json' } })
      .then((response) => {
        if (response.ok) action.textContent = action.dataset.signedIn
      })
      .catch(() => {})
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', checkSession)
  else checkSession()
})()
