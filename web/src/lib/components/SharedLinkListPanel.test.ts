import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const mockApi = vi.hoisted(() => vi.fn());
const mockPost = vi.hoisted(() => vi.fn());
const mockRemove = vi.hoisted(() => vi.fn());

vi.mock('$lib/api', () => ({
  api: mockApi,
  post: mockPost,
  remove: mockRemove,
}));

import SharedLinkListPanel from './SharedLinkListPanel.svelte';

const GIB = 1024 * 1024 * 1024;

const SAMPLE_LINK = {
  link_id: 'link-abc',
  provider: 'terabox',
  share_id: '1abc',
  title: 'Arsip Besar',
  url_display: 'https://terabox.com/s/1abc',
  has_pass_code: true,
  has_token: false,
  total_bytes: 8 * GIB,
  total_files: 3,
  completed_files: 1,
  failed_files: 1,
  active_files: 0,
  pending_files: 1,
  downloaded_bytes: 3 * GIB,
  estimated_exceeds_6gb: true,
  size_complete: true,
  saved_reason: 'auto_over_6gb',
  last_worker: 'utama',
  last_directory: '/workspace/arsip',
  last_route: 'non',
  last_batch_id: 'batch-1',
  account_id: '',
  created_at: '2027-01-02T10:00:00Z',
  updated_at: '2027-01-02T12:00:00Z',
};

const SAMPLE_DETAIL = {
  ...SAMPLE_LINK,
  files: [
    {
      file_key: 'f-root',
      file_name: 'a-root-file.mp4',
      relative_path: 'a-root-file.mp4',
      kind: 'file',
      size_bytes: 3 * GIB,
      status: 'complete',
      worker: 'utama',
      batch_id: 'batch-1',
      task_ref: 't2',
      error_message: '',
      updated_at: '2027-01-02T11:30:00Z',
    },
    {
      file_key: 'f-fail',
      file_name: 'failed-clip.mp4',
      relative_path: 'z-folder/failed-clip.mp4',
      kind: 'file',
      size_bytes: 2 * GIB,
      status: 'failed',
      worker: 'utama',
      batch_id: 'batch-1',
      task_ref: 't1',
      error_message: 'HTTP 403 Forbidden',
      updated_at: '2027-01-02T12:00:00Z',
    },
    {
      file_key: 'f-pend',
      file_name: 'pending-clip.mp4',
      relative_path: 'z-folder/pending-clip.mp4',
      kind: 'file',
      size_bytes: 3 * GIB,
      status: 'pending',
      worker: '',
      batch_id: '',
      task_ref: '',
      error_message: '',
      updated_at: '2027-01-02T10:00:00Z',
    },
  ],
};

