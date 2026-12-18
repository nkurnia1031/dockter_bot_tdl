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

  it('submits multi-line background Getlink jobs, renders per-job single-line live log, and displays history actions', async () => {
    const requests: { url: string; method: string; body?: string; csrfToken?: string | null }[] = [];
    const writeText = vi.fn().mockResolvedValue(undefined);
    document.cookie = 'tme3_csrf=test-csrf; Path=/';
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });

    let activeJobs: Record<string, unknown>[] = [];
    let historyJobs: Record<string, unknown>[] = [
      {
        id: 'gl-done-1',
        status: 'succeeded',
        target_url: 'https://pndk.to/done',
        final_url: 'https://cdn.example.com/file.mp4',
        last_log_line: null,
        error_message: null,
        error_log: null,
        created_at: '2026-12-15T10:00:00Z',
        updated_at: '2026-12-15T10:00:10Z',
        finished_at: '2026-12-15T10:00:10Z',
      },
      {
        id: 'gl-fail-1',
        status: 'failed',
        target_url: 'https://pndk.to/broken',
        final_url: null,
        last_log_line: 'Step 2 failed',
        error_message: 'Tidak ada URL tujuan yang terdeteksi dari output Getlink.',
        error_log: 'Step 1\nStep 2 failed',
        created_at: '2026-12-15T09:59:00Z',
        updated_at: '2026-12-15T09:59:10Z',
        finished_at: '2026-12-15T09:59:10Z',
      },
    ];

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
      if (url.startsWith('/api/v1/decrypt/getlink/jobs?scope=active')) {
        return new Response(JSON.stringify({ items: activeJobs, total: activeJobs.length, active_count: activeJobs.length, next_offset: null }), { status: 200 });
      }
      if (url.startsWith('/api/v1/decrypt/getlink/jobs?scope=history')) {
        return new Response(JSON.stringify({ items: historyJobs, total: historyJobs.length, active_count: activeJobs.length, next_offset: null }), { status: 200 });
      }
      if (url === '/api/v1/decrypt/getlink/jobs' && method === 'POST') {
        activeJobs = [
          {
            id: 'gl-live-1',
            status: 'running',
            target_url: 'https://pndk.to/a',
            final_url: null,
            last_log_line: 'Step 2: bypass captcha…',
            error_message: null,
            error_log: null,
            created_at: '2026-12-15T10:01:00Z',
            updated_at: '2026-12-15T10:01:01Z',
            finished_at: null,
          },
          {
            id: 'gl-live-2',
            status: 'queued',
            target_url: 'https://pndk.to/b',
            final_url: null,
            last_log_line: 'Menunggu antrean…',
            error_message: null,
            error_log: null,
            created_at: '2026-12-15T10:01:00Z',
            updated_at: '2026-12-15T10:01:00Z',
            finished_at: null,
          },
        ];
        return new Response(JSON.stringify({ items: activeJobs }), { status: 202 });
      }
      if (url === '/api/v1/decrypt/getlink/jobs/gl-live-1/cancel' && method === 'POST') {
        activeJobs = activeJobs.filter((item) => item.id !== 'gl-live-1');
        return new Response(JSON.stringify({ item: { id: 'gl-live-1', status: 'cancelled' } }), { status: 200 });
      }
      if (url === '/api/v1/decrypt/getlink/jobs/gl-fail-1/retry' && method === 'POST') {
        historyJobs = historyJobs.filter((item) => item.id !== 'gl-fail-1');
        return new Response(JSON.stringify({ item: { id: 'gl-fail-1', status: 'queued' } }), { status: 202 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(DecryptPage);

    expect(await screen.findByRole('link', { name: 'https://cdn.example.com/file.mp4' })).toBeTruthy();
    expect(screen.getByText('Cuplikan Log Error')).toBeTruthy();

    await fireEvent.input(screen.getByRole('textbox', { name: 'URL target' }), {
      target: { value: 'https://pndk.to/a\nhttps://pndk.to/b' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Jalankan Getlink' }));

    expect(await screen.findByText('Step 2: bypass captcha…')).toBeTruthy();
    expect(screen.getByText('Menunggu antrean…')).toBeTruthy();
    expect(requests.find((r) => r.url === '/api/v1/decrypt/getlink/jobs' && r.method === 'POST')).toMatchObject({
      body: JSON.stringify({ urls: ['https://pndk.to/a', 'https://pndk.to/b'] }),
      csrfToken: 'test-csrf',
    });

    await fireEvent.click(screen.getByRole('button', { name: 'Salin URL' }));
    expect(writeText).toHaveBeenCalledWith('https://cdn.example.com/file.mp4');

    const cancelButtons = screen.getAllByRole('button', { name: 'Batalkan' });
    await fireEvent.click(cancelButtons[0]);
    await waitFor(() =>
      expect(requests.some((r) => r.url === '/api/v1/decrypt/getlink/jobs/gl-live-1/cancel' && r.method === 'POST')).toBe(true)
    );

    await fireEvent.click(screen.getByRole('button', { name: 'Coba lagi' }));
    await waitFor(() =>
      expect(requests.some((r) => r.url === '/api/v1/decrypt/getlink/jobs/gl-fail-1/retry' && r.method === 'POST')).toBe(true)
    );
  });

  it('shows Download button only for TeraBox Getlink results, strips trailing ellipsis, and queues download via unified modal', async () => {
    const requests: { url: string; method: string; body?: string }[] = [];
    document.cookie = 'tme3_csrf=test-csrf; Path=/';

    const historyJobs = [
      {
        id: 'gl-tb-1',
        status: 'succeeded',
        target_url: 'https://pndk.to/tb',
        final_url: 'https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A%E2%80%A6',
        last_log_line: null,
        error_message: null,
        error_log: null,
        created_at: '2026-12-15T10:05:00Z',
        updated_at: '2026-12-15T10:05:10Z',
        finished_at: '2026-12-15T10:05:10Z',
      },
      {
        id: 'gl-other-1',
        status: 'succeeded',
        target_url: 'https://pndk.to/other',
        final_url: 'https://cdn.example.com/file.mp4',
        last_log_line: null,
        error_message: null,
        error_log: null,
        created_at: '2026-12-15T10:00:00Z',
        updated_at: '2026-12-15T10:00:10Z',
        finished_at: '2026-12-15T10:00:10Z',
      },
    ];

    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({
        url,
        method,
        body: typeof init?.body === 'string' ? init.body : undefined,
      });
      if (url.startsWith('/api/v1/decrypt/history?')) {
        return new Response(JSON.stringify({ items: [], total: 0, next_offset: null }), { status: 200 });
      }
      if (url.startsWith('/api/v1/decrypt/getlink/jobs?scope=active')) {
        return new Response(JSON.stringify({ items: [], total: 0, active_count: 0, next_offset: null }), { status: 200 });
      }
      if (url.startsWith('/api/v1/decrypt/getlink/jobs?scope=history')) {
        return new Response(JSON.stringify({ items: historyJobs, total: historyJobs.length, active_count: 0, next_offset: null }), { status: 200 });
      }
      if (url === '/api/v1/workers') {
        return new Response(JSON.stringify({
          items: [
            { name: 'bot.worker1.naufix.space', enabled: true },
            { name: 'bot.worker2.naufix.space', enabled: false },
          ],
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/utility/tree')) {
        return new Response(JSON.stringify({
          path: '/workspace',
          items: [
            { name: 'biasa', path: '/workspace/biasa', kind: 'directory', files: 0, directories: 0, has_children: false },
          ],
        }), { status: 200 });
      }
      if (url === '/api/v1/pikpak/shares/inspect' && method === 'POST') {
        return new Response(JSON.stringify({
          provider: 'terabox',
          share_id: '1EH00si-gz1IIQVxT7FQw4A',
          title: 'Koleksi Video',
          needs_pass_code: false,
          items: [
            { id: 'fs-1', kind: 'drive#file', name: 'Episode 01.mp4', path: '/Episode 01.mp4', size: 1048576 },
            { id: 'fs-2', kind: 'drive#file', name: 'Episode 02.mp4', path: '/Episode 02.mp4', size: 2097152 },
          ],
        }), { status: 200 });
      }
      if (url === '/api/v1/pikpak/shares/terabox/downloads' && method === 'POST') {
        return new Response(JSON.stringify({
          accepted: true,
          job_id: 'tb-job-99',
          batch_id: 'tb-batch-99',
          worker: 'bot.worker1.naufix.space',
          directory: '/workspace/TeraBox',
          count: 1,
        }), { status: 202 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    const { default: QuickDownloadWizard } = await import('$lib/components/QuickDownloadWizard.svelte');
    render(DecryptPage);
    render(QuickDownloadWizard);

    // Legacy %E2%80%A6 is cleaned in the rendered link
    expect(await screen.findByRole('link', { name: 'https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A' })).toBeTruthy();
    // Only the TeraBox result gets a Download button (not cdn.example.com)
    const downloadButtons = screen.getAllByRole('button', { name: 'Download' });
    expect(downloadButtons).toHaveLength(1);

    await fireEvent.click(downloadButtons[0]);

    // Shared two-step wizard opens and loads files via cleaned URL (without %E2%80%A6)
    expect(await screen.findByRole('dialog', { name: 'Wizard unduhan cepat' })).toBeTruthy();
    expect(await screen.findByText('Episode 01.mp4')).toBeTruthy();
    const inspectReq = requests.find((r) => r.url === '/api/v1/pikpak/shares/inspect' && r.method === 'POST');
    expect(inspectReq).toBeTruthy();
    expect(JSON.parse(inspectReq?.body || '{}')).toEqual({
      url: 'https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A',
      pass_code: '',
      parent_id: '',
    });

    // Step 1: Select first file and click Lanjut
    await fireEvent.click(screen.getByLabelText('Pilih item Episode 01.mp4'));
    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));

    // Step 2: Enter optional subfolder and click Mulai Unduh
    await fireEvent.input(await screen.findByLabelText('Subfolder tujuan'), {
      target: { value: 'TeraBox' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));

    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Wizard unduhan cepat' })).toBeNull();
    });

    const dlReq = requests.find((r) => r.url === '/api/v1/pikpak/shares/terabox/downloads' && r.method === 'POST');
    expect(dlReq).toBeTruthy();
    expect(JSON.parse(dlReq?.body || '{}')).toEqual({
      share_id: '1EH00si-gz1IIQVxT7FQw4A',
      share_url: 'https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A',
      pass_code: '',
      selections: [
        {
          id: 'fs-1',
          kind: 'drive#file',
          name: 'Episode 01.mp4',
          size: 1048576,
          path: '/Episode 01.mp4',
        },
      ],
      worker: 'bot.worker1.naufix.space',
      directory: '/workspace/TeraBox',
      include_share_root: false,
    });

    // Stays on /decrypt and shows success notice with link to /pikpak/
    const link = await screen.findByRole('link', { name: 'Lihat Unduhan Worker' });
    expect(link.getAttribute('href')).toBe('/pikpak/');
    expect(screen.getByText(/bot\.worker1\.naufix\.space/)).toBeTruthy();
  });

  it('marks TeraBox Getlink history item as Sudah diunduh with file summary and Download ulang button', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.startsWith('/api/v1/decrypt/getlink/jobs?scope=history')) {
        return new Response(JSON.stringify({
          items: [
            {
              id: 'gl-done-1',
              target_url: 'https://short.example/terabox-done',
              status: 'succeeded',
              final_url: 'https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A',
              last_log_line: 'Done',
              error_message: null,
              error_log: null,
              created_at: '2026-12-15T10:00:00Z',
              updated_at: '2026-12-15T10:01:00Z',
              finished_at: '2026-12-15T10:01:00Z',
              terabox_download: {
                downloaded: true,
                file_names: ['Video A.mp4', 'Sub B.srt', 'Bonus.mkv'],
                total_files: 3,
              },
            },
          ],
          total: 1,
          active_count: 0,
          next_offset: null,
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [], total: 0, active_count: 0, next_offset: null }), { status: 200 });
    }));

    render(DecryptPage);

    expect(await screen.findByText('Sudah diunduh')).toBeTruthy();
    expect(screen.getByText(/Video A\.mp4, Sub B\.srt \(\+1 lainnya\)/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Download ulang' })).toBeTruthy();
  });
});
