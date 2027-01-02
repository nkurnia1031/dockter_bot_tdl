import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { apiMock, postMock, putMock } = vi.hoisted(() => ({
  apiMock: vi.fn(),
  postMock: vi.fn(),
  putMock: vi.fn(),
}));

vi.mock('$lib/api', () => ({
  api: apiMock,
  patch: vi.fn(),
  post: postMock,
  put: putMock,
  remove: vi.fn(),
}));

vi.mock('$lib/session.svelte', () => ({
  session: {
    current: { actor: { profile: 'default' } },
    chooseWorker: vi.fn(),
  },
}));

import WorkersPage from './WorkersPage.svelte';

const workerSettings = {
  worker: 'remote-tts',
  worker_api_token_configured: true,
  job_stall_timeout_seconds: 600,
  tdl_export_stall_timeout_seconds: 300,
  tdl_download_stall_timeout_seconds: 300,
  tdl_upload_stall_timeout_seconds: 1800,
  storage_profile: 'default',
  storage_profile_available: true,
  available_storage_profiles: ['default'],
  tts_helper_urls: ['http://tts-1', 'http://tts-2', 'http://tts-3'],
  tts_part_retries: 4,
  tts_retry_base_seconds: 2,
  tts_newnym_after_retries: 3,
};

function setupApi() {
  apiMock.mockImplementation(async (path: string) => {
    if (path === '/workers') return { items: [{ name: 'remote-tts', url: 'http://worker', enabled: true }] };
    if (path.endsWith('/settings')) return workerSettings;
    if (path.endsWith('/tts/health')) {
      return {
        worker: 'remote-tts',
        ready: false,
        helpers_ready: false,
        profile_session_ready: true,
        helpers: [
          { slot: 1, status: 'ready', bootstrap_percent: 100, checked_at: 'now' },
          { slot: 2, status: 'bootstrapping', bootstrap_percent: 63, checked_at: 'now' },
          { slot: 3, status: 'helper_unreachable', bootstrap_percent: null, checked_at: 'now' },
        ],
      };
    }
    throw new Error(`Unexpected GET ${path}`);
  });
  postMock.mockResolvedValue({ worker: 'remote-tts', slot: 2, accepted: true, status: 'restarting' });
  putMock.mockResolvedValue(workerSettings);
}

