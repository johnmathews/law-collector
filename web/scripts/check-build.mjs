// Fails when the built index.html has anything the CSP would block (script-src 'self';
// style-src 'self'): an inline <script>, a <style> element or a style= attribute.
// `npm run build` runs it after Vite; `node scripts/check-build.mjs <file>` checks
// another file.
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const file = process.argv[2] ?? join(here, '..', '..', 'src', 'lawc', 'api', 'webapp', 'index.html')
const html = readFileSync(file, 'utf8')

const problems = []
for (const match of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi)) {
  const [, attributes, body] = match
  if (!/\bsrc\s*=/i.test(attributes) || body.trim()) problems.push(`an inline script: ${match[0].slice(0, 80)}`)
}
for (const match of html.matchAll(/<style\b[^>]*>/gi)) problems.push(`a <style> element: ${match[0]}`)
for (const match of html.matchAll(/<[a-z][^>]*\sstyle\s*=/gi)) problems.push(`a style attribute: ${match[0].slice(0, 80)}`)
for (const match of html.matchAll(/<[a-z][^>]*\son[a-z]+\s*=/gi)) problems.push(`an inline event handler: ${match[0].slice(0, 80)}`)

if (problems.length) {
  console.error(`check-build: ${file} breaks the CSP:\n  ${problems.join('\n  ')}`)
  process.exit(1)
}
console.log('check-build: index.html has no inline script, style or style attribute.')
