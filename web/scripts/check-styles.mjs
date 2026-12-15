#!/usr/bin/env node
// Keeps the app on its design system (brand/design-system): no raw colour anywhere in
// src/ outside the generated tokens.css, and every CSS variable used is one of the
// standard roles, a named accent, or a space, radius, font or shadow token.
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, relative, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = resolve(fileURLToPath(import.meta.url), '../../src')
const ROLES = new Set([
  'canvas', 'panel', 'tile', 'line', 'control-border', 'ink', 'on-ink', 'ink-secondary',
  'error-ink', 'focus', 'changed-surface', 'changed-edge', 'link', 'chart-bar', 'shadow-pop',
])
const SCALE = /^(space-\d+|radius-(sm|md|lg|full)|font-[a-z]+)$/
const RAW = /#[0-9a-fA-F]{3,8}\b|\b(rgba?|hsla?|oklch|oklab|lab|lch|hwb)\(/
const VAR = /var\(--([a-z0-9-]+)/g

function* files(dir) {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name)
    if (statSync(path).isDirectory()) {
      if (name !== '__tests__') yield* files(path)
    } else if (/\.(vue|ts|css)$/.test(name) && !path.endsWith('styles/tokens.css')) yield path
  }
}

const problems = []
for (const path of files(root)) {
  readFileSync(path, 'utf8').split('\n').forEach((line, index) => {
    const where = `src/${relative(root, path)}:${index + 1}`
    // Hex in a URL fragment or an id is not a colour; only check style-like content.
    // The one value the design system gives without a token (the dialog scrim) is marked.
    const allowed = /^\s*(\/\/|\*|import)/.test(line) || line.includes('/* design-system: scrim */')
    if (RAW.test(line) && !allowed) problems.push(`${where}: raw colour: ${line.trim()}`)
    for (const [, name] of line.matchAll(VAR)) {
      if (!ROLES.has(name) && !SCALE.test(name)) problems.push(`${where}: --${name} is not a design-system token`)
    }
  })
}
if (problems.length) {
  console.error(problems.join('\n'))
  console.error(`\ncheck-styles: ${problems.length} problem(s). Use the roles from tokens.css.`)
  process.exit(1)
}
console.log('check-styles: every colour comes from a design-system role.')
