// Mockup only: draws the three options from data.js. On the real page the server draws
// today's state, so it reads the same with scripts off, and a small script adds the slider.
(() => {
  const { days, sources, miles, start } = window.COV
  const last = days.length - 1
  const q = new URLSearchParams(location.search)
  const planned = q.get('next') === '1'
  const n = (x) => x.toLocaleString('en-GB')
  const date = (i, o = { day: 'numeric', month: 'long', year: 'numeric' }) => {
    const d = new Date(start + 'T12:00:00Z'); d.setUTCDate(d.getUTCDate() + i)
    return d.toLocaleDateString('en-GB', { timeZone: 'UTC', ...o })
  }
  const short = (i) => date(i, { day: 'numeric', month: 'short' })
  const $ = (s, r = document) => r.querySelector(s)
  const all = (s, r = document) => [...r.querySelectorAll(s)]

  // A step line from a list of values: each day holds its total until the next.
  const steps = (v, x, y) => v.map((d, i) => `${i ? 'H' + x(i) + 'V' : 'M' + x(i) + ' '}${y(d)}`).join('')

  const draw = {
    // Portals collected every day: the staircase.
    portals(el, at) {
      const W = el.clientWidth, H = innerWidth > 860 && el.dataset.tall !== undefined ? 372 : 250, L = 20, R = planned ? 96 : 12, T = 30, B = 28
      const top = planned ? 4 : 3
      const x = (i) => L + (i * (W - L - R)) / last, y = (v) => H - B - (v * (H - B - T)) / top
      const v = days.slice(0, at + 1).map((d) => d.portals)
      const narrow = W < 460
      const names = narrow ? ['Dutch laws', 'Dutch gazettes', 'EU law'] : ['Dutch laws and regulations', 'Dutch gazettes and papers', 'EU law and Official Journal']
      let s = `<svg width="${W}" height="${H}" role="img" aria-label="Portals collected every day: ${days[at].portals} on ${date(at)}">`
      for (let k = 1; k <= top; k++) s += `<line x1="${L}" x2="${W}" y1="${y(k)}" y2="${y(k)}" stroke="var(--line)"/><text x="0" y="${y(k) + 5}">${k}</text>`
      s += `<line x1="${L}" x2="${W}" y1="${y(0)}" y2="${y(0)}" stroke="var(--control-border)"/><text x="0" y="${y(0) + 5}">0</text>`
      s += `<path d="${steps(v, x, y)}V${y(0)}H${x(0)}Z" fill="var(--chart-bar)" opacity=".22"/><path d="${steps(v, x, y)}" fill="none" stroke="var(--chart-bar)" stroke-width="2.5" stroke-linejoin="round"/>`
      sources.forEach((src, k) => {
        if (at < src.live) return
        s += `<circle cx="${x(src.live)}" cy="${y(k + 1)}" r="5.5" fill="var(--ink)" stroke="var(--panel)" stroke-width="2"/><text class="strong" x="${x(src.live) - 10}" y="${y(k + 1) - 9}" text-anchor="end">${names[k]}</text><text x="${x(src.live) - 10}" y="${y(k + 1) + 17}" text-anchor="end">${short(src.live)}</text>`
      })
      if (planned) s += `<path d="M${x(at)} ${y(days[at].portals)}V${y(4)}H${W}" fill="none" stroke="var(--ink-secondary)" stroke-width="2" stroke-dasharray="5 5"/><text class="strong" x="${x(at) - 10}" y="${y(4) - 9}" text-anchor="end">United Kingdom</text><text x="${x(at) - 10}" y="${y(4) + 17}" text-anchor="end">planned</text>`
      s += `<text x="${L}" y="${H - 4}">${short(0)}</text><text x="${x(last)}" y="${H - 4}" text-anchor="${planned ? 'middle' : 'end'}">${short(last)}</text></svg>`
      el.innerHTML = s
    },
    // Documents, one layer per portal, each named at its right-hand end.
    climb(el) {
      const W = el.clientWidth, narrow = W < 600, H = narrow ? 300 : 380, L = narrow ? 4 : 64, R = narrow ? 4 : 190, T = 34, B = 28, max = 200000
      const x = (i) => L + (i * (W - L - R)) / last, y = (v) => H - B - (v * (H - B - T)) / max
      const order = ['b', 'o', 'e'], ink = { b: 'var(--ink)', o: 'var(--ink-secondary)', e: 'var(--chart-bar)' }
      const label = { b: 'Dutch laws', o: 'Dutch gazettes', e: 'EU law' }
      let s = `<svg width="${W}" height="${H}" role="img" aria-label="Documents held, by portal, 14 December 2026 to 1 January 2027, from 0 to ${n(days[last].docs)}">`
      for (const g of [50000, 100000, 150000, 200000]) s += `<line x1="${L}" x2="${W - R}" y1="${y(g)}" y2="${y(g)}" stroke="var(--line)"/>` + `<text x="${narrow ? 0 : L - 10}" y="${y(g) + (narrow ? -5 : 5)}" text-anchor="${narrow ? 'start' : 'end'}">${n(g)}</text>`
      let base = days.map(() => 0)
      for (const k of order) {
        const top = days.map((d, i) => base[i] + d[k]), rev = base.map((v, i) => [x(i), y(v)]).reverse()
        let back = ''; rev.forEach(([px, py], i) => { back += i ? `V${py}H${px}` : `V${py}` })
        s += `<path d="${steps(top, x, y)}${back}Z" fill="${ink[k]}" stroke="var(--panel)" stroke-width="2"/>`
        const mid = y((base[last] + top[last]) / 2)
        s += narrow ? '' : `<text class="strong" x="${W - R + 12}" y="${mid - 2}">${label[k]}</text><text x="${W - R + 12}" y="${mid + 17}">${n(days[last][k])}</text>`
        base = top
      }
      sources.forEach((src, k) => {
        const px = x(src.live), py = y(days[src.live].docs)
        s += `<line x1="${px}" x2="${px}" y1="${py}" y2="${py - 10}" stroke="var(--ink)" stroke-width="1.5"/><circle cx="${px}" cy="${py - 20}" r="11" fill="var(--ink)"/><text x="${px}" y="${py - 15.5}" text-anchor="middle" style="fill:var(--on-ink);font-weight:600">${k + 1}</text>`
      })
      s += `<line x1="${L}" x2="${W - R}" y1="${y(0)}" y2="${y(0)}" stroke="var(--control-border)"/><text x="${L}" y="${H - 4}">${short(0)}</text><text x="${W - R}" y="${H - 4}" text-anchor="end">${short(last)}</text>`
      s += `<g id="hair" visibility="hidden"><line y1="${T}" y2="${y(0)}" stroke="var(--ink)" stroke-dasharray="3 3"/></g></svg>`
      el.innerHTML = s
      const read = $('#climb-read'), rest = read.textContent
      el.onpointermove = (ev) => {
        const i = Math.max(0, Math.min(last, Math.round((ev.clientX - el.getBoundingClientRect().left - L) / ((W - L - R) / last))))
        const h = $('#hair', el); h.setAttribute('visibility', 'visible'); h.setAttribute('transform', `translate(${x(i)} 0)`)
        read.textContent = `${date(i)}: ${n(days[i].docs)} documents, ${days[i].portals} of 3 portals live.`
      }
      el.onpointerleave = () => { $('#hair', el).setAttribute('visibility', 'hidden'); read.textContent = rest }
    },
    spark(el, at) {
      const key = el.dataset.spark, W = el.clientWidth, H = 44, v = days.map((d) => d[key]), m = Math.max(...v)
      const x = (i) => (i * (W - 8)) / last, y = (d) => H - 2 - (d * (H - 8)) / m
      const w = v.slice(0, at + 1)
      el.innerHTML = `<svg width="${W}" height="${H}" aria-hidden="true"><line x1="0" x2="${W}" y1="${H - 1}" y2="${H - 1}" stroke="var(--line)"/><path d="${steps(w, x, y)}" fill="none" stroke="var(--chart-bar)" stroke-width="2"/><circle cx="${x(at)}" cy="${y(v[at])}" r="4" fill="var(--ink)"/></svg>`
    },
    books(el, at) {
      const k = el.dataset.books, now = Math.round(days[at][k] / 1000), was = at ? Math.round(days[at - 1][k] / 1000) : 0
      el.innerHTML = Array.from({ length: now }, (_, i) => `<i${i >= was ? ' class="new"' : ''} style="--h:${[88, 100, 78, 94, 84, 100, 72, 90, 97, 81][(i * 7 + (i >> 2)) % 10]}%"></i>`).join('')
      el.setAttribute('aria-label', `${n(days[at][k])} documents`)
    },
    law(el, at) {
      const d = days[at], p = at ? days[at - 1] : d
      const m = (now, was, text = n(now)) => (now !== was ? `<mark>${text}</mark>` : text)
      const word = ['no portal', 'one portal', 'two portals', 'three portals']
      const live = sources.filter((s) => at >= s.live).map((s) => (at === s.live ? `<mark>${s.name}</mark>` : s.name))
      const list = live.length > 1 ? live.slice(0, -1).join(', ') + ' and ' + live.at(-1) : live[0]
      el.innerHTML = `
        <article><h4>Article 1. Breadth</h4><p>${d.portals ? `Constanto collects from ${m(d.portals, p.portals, word[d.portals])}, once a day, every source: ${list}.` : 'Constanto is being built. No portal is collected every day yet.'}</p></article>
        <article><h4>Article 2. Depth</h4><p>It holds ${m(d.docs, p.docs)} documents. Each version of a law is kept, and none is overwritten.</p></article>
        <article><h4>Article 3. Detail</h4><p>Up to ${m(d.fields, p.fields)} metadata fields describe a law, its versions and its articles.</p></article>
        <article><h4>Article 4. Checks</h4><p>A day's collection passes ${m(d.checks, p.checks)} checks before it is published. The service itself passes ${m(d.tests, p.tests)} automated tests.</p></article>
        <article><h4>Article 5. Pace</h4><p>Since 14 December 2026, ${m(d.updates, p.updates)} updates have shipped.</p></article>`
    },
  }

  const show = (at) => {
    all('[data-draw=portals]').forEach((el) => draw.portals(el, at))
    all('[data-draw=climb]').forEach((el) => draw.climb(el))
    all('[data-draw=law]').forEach((el) => draw.law(el, at))
    all('[data-spark]').forEach((el) => draw.spark(el, at))
    all('[data-books]').forEach((el) => draw.books(el, at))
    all('[data-n]').forEach((el) => { el.textContent = n(days[at][el.dataset.n]) })
    all('[data-date]').forEach((el) => { el.textContent = date(at) })
    all('[data-added]').forEach((el) => { const a = at ? days[at].docs - days[at - 1].docs : 0; el.textContent = a > 0 ? `${n(a)} documents added on ${date(at, { day: 'numeric', month: 'long' })}` : 'No documents added this day'; el.classList.toggle('none', !$('.cov-books i.new')) })
    all('.cov-miles li').forEach((li, i) => li.classList.toggle('off', miles[i][0] > at))
    all('[data-live]').forEach((el) => { const src = sources.find((x) => x.k === el.dataset.live); el.textContent = at >= src.live ? `Collected every day since ${date(src.live)}.` : days[at][src.k] ? 'Filling the shelf before its daily start.' : 'Not started yet.' })
    const r = $('#cov-day'); if (r) { r.value = at; r.setAttribute('aria-valuetext', date(at)) }
  }

  all('.cov-miles').forEach((el) => { el.innerHTML = miles.map(([i, t, d]) => `<li><span class="cov-note">${date(i, { day: 'numeric', month: 'long' })}</span><b>${t}</b><span class="cov-note">${d}</span></li>`).join('') })
  all('[data-table]').forEach((el) => {
    el.innerHTML = `<table><thead><tr><th>Day</th><th>Portals</th><th>Documents</th><th>Metadata fields</th><th>Checks</th><th>Tests</th><th>Updates</th></tr></thead><tbody>${days.map((d, i) => `<tr><td>${date(i)}</td><td>${d.portals}</td><td>${n(d.docs)}</td><td>${d.fields}</td><td>${d.checks}</td><td>${n(d.tests)}</td><td>${d.updates}</td></tr>`).join('')}</tbody></table>`
  })

  const from = q.has('day') ? Number(q.get('day')) : last
  let at = from, timer
  show(at)
  const r = $('#cov-day'), b = $('#cov-play')
  const stop = () => { clearInterval(timer); timer = 0; if (b) b.textContent = 'Play from day one' }
  r?.addEventListener('input', () => { stop(); show((at = Number(r.value))) })
  b?.addEventListener('click', () => {
    if (timer) return stop()
    show((at = 0)); b.textContent = 'Stop'
    timer = setInterval(() => { show(++at); if (at >= last) stop() }, 450)
  })
  let w = innerWidth
  addEventListener('resize', () => { if (innerWidth !== w) { w = innerWidth; show(at) } })
})()
