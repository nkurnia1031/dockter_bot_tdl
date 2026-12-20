import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiMock = vi.fn();
const getMock = vi.fn().mockResolvedValue({ account_id: 'pp-1', parent_id: '', items: [] });
const postMock = vi.fn();
const putMock = vi.fn().mockResolvedValue({ configured: true, needs_replacement: false });
const removeMock = vi.fn().mockResolvedValue({ configured: false, needs_replacement: false });

vi.mock('$lib/api', () => ({
  api: (...args: unknown[]) => apiMock(...args),
  get: (...args: unknown[]) => getMock(...args),
  post: (...args: unknown[]) => postMock(...args),
  put: (...args: unknown[]) => putMock(...args),
  remove: (...args: unknown[]) => removeMock(...args),
}));

import PikpakShareImportPanel from './PikpakShareImportPanel.svelte';

function makeShareEntries(count: number) {
  return Array.from({ length: count }, (_, idx) => ({
    id: `sh-${idx + 1}`,
    kind: 'drive#file' as const,
    name: `Video ${idx + 1}.mp4`,
    size: 1024 * 1024, // 1 MiB each
    modified_time: '2026-12-06T00:00:00Z',
  }));
}

const activeAccount = {
  id: 'pp-1',
  label: 'Akun Utama',
  status: 'valid',
  scope: ['files:read', 'files:write', 'files:manage'],
};

const workers = [
  { name: 'bot.worker1.naufix.space', enabled: true },
  { name: 'bot.worker2.naufix.space', enabled: false },
];

