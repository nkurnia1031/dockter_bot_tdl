import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiMock = vi.fn();
const postMock = vi.fn();

vi.mock('$lib/api', () => ({
  api: (...args: unknown[]) => apiMock(...args),
  get: vi.fn().mockResolvedValue({ account_id: 'pp-1', parent_id: '', items: [] }),
  post: (...args: unknown[]) => postMock(...args),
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
  scope: ['files:read', 'files:write'],
};

describe('PikpakShareImportPanel split-screen UX', () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.mockResolvedValue({
      account_id: 'pp-1',
      parent_id: '',
      items: [
        { id: 'f-1', kind: 'drive#folder', name: 'Koleksi A', size: 0, modified_time: '' },
      ],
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
          status: 'complete',
          task_id: 'task-1',
          count: 4,
          parent_id: '',
        });
      }
      return Promise.resolve({});
    });
  });

  async function openSampleShare() {
    render(PikpakShareImportPanel, { props: { activeAccount } });
    await fireEvent.input(screen.getByLabelText('Link Share PikPak'), {
      target: { value: 'https://mypikpak.com/s/SH_MANY' },
    });
    await fireEvent.click(screen.getByRole('button', { name: /Buka Link Share/ }));
    await screen.findByText('Video 1.mp4');
  }

  it('collapses URL form into a thin header with Ganti link button once share loads', async () => {
    await openSampleShare();

    expect(screen.queryByLabelText('Link Share PikPak')).toBeNull();
    const changeBtn = screen.getByRole('button', { name: /Ganti link/i });
    expect(changeBtn).toBeTruthy();

    await fireEvent.click(changeBtn);
    expect(screen.getByLabelText('Link Share PikPak')).toBeTruthy();
  });

  it('paginates to max 10 items per page and resets to page 1 on filter or sort change', async () => {
    await openSampleShare();

    // Page 1 shows 1..10
    expect(screen.getAllByTestId('pikpak-share-entry-name')).toHaveLength(10);
    expect(screen.getByText('Menampilkan 1–10 dari 25')).toBeTruthy();
    expect(screen.getByText('Hal. 1 / 3')).toBeTruthy();
    expect(screen.queryByText('Video 11.mp4')).toBeNull();

    // Go to Page 2 -> 11..20
    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));
    expect(screen.getAllByTestId('pikpak-share-entry-name')).toHaveLength(10);
    expect(screen.getByText('Video 11.mp4')).toBeTruthy();
    expect(screen.getByText('Menampilkan 11–20 dari 25')).toBeTruthy();

    // Go to Page 3 -> 21..25
    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));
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

  it('supports Shift+Click block select, drag select, quick select buttons, cross-page persistence, and sticky bottom bar', async () => {
    await openSampleShare();

    // Shift+Click from Video 2 to Video 5 selects 2, 3, 4, 5
    await fireEvent.click(screen.getByLabelText('Pilih share Video 2.mp4'));
    await fireEvent.click(screen.getByLabelText('Pilih share Video 5.mp4'), { shiftKey: true });

    const stickyBar = screen.getByTestId('pikpak-share-sticky-bar');
    expect(stickyBar.textContent).toContain('4 item dipilih');
    expect(stickyBar.textContent).toContain('4.0 MiB');

    // Navigate to page 2 -> selection persists!
    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('4 item dipilih');

    // Drag-select on page 2 across rows 11 and 12 (first two rows on page 2)
    const rows = screen.getAllByTestId('pikpak-share-row');
    await fireEvent.pointerDown(rows[0], { button: 0 });
    await fireEvent.pointerEnter(rows[1]);
    await fireEvent.pointerUp(window);

    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('6 item dipilih');
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('6.0 MiB');

    // Clear selection via sticky bar
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    expect(screen.queryByTestId('pikpak-share-sticky-bar')).toBeNull();

    // Pilih halaman ini selects only current 10 items
    await fireEvent.click(screen.getByRole('button', { name: /Pilih halaman ini \(10\)/ }));
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('10 item dipilih');

    // Pilih semua hasil selects all 25 items across all pages
    await fireEvent.click(screen.getByRole('button', { name: /Pilih semua hasil \(25\)/ }));
    expect(screen.getByTestId('pikpak-share-sticky-bar').textContent).toContain('25 item dipilih');

    // Import selected triggers folder picker and submits all selected IDs
    await fireEvent.click(screen.getByRole('button', { name: /Import terpilih \(25\)/ }));
    await screen.findByText('Koleksi A');
    expect(apiMock).toHaveBeenCalledTimes(1);
    await fireEvent.click(await screen.findByRole('button', { name: 'Import ke sini' }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith(
        '/pikpak/accounts/pp-1/shares/import',
        expect.objectContaining({
          share_id: 'SH_MANY',
          file_ids: expect.arrayContaining(['sh-1', 'sh-11', 'sh-25']),
        })
      )
    );
  });

  it('loads destination folders once and closes import modal via Batal and X buttons', async () => {
    await openSampleShare();

    await fireEvent.click(screen.getByLabelText('Pilih share Video 1.mp4'));
    await fireEvent.click(screen.getByRole('button', { name: /Import terpilih \(1\)/ }));

    await screen.findByText('Koleksi A');
    expect(apiMock).toHaveBeenCalledTimes(1);

    // Close via Batal
    await fireEvent.click(screen.getByRole('button', { name: 'Batal' }));
    expect(screen.queryByRole('dialog')).toBeNull();

    // Reopen and close via X
    await fireEvent.click(screen.getByRole('button', { name: /Import terpilih \(1\)/ }));
    await screen.findByText('Koleksi A');
    expect(apiMock).toHaveBeenCalledTimes(2);

    await fireEvent.click(screen.getByRole('button', { name: 'Tutup pemilih folder PikPak' }));
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