describe('WorkersPage TTS health controls', () => {
  afterEach(cleanup);

  beforeEach(() => {
    vi.clearAllMocks();
    setupApi();
  });

  it('checks helper status only on manual action and does not poll', async () => {
    render(WorkersPage);
    await screen.findByText('remote-tts');
    await fireEvent.click(screen.getByRole('button', { name: /Runtime/ }));
    await screen.findByText('Diagnosis kesiapan');
    expect(apiMock).not.toHaveBeenCalledWith('/workers/remote-tts/tts/health');

    await fireEvent.click(screen.getByRole('button', { name: 'Periksa ulang TTS remote-tts' }));
    expect(await screen.findByText('Bootstrap 63%')).toBeTruthy();
    expect(screen.getByText('Helper tidak terjangkau')).toBeTruthy();
    expect(screen.getByText(/Profil yang terverifikasi mengirim: belum ada/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Pulihkan helper 3 remote-tts' })).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: 'Pulihkan helper 2 remote-tts' }));
    await waitFor(() => expect(postMock).toHaveBeenCalledWith(
      '/workers/remote-tts/tts/helpers/2/recover', {},
    ));
    expect(apiMock.mock.calls.filter(([path]) => path.endsWith('/tts/health'))).toHaveLength(1);
    expect(await screen.findByText(/Periksa ulang status secara manual/)).toBeTruthy();
  });

  it('stores a separate HTTPS public origin for file links', async () => {
    render(WorkersPage);
    await screen.findByText('remote-tts');

    await fireEvent.input(screen.getByPlaceholderText('remote-1'), { target: { value: 'remote-files' } });
    const urlInputs = screen.getAllByPlaceholderText('https://worker.example.com');
    await fireEvent.input(urlInputs[0], { target: { value: 'http://worker-api:8080' } });
    await fireEvent.input(urlInputs[1], { target: { value: 'https://files.example.test' } });
    await fireEvent.input(screen.getByLabelText('Token'), { target: { value: 'worker-token-value' } });

    await fireEvent.click(screen.getByRole('button', { name: 'Tambahkan worker' }));

    await waitFor(() => expect(postMock).toHaveBeenCalledWith('/workers', {
      name: 'remote-files',
      url: 'http://worker-api:8080',
      public_url: 'https://files.example.test',
      token: 'worker-token-value',
    }));
    expect(await screen.findByText(/Domain link publik: belum diatur/)).toBeTruthy();
  });

  it('shows whether each worker acknowledged a Gateway endpoint update', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/workers') {
        return {
          items: [{
            name: 'worker3-api.naufix.space',
            url: 'https://worker3-api.naufix.space',
            enabled: true,
            gateway_origin_update: {
              origin: 'https://gateway-new.example.test',
              status: 'acknowledged',
            },
          }],
        };
      }
      throw new Error(`Unexpected GET ${path}`);
    });

    render(WorkersPage);

    expect(await screen.findByText(
      'Endpoint Gateway diterima worker: https://gateway-new.example.test',
    )).toBeTruthy();
  });

  it('saves an independent TDL upload stall timeout for a worker', async () => {
    render(WorkersPage);
    await screen.findByText('remote-tts');
    await fireEvent.click(screen.getByRole('button', { name: /Runtime/ }));

    await fireEvent.input(screen.getByLabelText('Upload TDL'), {
      target: { value: '2400' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan timeout' }));

    await waitFor(() => expect(putMock).toHaveBeenCalledWith(
      '/workers/remote-tts/settings',
      expect.objectContaining({ tdl_upload_stall_timeout_seconds: 2400 }),
    ));
  });

  it('offers restart only after failed fresh probes and polls the supervisor operation', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/workers') return { items: [{ name: 'remote-tts', url: 'http://worker', enabled: true, health_status: 'offline', supervisor_online: true }] };
      if (path === '/workers/remote-tts/restart/op-1') {
        return {
          id: 'op-1', worker: 'remote-tts', status: 'succeeded', active_job_count: 2,
          result: { cancelled_job_ids: ['job-1', 'job-2'] },
        };
      }
      if (path.endsWith('/settings')) return workerSettings;
      throw new Error(`Unexpected GET ${path}`);
    });
    postMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/restart/preflight')) {
        return {
          worker: 'remote-tts', health_status: 'offline', health_probe_attempts: 2,
          restart_probe_confirmed: true, supervisor_online: true, active_job_count: 2,
          restart_available: true, reason_code: '',
        };
      }
      if (path.endsWith('/restart')) {
        return { id: 'op-1', worker: 'remote-tts', status: 'queued', active_job_count: 2 };
      }
      return { worker: 'remote-tts', slot: 2, accepted: true, status: 'restarting' };
    });

    render(WorkersPage);
    await screen.findByText('remote-tts');
    await fireEvent.click(screen.getByRole('button', { name: 'Restart worker' }));
    expect(await screen.findByText(/2 job aktif akan ditandai cancelled/)).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Restart dan batalkan job aktif' }));

    await waitFor(() => expect(postMock).toHaveBeenCalledWith('/workers/remote-tts/restart', {}));
    expect(await screen.findByText(/2 job dibatalkan setelah container berhenti/)).toBeTruthy();
    expect(apiMock).toHaveBeenCalledWith('/workers/remote-tts/restart/op-1');
  });

  it('does not offer a restart when the worker still responds', async () => {
    postMock.mockResolvedValue({
      worker: 'remote-tts', health_status: 'ready', health_probe_attempts: 2,
      restart_probe_confirmed: false, supervisor_online: true, active_job_count: 0,
      restart_available: false, reason_code: 'WORKER_REACHABLE',
    });

    render(WorkersPage);
    await screen.findByText('remote-tts');
    await fireEvent.click(screen.getByRole('button', { name: 'Restart worker' }));

    expect(await screen.findByText('Worker masih merespons; restart tidak diperlukan.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Restart dan batalkan job aktif' })).toBeNull();
    expect(postMock).not.toHaveBeenCalledWith('/workers/remote-tts/restart', {});
  });

  it('triggers manual Scan Orphan for a specific worker and displays summary message', async () => {
    const baseImpl = apiMock.getMockImplementation()!;
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/workers/remote-tts/orphan-scan' && init?.method === 'POST') {
        return {
          worker: 'remote-tts',
          ok: true,
          checked: true,
          cancelled_job_ids: ['orphan-1'],
          cancelled_pikpak_batch_ids: ['batch-9'],
        };
      }
      return baseImpl(path, init);
    });

    render(WorkersPage);
    await screen.findByText('remote-tts');
    await fireEvent.click(screen.getByRole('button', { name: 'Scan Orphan' }));

    await waitFor(() =>
      expect(apiMock).toHaveBeenCalledWith(
        '/workers/remote-tts/orphan-scan',
        expect.objectContaining({ method: 'POST', body: '{}' }),
      ),
    );
    expect(
      await screen.findByText(
        'Scan Orphan remote-tts: 1 job dan 1 batch PikPak/TeraBox orphan dibatalkan.',
      ),
    ).toBeTruthy();
  });
});
