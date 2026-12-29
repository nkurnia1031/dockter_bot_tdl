import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import UtilityPage from './UtilityPage.svelte';
import { session } from '$lib/session.svelte';

function readinessResponse(status: 'ready' | 'not_ready' = 'ready') {
  return new Response(JSON.stringify({
    profiles: [],
    runtime_readiness: {
      checked_at: '2026-10-23T10:00:00Z',
      workers: [{ name: 'local', status: 'success', checked_at: '2026-10-23T10:00:00Z', reason_code: '' }],
      cells: [{ worker: 'local', profile: null, runtime: 'utility', status, checked_at: '2026-10-23T10:00:00Z', reason_code: status === 'ready' ? '' : 'UTILITY_SCRIPT_MISSING' }]
    }
  }), { status: 200 });
}

describe('UtilityPage access controls', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    sessionStorage.clear();
  });

  it('uses the selected worker and submits without manual target verification', async () => {
    const requests: { url: string; method: string }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method });
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', url: 'http://worker-local', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return readinessResponse();
      if (url.endsWith('/utility/folders')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.includes('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [] }), { status: 200 });
      if (url.endsWith('/utility/jobs') && method === 'POST') return new Response(JSON.stringify({ id: 'utility-1', kind: 'utility', status: 'queued' }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    await session.restore();
    render(UtilityPage);
    expect(await screen.findByRole('combobox', { name: 'Worker target' })).toBeTruthy();
    expect(screen.queryByRole('status', { name: 'Kesiapan Utility' })).toBeNull();
    await fireEvent.click(await screen.findByRole('button', { name: 'Pilih' }));
    const nextButton = screen.getByRole('button', { name: /Lanjut/ }) as HTMLButtonElement;
    await waitFor(() => expect(nextButton.disabled).toBe(false));
    await fireEvent.click(nextButton);
    const submit = await screen.findByRole('button', { name: 'Jalankan utility' }) as HTMLButtonElement;
    await waitFor(() => expect(submit.disabled).toBe(false));
    await fireEvent.click(submit);

    expect(requests.some((item) => item.url.includes('/context/verify'))).toBe(false);
    expect(requests.some((item) => item.url.endsWith('/utility/jobs') && item.method === 'POST')).toBe(true);
  });

  it('does not gate Utility on a Profile scan runtime snapshot', async () => {
    const requests: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requests.push(url);
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', url: 'http://worker-local', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return readinessResponse('not_ready');
      if (url.endsWith('/utility/folders')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.includes('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [] }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    await session.restore();
    render(UtilityPage);
    expect(screen.queryByRole('status', { name: 'Kesiapan Utility' })).toBeNull();
    await fireEvent.click(await screen.findByRole('button', { name: 'Pilih' }));
    const nextButton = screen.getByRole('button', { name: /Lanjut/ }) as HTMLButtonElement;
    await waitFor(() => expect(nextButton.disabled).toBe(false));
    await fireEvent.click(nextButton);
    const submit = await screen.findByRole('button', { name: 'Jalankan utility' }) as HTMLButtonElement;
    await waitFor(() => expect(submit.disabled).toBe(false));
    await fireEvent.click(submit);
    expect(requests.some((url) => url.endsWith('/utility/jobs'))).toBe(true);
  });

  it('submits per-job video settings and uses the selected codec defaults', async () => {
    const submissions: any[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', url: 'http://worker-local', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return readinessResponse();
      if (url.endsWith('/utility/folders')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.includes('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [
        { name: 'video', path: '/workspace/video', kind: 'directory', files: 1, directories: 0, has_children: false }
      ] }), { status: 200 });
      if (url.endsWith('/utility/jobs') && method === 'POST') {
        submissions.push(body);
        return new Response(JSON.stringify({ id: 'video-job', kind: 'utility', status: 'queued' }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    await session.restore();
    render(UtilityPage);
    await fireEvent.click(await screen.findByRole('checkbox', { name: 'Pilih video' }));
    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    await fireEvent.change(await screen.findByRole('combobox', { name: 'Jenis operasi' }), {
      target: { value: 'video_convert' }
    });
    await fireEvent.change(screen.getByRole('combobox', { name: 'Codec video' }), {
      target: { value: 'h264' }
    });
    await fireEvent.change(screen.getByRole('combobox', { name: 'Resolusi video' }), {
      target: { value: 'original' }
    });
    await fireEvent.change(screen.getByRole('combobox', { name: 'Kecepatan encode' }), {
      target: { value: 'slow' }
    });
    await fireEvent.change(screen.getByRole('slider', { name: 'Kualitas video' }), {
      target: { value: '33' }
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Jalankan utility' }));

    await waitFor(() => expect(submissions).toHaveLength(1));
    expect(submissions[0]).toEqual({
      utility: 'video_convert',
      folders: ['/workspace/video'],
      worker: 'local',
      video_options: { codec: 'h264', resolution: 'original', crf: 18, speed: 'slow', cpu_mode: 'safe' }
    });
  });

  it('previews Flatten completely and submits a separate confirmed apply job', async () => {
    const requests: { url: string; method: string; body?: any }[] = [];
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      requests.push({ url, method, body });
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', url: 'http://worker-local', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return readinessResponse();
      if (url.endsWith('/utility/folders')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.includes('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [
        { name: 'demo', path: '/workspace/demo', kind: 'directory', files: 0, directories: 1, has_children: true }
      ] }), { status: 200 });
      if (url.endsWith('/utility/jobs') && method === 'POST') {
        return new Response(JSON.stringify({
          id: body.flatten_action === 'preview' ? 'preview-1' : 'apply-1',
          kind: 'utility', status: 'dispatched'
        }), { status: 200 });
      }
      if (url.endsWith('/jobs/preview-1')) return new Response(JSON.stringify({
        id: 'preview-1', kind: 'utility', status: 'succeeded',
        payload: { utility: 'flatten', flatten_action: 'preview' },
        result: { value: {
          summary: { moves: 3, deleted: 1, replaced: 1, suffixed: 2, skipped: 1, action_count: 5 },
          details: [{ folder: '/workspace/demo', flatten_preview: {
            fingerprint: 'a'.repeat(64), action_count: 5, moves: 3, deleted: 1, replaced: 1, suffixed: 2, skipped: 1,
            passes: [{ index: 1, actions: [
              { type: 'move', folder: 'single', source: 'single/file.txt', destination: 'file.txt', collision: false },
              { type: 'move', folder: 'different', source: 'different/file.txt', destination: 'file_2.txt', collision: true, collision_reason: 'different_size' },
              { type: 'replace', folder: 'same-size', source: 'same-size/file.txt', destination: 'file.txt', size: 10 },
              { type: 'merge', folder: 'wrapper', source: 'wrapper/demo', destination: 'demo', merge_summary: { added: 1, replaced: 0, suffixed: 1, merged_folders: 0 } },
              { type: 'skip_multiple', folder: 'many', item_count: 2 }
            ] }]
          } }]
        } }
      }), { status: 200 });
      if (url.endsWith('/jobs/apply-1')) return new Response(JSON.stringify({
        id: 'apply-1', kind: 'utility', status: 'succeeded', result: { value: {} }
      }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await session.restore();
    render(UtilityPage);
    await fireEvent.click(await screen.findByRole('checkbox', { name: 'Pilih demo' }));
    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    await fireEvent.change(await screen.findByRole('combobox', { name: 'Jenis operasi' }), {
      target: { value: 'flatten' }
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Preview Flatten' }));

    expect(await screen.findByRole('region', { name: 'Preview Flatten' })).toBeTruthy();
    expect(screen.getByText(/single\/file\.txt/)).toBeTruthy();
    expect(screen.getByText(/ukuran berbeda, file disimpan dengan suffix/)).toBeTruthy();
    expect(screen.getByText(/ukuran sama/)).toBeTruthy();
    expect(screen.getByText(/Gabungkan/)).toBeTruthy();
    expect(screen.getByText(/many/)).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Terapkan Flatten' }));
    await waitFor(() => expect(requests.some((item) =>
      item.url.endsWith('/utility/jobs') && item.body?.flatten_action === 'apply'
    )).toBe(true));
    const applyRequest = requests.find((item) =>
      item.url.endsWith('/utility/jobs') && item.body?.flatten_action === 'apply'
    );
    expect(applyRequest?.body?.folders).toEqual(['/workspace/demo']);
    expect(applyRequest?.body?.flatten_fingerprints).toEqual({ '/workspace/demo': 'a'.repeat(64) });
    expect(confirm).toHaveBeenCalledOnce();
    expect(await screen.findByText('Flatten selesai.')).toBeTruthy();
  });

  it('supports Mode CPU (Hemat default, Agresif with warning) for video_convert and media_pipeline', async () => {
    const requests: Array<{ url: string; method: string; body: any }> = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method || 'GET';
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      requests.push({ url, method, body });
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', url: 'http://worker-local', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return readinessResponse();
      if (url.endsWith('/utility/folders')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.includes('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [
        { name: 'videos', path: '/workspace/videos', kind: 'directory', files: 2, directories: 0, has_children: false }
      ] }), { status: 200 });
      if (url.endsWith('/utility/jobs') && method === 'POST') {
        return new Response(JSON.stringify({ id: 'conv-1', kind: 'utility', status: 'queued' }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await session.restore();
    render(UtilityPage);
    await fireEvent.click(await screen.findByRole('checkbox', { name: 'Pilih videos' }));
    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    await fireEvent.change(await screen.findByRole('combobox', { name: 'Jenis operasi' }), {
      target: { value: 'video_convert' }
    });

    const cpuModeSelect = screen.getByRole('combobox', { name: 'Mode CPU' }) as HTMLSelectElement;
    expect(cpuModeSelect.value).toBe('safe');
    expect(screen.queryByRole('note', { name: 'Peringatan Mode Agresif' })).toBeNull();

    await fireEvent.change(cpuModeSelect, { target: { value: 'aggressive' } });
    expect(screen.getByRole('note', { name: 'Peringatan Mode Agresif' })).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: 'Jalankan utility' }));
    await waitFor(() => expect(requests.some((r) => r.url.endsWith('/utility/jobs') && r.method === 'POST')).toBe(true));
    const videoReq = requests.find((r) => r.url.endsWith('/utility/jobs') && r.method === 'POST');
    expect(videoReq?.body?.video_options?.cpu_mode).toBe('aggressive');

    // Also appears for media_pipeline (Video + gambar)
    await fireEvent.change(screen.getByRole('combobox', { name: 'Jenis operasi' }), {
      target: { value: 'media_pipeline' }
    });
    expect(screen.getByRole('combobox', { name: 'Mode CPU' })).toBeTruthy();
  });

  it('supports per-job move_size override for Pindah/group, validates it, and omits blank override', async () => {
    const submissions: any[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', url: 'http://worker-local', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return readinessResponse();
      if (url.endsWith('/utility/folders')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.endsWith('/utility/settings')) return new Response(JSON.stringify({
        move_size: '4g', compress_size: '2g', rclone_destination: 'googledrive:backup', compress_password_configured: true
      }), { status: 200 });
      if (url.includes('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [
        { name: 'biasa', path: '/workspace/biasa', kind: 'directory', files: 2, directories: 0, has_children: false }
      ] }), { status: 200 });
      if (url.endsWith('/utility/jobs') && method === 'POST') {
        submissions.push(body);
        return new Response(JSON.stringify({ id: `pindah-${submissions.length}`, kind: 'utility', status: 'queued' }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await session.restore();
    render(UtilityPage);
    await fireEvent.click(await screen.findByRole('checkbox', { name: 'Pilih biasa' }));
    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));

    const moveSizeInput = await screen.findByLabelText(/Batas ukuran grup pindah/i) as HTMLInputElement;
    expect(moveSizeInput.value).toBe('');

    // Blank input omits move_size so backend inherits saved default.
    await fireEvent.click(screen.getByRole('button', { name: 'Jalankan utility' }));
    await waitFor(() => expect(submissions).toHaveLength(1));
    expect(submissions[0]).toEqual({
      utility: 'pindah',
      folders: ['/workspace/biasa'],
      worker: 'local'
    });

    // Invalid size is rejected client-side without submitting.
    await fireEvent.input(moveSizeInput, { target: { value: 'not-a-size' } });
    await fireEvent.click(await screen.findByRole('button', { name: 'Jalankan utility' }));
    expect(submissions).toHaveLength(1);
    expect(screen.getByRole('status').textContent).toMatch(/angka positif/i);

    // Valid size override is submitted.
    await fireEvent.input(moveSizeInput, { target: { value: '750m' } });
    await fireEvent.click(await screen.findByRole('button', { name: 'Jalankan utility' }));
    await waitFor(() => expect(submissions).toHaveLength(2));
    expect(submissions[1]).toEqual({
      utility: 'pindah',
      folders: ['/workspace/biasa'],
      worker: 'local',
      move_size: '750m'
    });
  });

  it('supports per-job compress_size and compress_password for Compress 7z and keeps Extract password', async () => {
    const submissions: any[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', url: 'http://worker-local', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return readinessResponse();
      if (url.endsWith('/utility/folders')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.endsWith('/utility/settings')) return new Response(JSON.stringify({
        move_size: '4g', compress_size: '2g', rclone_destination: 'googledrive:backup', compress_password_configured: true
      }), { status: 200 });
      if (url.includes('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [
        { name: 'biasa', path: '/workspace/biasa', kind: 'directory', files: 2, directories: 0, has_children: false }
      ] }), { status: 200 });
      if (url.endsWith('/utility/jobs') && method === 'POST') {
        submissions.push(body);
        return new Response(JSON.stringify({ id: `job-${submissions.length}`, kind: 'utility', status: 'queued' }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await session.restore();
    render(UtilityPage);
    await fireEvent.click(await screen.findByRole('checkbox', { name: 'Pilih biasa' }));
    await fireEvent.click(screen.getByRole('button', { name: /Lanjut/ }));
    await fireEvent.change(await screen.findByRole('combobox', { name: 'Jenis operasi' }), {
      target: { value: 'compress' }
    });

    expect(screen.queryByLabelText(/Batas ukuran grup pindah/i)).toBeNull();
    const compressSizeInput = screen.getByLabelText(/Ukuran volume arsip 7z/i) as HTMLInputElement;
    const compressPasswordInput = screen.getByLabelText(/Password arsip 7z/i) as HTMLInputElement;
    expect(compressPasswordInput.type).toBe('password');
    // No option to disable configured default password.
    expect(screen.queryByRole('checkbox', { name: /tanpa password|nonaktifkan password/i })).toBeNull();

    // Blank inputs omit both overrides so saved defaults apply.
    await fireEvent.click(screen.getByRole('button', { name: 'Jalankan utility' }));
    await waitFor(() => expect(submissions).toHaveLength(1));
    expect(submissions[0]).toEqual({
      utility: 'compress',
      folders: ['/workspace/biasa'],
      worker: 'local'
    });

    // Short password rejected client-side without submitting.
    await fireEvent.input(compressPasswordInput, { target: { value: 'short' } });
    await fireEvent.click(await screen.findByRole('button', { name: 'Jalankan utility' }));
    expect(submissions).toHaveLength(1);
    expect(screen.getByRole('status').textContent).toMatch(/8 sampai 128/i);

    // Valid compress_size + compress_password submitted and password cleared after submit.
    await fireEvent.input(compressSizeInput, { target: { value: '1.5g' } });
    await fireEvent.input(compressPasswordInput, { target: { value: 'override-secret-99' } });
    await fireEvent.click(await screen.findByRole('button', { name: 'Jalankan utility' }));
    await waitFor(() => expect(submissions).toHaveLength(2));
    expect(submissions[1]).toEqual({
      utility: 'compress',
      folders: ['/workspace/biasa'],
      worker: 'local',
      compress_size: '1.5g',
      compress_password: 'override-secret-99'
    });
    await waitFor(() => expect(compressPasswordInput.value).toBe(''));

    // Switch to Extract: keeps existing optional password input without compress/pindah overrides.
    await fireEvent.change(screen.getByRole('combobox', { name: 'Jenis operasi' }), {
      target: { value: 'extract' }
    });
    const extractPasswordInput = screen.getByLabelText(/^Password arsip$/i) as HTMLInputElement;
    await fireEvent.input(extractPasswordInput, { target: { value: 'extract-pw' } });
    await fireEvent.click(await screen.findByRole('button', { name: 'Jalankan utility' }));
    await waitFor(() => expect(submissions).toHaveLength(3));
    expect(submissions[2]).toEqual({
      utility: 'extract',
      folders: ['/workspace/biasa'],
      worker: 'local',
      password: 'extract-pw'
    });
  });

  it('transitions between Step 1 and Step 2 and preserves folder selections on back navigation', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', url: 'http://worker-local', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return readinessResponse();
      if (url.endsWith('/utility/folders')) return new Response(JSON.stringify({ items: ['/workspace/arsip'] }), { status: 200 });
      if (url.includes('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [
        { name: 'alpha', path: '/workspace/alpha', kind: 'directory', files: 3, directories: 0, has_children: false },
        { name: 'beta', path: '/workspace/beta', kind: 'directory', files: 1, directories: 0, has_children: false }
      ] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await session.restore();
    render(UtilityPage);

    const stepsNav = screen.getByTestId('utility-wizard-steps');
    expect(stepsNav.textContent).toContain('1. Pilih Worker & Folder');
    expect(stepsNav.textContent).toContain('2. Operasi & Opsi');

    // Step 1 starts with Lanjut disabled until a folder is selected.
    const nextButton = screen.getByRole('button', { name: /Lanjut/ }) as HTMLButtonElement;
    expect(nextButton.disabled).toBe(true);
    expect(screen.queryByRole('combobox', { name: 'Jenis operasi' })).toBeNull();

    // Select a folder from explorer and a saved folder chip.
    await fireEvent.click(await screen.findByRole('checkbox', { name: 'Pilih alpha' }));
    await fireEvent.click(await screen.findByRole('button', { name: '/workspace/arsip' }));
    await waitFor(() => expect(nextButton.disabled).toBe(false));
    expect(screen.getByText('2 folder dipilih')).toBeTruthy();

    // Advance to Step 2 and verify summary + operations controls.
    await fireEvent.click(nextButton);
    expect(await screen.findByRole('combobox', { name: 'Jenis operasi' })).toBeTruthy();
    expect(screen.getByText('Worker: local')).toBeTruthy();
    expect(screen.getByText('2 folder dipilih')).toBeTruthy();
    expect(screen.queryByRole('combobox', { name: 'Worker target' })).toBeNull();

    // Navigate back via Kembali and confirm selections are preserved.
    await fireEvent.click(screen.getByRole('button', { name: /Kembali/ }));
    const alphaCheckbox = await screen.findByRole('checkbox', { name: 'Pilih alpha' }) as HTMLInputElement;
    expect(alphaCheckbox.checked).toBe(true);
    expect(screen.getByText('2 folder dipilih')).toBeTruthy();
    expect((screen.getByRole('button', { name: /Lanjut/ }) as HTMLButtonElement).disabled).toBe(false);
  });
});
