import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import WorkspaceExplorer from './WorkspaceExplorer.svelte';

describe('WorkspaceExplorer', () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it('renders workspace paths as folders and navigates using absolute paths', async () => {
    const fetcher = vi.fn(async (input: string) => {
      const path = new URL(input, 'https://ui.test').searchParams.get('path');
      return new Response(JSON.stringify(path === '/workspace/media'
        ? { path, items: [] }
        : { path: '/workspace', items: [{ name: 'media', path: '/workspace/media', kind: 'directory', files: 2, directories: 1 }] }), { status: 200 });
    });
    vi.stubGlobal('fetch', fetcher);
    render(WorkspaceExplorer);
    const media = await screen.findByText('media');
    expect(screen.queryByText('w')).toBeNull();
    await fireEvent.click(media);
    expect(await screen.findByText('/workspace/media')).toBeTruthy();
    expect(fetcher.mock.calls.some(([url]) => String(url).includes('path=%2Fworkspace%2Fmedia'))).toBe(true);
  });

  it('loads initialPath and resets back to /workspace when initialPath no longer exists', async () => {
    const { waitFor } = await import('@testing-library/svelte');
    const fetcher = vi.fn(async (input: string) => {
      const path = new URL(input, 'https://ui.test').searchParams.get('path');
      if (path === '/workspace/missing') {
        return new Response(JSON.stringify({ error: { message: 'Folder tidak ada' } }), { status: 404 });
      }
      if (path === '/workspace/biasa') {
        return new Response(
          JSON.stringify({
            path: '/workspace/biasa',
            items: [{ name: 'Sub', path: '/workspace/biasa/Sub', kind: 'directory', files: 1, directories: 0 }],
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ path: '/workspace', items: [] }), { status: 200 });
    });
    vi.stubGlobal('fetch', fetcher);

    const view = render(WorkspaceExplorer, { props: { worker: 'w1', initialPath: '/workspace/biasa' } });
    expect(await screen.findByText('/workspace/biasa')).toBeTruthy();
    expect(await screen.findByText('Sub')).toBeTruthy();
    view.unmount();

    render(WorkspaceExplorer, { props: { worker: 'w2', initialPath: '/workspace/missing' } });
    expect(await screen.findByText('/workspace')).toBeTruthy();
    await waitFor(() => {
      expect(fetcher.mock.calls.some(([url]) => String(url).includes('path=%2Fworkspace%2Fmissing'))).toBe(true);
      expect(fetcher.mock.calls.some(([url]) => String(url).includes('path=%2Fworkspace&worker=w2'))).toBe(true);
    });
  });

  it('uses explicit type=button on all buttons and preserves explicit selection across navigation for standalone callers', async () => {
    const fetcher = vi.fn(async (input: string) => {
      const path = new URL(input, 'https://ui.test').searchParams.get('path');
      if (path === '/workspace/media') {
        return new Response(JSON.stringify({ path: '/workspace/media', items: [] }), { status: 200 });
      }
      return new Response(
        JSON.stringify({
          path: '/workspace',
          items: [{ name: 'media', path: '/workspace/media', kind: 'directory', files: 2, directories: 1 }],
        }),
        { status: 200 }
      );
    });
    vi.stubGlobal('fetch', fetcher);

    const form = document.createElement('form');
    const onSubmit = vi.fn((event: SubmitEvent) => event.preventDefault());
    form.addEventListener('submit', onSubmit);
    document.body.appendChild(form);

    render(WorkspaceExplorer, { target: form, props: { single: true } });
    const mediaText = await screen.findByText('media');

    const buttons = Array.from(form.querySelectorAll('button'));
    expect(buttons.length).toBeGreaterThanOrEqual(5);
    expect(buttons.every((btn) => btn.getAttribute('type') === 'button')).toBe(true);

    // Select current /workspace via "Pilih", toggle off via "Batalkan", re-select, then navigate to /workspace/media
    const selectCurrentBtn = screen.getByRole('button', { name: 'Pilih' });
    await fireEvent.click(selectCurrentBtn);
    expect(screen.getByRole('button', { name: 'Batalkan' })).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Batalkan' }));
    expect(screen.getByRole('button', { name: 'Pilih' })).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: 'Pilih' }));
    expect(screen.getByRole('button', { name: '/workspace ×' })).toBeTruthy();

    await fireEvent.click(mediaText.closest('button')!);
    expect(await screen.findByText('/workspace/media')).toBeTruthy();
    // Navigating to inspect another folder preserves standalone selection
    expect(screen.getByRole('button', { name: '/workspace ×' })).toBeTruthy();
    expect(onSubmit).not.toHaveBeenCalled();

    form.remove();
  });
});
