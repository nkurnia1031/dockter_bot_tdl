import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import StorageTransferPanel from './StorageTransferPanel.svelte';

describe('StorageTransferPanel', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('browses dual explorers, adds multiple destinations, previews mixed routes, and submits transfer job', async () => {
    const requests: { url: string; method: string; body?: string }[] = [];

    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method, body: typeof init?.body === 'string' ? init.body : undefined });

      if (url === '/api/v1/storage/transfer/endpoints') {
        return new Response(JSON.stringify({
          remotes: [
            { name: 'gdrive1', type: 'drive' },
            { name: 'gdrive2', type: 'drive' },
            { name: 'terabox', type: 'terabox' },
          ],
          workers: ['bot.utama.naufix.space', 'bot.worker1.naufix.space'],
          default_worker: 'bot.utama.naufix.space',
          telegram: { configured: true, label: 'Telegram Storage' },
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/storage/rclone/browser?')) {
        if (url.includes('remote=gdrive1')) {
          return new Response(JSON.stringify({
            items: [
              { name: 'Movie.mp4', path: 'Movie.mp4', is_dir: false, size: 1024 },
              { name: 'Extras', path: 'Extras', is_dir: true, size: 0 },
            ],
          }), { status: 200 });
        }
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      if (url === '/api/v1/storage/transfer/preview' && method === 'POST') {
        const parsed = JSON.parse(String(init?.body || '{}'));
        return new Response(JSON.stringify({
          mode: parsed.mode,
          worker: parsed.worker || 'bot.utama.naufix.space',
          worker_pinned: false,
          routes: [
            {
              destination_id: 'dest-1',
              destination: parsed.destinations[0],
              method: 'provider_side',
              relay_worker: 'bot.utama.naufix.space',
              label: 'Langsung di provider (drive)',
              note: 'Salin langsung antar-konfigurasi drive.',
            },
            ...(parsed.destinations[1] ? [{
              destination_id: 'dest-2',
              destination: parsed.destinations[1],
              method: 'worker_relay',
              relay_worker: 'bot.utama.naufix.space',
              label: 'Relay via bot.utama.naufix.space',
              note: 'Provider berbeda; data mengalir lewat bot.utama.naufix.space.',
            }] : []),
          ],
        }), { status: 200 });
      }
      if (url === '/api/v1/storage/transfer/jobs' && method === 'POST') {
        return new Response(JSON.stringify({
          id: 'xfer-12345678',
          kind: 'storage_transfer',
          status: 'queued',
          worker: 'bot.utama.naufix.space',
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(StorageTransferPanel);

    // Wait for source file to load on Step 1
    const checkbox = await screen.findByLabelText('Pilih sumber Movie.mp4');
    await fireEvent.click(checkbox);

    // Advance to Step 2
    await fireEvent.click(screen.getByRole('button', { name: 'Lanjut' }));

    // Add first destination (gdrive2:/)
    await fireEvent.click(screen.getByRole('button', { name: 'Tambah tujuan ini' }));

    // Switch destination remote to terabox and add second destination
    const dstSelect = screen.getByLabelText('Remote tujuan') as HTMLSelectElement;
    await fireEvent.change(dstSelect, { target: { value: 'terabox' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Tambah tujuan ini' }));

    // Route preview shows both provider-side and relay badges
    await waitFor(() => {
      const previewBox = screen.getByTestId('transfer-route-preview');
      expect(previewBox.textContent).toContain('Langsung di provider');
      expect(previewBox.textContent).toContain('Relay: bot.utama.naufix.space');
    });

    // Submit transfer job
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai Copy' }));

    expect(await screen.findByText(/Job transfer #xfer-123/)).toBeTruthy();
    const submitReq = requests.find((r) => r.url === '/api/v1/storage/transfer/jobs' && r.method === 'POST');
    expect(submitReq).toBeTruthy();
    const payload = JSON.parse(submitReq?.body || '{}');
    expect(payload.mode).toBe('copy');
    expect(payload.destinations).toHaveLength(2);
    expect(payload.items).toHaveLength(1);
  });

  it('requires explicit confirmation before submitting Sync mode', async () => {
    const requests: { url: string; method: string; body?: string }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method, body: typeof init?.body === 'string' ? init.body : undefined });
      if (url === '/api/v1/storage/transfer/endpoints') {
        return new Response(JSON.stringify({
          remotes: [
            { name: 'gdrive1', type: 'drive' },
            { name: 'terabox', type: 'terabox' },
          ],
          workers: ['bot.utama.naufix.space'],
          default_worker: 'bot.utama.naufix.space',
          telegram: { configured: false, label: 'Telegram Storage' },
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/storage/rclone/browser?')) {
        if (url.includes('remote=gdrive1')) {
          return new Response(JSON.stringify({
            items: [{ path: 'col', name: 'col', is_dir: true, size: 0 }],
          }), { status: 200 });
        }
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      if (url === '/api/v1/storage/transfer/preview' && method === 'POST') {
        return new Response(JSON.stringify({
          mode: 'sync',
          worker: 'bot.utama.naufix.space',
          worker_pinned: false,
          routes: [
            {
              destination_id: 'dest-1',
              destination: { kind: 'rclone', remote: 'terabox', path: '', label: 'terabox:/' },
              method: 'worker_relay',
              server_side_across_configs: false,
              relay_worker: 'bot.utama.naufix.space',
              label: 'Relay via bot.utama.naufix.space',
              note: 'Sync via relay.',
            },
          ],
        }), { status: 200 });
      }
      if (url === '/api/v1/storage/transfer/jobs' && method === 'POST') {
        return new Response(JSON.stringify({
          id: 'sync-99999999',
          kind: 'storage_transfer',
          status: 'queued',
          worker: 'bot.utama.naufix.space',
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(StorageTransferPanel);
    await fireEvent.click(await screen.findByLabelText('Pilih sumber col'));
    await fireEvent.click(screen.getByRole('button', { name: 'Lanjut' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Tambah tujuan ini' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Sync' }));

    const submitBtn = screen.getByRole('button', { name: 'Mulai Sync' }) as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true);

    const confirmBox = screen.getByLabelText(/Saya paham Sync dapat menimpa/);
    await fireEvent.click(confirmBox);
    expect(submitBtn.disabled).toBe(false);

    await fireEvent.click(submitBtn);
    expect(await screen.findByText(/Job transfer #sync-999/)).toBeTruthy();
    const submitReq = requests.find((r) => r.url === '/api/v1/storage/transfer/jobs' && r.method === 'POST');
    const payload = JSON.parse(submitReq?.body || '{}');
    expect(payload.mode).toBe('sync');
    expect(payload.sync_confirmed).toBe(true);
  });

  it('renders Google Drive duplicate filenames in Source pane without crashing', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/v1/storage/transfer/endpoints') {
        return new Response(JSON.stringify({
          remotes: [{ name: 'googledrive', type: 'drive' }],
          workers: ['bot.utama.naufix.space'],
          default_worker: 'bot.utama.naufix.space',
          telegram: { configured: false, label: 'Telegram Storage' },
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/storage/rclone/browser?')) {
        return new Response(JSON.stringify({
          items: [
            { name: 'backup', path: 'backup', is_dir: true, size: 0 },
            { name: 'WhatsApp.zip', path: 'WhatsApp.zip', is_dir: false, size: 100 },
            { name: 'WhatsApp.zip', path: 'WhatsApp.zip', is_dir: false, size: 200 },
          ],
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(StorageTransferPanel);
    const matches = await screen.findAllByLabelText('Pilih sumber WhatsApp.zip');
    expect(matches).toHaveLength(2);
    expect(screen.queryByText('Memuat sumber…')).toBeNull();
  });

  it('loads all Rclone pages, supports select-page and select-all-matching across pages, and submits exact selected items', async () => {
    const requests: { url: string; method: string; body?: string }[] = [];
    const allItems = Array.from({ length: 12 }, (_, idx) => {
      const n = String(idx + 1).padStart(2, '0');
      return {
        name: `clip-${n}.mp4`,
        path: `clip-${n}.mp4`,
        is_dir: false,
        size: 1024,
        updated_at: `2026-12-${String((idx % 9) + 1).padStart(2, '0')}T00:00:00Z`,
      };
    });

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method, body: typeof init?.body === 'string' ? init.body : undefined });

      if (url === '/api/v1/storage/transfer/endpoints') {
        return new Response(JSON.stringify({
          remotes: [
            { name: 'gdrive1', type: 'drive' },
            { name: 'gdrive2', type: 'drive' },
          ],
          workers: ['bot.utama.naufix.space'],
          default_worker: 'bot.utama.naufix.space',
          telegram: { configured: true, label: 'Telegram Storage' },
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/storage/rclone/browser?')) {
        const parsed = new URL(url, 'http://localhost');
        if (parsed.searchParams.get('remote') === 'gdrive1') {
          const offset = Number(parsed.searchParams.get('offset') || '0');
          // Return 6 items per server page to verify multi-page fetching
          const slice = allItems.slice(offset, offset + 6);
          return new Response(JSON.stringify({
            items: slice,
            total: allItems.length,
            limit: 6,
            offset,
          }), { status: 200 });
        }
        return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      }
      if (url === '/api/v1/storage/transfer/preview' && method === 'POST') {
        const parsed = JSON.parse(String(init?.body || '{}'));
        return new Response(JSON.stringify({
          mode: parsed.mode,
          worker: parsed.worker || 'bot.utama.naufix.space',
          worker_pinned: false,
          routes: [{
            destination_id: 'dest-1',
            destination: parsed.destinations[0],
            method: 'provider_side',
            relay_worker: 'bot.utama.naufix.space',
            label: 'Langsung di provider',
            note: 'Salin langsung.',
          }],
        }), { status: 200 });
      }
      if (url === '/api/v1/storage/transfer/jobs' && method === 'POST') {
        return new Response(JSON.stringify({
          id: 'xfer-page-all',
          kind: 'storage_transfer',
          status: 'queued',
          worker: 'bot.utama.naufix.space',
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(StorageTransferPanel);

    // Wait for page 1 of 12 items to render
    await screen.findByLabelText('Pilih sumber clip-01.mp4');
    expect(screen.getByTestId('transfer-source-pagination').textContent).toContain('Menampilkan 1–10 dari 12');

    // Select current page (10 items)
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih halaman ini (10)' }));
    const bar = screen.getByTestId('transfer-source-selection-bar');
    expect(bar.textContent).toContain('10 item sumber dipilih');
    expect(bar.textContent).toContain('10 KiB');
    expect(bar.getAttribute('data-partial')).toBe('false');

    // Select all matching results across both pages (12 items)
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih semua hasil (12)' }));
    expect(bar.textContent).toContain('12 item sumber dipilih');
    expect(bar.textContent).toContain('12 KiB');

    // Advance to Step 2, add destination and submit
    await fireEvent.click(screen.getByRole('button', { name: 'Lanjut' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Tambah tujuan ini' }));
    await waitFor(() => {
      const previewReq = requests.find((r) => r.url === '/api/v1/storage/transfer/preview' && r.method === 'POST');
      expect(previewReq).toBeTruthy();
      const previewPayload = JSON.parse(previewReq?.body || '{}');
      expect(previewPayload.items).toHaveLength(12);
    });

    await fireEvent.click(screen.getByRole('button', { name: 'Mulai Copy' }));
    expect(await screen.findByText(/Job transfer #xfer-pag/)).toBeTruthy();
    const submitReq = requests.find((r) => r.url === '/api/v1/storage/transfer/jobs' && r.method === 'POST');
    const submitPayload = JSON.parse(submitReq?.body || '{}');
    expect(submitPayload.items).toHaveLength(12);
    expect(submitPayload.items.map((it: { name: string }) => it.name)).toEqual(
      allItems.map((it) => it.name)
    );
  });

  it('preserves source selection across search, size filter, sort, and page changes', async () => {
    const requests: { url: string; method: string; body?: string }[] = [];
    const items = [
      ...Array.from({ length: 10 }, (_, idx) => ({
        name: `alpha-${String(idx + 1).padStart(2, '0')}.bin`,
        path: `alpha-${String(idx + 1).padStart(2, '0')}.bin`,
        is_dir: false,
        size: 10 * 1024 * 1024, // 10 MiB (small)
        updated_at: '2026-12-01T00:00:00Z',
      })),
      {
        name: 'zeta-large.mkv',
        path: 'zeta-large.mkv',
        is_dir: false,
        size: 2 * 1024 * 1024 * 1024, // 2 GiB (large)
        updated_at: '2026-12-10T00:00:00Z',
      },
    ];

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method, body: typeof init?.body === 'string' ? init.body : undefined });

      if (url === '/api/v1/storage/transfer/endpoints') {
        return new Response(JSON.stringify({
          remotes: [
            { name: 'gdrive1', type: 'drive' },
            { name: 'gdrive2', type: 'drive' },
          ],
          workers: ['bot.utama.naufix.space'],
          default_worker: 'bot.utama.naufix.space',
          telegram: { configured: false, label: 'Telegram Storage' },
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/storage/rclone/browser?')) {
        if (url.includes('remote=gdrive1')) {
          return new Response(JSON.stringify({ items, total: items.length }), { status: 200 });
        }
        return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      }
      if (url === '/api/v1/storage/transfer/jobs' && method === 'POST') {
        return new Response(JSON.stringify({
          id: 'xfer-preserve',
          kind: 'storage_transfer',
          status: 'queued',
          worker: 'bot.utama.naufix.space',
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(StorageTransferPanel);

    // Select item on page 1
    await fireEvent.click(await screen.findByLabelText('Pilih sumber alpha-01.bin'));

    // Go to page 2 and select zeta-large.mkv
    await fireEvent.click(screen.getByRole('button', { name: /Berikutnya/ }));
    await fireEvent.click(await screen.findByLabelText('Pilih sumber zeta-large.mkv'));

    // Filter by search query (hides alpha-01.bin)
    const searchInput = screen.getByLabelText('Cari nama di sumber');
    await fireEvent.input(searchInput, { target: { value: 'zeta' } });
    expect(screen.queryByLabelText('Pilih sumber alpha-01.bin')).toBeNull();
    expect(screen.getByTestId('transfer-source-selection-bar').textContent).toContain('2 item sumber dipilih');

    // Change size filter and sort mode
    await fireEvent.change(screen.getByLabelText('Filter ukuran sumber'), { target: { value: 'large' } });
    await fireEvent.change(screen.getByLabelText('Urutkan sumber'), { target: { value: 'size_desc' } });
    expect(screen.getByTestId('transfer-source-selection-bar').textContent).toContain('2 item sumber dipilih');

    // Advance to Step 2, submit and verify both items are included despite active filter
    await fireEvent.click(screen.getByRole('button', { name: 'Lanjut' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Tambah tujuan ini' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai Copy' }));

    expect(await screen.findByText(/Job transfer #xfer-pre/)).toBeTruthy();
    const submitReq = requests.find((r) => r.url === '/api/v1/storage/transfer/jobs' && r.method === 'POST');
    const payload = JSON.parse(submitReq?.body || '{}');
    expect(payload.items.map((it: { name: string }) => it.name)).toEqual(['alpha-01.bin', 'zeta-large.mkv']);
  });

  it('supports Shift-click range selection and pointer-drag block selection', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/v1/storage/transfer/endpoints') {
        return new Response(JSON.stringify({
          remotes: [{ name: 'gdrive1', type: 'drive' }],
          workers: ['bot.utama.naufix.space'],
          default_worker: 'bot.utama.naufix.space',
          telegram: { configured: false, label: 'Telegram Storage' },
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/storage/rclone/browser?')) {
        return new Response(JSON.stringify({
          items: [
            { name: 'file-1.mp4', path: 'file-1.mp4', is_dir: false, size: 100 },
            { name: 'file-2.mp4', path: 'file-2.mp4', is_dir: false, size: 200 },
            { name: 'file-3.mp4', path: 'file-3.mp4', is_dir: false, size: 300 },
            { name: 'file-4.mp4', path: 'file-4.mp4', is_dir: false, size: 400 },
          ],
          total: 4,
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(StorageTransferPanel);

    const cb1 = await screen.findByLabelText('Pilih sumber file-1.mp4');
    const cb3 = screen.getByLabelText('Pilih sumber file-3.mp4');

    // Shift-click range 1..3
    await fireEvent.click(cb1);
    await fireEvent.click(cb3, { shiftKey: true });
    expect(screen.getByTestId('transfer-source-selection-bar').textContent).toContain('3 item sumber dipilih');
    expect(screen.getByTestId('transfer-source-selection-bar').textContent).toContain('600 B');

    // Clear selection, then pointer-drag rows 2..4
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    expect(screen.queryByTestId('transfer-source-selection-bar')).toBeNull();

    const rows = screen.getAllByTestId('transfer-source-row');
    await fireEvent.pointerDown(rows[1], { button: 0, isPrimary: true, pointerType: 'mouse' });
    await fireEvent.pointerEnter(rows[3]);
    await fireEvent.pointerUp(window);

    expect(screen.getByTestId('transfer-source-selection-bar').textContent).toContain('3 item sumber dipilih');
    expect(screen.getByTestId('transfer-source-selection-bar').textContent).toContain('900 B');
  });

  it('marks incomplete totals for Workspace folders/unknown files and uses Telegram recursive folder sizes across pages while keeping destination single-folder', async () => {
    const requests: { url: string; method: string; body?: string }[] = [];
    const tgItems = Array.from({ length: 11 }, (_, idx) => ({
      id: 100 + idx,
      channel_message_id: 900 + idx,
      display_name: `doc-${String(idx + 1).padStart(2, '0')}.pdf`,
      original_name: `doc-${String(idx + 1).padStart(2, '0')}.pdf`,
      file_size: 1024,
      folder_id: null,
      folder: '',
      keywords: 'arsip',
      updated_at: '2026-12-05T00:00:00Z',
    }));

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method, body: typeof init?.body === 'string' ? init.body : undefined });

      if (url === '/api/v1/storage/transfer/endpoints') {
        return new Response(JSON.stringify({
          remotes: [
            { name: 'gdrive1', type: 'drive' },
            { name: 'gdrive2', type: 'drive' },
          ],
          workers: ['bot.utama.naufix.space'],
          default_worker: 'bot.utama.naufix.space',
          telegram: { configured: true, label: 'Telegram Storage' },
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/storage/rclone/browser?')) {
        if (url.includes('remote=gdrive2')) {
          return new Response(JSON.stringify({
            items: [{ name: 'TargetSub', path: 'TargetSub', is_dir: true, size: 0 }],
            total: 1,
          }), { status: 200 });
        }
        return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      }
      if (url.startsWith('/api/v1/utility/tree?')) {
        return new Response(JSON.stringify({
          path: '/workspace',
          items: [
            { name: 'FolderTanpaUkuran', path: '/workspace/FolderTanpaUkuran', kind: 'directory', files: 3, directories: 0 },
            { name: 'known.mp4', path: '/workspace/known.mp4', kind: 'file', size: 2048 },
            { name: 'unknown.bin', path: '/workspace/unknown.bin', kind: 'file', size: null },
          ],
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/storage/browser?')) {
        const parsed = new URL(url, 'http://localhost');
        const offset = Number(parsed.searchParams.get('offset') || '0');
        const folders = offset === 0
          ? [
              { id: 1, name: 'AlbumLengkap', path: 'AlbumLengkap', size_bytes: 4096, size_complete: true },
              { id: 2, name: 'AlbumParsial', path: 'AlbumParsial', size_bytes: 1024, size_complete: false },
            ]
          : [];
        const slice = tgItems.slice(offset, offset + 6);
        return new Response(JSON.stringify({
          folders,
          items: slice,
          total_folders: 2,
          total_items: tgItems.length,
        }), { status: 200 });
      }
      if (url === '/api/v1/storage/transfer/jobs' && method === 'POST') {
        return new Response(JSON.stringify({
          id: 'xfer-tg-01',
          kind: 'storage_transfer',
          status: 'queued',
          worker: 'bot.utama.naufix.space',
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(StorageTransferPanel);

    // Wait for initial endpoints to hydrate on Step 1
    await waitFor(() => {
      expect(requests.some((r) => r.url === '/api/v1/storage/transfer/endpoints')).toBe(true);
    });

    // Switch Source to Workspace
    await fireEvent.click(screen.getByRole('button', { name: 'Workspace' }));

    await fireEvent.click(await screen.findByLabelText('Pilih sumber known.mp4'));
    await fireEvent.click(screen.getByLabelText('Pilih sumber FolderTanpaUkuran'));
    let bar = screen.getByTestId('transfer-source-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('2 item sumber dipilih');
    expect(bar.textContent).toContain('2.0 KiB+ (parsial)');

    // Select only unknown-size file -> ukuran parsial
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    await fireEvent.click(screen.getByLabelText('Pilih sumber unknown.bin'));
    bar = screen.getByTestId('transfer-source-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('ukuran parsial');

    // Switch Source to Telegram Storage (multi-page: 2 folders + 11 files = 13 items)
    await fireEvent.click(screen.getByRole('button', { name: 'Telegram' }));

    await screen.findByLabelText('Pilih sumber AlbumLengkap');
    expect((screen.getByRole('checkbox', { name: 'Pilih sumber AlbumLengkap' }) as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByTestId('transfer-source-pagination').textContent).toContain('Menampilkan 1–10 dari 13');

    // Telegram folders cannot be selected because the worker cannot prove their full inventory.
    await fireEvent.click(screen.getByLabelText('Pilih sumber doc-01.pdf'));
    bar = screen.getByTestId('transfer-source-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('false');
    expect(bar.textContent).toContain('1 item sumber dipilih');
    expect(bar.textContent).toContain('1.0 KiB');

    // Advance to Step 2 and verify Destination stays single-folder and Move/Sync are disabled for Telegram source
    await fireEvent.click(screen.getByRole('button', { name: 'Lanjut' }));
    await screen.findByRole('button', { name: 'TargetSub' });
    expect(screen.queryByLabelText('Pilih sumber TargetSub')).toBeNull();
    expect(screen.queryByLabelText('Pilih tujuan TargetSub')).toBeNull();
    expect((screen.getByRole('button', { name: 'Move' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Sync' }) as HTMLButtonElement).disabled).toBe(true);

    // Submit and verify the exact Telegram message ID is preserved.
    await fireEvent.click(screen.getByRole('button', { name: 'Tambah tujuan ini' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai Copy' }));
    expect(await screen.findByText(/Job transfer #xfer-tg-/)).toBeTruthy();

    const submitReq = requests.find((r) => r.url === '/api/v1/storage/transfer/jobs' && r.method === 'POST');
    const payload = JSON.parse(submitReq?.body || '{}');
    expect(payload.items).toHaveLength(1);
    expect(payload.items.map((it: { name: string }) => it.name)).toEqual([
      'doc-01.pdf',
    ]);
    expect(payload.items[0].item_id).toBe(100);
    expect(payload.items[0].message_id).toBe(900);
    expect(payload.items[0].size_known).toBe(true);
  });

  it('preserves source selections when navigating back and forth between Step 1 and Step 2', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/v1/storage/transfer/endpoints') {
        return new Response(JSON.stringify({
          remotes: [
            { name: 'gdrive1', type: 'drive' },
            { name: 'gdrive2', type: 'drive' },
          ],
          workers: ['bot.utama.naufix.space'],
          default_worker: 'bot.utama.naufix.space',
          telegram: { configured: false, label: 'Telegram Storage' },
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/storage/rclone/browser?')) {
        if (url.includes('remote=gdrive1')) {
          return new Response(JSON.stringify({
            items: [
              { name: 'a.mp4', path: 'a.mp4', is_dir: false, size: 1024 },
              { name: 'b.mp4', path: 'b.mp4', is_dir: false, size: 2048 },
            ],
            total: 2,
          }), { status: 200 });
        }
        return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(StorageTransferPanel);

    const stepBar = screen.getByTestId('transfer-wizard-steps');
    expect(stepBar.textContent).toContain('1. Pilih Sumber');
    expect(stepBar.textContent).toContain('2. Tujuan & Mode Transfer');

    const nextBtn = screen.getByRole('button', { name: 'Lanjut' }) as HTMLButtonElement;
    const step2Pill = screen.getByRole('button', { name: /2\. Tujuan & Mode Transfer/ }) as HTMLButtonElement;
    expect(nextBtn.disabled).toBe(true);
    expect(step2Pill.disabled).toBe(true);

    await fireEvent.click(await screen.findByLabelText('Pilih sumber a.mp4'));
    await fireEvent.click(screen.getByLabelText('Pilih sumber b.mp4'));
    expect(nextBtn.disabled).toBe(false);
    expect(step2Pill.disabled).toBe(false);

    // Go to Step 2 via Lanjut
    await fireEvent.click(nextBtn);
    expect(screen.getByTestId('transfer-step2-summary').textContent).toContain('2 item sumber');
    expect(screen.getByRole('heading', { name: 'Pilih Tujuan' })).toBeTruthy();

    // Go back to Step 1 via Kembali -> selections are preserved
    await fireEvent.click(screen.getByRole('button', { name: 'Kembali' }));
    expect(screen.getByTestId('transfer-source-selection-bar').textContent).toContain('2 item sumber dipilih');
    expect((screen.getByLabelText('Pilih sumber a.mp4') as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText('Pilih sumber b.mp4') as HTMLInputElement).checked).toBe(true);

    // Jump directly to Step 2 via step indicator -> selections still intact
    await fireEvent.click(screen.getByRole('button', { name: /2\. Tujuan & Mode Transfer/ }));
    expect(screen.getByTestId('transfer-step2-summary').textContent).toContain('2 item sumber');
    expect(screen.getByTestId('transfer-step2-summary').textContent).toContain('gdrive1:/');
  });
});
