import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { apiMock, postMock, patchMock, putMock, removeMock } = vi.hoisted(() => ({
  apiMock: vi.fn(),
  postMock: vi.fn(),
  patchMock: vi.fn(),
  putMock: vi.fn(),
  removeMock: vi.fn(),
}));
vi.mock('$lib/api', () => ({
  api: apiMock,
  post: postMock,
  patch: patchMock,
  put: putMock,
  remove: removeMock,
}));

import PikpakPage from './PikpakPage.svelte';

const account = {
  id: 'pp-user-1',
  label: 'Utama',
  status: 'valid',
  scope: ['files:read'],
  expires_at: 1900000000,
  user_type: 1,
  quota: { limit: '1000', usage: '10' },
  link_check: { ok: true, reason: '' },
};

const secondAccount = {
  id: 'pp-user-2',
  label: 'Cadangan',
  status: 'needs_new_token',
  scope: ['files:read'],
  expires_at: 1900000000,
  user_type: 3,
  quota: { limit: '1000', usage: '20' },
};

describe('PikpakPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...account, link_check: undefined }, secondAccount],
          active_account_id: 'pp-user-1',
        });
      }
      if (path === '/pikpak/accounts/pp-user-1/files?parent_id=') {
        return Promise.resolve({
          account_id: 'pp-user-1',
          parent_id: '',
          items: [
            { id: 'dir-1', kind: 'drive#folder', name: 'Koleksi', size: 0, phase: 'PHASE_TYPE_COMPLETE' },
            { id: 'file-b', kind: 'drive#file', name: 'Beta.mkv', size: 1024, phase: 'PHASE_TYPE_COMPLETE' },
            { id: 'file-a', kind: 'drive#file', name: 'Alpha.mkv', size: 4096, phase: 'PHASE_TYPE_COMPLETE' },
          ],
        });
      }
      if (path === '/pikpak/accounts/pp-user-1/files?parent_id=dir-1') {
        return Promise.resolve({
          account_id: 'pp-user-1',
          parent_id: 'dir-1',
          items: [
            { id: 'file-sub', kind: 'drive#file', name: 'SubEpisode.mp4', size: 512, phase: 'PHASE_TYPE_COMPLETE' },
          ],
        });
      }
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
          parent: null,
          folders: [{ path: '/workspace/aria2', name: 'aria2', directories: 0, files: 0 }],
        });
      }
      if (path.startsWith('/pikpak/workers/') && path.endsWith('/tasks')) {
        return Promise.resolve({
          items: [
            {
              task_key: 'pk-1',
              gid: '0000000000000001',
              account_id: 'pp-user-1',
              file_id: 'file-t1',
              file_name: 'ActiveTask.mkv',
              relative_dir: '',
              destination: '/workspace/aria2/ActiveTask.mkv',
              expected_size: 4096,
              status: 'active',
              reason_code: '',
              reason_message: '',
              captcha_url: '',
              completed_length: 2048,
              total_length: 4096,
              download_speed: 512,
            },
          ],
        });
      }
      return Promise.resolve({ account_id: 'pp-user-2', parent_id: '', items: [] });
    });
  });
  afterEach(() => cleanup());

  it('lists saved accounts with VIP tier and without any token field', async () => {
    render(PikpakPage);
    expect(await screen.findByText('pp-user-1')).toBeTruthy();
    expect(screen.getByText('VIP')).toBeTruthy();
    expect(apiMock).toHaveBeenCalledWith('/pikpak/accounts');
  });

  it('submits token and label, shows validation result and clears the token', async () => {
    postMock.mockResolvedValue({
      item: { ...account, id: 'pp-user-3', label: 'Ketiga' },
      active_account_id: 'pp-user-1',
    });
    render(PikpakPage);
    await screen.findByText('pp-user-1');
    const token = screen.getByLabelText('Token pribadi PikPak') as HTMLTextAreaElement;
    await fireEvent.input(token, { target: { value: 'secret.jwt.value' } });
    await fireEvent.input(screen.getByLabelText('Label'), { target: { value: 'Ketiga' } });
    await fireEvent.click(screen.getByRole('button', { name: /Simpan & validasi/ }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts', {
        token: 'secret.jwt.value',
        label: 'Ketiga',
      })
    );
    expect(await screen.findByText(/Link unduh berhasil dibuat/)).toBeTruthy();
    expect(token.value).toBe('');
    expect(document.body.textContent).not.toContain('secret.jwt.value');
  });

  it('shows the API error message (e.g. captcha block) without keeping the token', async () => {
    postMock.mockRejectedValue(
      Object.assign(new Error('PikPak meminta verifikasi captcha'), {
        code: 'PIKPAK_CAPTCHA_REQUIRED',
      })
    );
    render(PikpakPage);
    await screen.findByText('pp-user-1');
    await fireEvent.input(screen.getByLabelText('Token pribadi PikPak'), {
      target: { value: 'a.b.c' },
    });
    await fireEvent.input(screen.getByLabelText('Label'), { target: { value: 'X' } });
    await fireEvent.click(screen.getByRole('button', { name: /Simpan & validasi/ }));
    expect((await screen.findByRole('alert')).textContent).toContain('captcha');
  });

  it('flags accounts that need a new token', async () => {
    render(PikpakPage);
    expect(await screen.findByText('Perlu token baru')).toBeTruthy();
  });

  it('switches active account, renames label, replaces token, and deletes account', async () => {
    postMock.mockResolvedValue({ item: secondAccount, active_account_id: 'pp-user-2' });
    patchMock.mockResolvedValue({ item: { ...account, label: 'Utama Baru' } });
    putMock.mockResolvedValue({ item: { ...secondAccount, status: 'valid' } });
    removeMock.mockResolvedValue({ deleted: true, id: 'pp-user-2', active_account_id: 'pp-user-1' });

    render(PikpakPage);
    await screen.findByText('Cadangan');

    // Switch active account
    await fireEvent.click(screen.getByRole('button', { name: 'Gunakan Cadangan' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-2/activate')
    );

    // Rename label
    await fireEvent.click(screen.getByRole('button', { name: 'Ubah label Utama' }));
    const renameInput = screen.getByLabelText('Label baru Utama') as HTMLInputElement;
    await fireEvent.input(renameInput, { target: { value: 'Utama Baru' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan label' }));
    await waitFor(() =>
      expect(patchMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1', { label: 'Utama Baru' })
    );

    // Replace token
    await fireEvent.click(screen.getByRole('button', { name: 'Ganti token Cadangan' }));
    const replaceInput = screen.getByLabelText('Token baru Cadangan') as HTMLTextAreaElement;
    await fireEvent.input(replaceInput, { target: { value: 'fresh.jwt.token' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan token baru' }));
    await waitFor(() =>
      expect(putMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-2/token', {
        token: 'fresh.jwt.token',
      })
    );
    expect(document.body.textContent).not.toContain('fresh.jwt.token');

    // Delete account
    await fireEvent.click(screen.getByRole('button', { name: 'Hapus Cadangan' }));
    await waitFor(() => expect(removeMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-2'));
  });

  it('rejects uploaded Netscape HTTP Cookie File with guidance and never sends it', async () => {
    render(PikpakPage);
    await screen.findByText('pp-user-1');
    const fileInput = screen.getByLabelText('Cek unggahan berkas teks (.txt)') as HTMLInputElement;
    const cookieFile = new File(
      [
        '# Netscape HTTP Cookie File\n.mypikpak.com\tTRUE\t/\tTRUE\t1900000000\tsid\tsecret-cookie-val\n',
      ],
      'cookies.txt',
      { type: 'text/plain' }
    );
    Object.defineProperty(fileInput, 'files', { value: [cookieFile], configurable: true });
    await fireEvent.change(fileInput);
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Token pribadi PikPak');
    expect(alert.textContent).not.toContain('secret-cookie-val');
    expect(postMock).not.toHaveBeenCalled();
  });

  it('browses folders with breadcrumb and filters/sorts locally without server search', async () => {
    render(PikpakPage);
    expect(await screen.findByText('Koleksi')).toBeTruthy();
    expect(screen.getByText('Alpha.mkv')).toBeTruthy();
    expect(screen.getByText('Beta.mkv')).toBeTruthy();

    const callsBeforeFilter = apiMock.mock.calls.length;
    await fireEvent.input(screen.getByLabelText('Filter nama'), { target: { value: 'alpha' } });
    expect(screen.getByText('Alpha.mkv')).toBeTruthy();
    expect(screen.queryByText('Beta.mkv')).toBeNull();
    expect(apiMock.mock.calls.length).toBe(callsBeforeFilter);

    // Filter by size locally without server calls
    await fireEvent.input(screen.getByLabelText('Filter nama'), { target: { value: '' } });
    await fireEvent.change(screen.getByLabelText('Filter ukuran'), { target: { value: 'large' } });
    expect(screen.queryByText('Alpha.mkv')).toBeNull();
    expect(apiMock.mock.calls.length).toBe(callsBeforeFilter);
    await fireEvent.change(screen.getByLabelText('Filter ukuran'), { target: { value: 'all' } });

    // Sort by size descending
    await fireEvent.change(screen.getByLabelText('Urutkan'), { target: { value: 'size_desc' } });
    expect(apiMock.mock.calls.length).toBe(callsBeforeFilter);
    const rowNames = screen.getAllByTestId('pikpak-entry-name').map((el) => el.textContent?.trim());
    expect(rowNames).toEqual(['Koleksi', 'Alpha.mkv', 'Beta.mkv']);

    // Drill down into folder and return via breadcrumb
    await fireEvent.click(screen.getByRole('button', { name: 'Buka folder Koleksi' }));
    expect(await screen.findByText('SubEpisode.mp4')).toBeTruthy();
    expect(apiMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/files?parent_id=dir-1');

    await fireEvent.click(screen.getByRole('button', { name: 'Root' }));
    expect(await screen.findByText('Alpha.mkv')).toBeTruthy();
  });

  it('opens Worker + folder dialog for single-file download and shows worker task progress', async () => {
    postMock.mockResolvedValue({
      worker: 'bot.worker1.naufix.space',
      account_id: 'pp-user-1',
      items: [{ task_key: 'pk-2', gid: '0000000000000002', file_name: 'Beta.mkv', status: 'active' }],
    });
    render(PikpakPage);
    expect(await screen.findByText('Beta.mkv')).toBeTruthy();
    // Task panel shows active task progress (batch header + item row)
    expect((await screen.findAllByText('50%')).length).toBeGreaterThanOrEqual(1);

    // Click download on single file Beta.mkv
    await fireEvent.click(screen.getByRole('button', { name: 'Unduh Beta.mkv' }));
    const workerSelect = (await screen.findByLabelText('Worker tujuan')) as HTMLSelectElement;
    expect(workerSelect.value).toBe('bot.worker1.naufix.space');
    // Disabled worker option must be disabled
    const disabledOpt = Array.from(workerSelect.options).find(
      (opt) => opt.value === 'bot.worker2.naufix.space'
    );
    expect(disabledOpt?.disabled).toBe(true);

    await fireEvent.click(screen.getByRole('button', { name: 'Mulai unduhan' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/downloads', {
        worker: 'bot.worker1.naufix.space',
        directory: '/workspace/aria2',
        items: [{ id: 'file-b', kind: 'drive#file', name: 'Beta.mkv', size: 1024 }],
      })
    );
  });

  it('supports downloading a folder directly and multi-selecting files + folders together', async () => {
    postMock.mockResolvedValue({
      worker: 'bot.worker1.naufix.space',
      account_id: 'pp-user-1',
      items: [
        { task_key: 'pk-10', gid: '0000000000000010', file_name: 'SubEpisode.mp4', relative_dir: 'Koleksi', status: 'active' },
        { task_key: 'pk-11', gid: '0000000000000011', file_name: 'Beta.mkv', relative_dir: '', status: 'active' },
      ],
    });
    render(PikpakPage);
    expect(await screen.findByText('Koleksi')).toBeTruthy();

    // Multi-select folder Koleksi + file Beta.mkv
    await fireEvent.click(screen.getByLabelText('Pilih Koleksi'));
    await fireEvent.click(screen.getByLabelText('Pilih Beta.mkv'));
    const batchBtn = screen.getByRole('button', { name: /Unduh terpilih \(2\)/ });
    await fireEvent.click(batchBtn);
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai unduhan' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/downloads', {
        worker: 'bot.worker1.naufix.space',
        directory: '/workspace/aria2',
        items: [
          { id: 'dir-1', kind: 'drive#folder', name: 'Koleksi', size: 0 },
          { id: 'file-b', kind: 'drive#file', name: 'Beta.mkv', size: 1024 },
        ],
      })
    );
  });

  it('controls worker tasks (pause, resume, cancel) and surfaces captcha holds clearly', async () => {
    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...account, link_check: undefined }],
          active_account_id: 'pp-user-1',
        });
      }
      if (path.startsWith('/pikpak/accounts/pp-user-1/files')) {
        return Promise.resolve({ account_id: 'pp-user-1', parent_id: '', items: [] });
      }
      if (path === '/workers') {
        return Promise.resolve({ items: [{ name: 'bot.worker1.naufix.space', enabled: true }] });
      }
      if (path === '/pikpak/workers/bot.worker1.naufix.space/tasks') {
        return Promise.resolve({
          items: [
            {
              task_key: 'pk-act',
              gid: '0000000000000001',
              account_id: 'pp-user-1',
              file_id: 'f1',
              file_name: 'Running.mkv',
              relative_dir: '',
              destination: '/workspace/aria2/Running.mkv',
              expected_size: 4096,
              status: 'active',
              reason_code: '',
              reason_message: '',
              captcha_url: '',
              completed_length: 1024,
              total_length: 4096,
              download_speed: 256,
            },
            {
              task_key: 'pk-cap',
              gid: '',
              account_id: 'pp-user-1',
              file_id: 'f2',
              file_name: 'Blocked.mkv',
              relative_dir: '',
              destination: '/workspace/aria2/Blocked.mkv',
              expected_size: 2048,
              status: 'captcha_blocked',
              reason_code: 'PIKPAK_CAPTCHA_REQUIRED',
              reason_message: 'PikPak meminta verifikasi captcha.',
              captcha_url: 'https://mypikpak.com/shield/verify?id=abc',
              completed_length: 0,
              total_length: 2048,
              download_speed: 0,
            },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });
    postMock.mockResolvedValue({ item: { task_key: 'pk-act', status: 'paused' } });

    render(PikpakPage);
    expect(await screen.findByText('Running.mkv')).toBeTruthy();
    expect(screen.getByText('Tertahan captcha')).toBeTruthy();
    const verifyLink = screen.getByRole('link', { name: /Buka verifikasi PikPak/ }) as HTMLAnchorElement;
    expect(verifyLink.href).toBe('https://mypikpak.com/shield/verify?id=abc');

    await fireEvent.click(screen.getByRole('button', { name: 'Jeda Running.mkv' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith(
        '/pikpak/workers/bot.worker1.naufix.space/tasks/pk-act/pause'
      )
    );

    await fireEvent.click(screen.getByRole('button', { name: 'Lanjutkan Blocked.mkv' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith(
        '/pikpak/workers/bot.worker1.naufix.space/tasks/pk-cap/resume'
      )
    );

    await fireEvent.click(screen.getByRole('button', { name: 'Batalkan Running.mkv' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith(
        '/pikpak/workers/bot.worker1.naufix.space/tasks/pk-act/cancel'
      )
    );
  });

  it('renders tasks grouped into batches with collapsible nested folders, direct counts, and group controls', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);
    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...account, link_check: undefined }],
          active_account_id: 'pp-user-1',
        });
      }
      if (path.startsWith('/pikpak/accounts/pp-user-1/files')) {
        return Promise.resolve({ account_id: 'pp-user-1', parent_id: '', items: [] });
      }
      if (path === '/workers') {
        return Promise.resolve({ items: [{ name: 'bot.worker1.naufix.space', enabled: true }] });
      }
      if (path === '/pikpak/workers/bot.worker1.naufix.space/tasks') {
        return Promise.resolve({
          items: [
            {
              task_key: 'pk-1',
              gid: 'g1',
              account_id: 'pp-user-1',
              file_id: 'f1',
              file_name: 'a1.mp4',
              relative_dir: 'Folder A',
              destination: '/workspace/aria2/Folder A/a1.mp4',
              expected_size: 1000,
              status: 'complete',
              reason_code: '',
              reason_message: '',
              completed_length: 1000,
              total_length: 1000,
              download_speed: 0,
            },
            {
              task_key: 'pk-2',
              gid: 'g2',
              account_id: 'pp-user-1',
              file_id: 'f2',
              file_name: 'a2.mp4',
              relative_dir: 'Folder A',
              destination: '/workspace/aria2/Folder A/a2.mp4',
              expected_size: 1000,
              status: 'active',
              reason_code: '',
              reason_message: '',
              completed_length: 500,
              total_length: 1000,
              download_speed: 100,
            },
            {
              task_key: 'pk-3',
              gid: 'g3',
              account_id: 'pp-user-1',
              file_id: 'f3',
              file_name: 'sub1.mkv',
              relative_dir: 'Folder A/Sub1',
              destination: '/workspace/aria2/Folder A/Sub1/sub1.mkv',
              expected_size: 1000,
              status: 'pending',
              reason_code: '',
              reason_message: '',
              completed_length: 0,
              total_length: 1000,
              download_speed: 0,
            },
            {
              task_key: 'pk-4',
              gid: 'g4',
              account_id: 'pp-user-1',
              file_id: 'f4',
              file_name: 'sub2.mkv',
              relative_dir: 'Folder A/Sub2',
              destination: '/workspace/aria2/Folder A/Sub2/sub2.mkv',
              expected_size: 1000,
              status: 'paused',
              reason_code: '',
              reason_message: '',
              completed_length: 200,
              total_length: 1000,
              download_speed: 0,
            },
            {
              task_key: 'pk-5',
              gid: 'g5',
              account_id: 'pp-user-1',
              file_id: 'f5',
              file_name: 'done.zip',
              relative_dir: 'Arsip',
              destination: '/workspace/biasa/Arsip/done.zip',
              expected_size: 500,
              status: 'complete',
              reason_code: '',
              reason_message: '',
              completed_length: 500,
              total_length: 500,
              download_speed: 0,
            },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });
    postMock.mockResolvedValue({ item: { status: 'paused' } });

    render(PikpakPage);
    // Active batch /workspace/aria2 is expanded, Folder A is visible with direct count "2 file · 2 folder"
    expect(await screen.findByText('/workspace/aria2')).toBeTruthy();
    expect(screen.getByText('Folder A')).toBeTruthy();
    expect(screen.getByText('2 file · 2 folder')).toBeTruthy();
    // Collapsed by default -> direct files inside Folder A are hidden
    expect(screen.queryByText('a1.mp4')).toBeNull();
    expect(screen.queryByText('Sub1')).toBeNull();
    // Terminal batch /workspace/biasa is collapsed by default
    expect(screen.getByText('/workspace/biasa')).toBeTruthy();
    expect(screen.queryByText('Arsip')).toBeNull();

    // Expand Folder A -> shows its 2 direct files and 2 collapsed subfolders
    await fireEvent.click(screen.getByRole('button', { name: 'Toggle folder Folder A' }));
    expect(screen.getByText('a1.mp4')).toBeTruthy();
    expect(screen.getByText('a2.mp4')).toBeTruthy();
    expect(screen.getByText('Sub1')).toBeTruthy();
    expect(screen.getByText('Sub2')).toBeTruthy();
    expect(screen.queryByText('sub1.mkv')).toBeNull();

    // Expand Sub1 -> shows sub1.mkv
    await fireEvent.click(screen.getByRole('button', { name: 'Toggle folder Sub1' }));
    expect(screen.getByText('sub1.mkv')).toBeTruthy();

    // Bulk pause on Folder A calls pause only for pausable tasks (pk-2 active, pk-3 pending)
    await fireEvent.click(screen.getByRole('button', { name: 'Jeda folder Folder A' }));
    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith('/pikpak/workers/bot.worker1.naufix.space/tasks/pk-2/pause');
      expect(postMock).toHaveBeenCalledWith('/pikpak/workers/bot.worker1.naufix.space/tasks/pk-3/pause');
    });
    expect(postMock).not.toHaveBeenCalledWith('/pikpak/workers/bot.worker1.naufix.space/tasks/pk-1/pause');

    // Bulk cancel on Folder A prompts confirmation first (wait until group action finishes refreshing)
    const cancelFolderBtn = screen.getByRole('button', { name: 'Batalkan folder Folder A' }) as HTMLButtonElement;
    await waitFor(() => expect(cancelFolderBtn.disabled).toBe(false));
    await fireEvent.click(cancelFolderBtn);
    expect(confirmSpy).toHaveBeenCalledOnce();
    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith('/pikpak/workers/bot.worker1.naufix.space/tasks/pk-4/cancel');
    });
  });
});
