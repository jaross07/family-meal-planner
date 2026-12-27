export function parseIso(iso) {
  const [y, m, d] = iso.split('-').map(Number)
  return new Date(y, m - 1, d)
}

export function toIso(d) {
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

/** The days to load around an anchor date: at least the whole six-week month grid, whichever day the
 * week starts on. The server allows ranges of up to 62 days. */
export function visibleRange(anchor) {
  const y = anchor.getFullYear()
  const m = anchor.getMonth()
  const day = anchor.getDate()
  const start = new Date(y, m, Math.min(day - 14, 1 - 6))
  const latest = new Date(start.getFullYear(), start.getMonth(), start.getDate() + 62)
  const end = new Date(y, m, Math.max(day + 45, 1 + 41))
  return { start, end: end < latest ? end : latest }
}

export function startOfWeek(d, startDay) {
  const dow = d.getDay()
  const diff = (dow - startDay + 7) % 7
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() - diff)
}
