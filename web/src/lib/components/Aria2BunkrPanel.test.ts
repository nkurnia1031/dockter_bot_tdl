import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { apiMock } = vi.hoisted(() => ({ apiMock: vi.fn() }));
vi.mock('$lib/api', () => ({ api: apiMock }));

import Aria2BunkrPanel from './Aria2BunkrPanel.svelte';

describe('Aria2 Bunkr panel', () => {
  afterEach(cleanup);
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.endsWith('/aria2/links/tasks')) return { items: [] };
      if (path.endsWith('/aria2/links/preview')) return { items: [
        {
          source_index: 0,
          kind: 'album',
          title: 'iWOMARht',
          error: '',
          files: [
            { item_id: 'file-1', file_name: 'episode-01.mp4', thumbnail_url: 'https://img.test/episode-01.jpg' },
            { item_id: 'file-2', file_name: 'episode-02.mp4', thumbnail_url: 'https://img.test/episode-02.jpg' }
          ]
        }
      ] };
      if (path.endsWith('/aria2/links/enqueue')) return { items: [
        { source_index: 0, file_name: 'episode-01.mp4', gid: '1111111111111111', status: 'queued', route: 'tor' }
      ] };
      throw new Error(`Unexpected request ${path}`);
    });
  });

  it('previews Bunkr albums with responsive cards and submits selected files through the authenticated API client', async () => {
    render(Aria2BunkrPanel, { worker: 'remote-1', directory: '/workspace/aria2', active: true });

    await fireEvent.input(screen.getByLabelText('Link Bunkr atau URL langsung'), {
      target: { value: 'https://bunkr.cr/a/iWOMARht' }
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Periksa link' }));

    await screen.findByText('episode-01.mp4');
    expect(screen.getAllByRole('checkbox')).toHaveLength(2);
    const thumbnail = screen.getByAltText('episode-01.mp4') as HTMLImageElement;
    expect(thumbnail.parentElement?.className).toContain('aspect-video');
    expect(screen.getByText('PRATINJAU LINK · 2 FILE')).toBeTruthy();
    expect(thumbnail.className).toContain('w-full');

    await fireEvent.click(screen.getByLabelText('Rute unduh'));
    await fireEvent.change(screen.getByLabelText('Rute unduh'), { target: { value: 'tor' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih semua hasil (2)' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: /episode-02\.mp4/ }));
    await fireEvent.click(screen.getByRole('button', { name: 'Masukkan pilihan ke Aria2' }));

    await screen.findByText('1 task masuk antrean.');
    const previewCall = apiMock.mock.calls.find(([path]) => String(path).endsWith('/aria2/links/preview'));
    expect(previewCall?.[0]).toBe('/workers/remote-1/aria2/links/preview');
    const enqueueCall = apiMock.mock.calls.find(([path]) => String(path).endsWith('/aria2/links/enqueue'));
    expect(enqueueCall?.[0]).toBe('/workers/remote-1/aria2/links/enqueue');
    expect(JSON.parse(String(enqueueCall?.[1]?.body))).toEqual({
      sources: ['https://bunkr.cr/a/iWOMARht'],
      selections: { '0': ['file-1'] },
      directory: '/workspace/aria2',
      route: 'tor'
    });
  });

  it('loads thumbnails for visible album items, shows six files in two columns, and selects all pages', async () => {
    const albumUrl = 'https://bunkr.cr/a/iWOMARht';
    const files = Array.from({ length: 8 }, (_, index) => ({
      item_id: `file-${index + 1}`,
      source_url: `https://bunkr.cr/f/file-${index + 1}`,
      file_name: `episode-${String(index + 1).padStart(2, '0')}.mp4`,
      thumbnail_url: ''
    }));
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.endsWith('/aria2/links/tasks')) return { items: [] };
      if (path.endsWith('/aria2/links/preview')) {
        const sources = JSON.parse(String(init?.body)).sources as string[];
        if (sources.length === 1 && sources[0] === albumUrl) {
          return { items: [{ source_index: 0, kind: 'album', title: 'uflash', error: '', files }] };
        }
        return { items: sources.map((source, source_index) => {
          const file = files.find((item) => item.source_url === source)!;
          return {
            source_index,
            kind: 'file',
            title: file.file_name,
            error: '',
            files: [{ ...file, thumbnail_url: `https://img.test/${file.item_id}.jpg` }]
          };
        }) };
      }
      if (path.endsWith('/aria2/links/enqueue')) return { items: [] };
      throw new Error(`Unexpected request ${path}`);
    });
    render(Aria2BunkrPanel, { worker: 'remote-1', directory: '/workspace/aria2', active: true });

    await fireEvent.input(screen.getByLabelText('Link Bunkr atau URL langsung'), {
      target: { value: albumUrl }
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Periksa link' }));

    await screen.findByAltText('episode-06.mp4');
    expect(screen.queryByAltText('episode-07.mp4')).toBeNull();
    expect(screen.getAllByRole('checkbox')).toHaveLength(6);
    expect(screen.getByLabelText('Daftar file pratinjau').className).toContain('grid-cols-2');
    expect(screen.getByText('Menampilkan 1–6 dari 8')).toBeTruthy();

    const previewCalls = () => apiMock.mock.calls.filter(([path]) => String(path).endsWith('/aria2/links/preview'));
    expect(JSON.parse(String(previewCalls()[1][1]?.body)).sources).toEqual(files.slice(0, 6).map((file) => file.source_url));

    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));
    await screen.findByAltText('episode-08.mp4');
    expect(screen.getAllByRole('checkbox')).toHaveLength(2);
    expect(screen.getByText('Menampilkan 7–8 dari 8')).toBeTruthy();
    expect(JSON.parse(String(previewCalls()[2][1]?.body)).sources).toEqual(files.slice(6).map((file) => file.source_url));

    await fireEvent.click(screen.getByRole('button', { name: 'Pilih semua hasil (8)' }));
    const bar = screen.getByTestId('bunkr-selection-bar');
    expect(bar.textContent).toContain('8 file dipilih');
    expect(bar.getAttribute('data-partial')).toBe('true');
  });

  it('retries a failed thumbnail request when its page is visited again', async () => {
    const albumUrl = 'https://bunkr.cr/a/iWOMARht';
    const files = Array.from({ length: 7 }, (_, index) => ({
      item_id: `file-${index + 1}`,
      source_url: `https://bunkr.cr/f/file-${index + 1}`,
      file_name: `episode-${String(index + 1).padStart(2, '0')}.mp4`,
      thumbnail_url: ''
    }));
    let firstPageAttempts = 0;
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.endsWith('/aria2/links/tasks')) return { items: [] };
      if (path.endsWith('/aria2/links/preview')) {
        const sources = JSON.parse(String(init?.body)).sources as string[];
        if (sources.length === 1 && sources[0] === albumUrl) {
          return { items: [{ source_index: 0, kind: 'album', title: 'uflash', error: '', files }] };
        }
        if (sources.includes(files[0].source_url) && firstPageAttempts++ === 0) {
          throw new Error('temporary thumbnail failure');
        }
        return { items: sources.map((source, source_index) => {
          const file = files.find((item) => item.source_url === source)!;
          return {
            source_index,
            kind: 'file',
            title: file.file_name,
            error: '',
            files: [{ ...file, thumbnail_url: `https://img.test/${file.item_id}.jpg` }]
          };
        }) };
      }
      throw new Error(`Unexpected request ${path}`);
    });
    render(Aria2BunkrPanel, { worker: 'remote-1', directory: '/workspace/aria2', active: true });

    await fireEvent.input(screen.getByLabelText('Link Bunkr atau URL langsung'), {
      target: { value: albumUrl }
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Periksa link' }));
    await screen.findByText('episode-01.mp4');
    await waitFor(() => expect(screen.queryByText('Memuat thumbnail…')).toBeNull());
    expect(screen.queryByAltText('episode-01.mp4')).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));
    await screen.findByAltText('episode-07.mp4');
    await fireEvent.click(screen.getByRole('button', { name: 'Sebelumnya' }));

    await screen.findByAltText('episode-01.mp4');
    const thumbnailRequests = apiMock.mock.calls.filter(([path]) => String(path).endsWith('/aria2/links/preview'));
    expect(thumbnailRequests).toHaveLength(4);
    expect(JSON.parse(String(thumbnailRequests[3][1]?.body)).sources).toEqual(
      files.slice(0, 6).map((file) => file.source_url)
    );
  });

  it('does not show an error from a preview request after the source input changed', async () => {
    let rejectPreview: ((reason: Error) => void) | undefined;
    apiMock.mockImplementation((path: string) => {
      if (path.endsWith('/aria2/links/tasks')) return Promise.resolve({ items: [] });
      if (path.endsWith('/aria2/links/preview')) {
        return new Promise((_, reject) => { rejectPreview = reject; });
      }
      throw new Error(`Unexpected request ${path}`);
    });
    render(Aria2BunkrPanel, { worker: 'remote-1', directory: '/workspace/aria2', active: true });

    const input = screen.getByLabelText('Link Bunkr atau URL langsung');
    await fireEvent.input(input, { target: { value: 'https://bunkr.cr/a/old-album' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Periksa link' }));
    expect(rejectPreview).toBeDefined();
    await fireEvent.input(input, { target: { value: 'https://bunkr.cr/a/new-album' } });
    rejectPreview?.(new Error('obsolete preview failure'));

    await waitFor(() => expect(screen.getByRole('button', { name: 'Periksa link' })).toBeTruthy());
    expect(screen.queryByText('obsolete preview failure')).toBeNull();
  });

  it('shows automatic URL refresh retry state without manual refresh controls', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/aria2/links/tasks')) return { items: [{
        gid: '2222222222222222', kind: 'bunkr', file_name: 'episode-01.mp4', status: 'refreshing',
        completed_bytes: 5, total_bytes: 100, speed_bytes_per_second: 0, route: 'non',
        refresh_attempts: 2, retry_after_seconds: 9, reason_code: 'BUNKR_URL_REFRESH_RETRYING'
      }] };
      throw new Error(`Unexpected request ${path}`);
    });
    render(Aria2BunkrPanel, { worker: 'remote-1', directory: '/workspace/aria2', active: true });

    await screen.findByText(/Memperbarui URL otomatis/);
    expect(screen.getByText(/percobaan 2/)).toBeTruthy();
    expect(screen.getByText(/9 dtk/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Perbarui link sekarang|Retry manual/i })).toBeNull();
  });

  it('shows a detected expired Bunkr URL as pending automatic refresh without a fake attempt count', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/aria2/links/tasks')) return { items: [{
        gid: '3333333333333333', kind: 'bunkr', file_name: 'episode-01.mp4', status: 'refreshing',
        completed_bytes: 0, total_bytes: 100, speed_bytes_per_second: 0, route: 'non',
        refresh_attempts: 0, retry_after_seconds: 0, reason_code: 'BUNKR_URL_REFRESH_PENDING'
      }] };
      throw new Error(`Unexpected request ${path}`);
    });
    render(Aria2BunkrPanel, { worker: 'remote-1', directory: '/workspace/aria2', active: true });

    await screen.findByText('Memperbarui URL otomatis…');
    expect(screen.queryByText(/percobaan 0/)).toBeNull();
  });

  it('invalidates album selection when the source links change after preview', async () => {
    render(Aria2BunkrPanel, { worker: 'remote-1', directory: '/workspace/aria2', active: true });

    const input = screen.getByLabelText('Link Bunkr atau URL langsung');
    await fireEvent.input(input, { target: { value: 'https://bunkr.cr/a/iWOMARht' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Periksa link' }));
    await screen.findByText('episode-01.mp4');

    await fireEvent.input(input, { target: { value: 'https://bunkr.cr/a/another-album' } });

    expect(screen.queryByText('Pilih file untuk antrean')).toBeNull();
    expect(screen.getByText(/berubah.*periksa ulang/i)).toBeTruthy();
  });

  it('supports search, sort, Shift-click, pointer-drag, partial size summary, and preserves selection across filters (#220)', async () => {
    const files = Array.from({ length: 8 }, (_, index) => ({
      item_id: `file-${index + 1}`,
      file_name: `clip-${String(index + 1).padStart(2, '0')}.mp4`,
      thumbnail_url: `https://img.test/clip-${index + 1}.jpg`,
      size_bytes: index % 2 === 0 ? 1024 * 1024 : null, // odd indices missing size
    }));
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/aria2/links/tasks')) return { items: [] };
      if (path.endsWith('/aria2/links/preview')) {
        return { items: [{ source_index: 0, kind: 'album', title: 'MixedSizes', error: '', files }] };
      }
      if (path.endsWith('/aria2/links/enqueue')) {
        return { items: [{ status: 'queued' }, { status: 'queued' }, { status: 'queued' }, { status: 'queued' }, { status: 'queued' }] };
      }
      throw new Error(`Unexpected request ${path}`);
    });
    render(Aria2BunkrPanel, { worker: 'remote-1', directory: '/workspace/aria2', active: true });

    await fireEvent.input(screen.getByLabelText('Link Bunkr atau URL langsung'), {
      target: { value: 'https://bunkr.cr/a/mixed' }
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Periksa link' }));
    await screen.findByText('clip-01.mp4');

    // Select current page (6 items: 3 known 1 MiB + 3 unknown -> 3.0 MiB+ (parsial))
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih halaman ini (6)' }));
    let bar = screen.getByTestId('bunkr-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('6 file dipilih');
    expect(bar.textContent).toContain('3.0 MiB+ (parsial)');

    // Filter to clip-08 -> previous 6 selections preserved across filter
    await fireEvent.input(screen.getByLabelText('Cari file pratinjau'), { target: { value: 'clip-08' } });
    expect(screen.getByText('clip-08.mp4')).toBeTruthy();
    expect(screen.queryByText('clip-01.mp4')).toBeNull();
    expect(screen.getByTestId('bunkr-selection-bar').textContent).toContain('6 file dipilih');

    // Clear filter and selection, then test Shift-click + pointer-drag
    await fireEvent.input(screen.getByLabelText('Cari file pratinjau'), { target: { value: '' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));

    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih clip-01.mp4' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih clip-03.mp4' }), { shiftKey: true });
    expect(screen.getByTestId('bunkr-selection-bar').textContent).toContain('3 file dipilih');

    const cards = screen.getAllByTestId('bunkr-preview-card');
    await fireEvent.pointerDown(cards[3], { button: 0, isPrimary: true, pointerType: 'mouse' });
    await fireEvent.pointerEnter(cards[4]);
    await fireEvent.pointerUp(window);

    bar = screen.getByTestId('bunkr-selection-bar');
    expect(bar.textContent).toContain('5 file dipilih');

    await fireEvent.click(screen.getByRole('button', { name: 'Masukkan pilihan ke Aria2' }));
    const enqueueCall = apiMock.mock.calls.find(([path]) => String(path).endsWith('/aria2/links/enqueue'));
    expect(JSON.parse(String(enqueueCall?.[1]?.body))).toEqual({
      sources: ['https://bunkr.cr/a/mixed'],
      selections: { '0': ['file-1', 'file-2', 'file-3', 'file-4', 'file-5'] },
      directory: '/workspace/aria2',
      route: 'non'
    });
  });

  it('keeps single-file direct URL preview simple without multi-select controls (#220)', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/aria2/links/tasks')) return { items: [] };
      if (path.endsWith('/aria2/links/preview')) {
        return {
          items: [
            {
              source_index: 0,
              kind: 'direct',
              title: 'single.zip',
              error: '',
              files: [{ item_id: 'd-1', file_name: 'single.zip', thumbnail_url: '', size_bytes: 2048 }]
            }
          ]
        };
      }
      if (path.endsWith('/aria2/links/enqueue')) {
        return { items: [{ status: 'queued', file_name: 'single.zip' }] };
      }
      throw new Error(`Unexpected request ${path}`);
    });
    render(Aria2BunkrPanel, { worker: 'remote-1', directory: '/workspace/aria2', active: true });

    await fireEvent.input(screen.getByLabelText('Link Bunkr atau URL langsung'), {
      target: { value: 'https://cdn.example.com/single.zip' }
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Periksa link' }));

    expect(await screen.findByText('single.zip')).toBeTruthy();
    expect(screen.queryByLabelText('Cari file pratinjau')).toBeNull();
    expect(screen.queryByRole('button', { name: /Pilih halaman ini/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Pilih semua hasil/ })).toBeNull();
    expect(screen.queryByTestId('bunkr-preview-pagination')).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: 'Masukkan pilihan ke Aria2' }));
    const enqueueCall = apiMock.mock.calls.find(([path]) => String(path).endsWith('/aria2/links/enqueue'));
    expect(JSON.parse(String(enqueueCall?.[1]?.body))).toEqual({
      sources: ['https://cdn.example.com/single.zip'],
      selections: { '0': ['d-1'] },
      directory: '/workspace/aria2',
      route: 'non'
    });
  });

  it('supports shared multi-select for multi-file direct URL lists (#220)', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/aria2/links/tasks')) return { items: [] };
      if (path.endsWith('/aria2/links/preview')) {
        return {
          items: [
            {
              source_index: 0,
              kind: 'direct',
              title: 'alpha.zip',
              error: '',
              files: [{ item_id: 'd-1', file_name: 'alpha.zip', thumbnail_url: '', size_bytes: 1024 }]
            },
            {
              source_index: 1,
              kind: 'direct',
              title: 'beta.zip',
              error: '',
              files: [{ item_id: 'd-2', file_name: 'beta.zip', thumbnail_url: '', size_bytes: 2048 }]
            }
          ]
        };
      }
      if (path.endsWith('/aria2/links/enqueue')) {
        return { items: [{ status: 'queued', file_name: 'alpha.zip' }] };
      }
      throw new Error(`Unexpected request ${path}`);
    });
    render(Aria2BunkrPanel, { worker: 'remote-1', directory: '/workspace/aria2', active: true });

    await fireEvent.input(screen.getByLabelText('Link Bunkr atau URL langsung'), {
      target: { value: 'https://cdn.example.com/alpha.zip\nhttps://cdn.example.com/beta.zip' }
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Periksa link' }));

    expect(await screen.findByText('alpha.zip')).toBeTruthy();
    expect(screen.getByLabelText('Cari file pratinjau')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Pilih semua hasil (2)' })).toBeTruthy();

    // Uncheck beta.zip and enqueue only alpha.zip
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih beta.zip' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Masukkan pilihan ke Aria2' }));

    const enqueueCall = apiMock.mock.calls.find(([path]) => String(path).endsWith('/aria2/links/enqueue'));
    expect(JSON.parse(String(enqueueCall?.[1]?.body))).toEqual({
      sources: ['https://cdn.example.com/alpha.zip', 'https://cdn.example.com/beta.zip'],
      selections: { '0': ['d-1'], '1': [] },
      directory: '/workspace/aria2',
      route: 'non'
    });
  });
});
