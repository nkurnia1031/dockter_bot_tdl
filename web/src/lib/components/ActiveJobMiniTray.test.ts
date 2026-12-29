import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const mocks = vi.hoisted(() => ({
  session: {
    loading: false,
    current: { authenticated: true, actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' } },
    profileCatalog: [],
    selectedTargetProfile: 'default',
    restore: vi.fn(),
    chooseTargetProfile: vi.fn(),
    chooseWorker: vi.fn(),
    logout: vi.fn(),
  },
}));
const mockApi = vi.hoisted(() => vi.fn());
const mockApiConditional = vi.hoisted(() => vi.fn());

const mockPage = vi.hoisted(() => ({ url: { pathname: '/storage/' } }));

vi.mock('$app/state', () => ({ page: mockPage }));
vi.mock('$lib/session.svelte', () => ({ session: mocks.session }));
vi.mock('$lib/api', () => ({ api: mockApi, apiConditional: mockApiConditional }));
vi.mock('./Login.svelte', () => ({ default: () => null }));
vi.mock('./RequestIndicator.svelte', () => ({ default: () => null }));

import Shell from './Shell.svelte';
import { jobMonitor } from '$lib/job-monitor.svelte';
import { setGatewayMode } from '$lib/gateway-mode.svelte';

describe('Global ActiveJobMiniTray (#203, #204, #205, #208)', () => {
  beforeEach(() => {
    mockPage.url.pathname = '/storage/';
    localStorage.clear();
    sessionStorage.clear();
    jobMonitor.reset();
    setGatewayMode('full');
    mockApi.mockReset();
    mockApiConditional.mockReset();
  });

  afterEach(() => {
    cleanup();
    jobMonitor.reset();
    setGatewayMode('full');
  });

  it('hides mini tray button when there are no active Gateway jobs or Aria2 Links tasks', async () => {
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') return { items: [{ name: 'worker-1', enabled: true }] };
      if (path.endsWith('/aria2/links/tasks')) {
        return { items: [{ gid: 'done-1', kind: 'direct', file_name: 'old.zip', status: 'complete', completed_bytes: 100, total_bytes: 100, speed_bytes_per_second: 0 }] };
      }
      return { items: [] };
    });
    mockApiConditional.mockResolvedValue({ notModified: false, data: { items: [], next_offset: null }, etag: null });

    render(Shell);
    await waitFor(() => expect(mockApiConditional).toHaveBeenCalled());
    expect(screen.queryByTestId('active-job-mini-tray-badge')).toBeNull();
  });

  it('paginates Gateway jobs, merges active Aria2 Links tasks across workers, excludes terminal tasks, and enforces exclusive tray panels', async () => {
    mockApiConditional.mockImplementation(async (path: string) => {
      if (path.includes('offset=0')) {
        return {
          notModified: false,
          etag: '"p1"',
          data: {
            items: [
              {
                id: 'job-b',
                kind: 'storage_transfer',
                status: 'running',
                worker: 'bot.utama.naufix.space',
                profile: 'irang',
                created_at: '2026-12-17T10:00:02Z',
                progress: {
                  phase: 'transferring',
                  message: '[SYNC] 1/2 · file.mp4',
                  overall: { percent: 50, current: 1, total: 2, unit: 'file' },
                  transfer: { speed_bps: 2_048_000, eta_seconds: 12 },
                },
              },
            ],
            next_offset: 100,
          },
        };
      }
      if (path.includes('offset=100')) {
        return {
          notModified: false,
          etag: '"p2"',
          data: {
            items: [
              {
                id: 'job-a',
                kind: 'export',
                status: 'queued',
                worker: '',
                profile: '',
                created_at: '2026-12-17T10:00:01Z',
                progress: { phase: 'scanning', message: 'Memindai chat', indeterminate: true },
              },
            ],
            next_offset: null,
          },
        };
      }
      return { notModified: false, data: { items: [], next_offset: null }, etag: null };
    });

    let timeout = false;
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') {
        return { items: [{ name: 'worker-1', enabled: true }, { name: 'worker-2', enabled: true }, { name: 'worker-off', enabled: false }] };
      }
      if (path === '/workers/worker-1/aria2/links/tasks') {
        if (timeout) throw new Error('timeout');
        return {
          items: [
            { gid: 'a1', kind: 'bunkr', file_name: 'clip.mp4', status: 'active', completed_bytes: 500, total_bytes: 1000, speed_bytes_per_second: 102400, route: 'tor', directory: '/workspace/bunkr' },
            { gid: 'a2', kind: 'direct', file_name: 'done.bin', status: 'complete', completed_bytes: 1000, total_bytes: 1000, speed_bytes_per_second: 0 },
          ],
        };
      }
      if (path === '/workers/worker-2/aria2/links/tasks') {
        return {
          items: [
            { gid: 'b1', kind: 'direct', file_name: 'iso.img', status: 'held', completed_bytes: 0, total_bytes: 0, speed_bytes_per_second: 0, route: 'non', error_code: 'RATE_LIMIT', path: '/workspace/iso.img' },
          ],
        };
      }
      if (path === '/workers/workspace-disk') {
        return { items: [] };
      }
      return { items: [] };
    });

    render(Shell);

    const badge = await screen.findByTestId('active-job-mini-tray-badge');
    expect(badge.textContent?.trim()).toBe('4'); // 2 Gateway + 2 active Aria2 (excluding complete)

    // Open mini tray
    await fireEvent.click(screen.getByRole('button', { name: /Mini tray monitor aktif/ }));
    const dialog = await screen.findByRole('dialog', { name: 'Mini tray monitor aktif' });
    expect(dialog.textContent).toContain('Gateway');
    expect(dialog.textContent).toContain('Aria2 Links');
    expect(dialog.textContent).toContain('clip.mp4');
    expect(dialog.textContent).toContain('iso.img');
    expect(dialog.textContent).not.toContain('done.bin');

    // FIFO order: job-a (10:00:01) appears before job-b (10:00:02)
    const html = dialog.innerHTML;
    expect(html.indexOf('Memindai chat')).toBeLessThan(html.indexOf('[SYNC] 1/2'));

    // Open Aria2 read-only detail modal
    await fireEvent.click(screen.getByRole('button', { name: 'Detail Aria2 clip.mp4' }));
    const ariaDetail = await screen.findByRole('dialog', { name: 'Detail task Aria2 clip.mp4' });
    expect(ariaDetail.textContent).toContain('worker-1');
    expect(ariaDetail.textContent).toContain('/workspace/bunkr');
    expect(ariaDetail.textContent).toContain('Tor');
    expect(ariaDetail.textContent).not.toContain('Pause');
    expect(ariaDetail.textContent).not.toContain('Stop');

    timeout = true;
    window.dispatchEvent(new Event('tme3:aria2-tasks-changed'));
    await screen.findByText(/Status Aria2 belum diperbarui untuk worker-1/);
    expect(ariaDetail.textContent).not.toContain('selesai / terminal');
    expect(badge.textContent?.trim()).toBe('4');

    // Escape closes detail modal first, keeping list panel open
    await fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Detail task Aria2 clip.mp4' })).toBeNull());
    expect(screen.getByRole('dialog', { name: 'Mini tray monitor aktif' })).toBeTruthy();

    // Opening disk tray closes mini tray list panel
    await fireEvent.click(screen.getByRole('button', { name: 'Ruang disk Workspace' }));
    expect(await screen.findByRole('dialog', { name: 'Panel ruang disk Workspace' })).toBeTruthy();
    expect(screen.queryByRole('dialog', { name: 'Mini tray monitor aktif' })).toBeNull();
  });

  it('opens read-only Gateway job detail, retains terminal transition, and keeps empty list open when jobs finish', async () => {
    let finished = false;
    mockApiConditional.mockImplementation(async () => ({
      notModified: false,
      etag: null,
      data: {
        items: finished
          ? []
          : [
              {
                id: 'job-term-1',
                kind: 'download',
                status: 'running',
                worker: 'worker-1',
                profile: 'default',
                created_at: '2026-12-17T10:00:00Z',
                progress: { phase: 'downloading', message: 'Mengunduh file.mp4', overall: { percent: 80 } },
              },
            ],
        next_offset: null,
      },
    }));

    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') return { items: [] };
      if (path === '/jobs/job-term-1') {
        return {
          id: 'job-term-1',
          kind: 'download',
          status: finished ? 'succeeded' : 'running',
          worker: 'worker-1',
          profile: 'default',
          progress: { phase: finished ? 'completed' : 'downloading', message: finished ? 'Unduhan selesai' : 'Mengunduh file.mp4', overall: { percent: finished ? 100 : 80 } },
        };
      }
      if (path === '/jobs/job-term-1/events') {
        return { items: [{ sequence: 1, event_type: 'downloading', status: 'running', message: 'Mulai unduh' }] };
      }
      if (path === '/jobs/job-term-1/log-snapshot') {
        return { log: { lines: ['[TDL] downloading file.mp4'] } };
      }
      return { items: [] };
    });

    render(Shell);
    await screen.findByTestId('active-job-mini-tray-badge');
    await fireEvent.click(screen.getByRole('button', { name: /Mini tray monitor aktif/ }));
    await fireEvent.click(screen.getByRole('button', { name: /Detail Download job-term/ }));

    const detail = await screen.findByRole('dialog', { name: 'Detail job Download' });
    expect(await screen.findByText(/Mulai unduh/)).toBeTruthy();
    expect(screen.getByRole('button', { name: /Lihat Log/ })).toBeTruthy();
    // Strictly read-only
    expect(screen.queryByRole('button', { name: /Pause|Resume|Retry|Stop|Hentikan/i })).toBeNull();

    // Job becomes terminal while modal is open
    finished = true;
    window.dispatchEvent(new CustomEvent('tme3:job-finished'));
    await waitFor(() => expect(detail.textContent).toContain('succeeded'));
    // Badge button is hidden because 0 active, but list stays open showing empty state once modal closes
    expect(screen.queryByTestId('active-job-mini-tray-badge')).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Tutup detail job' }));
    expect(await screen.findByText('Tidak ada job atau task aktif saat ini.')).toBeTruthy();
  });

  it('hides ActiveJobMiniTray and floating Quick Download FAB when on /activity/ (#248)', async () => {
    mockPage.url.pathname = '/activity/';
    mockApiConditional.mockResolvedValue({
      notModified: false,
      etag: null,
      data: {
        items: [
          {
            id: 'job-on-act',
            kind: 'download',
            status: 'running',
            worker: 'worker-1',
            profile: 'default',
            created_at: '2026-12-28T10:00:00Z',
          },
        ],
        next_offset: null,
      },
    });
    mockApi.mockResolvedValue({ items: [] });

    render(Shell);
    // Wait briefly for mount effects
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByTestId('active-job-mini-tray-badge')).toBeNull();
    expect(screen.queryByTestId('quick-download-fab')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Tambah unduhan cepat' })).toBeNull();
  });
});
