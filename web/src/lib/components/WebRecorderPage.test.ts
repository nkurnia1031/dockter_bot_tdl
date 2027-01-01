import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const mockApi = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({ api: mockApi }));

import WebRecorderPage from './WebRecorderPage.svelte';

function makeJob(overrides: Record<string, unknown> = {}) {
  return {
    id: 'abc123',
    url: 'https://example.com/video-1',
    output_subdir: 'web-recordings',
    use_tor: true,
    has_cookies: true,
    state: 'recording',
    title: 'Episode 1',
    current_time: 65,
    duration: 394,
    percent: 16.5,
    width: 1280,
    height: 720,
    size_bytes: 5_242_880,
    output_file: '',
    filename: '',
    stopped_by: '',
    message: 'Merekam 1280x720...',
    error: '',
    created_at: '2027-01-01T13:00:00Z',
    updated_at: '2027-01-01T13:01:05Z',
    ...overrides,
  };
}

describe('WebRecorderPage', () => {
  beforeEach(() => {
    mockApi.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('renders offline status, empty list, and activity link when recorder service is unavailable', async () => {
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/web-recorder/status') {
        return { available: false, tor_ready: false, active_jobs: 0, jobs: [] };
      }
      if (path === '/workers') {
        return { items: [{ name: 'local', enabled: true, selected: true }] };
      }
      return { path: '/workspace', items: [] };
    });

    render(WebRecorderPage);

    expect(await screen.findByText('Recorder Offline')).toBeTruthy();
    expect(screen.getByText('Belum ada job rekaman.')).toBeTruthy();
    const activityLinks = screen.getAllByRole('link', { name: /Lihat di Aktivitas/i });
    expect(activityLinks[0].getAttribute('href')).toBe('/activity/');
    expect(mockApi).toHaveBeenCalledWith('/web-recorder/status');
  });

  it('completes the 2-step wizard flow with WorkspaceExplorer folder picker and submits job payload', async () => {
    const changedListener = vi.fn();
    window.addEventListener('tme3:web-recorder-changed', changedListener);

    mockApi.mockImplementation(async (path: string) => {
      if (path === '/web-recorder/status') {
        return {
          available: true,
          tor_ready: true,
          active_jobs: 0,
          jobs: [],
        };
      }
      if (path === '/workers') {
        return {
          items: [
            { name: 'local', enabled: true, selected: true },
            { name: 'worker2', enabled: true, selected: false },
          ],
        };
      }
      if (path.startsWith('/utility/tree')) {
        return {
          path: '/workspace',
          items: [
            { name: 'koleksi', path: '/workspace/koleksi', kind: 'directory' },
          ],
        };
      }
      if (path === '/web-recorder/jobs') {
        return { job: { id: 'def456', state: 'queued' } };
      }
      return {};
    });

    try {
      render(WebRecorderPage);
      expect(await screen.findByText('Recorder Aktif')).toBeTruthy();
      expect(screen.getByText('Tor Siap')).toBeTruthy();

      const nextBtn = screen.getByRole('button', { name: /Lanjut: Folder Output/i }) as HTMLButtonElement;
      expect(nextBtn.disabled).toBe(true);

      // Step 1: URL, cookie, Tor toggle, and advanced options
      await fireEvent.input(screen.getByLabelText('URL Halaman Video (1 URL per baris)'), {
        target: { value: 'https://example.com/video-2' },
      });
      await fireEvent.input(screen.getByLabelText(/Cookie Sesi Opsional/i), {
        target: { value: 'sid=xyz' },
      });
      await fireEvent.click(screen.getByRole('button', { name: /Opsi lanjutan/i }));
      await fireEvent.input(screen.getByLabelText('Nama file opsional'), {
        target: { value: 'ep02.mp4' },
      });
      await fireEvent.input(screen.getByLabelText('Stall timeout (detik)'), {
        target: { value: '45' },
      });
      await fireEvent.input(screen.getByLabelText('Durasi maks (detik)'), {
        target: { value: '1800' },
      });

      expect(nextBtn.disabled).toBe(false);
      await fireEvent.click(nextBtn);

      // Step 2: WorkspaceExplorer folder picker + subfolder input
      const folderRadio = await screen.findByRole('radio', { name: /koleksi/i });
      await fireEvent.click(folderRadio);

      const subdirInput = screen.getByLabelText(/Subfolder Output/i) as HTMLInputElement;
      await waitFor(() => expect(subdirInput.value).toBe('koleksi'));
      expect(screen.getByText('/workspace/koleksi')).toBeTruthy();

      await fireEvent.click(screen.getByRole('button', { name: /Mulai Rekam/i }));
      await waitFor(() => {
        expect(mockApi).toHaveBeenCalledWith(
          '/web-recorder/jobs',
          expect.objectContaining({
            method: 'POST',
            body: JSON.stringify({
              url: 'https://example.com/video-2',
              output_subdir: 'koleksi',
              use_tor: true,
              cookies: 'sid=xyz',
              filename: 'ep02.mp4',
              stall_timeout_sec: 45,
              max_duration_sec: 1800,
            }),
          })
        );
      });
      expect(changedListener).toHaveBeenCalledTimes(1);
      // Cookie input is cleared from state after successful submit
      const cookieInputAfter = (await screen.findByLabelText(/Cookie Sesi Opsional/i)) as HTMLInputElement;
      expect(cookieInputAfter.value).toBe('');
    } finally {
      window.removeEventListener('tme3:web-recorder-changed', changedListener);
    }
  });

  it('calls onSubmitted and dispatches tme3:web-recorder-changed in embedded mode without standalone job list', async () => {
    const onSubmitted = vi.fn();
    const changedListener = vi.fn();
    window.addEventListener('tme3:web-recorder-changed', changedListener);

    mockApi.mockImplementation(async (path: string) => {
      if (path === '/web-recorder/status') {
        return { available: true, tor_ready: false, active_jobs: 0, jobs: [makeJob()] };
      }
      if (path === '/workers') {
        return { items: [{ name: 'local', enabled: true, selected: true }] };
      }
      if (path.startsWith('/utility/tree')) {
        return { path: '/workspace', items: [] };
      }
      if (path === '/web-recorder/jobs') {
        return { job: { id: 'emb1', state: 'queued' } };
      }
      return {};
    });

    try {
      render(WebRecorderPage, { props: { embedded: true, onSubmitted } });
      expect(await screen.findByText('Recorder Aktif')).toBeTruthy();
      expect(screen.getByText('Tor Nonaktif')).toBeTruthy();
      expect(screen.queryByRole('heading', { name: 'Web Recorder', level: 1 })).toBeNull();
      expect(screen.queryByText(/Daftar Job Rekaman/i)).toBeNull();

      await fireEvent.input(screen.getByLabelText('URL Halaman Video (1 URL per baris)'), {
        target: { value: 'https://example.com/embedded-video' },
      });
      await fireEvent.click(screen.getByRole('button', { name: /Lanjut: Folder Output/i }));
      await fireEvent.click(await screen.findByRole('button', { name: /Mulai Rekam/i }));

      await waitFor(() => {
        expect(onSubmitted).toHaveBeenCalledWith({
          message: '1 job rekaman ditambahkan ke antrean.',
        });
      });
      expect(changedListener).toHaveBeenCalledTimes(1);
    } finally {
      window.removeEventListener('tme3:web-recorder-changed', changedListener);
    }
  });

  it('supports standalone Stop (cancel), Retry, and Hapus (delete) job actions', async () => {
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/web-recorder/status') {
        return {
          available: true,
          tor_ready: true,
          active_jobs: 1,
          jobs: [
            makeJob({ id: 'active-1', title: 'Episode Aktif', state: 'recording' }),
            makeJob({
              id: 'failed-2',
              title: 'Episode Gagal',
              state: 'failed',
              percent: 42,
              error: 'Stream stalled',
            }),
          ],
        };
      }
      if (path === '/workers') {
        return { items: [{ name: 'local', enabled: true, selected: true }] };
      }
      return {};
    });

    render(WebRecorderPage);
    expect(await screen.findByText('Episode Aktif')).toBeTruthy();
    expect(screen.getByText('Episode Gagal')).toBeTruthy();
    expect(screen.getAllByText('Resolusi: 1280x720').length).toBeGreaterThan(0);

    await fireEvent.click(screen.getByRole('button', { name: /Stop/i }));
    await waitFor(() => {
      expect(mockApi).toHaveBeenCalledWith('/web-recorder/jobs/active-1/cancel', {
        method: 'POST',
        body: '{}',
      });
    });

    await fireEvent.click(screen.getByRole('button', { name: /Retry/i }));
    await waitFor(() => {
      expect(mockApi).toHaveBeenCalledWith('/web-recorder/jobs/failed-2/retry', {
        method: 'POST',
        body: '{}',
      });
    });

    await fireEvent.click(screen.getByRole('button', { name: /Hapus/i }));
    await waitFor(() => {
      expect(mockApi).toHaveBeenCalledWith('/web-recorder/jobs/failed-2', {
        method: 'DELETE',
      });
    });
  });

  it('pins WorkspaceExplorer to workspace_worker instead of profile-selected remote worker', async () => {
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/web-recorder/status') {
        return {
          available: true,
          tor_ready: true,
          active_jobs: 0,
          workspace_worker: 'bot.utama.naufix.space',
          jobs: [],
        };
      }
      if (path === '/workers') {
        return {
          items: [
            { name: 'bot.worker3.naufix.space', enabled: true, selected: true },
            { name: 'bot.utama.naufix.space', enabled: true, selected: false },
          ],
        };
      }
      if (path.startsWith('/utility/tree')) {
        return {
          path: '/workspace',
          items: [{ name: 'web-recordings', path: '/workspace/web-recordings', kind: 'directory' }],
        };
      }
      return {};
    });

    render(WebRecorderPage);
    expect(await screen.findByText('Recorder Aktif')).toBeTruthy();

    await fireEvent.input(screen.getByLabelText('URL Halaman Video (1 URL per baris)'), {
      target: { value: 'https://example.com/video-3' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Lanjut: Folder Output/i }));

    await waitFor(() => {
      expect(mockApi).toHaveBeenCalledWith(
        '/utility/tree?path=%2Fworkspace&worker=bot.utama.naufix.space'
      );
    });
    expect(screen.getByText('Host: bot.utama.naufix.space')).toBeTruthy();
  });
});
