import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import PikpakFolderPickerModal from './PikpakFolderPickerModal.svelte';
import RequestIndicator from './RequestIndicator.svelte';

describe('PikpakFolderPickerModal with RequestIndicator and real api()', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    cleanup();
  });

  it('loads folders exactly once without triggering a reactive loop via RequestIndicator and closes on Batal/X', async () => {
    const fetchMock = vi.fn().mockImplementation(
      () =>
        new Promise((resolve) => {
          setTimeout(() => {
            resolve(
              new Response(
                JSON.stringify({
                  account_id: 'pp-1',
                  parent_id: '',
                  items: [
                    {
                      id: 'f-1',
                      kind: 'drive#folder',
                      name: 'Koleksi A',
                      size: 0,
                      modified_time: '',
                    },
                  ],
                }),
                { status: 200, headers: { 'content-type': 'application/json' } }
              )
            );
          }, 10);
        })
    );
    globalThis.fetch = fetchMock as typeof fetch;

    // Mount RequestIndicator just like Shell.svelte does in production
    render(RequestIndicator);

    const onclose = vi.fn();
    const { rerender } = render(PikpakFolderPickerModal, {
      props: {
        open: true,
        accountId: 'pp-1',
        title: 'Import ke Akun PikPak',
        onclose,
        onconfirm: vi.fn(),
      },
    });

    await screen.findByText('Koleksi A');
    // Wait a moment to ensure no runaway re-fetches happen after the first response completes
    await new Promise((r) => setTimeout(r, 60));

    expect(fetchMock).toHaveBeenCalledTimes(1);

    await fireEvent.click(screen.getByRole('button', { name: 'Batal' }));
    expect(onclose).toHaveBeenCalledTimes(1);

    await fireEvent.click(screen.getByRole('button', { name: 'Tutup pemilih folder PikPak' }));
    expect(onclose).toHaveBeenCalledTimes(2);

    await rerender({
      open: false,
      accountId: 'pp-1',
      title: 'Import ke Akun PikPak',
      onclose,
      onconfirm: vi.fn(),
    });
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
