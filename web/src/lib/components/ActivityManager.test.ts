import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';

const mockApi = vi.hoisted(() => vi.fn());
const mockApiConditional = vi.hoisted(() => vi.fn());
const mockPost = vi.hoisted(() => vi.fn());
const mockSession = vi.hoisted(() => ({
  loading: false,
  current: { authenticated: true, actor: { telegram_user_id: 42, profile: 'irang', worker_route: 'local' } },
  profileCatalog: [{ name: 'irang' }, { name: 'utama' }],
  selectedTargetProfile: 'irang',
}));

vi.mock('$lib/api', () => ({
  api: mockApi,
  apiConditional: mockApiConditional,
  post: mockPost,
}));
vi.mock('$lib/session.svelte', () => ({ session: mockSession }));

import ActivityManager from './ActivityManager.svelte';
import { setGatewayMode } from '$lib/gateway-mode.svelte';
import { jobMonitor } from '$lib/job-monitor.svelte';
import { quickAdd } from '$lib/quick-add.svelte';
import { quickDownload } from '$lib/quick-download.svelte';

function makeFixtures() {
  const activeGatewayJobs = [
    {
      id: 'gw-pp-1',
      kind: 'pikpak_download',
      status: 'running',
      worker: 'worker-1',
      profile: 'irang',
      created_at: '2026-12-28T10:00:00Z',
      updated_at: '2026-12-28T10:05:00Z',
      payload: {
        provider: 'terabox',
        batch_id: 'batch-tb-1',
        share_id: '1demoShare',
        selected_names: ['Episode_01.mp4'],
        selections: [{ fs_id: '1', name: 'Episode_01.mp4' }],
      },
      progress: {
        phase: 'downloading',
        message: 'Mengunduh Episode_01.mp4',
        overall: { percent: 55, current: 1, total: 2, unit: 'file' },
        transfer: { speed_bps: 2_097_152, eta_seconds: 30 },
        pikpak: { batch_id: 'batch-tb-1', pausable_count: 1, resumable_count: 0 },
      },
    },
  ];

  const terminalGatewayJobs = [
    {
      id: 'gw-st-fail',
      kind: 'storage_transfer',
      status: 'failed',
      worker: 'worker-2',
      profile: 'utama',
      retryable: true,
      created_at: '2026-12-28T09:00:00Z',
      updated_at: '2026-12-28T09:10:00Z',
      payload: { source_name: 'gdrive', destination_name: 'telegram' },
      error: { code: 'TRANSFER_FAIL', message: 'Koneksi upstream terputus' },
      progress: { phase: 'failed', message: 'Transfer gagal' },
      result: { message: 'Gagal di leg telegram' },
    },
    {
      id: 'gw-exp-arch',
      kind: 'export',
      status: 'succeeded',
      worker: 'worker-1',
      profile: 'irang',
      archived_at: '2026-12-27T08:00:00Z',
      created_at: '2026-12-27T07:00:00Z',
      updated_at: '2026-12-27T07:30:00Z',
      payload: { quick_mode: false },
      progress: { phase: 'completed', message: 'Export selesai' },
    },
  ];

  const aria2Tasks = [
    {
      gid: '1122334455667788',
      kind: 'bunkr',
      file_name: 'bunkr_clip.mp4',
      status: 'paused',
      completed_bytes: 500_000,
      total_bytes: 1_000_000,
      speed_bytes_per_second: 0,
      error_code: '',
      error_message: '',
      reason_code: '',
      refresh_attempts: 0,
      retry_after_seconds: 0,
      route: 'non',
      route_change_allowed: true,
      retryable: true,
      path: '/workspace/bunkr',
      updated_at: 1798452000,
      worker: 'worker-1',
    },
    {
      gid: 'aabbccddeeff0011',
      kind: 'direct',
      file_name: 'broken_embed.mp4',
      status: 'error',
      completed_bytes: 0,
      total_bytes: 100_000,
      speed_bytes_per_second: 0,
      error_code: '22',
      error_message: 'HTTP 403 Forbidden',
      reason_code: 'UPSTREAM_403',
      refresh_attempts: 0,
      retry_after_seconds: 0,
      route: 'non',
      route_change_allowed: false,
      retryable: true,
      path: '/workspace/direct',
      updated_at: 1798451000,
      worker: 'worker-2',
    },
  ];

  const getlinkHistory = [
    {
      id: 'gl-sd-1',
      status: 'succeeded',
      target_url: 'https://droplink.co/slice1',
      final_url: 'https://cdn.slicedrive.my.id/#/J1027Hi.mp4',
      created_at: '2026-12-28T08:00:00Z',
      updated_at: '2026-12-28T08:00:05Z',
      finished_at: '2026-12-28T08:00:05Z',
    },
    {
      id: 'gl-fail-1',
      status: 'failed',
      target_url: 'https://droplink.co/broken',
      final_url: null,
      error_message: 'Timeout menunggu redirect',
      error_log: 'line 1\nline 2 timeout',
      created_at: '2026-12-28T07:50:00Z',
      updated_at: '2026-12-28T07:50:10Z',
      finished_at: '2026-12-28T07:50:10Z',
    },
  ];

  return { activeGatewayJobs, terminalGatewayJobs, aria2Tasks, getlinkHistory };
}

