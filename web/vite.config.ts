import { fileURLToPath, URL } from 'node:url'

import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

// The API serves the built app at /app (docs/web-app.md §9) from src/lawc/api/webapp/,
// under a Content-Security-Policy without 'unsafe-inline': the build must hold no inline
// script or style, which Vite's defaults already give (the entry is a file, CSS is
// extracted). Files under assets/ are named by their hash, so the API caches them forever.
const API = process.env.LAWC_WEB_API ?? 'http://127.0.0.1:8100'

export default defineConfig({
  base: '/app/',
  plugins: [
    // Production templates drop comments; do the same in dev and tests so whitespace
    // around comments renders the same everywhere.
    vue({ template: { compilerOptions: { comments: false } } }),
  ],
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
  },
  define: {
    // vue-i18n: no legacy API, and no message compiler that needs eval (the CSP has no
    // 'unsafe-eval'); messages are compiled just in time without `new Function`.
    __VUE_I18N_LEGACY_API__: false,
    __VUE_I18N_FULL_INSTALL__: false,
    __INTLIFY_PROD_DEVTOOLS__: false,
  },
  build: {
    outDir: '../src/lawc/api/webapp',
    emptyOutDir: true,
    assetsDir: 'assets',
    // Never inline a font or image as a data: URL into CSS or JS; keep them files.
    assetsInlineLimit: 0,
    // The modulepreload polyfill is bundled into the entry, never inlined.
    modulePreload: { polyfill: true },
  },
  server: {
    // The app and /app/api share one origin in production; the dev server mirrors it.
    // The session cookie's Path is /app, so it reaches the proxied API unchanged.
    proxy: {
      '/app/api': { target: API, changeOrigin: false },
      '/guides': { target: API },
      '/docs': { target: API },
    },
  },
})
