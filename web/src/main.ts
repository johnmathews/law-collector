import './styles/tokens.css'
import './styles/base.css'

import { createApp } from 'vue'

import { api } from '@/api'
import { applyLocale, currentLocale, i18n } from '@/i18n'
import { setSession } from '@/lib/session'
import { followSystemTheme } from '@/lib/theme'
import { router } from '@/router'

import App from './App.vue'

// Before the first paint: the theme the system asks for, and <html lang>.
followSystemTheme()
applyLocale(currentLocale())

// The API said the session ended (a 401): back to the sign-in, then back here after it.
api.onUnauthorized = () => {
  setSession(null)
  const here = router.currentRoute.value
  if (here.name !== 'sign-in') {
    void router.push({ name: 'sign-in', query: { reason: 'expired', next: here.fullPath } })
  }
}

createApp(App).use(i18n).use(router).mount('#app')
