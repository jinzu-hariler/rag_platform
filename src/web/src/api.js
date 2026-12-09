const apiBaseUrl = (import.meta.env.VITE_API_BASE_URL || '').trim().replace(/\/+$/, '')

export function apiUrl(path) {
  if (!apiBaseUrl || !path) return path
  return new URL(path, `${apiBaseUrl}/`).toString()
}

export function apiFetch(path, options) {
  return fetch(apiUrl(path), options)
}
