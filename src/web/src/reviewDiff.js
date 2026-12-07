function tokens(text) {
  return String(text || '').match(/\d+(?:[.,]\d+)*|[a-zA-Z_]+|\s+|./gsu) || []
}

// Compare the evidence excerpts, with a bounded matrix for unusually long quotes.
export function reviewDiff(newText, oldText) {
  const next = tokens(newText)
  const prev = tokens(oldText)
  const sides = { new: [], old: [], changed: false }
  const add = (side, text, changed = false) => {
    if (!text) return
    const parts = sides[side]
    if (parts.at(-1)?.changed === changed) parts.at(-1).text += text
    else parts.push({ text, changed })
    sides.changed ||= changed
  }
  const common = text => { add('new', text); add('old', text) }

  let start = 0
  while (start < next.length && start < prev.length && next[start] === prev[start]) start++
  let a = next.length, b = prev.length
  while (a > start && b > start && next[a - 1] === prev[b - 1]) { a--; b-- }
  common(next.slice(0, start).join(''))
  if (a === start || b === start || (a - start) * (b - start) > 65536) {
    add('new', next.slice(start, a).join(''), true)
    add('old', prev.slice(start, b).join(''), true)
  } else {
    const width = b - start + 1
    const lengths = new Uint32Array((a - start + 1) * width)
    const at = (i, j) => (i - start) * width + j - start
    for (let i = a - 1; i >= start; i--) {
      for (let j = b - 1; j >= start; j--) {
        lengths[at(i, j)] = next[i] === prev[j] ? 1 + lengths[at(i + 1, j + 1)] : Math.max(lengths[at(i + 1, j)], lengths[at(i, j + 1)])
      }
    }
    let i = start, j = start
    while (i < a || j < b) {
      if (i < a && j < b && next[i] === prev[j]) { common(next[i]); i++; j++ }
      else if (i < a && (j === b || lengths[at(i + 1, j)] >= lengths[at(i, j + 1)])) add('new', next[i++], true)
      else add('old', prev[j++], true)
    }
  }
  common(next.slice(a).join(''))
  return sides
}
