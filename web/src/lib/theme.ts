// Light and dark follow the system: the `.dark` class on <html> (tokens.css puts the dark
// theme there) mirrors prefers-color-scheme, and changes with it. No inline script: the
// CSP forbids one, so this runs from the bundle before the app mounts.
export function followSystemTheme(win: Window = window): () => void {
  const query = win.matchMedia('(prefers-color-scheme: dark)')
  const apply = () => win.document.documentElement.classList.toggle('dark', query.matches)
  apply()
  query.addEventListener('change', apply)
  return () => query.removeEventListener('change', apply)
}
