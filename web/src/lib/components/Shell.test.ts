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
    logout: vi.fn()
  }
}));
const mockApi = vi.hoisted(() => vi.fn());
const mockApiConditional = vi.hoisted(() => vi.fn());

vi.mock('$app/state', () => ({ page: { url: { pathname: '/' } } }));
vi.mock('$lib/session.svelte', () => ({ session: mocks.session }));
vi.mock('$lib/api', () => ({ api: mockApi, apiConditional: mockApiConditional }));
vi.mock('./Login.svelte', () => ({ default: () => null }));
vi.mock('./RequestIndicator.svelte', () => ({ default: () => null }));

import Shell from './Shell.svelte';
import { exportNotices } from '$lib/export-notices.svelte';
import { getGatewayMode, setGatewayMode } from '$lib/gateway-mode.svelte';
import { quickAdd } from '$lib/quick-add.svelte';

describe('Shell operations layout', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    exportNotices.reset();
    quickAdd.reset();
    setGatewayMode('full');
    mockApi.mockReset().mockResolvedValue({ mode: 'full' });
    mockApiConditional.mockReset().mockResolvedValue({ notModified: false, data: { items: [] }, etag: null });
    document.documentElement.classList.remove('dark');
    document.documentElement.removeAttribute('data-theme');
    mocks.session.restore.mockReset();
  });

  afterEach(() => { cleanup(); exportNotices.reset(); quickAdd.reset(); sessionStorage.clear(); setGatewayMode('full'); });

  it('groups retained destinations into navigation sections and hides the 5 execution-only routes from sidebar (#256)', async () => {
    render(Shell);

    for (const group of ['Monitor', 'Transfer', 'Pemrosesan', 'Sistem']) {
      expect(screen.getByRole('heading', { name: group })).toBeTruthy();
    }
    for (const destination of [
      'Ringkasan', 'Aktivitas', 'OCI Monitor', 'Storage', 'Export & Download', 'AriaNg', 'PikPak',
      'Dekripsi', 'Profil / Vault', 'Workers', 'Pengaturan', 'Pengembangan'
    ]) {
      expect(screen.getAllByRole('link').some((link) => link.textContent?.trim() === destination)).toBe(true);
    }
    for (const hiddenDestination of ['Kirim ke Chat', 'Quick Mode', 'TTS', 'Utility', 'Backup']) {
      expect(screen.getAllByRole('link').some((link) => link.textContent?.trim() === hiddenDestination)).toBe(false);
    }
    expect(screen.getAllByRole('link').filter((link) => ['Export', 'Download'].includes(link.textContent?.trim() || ''))).toHaveLength(0);

    // Floating + FAB opens Tambah Job Cepat modal in Full and Lite modes
    await fireEvent.click(screen.getByRole('button', { name: 'Tambah Job Cepat' }));
    expect(await screen.findByTestId('quick-add-modal')).toBeTruthy();
    quickAdd.close();
    setGatewayMode('lite');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Tambah Job Cepat' })).toBeTruthy());
  });

  it('starts in dark mode and lets the operator change the theme', async () => {
    render(Shell);
    await waitFor(() => expect(document.documentElement.classList.contains('dark')).toBe(true));

    await fireEvent.click(screen.getByRole('button', { name: 'Pilih tema' }));
    await fireEvent.click(screen.getByRole('menuitem', { name: 'Terang' }));

    expect(document.documentElement.classList.contains('dark')).toBe(false);
    expect(document.documentElement.dataset.theme).toBe('light');
    expect(localStorage.getItem('tme3-theme')).toBe('light');
  });

  it('opens the mobile navigation as a dialog and closes it with Escape', async () => {
    render(Shell);

    await fireEvent.click(screen.getByRole('button', { name: 'Buka navigasi' }));
    expect(screen.getByRole('dialog', { name: 'Navigasi mobile' })).toBeTruthy();
    await fireEvent.keyDown(screen.getByRole('dialog', { name: 'Navigasi mobile' }), { key: 'Escape' });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Buka navigasi' }).getAttribute('aria-expanded')).toBe('false'));
  });

  it('loads the authenticated gateway mode from the runtime endpoint', async () => {
    setGatewayMode(null);
    mockApi.mockResolvedValue({ mode: 'lite' });
    render(Shell);

    await waitFor(() => expect(getGatewayMode()).toBe('lite'));
    expect(mockApi).toHaveBeenCalledWith('/runtime/mode');
  });

  it('holds operation pages when gateway mode cannot be confirmed and allows retry', async () => {
    setGatewayMode(null);
    mockApi
      .mockRejectedValueOnce(new Error('backend unavailable'))
      .mockResolvedValueOnce({ mode: 'lite' });
    render(Shell);

    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Storage' })).toBeNull();

    await fireEvent.click(await screen.findByRole('button', { name: 'Coba lagi' }));

    expect(await screen.findByRole('link', { name: 'Storage' })).toBeTruthy();
    expect(getGatewayMode()).toBe('lite');
  });

  it('mounts the global ExportNoticeViewport outside .route-transition so toasts stay anchored to the window', async () => {
    const { container } = render(Shell);

    exportNotices.remember({
      id: 'global-export-1',
      status: 'succeeded',
      result: { value: { chat_ref: '@demo', message_count: 15, media_count: 6, photo_count: 4, video_count: 2 } }
    });

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Export selesai');
    expect(alert.textContent).toContain('15 pesan · 6 media · 4 foto · 2 video');
    const cta = screen.getByRole('link', { name: /Buka Download/ });
    expect(cta).toBeTruthy();
    expect(cta.getAttribute('href')).toBe('/export-download/?tab=download&export_job_id=global-export-1');

    const viewport = container.querySelector('.export-notice-viewport');
    const routeTransition = container.querySelector('.route-transition');
    expect(viewport).toBeTruthy();
    expect(routeTransition).toBeTruthy();
    expect(routeTransition?.contains(viewport)).toBe(false);
  });

  it('shows a bottom-right floating Workspace disk button that fetches on click and renders per-worker space & warnings', async () => {
    const GiB = 1024 ** 3;
    mockApi.mockImplementation((path: string) => {
      if (path === '/gateway/mode') return Promise.resolve({ mode: 'full' });
      if (path === '/workers/workspace-disk') {
        return Promise.resolve({
          items: [
            {
              worker: 'bot.worker5.naufix.space',
              reachable: true,
              path: '/workspace',
              total_bytes: 30 * GiB,
              used_bytes: 5 * GiB,
              free_bytes: 25 * GiB,
              used_percent: 16.7,
            },
            {
              worker: 'bot.worker4.naufix.space',
              reachable: true,
              path: '/workspace',
              total_bytes: 20 * GiB,
              used_bytes: 18.5 * GiB,
              free_bytes: 1.5 * GiB,
              used_percent: 92.5,
            },
            {
              worker: 'bot.worker2.naufix.space',
              reachable: false,
              error: 'Tidak terjangkau',
            },
          ],
        });
      }
      return Promise.resolve({});
    });

    render(Shell);
    const fab = await screen.findByRole('button', { name: 'Ruang disk Workspace' });
    // Idle: no workspace-disk request fired yet
    expect(mockApi).not.toHaveBeenCalledWith('/workers/workspace-disk');

    await fireEvent.click(fab);
    expect(await screen.findByText('bot.worker5.naufix.space')).toBeTruthy();
    expect(screen.getByText('bot.worker4.naufix.space')).toBeTruthy();
    expect(screen.getByText('bot.worker2.naufix.space')).toBeTruthy();
    expect(screen.getByText('Tidak terjangkau')).toBeTruthy();
    expect(screen.getByText(/Ruang menipis/)).toBeTruthy();

    // Refresh button re-fetches
    await fireEvent.click(screen.getByRole('button', { name: 'Muat ulang ruang disk' }));
    await waitFor(() => {
      const diskCalls = mockApi.mock.calls.filter(([p]) => p === '/workers/workspace-disk');
      expect(diskCalls.length).toBe(2);
    });
  });
});