describe('PikpakShareImportPanel split-screen UX', () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    apiMock.mockImplementation((path: string) => {
      if (path.startsWith('/utility/tree')) {
        if (path.includes('%2Fworkspace%2Fbiasa')) {
          return Promise.resolve({
            path: '/workspace/biasa',
            items: [],
          });
        }
        return Promise.resolve({
          path: '/workspace',
          items: [
            { name: 'biasa', path: '/workspace/biasa', kind: 'directory', files: 0, directories: 0 },
          ],
        });
      }
      return Promise.resolve({ account_id: 'pp-1', parent_id: '', items: [] });
    });
    postMock.mockImplementation((path: string) => {
      if (path === '/pikpak/shares/inspect') {
        return Promise.resolve({
          share_id: 'SH_MANY',
          url: 'https://mypikpak.com/s/SH_MANY',
          title: 'Koleksi Besar',
          owner: 'Owner',
          status: 'OK',
          status_text: '',
          needs_pass_code: false,
          file_count: 25,
          parent_id: '',
          pass_code_token: 'pct-many',
          items: makeShareEntries(25),
        });
      }
      if (path === '/pikpak/accounts/pp-1/shares/import') {
        return Promise.resolve({
          accepted: true,
          job_id: 'job-1',
          batch_id: 'batch-1',
          worker: 'bot.worker1.naufix.space',
          directory: '/workspace/biasa/Hasil',
          count: 25,
        });
      }
      if (path === '/pikpak/shares/terabox/downloads') {
        return Promise.resolve({
          accepted: true,
          job_id: 'tb-job-1',
          batch_id: 'tb-batch-1',
          worker: 'bot.worker1.naufix.space',
          directory: '/workspace',
          count: 2,
        });
      }
      return Promise.resolve({});
    });
  });

  async function openSampleShare(
    accountOverride = activeAccount,
    extraProps: Record<string, unknown> = {}
  ) {
    render(PikpakShareImportPanel, {
      props: { activeAccount: accountOverride, workers, ...extraProps },
    });
    await fireEvent.input(screen.getByLabelText('Link Share PikPak, TeraBox, atau Yandex Disk'), {
      target: { value: 'https://mypikpak.com/s/SH_MANY' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/ }));
    await screen.findByText('Video 1.mp4');
  }

  it('collapses URL form into a thin header with Ganti link button once share loads', async () => {
    await openSampleShare();

    expect(screen.queryByLabelText('Link Share PikPak, TeraBox, atau Yandex Disk')).toBeNull();
    const changeBtn = screen.getByRole('button', { name: /Ganti link/i });
    expect(changeBtn).toBeTruthy();

    await fireEvent.click(changeBtn);
    expect(screen.getByLabelText('Link Share PikPak, TeraBox, atau Yandex Disk')).toBeTruthy();
  });

  it('detects a TeraBox share, browses a nested folder, and supports multi-select', async () => {
    postMock.mockImplementation((path: string, body?: { parent_id?: string }) => {
      if (path === '/pikpak/shares/inspect') {
        if (body?.parent_id === '/Folder') {
          return Promise.resolve({
            provider: 'terabox',
            share_id: '1TB_SHARE',
            url: 'https://www.terabox.com/s/1TB_SHARE',
            title: 'Koleksi TeraBox',
            owner: '',
            status: 'OK',
            needs_pass_code: false,
            file_count: 2,
            parent_id: '/Folder',
            items: [
              { id: 'fs-a', kind: 'drive#file', name: 'Satu.mp4', size: 100, path: '/Folder/Satu.mp4' },
              { id: 'fs-b', kind: 'drive#file', name: 'Dua.mp4', size: 200, path: '/Folder/Dua.mp4' },
            ],
          });
        }
        return Promise.resolve({
          provider: 'terabox',
          share_id: '1TB_SHARE',
          url: 'https://www.terabox.com/s/1TB_SHARE',
          title: 'Koleksi TeraBox',
          owner: '',
          status: 'OK',
          needs_pass_code: false,
          file_count: 2,
          parent_id: '',
          items: [
            { id: 'fs-folder', kind: 'drive#folder', name: 'Folder', size: 0, path: '/Folder' },
          ],
        });
      }
      return Promise.resolve({});
    });

    render(PikpakShareImportPanel, { props: { activeAccount, workers } });
    await fireEvent.input(screen.getByLabelText('Link Share PikPak, TeraBox, atau Yandex Disk'), {
      target: { value: 'https://terabox.com/s/1TB_SHARE' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/ }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Buka folder share Folder' }));
    await screen.findByText('Satu.mp4');
    expect(postMock).toHaveBeenLastCalledWith('/pikpak/shares/inspect', {
      url: 'https://www.terabox.com/s/1TB_SHARE',
      pass_code: '',
      parent_id: '/Folder',
      pass_code_token: '',
    });

    await fireEvent.click(screen.getByLabelText('Pilih share Satu.mp4'));
    await fireEvent.click(screen.getByLabelText('Pilih share Dua.mp4'));
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('2 item dipilih');
    await fireEvent.click(screen.getByRole('button', { name: /Unduh terpilih \(2\)/ }));
    expect(await screen.findByText(/diunduh langsung ke Workspace worker/)).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Import & Unduh ke Worker' }));
    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith('/pikpak/shares/terabox/downloads', {
        share_id: '1TB_SHARE',
        share_url: 'https://www.terabox.com/s/1TB_SHARE',
        pass_code: '',
        selections: [
          { id: 'fs-a', kind: 'drive#file', name: 'Satu.mp4', size: 100, path: '/Folder/Satu.mp4' },
          { id: 'fs-b', kind: 'drive#file', name: 'Dua.mp4', size: 200, path: '/Folder/Dua.mp4' },
        ],
        worker: 'bot.worker1.naufix.space',
        directory: '/workspace',
        include_share_root: false,
      });
    });
  });

  it('marks the TeraBox session for replacement after the Gateway rejects it', async () => {
    postMock.mockRejectedValue(
      Object.assign(new Error('Cookie TeraBox sudah kedaluwarsa.'), {
        code: 'TERABOX_SESSION_INVALID',
      })
    );
    render(PikpakShareImportPanel, { props: { activeAccount, workers } });
    await fireEvent.input(screen.getByLabelText('Link Share PikPak, TeraBox, atau Yandex Disk'), {
      target: { value: 'https://terabox.com/s/1TB_SHARE' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/ }));

    await screen.findByText('Perlu diganti');
    expect(screen.getByRole('alert').textContent).toContain('kedaluwarsa');
  });

  it('renders pagination above the list, supports Jump to Page with clamping, and resets on filter or sort', async () => {
    await openSampleShare();

    const pager = screen.getByTestId('pikpak-share-pagination');
    const list = screen.getByTestId('pikpak-share-list');
    expect(Boolean(pager.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(
      true
    );

    // Page 1 shows 1..10
    expect(screen.getAllByTestId('pikpak-share-entry-name')).toHaveLength(10);
    expect(screen.getByText('Menampilkan 1–10 dari 25')).toBeTruthy();
    expect(screen.getByText('Hal. 1 / 3')).toBeTruthy();
    expect(screen.queryByText('Video 11.mp4')).toBeNull();

    // Jump directly to Page 2
    const jumpInput = screen.getByLabelText('Lompat ke halaman') as HTMLInputElement;
    await fireEvent.input(jumpInput, { target: { value: '2' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Lompat' }));
    expect(screen.getAllByTestId('pikpak-share-entry-name')).toHaveLength(10);
    expect(screen.getByText('Video 11.mp4')).toBeTruthy();
    expect(screen.getByText('Menampilkan 11–20 dari 25')).toBeTruthy();
    expect(screen.getByText('Hal. 2 / 3')).toBeTruthy();

    // Out-of-range page 99 clamps to Page 3
    await fireEvent.input(jumpInput, { target: { value: '99' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Lompat' }));
    expect(screen.getAllByTestId('pikpak-share-entry-name')).toHaveLength(5);
    expect(screen.getByText('Video 25.mp4')).toBeTruthy();
    expect(screen.getByText('Menampilkan 21–25 dari 25')).toBeTruthy();

    // Changing sort resets back to page 1
    await fireEvent.change(screen.getByLabelText('Urutkan share'), {
      target: { value: 'name_desc' },
    });
    expect(screen.getByText('Hal. 1 / 3')).toBeTruthy();
    expect(screen.getByText('Video 25.mp4')).toBeTruthy();

    // Go to page 2 then filter -> resets back to page 1
    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));
    expect(screen.getByText('Hal. 2 / 3')).toBeTruthy();
    await fireEvent.input(screen.getByLabelText('Cari nama di folder share'), {
      target: { value: 'Video 2' },
    });
    expect(screen.getByText('Hal. 1 / 1')).toBeTruthy();
  });

  it('disables Import & Unduh and warns when account lacks files:manage', async () => {
    const noManageAccount = {
      id: 'pp-1',
      label: 'Write Only',
      status: 'valid',
      scope: ['files:read', 'files:write', 'share'],
    };
    await openSampleShare(noManageAccount);

    expect(screen.getAllByText(/files:manage/).length).toBeGreaterThanOrEqual(1);
    const rowBtn = screen.getByRole('button', { name: 'Import & Unduh Video 1.mp4' }) as HTMLButtonElement;
    expect(rowBtn.disabled).toBe(true);
  });

  it('opens Worker + folder modal directly, posts to shares/import with exact dir, stays on panel, and offers Lihat Unduhan Worker', async () => {
    const onviewdownloads = vi.fn();
    const onqueued = vi.fn();
    await openSampleShare(activeAccount, { onviewdownloads, onqueued });

    // Shift+Click from Video 2 to Video 5 selects 2, 3, 4, 5
    await fireEvent.click(screen.getByLabelText('Pilih share Video 2.mp4'));
    await fireEvent.click(screen.getByLabelText('Pilih share Video 5.mp4'), { shiftKey: true });

    const stickyBar = screen.getByTestId('pikpak-share-sticky-bar');
    expect(stickyBar.textContent).toContain('4 item dipilih');
    expect(stickyBar.textContent).toContain('4.0 MiB');

    // Navigate to page 2 -> selection persists!
    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('4 item dipilih');

    // Drag-select on page 2 across rows 11 and 12
    const rows = screen.getAllByTestId('pikpak-share-row');
    await fireEvent.pointerDown(rows[0], { button: 0 });
    await fireEvent.pointerEnter(rows[1]);
    await fireEvent.pointerUp(window);
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('6 item dipilih');

    // Clear selection & select all 25 items
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    expect(screen.queryByTestId('pikpak-share-sticky-bar')).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: /Pilih halaman ini \(10\)/ }));
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('10 item dipilih');
    await fireEvent.click(screen.getByRole('button', { name: /Pilih semua hasil \(25\)/ }));
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('25 item dipilih');

    // Open shared Worker + folder modal (NOT PikPak Drive folder picker)
    await fireEvent.click(screen.getByRole('button', { name: /Import & Unduh terpilih \(25\)/ }));
    expect(await screen.findByText('biasa')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Import ke sini' })).toBeNull();

    // Select /workspace/biasa + subfolder Hasil -> live preview shows /workspace/biasa/Hasil
    await fireEvent.click(screen.getByLabelText('Pilih biasa'));
    await fireEvent.input(screen.getByLabelText('Subfolder baru (opsional)'), {
      target: { value: 'Hasil' },
    });
    expect(screen.getByTestId('pikpak-aria2-target-dir').textContent?.trim()).toBe(
      '/workspace/biasa/Hasil'
    );

    await fireEvent.click(screen.getByRole('button', { name: 'Import & Unduh ke Worker' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith(
        '/pikpak/accounts/pp-1/shares/import',
        expect.objectContaining({
          share_id: 'SH_MANY',
          pass_code_token: 'pct-many',
          file_ids: expect.arrayContaining(['sh-1', 'sh-11', 'sh-25']),
          selected_names: expect.arrayContaining(['Video 1.mp4']),
          worker: 'bot.worker1.naufix.space',
          directory: '/workspace/biasa/Hasil',
        })
      )
    );

    // Selection cleared, stayed on Share panel, banner + Lihat Unduhan Worker action rendered
    expect(screen.queryByTestId('pikpak-share-sticky-bar')).toBeNull();
    expect(onqueued).toHaveBeenCalledTimes(1);
    const viewBtn = await screen.findByRole('button', { name: /Lihat Unduhan Worker/i });
    const statusBanner = screen
      .getAllByRole('status')
      .find((element) => element.textContent?.includes('/workspace/biasa/Hasil'));
    expect(statusBanner?.textContent).toContain('/workspace/biasa/Hasil');
    await fireEvent.click(viewBtn);
    expect(onviewdownloads).toHaveBeenCalledWith('bot.worker1.naufix.space');
  });

  it('closes Worker + folder modal cleanly via Batal and X buttons', async () => {
    await openSampleShare();

    await fireEvent.click(screen.getByLabelText('Pilih share Video 1.mp4'));
    await fireEvent.click(screen.getByRole('button', { name: /Import & Unduh terpilih \(1\)/ }));
    await screen.findByText('biasa');

    await fireEvent.click(screen.getByRole('button', { name: 'Batal' }));
    expect(screen.queryByRole('dialog')).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: /Import & Unduh terpilih \(1\)/ }));
    await screen.findByText('biasa');
    await fireEvent.click(screen.getByRole('button', { name: 'Tutup dialog unduhan PikPak' }));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('navigates into a clicked workspace folder without immediately submitting a download to /workspace', async () => {
    await openSampleShare();

    await fireEvent.click(screen.getByRole('button', { name: 'Import & Unduh Video 1.mp4' }));
    const folderLabel = await screen.findByText('biasa');
    const folderButton = folderLabel.closest('button');
    expect(folderButton).toBeTruthy();

    postMock.mockClear();
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih' }));
    await fireEvent.click(folderButton!);

    // Clicking the folder must only browse into /workspace/biasa, NOT trigger shares/import
    await waitFor(() =>
      expect(screen.getByTestId('pikpak-aria2-target-dir').textContent?.trim()).toBe('/workspace/biasa')
    );
    expect(postMock).not.toHaveBeenCalled();

    // Only clicking the confirm button submits the import to /workspace/biasa
    await fireEvent.click(screen.getByRole('button', { name: 'Import & Unduh ke Worker' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith(
        '/pikpak/accounts/pp-1/shares/import',
        expect.objectContaining({
          worker: 'bot.worker1.naufix.space',
          directory: '/workspace/biasa',
        })
      )
    );
  });

  it('shows Sudah di-import and Partial badges from succeeded share_import status', async () => {
    postMock.mockImplementation(async (path: string, body?: unknown) => {
      if (path === '/pikpak/shares/inspect') {
        const parentId = (body as { parent_id?: string } | undefined)?.parent_id || '';
        if (parentId === 'folder-partial') {
          return {
            share_id: 'sh-badges',
            title: 'Folder Partial',
            items: [
              { id: 'f-done', name: 'done.mkv', kind: 'drive#file', size: 100 },
              { id: 'f-todo', name: 'todo.mkv', kind: 'drive#file', size: 200 },
            ],
          };
        }
        return {
          share_id: 'sh-badges',
          title: 'Root Share',
          items: [
            { id: 'folder-partial', name: 'Folder Partial', kind: 'drive#folder', size: 0 },
            { id: 'folder-full', name: 'Folder Full', kind: 'drive#folder', size: 0 },
            { id: 'f-root-done', name: 'root-done.mkv', kind: 'drive#file', size: 50 },
          ],
        };
      }
      return {};
    });
    const prevApiImpl = apiMock.getMockImplementation();
    apiMock.mockImplementation(async (path: string, ...rest: unknown[]) => {
      if (path === '/pikpak/shares/sh-badges/import-status') {
        return { share_id: 'sh-badges', imported_file_ids: ['folder-full', 'f-root-done', 'f-done'] };
      }
      return prevApiImpl ? prevApiImpl(path, ...rest) : { items: [] };
    });

    render(PikpakShareImportPanel, {
      props: {
        workers,
      },
    });

    await fireEvent.input(screen.getByPlaceholderText(/https:\/\/mypikpak\.com\/s\//i), {
      target: { value: 'https://mypikpak.com/s/sh-badges' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/i }));

    await screen.findByText('Folder Full');
    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith('/pikpak/shares/sh-badges/import-status');
      expect(screen.getAllByText('Sudah di-import').length).toBeGreaterThanOrEqual(2);
    });

    // Open Folder Partial to populate its children, then navigate back to Root Share
    await fireEvent.click(screen.getByRole('button', { name: 'Buka folder share Folder Partial' }));
    await screen.findByText('done.mkv');
    await fireEvent.click(screen.getByRole('button', { name: 'Root Share' }));
    await screen.findByText('Folder Partial');
    expect(screen.getByText('Partial')).toBeTruthy();
  });

  it('supports historical imported_names fallback and shows Partial on single root wrapper folder', async () => {
    postMock.mockImplementation(async (path: string, body?: unknown) => {
      if (path === '/pikpak/shares/inspect') {
        const parentId = (body as { parent_id?: string } | undefined)?.parent_id || '';
        if (parentId === 'wrapper-root') {
          return {
            share_id: 'sh-legacy',
            title: 'Wrapper Folder',
            items: [
              { id: 'f-150', name: '150', kind: 'drive#folder', size: 0 },
              { id: 'f-151', name: '151', kind: 'drive#folder', size: 0 },
            ],
          };
        }
        return {
          share_id: 'sh-legacy',
          title: 'Root Legacy Share',
          items: [
            { id: 'wrapper-root', name: 'Wrapper Folder', kind: 'drive#folder', size: 0 },
          ],
        };
      }
      return {};
    });
    const prevApiImpl = apiMock.getMockImplementation();
    apiMock.mockImplementation(async (path: string, ...rest: unknown[]) => {
      if (path === '/pikpak/shares/sh-legacy/import-status') {
        return { share_id: 'sh-legacy', imported_file_ids: [], imported_names: ['150'] };
      }
      return prevApiImpl ? prevApiImpl(path, ...rest) : { items: [] };
    });

    render(PikpakShareImportPanel, {
      props: {
        workers,
      },
    });

    await fireEvent.input(screen.getByPlaceholderText(/https:\/\/mypikpak\.com\/s\//i), {
      target: { value: 'https://mypikpak.com/s/sh-legacy' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/i }));

    await screen.findByText('Wrapper Folder');
    await waitFor(() => {
      expect(screen.getByText('Partial')).toBeTruthy();
    });

    await fireEvent.click(screen.getByRole('button', { name: 'Buka folder share Wrapper Folder' }));
    await screen.findByText('150');
    await waitFor(() => {
      expect(screen.getByText('Sudah di-import')).toBeTruthy();
    });

    // Switching to another share clears prior badge state even through a passcode prompt
    postMock.mockImplementation(async (path: string, body?: unknown) => {
      if (path === '/pikpak/shares/inspect') {
        const req = (body as { url?: string; parent_id?: string; pass_code?: string } | undefined) || {};
        if (req.url?.includes('sh-other') && !req.pass_code) {
          return { share_id: 'sh-other', needs_pass_code: true, status: 'PASS_CODE_EMPTY' };
        }
        if (req.url?.includes('sh-other') && req.parent_id === 'empty-wrap') {
          return { share_id: 'sh-other', title: 'Empty Wrapper', items: [] };
        }
        return {
          share_id: 'sh-other',
          title: 'Other Share',
          items: [{ id: 'empty-wrap', name: 'Empty Wrapper', kind: 'drive#folder', size: 0 }],
        };
      }
      return {};
    });
    apiMock.mockImplementation(async (path: string, ...rest: unknown[]) => {
      if (path === '/pikpak/shares/sh-other/import-status') {
        return { share_id: 'sh-other', imported_file_ids: ['150'], imported_names: [] };
      }
      return prevApiImpl ? prevApiImpl(path, ...rest) : { items: [] };
    });

    await fireEvent.click(screen.getByRole('button', { name: /Ganti link/i }));
    await fireEvent.input(screen.getByPlaceholderText(/https:\/\/mypikpak\.com\/s\//i), {
      target: { value: 'https://mypikpak.com/s/sh-other' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/i }));
    await screen.findByText(/dilindungi kode ekstraksi/i);
    expect(screen.queryByText('Partial')).toBeNull();
    expect(screen.queryByText('Sudah di-import')).toBeNull();
    await fireEvent.input(screen.getByLabelText(/Kode ekstraksi/i), {
      target: { value: '1234' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/i }));
    await screen.findByText('Empty Wrapper');
    // Open the empty folder and return to root; empty opened folder must not be marked Partial
    await fireEvent.click(screen.getByRole('button', { name: 'Buka folder share Empty Wrapper' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Other Share' }));
    await screen.findByText('Empty Wrapper');
    expect(screen.queryByText('Partial')).toBeNull();
    expect(screen.queryByText('Sudah di-import')).toBeNull();
  });

  it('shows TeraBox queued banner without mentioning PikPak staging Trash', async () => {
    postMock.mockImplementation(async (path: string) => {
      if (path === '/pikpak/shares/inspect') {
        return {
          provider: 'terabox',
          share_id: '1TeraShare',
          title: 'Tera Share',
          items: [{ id: '99', name: 'movie.mkv', kind: 'drive#file', path: '/movie.mkv', size: 1024 }],
        };
      }
      if (path === '/pikpak/terabox/downloads') {
        return {
          job_id: 'tb-job-1',
          batch_id: 'tb-batch-1',
          worker: 'bot.worker1.naufix.space',
          directory: '/workspace/biasa',
          count: 1,
        };
      }
      return {};
    });

    render(PikpakShareImportPanel, { props: { workers } });
    await fireEvent.input(screen.getByPlaceholderText(/https:\/\/mypikpak\.com\/s\//i), {
      target: { value: 'https://www.terabox.com/s/1TeraShare' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/i }));
    await screen.findByText('movie.mkv');
    await fireEvent.click(screen.getByRole('button', { name: 'Unduh movie.mkv dari TeraBox' }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Import & Unduh ke Worker' }));

    await screen.findByText(/Antrean unduhan TeraBox/i);
    expect(screen.queryByText(/folder staging PikPak/i)).toBeNull();
  });

  it('marks combined selection size as partial when unknown-size folders are selected and preserves selection across search/filter/sort', async () => {
    postMock.mockImplementation(async (path: string) => {
      if (path === '/pikpak/shares/inspect') {
        return {
          share_id: 'SH_PARTIAL',
          url: 'https://mypikpak.com/s/SH_PARTIAL',
          title: 'Mixed Share',
          owner: 'Owner',
          status: 'OK',
          status_text: '',
          needs_pass_code: false,
          file_count: 3,
          parent_id: '',
          pass_code_token: 'pct-partial',
          items: [
            { id: 'dir-unknown', kind: 'drive#folder', name: 'UnknownFolder', size: 0 },
            { id: 'f-10', kind: 'drive#file', name: 'ClipA.mp4', size: 10 * 1024 * 1024 },
            { id: 'f-20', kind: 'drive#file', name: 'ClipB.mp4', size: 20 * 1024 * 1024 },
          ],
        };
      }
      return {};
    });

    render(PikpakShareImportPanel, { props: { activeAccount, workers } });
    await fireEvent.input(screen.getByLabelText('Link Share PikPak, TeraBox, atau Yandex Disk'), {
      target: { value: 'https://mypikpak.com/s/SH_PARTIAL' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/ }));
    await screen.findByText('UnknownFolder');

    await fireEvent.click(screen.getByLabelText('Pilih share UnknownFolder'));
    await fireEvent.click(screen.getByLabelText('Pilih share ClipA.mp4'));

    const stickyBar = screen.getByTestId('pikpak-share-sticky-bar');
    expect(stickyBar.getAttribute('data-partial')).toBe('true');
    expect(stickyBar.textContent).toContain('2 item dipilih');
    expect(stickyBar.textContent).toContain('10 MiB+ (parsial)');

    // Search narrows visible rows to ClipB.mp4, yet the 2 selected items stay preserved
    await fireEvent.input(screen.getByLabelText('Cari nama di folder share'), {
      target: { value: 'ClipB' },
    });
    expect(screen.queryByText('ClipA.mp4')).toBeNull();
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('2 item dipilih');

    // Change sort -> still preserved
    await fireEvent.change(screen.getByLabelText('Urutkan share'), {
      target: { value: 'name_desc' },
    });
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('2 item dipilih');
  });

  it('shows Dalam job badge prioritized over Sudah di-import, updates optimistically on submit, and resets on share/passcode change', async () => {
    postMock.mockImplementation(async (path: string, body?: unknown) => {
      if (path === '/pikpak/shares/inspect') {
        const req = body as { url?: string; parent_id?: string } | undefined;
        if (req?.url?.includes('sh-locked')) {
          return {
            share_id: 'sh-locked',
            provider: 'pikpak',
            needs_pass_code: true,
            status: 'PASS_CODE_REQUIRED',
            items: [],
          };
        }
        if (req?.parent_id === 'folder-partial-active') {
          return {
            share_id: 'sh-active',
            provider: 'pikpak',
            title: 'Folder Partial Active',
            items: [
              { id: 'f-child-active', name: 'child-active.mkv', kind: 'drive#file', size: 100 },
              { id: 'f-child-idle', name: 'child-idle.mkv', kind: 'drive#file', size: 200 },
            ],
          };
        }
        return {
          share_id: 'sh-active',
          provider: 'pikpak',
          title: 'Active Share',
          items: [
            { id: 'folder-partial-active', name: 'Folder Partial Active', kind: 'drive#folder', size: 0 },
            { id: 'f-both', name: 'both.mkv', kind: 'drive#file', size: 50 },
            { id: 'f-done-only', name: 'done-only.mkv', kind: 'drive#file', size: 60 },
            { id: 'f-retry', name: 'retry.mkv', kind: 'drive#file', size: 70 },
          ],
        };
      }
      if (path === '/pikpak/accounts/acc-1/shares/import') {
        return {
          accepted: true,
          job_id: 'job-opt-1',
          batch_id: 'batch-opt-1',
          worker: 'bot.worker1.naufix.space',
          directory: '/workspace/berlabel',
          count: 1,
          file_ids: ['f-retry'],
          selected_names: ['retry.mkv'],
        };
      }
      return {};
    });

    const prevApiImpl = apiMock.getMockImplementation();
    apiMock.mockImplementation(async (path: string, ...rest: unknown[]) => {
      if (path === '/pikpak/shares/sh-active/import-status') {
        return {
          share_id: 'sh-active',
          imported_file_ids: ['f-both', 'f-done-only'],
          active_file_ids: ['f-both', 'f-child-active'],
        };
      }
      return prevApiImpl ? prevApiImpl(path, ...rest) : { items: [] };
    });

    render(PikpakShareImportPanel, {
      props: { activeAccount, workers },
    });

    await fireEvent.input(screen.getByPlaceholderText(/https:\/\/mypikpak\.com\/s\//i), {
      target: { value: 'https://mypikpak.com/s/sh-active' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/i }));

    await screen.findByText('both.mkv');
    // f-both has both imported and active -> Dalam job wins; f-done-only -> Sudah di-import
    await waitFor(() => {
      expect(screen.getAllByText('Dalam job').length).toBe(1);
      expect(screen.getAllByText('Sudah di-import').length).toBe(1);
    });

    // Open Folder Partial Active to populate children, then return to Root -> Dalam job · Partial
    await fireEvent.click(screen.getByRole('button', { name: 'Buka folder share Folder Partial Active' }));
    await screen.findByText('child-active.mkv');
    await fireEvent.click(screen.getByRole('button', { name: 'Active Share' }));
    await screen.findByText('Folder Partial Active');
    expect(screen.getByText('Dalam job · Partial')).toBeTruthy();

    // Submit retry.mkv -> immediately becomes Dalam job optimistically
    await fireEvent.click(screen.getByRole('button', { name: 'Import & Unduh retry.mkv' }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Import & Unduh ke Worker' }));
    await waitFor(() => {
      expect(screen.getAllByText('Dalam job').length).toBe(2);
    });

    // Opening passcode-gated share clears active/imported badges
    await fireEvent.click(screen.getByRole('button', { name: /Ganti link/i }));
    await fireEvent.input(screen.getByPlaceholderText(/https:\/\/mypikpak\.com\/s\//i), {
      target: { value: 'https://mypikpak.com/s/sh-locked' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/i }));
    await screen.findByText(/dilindungi kode ekstraksi/i);
    expect(screen.queryByText('Dalam job')).toBeNull();
    expect(screen.queryByText('Sudah di-import')).toBeNull();
  });
});
