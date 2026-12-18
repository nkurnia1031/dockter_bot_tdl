import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import DownloadsPage from './DownloadsPage.svelte';
import { session } from '$lib/session.svelte';
import { setGatewayMode } from '$lib/gateway-mode.svelte';

describe('DownloadsPage profile filter', () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  async function flushPromises() {
    for (let index = 0; index < 6; index += 1) await Promise.resolve();
  }

  async function restoreFullSession() {
    await session.restore();
    setGatewayMode('full');
    await session.refreshProfileCatalog();
  }

  it('keeps artifact and profile catalogs manual while idle', async () => {
    vi.useFakeTimers();
    const requests: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requests.push(url);
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [{ name: 'local', enabled: true }] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'], exclusive_worker: 'local' }]
      }), { status: 200 });
      if (url.includes('/downloads/artifacts?')) return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      if (url.includes('/jobs')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);
    await flushPromises();
    const profileInitial = requests.filter((url) => url.endsWith('/profiles/local')).length;
    const artifactsInitial = requests.filter((url) => url.includes('/downloads/artifacts?')).length;

    await vi.advanceTimersByTimeAsync(30_000);
    expect(requests.filter((url) => url.endsWith('/profiles/local'))).toHaveLength(profileInitial);
    expect(requests.filter((url) => url.includes('/downloads/artifacts?'))).toHaveLength(artifactsInitial);

    await fireEvent.click(screen.getByRole('button', { name: 'Refresh katalog unduhan' }));
    await flushPromises();
    expect(requests.filter((url) => url.endsWith('/profiles/local'))).toHaveLength(profileInitial + 1);
    expect(requests.filter((url) => url.includes('/downloads/artifacts?'))).toHaveLength(artifactsInitial + 2);
  });

  it('sends global reconcile scope and filters as query parameters', async () => {
    const requests: Array<{ url: string; method: string; body?: BodyInit | null }> = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method, body: init?.body });
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', enabled: true }, { name: 'remote-1', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({ profiles: [
        { name: 'archive', workers: ['remote-1'], exclusive_worker: 'remote-1' }
      ] }), { status: 200 });
      if (url.includes('/downloads/artifacts?')) return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      if (url.includes('/downloads/artifacts/reconcile')) return new Response(JSON.stringify({ jobs: [] }), { status: 200 });
      if (url.includes('/jobs')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);
    const profilePicker = await screen.findByLabelText('Profile') as HTMLSelectElement;
    await fireEvent.change(profilePicker, { target: { value: 'archive' } });
    const workerPicker = screen.getByLabelText('Worker / VPS') as HTMLSelectElement;
    await fireEvent.change(workerPicker, { target: { value: 'remote-1' } });
    await fireEvent.click(await screen.findByRole('button', { name: /Reconcile global/ }));

    await waitFor(() => expect(requests.some(({ url, method }) =>
      method === 'POST' && url.includes('/downloads/artifacts/reconcile')
    )).toBe(true));
    const request = requests.find(({ url, method }) =>
      method === 'POST' && url.includes('/downloads/artifacts/reconcile')
    );
    if (!request) throw new Error('Global reconcile request was not sent.');
    const params = new URL(request.url, 'http://localhost').searchParams;
    expect(params.get('scope')).toBe('global');
    expect(params.get('profile')).toBe('archive');
    expect(params.get('worker')).toBe('remote-1');
    expect(request?.body).toBeUndefined();
  });

  it('applies the pending status before the global 200-item limit', async () => {
    const target = {
      id: 'remote2-pending',
      filename: 'restore-me.json',
      profile: 'irang',
      worker: 'remote-2',
      status: 'pending',
      available: true,
      created_at: '2026-11-06T17:49:31Z'
    };
    const recentDownloaded = Array.from({ length: 200 }, (_, index) => ({
      id: `downloaded-${index}`,
      filename: `recent-${index}.json`,
      profile: 'default',
      worker: 'local',
      status: 'downloaded',
      available: true,
      created_at: `2026-11-07T${String(23 - Math.floor(index / 60)).padStart(2, '0')}:${String(59 - index % 60).padStart(2, '0')}:00Z`
    }));
    const catalog = [...recentDownloaded, target];
    const requests: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requests.push(url);
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
        profiles: ['default', 'irang']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', enabled: true }, { name: 'remote-2', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({ profiles: [] }), { status: 200 });
      if (url.includes('/downloads/artifacts?')) {
        const params = new URL(url, 'http://localhost').searchParams;
        const archived = params.get('archived') === 'true';
        const status = params.get('status');
        const matching = archived ? [] : catalog.filter(item => !status || item.status === status);
        const offset = Number(params.get('offset') || 0);
        const limit = Number(params.get('limit') || 50);
        return new Response(JSON.stringify({ items: matching.slice(offset, offset + limit), total: matching.length }), { status: 200 });
      }
      if (url.includes('/jobs')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);

    expect(await screen.findByText('restore-me.json')).toBeTruthy();
    expect(requests.some(url => new URL(url, 'http://localhost').searchParams.get('status') === 'pending')).toBe(true);
  });

  it('offers only verified catalog profiles and reloads with the selected catalog value', async () => {
    const requests: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      requests.push(`${init?.method || 'GET'} ${url}`);
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'identity-profile', worker_route: 'local' },
        profiles: ['identity-profile', 'stale-identity-profile']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'local', url: 'http://worker-local' },
        { name: 'remote-1', url: 'https://worker.example' }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({ profiles: [
        { name: 'remote-only', workers: ['remote-1'], exclusive_worker: 'remote-1' }
      ] }), { status: 200 });
      if (url.includes('/downloads/artifacts?')) return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      if (url.includes('/jobs')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);

    const profilePicker = await screen.findByLabelText('Profile') as HTMLSelectElement;
    expect([...profilePicker.options].map((option) => option.value)).toEqual(['', 'remote-only']);
    expect(profilePicker.innerHTML).toContain('remote-only (remote-1)');
    await fireEvent.change(profilePicker, { target: { value: 'remote-only' } });

    await waitFor(() => expect(requests.some((request) => request.includes('profile=remote-only'))).toBe(true));
  });

  it('keeps artifact actions available when the saved Profile scan is not ready', async () => {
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
        { name: 'local', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'], exclusive_worker: 'local' }],
        runtime_readiness: {
          checked_at: '2026-10-24T10:00:00Z',
          workers: [{ name: 'local', status: 'success' }],
          cells: [{ worker: 'local', profile: 'default', runtime: 'download', status: 'not_ready', checked_at: '2026-10-24T10:00:00Z', reason_code: 'PROFILE_CANARY_DOWNLOAD_FAILED' }]
        }
      }), { status: 200 });
      if (url.includes('/downloads/artifacts?') && url.includes('status=pending')) return new Response(JSON.stringify({ items: [
        { id: 'artifact-1', filename: 'backup.json', profile: 'default', worker: 'local', status: 'pending', available: true }
      ], total: 1 }), { status: 200 });
      if (url.includes('/downloads/artifacts?')) return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      if (url.endsWith('/downloads/batch') && method === 'POST') return new Response(JSON.stringify({ groups: [] }), { status: 200 });
      if (url.includes('/jobs')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);

    expect(await screen.findByText('Scan terakhir: belum siap')).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Mulai' }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('checkbox') as HTMLInputElement).disabled).toBe(false);
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai' }));
    await waitFor(() => expect(requests.some(({ url, method }) => url.endsWith('/downloads/batch') && method === 'POST')).toBe(true));
  });

  it('shows combined estimated media size in selection bar when artifacts are selected', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'ruth2', worker_route: 'bot.worker3.naufix.space' },
        profiles: ['ruth2']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'bot.worker3.naufix.space', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'ruth2', workers: ['bot.worker3.naufix.space'] }]
      }), { status: 200 });
      if (url.includes('/downloads/artifacts?') && url.includes('status=pending')) return new Response(JSON.stringify({ items: [
        { id: 'a1', filename: 'Media_mantan_2023-08-08.json', profile: 'ruth2', worker: 'bot.worker3.naufix.space', status: 'pending', available: true, expected_media_bytes: 1024 * 1024 * 1024, json_bytes: 4096 },
        { id: 'a2', filename: 'Media_mantan_2023-08-09.json', profile: 'ruth2', worker: 'bot.worker3.naufix.space', status: 'pending', available: true, expected_media_bytes: 512 * 1024 * 1024, json_bytes: 2048 }
      ], total: 2 }), { status: 200 });
      return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);

    expect(await screen.findByText('Media_mantan_2023-08-08.json')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Select all' }));

    expect(screen.getByText(/2 artifact dipilih · Est\. 1\.5 GB/)).toBeTruthy();
  });

  it('filters failed artifacts exclusively via the Failed tab', async () => {
    const requests: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requests.push(url);
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'ruth2', worker_route: 'bot.worker3.naufix.space' },
        profiles: ['ruth2']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'bot.worker3.naufix.space', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'ruth2', workers: ['bot.worker3.naufix.space'] }]
      }), { status: 200 });
      if (url.includes('/downloads/artifacts?') && url.includes('status=pending')) return new Response(JSON.stringify({ items: [
        { id: 'p1', filename: 'pending-only.json', profile: 'ruth2', worker: 'bot.worker3.naufix.space', status: 'pending', available: true }
      ], total: 1 }), { status: 200 });
      if (url.includes('/downloads/artifacts?') && url.includes('status=failed')) return new Response(JSON.stringify({ items: [
        { id: 'f1', filename: 'Media_mantan_2023-10-22.json', profile: 'ruth2', worker: 'bot.worker3.naufix.space', status: 'failed', available: true, expected_media_bytes: 128357579 }
      ], total: 1 }), { status: 200 });
      return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);

    expect(await screen.findByText('pending-only.json')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Failed' }));

    expect(await screen.findByText('Media_mantan_2023-10-22.json')).toBeTruthy();
    expect(screen.queryByText('pending-only.json')).toBeNull();
    expect(requests.some((u) => u.includes('/downloads/artifacts?') && u.includes('status=failed'))).toBe(true);
  });

  it('switches to Monitor Job automatically after starting a download and toggles advanced filters', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'ruth2', worker_route: 'bot.worker3.naufix.space' },
        profiles: ['ruth2']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'bot.worker3.naufix.space', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'ruth2', workers: ['bot.worker3.naufix.space'] }]
      }), { status: 200 });
      if (url.includes('/downloads/artifacts?') && url.includes('status=pending')) return new Response(JSON.stringify({ items: [
        { id: 'a1', filename: 'Media_mantan_2025-10-15.json', profile: 'ruth2', worker: 'bot.worker3.naufix.space', status: 'pending', available: true }
      ], total: 1 }), { status: 200 });
      if (url.endsWith('/downloads/batch') && method === 'POST') return new Response(JSON.stringify({ groups: [{ profile: 'ruth2', worker: 'bot.worker3.naufix.space', job_id: 'job-1' }] }), { status: 200 });
      if (url.includes('/jobs')) return new Response(JSON.stringify({ items: [
        { id: 'job-1', kind: 'download', status: 'running', profile: 'ruth2', worker: 'bot.worker3.naufix.space', created_at: '2026-12-08T09:00:00Z', progress: { phase: 'downloading', batch: { name: 'Media_mantan_2025-10-15.json' } } }
      ] }), { status: 200 });
      return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);

    expect(await screen.findByText('Media_mantan_2025-10-15.json')).toBeTruthy();
    // Active job 1-line summary bar should appear while on Antrean & Artifact tab
    expect(await screen.findByText(/1 job download berjalan/)).toBeTruthy();

    // Advanced filters collapsed by default, revealed on toggle
    expect(screen.queryByLabelText('Label')).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: /Filter lanjutan/ }));
    expect(screen.getByLabelText('Label')).toBeTruthy();
    expect(screen.getByLabelText('Referensi chat')).toBeTruthy();

    // Clicking Mulai switches workspace tab to Monitor Job automatically
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai' }));
    const monitorTab = screen.getByRole('tab', { name: /Monitor Job/ });
    await waitFor(() => expect(monitorTab.getAttribute('aria-selected')).toBe('true'));
  });

  it('paginates long artifact lists (20 per page by default) and navigates pages cleanly', async () => {
    const items = Array.from({ length: 25 }, (_, index) => ({
      id: `item-${index + 1}`,
      filename: `Media_mantan_2025-${String(index + 1).padStart(2, '0')}.json`,
      profile: 'ruth2',
      worker: 'bot.worker3.naufix.space',
      status: 'pending',
      available: true,
      created_at: `2026-12-08T00:${String(59 - index).padStart(2, '0')}:00Z`
    }));
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'ruth2', worker_route: 'bot.worker3.naufix.space' },
        profiles: ['ruth2']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
        { name: 'bot.worker3.naufix.space', enabled: true }
      ] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'ruth2', workers: ['bot.worker3.naufix.space'] }]
      }), { status: 200 });
      if (url.includes('/downloads/artifacts?') && url.includes('status=pending')) {
        return new Response(JSON.stringify({ items, total: items.length }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);

    expect(await screen.findByText('Media_mantan_2025-01.json')).toBeTruthy();
    expect(screen.getByText('Menampilkan 1–20 dari 25')).toBeTruthy();
    expect(screen.getByText('Hal 1 / 2')).toBeTruthy();
    expect(screen.queryByText('Media_mantan_2025-21.json')).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya →' }));
    expect(await screen.findByText('Media_mantan_2025-21.json')).toBeTruthy();
    expect(screen.getByText('Menampilkan 21–25 dari 25')).toBeTruthy();
    expect(screen.getByText('Hal 2 / 2')).toBeTruthy();
  });

  it('supports PikPak-style Shift+Click range select, page select, quick search, size filter, and sorting', async () => {
    const items = [
      { id: 'i1', filename: 'alpha-small.json', profile: 'ruth2', worker: 'w3', status: 'pending', available: true, expected_media_bytes: 50 * 1024 * 1024, created_at: '2026-12-08T01:00:00Z' },
      { id: 'i2', filename: 'beta-medium.json', profile: 'ruth2', worker: 'w3', status: 'pending', available: true, expected_media_bytes: 300 * 1024 * 1024, created_at: '2026-12-08T02:00:00Z' },
      { id: 'i3', filename: 'gamma-large.json', profile: 'ruth2', worker: 'w3', status: 'pending', available: true, expected_media_bytes: 2 * 1024 * 1024 * 1024, created_at: '2026-12-08T03:00:00Z' },
      { id: 'i4', filename: 'delta-small.json', profile: 'ruth2', worker: 'w3', status: 'pending', available: true, expected_media_bytes: 20 * 1024 * 1024, created_at: '2026-12-08T04:00:00Z' }
    ];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'ruth2', worker_route: 'w3' },
        profiles: ['ruth2']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [{ name: 'w3', enabled: true }] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({ profiles: [{ name: 'ruth2', workers: ['w3'] }] }), { status: 200 });
      if (url.includes('/downloads/artifacts?') && url.includes('status=pending')) {
        return new Response(JSON.stringify({ items, total: items.length }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);

    expect(await screen.findByText('alpha-small.json')).toBeTruthy();

    // Shift+Click range select from checkbox 0 to checkbox 2 -> selects 3 items
    const checkboxes = screen.getAllByRole('checkbox');
    await fireEvent.click(checkboxes[0]);
    await fireEvent.click(checkboxes[2], { shiftKey: true });
    expect(screen.getByText(/3 artifact dipilih/)).toBeTruthy();

    // Size filter: > 1 GB -> only gamma-large.json remains
    await fireEvent.change(screen.getByLabelText('Filter ukuran artifact'), { target: { value: 'large' } });
    expect(screen.getByText('gamma-large.json')).toBeTruthy();
    expect(screen.queryByText('alpha-small.json')).toBeNull();

    // Reset size filter + quick search
    await fireEvent.change(screen.getByLabelText('Filter ukuran artifact'), { target: { value: 'all' } });
    await fireEvent.input(screen.getByLabelText('Cari cepat artifact'), { target: { value: 'beta' } });
    expect(screen.getByText('beta-medium.json')).toBeTruthy();
    expect(screen.queryByText('gamma-large.json')).toBeNull();

    // Clear quick search + sort by Nama A->Z
    await fireEvent.input(screen.getByLabelText('Cari cepat artifact'), { target: { value: '' } });
    await fireEvent.change(screen.getByLabelText('Urutkan artifact'), { target: { value: 'name_asc' } });
    const renderedNames = screen.getAllByText(/\.json$/).map((el) => el.textContent);
    expect(renderedNames).toEqual(['alpha-small.json', 'beta-medium.json', 'delta-small.json', 'gamma-large.json']);
  });

  it('supports pointer-drag block select, preserves selections across filter/sort, clears cleanly, and marks partial sizes', async () => {
    const items = [
      { id: 'd1', filename: 'known-size.json', profile: 'ruth2', worker: 'w3', status: 'pending', available: true, expected_media_bytes: 512 * 1024 * 1024, created_at: '2026-12-08T01:00:00Z' },
      { id: 'd2', filename: 'unknown-size.json', profile: 'ruth2', worker: 'w3', status: 'pending', available: true, created_at: '2026-12-08T02:00:00Z' },
      { id: 'd3', filename: 'other-known.json', profile: 'ruth2', worker: 'w3', status: 'pending', available: true, expected_media_bytes: 256 * 1024 * 1024, created_at: '2026-12-08T03:00:00Z' }
    ];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        actor: { telegram_user_id: 42, profile: 'ruth2', worker_route: 'w3' },
        profiles: ['ruth2']
      }), { status: 200 });
      if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [{ name: 'w3', enabled: true }] }), { status: 200 });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({ profiles: [{ name: 'ruth2', workers: ['w3'] }] }), { status: 200 });
      if (url.includes('/downloads/artifacts?') && url.includes('status=pending')) {
        return new Response(JSON.stringify({ items, total: items.length }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
    }));

    await restoreFullSession();
    render(DownloadsPage);

    expect(await screen.findByText('known-size.json')).toBeTruthy();

    // Drag across first two rows (other-known.json and unknown-size.json, sorted modified_desc)
    const rows = screen.getAllByTestId('downloads-artifact-row');
    await fireEvent.pointerDown(rows[0], { button: 0 });
    await fireEvent.pointerEnter(rows[1]);
    await fireEvent.pointerUp(window);

    const bar = screen.getByTestId('downloads-selection-bar');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('2 artifact dipilih');
    expect(bar.textContent).toContain('Est. 256.0 MB+ (parsial)');

    // Search narrows visible rows, yet selection stays intact
    await fireEvent.input(screen.getByLabelText('Cari cepat artifact'), { target: { value: 'known-size' } });
    expect(screen.getByTestId('downloads-selection-bar').textContent).toContain('2 artifact dipilih');

    // Clear selection via shared Bersihkan button
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    expect(screen.queryByTestId('downloads-selection-bar')).toBeNull();
  });
});