describe('SharedLinkListPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/shared-links') return { items: [SAMPLE_LINK] };
      if (path.startsWith('/shared-links/link-abc')) return { item: SAMPLE_DETAIL };
      if (path.startsWith('/utility/tree')) return { path: '/workspace/arsip', items: [] };
      return {};
    });
    mockPost.mockResolvedValue({ count: 1, worker: 'utama' });
    mockRemove.mockResolvedValue({ deleted: true, link_id: 'link-abc' });
  });

  afterEach(() => {
    cleanup();
  });

  it('renders folders first before files, navigates into folders, filters status, and allows re-downloading completed files', async () => {
    const onqueued = vi.fn();
    render(SharedLinkListPanel, {
      props: {
        workers: [
          { name: 'utama', enabled: true },
          { name: 'worker2', enabled: true },
        ],
        onqueued,
      },
    });

    expect(await screen.findByText('Arsip Besar')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: /Lihat Isi/i }));

    // Folders must appear before files even when folder name ('z-folder') sorts after file ('a-root-file.mp4')
    const names = await screen.findAllByTestId('saved-share-entry-name');
    expect(names.map((el) => el.textContent?.trim())).toEqual(['z-folder', 'a-root-file.mp4']);
    expect(screen.getByText('Sudah di-import')).toBeTruthy();

    // Even completed file has checkbox and can be downloaded again
    const completedCheckbox = screen.getByLabelText('Pilih a-root-file.mp4') as HTMLInputElement;
    expect(completedCheckbox.disabled).toBe(false);

    // Drill down into z-folder
    await fireEvent.click(screen.getByRole('button', { name: 'Buka folder z-folder' }));
    expect(await screen.findByText('failed-clip.mp4')).toBeTruthy();
    expect(screen.getByText('pending-clip.mp4')).toBeTruthy();
    const errorSummary = screen.getByText('Lihat error');
    expect(errorSummary.closest('details')?.open).toBe(false);

    // Filter to failed only
    const statusSelect = screen.getByLabelText('Filter status share tersimpan') as HTMLSelectElement;
    await fireEvent.change(statusSelect, { target: { value: 'failed' } });
    expect(screen.getByText('failed-clip.mp4')).toBeTruthy();
    expect(screen.queryByText('pending-clip.mp4')).toBeNull();

    // Open download modal for failed file and confirm
    await fireEvent.click(screen.getByRole('button', { name: 'Unduh failed-clip.mp4' }));
    expect(await screen.findByRole('dialog')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: /Mulai Unduh ke Worker/i }));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        '/shared-links/link-abc/retry',
        expect.objectContaining({
          worker: 'utama',
          directory: '/workspace/arsip',
          file_keys: ['f-fail'],
        })
      );
    });
    expect(onqueued).toHaveBeenCalledWith({ worker: 'utama', provider: 'terabox', count: 1 });
  });

  it('deletes entry from list without touching workspace files', async () => {
    render(SharedLinkListPanel, {
      props: { workers: [{ name: 'utama', enabled: true }] },
    });

    expect(await screen.findByText('Arsip Besar')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Hapus Arsip Besar' }));

    await waitFor(() => {
      expect(mockRemove).toHaveBeenCalledWith('/shared-links/link-abc');
    });
    expect(screen.queryByText('Arsip Besar')).toBeNull();
    expect(screen.getByRole('status').textContent).toMatch(/tidak disentuh/i);
  });

  it('lazily browses unscanned subfolders via POST /browse and renders cached children', async () => {
    const unscannedDetail = {
      ...SAMPLE_LINK,
      files: [
        {
          file_key: 'dir-99',
          file_name: 'Folder 99',
          relative_path: 'Folder 99',
          kind: 'folder',
          size_bytes: 2 * GIB,
          item_count: 15,
          status: 'pending',
          worker: '',
          batch_id: '',
          task_ref: '',
          error_message: '',
          updated_at: '2027-01-02T10:00:00Z',
        },
      ],
    };
    const afterBrowseDetail = {
      ...SAMPLE_LINK,
      files: [
        { ...unscannedDetail.files[0], task_ref: 'scanned' },
        {
          file_key: 'f-99',
          file_name: 'video99.mp4',
          relative_path: 'Folder 99/video99.mp4',
          kind: 'file',
          size_bytes: 1024 * 1024,
          status: 'pending',
          worker: '',
          batch_id: '',
          task_ref: '',
          error_message: '',
          updated_at: '2027-01-02T12:00:00Z',
        },
      ],
    };
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/shared-links') return { items: [SAMPLE_LINK] };
      if (path.startsWith('/shared-links/link-abc')) return { item: unscannedDetail };
      return {};
    });
    mockPost.mockResolvedValue({ item: afterBrowseDetail });

    render(SharedLinkListPanel, {
      props: { workers: [{ name: 'utama', enabled: true }] },
    });

    expect(await screen.findByText('Arsip Besar')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: /Lihat Isi/i }));
    expect(await screen.findByText('Folder 99')).toBeTruthy();
    expect(screen.getByText('2.0 GiB · 15 item')).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: 'Buka folder Folder 99' }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith('/shared-links/link-abc/browse', {
        folder_key: 'dir-99',
        folder_path: 'Folder 99',
      });
    });
    expect(await screen.findByText('video99.mp4')).toBeTruthy();
  });

  it('auto-hydrates legacy child folders missing size/item_count on open and refreshes current subfolder on Refresh sumber', async () => {
    const pikpakLink = {
      ...SAMPLE_LINK,
      provider: 'pikpak',
      title: 'Root Album',
      url_display: 'https://mypikpak.com/s/demo',
    };
    const legacyDetail = {
      ...pikpakLink,
      files: [
        {
          file_key: 'dir-root',
          file_name: 'Root Album',
          relative_path: 'Root Album',
          kind: 'folder',
          size_bytes: 5 * GIB,
          item_count: 100,
          status: 'pending',
          worker: '',
          batch_id: '',
          task_ref: 'scanned',
          error_message: '',
          updated_at: '2027-01-02T10:00:00Z',
        },
        {
          file_key: 'dir-1',
          file_name: '1',
          relative_path: 'Root Album/1',
          kind: 'folder',
          size_bytes: null,
          item_count: 0,
          status: 'complete',
          worker: '',
          batch_id: '',
          task_ref: 'scanned',
          error_message: '',
          updated_at: '2027-01-02T10:00:00Z',
        },
        {
          file_key: 'dir-2',
          file_name: '2',
          relative_path: 'Root Album/2',
          kind: 'folder',
          size_bytes: null,
          item_count: 0,
          status: 'pending',
          worker: '',
          batch_id: '',
          task_ref: '',
          error_message: '',
          updated_at: '2027-01-02T10:00:00Z',
        },
      ],
    };
    const hydratedDetail = {
      ...pikpakLink,
      files: [
        legacyDetail.files[0],
        { ...legacyDetail.files[1], size_bytes: GIB, item_count: 65 },
        { ...legacyDetail.files[2], size_bytes: 512 * 1024 * 1024, item_count: 25 },
      ],
    };

    mockApi.mockImplementation(async (path: string) => {
      if (path === '/shared-links') return { items: [pikpakLink] };
      if (path.startsWith('/shared-links/link-abc')) return { item: legacyDetail };
      return {};
    });
    mockPost.mockResolvedValue({ item: hydratedDetail });

    render(SharedLinkListPanel, {
      props: { workers: [{ name: 'utama', enabled: true }] },
    });

    expect(await screen.findByText('Root Album')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: /Lihat Isi/i }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Buka folder Root Album' }));

    // Opening a legacy already-scanned folder must auto-browse once to hydrate missing child folder sizes & counts
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith('/shared-links/link-abc/browse', {
        folder_key: 'dir-root',
        folder_path: 'Root Album',
      });
    });
    expect(await screen.findByText('1.0 GiB · 65 item')).toBeTruthy();
    expect(screen.getByText('512 MiB · 25 item')).toBeTruthy();

    // Clicking "Refresh sumber" while inside "Root Album" must refresh the CURRENT folder, not root ''
    mockPost.mockClear();
    await fireEvent.click(screen.getByRole('button', { name: 'Perbarui daftar folder dan ukuran dari sumber' }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith('/shared-links/link-abc/browse', {
        folder_key: 'dir-root',
        folder_path: 'Root Album',
      });
    });
  });
});
