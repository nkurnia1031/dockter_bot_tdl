import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const mockGoto = vi.hoisted(() => vi.fn());
const mockApi = vi.hoisted(() => vi.fn());
const mockPost = vi.hoisted(() => vi.fn());
const mockPut = vi.hoisted(() => vi.fn());
const mockRemove = vi.hoisted(() => vi.fn());

vi.mock('$app/navigation', () => ({ goto: mockGoto }));
vi.mock('$lib/api', () => ({ api: mockApi, post: mockPost, put: mockPut, remove: mockRemove }));
vi.mock('./WorkspaceExplorer.svelte', () => ({ default: () => null }));

import QuickDownloadWizard from './QuickDownloadWizard.svelte';
import { detectQuickDownloadProvider, quickDownload } from '$lib/quick-download.svelte';

describe('QuickDownloadWizard (#209, #210, #211, #212)', () => {
  beforeEach(() => {
    mockGoto.mockReset().mockResolvedValue(undefined);
    mockApi.mockReset();
    mockPost.mockReset();
    mockPut.mockReset();
    mockRemove.mockReset();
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
    expect(detectQuickDownloadProvider('https://xapd.online/f/xkctaehoy5o?p=1')).toBe('vidoy');
    expect(detectQuickDownloadProvider('https://tribunvideo.com/e/syw9founo976')).toBe('vidoy');
    expect(detectQuickDownloadProvider('https://cdn.slicedrive.my.id/#/J1027Hi.mp4')).toBe('slicedrive');
    expect(detectQuickDownloadProvider('https://uc-share.com/s/0c37e741dd974')).toBe('ucdrive');
    expect(detectQuickDownloadProvider('https://drive.ucweb.com/s/0c37e741dd974')).toBe('ucdrive');
    expect(detectQuickDownloadProvider('https://drive.uc.cn/s/0c37e741dd974')).toBe('ucdrive');
    expect(detectQuickDownloadProvider('https://fast.uc.cn/s/0c37e741dd974')).toBe('ucdrive');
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

  it('handles mixed multi-link batch: queues GetLink in background, keeps 1-file items, marks folders separately, and submits across providers', async () => {
    let getlinkPayload: Record<string, unknown> | null = null;
    let ariaEnqueuePayload: Record<string, unknown> | null = null;
    let teraboxSubmitPayload: Record<string, unknown> | null = null;

    mockApi.mockImplementation(async (path: string, init?: { body?: string }) => {
      if (path === '/workers') {
        return {
          items: [
            { name: 'bot.utama.naufix.space', enabled: true },
            { name: 'bot.worker2.naufix.space', enabled: true },
          ],
        };
      }
      if (path === '/decrypt/getlink/jobs') {
        getlinkPayload = init?.body ? JSON.parse(init.body) : null;
        return { items: [{ id: 'gl-1' }] };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/preview') {
        return {
          items: [
            {
              source_index: 0,
              kind: 'resolved_direct',
              title: 'vidoy-clip.mp4',
              files: [
                {
                  item_id: 'm630njbaaoif',
                  file_name: 'vidoy-clip.mp4',
                  size_bytes: 3500000,
                  direct_url: 'https://mp4-06.overfetch.video/s/sig/1/i/v1',
                  headers: { Referer: 'https://xapd.online/' },
                },
              ],
            },
            {
              source_index: 1,
              kind: 'album',
              title: 'Bunkr Album',
              files: [
                { item_id: 'a1', file_name: 'a1.mp4', size_bytes: 1000 },
                { item_id: 'a2', file_name: 'a2.mp4', size_bytes: 2000 },
              ],
            },
            {
              source_index: 2,
              kind: 'error',
              title: '',
              files: [],
              error: 'HTTP 404',
            },
          ],
        };
      }
      if (path === '/workers/bot.worker2.naufix.space/aria2/links/enqueue') {
        ariaEnqueuePayload = init?.body ? JSON.parse(init.body) : null;
        return { items: [{ status: 'queued', file_name: 'vidoy-clip.mp4' }] };
      }
      return { items: [] };
    });

    mockPost.mockImplementation(async (path: string, body?: Record<string, unknown>) => {
      if (path === '/pikpak/shares/inspect') {
        if (body?.url === 'https://1024terabox.com/s/1single') {
          return {
            provider: 'terabox',
            share_id: '1single',
            title: 'Single File',
            items: [{ id: 'tb-f1', kind: 'drive#file', name: 'tb-single.mp4', size: 2048000, path: '/tb-single.mp4' }],
          };
        }
        return {
          provider: 'terabox',
          share_id: '1folder',
          title: 'Folder Share',
          items: [{ id: 'tb-d1', kind: 'drive#folder', name: 'Season 1', size: 0, path: '/Season 1' }],
        };
      }
      if (path === '/pikpak/shares/terabox/downloads') {
        teraboxSubmitPayload = body || null;
        return { job_id: 'tb-batch-1', count: 1 };
      }
      return {};
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ onQueued });

    const multiInput = [
      'https://xapd.online/d/m630njbaaoif',
      'https://bunkr.cr/a/album99',
      'https://xapd.online/d/dead404',
      'https://1024terabox.com/s/1single',
      'https://1024terabox.com/s/1folder',
      'https://droplink.co/bg123',
    ].join('\n');

    await fireEvent.input(await screen.findByLabelText('URL sumber unduhan cepat'), {
      target: { value: multiInput },
    });

    const summary = await screen.findByTestId('batch-provider-summary');
    expect(summary.textContent).toContain('2 Vidoy');
    expect(summary.textContent).toContain('2 TeraBox');
    expect(summary.textContent).toContain('1 Bunkr');
    expect(summary.textContent).toContain('1 GetLink');

    await fireEvent.click(screen.getByRole('button', { name: /Periksa & Pilih \(6 URL\)/ }));

    // GetLink queued in background
    expect(await screen.findByTestId('batch-getlink-queued-banner')).toBeTruthy();
    expect(getlinkPayload).toEqual({ urls: ['https://droplink.co/bg123'] });

    // Only 1-file items appear in batch download rows (auto-selected)
    const batchRows = screen.getAllByTestId('quick-batch-row');
    expect(batchRows).toHaveLength(2);
    expect(screen.getByText('vidoy-clip.mp4')).toBeTruthy();
    expect(screen.getByText('tb-single.mp4')).toBeTruthy();

    // Folders & multi-file albums are returned separately with Folder marker
    const folderPanel = screen.getByTestId('batch-folder-panel');
    expect(folderPanel.textContent).toContain('https://bunkr.cr/a/album99');
    expect(folderPanel.textContent).toContain('https://1024terabox.com/s/1folder');
    expect(folderPanel.textContent).toContain('Folder · Bunkr');
    expect(folderPanel.textContent).toContain('Folder · TeraBox');

    // Failed URL shown clearly without blocking valid items
    const failedPanel = screen.getByTestId('batch-failed-panel');
    expect(failedPanel.textContent).toContain('https://xapd.online/d/dead404');
    expect(failedPanel.textContent).toContain('HTTP 404');

    // Continue to destination and submit mixed batch
    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    const workerSelect = await screen.findByLabelText('Worker tujuan unduhan');
    await fireEvent.change(workerSelect, { target: { value: 'bot.worker2.naufix.space' } });
    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));

    await waitFor(() => expect(onQueued).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'batch',
      worker: 'bot.worker2.naufix.space',
      count: 2,
    })));
    expect(ariaEnqueuePayload).toEqual(expect.objectContaining({
      sources: ['https://xapd.online/d/m630njbaaoif'],
      directory: '/workspace',
    }));
    expect(teraboxSubmitPayload).toEqual(expect.objectContaining({
      share_id: '1single',
      worker: 'bot.worker2.naufix.space',
      directory: '/workspace',
      include_share_root: false,
    }));
  });

  it('classifies TERABOX_SHARE_PASSCODE_REQUIRED as skipped folder, opens passcode flow via Buka terpisah, and makes partial batch retry idempotent', async () => {
    let teraboxFailOnce = true;
    const ariaEnqueueCalls: unknown[] = [];
    const teraboxCalls: unknown[] = [];

    mockApi.mockImplementation(async (path: string, init?: { body?: string }) => {
      if (path === '/workers') {
        return { items: [{ name: 'bot.utama.naufix.space', enabled: true }] };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/preview') {
        return {
          items: [
            {
              source_index: 0,
              kind: 'resolved_direct',
              title: 'clip-a.mp4',
              files: [
                {
                  item_id: 'a1',
                  file_name: 'clip-a.mp4',
                  size_bytes: 1000,
                  direct_url: 'https://cdn.example/a.mp4',
                  headers: { Referer: 'https://xapd.online/' },
                },
              ],
            },
          ],
        };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/enqueue') {
        ariaEnqueueCalls.push(init?.body ? JSON.parse(init.body) : null);
        return { items: [{ source_index: 0, status: 'queued', file_name: 'clip-a.mp4' }] };
      }
      return { items: [] };
    });

    mockPost.mockImplementation(async (path: string, body?: Record<string, unknown>) => {
      if (path === '/pikpak/shares/inspect') {
        if (body?.url === 'https://1024terabox.com/s/1locked') {
          const err = Object.assign(new Error('Passcode diperlukan.'), {
            code: 'TERABOX_SHARE_PASSCODE_REQUIRED',
          });
          throw err;
        }
        return {
          provider: 'terabox',
          share_id: '1ok',
          title: 'OK',
          items: [{ id: 'f1', kind: 'drive#file', name: 'tb-ok.mp4', size: 2048 }],
        };
      }
      if (path === '/pikpak/shares/terabox/downloads') {
        teraboxCalls.push(body);
        if (teraboxFailOnce) {
          teraboxFailOnce = false;
          throw new Error('Upstream sementara penuh');
        }
        return { job_id: 'tb-retry-ok', count: 1 };
      }
      return {};
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ onQueued });

    await fireEvent.input(await screen.findByLabelText('URL sumber unduhan cepat'), {
      target: {
        value: [
          'https://xapd.online/d/a1',
          'https://1024terabox.com/s/1ok',
          'https://1024terabox.com/s/1locked',
        ].join('\n'),
      },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Periksa & Pilih \(3 URL\)/ }));

    // Passcode-protected TeraBox share goes to Folder / Dilewati panel (not failed)
    const folderPanel = await screen.findByTestId('batch-folder-panel');
    expect(folderPanel.textContent).toContain('https://1024terabox.com/s/1locked');
    expect(folderPanel.textContent).toContain('Butuh passcode');

    // Submit batch: Aria2 succeeds, TeraBox fails on first try
    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    await fireEvent.click(await screen.findByRole('button', { name: /Mulai Unduh/ }));

    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(ariaEnqueueCalls).toHaveLength(1);
    expect(teraboxCalls).toHaveLength(1);

    // Retry Mulai Unduh -> must NOT re-enqueue Aria2 item, only retries failed TeraBox item
    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));
    await waitFor(() => expect(onQueued).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'batch',
      count: 1,
    })));
    expect(ariaEnqueueCalls).toHaveLength(1);
    expect(teraboxCalls).toHaveLength(2);
  });

  it('deduplicates single URL with extra invalid/duplicate lines before GetLink handoff', async () => {
    mockApi.mockResolvedValue({ items: [{ name: 'bot.utama.naufix.space', enabled: true }] });
    render(QuickDownloadWizard);
    quickDownload.open();

    await fireEvent.input(await screen.findByLabelText('URL sumber unduhan cepat'), {
      target: {
        value: ['catatan bukan url', 'https://droplink.co/clean1', 'https://droplink.co/clean1'].join('\n'),
      },
    });
    await fireEvent.click(await screen.findByRole('button', { name: /Buka di GetLink/ }));
    expect(mockGoto).toHaveBeenCalledWith('/decrypt/?url=https%3A%2F%2Fdroplink.co%2Fclean1');
  });

  it('exposes UC Drive (Resolver) dropdown option, skips to destination for 1-file UC Drive, and shows file selector for multi-file UC Drive album', async () => {
    let previewPayload: Record<string, unknown> | null = null;
    let enqueuePayload: Record<string, unknown> | null = null;
    mockApi.mockImplementation(async (path: string, init?: { body?: string }) => {
      if (path === '/workers') {
        return { items: [{ name: 'bot.utama.naufix.space', enabled: true }] };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/preview') {
        previewPayload = init?.body ? JSON.parse(init.body) : null;
        const src = String((previewPayload?.sources as string[] | undefined)?.[0] || '');
        if (src.includes('multi')) {
          return {
            items: [
              {
                source_index: 0,
                kind: 'album',
                title: 'UC Folder',
                files: [
                  { item_id: 'u1', file_name: 'ep1.mp4', size_bytes: 1024 },
                  { item_id: 'u2', file_name: 'ep2.mp4', size_bytes: 2048 },
                ],
              },
            ],
          };
        }
        return {
          items: [
            {
              source_index: 0,
              kind: 'resolved_direct',
              title: 'uc-clip.mp4',
              files: [
                {
                  item_id: '0c37e741dd974',
                  source_url: src,
                  file_name: 'uc-clip.mp4',
                  size_bytes: 4096000,
                  direct_url: 'https://dl.ucweb.com/s/uc-clip.mp4',
                  headers: { Referer: 'https://drive.ucweb.com/' },
                },
              ],
            },
          ],
        };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/enqueue') {
        enqueuePayload = init?.body ? JSON.parse(init.body) : null;
        return { items: [{ status: 'queued', file_name: 'uc-clip.mp4' }] };
      }
      return { items: [] };
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ onQueued });

    // Dropdown includes UC Drive (Resolver) option
    const providerSelect = (await screen.findByLabelText('Pilih provider manual')) as HTMLSelectElement;
    const ucOption = Array.from(providerSelect.options).find((o) => o.value === 'ucdrive');
    expect(ucOption?.textContent).toBe('UC Drive (Resolver)');

    // 1. Single-file UC Drive with manual resolver hint skips straight to Step 2 Destination
    await fireEvent.input(screen.getByLabelText('URL sumber unduhan cepat'), {
      target: { value: 'https://uc-share.com/s/0c37e741dd974' },
    });
    await fireEvent.change(providerSelect, { target: { value: 'ucdrive' } });
    await fireEvent.click(screen.getByRole('button', { name: /Periksa & Pilih/ }));

    await screen.findByLabelText('Worker tujuan unduhan');
    expect(screen.getByText('uc-clip.mp4')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Lanjut/ })).toBeNull();
    expect(previewPayload).toEqual({
      sources: ['https://uc-share.com/s/0c37e741dd974'],
      resolver: 'ucdrive',
    });

    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));
    await waitFor(() =>
      expect(onQueued).toHaveBeenCalledWith(
        expect.objectContaining({ provider: 'ucdrive', count: 1 })
      )
    );
    expect(enqueuePayload).toEqual(
      expect.objectContaining({
        sources: ['https://uc-share.com/s/0c37e741dd974'],
        resolver: 'ucdrive',
        resolved_items: {
          '0': {
            direct_url: 'https://dl.ucweb.com/s/uc-clip.mp4',
            file_name: 'uc-clip.mp4',
            item_id: '0c37e741dd974',
            headers: { Referer: 'https://drive.ucweb.com/' },
          },
        },
      })
    );

    // 2. Multi-file UC Drive (kind: 'album') stays on Step 1 file selector
    quickDownload.open({ url: 'https://drive.ucweb.com/s/multi99', autoInspect: true });
    expect(await screen.findByText('ep1.mp4')).toBeTruthy();
    expect(screen.getByText('ep2.mp4')).toBeTruthy();
    expect(screen.getByRole('button', { name: /Lanjut/ })).toBeTruthy();
  });

  it('shows multi-file selector for single-URL Vidoy folder (/f/<id>) and enqueues selected item_ids', async () => {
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
              kind: 'album',
              title: 'Vidoy Folder Demo',
              files: [
                {
                  item_id: 'vid-a',
                  file_name: 'folder-clip-1.mp4',
                  size_bytes: 1048576,
                  thumbnail_url: 'https://img.example/1.jpg',
                },
                {
                  item_id: 'vid-b',
                  file_name: 'folder-clip-2.mp4',
                  size_bytes: 2097152,
                  thumbnail_url: 'https://img.example/2.jpg',
                },
                {
                  item_id: 'vid-c',
                  file_name: 'folder-clip-3.mp4',
                  size_bytes: 3145728,
                  thumbnail_url: 'https://img.example/3.jpg',
                },
              ],
            },
          ],
        };
      }
      if (path === '/workers/bot.worker2.naufix.space/aria2/links/enqueue') {
        enqueuePayload = init?.body ? JSON.parse(init.body) : null;
        return {
          items: [
            { status: 'queued', file_name: 'folder-clip-1.mp4' },
            { status: 'queued', file_name: 'folder-clip-3.mp4' },
          ],
        };
      }
      return { items: [] };
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({
      url: 'https://xapd.online/f/xkctaehoy5o?p=1',
      autoInspect: true,
      onQueued,
    });

    // Stays on Step 1 multi-file selector (does not skip straight to destination)
    expect(await screen.findByText('folder-clip-1.mp4')).toBeTruthy();
    expect(screen.getByText('folder-clip-2.mp4')).toBeTruthy();
    expect(screen.getByText('folder-clip-3.mp4')).toBeTruthy();
    expect(screen.getByRole('button', { name: /Lanjut/ })).toBeTruthy();
    expect(screen.queryByLabelText('Worker tujuan unduhan')).toBeNull();

    // Deselect folder-clip-2.mp4 so only vid-a and vid-c are enqueued
    await fireEvent.click(screen.getByLabelText('Pilih file folder-clip-2.mp4'));
    expect(screen.getByTestId('quick-aria-selection-bar').textContent).toContain('2 file dipilih');

    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    await fireEvent.change(await screen.findByLabelText('Worker tujuan unduhan'), {
      target: { value: 'bot.worker2.naufix.space' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));

    await waitFor(() =>
      expect(onQueued).toHaveBeenCalledWith(
        expect.objectContaining({
          provider: 'vidoy',
          worker: 'bot.worker2.naufix.space',
          count: 2,
        })
      )
    );
    expect(enqueuePayload).toEqual({
      sources: ['https://xapd.online/f/xkctaehoy5o?p=1'],
      selections: { '0': ['vid-a', 'vid-c'] },
      directory: '/workspace',
      route: 'non',
    });
  });

  it('supports VirtuaVixen detection, persistent session manager (GET/PUT), and multi-file model staying on Step 1', async () => {
    const previewPayloads: Record<string, unknown>[] = [];
    const enqueuePayloads: Record<string, unknown>[] = [];
    let sessionConfigured = false;
    mockApi.mockImplementation(async (path: string, init?: { body?: string }) => {
      if (path === '/workers') {
        return {
          items: [
            { name: 'bot.utama.naufix.space', enabled: true },
            { name: 'bot.worker2.naufix.space', enabled: true },
          ],
        };
      }
      if (path === '/aria2/links/virtuavixen/session') {
        return { configured: sessionConfigured, needs_replacement: false };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/preview') {
        const body = init?.body ? (JSON.parse(init.body) as Record<string, unknown>) : {};
        previewPayloads.push(body);
        const src = String((body.sources as string[] | undefined)?.[0] || '');
        if (src.includes('/model/')) {
          return {
            items: [
              {
                source_index: 0,
                kind: 'album',
                title: 'Petualangan Roni',
                files: [
                  { item_id: 'vv-ep1', file_name: 'roni-ep1.mp4', size_bytes: 1048576 },
                  { item_id: 'vv-ep2', file_name: 'roni-ep2.mp4', size_bytes: 2097152 },
                ],
              },
            ],
          };
        }
        return {
          items: [
            {
              source_index: 0,
              kind: 'resolved_direct',
              title: 'roni-arc-1.mp4',
              files: [
                {
                  item_id: 'vv-single',
                  source_url: src,
                  file_name: 'roni-arc-1.mp4',
                  size_bytes: 8388608,
                  direct_url: 'https://cdn.virtuavixen.com/hls/arc1/master.m3u8',
                  headers: { Referer: 'https://virtuavixen.com/' },
                },
              ],
            },
          ],
        };
      }
      if (path.endsWith('/aria2/links/enqueue')) {
        const body = init?.body ? (JSON.parse(init.body) as Record<string, unknown>) : {};
        enqueuePayloads.push(body);
        return { items: [{ status: 'queued', file_name: 'roni-arc-1.mp4' }] };
      }
      return { items: [] };
    });
    mockPut.mockImplementation(async (path: string) => {
      if (path === '/aria2/links/virtuavixen/session') {
        sessionConfigured = true;
        return { configured: true, needs_replacement: false };
      }
      return {};
    });

    const onQueued = vi.fn();
    render(QuickDownloadWizard);
    quickDownload.open({ onQueued });

    // Dropdown includes VirtuaVixen (HLS / Model) option; session manager is hidden initially
    const providerSelect = (await screen.findByLabelText('Pilih provider manual')) as HTMLSelectElement;
    const vvOption = Array.from(providerSelect.options).find((o) => o.value === 'virtuavixen');
    expect(vvOption?.textContent).toBe('VirtuaVixen (HLS / Model)');
    expect(screen.queryByText('Sesi VirtuaVixen')).toBeNull();

    // 1. Single video URL renders VirtuaVixenSessionManager, loads status, saves cookie via PUT
    await fireEvent.input(screen.getByLabelText('URL sumber unduhan cepat'), {
      target: { value: 'https://virtuavixen.com/roni-adventure-hospital-arc-1-demo/' },
    });
    await screen.findByText('Belum diset');
    expect(mockApi).toHaveBeenCalledWith('/aria2/links/virtuavixen/session', { quiet: true });

    const cookieInput = (await screen.findByLabelText('Cookie VirtuaVixen')) as HTMLInputElement;
    expect(cookieInput.type).toBe('password');
    expect(cookieInput.getAttribute('autocomplete')).toBe('off');
    await fireEvent.input(cookieInput, { target: { value: '  wordpress_logged_in_xyz=secret  ' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan' }));

    await waitFor(() =>
      expect(mockPut).toHaveBeenCalledWith('/aria2/links/virtuavixen/session', {
        cookie: 'wordpress_logged_in_xyz=secret',
      })
    );
    await screen.findByText('Tersimpan');

    await fireEvent.click(screen.getByRole('button', { name: /Periksa & Pilih/ }));

    // Single resolved_direct video skips straight to Step 2 Destination; Gateway injects saved cookie automatically
    await screen.findByLabelText('Worker tujuan unduhan');
    expect(screen.getByText('roni-arc-1.mp4')).toBeTruthy();
    expect(previewPayloads[0]).toEqual({
      sources: ['https://virtuavixen.com/roni-adventure-hospital-arc-1-demo/'],
    });

    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh/ }));
    await waitFor(() =>
      expect(onQueued).toHaveBeenCalledWith(
        expect.objectContaining({ provider: 'virtuavixen', count: 1 })
      )
    );
    expect(enqueuePayloads[0]).toEqual(
      expect.objectContaining({
        sources: ['https://virtuavixen.com/roni-adventure-hospital-arc-1-demo/'],
      })
    );
    expect(enqueuePayloads[0]).not.toHaveProperty('optional_cookie');

    // 2. Multi-file model page stays on Step 1 file selector
    quickDownload.open({
      url: 'https://virtuavixen.com/model/petualangan-roni/',
      autoInspect: true,
    });
    expect(await screen.findByText('roni-ep1.mp4')).toBeTruthy();
    expect(screen.getByText('roni-ep2.mp4')).toBeTruthy();
    expect(screen.getByRole('button', { name: /Lanjut/ })).toBeTruthy();
    expect(screen.queryByLabelText('Worker tujuan unduhan')).toBeNull();
    expect(previewPayloads[1]).toEqual({
      sources: ['https://virtuavixen.com/model/petualangan-roni/'],
    });
  });
});
