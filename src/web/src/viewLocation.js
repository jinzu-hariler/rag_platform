// Preserve saved intake-record links after consolidating that page into the library.
export function normalizeViewLocation(url) {
  if (url.searchParams.get('view') !== 'claims') return false
  url.searchParams.set('view', 'library')
  for (const [oldKey, newKey] of Object.entries({ q: 'library_q', kind: 'library_kind', health: 'library_health', from: 'library_from', to: 'library_to', page: 'library_page' })) {
    if (url.searchParams.has(oldKey)) {
      url.searchParams.set(newKey, url.searchParams.get(oldKey))
      url.searchParams.delete(oldKey)
    }
  }
  return true
}
