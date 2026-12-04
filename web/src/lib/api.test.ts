import { afterEach, describe, expect, it, vi } from 'vitest';
import { api, apiConditional } from './api';

describe('static API client', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('uses same-origin cookies and forwards CSRF for mutations', async () => {
    document.cookie = 'tme3_csrf=test-csrf; Path=/';
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal('fetch', fetcher);
    await api('/jobs/terminate-active', { method: 'POST', body: '{}' });
    expect(fetcher).toHaveBeenCalledWith('/api/v1/jobs/terminate-active', expect.objectContaining({ credentials: 'same-origin' }));
    expect(new Headers(fetcher.mock.calls[0][1].headers).get('x-csrf-token')).toBe('test-csrf');
  });

  it('emits global request lifecycle events for visible feedback', async () => {
    const events: string[] = [];
    const record = (event: Event) => events.push(event.type);
    window.addEventListener('tme3:request-start', record);
    window.addEventListener('tme3:request-success', record);
    window.addEventListener('tme3:request-end', record);
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal('fetch', fetcher);

    await api('/jobs', { method: 'POST', body: '{}' });

    expect(events).toEqual(['tme3:request-start', 'tme3:request-success', 'tme3:request-end']);
    window.removeEventListener('tme3:request-start', record);
    window.removeEventListener('tme3:request-success', record);
    window.removeEventListener('tme3:request-end', record);
  });

  it('suppresses request indicator events when quiet is true and handles ETag 304 responses', async () => {
    const events: string[] = [];
    const record = (event: Event) => events.push(event.type);
    window.addEventListener('tme3:request-start', record);
    window.addEventListener('tme3:request-success', record);
    window.addEventListener('tme3:request-end', record);
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ items: [{ id: 'j1' }] }), { status: 200, headers: { ETag: 'W/"abc"' } }))
      .mockResolvedValueOnce(new Response(null, { status: 304, headers: { ETag: 'W/"abc"' } }));
    vi.stubGlobal('fetch', fetcher);

    const first = await apiConditional<{ items: Array<{ id: string }> }>('/jobs?view=summary', null, { quiet: true });
    expect(first).toEqual({ notModified: false, data: { items: [{ id: 'j1' }] }, etag: 'W/"abc"' });

    const second = await apiConditional<{ items: Array<{ id: string }> }>('/jobs?view=summary', first.etag, { quiet: true });
    expect(second).toEqual({ notModified: true, etag: 'W/"abc"' });
    expect(new Headers(fetcher.mock.calls[1][1].headers).get('if-none-match')).toBe('W/"abc"');
    expect(events).toEqual([]);

    window.removeEventListener('tme3:request-start', record);
    window.removeEventListener('tme3:request-success', record);
    window.removeEventListener('tme3:request-end', record);
  });
});
