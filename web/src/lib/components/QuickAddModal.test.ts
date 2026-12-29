import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';

const mockPage = vi.hoisted(() => ({ url: new URL('https://ui.test/storage/') }));
const mockApi = vi.hoisted(() => vi.fn());
const mockPost = vi.hoisted(() => vi.fn());
const mockPut = vi.hoisted(() => vi.fn());
const mockSession = vi.hoisted(() => ({
  loading: false,
  current: {
    authenticated: true,
    actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
    profiles: ['default'],
  },
  profileCatalog: [{ name: 'default', workers: ['local'] }],
  workers: [{ name: 'local', enabled: true }],
  selectedTargetProfile: 'default',
  runtimeReadiness: { checked_at: '', workers: [], cells: [] },
  refreshProfileCatalog: vi.fn().mockResolvedValue([]),
}));

vi.mock('$app/state', () => ({ page: mockPage }));
vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$lib/api', () => ({
  api: mockApi,
  post: mockPost,
  put: mockPut,
  remove: vi.fn(),
  patch: vi.fn(),
  apiConditional: vi.fn().mockResolvedValue({ notModified: false, data: { items: [] }, etag: null }),
}));
vi.mock('$lib/session.svelte', () => ({ session: mockSession }));

import QuickAddModal from './QuickAddModal.svelte';
import QuickAddToast from './QuickAddToast.svelte';
import { setGatewayMode } from '$lib/gateway-mode.svelte';
import { quickAdd } from '$lib/quick-add.svelte';
import { quickDownload } from '$lib/quick-download.svelte';

describe('QuickAddModal & QuickAddToast (#252–#257)', () => {
  beforeEach(() => {
    mockPage.url = new URL('https://ui.test/storage/');
    setGatewayMode('full');
    quickAdd.reset();
    quickDownload.close();
    mockApi.mockReset();
    mockPost.mockReset();
    mockPut.mockReset();
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') return { items: [{ name: 'local', enabled: true }] };
      if (path === '/tts/workers') return { items: [{ name: 'local', enabled: true, ready: true, queued_jobs: 0, reason_code: 'ready' }] };
      if (path === '/runtime/secrets') return { telegram_tts_chat_configured: true };
      if (path.startsWith('/decrypt/history')) return { items: [], total: 0 };
      if (path.startsWith('/sources')) return { items: [] };
      if (path === '/labels') return { items: [] };
      if (path.startsWith('/quick-mode/')) return { items: [] };
      if (path.startsWith('/jobs')) return { items: [] };
      return { items: [] };
    });
    mockPost.mockResolvedValue({ id: 'job-new-1', status: 'queued' });
  });

  afterEach(() => {
    cleanup();
    quickAdd.reset();
    quickDownload.close();
    setGatewayMode('full');
  });

  it('opens on Unduh URL by default, detects Safelink ?o=, and switches to embedded Decrypt tab with prefilled ciphertext', async () => {
    render(QuickAddModal);
    quickAdd.open();

    const modal = await screen.findByTestId('quick-add-modal');
    expect(within(modal).getByText('Tambah Job Cepat')).toBeTruthy();

    // Paste a Safelink ?o= URL into the default Unduh URL input
    const safelink = 'https://safelink.example/?o=a77894319ebfd94509a5db3c280d9aee30d8f20e48773993e3a07eda5632fcf4';
    const urlField = within(modal).getByLabelText('URL sumber unduhan cepat');
    await fireEvent.input(urlField, { target: { value: safelink } });

    const banner = await within(modal).findByTestId('safelink-detected-banner');
    await fireEvent.click(within(banner).getByRole('button', { name: /Buka di Dekripsi/ }));

    // Switched to embedded Decrypt tab: textarea prefilled, no standalone page H1 or Riwayat Getlink
    const textarea = (await within(modal).findByRole('textbox', { name: 'Teks terenkripsi' })) as HTMLTextAreaElement;
    expect(textarea.value).toBe(safelink);
    expect(within(modal).queryByRole('heading', { name: 'Dekripsi teks', level: 1 })).toBeNull();
    expect(within(modal).queryByText('Riwayat Getlink')).toBeNull();

    // Escape closes modal
    await fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByTestId('quick-add-modal')).toBeNull());
  });

  it('submits an embedded TTS job, auto-closes modal, and displays global toast with Lihat di Aktivitas link', async () => {
    const jobsChanged = vi.fn();
    window.addEventListener('tme3:jobs-changed', jobsChanged);
    try {
      render(QuickAddModal);
      render(QuickAddToast);
      quickAdd.open({ tab: 'tts' });

      const modal = await screen.findByTestId('quick-add-modal');
      // Embedded TTS hides standalone H1 and JobTable
      expect(within(modal).queryByRole('heading', { name: 'TTS Novel', level: 1 })).toBeNull();
      expect(within(modal).queryByText('Antrean dan riwayat TTS')).toBeNull();

      await fireEvent.input(within(modal).getByLabelText('Judul audio'), { target: { value: 'Bab 1' } });
      await fireEvent.input(within(modal).getByLabelText(/^Teks/), { target: { value: 'Halo dunia' } });
      const submitBtn = await within(modal).findByRole('button', { name: /Buat job TTS/ });
      await waitFor(() => expect((submitBtn as HTMLButtonElement).disabled).toBe(false));
      await fireEvent.click(submitBtn);

      await waitFor(() => expect(mockPost).toHaveBeenCalledWith('/tts/jobs', expect.objectContaining({ title: 'Bab 1', text: 'Halo dunia' })));
      await waitFor(() => expect(screen.queryByTestId('quick-add-modal')).toBeNull());

      const toast = await screen.findByTestId('quick-add-toast');
      expect(toast.textContent).toContain('Job TTS masuk antrean.');
      expect(within(toast).getByRole('link', { name: /Lihat di Aktivitas/ }).getAttribute('href')).toBe('/activity/');
      expect(jobsChanged).toHaveBeenCalled();
    } finally {
      window.removeEventListener('tme3:jobs-changed', jobsChanged);
    }
  });

  it('filters out Unduh URL tab, defaults to Export, renders embedded Quick Mode form, and hides Lihat di Aktivitas on /activity/', async () => {
    mockPage.url = new URL('https://ui.test/activity/');
    setGatewayMode('lite');
    render(QuickAddModal);
    render(QuickAddToast);
    quickAdd.open({ isLite: true });

    const modal = await screen.findByTestId('quick-add-modal');
    const rail = within(modal).getByRole('tablist', { name: 'Jenis job Tambah Job Cepat' });
    expect(within(rail).queryByRole('tab', { name: 'Unduh URL' })).toBeNull();
    expect(within(rail).getByRole('tab', { name: 'Export' }).getAttribute('aria-selected')).toBe('true');
    // Embedded Export hides JobTable
    expect(within(modal).queryByText('Riwayat export')).toBeNull();

    // Switch to Quick Mode tab -> renders embedded creation form without standalone header or JobTable
    await fireEvent.click(within(rail).getByRole('tab', { name: 'Quick Mode' }));
    expect(await within(modal).findByRole('heading', { name: 'Tambah Quick Mode' })).toBeTruthy();
    expect(within(modal).queryByText('History Quick Mode lintas worker')).toBeNull();

    // On /activity/, toast hides "Lihat di Aktivitas" CTA
    quickAdd.notifySubmitted('Job Quick Mode masuk antrean.');
    const toast = await screen.findByTestId('quick-add-toast');
    expect(toast.textContent).toContain('Job Quick Mode masuk antrean.');
    expect(within(toast).queryByRole('link', { name: /Lihat di Aktivitas/ })).toBeNull();
  });
});
