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

const fullAccount = {
  ...account,
  scope: ['files:read', 'files:write', 'files:manage', 'share'],
};

async function openTab(name: RegExp) {
  await fireEvent.click(await screen.findByRole('tab', { name }));
}

describe('PikpakPage', () => {
  beforeEach(() => {
    localStorage.clear();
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
            {
              id: 'dir-1',
              kind: 'drive#folder',
              name: 'Koleksi',
              size: 0,
              modified_time: '2026-12-01T10:00:00Z',
              phase: 'PHASE_TYPE_COMPLETE',
            },
            {
              id: 'file-b',
              kind: 'drive#file',
              name: 'Beta.mkv',
              size: 1024,
              modified_time: '2026-12-02T10:00:00Z',
              phase: 'PHASE_TYPE_COMPLETE',
            },
            {
              id: 'file-a',
              kind: 'drive#file',
              name: 'Alpha.mkv',
              size: 4096,
              modified_time: '2026-12-05T10:00:00Z',
              phase: 'PHASE_TYPE_COMPLETE',
            },
          ],
        });
      }
      if (path === '/pikpak/accounts/pp-user-1/files?parent_id=dir-1') {
        return Promise.resolve({
          account_id: 'pp-user-1',
          parent_id: 'dir-1',
          items: [
            {
              id: 'file-sub',
              kind: 'drive#file',
              name: 'SubEpisode.mp4',
              size: 512,
              modified_time: '2026-12-03T10:00:00Z',
              phase: 'PHASE_TYPE_COMPLETE',
            },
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
        if (path.includes('%2Fworkspace%2Fbiasa')) {
          return Promise.resolve({ path: '/workspace/biasa', items: [] });
        }
        return Promise.resolve({
          path: '/workspace',
          items: [
            { name: 'biasa', path: '/workspace/biasa', kind: 'directory', files: 0, directories: 0 },
            { name: 'berlabel', path: '/workspace/berlabel', kind: 'directory', files: 0, directories: 0 },
          ],
        });
      }
      if (path.startsWith('/pikpak/workers/') && path.endsWith('/batches')) {
        return Promise.resolve({
          items: [
            {
              batch_id: 'batch-1',
              target_dir: '/workspace/aria2',
              total_files: 1,
              total_folders: 0,
              done_tasks: 0,
              total_bytes: 4096,
              completed_bytes: 2048,
              download_speed: 512,
              percent: 50,
              has_active: true,
              pausable_count: 1,
              resumable_count: 0,
              cancellable_count: 1,
              all_terminal: false,
              created_at: 100,
              updated_at: 100,
            },
          ],
        });
      }
      if (path.startsWith('/pikpak/workers/') && path.includes('/tasks')) {
        return Promise.resolve({
          items: [
            {
              task_key: 'pk-1',
              batch_id: 'batch-1',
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
    await openTab(/Akun/);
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
    await openTab(/Akun/);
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
    await openTab(/Akun/);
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
    await openTab(/Akun/);
    expect(await screen.findByText('Perlu token baru')).toBeTruthy();
  });

  it('switches active account, renames label, replaces token, and deletes account', async () => {
    postMock.mockResolvedValue({ item: secondAccount, active_account_id: 'pp-user-2' });
    patchMock.mockResolvedValue({ item: { ...account, label: 'Utama Baru' } });
    putMock.mockResolvedValue({ item: { ...secondAccount, status: 'valid' } });
    removeMock.mockResolvedValue({ deleted: true, id: 'pp-user-2', active_account_id: 'pp-user-1' });

    render(PikpakPage);
    await openTab(/Akun/);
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
    await openTab(/Akun/);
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

  it('opens Worker + folder dialog for single-file download with exact dir + subfolder and shows worker task progress', async () => {
    const baseApi = apiMock.getMockImplementation();
    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...fullAccount, link_check: undefined }, secondAccount],
          active_account_id: 'pp-user-1',
        });
      }
      return baseApi ? baseApi(path) : Promise.resolve({ items: [] });
    });
    postMock.mockResolvedValue({
      accepted: true,
      worker: 'bot.worker1.naufix.space',
      directory: '/workspace/biasa/Film',
      account_id: 'pp-user-1',
      items: [{ task_key: 'pk-2', gid: '0000000000000002', file_name: 'Beta.mkv', status: 'active' }],
    });
    render(PikpakPage);
    expect(await screen.findByText('Beta.mkv')).toBeTruthy();

    // Click download on single file Beta.mkv from Explorer tab
    await fireEvent.click(screen.getByRole('button', { name: 'Unduh Beta.mkv' }));
    const workerSelect = (await screen.findByLabelText('Worker tujuan')) as HTMLSelectElement;
    expect(workerSelect.value).toBe('bot.worker1.naufix.space');
    // Disabled worker option must be disabled
    const disabledOpt = Array.from(workerSelect.options).find(
      (opt) => opt.value === 'bot.worker2.naufix.space'
    );
    expect(disabledOpt?.disabled).toBe(true);

    await fireEvent.click(await screen.findByLabelText('Pilih biasa'));
    await fireEvent.input(screen.getByLabelText('Subfolder baru (opsional)'), {
      target: { value: 'Film' },
    });
    expect(screen.getByTestId('pikpak-aria2-target-dir').textContent?.trim()).toBe(
      '/workspace/biasa/Film'
    );

    await fireEvent.click(screen.getByRole('button', { name: 'Mulai unduhan' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/downloads', {
        worker: 'bot.worker1.naufix.space',
        directory: '/workspace/biasa/Film',
        items: [{ id: 'file-b', kind: 'drive#file', name: 'Beta.mkv', size: 1024 }],
      })
    );

    // Switch to Unduhan Worker tab -> Phase 1 batch summary shows 50% + worker badge, Detail reveals ActiveTask.mkv
    await openTab(/Unduhan Worker/);
    expect((await screen.findAllByText('50%')).length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText('bot.worker1.naufix.space').length).toBeGreaterThanOrEqual(2);
    await fireEvent.click(screen.getByRole('button', { name: 'Detail batch bot.worker1.naufix.space /workspace/aria2' }));
    expect(await screen.findByText('ActiveTask.mkv')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: /Kembali ke Ringkasan/ }));
  });

  it('supports downloading a folder directly and multi-selecting files + folders together', async () => {
    const baseApi = apiMock.getMockImplementation();
    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...fullAccount, link_check: undefined }, secondAccount],
          active_account_id: 'pp-user-1',
        });
      }
      return baseApi ? baseApi(path) : Promise.resolve({ items: [] });
    });
    postMock.mockResolvedValue({
      accepted: true,
      worker: 'bot.worker1.naufix.space',
      directory: '/workspace/biasa',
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
    await fireEvent.click(await screen.findByLabelText('Pilih biasa'));
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai unduhan' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/downloads', {
        worker: 'bot.worker1.naufix.space',
        directory: '/workspace/biasa',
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
      if (path === '/pikpak/workers/bot.worker1.naufix.space/batches') {
        return Promise.resolve({
          items: [
            {
              batch_id: 'b-ctrl',
              target_dir: '/workspace/aria2',
              total_files: 2,
              total_folders: 0,
              done_tasks: 0,
              total_bytes: 6144,
              completed_bytes: 1024,
              download_speed: 256,
              percent: 17,
              has_active: true,
              pausable_count: 1,
              resumable_count: 1,
              cancellable_count: 2,
              all_terminal: false,
              created_at: 100,
              updated_at: 100,
            },
          ],
        });
      }
      if (path === '/pikpak/workers/bot.worker1.naufix.space/tasks?batch_id=b-ctrl') {
        return Promise.resolve({
          items: [
            {
              task_key: 'pk-act',
              batch_id: 'b-ctrl',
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
              batch_id: 'b-ctrl',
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
    await openTab(/Unduhan Worker/);
    await fireEvent.click(
      await screen.findByRole('button', { name: 'Detail batch bot.worker1.naufix.space /workspace/aria2' })
    );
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

  it('renders 2-phase task summary across workers with worker badges and drills down to 1 batch detail', async () => {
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
        return Promise.resolve({
          items: [
            { name: 'bot.worker1.naufix.space', enabled: true },
            { name: 'bot.worker5.naufix.space', enabled: true },
          ],
        });
      }
      if (path === '/pikpak/workers/bot.worker1.naufix.space/batches') {
        return Promise.resolve({
          items: [
            {
              batch_id: 'b-w1',
              account_id: 'pp-user-1',
              account_label: 'Akun Utama',
              target_dir: '/workspace/aria2',
              total_files: 4,
              total_folders: 3,
              done_tasks: 1,
              total_bytes: 4000,
              completed_bytes: 1700,
              download_speed: 100,
              percent: 43,
              has_active: true,
              pausable_count: 2,
              resumable_count: 1,
              cancellable_count: 3,
              all_terminal: false,
              created_at: 200,
              updated_at: 200,
            },
          ],
        });
      }
      if (path === '/pikpak/workers/bot.worker5.naufix.space/batches') {
        return Promise.resolve({
          items: [
            {
              batch_id: 'b-w5',
              target_dir: '/workspace/biasa',
              total_files: 1,
              total_folders: 1,
              done_tasks: 1,
              total_bytes: 500,
              completed_bytes: 500,
              download_speed: 0,
              percent: 100,
              has_active: false,
              pausable_count: 0,
              resumable_count: 0,
              cancellable_count: 0,
              all_terminal: true,
              created_at: 100,
              updated_at: 100,
            },
          ],
        });
      }
      if (path === '/pikpak/workers/bot.worker1.naufix.space/tasks?batch_id=b-w1') {
        return Promise.resolve({
          items: [
            {
              task_key: 'pk-1',
              batch_id: 'b-w1',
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
              batch_id: 'b-w1',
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
              batch_id: 'b-w1',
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
              batch_id: 'b-w1',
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
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });
    postMock.mockResolvedValue({ item: { status: 'paused' }, updated: 2 });

    render(PikpakPage);
    await openTab(/Unduhan Worker/);
    // Phase 1 shows batches from BOTH workers with worker badges, counts, and no inner folder tree yet
    expect(await screen.findByText('/workspace/aria2')).toBeTruthy();
    expect(screen.getByText('/workspace/biasa')).toBeTruthy();
    expect(screen.getAllByText('bot.worker1.naufix.space').length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText('bot.worker5.naufix.space').length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText('Akun Utama').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('4 file · 3 folder')).toBeTruthy();
    expect(screen.getByText('1 file · 1 folder')).toBeTruthy();
    expect(screen.queryByText('Folder A')).toBeNull();

    // Phase 1 batch pause calls the batch endpoint directly
    await fireEvent.click(
      screen.getByRole('button', { name: 'Jeda batch bot.worker1.naufix.space /workspace/aria2' })
    );
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/workers/bot.worker1.naufix.space/batches/pause', {
        batch_id: 'b-w1',
      })
    );

    // Click Detail -> Phase 2 shows ONLY the selected batch (/workspace/aria2), hiding /workspace/biasa
    await fireEvent.click(
      screen.getByRole('button', { name: 'Detail batch bot.worker1.naufix.space /workspace/aria2' })
    );
    expect(await screen.findByText('Folder A')).toBeTruthy();
    expect(screen.queryByText('/workspace/biasa')).toBeNull();
    expect(screen.getByText('2 file · 2 folder')).toBeTruthy();
    expect(screen.queryByText('a1.mp4')).toBeNull();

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

    // Bulk cancel on Folder A prompts confirmation first
    const cancelFolderBtn = screen.getByRole('button', { name: 'Batalkan folder Folder A' }) as HTMLButtonElement;
    await waitFor(() => expect(cancelFolderBtn.disabled).toBe(false));
    await fireEvent.click(cancelFolderBtn);
    expect(confirmSpy).toHaveBeenCalledOnce();
    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith('/pikpak/workers/bot.worker1.naufix.space/tasks/pk-4/cancel');
    });

    // Back to Phase 1 summary
    await fireEvent.click(screen.getByRole('button', { name: /Kembali ke Ringkasan/ }));
    expect(await screen.findByText('/workspace/biasa')).toBeTruthy();
  });

  it('disables write, download, and trash actions without files:manage while explaining scope requirements', async () => {
    render(PikpakPage);
    expect(await screen.findByText('Beta.mkv')).toBeTruthy();
    expect(screen.getByText(/izin baca \(files:read\)/)).toBeTruthy();
    expect((screen.getByRole('button', { name: /Buat Folder/ }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Unduh Beta.mkv' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Ganti nama Beta.mkv' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Pindahkan Beta.mkv' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Hapus ke Trash Beta.mkv' }) as HTMLButtonElement).disabled).toBe(true);

    cleanup();
    const writeOnlyAccount = { ...account, scope: ['files:read', 'files:write'] };
    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...writeOnlyAccount, link_check: undefined }],
          active_account_id: 'pp-user-1',
        });
      }
      if (path === '/pikpak/accounts/pp-user-1/files?parent_id=') {
        return Promise.resolve({
          account_id: 'pp-user-1',
          parent_id: '',
          items: [{ id: 'file-b', kind: 'drive#file', name: 'Beta.mkv', size: 1024, phase: 'PHASE_TYPE_COMPLETE' }],
        });
      }
      if (path === '/workers') return Promise.resolve({ items: [] });
      return Promise.resolve({ items: [] });
    });
    render(PikpakPage);
    expect(await screen.findByText('Beta.mkv')).toBeTruthy();
    expect((screen.getByRole('button', { name: /Buat Folder/ }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('button', { name: 'Unduh Beta.mkv' }) as HTMLButtonElement).disabled).toBe(true);
    await fireEvent.click(screen.getByLabelText('Pilih Beta.mkv'));
    expect((screen.getByRole('button', { name: /Unduh terpilih \(1\)/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('displays auto-trash cleanup status badges across batch cards and detail tasks', async () => {
    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...fullAccount, link_check: undefined }],
          active_account_id: 'pp-user-1',
        });
      }
      if (path.startsWith('/pikpak/accounts/pp-user-1/files')) {
        return Promise.resolve({ account_id: 'pp-user-1', parent_id: '', items: [] });
      }
      if (path === '/workers') {
        return Promise.resolve({ items: [{ name: 'bot.worker1.naufix.space', enabled: true }] });
      }
      if (path === '/pikpak/workers/bot.worker1.naufix.space/batches') {
        return Promise.resolve({
          items: [
            {
              batch_id: 'b-cleaning',
              target_dir: '/workspace/biasa/Cleaning',
              total_files: 1,
              total_folders: 0,
              done_tasks: 1,
              total_bytes: 1024,
              completed_bytes: 1024,
              download_speed: 0,
              percent: 100,
              has_active: true,
              pausable_count: 0,
              resumable_count: 0,
              cancellable_count: 0,
              all_terminal: false,
              cleanup_pending_count: 1,
              cleanup_error_count: 0,
              cleaned_tasks: 0,
              folder_cleanup_status: 'pending',
              created_at: 300,
              updated_at: 300,
            },
            {
              batch_id: 'b-clean-err',
              target_dir: '/workspace/biasa/CleanErr',
              total_files: 1,
              total_folders: 0,
              done_tasks: 1,
              total_bytes: 1024,
              completed_bytes: 1024,
              download_speed: 0,
              percent: 100,
              has_active: false,
              pausable_count: 0,
              resumable_count: 0,
              cancellable_count: 0,
              all_terminal: false,
              cleanup_pending_count: 0,
              cleanup_error_count: 1,
              cleaned_tasks: 0,
              folder_cleanup_status: 'error',
              folder_cleanup_message: 'Gagal memindahkan ke Trash.',
              created_at: 200,
              updated_at: 200,
            },
            {
              batch_id: 'b-clean-captcha',
              target_dir: '/workspace/biasa/CleanCaptcha',
              total_files: 1,
              total_folders: 0,
              done_tasks: 1,
              total_bytes: 1024,
              completed_bytes: 1024,
              download_speed: 0,
              percent: 100,
              has_active: false,
              pausable_count: 0,
              resumable_count: 1,
              cancellable_count: 0,
              all_terminal: false,
              cleanup_pending_count: 0,
              cleanup_error_count: 0,
              cleaned_tasks: 0,
              folder_cleanup_status: 'captcha_blocked',
              folder_cleanup_message: 'Verifikasi captcha PikPak dibutuhkan.',
              created_at: 150,
              updated_at: 150,
            },
            {
              batch_id: 'b-clean-done',
              target_dir: '/workspace/biasa/CleanDone',
              total_files: 1,
              total_folders: 0,
              done_tasks: 1,
              total_bytes: 1024,
              completed_bytes: 1024,
              download_speed: 0,
              percent: 100,
              has_active: false,
              pausable_count: 0,
              resumable_count: 0,
              cancellable_count: 0,
              all_terminal: true,
              cleanup_pending_count: 0,
              cleanup_error_count: 0,
              cleaned_tasks: 1,
              folder_cleanup_status: 'done',
              created_at: 100,
              updated_at: 100,
            },
          ],
        });
      }
      if (path === '/pikpak/workers/bot.worker1.naufix.space/tasks?batch_id=b-clean-captcha') {
        return Promise.resolve({
          items: [
            {
              task_key: 'pk-clean-captcha',
              batch_id: 'b-clean-captcha',
              gid: '0000000000000100',
              account_id: 'pp-user-1',
              file_id: 'f-captcha',
              file_name: 'CaptchaBlocked.mp4',
              relative_dir: '',
              destination: '/workspace/biasa/CleanCaptcha/CaptchaBlocked.mp4',
              expected_size: 1024,
              status: 'complete',
              cleanup_status: 'captcha_blocked',
              cleanup_message: 'Verifikasi captcha PikPak dibutuhkan.',
              reason_code: '',
              reason_message: '',
              captcha_url: '',
              completed_length: 1024,
              total_length: 1024,
              download_speed: 0,
            },
          ],
        });
      }
      if (path === '/pikpak/workers/bot.worker1.naufix.space/tasks?batch_id=b-clean-done') {
        return Promise.resolve({
          items: [
            {
              task_key: 'pk-cleaned',
              batch_id: 'b-clean-done',
              gid: '0000000000000099',
              account_id: 'pp-user-1',
              file_id: 'f-done',
              file_name: 'Cleaned.mp4',
              relative_dir: '',
              destination: '/workspace/biasa/CleanDone/Cleaned.mp4',
              expected_size: 1024,
              status: 'complete',
              cleanup_status: 'done',
              cleanup_message: '',
              reason_code: '',
              reason_message: '',
              captcha_url: '',
              completed_length: 1024,
              total_length: 1024,
              download_speed: 0,
            },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });

    render(PikpakPage);
    await openTab(/Unduhan Worker/);
    expect(await screen.findByText('Membersihkan PikPak…')).toBeTruthy();
    expect(screen.getByText('Gagal hapus di PikPak')).toBeTruthy();
    expect(screen.getByText('Hapus PikPak tertahan captcha')).toBeTruthy();
    expect(screen.getByText('Verifikasi captcha PikPak dibutuhkan.')).toBeTruthy();
    expect(screen.getAllByText('Dihapus ke Trash').length).toBeGreaterThanOrEqual(1);

    await fireEvent.click(
      screen.getByRole('button', { name: 'Detail batch bot.worker1.naufix.space /workspace/biasa/CleanDone' })
    );
    expect(await screen.findByText('Cleaned.mp4')).toBeTruthy();
    expect(screen.getAllByText('Dihapus ke Trash').length).toBeGreaterThanOrEqual(1);

    await fireEvent.click(screen.getByRole('button', { name: /Kembali ke Ringkasan/ }));
    await fireEvent.click(
      screen.getByRole('button', {
        name: 'Detail batch bot.worker1.naufix.space /workspace/biasa/CleanCaptcha',
      })
    );
    expect(await screen.findByText('CaptchaBlocked.mp4')).toBeTruthy();
    expect(screen.getByText('Hapus PikPak tertahan captcha')).toBeTruthy();
    expect(screen.getByText('Verifikasi captcha PikPak dibutuhkan.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Lanjutkan CaptchaBlocked.mp4' })).toBeTruthy();
  });

  it('creates folder, renames, moves via Folder Picker, and trashes selected items for full-access account', async () => {
    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...fullAccount, link_check: undefined }],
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
          ],
        });
      }
      if (path === '/pikpak/accounts/pp-user-1/files?parent_id=dir-1') {
        return Promise.resolve({ account_id: 'pp-user-1', parent_id: 'dir-1', items: [] });
      }
      if (path === '/workers') {
        return Promise.resolve({ items: [] });
      }
      return Promise.resolve({ items: [] });
    });

    postMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts/pp-user-1/folders') {
        return Promise.resolve({ item: { id: 'dir-new', kind: 'drive#folder', name: 'Arsip' } });
      }
      if (path === '/pikpak/accounts/pp-user-1/files/move') {
        return Promise.resolve({ status: 'complete', task_id: 'tm-1', parent_id: 'dir-1', ids: ['file-b'] });
      }
      if (path === '/pikpak/accounts/pp-user-1/files/trash') {
        return Promise.resolve({ status: 'complete', task_id: 'tt-1', ids: ['dir-1', 'file-b'] });
      }
      return Promise.resolve({});
    });
    patchMock.mockResolvedValue({
      item: { id: 'file-b', kind: 'drive#file', name: 'BetaRenamed.mkv' },
    });

    render(PikpakPage);
    expect(await screen.findByText('Beta.mkv')).toBeTruthy();

    // Create folder
    await fireEvent.click(screen.getByRole('button', { name: /Buat Folder/ }));
    await fireEvent.input(screen.getByLabelText('Nama folder baru'), { target: { value: 'Arsip' } });
    const createButtons = screen.getAllByRole('button', { name: 'Buat Folder' });
    await fireEvent.click(createButtons[createButtons.length - 1]);
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/folders', {
        parent_id: '',
        name: 'Arsip',
      })
    );

    // Rename single item
    await fireEvent.click(screen.getByRole('button', { name: 'Ganti nama Beta.mkv' }));
    await fireEvent.input(screen.getByLabelText('Nama baru'), { target: { value: 'BetaRenamed.mkv' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan nama' }));
    await waitFor(() =>
      expect(patchMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/files/file-b', {
        name: 'BetaRenamed.mkv',
      })
    );

    // Move single item into Koleksi via Folder Picker
    await fireEvent.click(screen.getByRole('button', { name: 'Pindahkan Beta.mkv' }));
    const folderInPicker = await screen.findByRole('button', { name: 'Koleksi' });
    await fireEvent.click(folderInPicker);
    await fireEvent.click(screen.getByRole('button', { name: 'Pindahkan ke sini' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/files/move', {
        ids: ['file-b'],
        parent_id: 'dir-1',
      })
    );

    // Multi-select batch trash with confirmation modal
    await fireEvent.click(screen.getByLabelText('Pilih Koleksi'));
    await fireEvent.click(screen.getByLabelText('Pilih Beta.mkv'));
    await fireEvent.click(screen.getByRole('button', { name: /Hapus ke Trash \(2\)/ }));
    await fireEvent.click(screen.getByRole('button', { name: 'Pindahkan ke Trash' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/files/trash', {
        ids: ['dir-1', 'file-b'],
      })
    );
  });

  it('browses PikPak share link with passcode, imports directly to Worker + folder, stays on tab, and jumps to Worker Downloads', async () => {
    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...fullAccount, link_check: undefined }],
          active_account_id: 'pp-user-1',
        });
      }
      if (path === '/pikpak/accounts/pp-user-1/files?parent_id=') {
        return Promise.resolve({
          account_id: 'pp-user-1',
          parent_id: '',
          items: [{ id: 'dir-1', kind: 'drive#folder', name: 'Koleksi', size: 0 }],
        });
      }
      if (path === '/pikpak/accounts/pp-user-1/files?parent_id=dir-1') {
        return Promise.resolve({ account_id: 'pp-user-1', parent_id: 'dir-1', items: [] });
      }
      if (path === '/workers') {
        return Promise.resolve({
          items: [{ name: 'bot.worker1.naufix.space', enabled: true }],
        });
      }
      if (path.startsWith('/utility/tree')) {
        if (path.includes('%2Fworkspace%2Fbiasa')) {
          return Promise.resolve({ path: '/workspace/biasa', items: [] });
        }
        return Promise.resolve({
          path: '/workspace',
          items: [
            { name: 'biasa', path: '/workspace/biasa', kind: 'directory', files: 0, directories: 0 },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });

    postMock.mockImplementation((path: string, body?: Record<string, unknown>) => {
      if (path === '/pikpak/shares/inspect') {
        if (!body?.pass_code && !body?.pass_code_token) {
          return Promise.resolve({
            share_id: 'SH_LOCKED',
            url: 'https://mypikpak.com/s/SH_LOCKED',
            title: 'Share Terkunci',
            owner: 'Owner',
            status: 'PASS_CODE_EMPTY',
            status_text: 'Passcode required',
            needs_pass_code: true,
            file_count: 0,
            parent_id: '',
            pass_code_token: '',
            items: [],
          });
        }
        if (body?.parent_id === 'sh-dir') {
          return Promise.resolve({
            share_id: 'SH_LOCKED',
            url: 'https://mypikpak.com/s/SH_LOCKED',
            title: 'Share Terkunci',
            owner: 'Owner',
            status: 'OK',
            status_text: '',
            needs_pass_code: false,
            file_count: 2,
            parent_id: 'sh-dir',
            pass_code_token: 'pct-ok',
            items: [
              { id: 'sh-old', kind: 'drive#file', name: 'Old.mp4', size: 500, modified_time: '2026-12-01T00:00:00Z' },
              { id: 'sh-new', kind: 'drive#file', name: 'New.mp4', size: 2000, modified_time: '2026-12-06T00:00:00Z' },
            ],
          });
        }
        return Promise.resolve({
          share_id: 'SH_LOCKED',
          url: 'https://mypikpak.com/s/SH_LOCKED',
          title: 'Share Terkunci',
          owner: 'Owner',
          status: 'OK',
          status_text: '',
          needs_pass_code: false,
          file_count: 1,
          parent_id: '',
          pass_code_token: 'pct-ok',
          items: [
            {
              id: 'sh-dir',
              kind: 'drive#folder',
              name: 'Album',
              size: 120 * 1024 * 1024,
              total_count: 13,
              modified_time: '2026-12-05T00:00:00Z',
            },
          ],
        });
      }
      if (path === '/pikpak/accounts/pp-user-1/shares/import') {
        return Promise.resolve({
          accepted: true,
          job_id: 'job-imp-1',
          batch_id: 'batch-imp-1',
          worker: 'bot.worker1.naufix.space',
          directory: '/workspace/biasa',
          count: 1,
        });
      }
      return Promise.resolve({});
    });

    render(PikpakPage);
    await openTab(/Import Share/);

    // Open locked share -> shows passcode alert
    await fireEvent.input(screen.getByLabelText('Link Share PikPak, TeraBox, atau Yandex Disk'), {
      target: { value: 'https://mypikpak.com/s/SH_LOCKED' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/ }));
    expect(await screen.findByText(/dilindungi kode ekstraksi/)).toBeTruthy();

    // Enter passcode and open again
    await fireEvent.input(screen.getByLabelText(/Kode ekstraksi/), { target: { value: '1234' } });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/ }));
    expect(await screen.findByText('Album')).toBeTruthy();
    expect(screen.getByText('120 MiB · 13 item')).toBeTruthy();

    // Drill into share folder Album
    await fireEvent.click(screen.getByRole('button', { name: 'Buka folder share Album' }));
    expect(await screen.findByText('Old.mp4')).toBeTruthy();
    expect(screen.getByText('New.mp4')).toBeTruthy();

    // Sort newest first & search locally without extra API calls
    const postCallsBefore = postMock.mock.calls.length;
    await fireEvent.change(screen.getByLabelText('Urutkan share'), { target: { value: 'modified_desc' } });
    const sorted = screen.getAllByTestId('pikpak-share-entry-name').map((el) => el.textContent?.trim());
    expect(sorted).toEqual(['New.mp4', 'Old.mp4']);

    await fireEvent.input(screen.getByLabelText('Cari nama di folder share'), { target: { value: 'new' } });
    expect(screen.getByText('New.mp4')).toBeTruthy();
    expect(screen.queryByText('Old.mp4')).toBeNull();
    expect(postMock.mock.calls.length).toBe(postCallsBefore);

    // Import & Download New.mp4 -> opens shared Worker + folder modal
    await fireEvent.click(screen.getByRole('button', { name: 'Import & Unduh New.mp4' }));
    await fireEvent.click(await screen.findByLabelText('Pilih biasa'));
    await fireEvent.click(screen.getByRole('button', { name: 'Import & Unduh ke Worker' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/shares/import', {
        share_id: 'SH_LOCKED',
        pass_code_token: 'pct-ok',
        file_ids: ['sh-new'],
        selected_names: ['New.mp4'],
        worker: 'bot.worker1.naufix.space',
        directory: '/workspace/biasa',
      })
    );
    const statusText = await screen.findByText(/Antrean impor & unduhan/);
    const statusBanner = statusText.closest('[role="status"]');
    expect(statusBanner?.textContent).toContain('/workspace/biasa');
    expect(statusBanner?.textContent).toContain('bot.worker1.naufix.space');

    // Quick button switches to Unduhan Worker tab filtered to that worker
    await fireEvent.click(screen.getByRole('button', { name: /Lihat Unduhan Worker/i }));
    expect(await screen.findByText('Tugas Unduhan PikPak')).toBeTruthy();
    const filterSelect = screen.getByLabelText('Filter worker tugas PikPak') as HTMLSelectElement;
    expect(filterSelect.value).toBe('bot.worker1.naufix.space');
  });

  it('shows file summary before Detail and retries failed retryable TeraBox batches', async () => {
    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [
            {
              id: 'pp-user-1',
              label: 'Akun Utama',
              status: 'valid',
              scope: ['files:read', 'files:write', 'files:manage'],
              quota: { limit: '100', usage: '10' },
            },
          ],
          active_account_id: 'pp-user-1',
        });
      }
      if (path === '/workers') {
        return Promise.resolve({ items: [{ name: 'bot.utama.naufix.space', enabled: true }] });
      }
      if (path.startsWith('/pikpak/workers/bot.utama.naufix.space/batches')) {
        return Promise.resolve({
          items: [
            {
              batch_id: 'tb-fail-1',
              job_id: 'job-fail-1',
              account_id: 'terabox',
              account_label: 'TeraBox',
              target_dir: '/workspace/aria2',
              sample_names: ['devi_@coszip.zip'],
              selected_count: 1,
              total_files: 0,
              total_folders: 0,
              done_tasks: 0,
              total_bytes: 0,
              completed_bytes: 0,
              download_speed: 0,
              percent: 0,
              has_active: false,
              pausable_count: 0,
              resumable_count: 0,
              cancellable_count: 0,
              all_terminal: true,
              preparing: false,
              error: 'TeraBox meminta verifikasi tambahan untuk link ini.',
              retryable: true,
              created_at: 2000,
              updated_at: 2000,
            },
            {
              batch_id: 'tb-ok-1',
              job_id: 'job-ok-1',
              account_id: 'terabox',
              account_label: 'TeraBox',
              target_dir: '/workspace/aria2/part2',
              sample_names: ['a.zip', 'b.zip', 'c.zip'],
              selected_count: 5,
              total_files: 5,
              total_folders: 0,
              done_tasks: 4,
              error_count: 1,
              total_bytes: 500,
              completed_bytes: 400,
              download_speed: 0,
              percent: 80,
              has_active: false,
              pausable_count: 0,
              resumable_count: 1,
              cancellable_count: 1,
              all_terminal: false,
              preparing: false,
              error: '',
              retryable: false,
              created_at: 1000,
              updated_at: 1000,
            },
          ],
        });
      }
      if (path.includes('/files')) return Promise.resolve({ items: [] });
      return Promise.resolve({});
    });
    postMock.mockResolvedValue({ accepted: true, job_id: 'job-retry-2', batch_id: 'tb-retry-2' });

    render(PikpakPage);
    await openTab(/Unduhan Worker/);

    const summaries = await screen.findAllByTestId('batch-file-summary');
    expect(summaries.map((el) => el.textContent?.trim())).toEqual([
      'devi_@coszip.zip',
      'a.zip, b.zip, c.zip (+2 lainnya)',
    ]);

    const retryBtn = screen.getByRole('button', {
      name: 'Coba lagi batch bot.utama.naufix.space /workspace/aria2',
    });
    await fireEvent.click(retryBtn);
    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith('/pikpak/jobs/job-fail-1/retry', {});
    });

    const workerRetryBtn = screen.getByRole('button', {
      name: 'Coba lagi batch bot.utama.naufix.space /workspace/aria2/part2',
    }) as HTMLButtonElement;
    await waitFor(() => {
      expect(workerRetryBtn.disabled).toBe(false);
    });
    await fireEvent.click(workerRetryBtn);
    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith('/pikpak/workers/bot.utama.naufix.space/batches/resume', {
        batch_id: 'tb-ok-1',
      });
    });
  });

  it('paginates Tugas Unduhan PikPak batch summaries 10 items per page', async () => {
    const batches = Array.from({ length: 12 }, (_, idx) => ({
      worker: 'bot.worker1.naufix.space',
      batch_id: `batch-${idx + 1}`,
      account_id: 'pp-user-1',
      account_label: 'Utama',
      target_dir: `/workspace/aria2/batch-${idx + 1}`,
      file_names: [`file-${idx + 1}.zip`],
      total_files: 1,
      total_folders: 0,
      done_tasks: 1,
      error_count: 0,
      total_bytes: 1000,
      completed_bytes: 1000,
      download_speed: 0,
      percent: 100,
      has_active: false,
      pausable_count: 0,
      resumable_count: 0,
      cancellable_count: 0,
      all_terminal: true,
      preparing: false,
      error: '',
      retryable: false,
      created_at: 2000 - idx,
      updated_at: 2000 - idx,
    }));

    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({ items: [account], active_account_id: 'pp-user-1' });
      }
      if (path === '/workers') {
        return Promise.resolve({ items: [{ name: 'bot.worker1.naufix.space', enabled: true }] });
      }
      if (path.startsWith('/pikpak/workers/bot.worker1.naufix.space/batches')) {
        return Promise.resolve({ items: batches });
      }
      if (path.includes('/files')) return Promise.resolve({ items: [] });
      return Promise.resolve({});
    });

    render(PikpakPage);
    await openTab(/Unduhan Worker/);

    expect(await screen.findByText('/workspace/aria2/batch-1')).toBeTruthy();
    expect(screen.getByText('/workspace/aria2/batch-10')).toBeTruthy();
    expect(screen.queryByText('/workspace/aria2/batch-11')).toBeNull();
    expect(screen.getByText('Halaman 1 / 2')).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));

    expect(await screen.findByText('/workspace/aria2/batch-11')).toBeTruthy();
    expect(screen.queryByText('/workspace/aria2/batch-1')).toBeNull();
    expect(screen.getByText('Halaman 2 / 2')).toBeTruthy();
  });

  it('standardizes Explorer with pagination, select-page/all-matching, filter preservation, and partial size summary (#220)', async () => {
    const entries = [
      {
        id: 'dir-unknown',
        kind: 'drive#folder' as const,
        name: 'Folder Tanpa Ukuran',
        size: 0,
        modified_time: '2026-12-01T10:00:00Z',
        phase: 'PHASE_TYPE_COMPLETE',
      },
      ...Array.from({ length: 11 }, (_, idx) => ({
        id: `file-${idx + 1}`,
        kind: 'drive#file' as const,
        name: `Video ${String(idx + 1).padStart(2, '0')}.mkv`,
        size: 1024 * 1024, // 1 MiB
        modified_time: '2026-12-02T10:00:00Z',
        phase: 'PHASE_TYPE_COMPLETE',
      })),
    ];

    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...fullAccount, link_check: undefined }],
          active_account_id: 'pp-user-1',
        });
      }
      if (path === '/pikpak/accounts/pp-user-1/files?parent_id=') {
        return Promise.resolve({
          account_id: 'pp-user-1',
          parent_id: '',
          items: entries,
        });
      }
      if (path === '/workers') {
        return Promise.resolve({ items: [{ name: 'bot.worker1.naufix.space', enabled: true }] });
      }
      return Promise.resolve({ items: [] });
    });

    render(PikpakPage);
    expect(await screen.findByText('Folder Tanpa Ukuran')).toBeTruthy();

    // Paginated 10 per page
    expect(screen.getByTestId('pikpak-explorer-pagination')).toBeTruthy();
    expect(screen.getByText('Menampilkan 1–10 dari 12')).toBeTruthy();
    expect(screen.getByText('Hal. 1 / 2')).toBeTruthy();
    expect(screen.queryByText('Video 10.mkv')).toBeNull();

    // Select current page (1 folder with unknown size + 9 files of 1 MiB = 9 MiB+ parsial)
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih halaman ini (10)' }));
    const bar = screen.getByTestId('pikpak-explorer-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('10 item dipilih');
    expect(bar.textContent).toContain('9.0 MiB+ (parsial)');

    // Navigate to page 2 -> selection preserved
    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));
    expect(screen.getByText('Video 10.mkv')).toBeTruthy();
    expect(screen.getByText('Video 11.mkv')).toBeTruthy();
    expect(screen.getByTestId('pikpak-explorer-selection-bar').textContent).toContain('10 item dipilih');

    // Filter to Video 11 -> selection from page 1 still preserved; select all matching adds Video 11
    await fireEvent.input(screen.getByLabelText('Filter nama'), { target: { value: 'Video 11' } });
    expect(screen.getByText('Video 11.mkv')).toBeTruthy();
    expect(screen.queryByText('Video 10.mkv')).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih semua hasil (1)' }));
    expect(screen.getByTestId('pikpak-explorer-selection-bar').textContent).toContain('11 item dipilih');
    expect(screen.getByTestId('pikpak-explorer-selection-bar').textContent).toContain('10 MiB+ (parsial)');
  });

  it('supports Shift-click and pointer-drag block selection in Explorer and submits exact selected items (#220)', async () => {
    const entries = Array.from({ length: 6 }, (_, idx) => ({
      id: `f-${idx + 1}`,
      kind: 'drive#file' as const,
      name: `Episode ${idx + 1}.mkv`,
      size: 2 * 1024 * 1024, // 2 MiB
      modified_time: '2026-12-02T10:00:00Z',
      phase: 'PHASE_TYPE_COMPLETE',
    }));

    apiMock.mockImplementation((path: string) => {
      if (path === '/pikpak/accounts') {
        return Promise.resolve({
          items: [{ ...fullAccount, link_check: undefined }],
          active_account_id: 'pp-user-1',
        });
      }
      if (path === '/pikpak/accounts/pp-user-1/files?parent_id=') {
        return Promise.resolve({ account_id: 'pp-user-1', parent_id: '', items: entries });
      }
      if (path === '/workers') {
        return Promise.resolve({ items: [{ name: 'bot.worker1.naufix.space', enabled: true }] });
      }
      if (path.startsWith('/utility/tree')) {
        return Promise.resolve({
          path: '/workspace',
          items: [{ name: 'biasa', path: '/workspace/biasa', kind: 'directory', files: 0, directories: 0 }],
        });
      }
      return Promise.resolve({ items: [] });
    });
    postMock.mockResolvedValue({
      accepted: true,
      worker: 'bot.worker1.naufix.space',
      directory: '/workspace',
      account_id: 'pp-user-1',
      items: [],
    });

    render(PikpakPage);
    expect(await screen.findByText('Episode 1.mkv')).toBeTruthy();

    // Shift-click range: Episode 1 -> Episode 3
    await fireEvent.click(screen.getByLabelText('Pilih Episode 1.mkv'));
    await fireEvent.click(screen.getByLabelText('Pilih Episode 3.mkv'), { shiftKey: true });
    let bar = screen.getByTestId('pikpak-explorer-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('false');
    expect(bar.textContent).toContain('3 item dipilih');
    expect(bar.textContent).toContain('6.0 MiB');

    // Pointer-drag range: Episode 5 -> Episode 6
    const rows = screen.getAllByTestId('pikpak-explorer-row');
    await fireEvent.pointerDown(rows[4], { button: 0, isPrimary: true, pointerType: 'mouse' });
    await fireEvent.pointerEnter(rows[5]);
    await fireEvent.pointerUp(window);

    bar = screen.getByTestId('pikpak-explorer-selection-bar');
    expect(bar.textContent).toContain('5 item dipilih');
    expect(bar.textContent).toContain('10 MiB');

    // Submit download for the 5 selected items
    await fireEvent.click(screen.getByRole('button', { name: /Unduh terpilih \(5\)/ }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Mulai unduhan' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/pikpak/accounts/pp-user-1/downloads', {
        worker: 'bot.worker1.naufix.space',
        directory: '/workspace',
        items: [
          { id: 'f-1', kind: 'drive#file', name: 'Episode 1.mkv', size: 2 * 1024 * 1024 },
          { id: 'f-2', kind: 'drive#file', name: 'Episode 2.mkv', size: 2 * 1024 * 1024 },
          { id: 'f-3', kind: 'drive#file', name: 'Episode 3.mkv', size: 2 * 1024 * 1024 },
          { id: 'f-5', kind: 'drive#file', name: 'Episode 5.mkv', size: 2 * 1024 * 1024 },
          { id: 'f-6', kind: 'drive#file', name: 'Episode 6.mkv', size: 2 * 1024 * 1024 },
        ],
      })
    );
  });
});
