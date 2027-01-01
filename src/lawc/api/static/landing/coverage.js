/*
 * The updates page (docs/landing-page.md §7). The server draws the charts and every
 * number. This adds one thing: pointing at the documents chart marks a day and reads out
 * its figures, which are the sentences on the table's rows.
 */
(() => {
  const climb = document.querySelector('[data-cov-climb]')
  const note = document.querySelector('[data-cov-note]')
  if (!climb || !note) return
  const plot = climb.querySelector('.cov-plot')
  const hair = climb.querySelector('.cov-hair')
  const days = [...document.querySelectorAll('.cov-data [data-read]')].map((row) => row.dataset.read)
  const resting = note.textContent

  const read = (event) => {
    const box = plot.getBoundingClientRect()
    const share = Math.min(1, Math.max(0, (event.clientX - box.left) / box.width))
    const day = Math.round(share * (days.length - 1))
    const x = `${(100 * day) / (days.length - 1)}%`
    hair.setAttribute('x1', x)
    hair.setAttribute('x2', x)
    hair.classList.add('is-on')
    note.textContent = days[day]
  }
  const rest = () => {
    hair.classList.remove('is-on')
    note.textContent = resting
  }
  climb.addEventListener('pointerdown', read)
  climb.addEventListener('pointermove', read)
  climb.addEventListener('pointerleave', rest)
})()
