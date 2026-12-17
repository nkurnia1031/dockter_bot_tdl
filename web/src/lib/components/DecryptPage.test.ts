import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import DecryptPage from '../../routes/decrypt/+page.svelte';

describe('Decrypt page shortlink resolver', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('renders decrypted HTTP URLs as clickable links', async () => {
    const requests: { path: string; method: string; body?: Record<string, unknown> }[] = [];
    let savedHistoryItem: { id: string; result: string; created_at: string } | null = null;
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const path = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : undefined;
      requests.push({ path, method, body });
      if (path.includes('/decrypt/history') && method === 'POST') {
        savedHistoryItem = {
          id: 'decrypt-result-1',
          result: 'https://qiwi.gg/file/aHda4057-HDHTIND884',
          created_at: '2026-10-20T00:00:00Z'
        };
        return new Response(JSON.stringify({ item: savedHistoryItem }), { status: 201 });
      }
      if (path.includes('/decrypt/history')) return new Response(JSON.stringify({
        items: savedHistoryItem ? [savedHistoryItem] : [],
        total: savedHistoryItem ? 1 : 0,
        next_offset: null
      }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));
    render(DecryptPage);

    await fireEvent.input(screen.getByRole('textbox', { name: 'Teks terenkripsi' }), {
      target: { value: 'a77894319ebfd94509a5db3c280d9aee30d8f20e48773993e3a07eda5632fcf4050a8da670fb4831a28b1f68f6cef20af063b32024485302' }
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Dekripsi' }));

    const link = await screen.findByRole('link', { name: 'https://qiwi.gg/file/aHda4057-HDHTIND884' });
    expect(link.getAttribute('href')).toBe('https://qiwi.gg/file/aHda4057-HDHTIND884');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
    expect(screen.queryByRole('textbox', { name: 'Hasil dekripsi' })).toBeNull();
    expect(await screen.findByText('Dekripsi selesai dan hasilnya disimpan di riwayat.')).toBeTruthy();
    expect(requests.find((request) => request.path.includes('/decrypt/history') && request.method === 'POST')?.body)
      .toEqual({ result: 'https://qiwi.gg/file/aHda4057-HDHTIND884' });
    expect(await screen.findByRole('button', { name: /Tampilkan hasil dekripsi/ })).toBeTruthy();
  });

  it('loads a previously saved decrypted result from history', async () => {
    const previousResult = 'https://files.example.test/previous.zip';
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const path = String(input);
      if (path.includes('/decrypt/history')) {
        return new Response(JSON.stringify({ items: [{
          id: 'decrypt-result-old',
          result: previousResult,
          created_at: '2026-10-19T12:00:00Z'
        }], total: 1, next_offset: null }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));
    render(DecryptPage);

    await fireEvent.click(await screen.findByRole('button', { name: /Tampilkan hasil dekripsi/ }));

    expect(await screen.findByRole('link', { name: previousResult })).toBeTruthy();
    expect(screen.getByText('Hasil dekripsi dimuat dari riwayat.')).toBeTruthy();
  });

  it('shows an error when Getlink job submit returns an error response', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const path = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      if (path.includes('/decrypt/history') || path.includes('/decrypt/getlink/jobs?')) {
        return new Response(JSON.stringify({ items: [], total: 0, active_count: 0, next_offset: null }), { status: 200 });
      }
      if (path === '/api/v1/decrypt/getlink/jobs' && method === 'POST') {
        return new Response(JSON.stringify({
          error: { code: 'GETLINK_URL_INVALID', message: 'Baris ke-1 bukan URL http:// atau https:// yang valid tanpa kredensial.' }
        }), { status: 422 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));
    render(DecryptPage);

    await fireEvent.input(screen.getByLabelText('URL target'), { target: { value: 'ftp://bad.example/file' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Jalankan Getlink' }));

    expect(await screen.findByText('Baris ke-1 bukan URL http:// atau https:// yang valid tanpa kredensial.')).toBeTruthy();
  });

  it('submits background Getlink job, shows succeeded destination URL in history without auto-opening it', async () => {
    const shortlink = 'https://pndk.to/opaque-code';
    const destination = 'https://files.example.test/book.zip';
    const requests: { path: string; method: string; body?: Record<string, unknown> }[] = [];
    let submitted = false;
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const path = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : undefined;
      requests.push({ path, method, body });
      if (path.includes('/decrypt/history')) {
        return new Response(JSON.stringify({ items: [], total: 0, next_offset: null }), { status: 200 });
      }
      if (path === '/api/v1/decrypt/getlink/jobs' && method === 'POST') {
        submitted = true;
        return new Response(JSON.stringify({
          items: [{
            id: 'gl-1',
            status: 'queued',
            target_url: shortlink,
            last_log_line: 'Menunggu antrean…',
            created_at: '2026-12-15T10:00:00Z',
            updated_at: '2026-12-15T10:00:00Z',
          }]
        }), { status: 202 });
      }
      if (path.includes('/decrypt/getlink/jobs?scope=active')) {
        return new Response(JSON.stringify({ items: [], total: 0, active_count: 0, next_offset: null }), { status: 200 });
      }
      if (path.includes('/decrypt/getlink/jobs?scope=history')) {
        const items = submitted
          ? [{
              id: 'gl-1',
              status: 'succeeded',
              target_url: shortlink,
              final_url: destination,
              created_at: '2026-12-15T10:00:00Z',
              updated_at: '2026-12-15T10:00:05Z',
              finished_at: '2026-12-15T10:00:05Z',
            }]
          : [];
        return new Response(JSON.stringify({ items, total: items.length, active_count: 0, next_offset: null }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);

    render(DecryptPage);
    await fireEvent.input(screen.getByLabelText('URL target'), { target: { value: shortlink } });
    await fireEvent.click(screen.getByRole('button', { name: 'Jalankan Getlink' }));

    const outputLink = await screen.findByRole('link', { name: destination });
    expect(outputLink.getAttribute('href')).toBe(destination);
    expect(outputLink.getAttribute('target')).toBe('_blank');
    expect(requests.find((request) => request.path === '/api/v1/decrypt/getlink/jobs' && request.method === 'POST')?.body)
      .toEqual({ urls: [shortlink] });
    expect(await screen.findByText('Job Getlink ditambahkan ke antrean latar belakang.')).toBeTruthy();
    expect(open).not.toHaveBeenCalled();
  });

  it('shows live TeraBox download status badges, refreshes without reload, and routes Download to shared quickDownload wizard (#212, #213)', async () => {
    const { quickDownload } = await import('$lib/quick-download.svelte');
    quickDownload.close();
    let statusPhase: 'processing' | 'succeeded' = 'processing';
    const tbUrl = 'https://1024terabox.com/s/1demoShare';

    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = new URL(String(input), 'https://ui.test');
      const path = `${url.pathname}${url.search}`;
      if (path.includes('/decrypt/history') || path.includes('/decrypt/getlink/jobs?scope=active')) {
        return new Response(JSON.stringify({ items: [], total: 0, active_count: 0, next_offset: null }), { status: 200 });
      }
      if (path.includes('/decrypt/getlink/jobs?scope=history')) {
        return new Response(JSON.stringify({
          items: [
            {
              id: 'gl-tb-1',
              status: 'succeeded',
              target_url: 'https://droplink.co/demo',
              final_url: tbUrl,
              created_at: '2026-12-17T10:00:00Z',
              updated_at: '2026-12-17T10:00:05Z',
              finished_at: '2026-12-17T10:00:05Z',
              terabox_download: statusPhase === 'processing'
                ? { downloaded: false, status: 'processing', label: 'Memproses', file_names: [], total_files: 0 }
                : { downloaded: true, status: 'succeeded', label: 'Sudah diunduh', file_names: ['pack.rar'], total_files: 1 },
            },
          ],
          total: 1,
          active_count: 0,
          next_offset: null,
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(DecryptPage);
    expect(await screen.findByText('Memproses')).toBeTruthy();

    // Clicking Download opens shared quickDownload wizard with URL prefilled
    await fireEvent.click(screen.getByRole('button', { name: 'Download' }));
    expect(quickDownload.isOpen).toBe(true);
    expect(quickDownload.initialUrl).toBe(tbUrl);
    expect(quickDownload.initialProvider).toBe('terabox');
    quickDownload.close();

    // Live refresh updates badge to Sudah diunduh without page reload
    statusPhase = 'succeeded';
    window.dispatchEvent(new CustomEvent('tme3:job-finished'));
    expect(await screen.findByText('Sudah diunduh')).toBeTruthy();
    expect(await screen.findByText(/File diunduh: pack\.rar/)).toBeTruthy();
  });
});