function setupDefaultMocks(fx = makeFixtures()) {

  mockApiConditional.mockImplementation(async (path: string) => {
    if (path.includes('status=queued,dispatched,running,paused')) {
      return { notModified: false, etag: '"a"', data: { items: fx.activeGatewayJobs, next_offset: null } };
    }
    if (path.includes('archived=true')) {
      return { notModified: false, etag: '"arch"', data: { items: fx.terminalGatewayJobs.filter((j) => j.archived_at), next_offset: null } };
    }
    if (path.includes('status=succeeded,failed,cancelled')) {
      return { notModified: false, etag: '"t"', data: { items: fx.terminalGatewayJobs.filter((j) => !j.archived_at), next_offset: null } };
    }
    if (path.startsWith('/jobs/metrics')) {
      return { notModified: false, etag: '"m"', data: { workers: [{ worker: 'worker-1', status: 'ok', active_jobs: 1 }] } };
    }
    return { notModified: false, etag: null, data: { items: [] } };
  });

  mockApi.mockImplementation(async (path: string, init?: RequestInit) => {
    const method = (init?.method || 'GET').toUpperCase();
    if (path === '/aria2/links/tasks' && method === 'GET') {
      return { items: fx.aria2Tasks, unavailable: [] };
    }
    if (path === '/decrypt/getlink/jobs?scope=active' && method === 'GET') {
      return { items: [] };
    }
    if (path.startsWith('/decrypt/getlink/jobs?scope=history') && method === 'GET') {
      return { items: fx.getlinkHistory, total: fx.getlinkHistory.length };
    }
    if (path.startsWith('/pikpak/workers/worker-1/tasks?batch_id=batch-tb-1') && method === 'GET') {
      return {
        items: [
          {
            task_key: 'tk-1',
            gid: 'g-pp-1',
            account_id: 'acc-1',
            file_id: 'f-1',
            file_name: 'Episode_01.mp4',
            relative_dir: 'Season 1',
            destination: '/workspace/Season 1/Episode_01.mp4',
            expected_size: 2048,
            status: 'active',
            reason_code: '',
            reason_message: '',
            completed_length: 1024,
            total_length: 2048,
            download_speed: 512,
          },
        ],
      };
    }
    if (path === '/jobs/gw-st-fail' && method === 'GET') {
      return fx.terminalGatewayJobs[0];
    }
    if (path === '/jobs/gw-st-fail/events' && method === 'GET') {
      return {
        items: [
          { sequence: 1, event_type: 'failed', status: 'failed', error: { message: 'Koneksi upstream terputus' } },
        ],
      };
    }
    if (path === '/jobs/gw-st-fail/log-snapshot' && method === 'GET') {
      return { log: { lines: ['[INFO] starting transfer', '[ERROR] upstream closed'] } };
    }
    return { ok: true };
  });

  mockPost.mockResolvedValue({ ok: true });
  return fx;
}

