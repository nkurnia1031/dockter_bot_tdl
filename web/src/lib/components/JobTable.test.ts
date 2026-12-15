import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import JobTable from './JobTable.svelte';
import { setGatewayMode } from '$lib/gateway-mode.svelte';
import { jobMonitor } from '$lib/job-monitor.svelte';

describe('JobTable', () => {
  const dialogMethodDescriptors = Object.fromEntries(['showModal', 'close'].map((name) => [name, Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, name)]));
  const visibilityStateDescriptor = Object.getOwnPropertyDescriptor(document, 'visibilityState');
  afterEach(() => {
    cleanup();
    setGatewayMode('full');
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    if (visibilityStateDescriptor) Object.defineProperty(document, 'visibilityState', visibilityStateDescriptor);
    else delete (document as any).visibilityState;
    for (const [name, descriptor] of Object.entries(dialogMethodDescriptors)) {
      if (descriptor) Object.defineProperty(HTMLDialogElement.prototype, name, descriptor);
      else delete (HTMLDialogElement.prototype as any)[name];
    }
  });

  async function flushPromises() {
    for (let index = 0; index < 6; index += 1) await Promise.resolve();
  }

  it('shows an accessible empty state and global terminate action', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ items: [] }), { status: 200 })));
    render(JobTable, { title: 'Daftar aktivitas' });
    expect(await screen.findByText('Belum ada job.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Terminate semua aktif' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Refresh daftar job' })).toBeTruthy();
  });

  it('restores a completed backup verification report from history with a download action', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const report = { worker: 'remote-2', profile: 'default', run_id: 'run-123', status: 'verified' };
    const job = {
      id: 'backup-verify-1', kind: 'backup_verify', status: 'succeeded', profile: 'default', worker: 'remote-2',
      result: { value: { report } }, updated_at: '2026-10-11T08:00:00Z'
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.endsWith('/jobs/backup-verify-1')) return new Response(JSON.stringify(job), { status: 200 });
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [job] }), { status: 200 });
      if (url.includes('/events') || url.includes('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));
    render(JobTable, { kind: 'backup_verify', view: 'history' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));
    expect(await screen.findByText('Unduh JSON verifikasi')).toBeTruthy();
  });

  it('uses Download and Export labels in operator worker logs without changing the raw API record', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const job = {
      id: 'export-log-1', kind: 'export', status: 'failed', profile: 'default', worker: 'local',
      created_at: '2026-10-13T00:00:00Z', updated_at: '2026-10-13T00:00:01Z'
    };
    const rawCommand = 'tdl --storage type=bolt,path=/data/user1/.tdl/data -n default chat export';
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [job] }), { status: 200 });
      if (url.endsWith('/jobs/export-log-1')) return new Response(JSON.stringify(job), { status: 200 });
      if (url.endsWith('/log-snapshot')) return new Response(JSON.stringify({ log: { lines: [rawCommand], order: 'oldest_first' } }), { status: 200 });
      if (url.endsWith('/events?after_sequence=0')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(JobTable, { kind: 'export', view: 'history' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Log' }));

    const log = await screen.findByText(/tdl --storage/);
    expect(log.textContent).toContain('Export');
    expect(log.textContent).toContain('[lane Export]');
    expect(log.textContent).toContain('/data/user1/.tdl/data');
    expect(rawCommand).toContain('/data/user1/.tdl');
  });

  it('filters Quick Mode globally and retries a failed attempt', async () => {
    const calls: { url: string; method?: string }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, method: init?.method });
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [{ id: 'failed-1', kind: 'export', status: 'failed', profile: 'archive', worker: 'remote-1', updated_at: '2026-09-17T00:00:00Z', error: { message: 'gagal upload' } }] }), { status: 200 });
      if (url.endsWith('/retry')) return new Response(JSON.stringify({ id: 'retry-1', status: 'queued' }), { status: 200 });
      if (url.includes('/events') || url.includes('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(JobTable, { kind: 'export', scope: 'global', quickMode: true, retryable: true });
    const retryButton = await screen.findByRole('button', { name: 'Retry' });
    await fireEvent.click(retryButton);

    expect(calls.some((call) => call.url.includes('scope=global') && call.url.includes('kind=export') && call.url.includes('quick_mode=true'))).toBe(true);
    expect(calls.some((call) => call.url.endsWith('/retry') && call.method === 'POST')).toBe(true);
  });

  it('shows TTS titles and a legacy fallback directly in history rows', async () => {
    const jobs = [
      {
        id: 'tts-with-title', kind: 'tts', status: 'succeeded', worker: 'local',
        payload: { title: 'Narasi: Ringkasan Perjalanan' }, updated_at: '2026-10-15T00:00:00Z'
      },
      {
        id: 'tts-without-title', kind: 'tts', status: 'failed', worker: 'remote-1',
        payload: {}, updated_at: '2026-10-14T00:00:00Z'
      }
    ];
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: jobs }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(JobTable, { kind: 'tts', view: 'history' });

    expect(await screen.findByRole('heading', { name: 'Narasi: Ringkasan Perjalanan' })).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Judul tidak tersedia' })).toBeTruthy();
    expect(screen.getAllByRole('button', { name: 'Report' })).toHaveLength(2);
  });

  it('shows per-file Storage outcomes and retries only after safe-file confirmation', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const calls: { url: string; method?: string }[] = [];
    const job = {
      id: 'storage-1', kind: 'storage_upload', status: 'failed', profile: 'default', worker: 'local',
      created_at: '2026-10-14T00:00:00Z', updated_at: '2026-10-14T00:00:01Z', retryable: true,
      result: { value: { outcome: 'partial_failure', items: [
        { path: 'safe.txt', name: 'safe.txt', status: 'failed', attempt: 1, retryable: true, error: 'File gagal sebelum dikirim.' },
        { path: 'ambiguous.txt', name: 'ambiguous.txt', status: 'needs_reconciliation', upload_status: 'needs_reconciliation', cleanup_status: 'retained_ambiguous', attempt: 2, profile: 'archive', retryable: false, error: 'Hasil belum pasti.' },
        { path: 'changed.txt', name: 'changed.txt', status: 'succeeded', upload_status: 'succeeded', cleanup_status: 'skipped_source_changed', attempt: 1, retryable: false },
        { path: 'exists.txt', name: 'exists.txt', status: 'skipped', upload_status: 'skipped', cleanup_status: 'retained_existing_target', reason_code: 'STORAGE_TARGET_EXISTS', reason: 'File sudah ada di tujuan; file dilewati tanpa menimpa.', attempt: 1, retryable: false },
      ] } }
    };
    vi.stubGlobal('confirm', vi.fn(() => true));
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, method: init?.method });
      if (url.includes('/jobs?')) {
        const query = new URL(url, 'http://localhost').searchParams;
        const kinds = (query.get('kind') || '').split(',');
        return new Response(JSON.stringify({ items: kinds.includes('storage_upload') ? [job] : [] }), { status: 200 });
      }
      if (url.endsWith('/jobs/storage-1')) return new Response(JSON.stringify(job), { status: 200 });
      if (url.endsWith('/events?after_sequence=0') || url.endsWith('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.endsWith('/retry')) return new Response(JSON.stringify({ id: 'storage-2', status: 'queued' }), { status: 200 });
      if (url.endsWith('/reconcile')) return new Response(JSON.stringify({ id: 'reconcile-1', status: 'queued' }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(JobTable, { kind: 'storage_upload', retryable: true, view: 'history' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Retry file aman' }));

    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining('File dengan hasil ambigu tidak ikut dikirim'));
    expect(calls.some((call) => call.url.endsWith('/jobs/storage-1/retry') && call.method === 'POST')).toBe(true);
    await fireEvent.click(await screen.findByRole('button', { name: 'Rekonsiliasi' }));
    expect(calls.some((call) => call.url.endsWith('/jobs/storage-1/reconcile') && call.method === 'POST')).toBe(true);
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));
    expect(await screen.findByText('Hasil per file')).toBeTruthy();
    expect(screen.getByText('safe.txt')).toBeTruthy();
    expect(screen.getByText('ambiguous.txt')).toBeTruthy();
    expect(screen.getByText('Perlu verifikasi')).toBeTruthy();
    expect(screen.getByText('Upload: Perlu verifikasi')).toBeTruthy();
    expect(screen.getByText('Sumber: Dilewati · sumber berubah')).toBeTruthy();
    expect(screen.queryByText('exists.txt')).toBeNull();
  });

  it('verifies one Storage file, keeps incomplete results ambiguous, and retries only a confirmed missing file', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const source: Record<string, any> = {
      id: 'storage-item-actions', kind: 'storage_upload', status: 'failed', profile: 'default', worker: 'local',
      created_at: '2026-10-14T00:00:00Z', updated_at: '2026-10-14T00:00:01Z',
      result: { value: { items: [
        { path: 'confirmed-missing.zip', name: 'confirmed-missing.zip', status: 'needs_reconciliation', retryable: false },
        { path: 'still-ambiguous.zip', name: 'still-ambiguous.zip', status: 'needs_reconciliation', retryable: false },
      ] } }
    };
    const calls: { url: string; method?: string }[] = [];
    let activeReconciliation: Record<string, any> | null = null;
    let verifiedIndex: number | null = null;
    vi.stubGlobal('confirm', vi.fn(() => true));
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, method: init?.method });
      if (url.includes('/jobs?')) {
        const query = new URL(url, 'http://localhost').searchParams;
        const kinds = (query.get('kind') || '').split(',');
        const items: Record<string, any>[] = [];
        if (kinds.includes('storage_upload')) items.push(source);
        if (kinds.includes('storage_reconcile') && activeReconciliation) items.push(activeReconciliation);
        return new Response(JSON.stringify({ items }), { status: 200 });
      }
      if (url.endsWith('/jobs/storage-item-actions')) return new Response(JSON.stringify(source), { status: 200 });
      if (url.endsWith('/events?after_sequence=0') || url.endsWith('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.includes('/jobs/storage-item-actions/reconcile?item_index=')) {
        verifiedIndex = Number(new URL(url, 'http://localhost').searchParams.get('item_index'));
        activeReconciliation = {
          id: `storage-reconcile-${verifiedIndex}`, kind: 'storage_reconcile', status: 'running',
          payload: { source_job_id: source.id, item_index: verifiedIndex },
        };
        return new Response(JSON.stringify(activeReconciliation), { status: 200 });
      }
      if (url.includes('/jobs/storage-item-actions/retry?item_index=')) {
        source.result.value.items[0] = {
          ...source.result.value.items[0],
          status: 'retrying',
          retryable: false,
          retry_job_id: 'storage-item-retry',
        };
        return new Response(JSON.stringify({ id: 'storage-item-retry', status: 'queued' }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(JobTable, { kind: 'storage_upload', retryable: true, view: 'history' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));
    const ambiguousRow = screen.getByText('still-ambiguous.zip').closest('article')!;
    await fireEvent.click(within(ambiguousRow).getByRole('button', { name: 'Verifikasi file' }));

    expect(calls.some((call) => call.url.endsWith('/jobs/storage-item-actions/reconcile?item_index=1') && call.method === 'POST')).toBe(true);
    expect(verifiedIndex).toBe(1);
    expect(await within(ambiguousRow).findByRole('button', { name: 'Memverifikasi…' })).toBeTruthy();
    expect(within(ambiguousRow).getByRole('button', { name: 'Memverifikasi…' })).toHaveProperty('disabled', true);

    activeReconciliation = null;
    window.dispatchEvent(new CustomEvent('tme3:job-finished'));
    await waitFor(() => expect(within(ambiguousRow).getByRole('button', { name: 'Verifikasi file' })).toBeTruthy());
    expect(within(ambiguousRow).queryByRole('button', { name: 'Retry file' })).toBeNull();

    const missingRow = screen.getByText('confirmed-missing.zip').closest('article')!;
    await fireEvent.click(within(missingRow).getByRole('button', { name: 'Verifikasi file' }));
    expect(calls.some((call) => call.url.endsWith('/jobs/storage-item-actions/reconcile?item_index=0') && call.method === 'POST')).toBe(true);
    activeReconciliation = null;
    source.result.value.items[0] = {
      ...source.result.value.items[0],
      status: 'failed',
      retryable: true,
      error: 'Ekspor lengkap tidak menemukan file.',
      reconciliation: { job_id: 'storage-reconcile-0', status: 'failed', match_count: 0 },
    };
    window.dispatchEvent(new CustomEvent('tme3:job-finished'));

    const retryButton = await within(missingRow).findByRole('button', { name: 'Retry file' });
    await fireEvent.click(retryButton);
    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining('file ini saja'));
    expect(calls.some((call) => call.url.endsWith('/jobs/storage-item-actions/retry?item_index=0') && call.method === 'POST')).toBe(true);
    const retryingButton = await within(missingRow).findByRole('button', { name: 'Retry berjalan' });
    expect(retryingButton).toHaveProperty('disabled', true);
    expect(within(ambiguousRow).queryByRole('button', { name: 'Retry file' })).toBeNull();
  });

  it('exposes per-file verification and safe retry actions for Rclone uploads', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const source = {
      id: 'rclone-item-actions', kind: 'storage_upload', status: 'failed',
      profile: 'default', worker: 'local', payload: { provider: 'rclone' },
      created_at: '2026-10-14T00:00:00Z', updated_at: '2026-10-14T00:00:01Z',
      result: { value: { items: [
        { path: 'archive/file.bin', name: 'file.bin', target_path: 'backup/archive/file.bin', status: 'needs_reconciliation', retryable: false },
        { path: 'archive/other.bin', name: 'other.bin', status: 'failed', retryable: true,
          target_path: 'backup/archive/other.bin', reconciliation: { job_id: 'old-reconcile', status: 'failed', match_count: 0 } },
      ] } },
    };
    const calls: { url: string; method?: string }[] = [];
    vi.stubGlobal('confirm', vi.fn(() => true));
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, method: init?.method });
      if (url.includes('/jobs?')) {
        return new Response(JSON.stringify({ items: url.includes('kind=storage_upload') ? [source] : [] }), { status: 200 });
      }
      if (url.endsWith('/jobs/rclone-item-actions')) return new Response(JSON.stringify(source), { status: 200 });
      if (url.endsWith('/events?after_sequence=0') || url.endsWith('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.endsWith('/jobs/rclone-item-actions/reconcile?item_index=0')) return new Response(JSON.stringify({ id: 'rclone-reconcile', status: 'queued' }), { status: 200 });
      if (url.endsWith('/jobs/rclone-item-actions/retry?item_index=1')) return new Response(JSON.stringify({ id: 'rclone-retry', status: 'queued' }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(JobTable, { kind: 'storage_upload', retryable: true, view: 'history' });
    const historyRow = (await screen.findByText('#rclone-i')).closest('article')!;
    await fireEvent.click(within(historyRow).getByRole('button', { name: 'Rekonsiliasi' }));
    expect(calls.some((call) => call.url.endsWith('/jobs/rclone-item-actions/reconcile') && call.method === 'POST')).toBe(true);
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));

    const ambiguousRow = screen.getByText('file.bin').closest('article')!;
    await fireEvent.click(within(ambiguousRow).getByRole('button', { name: 'Verifikasi file' }));
    expect(calls.some((call) => call.url.endsWith('/jobs/rclone-item-actions/reconcile?item_index=0') && call.method === 'POST')).toBe(true);

    const missingRow = screen.getByText('other.bin').closest('article')!;
    await fireEvent.click(within(missingRow).getByRole('button', { name: 'Retry file' }));
    expect(calls.some((call) => call.url.endsWith('/jobs/rclone-item-actions/retry?item_index=1') && call.method === 'POST')).toBe(true);
  });

  it('shows completed Storage download results per file in the report', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const job = {
      id: 'storage-download-1', kind: 'storage_download', status: 'failed', profile: 'default', worker: 'remote-1',
      created_at: '2026-10-14T00:00:00Z', updated_at: '2026-10-14T00:00:01Z',
      result: { value: {
        outcome: 'partial_failure', succeeded: 1, failed: 1, cancelled_items: 0, public_links_failed: 0,
        items: [
          { name: 'report.pdf', relative_path: 'Reports/2026/report.pdf', download_status: 'succeeded', link_status: 'succeeded', public_url: 'https://files.example.test/public/download/' + 'a'.repeat(43) },
          { name: 'existing.zip', relative_path: 'Reports/existing.zip', download_status: 'failed', link_status: 'not_created', error: 'File tujuan sudah ada; file tidak ditimpa.' },
        ],
      } },
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [job] }), { status: 200 });
      if (url.endsWith('/jobs/storage-download-1')) return new Response(JSON.stringify(job), { status: 200 });
      if (url.includes('/events') || url.includes('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(JobTable, { kind: 'storage_download', view: 'history' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));

    expect(await screen.findByRole('region', { name: 'Hasil download per file' })).toBeTruthy();
    expect(screen.getByText('Reports/2026/report.pdf')).toBeTruthy();
    expect(screen.getByText('Download berhasil')).toBeTruthy();
    expect(screen.getByText('Link siap')).toBeTruthy();
    expect(screen.getByRole('link', { name: /files\.example\.test\/public\/download/ })).toBeTruthy();
    expect(screen.getByText('File tujuan sudah ada; file tidak ditimpa.')).toBeTruthy();
    expect(screen.getByText('Download gagal')).toBeTruthy();
    expect(screen.queryByText(/^items$/)).toBeNull();
  });

  it('shows media files skipped by the savings preflight in the job report', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const job = {
      id: 'media-preflight-1', kind: 'utility', status: 'succeeded', profile: 'default', worker: 'local',
      payload: { utility: 'video_convert' },
      result: { value: {
        outcome: 'succeeded',
        summary: { files_total: 1, files_succeeded: 0, files_failed: 0, files_skipped: 1 },
        details: [{
          file: '/workspace/videos/clip.mkv', status: 'skipped',
          estimated_savings_percent: 35, minimum_estimated_savings_percent: 40,
          reason: 'Perkiraan penghematan 35.0% tidak melewati ambang 40%.',
        }],
      } },
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [job] }), { status: 200 });
      if (url.endsWith('/jobs/media-preflight-1')) return new Response(JSON.stringify(job), { status: 200 });
      if (url.includes('/events') || url.includes('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(JobTable, { kind: 'utility', view: 'history' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));

    expect(await screen.findByRole('region', { name: 'Ringkasan Utility' })).toBeTruthy();
    expect(screen.getAllByText(/0 file berhasil · 0 gagal · 1 dilewati/).length).toBeGreaterThan(0);
    expect(screen.queryByText('clip.mkv')).toBeNull();
  });

  it('keeps the media category summary visible after a job enters Activity history', async () => {
    const job = {
      id: 'media-history-1', kind: 'utility', status: 'succeeded', profile: 'default', worker: 'local',
      payload: { utility: 'media_pipeline' },
      result: { value: { summary: {
        media: {
          scan_complete: true,
          video: { total: 3, running: 0, succeeded: 2, failed: 0, skipped: 1 },
          image: { total: 2, running: 0, succeeded: 2, failed: 0, skipped: 0 },
          skipped: { estimated_savings_below_threshold: 1, recode_output_exists: 0 },
        },
      } } },
      progress: { phase: 'completed', counters: { succeeded: 4, failed: 0, skipped: 1 } },
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [job] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(JobTable, { kind: 'utility', view: 'history' });

    expect(await screen.findByText('Video: 3 total · 0 berjalan · 2 berhasil · 0 gagal')).toBeTruthy();
    expect(screen.getByText('Gambar: 2 total · 0 berjalan · 2 berhasil · 0 gagal')).toBeTruthy();
    expect(screen.getByText('Estimasi hemat ≤40%: 1')).toBeTruthy();
    expect(screen.queryByRole('list', { name: 'Daftar hasil konversi media' })).toBeNull();
  });

  it('identifies Utility history by operation, selected folder, and result while keeping the full report', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const extract = {
      id: 'utility-extract-history', kind: 'utility', status: 'partial_failure', worker: 'remote-1',
      payload: { utility: 'extract', folders: ['/workspace/Series/Season 2'] },
      result: { value: { summary: { archives_succeeded: 4, archives_partial: 1, archives_failed: 1 } } },
      updated_at: '2026-11-20T09:00:00Z',
    };
    const flatten = {
      id: 'utility-flatten-history', kind: 'utility', status: 'succeeded', worker: 'local',
      payload: {
        utility: 'flatten', flatten_action: 'preview',
        folders: ['/workspace/Alpha', '/workspace/Beta', '/workspace/Gamma'],
      },
      result: { value: {
        summary: { moves: 7, replaced: 1, suffixed: 2, deleted: 3, skipped: 4 },
        details: [{ folder: '/workspace/Alpha', flatten_preview: { passes: [] } }],
      } },
      updated_at: '2026-11-20T09:01:00Z',
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [extract, flatten] }), { status: 200 });
      if (url.endsWith('/jobs/utility-flatten-history')) return new Response(JSON.stringify(flatten), { status: 200 });
      if (url.includes('/events') || url.includes('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(JobTable, { kind: 'utility', view: 'history' });

    expect(await screen.findByText('Extract')).toBeTruthy();
    expect(screen.getByText('/workspace/Series/Season 2')).toBeTruthy();
    expect(screen.getByText('4 arsip berhasil · 1 gagal · 1 parsial')).toBeTruthy();
    expect(screen.getByText('Flatten')).toBeTruthy();
    expect(screen.getByText('/workspace/Alpha')).toBeTruthy();
    expect(screen.getByText('+2 folder')).toBeTruthy();
    expect(screen.getByText('7 operasi · 1 diganti · 2 suffix · 3 folder kosong dihapus · 4 dilewati')).toBeTruthy();

    const flattenRow = screen.getByText('Flatten').closest('article');
    expect(flattenRow).toBeTruthy();
    await fireEvent.click(within(flattenRow!).getByRole('button', { name: 'Report' }));
    expect(await screen.findByText('Preview Flatten tersimpan')).toBeTruthy();
    expect(screen.getByText('/workspace/Alpha', { selector: 'h4' })).toBeTruthy();
    expect(screen.getByText('/workspace/Beta')).toBeTruthy();
    expect(screen.getByText('/workspace/Gamma')).toBeTruthy();
  });

  it('lists and reopens safe Storage reconciliation results without exposing caption or path', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const reconciliation = {
      id: 'reconcile-1', kind: 'storage_reconcile', status: 'succeeded', profile: 'default', worker: 'local',
      payload: { source_job_id: 'storage-1' }, created_at: '2026-10-15T00:00:00Z', updated_at: '2026-10-15T00:00:01Z',
      result: { value: { items: [
        { index: 0, name: 'archive.zip', profile: 'archive', status: 'succeeded', match_count: 1, retryable: false, error: 'Caption ditemukan.' },
        { index: 1, name: 'missing.zip', profile: 'default', status: 'failed', match_count: 0, retryable: true, error: 'Aman untuk Retry.' },
      ] } }
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs?')) {
        const query = new URL(url, 'http://localhost').searchParams;
        const kinds = (query.get('kind') || '').split(',');
        return new Response(JSON.stringify({ items: kinds.includes('storage_reconcile') ? [reconciliation] : [] }), { status: 200 });
      }
      if (url.endsWith('/jobs/reconcile-1')) return new Response(JSON.stringify(reconciliation), { status: 200 });
      if (url.includes('/events') || url.includes('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    const { container } = render(JobTable, { kind: 'storage_upload', view: 'history' });
    expect(await screen.findByText('Storage reconcile')).toBeTruthy();
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));
    expect(await screen.findByText('Hasil verifikasi tujuan')).toBeTruthy();
    expect(screen.getByText('archive.zip')).toBeTruthy();
    expect(screen.getByText('Caption cocok: 1')).toBeTruthy();
    expect(container.textContent).not.toContain('/workspace/');
  });

  it('uses a live active monitor query separate from terminal history', async () => {
    const urls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      urls.push(String(input));
      return new Response(JSON.stringify({ items: [{ id: 'active-1', kind: 'export', status: 'running', profile: 'default', worker: 'local', payload: { quick_mode: true }, progress: { phase: 'downloading' } }] }), { status: 200 });
    }));

    render(JobTable, { kind: 'export', scope: 'global', quickMode: true, view: 'active', title: 'Monitor aktif' });

    expect(await screen.findByText('Sedang berjalan')).toBeTruthy();
    expect(urls.some((url) => decodeURIComponent(url).includes('status=queued,dispatched,running,paused'))).toBe(true);
    expect(screen.queryByText('History terbaru')).toBeNull();
  });

  it('keeps active job order stable when polling returns a different update order', async () => {
    const older = {
      id: 'job-older', kind: 'utility', status: 'running', created_at: '2026-10-05T09:00:00Z',
      updated_at: '2026-10-05T09:05:00Z', progress: { phase: 'compressing', message: 'Job lama' }
    };
    const newer = {
      id: 'job-newer', kind: 'utility', status: 'running', created_at: '2026-10-05T09:01:00Z',
      updated_at: '2026-10-05T09:04:00Z', progress: { phase: 'compressing', message: 'Job baru' }
    };
    let jobRequest = 0;
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs/metrics?')) return new Response(JSON.stringify({}), { status: 200 });
      if (url.includes('/jobs?')) {
        jobRequest += 1;
        const items = jobRequest === 1 ? [newer, older] : [older, newer];
        return new Response(JSON.stringify({ items }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    const { container } = render(JobTable, { scope: 'global', view: 'active' });
    const order = () => Array.from(container.querySelectorAll('.idm-row b.truncate')).map((item) => item.textContent);

    await screen.findByText('Job lama');
    expect(order()).toEqual(['Job lama', 'Job baru']);

    await fireEvent.click(screen.getByRole('button', { name: 'Refresh monitor' }));
    await waitFor(() => expect(jobRequest).toBe(2));
    expect(order()).toEqual(['Job lama', 'Job baru']);
  });

  it('shows queue latency and worker activity from monitor metrics', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs/metrics?')) {
        return new Response(JSON.stringify({
          active_jobs: 1,
          queued_jobs: 2,
          average_queue_wait_seconds: 8,
          event_latency: { count: 12, average_ms: 34.6 },
          workers: [{ worker: 'remote-1', status: 'busy', active_jobs: 1, queued_jobs: 2, last_seen_age_seconds: 4 }]
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [{ id: 'active-1', kind: 'export', status: 'running', profile: 'default', worker: 'remote-1', payload: {}, progress: { phase: 'downloading' } }] }), { status: 200 });
    }));

    render(JobTable, { scope: 'global', view: 'active' });

    expect(await screen.findByText('8 dtk')).toBeTruthy();
    expect(screen.getByText('35 ms · 12 event')).toBeTruthy();
    expect(screen.getByText('remote-1 · sibuk · 1 aktif · 2 antre')).toBeTruthy();
  });

  it('pauses and resumes Quick Mode jobs from the active monitor', async () => {
    const calls: { url: string; method?: string }[] = [];
    const job = {
      id: 'quick-live-1',
      kind: 'export',
      status: 'running',
      profile: 'default',
      worker: 'local',
      payload: { quick_mode: true },
      progress: { phase: 'downloading', message: 'file.mp4' },
      created_at: new Date().toISOString()
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, method: init?.method });
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [job] }), { status: 200 });
      if (url.endsWith('/pause')) {
        job.status = 'paused';
        return new Response(JSON.stringify({ ...job }), { status: 200 });
      }
      if (url.endsWith('/resume')) {
        job.status = 'queued';
        return new Response(JSON.stringify({ ...job }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(JobTable, { kind: 'export', scope: 'global', quickMode: true, view: 'active' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Jeda job' }));
    expect(await screen.findByRole('button', { name: 'Lanjutkan job' })).toBeTruthy();
    expect(calls.some((call) => call.url.endsWith('/pause') && call.method === 'POST')).toBe(true);

    await fireEvent.click(screen.getByRole('button', { name: 'Lanjutkan job' }));
    expect(calls.some((call) => call.url.endsWith('/resume') && call.method === 'POST')).toBe(true);
  });

  it('keeps a feature job list manual while idle', async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ items: [] }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);

    render(JobTable, { kind: 'utility', title: 'Riwayat utility' });
    await flushPromises();
    expect(fetchMock).toHaveBeenCalledTimes(2);

    await vi.advanceTimersByTimeAsync(30_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);

    await fireEvent.click(screen.getByRole('button', { name: 'Refresh daftar job' }));
    await flushPromises();
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });

  it('refreshes feature job progress only while a relevant job is active', async () => {
    vi.useFakeTimers();
    let jobStatus = 'running';
    let jobRequests = 0;
    const metricsRequests: string[] = [];
    const fetchMock = vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs/metrics?')) {
        metricsRequests.push(url);
        return new Response(JSON.stringify({ active_jobs: 1 }), { status: 200 });
      }
      if (url.includes('/jobs?')) {
        jobRequests += 1;
        const job = { id: 'active-1', kind: 'utility', status: jobStatus, progress: { phase: 'compressing' } };
        return new Response(JSON.stringify({ items: jobStatus === 'running' ? [job] : [{ ...job, status: 'succeeded' }] }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(JobTable, { kind: 'utility', title: 'Riwayat utility' });
    expect(await screen.findByText('Progress otomatis · job aktif')).toBeTruthy();
    expect(jobRequests).toBe(1);

    jobStatus = 'succeeded';
    await vi.advanceTimersByTimeAsync(2500);
    await flushPromises();
    expect(jobRequests).toBe(2);
    expect(metricsRequests).toHaveLength(1);

    await vi.advanceTimersByTimeAsync(10_000);
    expect(jobRequests).toBe(2);
  });

  it('stops feature job polling when the page is left', async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs/metrics?')) return new Response(JSON.stringify({}), { status: 200 });
      return new Response(JSON.stringify({ items: [{ id: 'active-1', kind: 'utility', status: 'running' }] }), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const { unmount } = render(JobTable, { kind: 'utility', title: 'Riwayat utility' });
    await flushPromises();
    const initialRequests = fetchMock.mock.calls.length;
    unmount();

    await vi.advanceTimersByTimeAsync(5000);
    expect(fetchMock).toHaveBeenCalledTimes(initialRequests);
  });

  it('uses a faster Activity cadence for active jobs and slows down while idle', async () => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    let jobRequests = 0;
    const fetchMock = vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs/metrics?')) return new Response(JSON.stringify({}), { status: 200 });
      if (url.includes('/jobs?')) {
        jobRequests += 1;
        const items = jobRequests === 1
          ? [{ id: 'active-1', kind: 'export', status: 'running' }]
          : [];
        return new Response(JSON.stringify({ items }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(JobTable, { title: 'Daftar aktivitas', pollingMode: 'activity' });
    await flushPromises();
    expect(screen.getByText('Live · 2 dtk aktif / 10–30 dtk idle')).toBeTruthy();

    await vi.advanceTimersByTimeAsync(1999);
    expect(jobRequests).toBe(1);
    await vi.advanceTimersByTimeAsync(1);
    await flushPromises();
    expect(jobRequests).toBe(2);

    await vi.advanceTimersByTimeAsync(9999);
    expect(jobRequests).toBe(2);
    await vi.advanceTimersByTimeAsync(1);
    await flushPromises();
    expect(jobRequests).toBe(3);

    await vi.advanceTimersByTimeAsync(19_999);
    expect(jobRequests).toBe(3);
    await vi.advanceTimersByTimeAsync(1);
    await flushPromises();
    expect(jobRequests).toBe(4);

    await vi.advanceTimersByTimeAsync(29_999);
    expect(jobRequests).toBe(4);
    await vi.advanceTimersByTimeAsync(1);
    await flushPromises();
    expect(jobRequests).toBe(5);
  });

  it('pauses the Activity monitor while its tab is hidden and refreshes when visible', async () => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    let jobRequests = 0;
    const fetchMock = vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs/metrics?')) return new Response(JSON.stringify({}), { status: 200 });
      if (url.includes('/jobs?')) {
        jobRequests += 1;
        return new Response(JSON.stringify({ items: [{ id: 'active-1', kind: 'export', status: 'running' }] }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(JobTable, { title: 'Daftar aktivitas', pollingMode: 'activity' });
    await flushPromises();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(jobRequests).toBe(1);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await flushPromises();
    expect(jobRequests).toBe(2);
  });

  it('uses ten-second visible-only status refresh in Lite and stops when the job becomes terminal', async () => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    setGatewayMode('lite');
    let status = 'running';
    let jobRequests = 0;
    const fetchMock = vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs?')) {
        jobRequests += 1;
        return new Response(JSON.stringify({ items: [{
          id: 'lite-job', kind: 'utility', status,
          progress: { message: 'stream-only message', item: { name: 'private-progress-name.mkv' } },
        }] }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(JobTable, { kind: 'utility', title: 'Riwayat utility' });
    await flushPromises();
    expect(jobRequests).toBe(1);
    expect(await screen.findByText('Status Lite · 10 dtk saat aktif')).toBeTruthy();
    expect(screen.queryByText('stream-only message')).toBeNull();
    expect(screen.queryByText('private-progress-name.mkv')).toBeNull();
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/jobs/metrics?'))).toBe(false);

    await vi.advanceTimersByTimeAsync(9999);
    expect(jobRequests).toBe(1);
    await vi.advanceTimersByTimeAsync(1);
    await flushPromises();
    expect(jobRequests).toBe(2);

    status = 'succeeded';
    await vi.advanceTimersByTimeAsync(10_000);
    await flushPromises();
    expect(jobRequests).toBe(3);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(jobRequests).toBe(3);
  });

  it('does not poll Lite status while hidden and refreshes once when visible again', async () => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    setGatewayMode('lite');
    let jobRequests = 0;
    const fetchMock = vi.fn(async (input: string) => {
      if (String(input).includes('/jobs?')) {
        jobRequests += 1;
        return new Response(JSON.stringify({ items: [{ id: 'hidden-lite-job', kind: 'download', status: 'running' }] }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(JobTable, { title: 'Daftar aktivitas', pollingMode: 'activity' });
    await flushPromises();
    expect(jobRequests).toBe(1);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(jobRequests).toBe(1);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await flushPromises();
    expect(jobRequests).toBe(2);
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/jobs/metrics?'))).toBe(false);
  });

  it('keeps Lite reports per file while hiding raw logs and worker event requests', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    setGatewayMode('lite');
    const job = {
      id: 'lite-storage-report', kind: 'storage_upload', status: 'failed', profile: 'default', worker: 'remote-1',
      payload: { provider: 'telegram' }, result: { value: { items: [
        { name: 'episode-7.zip', path: 'Series/episode-7.zip', status: 'failed', error: 'Upload ditolak' },
      ] } },
    };
    const calls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      calls.push(url);
      if (url.includes('/jobs?')) {
        const query = new URL(url, 'http://localhost').searchParams;
        const kinds = (query.get('kind') || '').split(',');
        return new Response(JSON.stringify({ items: kinds.includes('storage_upload') ? [job] : [] }), { status: 200 });
      }
      if (url.endsWith('/jobs/lite-storage-report')) return new Response(JSON.stringify(job), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(JobTable, { kind: 'storage_upload', view: 'history' });
    expect(await screen.findByRole('button', { name: 'Report' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Log' })).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Report' }));
    expect(await screen.findByText('episode-7.zip')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Milestone' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Raw JSON' })).toBeNull();
    expect(calls.some((url) => url.includes('/events') || url.includes('/log-snapshot'))).toBe(false);
  });

  it('keeps manual worker refresh specific to the Lite Activity monitor', async () => {
    setGatewayMode('lite');
    let refreshCalls = 0;
    let listCalls = 0;
    const fetchMock = vi.fn(async (input: string) => {
      const url = String(input);
      if (url.endsWith('/jobs/refresh-active')) {
        refreshCalls += 1;
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      if (url.includes('/jobs?')) {
        listCalls += 1;
        return new Response(JSON.stringify({ items: [{
          id: 'lite-feature-job', kind: 'utility', status: 'running', profile: 'default', worker: 'remote-1',
        }] }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(JobTable, { kind: 'utility', title: 'Riwayat utility' });
    expect(await screen.findByText('Status Lite · 10 dtk saat aktif')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Refresh daftar job' })).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh daftar job' }));
    await flushPromises();

    expect(refreshCalls).toBe(0);
    expect(listCalls).toBe(2);
  });

  it('refreshes Lite worker progress only on click and shows a compact per-job snapshot', async () => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    setGatewayMode('lite');
    let refreshed = false;
    let refreshCalls = 0;
    let listCalls = 0;
    const activeJob = () => ({
      id: 'lite-progress-refresh', kind: 'utility', status: 'running', profile: 'default', worker: 'remote-1',
      created_at: '2026-11-23T09:00:00Z', updated_at: '2026-11-23T09:01:00Z', payload: { utility: 'extract' },
      progress: refreshed ? {
        phase: 'old-gateway-phase',
        lite_worker_refresh: {
          state: 'fresh', stale: false, active_file: 'episode.rar', stage: 'extracting', status: 'running',
          completed: 0, processed: 3, processed_from_counters: true, total: 1, unit: 'folders',
          succeeded: 1, failed: 1, skipped: 1, percent: 40, refreshed_at: '2026-11-23T09:02:00Z',
        },
      } : {},
    });
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/jobs/refresh-active')) {
        refreshCalls += 1;
        expect(init?.method).toBe('POST');
        refreshed = true;
        return new Response(JSON.stringify({ items: [activeJob()] }), { status: 200 });
      }
      if (url.includes('/jobs?')) {
        listCalls += 1;
        return new Response(JSON.stringify({ items: [activeJob()] }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(JobTable, { title: 'Daftar aktivitas', pollingMode: 'activity' });
    await flushPromises();
    expect(listCalls).toBe(1);
    expect(refreshCalls).toBe(0);
    expect(await screen.findByText('Status Lite · 10 dtk saat aktif')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Refresh status worker' })).toBeTruthy();
    await new Promise((resolve) => setTimeout(resolve, 25));
    expect(refreshCalls).toBe(0);

    await fireEvent.click(screen.getByRole('button', { name: 'Refresh status worker' }));
    expect(await screen.findByText('File: episode.rar')).toBeTruthy();
    expect(refreshCalls).toBe(1);
    expect(listCalls).toBe(2);
    expect(screen.getByText('Tahap: Mengekstrak')).toBeTruthy();
    expect(screen.getByText('0/1 folder diproses')).toBeTruthy();
    expect(screen.getByText('1 berhasil')).toBeTruthy();
    expect(screen.getByText('1 gagal')).toBeTruthy();
    expect(screen.getByText('1 dilewati')).toBeTruthy();
    expect(screen.getByText('40%')).toBeTruthy();

    await new Promise((resolve) => setTimeout(resolve, 25));
    expect(refreshCalls).toBe(1);
    expect(listCalls).toBe(2);
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/events') || String(url).includes('/log-snapshot'))).toBe(false);
  });

  it('coalesces metrics across multiple JobTable instances and queries multi-kind summary in one request', async () => {
    const jobUrls: string[] = [];
    const metricsUrls: string[] = [];
    const summaryUpload = {
      id: 'storage-summary-1',
      kind: 'storage_upload',
      status: 'failed',
      profile: 'default',
      worker: 'local',
      retryable: true,
      storage_needs_reconciliation: true,
      result: { value: { outcome: 'partial_failure' } }
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs/metrics?')) {
        metricsUrls.push(url);
        return new Response(JSON.stringify({ active_jobs: 0, queued_jobs: 0, workers: [] }), { status: 200, headers: { ETag: 'W/"m1"' } });
      }
      if (url.includes('/jobs?')) {
        jobUrls.push(url);
        const query = new URL(url, 'http://localhost').searchParams;
        const kinds = (query.get('kind') || '').split(',');
        return new Response(JSON.stringify({ items: kinds.includes('storage_upload') ? [summaryUpload] : [] }), { status: 200, headers: { ETag: 'W/"j1"' } });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(JobTable, { kind: 'storage_download', title: 'Unduhan Storage' });
    render(JobTable, { kind: 'storage_upload', title: 'Transfer upload', retryable: true });
    render(JobTable, { kind: 'storage_sync', title: 'Sinkronisasi katalog Telegram' });

    expect(await screen.findByRole('button', { name: 'Rekonsiliasi' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Retry file aman' })).toBeTruthy();
    expect(metricsUrls).toHaveLength(1);
    expect(jobUrls.every((url) => url.includes('view=summary'))).toBe(true);
    const uploadQueries = jobUrls.filter((url) => decodeURIComponent(url).includes('kind=storage_upload,storage_reconcile'));
    expect(uploadQueries).toHaveLength(1);
  });

  it('shows Hemat or Agresif Mode CPU badge on media conversion jobs only', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs/metrics?')) {
        return new Response(JSON.stringify({ active_jobs: 2, queued_jobs: 0, workers: [] }), { status: 200 });
      }
      if (url.includes('/jobs?')) {
        return new Response(JSON.stringify({
          items: [
            {
              id: 'vid-agg-1',
              kind: 'utility',
              status: 'running',
              profile: 'default',
              worker: 'worker-5',
              payload: { utility: 'video_convert', folders: ['/workspace/a'], video_options: { codec: 'h265', cpu_mode: 'aggressive' } }
            },
            {
              id: 'vid-safe-1',
              kind: 'utility',
              status: 'queued',
              profile: 'default',
              worker: 'worker-5',
              payload: { utility: 'media_pipeline', folders: ['/workspace/b'], video_options: { codec: 'h265' } }
            },
            {
              id: 'ext-1',
              kind: 'utility',
              status: 'running',
              profile: 'default',
              worker: 'worker-5',
              payload: { utility: 'extract', folders: ['/workspace/c'] }
            }
          ]
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(JobTable, { kind: 'utility', title: 'Utility jobs' });
    expect(await screen.findByText('Agresif')).toBeTruthy();
    expect(screen.getByText('Hemat')).toBeTruthy();
    expect(screen.getAllByTitle('Mode CPU')).toHaveLength(2);
  });

  it('shows estimated media size badges for export and download jobs in active and history views', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs/metrics?')) {
        return new Response(JSON.stringify({ active_jobs: 1, queued_jobs: 0, workers: [] }), { status: 200 });
      }
      if (url.includes('/jobs?')) {
        return new Response(JSON.stringify({
          items: [
            {
              id: 'dl-active-1',
              kind: 'download',
              status: 'running',
              profile: 'ruth2',
              worker: 'bot.worker3.naufix.space',
              payload: { artifact_keys: ['Media_mantan_2023-08-08.json'], expected_media_bytes: 2 * 1024 * 1024 * 1024 }
            },
            {
              id: 'exp-done-1',
              kind: 'export',
              status: 'succeeded',
              profile: 'ruth2',
              worker: 'bot.worker3.naufix.space',
              result: { exported_count: 50, expected_media_bytes: 512 * 1024 * 1024 }
            }
          ]
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(JobTable, { title: 'Activity' });
    expect(await screen.findByText('Est. 2.0 GB')).toBeTruthy();
    expect(await screen.findByText('Est. 512.0 MB')).toBeTruthy();
  });

  it('defaults to global scope across profiles and renders profile badges on active and history jobs', async () => {
    const requestedUrls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      requestedUrls.push(url);
      if (url.includes('/jobs/metrics?')) {
        return new Response(JSON.stringify({ active_jobs: 1, queued_jobs: 0, workers: [] }), { status: 200 });
      }
      if (url.includes('/jobs?')) {
        return new Response(JSON.stringify({
          items: [
            {
              id: 'job-default-1',
              kind: 'export',
              status: 'running',
              profile: 'default',
              worker: 'bot.worker3.naufix.space',
              payload: { chat_ref: '@demo' }
            },
            {
              id: 'job-ruth2-1',
              kind: 'download',
              status: 'succeeded',
              profile: 'ruth2',
              worker: 'bot.worker3.naufix.space',
              payload: { artifact_keys: ['a.json'] }
            }
          ]
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(JobTable, { title: 'Activity' });
    const badges = await screen.findAllByTitle('Profil');
    expect(badges.map((el) => el.textContent?.trim())).toEqual(expect.arrayContaining(['default', 'ruth2']));
    expect(requestedUrls.some((u) => u.includes('/jobs?') && u.includes('scope=global'))).toBe(true);
    expect(requestedUrls.some((u) => u.includes('/jobs/metrics?') && u.includes('scope=global'))).toBe(true);
  });

  it('renders error-focused Extract detail modal with deduplicated failed archive, cleaned error log excerpt, and collapsed Raw JSON Debug', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const badArchive = {
      name: 'bad.rar',
      path: '/workspace/a/bad.rar',
      status: 'failed',
      pass: 'retry',
      attempt_count: 2,
      error: 'Password salah atau arsip rusak.'
    };
    const job = {
      id: 'extract-err-ui-1',
      kind: 'utility',
      status: 'failed',
      profile: 'default',
      worker: 'remote-1',
      payload: { utility: 'extract', folders: ['/workspace/a'] },
      error: { code: 'UTILITY_EXTRACT_FAILED', message: '1 arsip gagal setelah semua kandidat password dicoba.' },
      result: {
        value: {
          utility: 'extract',
          outcome: 'partial_failure',
          summary: {
            archives_processed: 3,
            archives_succeeded: 2,
            archives_failed: 1,
            failed_archives: [badArchive]
          },
          archive_results: [
            { name: 'ok1.zip', path: '/workspace/a/ok1.zip', status: 'succeeded' },
            { name: 'ok2.zip', path: '/workspace/a/ok2.zip', status: 'succeeded' },
            badArchive
          ],
          details: [
            {
              folder: '/workspace/a',
              archive_results: [
                { name: 'ok1.zip', path: '/workspace/a/ok1.zip', status: 'succeeded' },
                badArchive
              ]
            }
          ]
        }
      }
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [job] }), { status: 200 });
      if (url.endsWith('/jobs/extract-err-ui-1')) return new Response(JSON.stringify(job), { status: 200 });
      if (url.endsWith('/events?after_sequence=0')) {
        return new Response(JSON.stringify({
          items: [
            {
              sequence: 4,
              status: 'running',
              event_type: 'command.completed',
              created_at: '2026-12-01T00:00:02Z',
              result: {
                command: ['7z', 'x', '/workspace/a/bad.rar'],
                returncode: 2,
                duration_seconds: 1.5,
                output_tail: [
                  'TME3_PROGRESS {"phase":"extracting","percent":50}',
                  'ERROR: Wrong password for bad.rar',
                  'Sub items Errors: 1'
                ]
              }
            }
          ]
        }), { status: 200 });
      }
      if (url.endsWith('/log-snapshot')) return new Response(JSON.stringify({ log: { lines: [] } }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    const { container } = render(JobTable, { kind: 'utility', view: 'history' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));

    const failedRegion = await screen.findByRole('region', { name: 'Item gagal atau bermasalah' });
    expect(within(failedRegion).getByText('bad.rar')).toBeTruthy();
    expect(within(failedRegion).getAllByText('bad.rar')).toHaveLength(1);
    expect(within(failedRegion).queryByText('ok1.zip')).toBeNull();
    expect(within(failedRegion).queryByText('ok2.zip')).toBeNull();
    expect(within(failedRegion).getByText('Password salah atau arsip rusak.')).toBeTruthy();

    const excerptRegion = await screen.findByRole('region', { name: 'Cuplikan Log Error' });
    expect(await within(excerptRegion).findByText(/ERROR: Wrong password for bad\.rar/)).toBeTruthy();
    expect(excerptRegion.textContent).not.toContain('TME3_PROGRESS');
    expect(within(excerptRegion).getByRole('button', { name: 'Buka Log Lengkap' })).toBeTruthy();
    expect(within(excerptRegion).getByRole('button', { name: 'Salin' })).toBeTruthy();

    expect(screen.queryByRole('button', { name: 'Raw JSON' })).toBeNull();
    const rawSummary = screen.getByText('Raw JSON (Debug)');
    const rawDetails = rawSummary.closest('details') as HTMLDetailsElement;
    expect(rawDetails).toBeTruthy();
    expect(rawDetails.open).toBe(false);
    expect(container.textContent).not.toContain('[{"folder":');
  });

  it('hides the Log button on succeeded rows and skips log-snapshot fetch in Report', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const job = {
      id: 'ok-extract-row-1',
      kind: 'utility',
      status: 'succeeded',
      profile: 'default',
      worker: 'local',
      payload: { utility: 'extract', folders: ['/workspace/done'] },
      result: {
        value: {
          utility: 'extract',
          outcome: 'succeeded',
          summary: { archives_processed: 4, archives_succeeded: 4, archives_failed: 0 }
        }
      }
    };
    const fetchedUrls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      fetchedUrls.push(url);
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [job] }), { status: 200 });
      if (url.endsWith('/jobs/ok-extract-row-1')) return new Response(JSON.stringify(job), { status: 200 });
      if (url.endsWith('/events?after_sequence=0')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    render(JobTable, { kind: 'utility', view: 'history' });
    const reportButton = await screen.findByRole('button', { name: 'Report' });
    expect(screen.queryByRole('button', { name: 'Log' })).toBeNull();

    await fireEvent.click(reportButton);
    expect(await screen.findByRole('region', { name: 'Ringkasan Utility' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Cuplikan Log Error' })).toBeNull();
    expect(fetchedUrls.some((url) => url.includes('/log-snapshot'))).toBe(false);
  });

  it('preserves original item_index when filtering succeeded stubs in storage_upload per-file actions', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const job = {
      id: 'storage-compacted-1',
      kind: 'storage_upload',
      status: 'failed',
      profile: 'default',
      worker: 'remote-1',
      result: {
        value: {
          outcome: 'partial_failure',
          total: 2,
          succeeded: 1,
          ambiguous: 1,
          items: [
            { status: 'succeeded', retryable: false },
            { name: 'ambig.zip', path: 'ambig.zip', status: 'needs_reconciliation', retryable: false }
          ]
        }
      }
    };
    const calls: { url: string; method?: string }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, method: init?.method });
      if (url.includes('/jobs?')) {
        const kinds = (new URL(url, 'http://localhost').searchParams.get('kind') || '').split(',');
        return new Response(JSON.stringify({ items: kinds.includes('storage_upload') ? [job] : [] }), { status: 200 });
      }
      if (url.endsWith('/jobs/storage-compacted-1')) return new Response(JSON.stringify(job), { status: 200 });
      if (url.includes('/events') || url.includes('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.includes('/reconcile?item_index=')) return new Response(JSON.stringify({ id: 'rec-2', status: 'queued' }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(JobTable, { kind: 'storage_upload', view: 'history' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));
    const verifyBtn = await screen.findByRole('button', { name: 'Verifikasi file' });
    await fireEvent.click(verifyBtn);

    expect(calls.some((c) => c.url.endsWith('/jobs/storage-compacted-1/reconcile?item_index=1') && c.method === 'POST')).toBe(true);
  });

  it('preserves mandatory functional outputs for safelink_resolve and succeeded storage_download public links', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const safelinkJob = {
      id: 'safelink-1',
      kind: 'safelink_resolve',
      status: 'succeeded',
      profile: 'default',
      worker: 'remote-1',
      result: { value: { destination_url: 'https://download.example.test/resolved.mkv' } }
    };
    const downloadJob = {
      id: 'dl-public-1',
      kind: 'storage_download',
      status: 'succeeded',
      profile: 'default',
      worker: 'remote-1',
      result: {
        value: {
          outcome: 'succeeded',
          total: 2,
          succeeded: 2,
          failed: 0,
          items: [
            { name: 'plain-ok.bin', download_status: 'succeeded', link_status: 'not_requested' },
            { name: 'shared-ok.bin', download_status: 'succeeded', link_status: 'succeeded', public_url: 'https://files.example.test/public/download/share1' }
          ]
        }
      }
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs?') && url.includes('safelink_resolve')) return new Response(JSON.stringify({ items: [safelinkJob] }), { status: 200 });
      if (url.includes('/jobs?') && url.includes('storage_download')) return new Response(JSON.stringify({ items: [downloadJob] }), { status: 200 });
      if (url.endsWith('/jobs/safelink-1')) return new Response(JSON.stringify(safelinkJob), { status: 200 });
      if (url.endsWith('/jobs/dl-public-1')) return new Response(JSON.stringify(downloadJob), { status: 200 });
      if (url.includes('/events') || url.includes('/log-snapshot')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    const first = render(JobTable, { kind: 'safelink_resolve', view: 'history' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));
    const resolvedLink = await screen.findByRole('link', { name: 'https://download.example.test/resolved.mkv' });
    expect(resolvedLink.getAttribute('href')).toBe('https://download.example.test/resolved.mkv');
    first.unmount();

    render(JobTable, { kind: 'storage_download', view: 'history' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));
    expect(await screen.findByRole('link', { name: /files\.example\.test\/public\/download\/share1/ })).toBeTruthy();
    expect(screen.queryByText('plain-ok.bin')).toBeNull();
  });

  it('does not render Cuplikan Log Error on active healthy jobs inside Detail modal', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const activeJob = {
      id: 'running-job-1',
      kind: 'export',
      status: 'running',
      profile: 'default',
      worker: 'remote-1',
      created_at: '2026-12-01T00:00:00Z',
      updated_at: '2026-12-01T00:00:01Z'
    };
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/jobs/metrics?')) return new Response(JSON.stringify({ active_jobs: 1, queued_jobs: 0, workers: [] }), { status: 200 });
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [activeJob] }), { status: 200 });
      if (url.endsWith('/jobs/running-job-1')) return new Response(JSON.stringify(activeJob), { status: 200 });
      if (url.endsWith('/events?after_sequence=0')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.endsWith('/log-snapshot')) return new Response(JSON.stringify({ log: { order: 'newest_first', lines: ['running output line'] } }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    jobMonitor.invalidate();
    render(JobTable, { kind: 'export', view: 'active' });
    await fireEvent.click(await screen.findByRole('button', { name: 'Toggle detail progress' }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Buka Report Lengkap' }));
    expect(await screen.findByText('Masih berjalan')).toBeTruthy();
    await waitFor(() => {
      expect(screen.queryByRole('region', { name: 'Cuplikan Log Error' })).toBeNull();
    });
  });

  it('creates, copies, and deletes 1-hour ZIP archive link on single-JSON download jobs without double /api/v1 prefix', async () => {
    const calls: Array<{ url: string; method: string }> = [];
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });

    const singleJob = {
      id: 'dl-single-1',
      kind: 'download',
      status: 'succeeded',
      profile: 'default',
      worker: 'worker-1',
      payload: { artifact_keys: ['My Album_3552.json'] },
      created_at: '2026-12-13T00:00:00Z',
      updated_at: '2026-12-13T00:01:00Z',
    };
    const batchJob = {
      id: 'dl-batch-1',
      kind: 'download',
      status: 'succeeded',
      profile: 'default',
      worker: 'worker-1',
      payload: { artifact_keys: ['a.json', 'b.json'] },
      created_at: '2026-12-13T00:00:00Z',
      updated_at: '2026-12-13T00:01:00Z',
    };

    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      calls.push({ url, method });
      if (url.includes('/jobs/metrics?')) return new Response(JSON.stringify({ active_jobs: 0, queued_jobs: 0, workers: [] }), { status: 200 });
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [singleJob, batchJob] }), { status: 200 });
      if (url === '/api/v1/jobs/dl-single-1/download-link' && method === 'POST') {
        return new Response(JSON.stringify({
          ok: true,
          data: {
            available: true,
            file_count: 3,
            link: {
              id: '11111111-1111-1111-1111-111111111111',
              file_name: 'my-album_3552_abc.zip',
              url: 'https://worker.example.test/public/download/' + 'b'.repeat(43),
              expires_at: '2026-12-13T01:00:00Z',
            },
          },
        }), { status: 200 });
      }
      if (url === '/api/v1/jobs/dl-single-1/download-link/11111111-1111-1111-1111-111111111111' && method === 'DELETE') {
        return new Response(JSON.stringify({ ok: true, data: { revoked: true, cleanup_status: 'deleted' } }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    }));

    jobMonitor.invalidate();
    render(JobTable, { kind: 'download', scope: 'global' });

    const createBtn = await screen.findByRole('button', { name: 'Buat Link Download' });
    expect(screen.getAllByRole('button', { name: 'Buat Link Download' })).toHaveLength(1);

    await fireEvent.click(createBtn);

    const downloadAnchor = await screen.findByRole('link', { name: 'Unduh ZIP' });
    expect(downloadAnchor.getAttribute('href')).toBe('https://worker.example.test/public/download/' + 'b'.repeat(43));
    expect(calls.some((c) => c.url.includes('/api/v1/api/v1'))).toBe(false);
    expect(calls).toContainEqual({ url: '/api/v1/jobs/dl-single-1/download-link', method: 'POST' });

    await fireEvent.click(screen.getByRole('button', { name: 'Salin' }));
    expect(writeText).toHaveBeenCalledWith('https://worker.example.test/public/download/' + 'b'.repeat(43));
    expect(await screen.findByText('Disalin ke clipboard.')).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: 'Hapus Link' }));
    await screen.findByRole('button', { name: 'Buat Link Download' });
    expect(calls).toContainEqual({
      url: '/api/v1/jobs/dl-single-1/download-link/11111111-1111-1111-1111-111111111111',
      method: 'DELETE',
    });
  });

  it('marks 404 DOWNLOAD_ARCHIVE_UNAVAILABLE as File tidak tersedia and restores active ZIP link via GET when opening Report', async () => {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    const missingJob = {
      id: 'dl-missing-1',
      kind: 'download',
      status: 'succeeded',
      profile: 'default',
      worker: 'worker-1',
      payload: { artifact_keys: ['gone.json'] },
      created_at: '2026-12-13T00:00:00Z',
      updated_at: '2026-12-13T00:01:00Z',
    };
    const restoreJob = {
      id: 'dl-restore-1',
      kind: 'download',
      status: 'succeeded',
      profile: 'default',
      worker: 'worker-1',
      payload: { artifact_keys: ['kept.json'] },
      created_at: '2026-12-13T00:00:00Z',
      updated_at: '2026-12-13T00:02:00Z',
    };

    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      if (url.includes('/jobs/metrics?')) return new Response(JSON.stringify({ active_jobs: 0, queued_jobs: 0, workers: [] }), { status: 200 });
      if (url.includes('/jobs?')) return new Response(JSON.stringify({ items: [missingJob, restoreJob] }), { status: 200 });
      if (url === '/api/v1/jobs/dl-missing-1/download-link' && method === 'POST') {
        return new Response(JSON.stringify({ error: { code: 'DOWNLOAD_ARCHIVE_UNAVAILABLE', message: 'Artifact folder missing' } }), { status: 404 });
      }
      if (url === '/api/v1/jobs/dl-restore-1' && method === 'GET') return new Response(JSON.stringify(restoreJob), { status: 200 });
      if (url.endsWith('/events?after_sequence=0')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.endsWith('/log-snapshot')) return new Response(JSON.stringify({ log: { order: 'newest_first', lines: [] } }), { status: 200 });
      if (url === '/api/v1/jobs/dl-restore-1/download-link' && method === 'GET') {
        return new Response(JSON.stringify({
          ok: true,
          data: {
            available: true,
            file_count: 1,
            link: {
              id: '22222222-2222-2222-2222-222222222222',
              file_name: 'kept_1234.zip',
              url: 'https://worker.example.test/public/download/' + 'c'.repeat(43),
              expires_at: '2026-12-13T01:00:00Z',
            },
          },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    }));

    jobMonitor.invalidate();
    render(JobTable, { kind: 'download', scope: 'global' });

    const createButtons = await screen.findAllByRole('button', { name: 'Buat Link Download' });
    await fireEvent.click(createButtons[0]);

    const unavailableBtn = await screen.findByRole('button', { name: 'File tidak tersedia' }) as HTMLButtonElement;
    expect(unavailableBtn.disabled).toBe(true);

    const reportButtons = screen.getAllByRole('button', { name: 'Report' });
    await fireEvent.click(reportButtons[1]);

    const restoredAnchor = await screen.findByRole('link', { name: 'Unduh ZIP' });
    expect(restoredAnchor.getAttribute('href')).toBe('https://worker.example.test/public/download/' + 'c'.repeat(43));
  });

  it('paginates job history 10 items per page and fetches next offset', async () => {
    const requestedUrls: string[] = [];
    const allHistory = Array.from({ length: 25 }, (_, idx) => ({
      id: `hist-${idx + 1}`,
      kind: 'export',
      status: 'succeeded',
      profile: 'default',
      worker: 'worker-1',
      created_at: `2026-12-15T00:${String(25 - idx).padStart(2, '0')}:00Z`,
      updated_at: `2026-12-15T00:${String(25 - idx).padStart(2, '0')}:30Z`,
    }));

    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      requestedUrls.push(url);
      if (url.includes('/jobs/metrics?')) {
        return new Response(JSON.stringify({ active_jobs: 0, queued_jobs: 0, workers: [] }), { status: 200 });
      }
      if (url.includes('/jobs?')) {
        const parsed = new URL(url, 'http://local.test');
        const status = parsed.searchParams.get('status') || '';
        const limit = Number(parsed.searchParams.get('limit') || '10');
        const offset = Number(parsed.searchParams.get('offset') || '0');
        if (status.includes('running')) {
          return new Response(JSON.stringify({ items: [], total: 0, next_offset: null }), { status: 200 });
        }
        const items = allHistory.slice(offset, offset + limit);
        return new Response(JSON.stringify({
          items,
          total: allHistory.length,
          next_offset: offset + items.length < allHistory.length ? offset + items.length : null,
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    jobMonitor.invalidate();
    render(JobTable, { kind: 'export', scope: 'global', view: 'history' });

    expect(await screen.findByText('#hist-1')).toBeTruthy();
    expect(screen.getByText('#hist-10')).toBeTruthy();
    expect(screen.queryByText('#hist-11')).toBeNull();
    expect(screen.getByText('Halaman 1 / 3')).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: 'Berikutnya' }));

    expect(await screen.findByText('#hist-11')).toBeTruthy();
    expect(screen.queryByText('#hist-1')).toBeNull();
    expect(screen.getByText('Halaman 2 / 3')).toBeTruthy();
    expect(requestedUrls.some((u) => u.includes('limit=10') && u.includes('offset=10'))).toBe(true);
  });
});
