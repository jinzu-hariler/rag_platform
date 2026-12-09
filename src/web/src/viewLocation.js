// Preserve old links after consolidating file-management views into the library.
export function normalizeViewLocation(url) {
  const view = url.searchParams.get('view')
  if (view === 'deletions') {
    url.searchParams.set('view', 'library')
    url.searchParams.set('library_deleted', 'true')
    url.searchParams.set('library_trash', 'pending_versions')
    url.searchParams.delete('library_kind')
    url.searchParams.delete('library_doc')
    url.searchParams.delete('library_version')
    return true
  }
  if (view !== 'claims') return false
  url.searchParams.set('view', 'library')
  for (const [oldKey, newKey] of Object.entries({ q: 'library_q', kind: 'library_kind', health: 'library_health', from: 'library_from', to: 'library_to', page: 'library_page' })) {
    if (url.searchParams.has(oldKey)) {
      url.searchParams.set(newKey, url.searchParams.get(oldKey))
      url.searchParams.delete(oldKey)
    }
  }
  return true
}
