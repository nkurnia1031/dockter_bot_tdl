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

  it('supports search, metadata filter, sort, and pagination while preserving selections in multi-folder mode', async () => {
    const MIB = 1024 * 1024;
    const GIB = 1024 * MIB;
    const items = Array.from({ length: 12 }, (_, idx) => {
      const n = String(idx + 1).padStart(2, '0');
      const sizeBytes = idx === 0 ? 50 * MIB : idx === 1 ? 300 * MIB : idx === 2 ? 2 * GIB : (10 + idx) * MIB;
      return {
        name: `folder-${n}`,
        path: `/workspace/folder-${n}`,
        kind: 'directory',
        files: idx + 1,
        directories: 0,
        size_bytes: sizeBytes,
        modified_at: `2026-12-${String(10 + idx).padStart(2, '0')}T00:00:00Z`,
      };
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ path: '/workspace', items }), { status: 200 }))
    );

    render(WorkspaceExplorer, { props: { worker: 'w1' } });
    expect(await screen.findByText('folder-01')).toBeTruthy();

    // Select folder-01 on page 1
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih folder-01' }));
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('1 folder dipilih');

    // Search narrows visible rows while preserving selection
    const searchInput = screen.getByLabelText('Cari folder di workspace');
    await fireEvent.input(searchInput, { target: { value: 'folder-12' } });
    expect(screen.getByText('folder-12')).toBeTruthy();
    expect(screen.queryByText('folder-01')).toBeNull();
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('1 folder dipilih');

    // Clear search and filter by large (> 1 GiB) -> only folder-03 matches, folder-01 stays selected
    await fireEvent.input(searchInput, { target: { value: '' } });
    const sizeSelect = screen.getByLabelText('Filter ukuran folder');
    await fireEvent.change(sizeSelect, { target: { value: 'large' } });
    expect(screen.getByText('folder-03')).toBeTruthy();
    expect(screen.queryByText('folder-01')).toBeNull();
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('1 folder dipilih');

    // Reset size filter and sort by size_desc -> folder-03 (2 GiB) is first
    await fireEvent.change(sizeSelect, { target: { value: 'all' } });
    const sortSelect = screen.getByLabelText('Urutkan folder workspace');
    await fireEvent.change(sortSelect, { target: { value: 'size_desc' } });
    const rows = screen.getAllByTestId('workspace-folder-row');
    expect(rows[0].textContent).toContain('folder-03');
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('1 folder dipilih');

    // Navigate to page 2 -> selection from page 1 is preserved
    await fireEvent.change(sortSelect, { target: { value: 'name_asc' } });
    await fireEvent.click(screen.getByRole('button', { name: /Berikutnya/ }));
    expect(screen.getByText('folder-11')).toBeTruthy();
    expect(screen.getByText('folder-12')).toBeTruthy();
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('1 folder dipilih');
  });

  it('supports page selection and scopes select-all to the current folder', async () => {
    const rootItems = Array.from({ length: 12 }, (_, idx) => {
      const n = String(idx + 1).padStart(2, '0');
      return {
        name: `dir-${n}`,
        path: `/workspace/dir-${n}`,
        kind: 'directory',
        files: 1,
        directories: 0,
      };
    });
    const subItems = [
      { name: 'child-a', path: '/workspace/dir-01/child-a', kind: 'directory', files: 1, directories: 0 },
      { name: 'child-b', path: '/workspace/dir-01/child-b', kind: 'directory', files: 1, directories: 0 },
    ];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string) => {
        const path = new URL(input, 'https://ui.test').searchParams.get('path');
        return new Response(
          JSON.stringify(
            path === '/workspace/dir-01'
              ? { path: '/workspace/dir-01', items: subItems }
              : { path: '/workspace', items: rootItems }
          ),
          { status: 200 }
        );
      })
    );

    render(WorkspaceExplorer, { props: { worker: 'w1' } });
    expect(await screen.findByText('dir-01')).toBeTruthy();

    // Select current page (10 of 12)
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih halaman ini (10)' }));
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('10 folder dipilih');

    // Select all matching in current folder (12)
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih semua hasil (12)' }));
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('12 folder dipilih');

    // Navigate into /workspace/dir-01; previous 12 selections remain, select-all operates only on the 2 children
    await fireEvent.click(screen.getByText('dir-01'));
    expect(await screen.findByText('child-a')).toBeTruthy();
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('12 folder dipilih');

    const selectAllChildBtn = screen.getByRole('button', { name: 'Pilih semua hasil (2)' });
    await fireEvent.click(selectAllChildBtn);
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('14 folder dipilih');

    // Toggling select-all off removes only the 2 folders in the current folder
    await fireEvent.click(selectAllChildBtn);
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('12 folder dipilih');
  });

  it('supports Shift-click and pointer-drag block selection in multi-folder mode', async () => {
    const items = [
      { name: 'a-alpha', path: '/workspace/a-alpha', kind: 'directory', files: 1, directories: 0 },
      { name: 'b-beta', path: '/workspace/b-beta', kind: 'directory', files: 1, directories: 0 },
      { name: 'c-gamma', path: '/workspace/c-gamma', kind: 'directory', files: 1, directories: 0 },
      { name: 'd-delta', path: '/workspace/d-delta', kind: 'directory', files: 1, directories: 0 },
    ];
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ path: '/workspace', items }), { status: 200 }))
    );

    render(WorkspaceExplorer, { props: { worker: 'w1' } });
    expect(await screen.findByText('a-alpha')).toBeTruthy();

    // Shift-click range: a-alpha -> c-gamma selects a-alpha, b-beta, c-gamma
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih a-alpha' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih c-gamma' }), { shiftKey: true });
    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('3 folder dipilih');
    expect((screen.getByRole('checkbox', { name: 'Pilih b-beta' }) as HTMLInputElement).checked).toBe(true);
    expect((screen.getByRole('checkbox', { name: 'Pilih d-delta' }) as HTMLInputElement).checked).toBe(false);

    // Clear selection
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    expect(screen.queryByTestId('workspace-selection-bar')).toBeNull();

    // Pointer-drag range: b-beta -> d-delta selects b-beta, c-gamma, d-delta
    const rows = screen.getAllByTestId('workspace-folder-row');
    await fireEvent.pointerDown(rows[1], { button: 0, pointerType: 'mouse', isPrimary: true });
    await fireEvent.pointerEnter(rows[3]);
    await fireEvent.pointerUp(window);

    expect(screen.getByTestId('workspace-selection-bar').textContent).toContain('3 folder dipilih');
    expect((screen.getByRole('checkbox', { name: 'Pilih a-alpha' }) as HTMLInputElement).checked).toBe(false);
    expect((screen.getByRole('checkbox', { name: 'Pilih b-beta' }) as HTMLInputElement).checked).toBe(true);
    expect((screen.getByRole('checkbox', { name: 'Pilih c-gamma' }) as HTMLInputElement).checked).toBe(true);
    expect((screen.getByRole('checkbox', { name: 'Pilih d-delta' }) as HTMLInputElement).checked).toBe(true);
  });

  it('shows selected folder count and recursive total size and labels incomplete totals', async () => {
    const MIB = 1024 * 1024;
    const items = [
      { name: 'known-a', path: '/workspace/known-a', kind: 'directory', files: 3, directories: 0, size_bytes: 200 * MIB },
      { name: 'known-b', path: '/workspace/known-b', kind: 'directory', files: 2, directories: 0, size_bytes: 100 * MIB },
      { name: 'partial-c', path: '/workspace/partial-c', kind: 'directory', files: 1, directories: 0, size_bytes: 50 * MIB, size_incomplete: true },
      { name: 'unknown-d', path: '/workspace/unknown-d', kind: 'directory', files: 4, directories: 0 },
    ];
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ path: '/workspace', items }), { status: 200 }))
    );

    render(WorkspaceExplorer, { props: { worker: 'w1' } });
    expect(await screen.findByText('known-a')).toBeTruthy();

    // Complete recursive metadata
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih known-a' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih known-b' }));
    let bar = screen.getByTestId('workspace-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('false');
    expect(bar.textContent).toContain('2 folder dipilih');
    expect(bar.textContent).toContain('300 MiB');

    // Mixed known + incomplete metadata
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih partial-c' }));
    bar = screen.getByTestId('workspace-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('3 folder dipilih');
    expect(bar.textContent).toContain('350 MiB+ (parsial)');

    // Unknown-only metadata
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih unknown-d' }));
    bar = screen.getByTestId('workspace-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('1 folder dipilih');
    expect(bar.textContent).toContain('ukuran parsial');
  });

  it('omits multi-select controls and preserves single-folder radio behavior and path validation in single mode', async () => {
    const fetcher = vi.fn(async (_input: string) =>
      new Response(
        JSON.stringify({
          path: '/workspace',
          items: [
            { name: 'dest-a', path: '/workspace/dest-a', kind: 'directory', files: 1, directories: 0, size_bytes: 1024 },
            { name: 'dest-b', path: '/workspace/dest-b', kind: 'directory', files: 2, directories: 0, size_bytes: 2048 },
          ],
        }),
        { status: 200 }
      )
    );
    vi.stubGlobal('fetch', fetcher);

    render(WorkspaceExplorer, {
      props: { single: true, worker: 'w1', initialPath: '/workspace/../etc/passwd' },
    });
    expect(await screen.findByText('dest-a')).toBeTruthy();

    // Path validation fell back to /workspace
    expect(fetcher.mock.calls.some(([url]) => String(url).includes('path=%2Fworkspace&worker=w1'))).toBe(true);

    // No multi-select controls in single-folder mode
    expect(screen.queryByLabelText('Cari folder di workspace')).toBeNull();
    expect(screen.queryByRole('button', { name: /Pilih halaman ini/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Pilih semua hasil/ })).toBeNull();
    expect(screen.queryByTestId('workspace-selection-bar')).toBeNull();

    // Single radio selection replaces previous choice
    const radioA = screen.getByRole('radio', { name: 'Pilih dest-a' }) as HTMLInputElement;
    const radioB = screen.getByRole('radio', { name: 'Pilih dest-b' }) as HTMLInputElement;
    await fireEvent.click(radioA);
    expect(radioA.checked).toBe(true);
    expect(screen.getByRole('button', { name: '/workspace/dest-a ×' })).toBeTruthy();

    await fireEvent.click(radioB);
    expect(radioA.checked).toBe(false);
    expect(radioB.checked).toBe(true);
    expect(screen.queryByRole('button', { name: '/workspace/dest-a ×' })).toBeNull();
    expect(screen.getByRole('button', { name: '/workspace/dest-b ×' })).toBeTruthy();
  });
});
