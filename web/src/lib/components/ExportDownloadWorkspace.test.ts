import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const navState = vi.hoisted(() => ({
  url: new URL('https://ui.test/export-download/'),
  goto: vi.fn(),
  notify: () => {},
}));

vi.mock('$app/state', async () => {
  const { createSubscriber } = await import('svelte/reactivity');
  let update = () => {};
  const subscribe = createSubscriber((u) => {
    update = u;
    return () => {
      update = () => {};
    };
  });
  navState.notify = () => update();
  return {
    page: {
      get url() {
        subscribe();
        return navState.url;
      },
    },
  };
});

vi.mock('$app/navigation', () => ({
  goto: (target: string, opts?: Record<string, unknown>) => {
    navState.goto(target, opts);
    navState.url = new URL(target, 'https://ui.test');
    navState.notify();
    return Promise.resolve();
  },
}));

import ExportDownloadWorkspace from './ExportDownloadWorkspace.svelte';

describe('ExportDownloadWorkspace', () => {
  beforeEach(() => {
    navState.url = new URL('https://ui.test/export-download/');
    navState.notify();
    navState.goto.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function stubWorkspaceFetch(requests: string[]) {
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      requests.push(url);
      if (url.includes('/downloads/artifacts?')) {
        const parsed = new URL(url, 'http://local.test');
        const exportJobId = parsed.searchParams.get('export_job_id');
        if (exportJobId === 'offline') return new Response('offline', { status: 503 });
        if (exportJobId === 'exp-123') {
          return new Response(JSON.stringify({
            items: [
              { id: 'art-1', filename: 'from-exp-123.json', profile: 'default', worker: 'local', status: 'pending', export_job_id: 'exp-123', available: true },
            ],
            total: 1,
          }), { status: 200 });
        }
        return new Response(JSON.stringify({
          items: [
            { id: 'art-1', filename: 'from-exp-123.json', profile: 'default', worker: 'local', status: 'pending', export_job_id: 'exp-123', available: true },
            { id: 'art-2', filename: 'other-general.json', profile: 'default', worker: 'local', status: 'pending', export_job_id: 'exp-999', available: true },
          ],
          total: 2,
        }), { status: 200 });
      }
      if (url.includes('/sources') || url.includes('/labels')) {
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      if (url.includes('/jobs')) {
        return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));
  }

  it('defaults to Export, supports keyboard tab navigation, and preserves panel state across switches', async () => {
    const requests: string[] = [];
    stubWorkspaceFetch(requests);

    render(ExportDownloadWorkspace);

    const exportTab = screen.getByRole('tab', { name: 'Export' });
    const downloadTab = screen.getByRole('tab', { name: 'Download' });
    expect(exportTab.getAttribute('aria-selected')).toBe('true');
    expect(downloadTab.getAttribute('aria-selected')).toBe('false');

    // Type a draft into Export chat_ref input
    const chatInput = screen.getByPlaceholderText('@iyear · 123456789 · https://t.me/iyear · +1 123456789') as HTMLInputElement;
    await fireEvent.input(chatInput, { target: { value: '@my_draft_channel' } });

    // Keyboard ArrowRight switches to Download tab
    await fireEvent.keyDown(exportTab, { key: 'ArrowRight' });
    await waitFor(() => {
      expect(navState.goto).toHaveBeenCalledWith('/export-download/?tab=download', expect.objectContaining({ reset: false }));
    });
    expect(downloadTab.getAttribute('aria-selected')).toBe('true');

    // Switch back via Home key -> draft is preserved!
    await fireEvent.keyDown(downloadTab, { key: 'Home' });
    await waitFor(() => {
      expect(exportTab.getAttribute('aria-selected')).toBe('true');
    });
    expect(chatInput.value).toBe('@my_draft_channel');
  });

  it('falls back safely on invalid tab query and navigates from legacy routes to canonical workspace', async () => {
    const requests: string[] = [];
    stubWorkspaceFetch(requests);
    navState.url = new URL('https://ui.test/export-download/?tab=invalid_tab');

    render(ExportDownloadWorkspace);
    expect(screen.getByRole('tab', { name: 'Export' }).getAttribute('aria-selected')).toBe('true');
    cleanup();

    navState.url = new URL('https://ui.test/downloads/?export_job_id=exp-123');
    render(ExportDownloadWorkspace, { initialTab: 'download', legacyRoute: true });
    expect(navState.goto).toHaveBeenCalledWith('/export-download/?export_job_id=exp-123&tab=download',
      expect.objectContaining({ replace: true, reset: false }));
    cleanup();
    render(ExportDownloadWorkspace);
    await screen.findByText('from-exp-123.json');
    await fireEvent.click(screen.getByRole('tab', { name: 'Export' }));
    await fireEvent.click(screen.getByRole('tab', { name: 'Download' }));
    expect(navState.url.searchParams.get('export_job_id')).toBe('exp-123');
  });

  it('removes previous artifacts when the new export fails to load', async () => {
    const requests: string[] = [];
    stubWorkspaceFetch(requests);
    navState.url = new URL('https://ui.test/export-download/?tab=download&export_job_id=exp-123');
    render(ExportDownloadWorkspace);
    await screen.findByText('from-exp-123.json');
    navState.url = new URL('https://ui.test/export-download/?tab=download&export_job_id=offline');
    navState.notify();
    await waitFor(() => expect(requests.some(url => url.includes('export_job_id=offline'))).toBe(true));
    expect(screen.queryByText('from-exp-123.json')).toBeNull();
  });

  it('filters Download artifacts by export_job_id deep link and clears filter back to general catalog', async () => {
    const requests: string[] = [];
    stubWorkspaceFetch(requests);
    navState.url = new URL('https://ui.test/export-download/?tab=download&export_job_id=exp-123');

    render(ExportDownloadWorkspace);

    expect(await screen.findByText('from-exp-123.json')).toBeTruthy();
    expect(screen.queryByText('other-general.json')).toBeNull();
    expect(screen.getByRole('status', { name: 'Filter hasil Export aktif' }).textContent).toContain('#exp-123');

    await fireEvent.click(screen.getByRole('button', { name: 'Hapus filter' }));

    expect(await screen.findByText('other-general.json')).toBeTruthy();
    expect(navState.goto).toHaveBeenCalledWith('/export-download/?tab=download', expect.objectContaining({ replace: true, reset: false }));
  });
});
