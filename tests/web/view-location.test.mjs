import assert from 'node:assert/strict'
import test from 'node:test'
import { normalizeViewLocation } from '../../src/web/src/viewLocation.js'

test('saved intake links retain every supported filter in the library', () => {
  const url = new URL('http://localhost:9663/?view=claims&q=SChain&kind=knowledge_base&health=pending_review&from=2026-12-01&to=2026-12-09&page=3')
  assert.equal(normalizeViewLocation(url), true)
  assert.equal(url.searchParams.get('view'), 'library')
  for (const [key, value] of Object.entries({ library_q: 'SChain', library_kind: 'knowledge_base', library_health: 'pending_review', library_from: '2026-12-01', library_to: '2026-12-09', library_page: '3' })) assert.equal(url.searchParams.get(key), value)
  for (const key of ['q', 'kind', 'health', 'from', 'to', 'page']) assert.equal(url.searchParams.has(key), false)
  assert.equal(normalizeViewLocation(url), false)
})

test('library version deep links and other pages remain unchanged', () => {
  for (const query of ['view=library&library_doc=media%3Adoc_1&library_version=version_1&library_deleted=true', 'view=facts&fact_q=SChain&fact_page=2', 'view=docflow']) {
    const url = new URL('http://localhost:9663/?' + query), before = url.href
    assert.equal(normalizeViewLocation(url), false)
    assert.equal(url.href, before)
  }
})
