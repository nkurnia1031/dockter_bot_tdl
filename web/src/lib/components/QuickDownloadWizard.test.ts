import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const mockGoto = vi.hoisted(() => vi.fn());
const mockApi = vi.hoisted(() => vi.fn());
const mockPost = vi.hoisted(() => vi.fn());

vi.mock('$app/navigation', () => ({ goto: mockGoto }));
vi.mock('$lib/api', () => ({ api: mockApi, post: mockPost }));
vi.mock('./WorkspaceExplorer.svelte', () => ({ default: () => null }));

import QuickDownloadWizard from './QuickDownloadWizard.svelte';
import { detectQuickDownloadProvider, quickDownload } from '$lib/quick-download.svelte';

describe('QuickDownloadWizard (#209, #210, #211, #212)', () => {
  beforeEach(() => {
    mockGoto.mockReset().mockResolvedValue(undefined);
    mockApi.mockReset();
    mockPost.mockReset();
    quickDownload.close();
  });

  afterEach(() => {
    cleanup();
    quickDownload.close();
  });

  it('detects supported providers including GetLink intermediate subdomains', () => {
    expect(detectQuickDownloadProvider('https://droplink.co/abc')).toBe('getlink');
    expect(detectQuickDownloadProvider('https://sub.droplink.co/abc')).toBe('getlink');
    expect(detectQuickDownloadProvider('https://vuotlink.im/xyz')).toBe('getlink');
    expect(detectQuickDownloadProvider('https://ez4short.com/123')).toBe('getlink');
    expect(detectQuickDownloadProvider('https://bunkr.cr/a/demo')).toBe('bunkr');
    expect(detectQuickDownloadProvider('https://mypikpak.com/s/demo')).toBe('pikpak');
    expect(detectQuickDownloadProvider('https://1024terabox.com/s/1demo')).toBe('terabox');
    expect(detectQuickDownloadProvider('https://xapd.online/d/m630njbaaoif')).toBe('vidoy');
    expect(detectQuickDownloadProvider('https://tribunvideo.com/e/syw9founo976')).toBe('vidoy');
    expect(detectQuickDownloadProvider('https://cdn.slicedrive.my.id/#/J1027Hi.mp4')).toBe('slicedrive');
    expect(detectQuickDownloadProvider('https://cdn.example.com/file.zip')).toBe('direct');
    expect(detectQuickDownloadProvider('not-a-url')).toBeNull();
  });

  it('hands off recognized GetLink intermediate links to /decrypt/?url=... without enqueuing Aria2 (#209)', async () => {
    mockApi.mockResolvedValue({ items: [{ name: 'bot.utama.naufix.space', enabled: true }] });
    render(QuickDownloadWizard);
    quickDownload.open();

    const input = await screen.findByLabelText('URL sumber unduhan cepat');
    await fireEvent.input(input, { target: { value: 'https://droplink.co/YjNyfbDs' } });
    await fireEvent.click(await screen.findByRole('button', { name: /Buka di GetLink/ }));

    expect(mockGoto).toHaveBeenCalledWith('/decrypt/?url=https%3A%2F%2Fdroplink.co%2FYjNyfbDs');
    expect(mockApi).not.toHaveBeenCalledWith(expect.stringContaining('/aria2/links/enqueue'), expect.anything());
  });

  it('runs Direct URL preview on worker utama, allows unknown size, and enqueues to chosen worker (#209)', async () => {
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') {
        return { items: [{ name: 'bot.utama.naufix.space', enabled: true }, { name: 'bot.worker1.naufix.space', enabled: true }] };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/preview') {
        return {
          items: [
            { source_index: 0, kind: 'direct', title: 'archive.bin', files: [{ item_id: 'f1', file_name: 'archive.bin', size_bytes: null }] },
          ],
        };
      }
      if (path === '/workers/bot.worker1.naufix.space/aria2/links/enqueue') {
        return { items: [{ status: 'queued', file_name: 'archive.bin' }] };
      }
      return { items: [] };
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ onQueued });

    await fireEvent.input(await screen.findByLabelText('URL sumber unduhan cepat'), {
      target: { value: 'https://files.example.org/archive.bin' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Periksa & Pilih/ }));

    expect(await screen.findByText('archive.bin')).toBeTruthy();
    expect(screen.getAllByText(/Ukuran tidak tersedia/).length).toBeGreaterThanOrEqual(1);
    // Single-file direct URL stays simple without multi-select controls
    expect(screen.queryByRole('button', { name: /Pilih halaman ini/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Pilih semua hasil/ })).toBeNull();
    expect(screen.queryByLabelText('Cari file pratinjau')).toBeNull();
    expect(screen.queryByRole('checkbox', { name: /Pilih file archive\.bin/ })).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    const workerSelect = await screen.findByLabelText('Worker tujuan unduhan');
    await fireEvent.change(workerSelect, { target: { value: 'bot.worker1.naufix.space' } });
    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));

    await waitFor(() => expect(onQueued).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'direct',
      worker: 'bot.worker1.naufix.space',
      count: 1,
    })));
  });

  it('resolves tribunvideo/twgd embed on preview, skips straight to destination, and forwards direct_url + headers to target worker', async () => {
    let enqueuePayload: Record<string, unknown> | null = null;
    mockApi.mockImplementation(async (path: string, init?: { body?: string }) => {
      if (path === '/workers') {
        return {
          items: [
            { name: 'bot.utama.naufix.space', enabled: true },
            { name: 'bot.worker2.naufix.space', enabled: true },
          ],
        };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/preview') {
        return {
          items: [
            {
              source_index: 0,
              kind: 'resolved_direct',
              title: 'clip-demo.mp4',
              files: [
                {
                  item_id: 'syw9founo976',
                  source_url: 'https://tribunvideo.com/e/syw9founo976',
                  file_name: 'clip-demo.mp4',
                  size_bytes: 30642683,
                  direct_url: 'https://mp4-01.overfetch.video/s/sig/1798493556/i/file123',
                  headers: { Referer: 'https://twgd.online/' },
                },
              ],
            },
          ],
        };
      }
      if (path === '/workers/bot.worker2.naufix.space/aria2/links/enqueue') {
        enqueuePayload = init?.body ? JSON.parse(init.body) : null;
        return { items: [{ status: 'queued', file_name: 'clip-demo.mp4' }] };
      }
      return { items: [] };
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ onQueued });

    await fireEvent.input(await screen.findByLabelText('URL sumber unduhan cepat'), {
      target: { value: 'https://tribunvideo.com/e/syw9founo976' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Periksa & Pilih/ }));

    // Skips directly to destination step after resolve succeeds
    const workerSelect = await screen.findByLabelText('Worker tujuan unduhan');
    expect(screen.getByText('clip-demo.mp4')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Lanjut/ })).toBeNull();

    await fireEvent.change(workerSelect, { target: { value: 'bot.worker2.naufix.space' } });
    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));

    await waitFor(() => expect(onQueued).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'vidoy',
      worker: 'bot.worker2.naufix.space',
      count: 1,
    })));
    expect(enqueuePayload).toEqual({
      sources: ['https://tribunvideo.com/e/syw9founo976'],
      selections: { '0': ['syw9founo976'] },
      directory: '/workspace',
      route: 'non',
      resolved_items: {
        '0': {
          direct_url: 'https://mp4-01.overfetch.video/s/sig/1798493556/i/file123',
          file_name: 'clip-demo.mp4',
          item_id: 'syw9founo976',
          headers: { Referer: 'https://twgd.online/' },
        },
      },
    });
  });

  it('forwards explicit manual resolver hint (vidoy) for unknown mirror domains in preview and enqueue', async () => {
    let previewPayload: Record<string, unknown> | null = null;
    let enqueuePayload: Record<string, unknown> | null = null;
    mockApi.mockImplementation(async (path: string, init?: { body?: string }) => {
      if (path === '/workers') {
        return { items: [{ name: 'bot.utama.naufix.space', enabled: true }] };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/preview') {
        previewPayload = init?.body ? JSON.parse(init.body) : null;
        return {
          items: [
            {
              source_index: 0,
              kind: 'resolved_direct',
              title: 'mirror.mp4',
              files: [
                {
                  item_id: 'm630njbaaoif',
                  source_url: 'https://unknown-mirror.xyz/d/m630njbaaoif',
                  file_name: 'mirror.mp4',
                  size_bytes: 2048000,
                  direct_url: 'https://mp4-09.overfetch.video/s/sig/1/i/m',
                  headers: { Referer: 'https://unknown-mirror.xyz/' },
                },
              ],
            },
          ],
        };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/enqueue') {
        enqueuePayload = init?.body ? JSON.parse(init.body) : null;
        return { items: [{ status: 'queued', file_name: 'mirror.mp4' }] };
      }
      return { items: [] };
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ onQueued });

    await fireEvent.input(await screen.findByLabelText('URL sumber unduhan cepat'), {
      target: { value: 'https://unknown-mirror.xyz/d/m630njbaaoif' },
    });
    await fireEvent.change(screen.getByLabelText('Pilih provider manual'), {
      target: { value: 'vidoy' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Periksa & Pilih/ }));

    await screen.findByLabelText('Worker tujuan unduhan');
    expect(previewPayload).toEqual({
      sources: ['https://unknown-mirror.xyz/d/m630njbaaoif'],
      resolver: 'vidoy',
    });

    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));
    await waitFor(() => expect(onQueued).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'vidoy',
      count: 1,
    })));
    expect(enqueuePayload).toEqual(expect.objectContaining({
      sources: ['https://unknown-mirror.xyz/d/m630njbaaoif'],
      resolver: 'vidoy',
    }));
  });

  it('supports Bunkr Shift-click, partial size indicator, Back preserving selection, and Aria2 enqueue (#210, #220)', async () => {
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') {
        return { items: [{ name: 'bot.utama.naufix.space', enabled: true }, { name: 'bot.worker2.naufix.space', enabled: true }] };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/preview') {
        return {
          items: [
            {
              source_index: 0,
              kind: 'album',
              title: 'Album Demo',
              files: [
                { item_id: 'b1', file_name: 'part1.mp4', size_bytes: 1024 },
                { item_id: 'b2', file_name: 'part2.mp4', size_bytes: null },
                { item_id: 'b3', file_name: 'part3.mp4', size_bytes: 2048 },
              ],
            },
          ],
        };
      }
      if (path === '/workers/bot.worker2.naufix.space/aria2/links/enqueue') {
        return { items: [{ status: 'queued' }, { status: 'queued' }] };
      }
      return { items: [] };
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ url: 'https://bunkr.cr/a/demo', autoInspect: true, onQueued });

    expect(await screen.findByText('part1.mp4')).toBeTruthy();
    // Clear pre-selected all, then Shift-click part1 -> part2 (part2 has unknown size -> partial)
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    await fireEvent.click(screen.getByLabelText('Pilih file part1.mp4'));
    await fireEvent.click(screen.getByLabelText('Pilih file part2.mp4'), { shiftKey: true });

    const bar = screen.getByTestId('quick-aria-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('2 file dipilih');
    expect(bar.textContent).toContain('1.0 KiB+ (parsial)');

    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    expect(screen.getByText(/1\.0 KiB\+ \(parsial\)/)).toBeTruthy();

    // Back preserves selection
    await fireEvent.click(await screen.findByRole('button', { name: /Kembali/ }));
    expect(screen.getByTestId('quick-aria-selection-bar').textContent).toContain('2 file dipilih');

    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    await fireEvent.change(await screen.findByLabelText('Worker tujuan unduhan'), { target: { value: 'bot.worker2.naufix.space' } });
    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));

    await waitFor(() => expect(onQueued).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'bunkr',
      worker: 'bot.worker2.naufix.space',
      count: 2,
    })));
  });

  it('supports Bunkr pagination, search preservation, select-current-page, and pointer-drag (#220)', async () => {
    const files = Array.from({ length: 12 }, (_, idx) => ({
      item_id: `b-${idx + 1}`,
      file_name: `clip-${String(idx + 1).padStart(2, '0')}.mp4`,
      size_bytes: 1024 * 1024,
    }));
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') {
        return { items: [{ name: 'bot.utama.naufix.space', enabled: true }] };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/preview') {
        return { items: [{ source_index: 0, kind: 'album', title: 'Big Album', files }] };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/enqueue') {
        return { items: [{ status: 'queued' }] };
      }
      return { items: [] };
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ url: 'https://bunkr.cr/a/big', autoInspect: true, onQueued });

    expect(await screen.findByText('clip-01.mp4')).toBeTruthy();
    expect(screen.getByText('Menampilkan 1–10 dari 12')).toBeTruthy();
    expect(screen.queryByText('clip-11.mp4')).toBeNull();

    // Clear initial selection, then pointer-drag clip-01 -> clip-02
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    const rows = screen.getAllByTestId('quick-aria-row');
    await fireEvent.pointerDown(rows[0], { button: 0, isPrimary: true, pointerType: 'mouse' });
    await fireEvent.pointerEnter(rows[1]);
    await fireEvent.pointerUp(window);
    expect(screen.getByTestId('quick-aria-selection-bar').textContent).toContain('2 file dipilih');

    // Filter to clip-12 -> preserves prior 2 selections, select matching adds clip-12
    await fireEvent.input(screen.getByLabelText('Cari file pratinjau'), { target: { value: 'clip-12' } });
    expect(screen.getByText('clip-12.mp4')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih semua hasil (1)' }));
    expect(screen.getByTestId('quick-aria-selection-bar').textContent).toContain('3 file dipilih');
  });

  it('runs PikPak 2-step wizard with search, required account, and Back preserving selection (#211)', async () => {
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') return { items: [{ name: 'bot.utama.naufix.space', enabled: true }] };
      if (path === '/pikpak/accounts') return { items: [{ id: 'acc-1', email: 'user@example.com' }] };
      return { items: [] };
    });
    mockPost.mockImplementation(async (path: string) => {
      if (path === '/pikpak/shares/inspect') {
        return {
          provider: 'pikpak',
          share_id: 'sp-1',
          title: 'Share PikPak',
          pass_code_token: 'tok-1',
          items: [
            { id: 'p1', kind: 'drive#file', name: 'alpha.mp4', size: 1000 },
            { id: 'p2', kind: 'drive#file', name: 'beta.mp4', size: 2000 },
          ],
        };
      }
      if (path === '/pikpak/accounts/acc-1/shares/import') {
        return { job_id: 'pp-job-1', worker: 'bot.utama.naufix.space', directory: '/workspace', count: 1 };
      }
      return {};
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ url: 'https://mypikpak.com/s/sp-1', autoInspect: true, onQueued });

    expect(await screen.findByText('alpha.mp4')).toBeTruthy();
    await fireEvent.input(screen.getByLabelText('Cari file share'), { target: { value: 'beta' } });
    expect(screen.queryByText('alpha.mp4')).toBeNull();
    await fireEvent.click(screen.getByLabelText('Pilih item beta.mp4'));
    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));

    expect(await screen.findByLabelText('Akun PikPak tujuan')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));

    await waitFor(() => expect(onQueued).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'pikpak',
      job_id: 'pp-job-1',
      count: 1,
    })));
  });

  it('runs TeraBox 2-step wizard with shared pagination, search, block select, and partial size indicator (#212, #220)', async () => {
    const shareItems = [
      { id: 'tb-dir', kind: 'drive#folder', name: 'Bonus', path: '/Bonus', size: 0 },
      ...Array.from({ length: 11 }, (_, idx) => ({
        id: `tb-${idx + 1}`,
        kind: 'drive#file',
        name: `movie-${String(idx + 1).padStart(2, '0')}.rar`,
        path: `/movie-${String(idx + 1).padStart(2, '0')}.rar`,
        size: 1024 * 1024,
      })),
    ];
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') return { items: [{ name: 'bot.utama.naufix.space', enabled: true }] };
      return { items: [] };
    });
    mockPost.mockImplementation(async (path: string) => {
      if (path === '/pikpak/shares/inspect') {
        return {
          provider: 'terabox',
          share_id: '1tbshare',
          title: 'Share TeraBox',
          items: shareItems,
        };
      }
      if (path === '/pikpak/shares/terabox/downloads') {
        return { job_id: 'tb-job-1', worker: 'bot.utama.naufix.space', directory: '/workspace', count: 3 };
      }
      return {};
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ url: 'https://1024terabox.com/s/1tbshare', provider: 'terabox', autoInspect: true, onQueued });

    expect(await screen.findByText('Bonus')).toBeTruthy();
    expect(screen.getByText('Menampilkan 1–10 dari 12')).toBeTruthy();
    expect(screen.getByLabelText('Cari file share')).toBeTruthy();

    // Pointer-drag rows 0..1 (Bonus folder with size 0 + movie-01.rar) -> 2 items, partial
    const rows = screen.getAllByTestId('quick-share-row');
    await fireEvent.pointerDown(rows[0], { button: 0, isPrimary: true, pointerType: 'mouse' });
    await fireEvent.pointerEnter(rows[1]);
    await fireEvent.pointerUp(window);

    let bar = screen.getByTestId('quick-share-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('2 item dipilih');
    expect(bar.textContent).toContain('1.0 MiB+ (parsial)');

    // Go to page 2 and select movie-11.rar -> preserves previous 2 selections
    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));
    await fireEvent.click(await screen.findByLabelText('Pilih item movie-11.rar'));
    expect(screen.getByTestId('quick-share-selection-bar').textContent).toContain('3 item dipilih');

    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    await fireEvent.click(await screen.findByRole('button', { name: /Mulai Unduh/ }));

    await waitFor(() => expect(onQueued).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'terabox',
      job_id: 'tb-job-1',
      count: 3,
    })));
  });
});
