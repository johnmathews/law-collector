// Mockup only: the viewer's theme, or ?theme=dark|light, or else the system's.
(() => {
  const root = document.documentElement
  const asked = new URLSearchParams(location.search).get('theme')
  const system = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
  root.dataset.theme = asked || root.dataset.theme || system
})()
