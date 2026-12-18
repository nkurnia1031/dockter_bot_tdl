import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiMock = vi.fn();
const postMock = vi.fn();

vi.mock('$lib/api', () => ({
  api: (...args: unknown[]) => apiMock(...args),
  post: (...args: unknown[]) => postMock(...args),
}));

import TeraBoxQuickDownloadModal from './TeraBoxQuickDownloadModal.svelte';

function makeEntries(count: number) {
  return Array.from({ length: count }, (_, idx) => ({
    id: `tb-${idx + 1}`,
    kind: 'drive#file' as const,
    name: `Episode ${String(idx + 1).padStart(2, '0')}.mp4`,
    path: `/RootFolder/SubA/Episode ${String(idx + 1).padStart(2, '0')}.mp4`,
    size: (idx + 1) * 20 * 1024 * 1024, // 20 MiB .. 300 MiB
  }));
}

describe('TeraBoxQuickDownloadModal', () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    apiMock.mockImplementation((path: string) => {
      if (path === '/workers') {
        return Promise.resolve({
          items: [
            { name: 'bot.worker1.naufix.space', enabled: true },
            { name: 'bot.worker2.naufix.space', enabled: false },
          ],
        });
      }
      if (path.startsWith('/utility/tree')) {
        return Promise.resolve({
          path: '/workspace',
          items: [
            { name: 'biasa', path: '/workspace/biasa', kind: 'directory', files: 0, directories: 0 },
          ],
        });
      }
      return Promise.resolve({});
    });
    postMock.mockImplementation((path: string) => {
      if (path === '/pikpak/shares/terabox/downloads') {
        return Promise.resolve({
          job_id: 'tb-job-1',
          batch_id: 'tb-batch-1',
          worker: 'bot.worker1.naufix.space',
          directory: '/workspace',
          count: 1,
        });
      }
      return Promise.resolve({});
    });
  });

  it('auto-selects a sole listed file but leaves a sole listed folder unselected', async () => {
    postMock.mockImplementationOnce(() =>
      Promise.resolve({
        provider: 'terabox',
        share_id: '1SingleFile',
        title: 'Single File Share',
        items: [
          {
            id: 'f-only',
            kind: 'drive#file',
            name: 'movie.mkv',
            path: '/RootFolder/movie.mkv',
            size: 512 * 1024 * 1024,
          },
        ],
      })
    );

    const { unmount } = render(TeraBoxQuickDownloadModal, {
      props: {
        open: true,
        shareUrl: 'https://terabox.com/s/1SingleFile',
        onclose: vi.fn(),
      },
    });

    const fileCheckbox = (await screen.findByLabelText('Pilih movie.mkv')) as HTMLInputElement;
    expect(fileCheckbox.checked).toBe(true);
    expect(screen.getByTestId('terabox-share-selection-bar').textContent).toContain(
      '1 item dipilih · 512 MiB'
    );
    unmount();

    postMock.mockImplementationOnce(() =>
      Promise.resolve({
        provider: 'terabox',
        share_id: '1SingleFolder',
        title: 'Single Folder Share',
        items: [
          {
            id: 'd-only',
            kind: 'drive#folder',
            name: 'RootFolder',
            path: '/RootFolder',
            size: 0,
          },
        ],
      })
    );

    render(TeraBoxQuickDownloadModal, {
      props: {
        open: true,
        shareUrl: 'https://terabox.com/s/1SingleFolder',
        onclose: vi.fn(),
      },
    });

    const folderCheckbox = (await screen.findByLabelText('Pilih RootFolder')) as HTMLInputElement;
    expect(folderCheckbox.checked).toBe(false);
    expect(screen.queryByTestId('terabox-share-selection-bar')).toBeNull();
  });

  it('supports search, size filter, sort, pagination, page/all select, and preserves selection across changes', async () => {
    const items = makeEntries(15);
    postMock.mockImplementation((path: string) => {
      if (path === '/pikpak/shares/inspect') {
        return Promise.resolve({
          provider: 'terabox',
          share_id: '1ManyItems',
          title: 'Koleksi TeraBox',
          items,
        });
      }
      return Promise.resolve({});
    });

    render(TeraBoxQuickDownloadModal, {
      props: {
        open: true,
        shareUrl: 'https://terabox.com/s/1ManyItems',
        onclose: vi.fn(),
      },
    });

    await screen.findByText('Episode 01.mp4');
    // Default page size is 10
    expect(screen.getAllByTestId('terabox-share-row')).toHaveLength(10);
    expect(screen.getByTestId('terabox-share-pagination').textContent).toContain(
      'Menampilkan 1–10 dari 15'
    );

    // Select current page (10 items)
    await fireEvent.click(screen.getByRole('button', { name: /Pilih halaman ini \(10\)/ }));
    expect(screen.getByTestId('terabox-share-selection-bar').textContent).toContain(
      '10 item dipilih'
    );

    // Go to page 2 -> selection is preserved
    await fireEvent.click(screen.getByRole('button', { name: /Berikutnya/ }));
    expect(screen.getAllByTestId('terabox-share-row')).toHaveLength(5);
    expect(screen.getByTestId('terabox-share-selection-bar').textContent).toContain(
      '10 item dipilih'
    );

    // Filter by search -> selection is still preserved
    await fireEvent.input(screen.getByLabelText('Cari nama file/folder TeraBox'), {
      target: { value: 'Episode 15' },
    });
    expect(screen.getAllByTestId('terabox-share-row')).toHaveLength(1);
    expect(screen.getByTestId('terabox-share-selection-bar').textContent).toContain(
      '10 item dipilih'
    );

    // Clear search, apply size filter (medium: 100 MiB - 1 GiB -> episodes 05..15 = 11 items) and sort desc
    await fireEvent.input(screen.getByLabelText('Cari nama file/folder TeraBox'), {
      target: { value: '' },
    });
    await fireEvent.change(screen.getByLabelText('Filter ukuran TeraBox'), {
      target: { value: 'medium' },
    });
    await fireEvent.change(screen.getByLabelText('Urutkan item TeraBox'), {
      target: { value: 'size_desc' },
    });
    expect(screen.getByTestId('terabox-share-selection-bar').textContent).toContain(
      '10 item dipilih'
    );

    // Select all matching results (11 medium items; 1..4 were already selected + 5..15 = 15 total)
    await fireEvent.click(screen.getByRole('button', { name: /Pilih semua hasil \(11\)/ }));
    expect(screen.getByTestId('terabox-share-selection-bar').textContent).toContain(
      '15 item dipilih'
    );
  });

  it('supports Shift-click and pointer-drag block selection and marks incomplete size totals', async () => {
    postMock.mockImplementation((path: string) => {
      if (path === '/pikpak/shares/inspect') {
        return Promise.resolve({
          provider: 'terabox',
          share_id: '1BlockSelect',
          title: 'Mixed Share',
          items: [
            { id: 'd-1', kind: 'drive#folder', name: 'FolderA', path: '/FolderA', size: 0 },
            { id: 'f-1', kind: 'drive#file', name: 'Alpha.mp4', path: '/Alpha.mp4', size: 10 * 1024 * 1024 },
            { id: 'f-2', kind: 'drive#file', name: 'Beta.mp4', path: '/Beta.mp4', size: 20 * 1024 * 1024 },
            { id: 'f-3', kind: 'drive#file', name: 'Gamma.mp4', path: '/Gamma.mp4', size: null },
          ],
        });
      }
      return Promise.resolve({});
    });

    render(TeraBoxQuickDownloadModal, {
      props: {
        open: true,
        shareUrl: 'https://terabox.com/s/1BlockSelect',
        onclose: vi.fn(),
      },
    });

    await screen.findByText('FolderA');

    // Shift+Click from Alpha.mp4 to Gamma.mp4 selects Alpha, Beta, Gamma (Gamma has unknown size -> partial)
    await fireEvent.click(screen.getByLabelText('Pilih Alpha.mp4'));
    await fireEvent.click(screen.getByLabelText('Pilih Gamma.mp4'), { shiftKey: true });

    const bar = screen.getByTestId('terabox-share-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('3 item dipilih · 30 MiB+ (parsial)');

    // Clear selection, then pointer-drag from FolderA to Beta.mp4
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    expect(screen.queryByTestId('terabox-share-selection-bar')).toBeNull();

    const rows = screen.getAllByTestId('terabox-share-row');
    await fireEvent.pointerDown(rows[0], { button: 0, pointerType: 'mouse', isPrimary: true });
    await fireEvent.pointerEnter(rows[1]);
    await fireEvent.pointerEnter(rows[2]);
    await fireEvent.pointerUp(window);

    const draggedBar = screen.getByTestId('terabox-share-selection-bar');
    expect(draggedBar.getAttribute('data-partial')).toBe('true');
    expect(draggedBar.textContent).toContain('3 item dipilih · 30 MiB+ (parsial)');
  });

  it('sends include_share_root=false by default and include_share_root=true when checked', async () => {
    const onclose = vi.fn();
    const onqueued = vi.fn();
    postMock.mockImplementation((path: string) => {
      if (path === '/pikpak/shares/inspect') {
        return Promise.resolve({
          provider: 'terabox',
          share_id: '1RootOpt',
          title: 'Root Option Share',
          items: [
            {
              id: 'f-1',
              kind: 'drive#file',
              name: 'file.mp4',
              path: '/RootFolder/SubA/file.mp4',
              size: 1024,
            },
          ],
        });
      }
      if (path === '/pikpak/shares/terabox/downloads') {
        return Promise.resolve({
          job_id: 'tb-job-1',
          batch_id: 'tb-batch-1',
          worker: 'bot.worker1.naufix.space',
          directory: '/workspace',
          count: 1,
        });
      }
      return Promise.resolve({});
    });

    const { unmount } = render(TeraBoxQuickDownloadModal, {
      props: {
        open: true,
        shareUrl: 'https://terabox.com/s/1RootOpt',
        onclose,
        onqueued,
      },
    });

    await screen.findByLabelText('Pilih file.mp4');
    const rootToggle = screen.getByLabelText(/Sertakan folder root share/i) as HTMLInputElement;
    expect(rootToggle.checked).toBe(false);

    await fireEvent.click(screen.getByRole('button', { name: /Unduh ke Worker/ }));
    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith(
        '/pikpak/shares/terabox/downloads',
        expect.objectContaining({
          share_id: '1RootOpt',
          include_share_root: false,
        })
      );
    });
    unmount();

    postMock.mockClear();
    render(TeraBoxQuickDownloadModal, {
      props: {
        open: true,
        shareUrl: 'https://terabox.com/s/1RootOpt',
        onclose,
        onqueued,
      },
    });

    await screen.findByLabelText('Pilih file.mp4');
    const rootToggle2 = screen.getByLabelText(/Sertakan folder root share/i) as HTMLInputElement;
    await fireEvent.click(rootToggle2);
    expect(rootToggle2.checked).toBe(true);

    await fireEvent.click(screen.getByRole('button', { name: /Unduh ke Worker/ }));
    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith(
        '/pikpak/shares/terabox/downloads',
        expect.objectContaining({
          share_id: '1RootOpt',
          include_share_root: true,
        })
      );
    });
  });
});