describe('Unified ActivityManager (#245–#251)', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    jobMonitor.reset();
    quickAdd.reset();
    quickDownload.close();
    setGatewayMode('full');
    mockApi.mockReset();
    mockApiConditional.mockReset();
    mockPost.mockReset();
  });

  afterEach(() => {
    cleanup();
    jobMonitor.reset();
    quickAdd.reset();
    quickDownload.close();
    setGatewayMode('full');
  });

  it('merges Gateway, Aria2 Links, and Getlink items into one grid with 7 category tabs and counts', async () => {
    setupDefaultMocks();
    render(ActivityManager);

    expect(await screen.findByText('Episode_01.mp4')).toBeTruthy();
    expect(screen.getByText('bunkr_clip.mp4')).toBeTruthy();
    expect(screen.getByText('gdrive → telegram')).toBeTruthy();
    expect(screen.getByText('https://cdn.slicedrive.my.id/#/J1027Hi.mp4')).toBeTruthy();

    // 7 horizontal tabs present
    const tablist = screen.getByRole('tablist', { name: 'Kategori aktivitas' });
    const tabs = within(tablist).getAllByRole('tab');
    expect(tabs).toHaveLength(7);

    // Filter by Resolver & Getlink tab
    await fireEvent.click(screen.getByRole('tab', { name: /Resolver & Getlink/ }));
    expect(screen.getByText('https://cdn.slicedrive.my.id/#/J1027Hi.mp4')).toBeTruthy();
    expect(screen.queryByText('bunkr_clip.mp4')).toBeNull();

    // Click Download on SliceDrive Getlink result -> opens quickDownload with autoInspect
    await fireEvent.click(screen.getByRole('button', { name: 'Download https://cdn.slicedrive.my.id/#/J1027Hi.mp4' }));
    expect(quickDownload.isOpen).toBe(true);
    expect(quickDownload.initialUrl).toBe('https://cdn.slicedrive.my.id/#/J1027Hi.mp4');
    expect(quickDownload.initialProvider).toBe('slicedrive');
    expect(quickDownload.autoInspect).toBe(true);
  });

  it('opens Quick Inspector on single-click with PikPak batch file tree controls, and XL Report & Live Log modals', async () => {
    setupDefaultMocks();
    render(ActivityManager);

    // Single-click PikPak/TeraBox row -> opens Quick Inspector Drawer & fetches file tree
    const ppRow = (await screen.findByText('Episode_01.mp4')).closest('tr')!;
    await fireEvent.click(ppRow);
    const inspector = await screen.findByTestId('activity-inspector-drawer');
    expect(await within(inspector).findByText(/Pohon File Batch \(1\)/)).toBeTruthy();
    expect(within(inspector).getByText('Season 1')).toBeTruthy();

    // Pause individual file inside batch tree
    await fireEvent.click(within(inspector).getByRole('button', { name: 'Jeda Episode_01.mp4' }));
    await waitFor(() =>
      expect(mockApi).toHaveBeenCalledWith(
        '/pikpak/workers/worker-1/tasks/tk-1/pause',
        expect.objectContaining({ method: 'POST' })
      )
    );

    // Click Report button on failed storage_transfer row -> opens XL Detail Modal
    await fireEvent.click(screen.getByRole('button', { name: 'Report gdrive → telegram' }));
    const detailModal = await screen.findByTestId('activity-detail-modal');
    expect(await within(detailModal).findByText('Raw JSON (payload & result)')).toBeTruthy();

    // Open Live Log Modal from detail modal header -> fetches /log-snapshot with nested { log: { lines } }
    await fireEvent.click(within(detailModal).getByRole('button', { name: /^Log$/ }));
    const logModal = await screen.findByTestId('activity-log-modal');
    expect(await within(logModal).findByText(/\[ERROR\] upstream closed/)).toBeTruthy();

    // Escape closes Log Modal
    await fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByTestId('activity-log-modal')).toBeNull());

    // Keyboard shortcut '6' switches to Resolver & Getlink tab; ignored while typing in search input
    await fireEvent.keyDown(window, { key: '6' });
    expect(screen.getByRole('tab', { name: /Resolver & Getlink/ }).getAttribute('aria-selected')).toBe('true');
    const searchInput = screen.getByLabelText('Cari aktivitas');
    await fireEvent.keyDown(searchInput, { key: '1' });
    expect(screen.getByRole('tab', { name: /Resolver & Getlink/ }).getAttribute('aria-selected')).toBe('true');
  });

  it('supports bulk multi-select Retry & Stop with confirmation modal across Gateway, Aria2, and Getlink', async () => {
    setupDefaultMocks();
    render(ActivityManager);
    await screen.findByText('Episode_01.mp4');

    // Select failed storage transfer, errored Aria2 task, and failed Getlink job
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih gdrive → telegram' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih broken_embed.mp4' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih https://droplink.co/broken' }));

    const bulkRetryBtn = await screen.findByRole('button', { name: /Retry \(3\)/ });
    await fireEvent.click(bulkRetryBtn);

    const confirmModal = await screen.findByTestId('activity-confirm-modal');
    await fireEvent.click(within(confirmModal).getByRole('button', { name: 'Retry (3)' }));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith('/storage/transfer/jobs/gw-st-fail/retry');
      expect(mockApi).toHaveBeenCalledWith(
        '/workers/worker-2/aria2/links/tasks/aabbccddeeff0011/retry',
        expect.objectContaining({ method: 'POST' })
      );
      expect(mockApi).toHaveBeenCalledWith(
        '/decrypt/getlink/jobs/gl-fail-1/retry',
        expect.objectContaining({ method: 'POST' })
      );
    });
  });

  it('supports archive toggle and respects Gateway Lite ADR 0005 (hides Log & uses manual worker refresh)', async () => {
    setupDefaultMocks();
    setGatewayMode('lite');
    render(ActivityManager);

    expect(await screen.findByText('gdrive → telegram')).toBeTruthy();
    // In Gateway Lite: no Live Log button, no /aria2/links/tasks call, + Tambah Job opens Lite-safe Export tab
    expect(screen.queryByRole('button', { name: /Log gdrive/ })).toBeNull();
    expect(mockApi).not.toHaveBeenCalledWith('/aria2/links/tasks', expect.anything());
    await fireEvent.click(screen.getByRole('button', { name: /Tambah Job/ }));
    expect(quickAdd.isOpen).toBe(true);
    expect(quickAdd.activeTab).toBe('export');
    quickAdd.close();

    // Manual worker refresh triggers POST /jobs/refresh-active
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh status worker' }));
    await waitFor(() =>
      expect(mockApi).toHaveBeenCalledWith('/jobs/refresh-active', expect.objectContaining({ method: 'POST' }))
    );

    // Keyboard shortcut 'n' opens Tambah Job Cepat on Export tab in Lite mode
    await fireEvent.keyDown(window, { key: 'n' });
    expect(quickAdd.isOpen).toBe(true);
    expect(quickAdd.activeTab).toBe('export');
    quickAdd.close();

    // Toggle Arsip checkbox reveals archived job
    await fireEvent.click(screen.getByLabelText('Arsip'));
    expect(await screen.findByText(/Export selesai/)).toBeTruthy();
  });

  it('shows Download Batch action when mass-selecting Getlink results that resolved to download providers', async () => {
    const fx = makeFixtures();
    const ucUrl = 'https://uc-share.com/s/0c37e741dd974';
    fx.getlinkHistory.push(
      {
        id: 'gl-ok-uc',
        status: 'succeeded',
        target_url: 'https://droplink.co/uc',
        final_url: ucUrl,
        created_at: '2026-12-28T17:12:00Z',
        updated_at: '2026-12-28T17:12:05Z',
        finished_at: '2026-12-28T17:12:05Z',
      },
      {
        id: 'gl-ok-non-dl',
        status: 'succeeded',
        target_url: 'https://droplink.co/blog',
        final_url: 'https://example.org/not-a-provider',
        created_at: '2026-12-28T17:11:00Z',
        updated_at: '2026-12-28T17:11:05Z',
        finished_at: '2026-12-28T17:11:05Z',
      }
    );
    setupDefaultMocks(fx);
    render(ActivityManager);
    await screen.findByText('https://cdn.slicedrive.my.id/#/J1027Hi.mp4');

    // Selecting only non-downloadable / failed Getlink rows does NOT show Download Batch
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih https://example.org/not-a-provider' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih https://droplink.co/broken' }));
    expect(screen.queryByRole('button', { name: /Download Batch/ })).toBeNull();

    // Selecting 2 downloadable Getlink rows (SliceDrive + UC Drive) shows Download Batch (2)
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih https://cdn.slicedrive.my.id/#/J1027Hi.mp4' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: `Pilih ${ucUrl}` }));

    const batchBtn = await screen.findByRole('button', { name: /Download Batch \(2\)/ });
    await fireEvent.click(batchBtn);

    expect(quickDownload.isOpen).toBe(true);
    expect(quickDownload.initialProvider).toBe('auto');
    expect(quickDownload.autoInspect).toBe(true);
    expect(quickDownload.initialUrl).toBe(
      `https://cdn.slicedrive.my.id/#/J1027Hi.mp4\n${ucUrl}`
    );
  });

  it('integrates Web Recorder jobs in Unduhan tab with Quick Inspector, Detail Modal, and Cancel/Retry/Remove actions', async () => {
    const fx = makeFixtures();
    const webRecorderJobs = [
      {
        id: 'wr-rec-1',
        url: 'https://video.example.com/watch/live-1',
        output_subdir: 'web-recordings',
        use_tor: true,
        has_cookies: false,
        state: 'recording',
        title: 'Live Stream Demo',
        current_time: 80,
        duration: 600,
        percent: 13.3,
        width: 1920,
        height: 1080,
        size_bytes: 13_002_342,
        output_file: '/workspace/web-recordings/live-stream-demo.mp4',
        filename: 'live-stream-demo.mp4',
        stopped_by: '',
        message: 'Merekam segmen video…',
        error: '',
        created_at: '2026-12-28T10:10:00Z',
        updated_at: '2026-12-28T10:12:00Z',
      },
      {
        id: 'wr-fail-2',
        url: 'https://video.example.com/watch/broken-2',
        output_subdir: 'web-recordings',
        use_tor: false,
        has_cookies: true,
        state: 'failed',
        title: 'Broken Stream',
        current_time: 12,
        duration: 300,
        percent: 4,
        width: 1280,
        height: 720,
        size_bytes: 1_048_576,
        output_file: '',
        filename: 'broken-stream.mp4',
        stopped_by: '',
        message: '',
        error: 'HLS manifest 403 Forbidden',
        created_at: '2026-12-28T09:30:00Z',
        updated_at: '2026-12-28T09:31:00Z',
      },
    ];

    setupDefaultMocks(fx);
    const baseImpl = mockApi.getMockImplementation()!;
    mockApi.mockImplementation(async (path: string, init?: RequestInit) => {
      const method = (init?.method || 'GET').toUpperCase();
      if (path === '/web-recorder/status' && method === 'GET') {
        return { available: true, tor_ready: true, active_jobs: 1, jobs: webRecorderJobs };
      }
      return baseImpl(path, init);
    });

    render(ActivityManager);

    // Switch to Unduhan (downloads) tab
    await screen.findByText('Live Stream Demo');
    await fireEvent.click(screen.getByRole('tab', { name: /Unduhan/ }));

    const activeRow = screen.getByText('Live Stream Demo').closest('tr')!;
    const failedRow = screen.getByText('Broken Stream').closest('tr')!;
    expect(within(activeRow).getByText('Rekam Web')).toBeTruthy();
    expect(within(activeRow).getByText('Merekam')).toBeTruthy();
    expect(within(failedRow).getByText('Rekam Web')).toBeTruthy();
    expect(within(failedRow).getByText('Gagal')).toBeTruthy();

    // Single-click opens Quick Inspector with Web Recorder details
    await fireEvent.click(activeRow);
    const inspector = await screen.findByTestId('activity-inspector-drawer');
    expect(within(inspector).getByText('https://video.example.com/watch/live-1')).toBeTruthy();
    expect(within(inspector).getAllByText('/workspace/web-recordings/live-stream-demo.mp4').length).toBeGreaterThanOrEqual(2);
    expect(within(inspector).getAllByText('1920x1080').length).toBeGreaterThanOrEqual(2);
    expect(within(inspector).getByText('01:20 / 10:00 (13%)')).toBeTruthy();
    expect(within(inspector).getByText('12.4 MB')).toBeTruthy();
    expect(within(inspector).getByText('Tor Split-Proxy')).toBeTruthy();
    expect(within(inspector).getByText('Merekam segmen video…')).toBeTruthy();

    // Open Detail Modal for failed job -> verifies error details rendered
    await fireEvent.click(within(failedRow).getByRole('button', { name: 'Report Broken Stream' }));
    const detailModal = await screen.findByTestId('activity-detail-modal');
    expect(within(detailModal).getByText('HLS manifest 403 Forbidden')).toBeTruthy();
    expect(within(detailModal).getByText('Direct')).toBeTruthy();
    await fireEvent.click(within(detailModal).getByRole('button', { name: 'Tutup modal report' }));

    // Cancel active Web Recorder job (requires confirmation modal)
    await fireEvent.click(within(activeRow).getByRole('button', { name: 'Hentikan Live Stream Demo' }));
    const confirmModal = await screen.findByTestId('activity-confirm-modal');
    await fireEvent.click(within(confirmModal).getByRole('button', { name: 'Hentikan' }));
    await waitFor(() =>
      expect(mockApi).toHaveBeenCalledWith(
        '/web-recorder/jobs/wr-rec-1/cancel',
        expect.objectContaining({ method: 'POST', body: '{}' })
      )
    );

    // Retry failed Web Recorder job
    await fireEvent.click(within(failedRow).getByRole('button', { name: 'Retry Broken Stream' }));
    await waitFor(() =>
      expect(mockApi).toHaveBeenCalledWith(
        '/web-recorder/jobs/wr-fail-2/retry',
        expect.objectContaining({ method: 'POST', body: '{}' })
      )
    );

    // Remove failed Web Recorder job
    await fireEvent.click(within(failedRow).getByRole('button', { name: 'Hapus Broken Stream' }));
    await waitFor(() =>
      expect(mockApi).toHaveBeenCalledWith(
        '/web-recorder/jobs/wr-fail-2',
        expect.objectContaining({ method: 'DELETE' })
      )
    );
  });
});
