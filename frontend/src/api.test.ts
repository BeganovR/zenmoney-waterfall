import { afterEach, describe, expect, it, vi } from 'vitest'
import { request } from './api'

afterEach(() => vi.unstubAllGlobals())

describe('API error messages', () => {
  it.each([400, 409, 422])('surfaces a readable detail for status %s', async (status) => {
    vi.stubGlobal('window', {})
    vi.stubGlobal('fetch', async () => Response.json({ detail: '  Событие уже оплачено  ' }, { status }))
    await expect(request('/timeline')).rejects.toThrow('Событие уже оплачено')
  })

  it('keeps the fallback for non-JSON and validation arrays', async () => {
    vi.stubGlobal('window', {})
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response('proxy error', { status: 409 }))
      .mockResolvedValueOnce(Response.json({ detail: [{}] }, { status: 422 }))
    vi.stubGlobal('fetch', fetch)
    await expect(request('/timeline')).rejects.toThrow('Данные изменились')
    await expect(request('/timeline')).rejects.toThrow('Проверьте поля')
  })
})


it('keeps network errors readable and sends the version captured on open', async () => {
  vi.stubGlobal('window', {})
  const fetch = vi.fn().mockRejectedValue(new TypeError('Failed to fetch'))
  vi.stubGlobal('fetch', fetch)
  await expect(request('/goals/1', 'PATCH', { name: 'Ужин' }, { budgetVersion: '2026-12-01:42' })).rejects.toThrow('Нет связи с сервером')
  expect(fetch.mock.calls[0][1].headers['X-Budget-Version']).toBe('2026-12-01:42')
})
