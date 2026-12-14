import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import DecryptPage from './+page.svelte';

describe('DecryptPage', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('shows five history entries per page and replaces entries when navigating', async () => {
    const requests: { url: string; method: string }[] = [];
    const history = Array.from({ length: 60 }, (_, index) => ({
      id: `history-${index + 1}`,
      result: `history-result-${index + 1}`,
      created_at: `2026-10-26T10:${String(index).padStart(2, '0')}:00Z`,
    }));
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method });
      if (url.startsWith('/api/v1/decrypt/history?')) {
        const parsed = new URL(url, 'http://local.test');
        const limit = Number(parsed.searchParams.get('limit'));
        const offset = Number(parsed.searchParams.get('offset'));
        const items = history.slice(offset, offset + limit);
        return new Response(JSON.stringify({
          items,
          total: history.length,
          next_offset: offset + items.length < history.length ? offset + items.length : null,
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/jobs?kind=safelink_resolve')) {
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(DecryptPage);

    expect(await screen.findByText('history-result-1')).toBeTruthy();
    expect(screen.getByText('history-result-5')).toBeTruthy();
    expect(screen.queryByText('history-result-6')).toBeNull();
    expect(screen.getByText('5 dari 60 hasil tersimpan')).toBeTruthy();
    const pagination = screen.getByRole('navigation', { name: 'Navigasi halaman riwayat dekripsi' });
    expect(pagination.textContent).toContain('…');
    expect(screen.getByRole('button', { name: 'Halaman 12' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Halaman 6' })).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));

    expect(await screen.findByText('history-result-6')).toBeTruthy();
    expect(screen.getByText('history-result-10')).toBeTruthy();
    expect(screen.queryByText('history-result-1')).toBeNull();
    expect(requests).toContainEqual({
      url: '/api/v1/decrypt/history?limit=5&offset=5',
      method: 'GET',
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Muat ulang' }));
    await waitFor(() => expect(requests.filter((request) =>
      request.url === '/api/v1/decrypt/history?limit=5&offset=5' && request.method === 'GET'
    )).toHaveLength(2));
    expect(screen.getByRole('button', { name: 'Halaman 2' }).getAttribute('aria-current')).toBe('page');
  });

  it('returns to the first page after saving a newly decrypted result', async () => {
    const requests: { url: string; method: string }[] = [];
    const history = Array.from({ length: 12 }, (_, index) => ({
      id: `history-${index + 1}`,
      result: `history-result-${index + 1}`,
      created_at: `2026-10-26T10:${String(index).padStart(2, '0')}:00Z`,
    }));
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method });
      if (url === '/api/v1/decrypt/history' && method === 'POST') {
        const body = JSON.parse(String(init?.body || '{}')) as { result: string };
        const item = {
          id: 'history-new', result: body.result, created_at: '2026-10-26T11:00:00Z',
        };
        history.unshift(item);
        return new Response(JSON.stringify({ item }), { status: 201 });
      }
      if (url.startsWith('/api/v1/decrypt/history?')) {
        const parsed = new URL(url, 'http://local.test');
        const limit = Number(parsed.searchParams.get('limit'));
        const offset = Number(parsed.searchParams.get('offset'));
        const items = history.slice(offset, offset + limit);
        return new Response(JSON.stringify({
          items,
          total: history.length,
          next_offset: offset + items.length < history.length ? offset + items.length : null,
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/jobs?kind=safelink_resolve')) {
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(DecryptPage);

    await screen.findByText('history-result-1');
    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));
    await screen.findByText('history-result-6');
    await fireEvent.click(screen.getByRole('button', { name: 'Isi contoh' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Dekripsi' }));

    await waitFor(() => expect(requests.filter((request) =>
      request.url === '/api/v1/decrypt/history?limit=5&offset=0' && request.method === 'GET'
    )).toHaveLength(2));
    await waitFor(() => expect(
      screen.getByRole('button', { name: 'Halaman 1' }).getAttribute('aria-current')
    ).toBe('page'));
  });

  it('streams Getlink logs from Gateway proxy and exposes detected destination URL', async () => {
    const requests: { url: string; method: string; body?: string; csrfToken?: string | null }[] = [];
    const writeText = vi.fn().mockResolvedValue(undefined);
    document.cookie = 'tme3_csrf=test-csrf; Path=/';
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });

    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({
        url,
        method,
        body: typeof init?.body === 'string' ? init.body : undefined,
        csrfToken: new Headers(init?.headers).get('x-csrf-token'),
      });
      if (url.startsWith('/api/v1/decrypt/history?')) {
        return new Response(JSON.stringify({ items: [], total: 0, next_offset: null }), { status: 200 });
      }
      if (url === '/api/v1/decrypt/getlink' && method === 'POST') {
        const encoder = new TextEncoder();
        const stream = new ReadableStream({
          start(controller) {
            controller.enqueue(encoder.encode('Resolving...\n'));
            controller.enqueue(encoder.encode('Final: https://cdn.example.com/file.mp4\n'));
            controller.close();
          }
        });
        return new Response(stream, { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(DecryptPage);

    await fireEvent.input(screen.getByRole('textbox', { name: 'URL target' }), {
      target: { value: 'https://pndk.to/example' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Jalankan Getlink' }));

    await waitFor(() => expect(requests).toContainEqual({
      url: '/api/v1/decrypt/getlink',
      method: 'POST',
      body: JSON.stringify({ url: 'https://pndk.to/example' }),
      csrfToken: 'test-csrf',
    }));
    expect(await screen.findByText(/Resolving\.\.\./)).toBeTruthy();
    const link = await screen.findByRole('link', { name: 'https://cdn.example.com/file.mp4' });
    expect(link.getAttribute('href')).toBe('https://cdn.example.com/file.mp4');

    await fireEvent.click(screen.getByRole('button', { name: 'Salin URL' }));
    expect(writeText).toHaveBeenCalledWith('https://cdn.example.com/file.mp4');
  });
});
