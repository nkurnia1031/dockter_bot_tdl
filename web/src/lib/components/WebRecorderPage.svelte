<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { RefreshCw, Square, Video } from '@lucide/svelte';

  type RecorderJob = {
    id: string;
    url: string;
    output_subdir: string;
    use_tor: boolean;
    has_cookies: boolean;
    state: string;
    title: string;
    current_time: number;
    duration: number;
    percent: number;
    width: number;
    height: number;
    size_bytes: number;
    output_file: string;
    filename: string;
    stopped_by: string;
    message: string;
    error: string;
    created_at: string;
    updated_at: string;
  };

  type RecorderStatus = {
    available: boolean;
    tor_ready: boolean;
    active_jobs: number;
    jobs: RecorderJob[];
    error?: string;
  };

  const ACTIVE_STATES = new Set(['queued', 'opening', 'starting_player', 'recording', 'remuxing']);

  let status = $state<RecorderStatus | null>(null);
  let loading = $state(false);
  let submitting = $state(false);
  let cancelingId = $state('');
  let pageVisible = $state(true);
  let error = $state('');
  let notice = $state('');

  let urlsInput = $state('');
  let cookiesInput = $state('');
  let outputSubdir = $state('web-recordings');
  let useTor = $state(true);

  const jobs = $derived(status?.jobs ?? []);
  const hasActiveJobs = $derived(
    Boolean(status?.available) &&
      ((status?.active_jobs ?? 0) > 0 || jobs.some((j) => ACTIVE_STATES.has(j.state)))
  );

  function formatDuration(sec: number): string {
    const total = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const pad = (n: number) => String(n).padStart(2, '0');
    return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
  }

  function formatBytes(bytes: number): string {
    if (!bytes || bytes <= 0) return '0 B';
    if (bytes >= 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${bytes} B`;
  }

  function stateLabel(state: string): string {
    switch (state) {
      case 'queued': return 'Antre';
      case 'opening': return 'Membuka';
      case 'starting_player': return 'Memutar';
      case 'recording': return 'Merekam';
      case 'remuxing': return 'Remux MP4';
      case 'completed': return 'Selesai';
      case 'cancelled': return 'Dibatalkan';
      case 'failed': return 'Gagal';
      default: return state || 'Tidak diketahui';
    }
  }

  function stateClass(state: string): string {
    if (state === 'completed') return 'status-ok';
    if (state === 'failed') return 'status-error';
    if (state === 'cancelled') return 'status-muted';
    return 'status-active';
  }

  async function refresh() {
    loading = true;
    error = '';
    try {
      status = await api<RecorderStatus>('/web-recorder/status');
    } catch {
      error = 'Gagal memuat status Web Recorder dari gateway.';
    } finally {
      loading = false;
    }
  }

  async function handleSubmit(event: SubmitEvent) {
    event.preventDefault();
    const lines = urlsInput
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    if (lines.length === 0) {
      error = 'Masukkan minimal satu URL halaman video.';
      return;
    }

    submitting = true;
    error = '';
    notice = '';
    let submitted = 0;
    try {
      for (const url of lines) {
        await api('/web-recorder/jobs', {
          method: 'POST',
          body: JSON.stringify({
            url,
            output_subdir: outputSubdir.trim() || 'web-recordings',
            cookies: cookiesInput.trim() || undefined,
            use_tor: useTor
          })
        });
        submitted += 1;
      }
      urlsInput = '';
      notice = `${submitted} job rekaman ditambahkan ke antrean.`;
      await refresh();
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Gagal mengirim job rekaman.';
      error = submitted > 0 ? `${submitted} job masuk, namun sebagian gagal: ${msg}` : msg;
    } finally {
      submitting = false;
    }
  }

  async function cancelJob(jobId: string) {
    cancelingId = jobId;
    error = '';
    try {
      await api(`/web-recorder/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST', body: '{}' });
      await refresh();
    } catch {
      error = 'Gagal membatalkan job rekaman.';
    } finally {
      cancelingId = '';
    }
  }

  $effect(() => {
    const shouldPoll = pageVisible && hasActiveJobs;
    if (!shouldPoll) return;
    const timer = window.setInterval(() => {
      if (!loading) void refresh();
    }, 10_000);
    return () => window.clearInterval(timer);
  });

  onMount(() => {
    const updateVisibility = () => {
      pageVisible = !document.hidden;
    };
    updateVisibility();
    document.addEventListener('visibilitychange', updateVisibility);
    void refresh();
    return () => document.removeEventListener('visibilitychange', updateVisibility);
  });
</script>

<main class="recorder-page">
  <header class="recorder-header">
    <div>
      <h1><Video size={20} /> Web Recorder</h1>
      <p class="muted">Rekam stream &lt;video&gt; langsung dari headless Brave (captureStream + Tor split-proxy) ke folder workspace.</p>
    </div>
    <div class="header-actions">
      {#if status}
        <span class="status-pill {status.available ? 'status-ok' : 'status-error'}">
          {status.available ? 'Recorder Aktif' : 'Recorder Offline'}
        </span>
        {#if status.available}
          <span class="status-pill {status.tor_ready ? 'status-ok' : 'status-muted'}">
            {status.tor_ready ? 'Tor Siap' : 'Tor Nonaktif'}
          </span>
        {/if}
      {/if}
      <button type="button" class="btn-secondary" onclick={() => void refresh()} disabled={loading}>
        <RefreshCw size={14} /> Refresh
      </button>
    </div>
  </header>

  {#if error}
    <div class="alert alert-error" role="alert">{error}</div>
  {/if}
  {#if notice}
    <div class="alert alert-ok" role="status">{notice}</div>
  {/if}

  <section class="panel">
    <h2>Tambah Rekaman Baru</h2>
    <form class="recorder-form" onsubmit={handleSubmit}>
      <div class="field">
        <label for="wr-urls">URL Halaman Video (1 URL per baris)</label>
        <textarea
          id="wr-urls"
          rows="3"
          bind:value={urlsInput}
          placeholder="https://contoh-situs.com/video-1"
          disabled={submitting}
        ></textarea>
      </div>

      <div class="field-row">
        <div class="field">
          <label for="wr-subdir">Subfolder Output (di dalam /workspace)</label>
          <input id="wr-subdir" type="text" bind:value={outputSubdir} disabled={submitting} />
        </div>
        <div class="field">
          <label for="wr-cookies">Cookie Sesi Opsional (header Cookie atau JSON, tidak disimpan ke log)</label>
          <input
            id="wr-cookies"
            type="password"
            autocomplete="off"
            bind:value={cookiesInput}
            placeholder="name1=val1; name2=val2"
            disabled={submitting}
          />
        </div>
      </div>

      <div class="form-footer">
        <label class="checkbox-label" for="wr-tor">
          <input id="wr-tor" type="checkbox" bind:checked={useTor} disabled={submitting} />
          Gunakan Tor Split-Proxy (origin lewat Tor, segmen CDN langsung)
        </label>
        <button type="submit" class="btn-primary" disabled={submitting || !urlsInput.trim()}>
          {submitting ? 'Mengirim...' : 'Mulai Rekam'}
        </button>
      </div>
    </form>
  </section>

  <section class="panel">
    <h2>Daftar Job Rekaman ({jobs.length})</h2>
    {#if jobs.length === 0}
      <p class="muted">Belum ada job rekaman.</p>
    {:else}
      <div class="job-list">
        {#each jobs as job (job.id)}
          <article class="job-card">
            <div class="job-top">
              <div>
                <strong>{job.title || job.url}</strong>
                <div class="muted small">{job.url}</div>
              </div>
              <div class="job-badges">
                <span class="status-pill {stateClass(job.state)}">{stateLabel(job.state)}</span>
                {#if ACTIVE_STATES.has(job.state)}
                  <button
                    type="button"
                    class="btn-danger"
                    onclick={() => void cancelJob(job.id)}
                    disabled={cancelingId === job.id}
                  >
                    <Square size={12} /> Batal
                  </button>
                {/if}
              </div>
            </div>

            <div class="job-meta small">
              <span>Progres: {formatDuration(job.current_time)} / {formatDuration(job.duration)} ({job.percent.toFixed(1)}%)</span>
              {#if job.width > 0 && job.height > 0}
                <span>Resolusi: {job.width}x{job.height}</span>
              {/if}
              <span>Ukuran: {formatBytes(job.size_bytes)}</span>
              <span>Folder: <code>{job.output_subdir}</code></span>
            </div>

            {#if ACTIVE_STATES.has(job.state)}
              <div class="progress-track" aria-label="Progres rekaman">
                <div class="progress-fill" style="width: {Math.min(100, Math.max(0, job.percent))}%"></div>
              </div>
            {/if}

            {#if job.filename}
              <div class="small">File: <code>{job.output_subdir}/{job.filename}</code></div>
            {/if}
            {#if job.message}
              <div class="muted small">{job.message}</div>
            {/if}
            {#if job.error}
              <details class="error-details">
                <summary>Detail kegagalan</summary>
                <pre>{job.error}</pre>
              </details>
            {/if}
          </article>
        {/each}
      </div>
    {/if}
  </section>
</main>

<style>
  .recorder-page { display: grid; gap: 1rem; }
  .recorder-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 1rem; flex-wrap: wrap; }
  .recorder-header h1 { display: flex; align-items: center; gap: 0.5rem; margin: 0 0 0.25rem; font-size: 1.35rem; }
  .header-actions { display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; }
  .panel { background: var(--surface-1, #141821); border: 1px solid var(--border-subtle, #262c3a); border-radius: 10px; padding: 1rem; display: grid; gap: 0.75rem; }
  .panel h2 { margin: 0; font-size: 1.05rem; }
  .recorder-form { display: grid; gap: 0.75rem; }
  .field { display: grid; gap: 0.35rem; }
  .field-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 0.75rem; }
  .field textarea, .field input[type='text'], .field input[type='password'] {
    background: var(--surface-2, #0d1017);
    border: 1px solid var(--border-subtle, #262c3a);
    border-radius: 6px;
    color: inherit;
    padding: 0.5rem 0.65rem;
    font: inherit;
  }
  .form-footer { display: flex; justify-content: space-between; align-items: center; gap: 0.75rem; flex-wrap: wrap; }
  .checkbox-label { display: flex; align-items: center; gap: 0.45rem; font-size: 0.9rem; }
  .btn-primary, .btn-secondary, .btn-danger {
    display: inline-flex; align-items: center; gap: 0.35rem; border-radius: 6px;
    padding: 0.45rem 0.85rem; cursor: pointer; font-weight: 500; border: 1px solid transparent;
  }
  .btn-primary { background: #2563eb; color: #fff; }
  .btn-secondary { background: transparent; border-color: var(--border-subtle, #262c3a); color: inherit; }
  .btn-danger { background: #dc2626; color: #fff; padding: 0.25rem 0.6rem; font-size: 0.8rem; }
  .status-pill { padding: 0.2rem 0.55rem; border-radius: 999px; font-size: 0.78rem; font-weight: 600; }
  .status-ok { background: rgba(34, 197, 94, 0.16); color: #4ade80; }
  .status-active { background: rgba(59, 130, 246, 0.18); color: #60a5fa; }
  .status-error { background: rgba(239, 68, 68, 0.18); color: #f87171; }
  .status-muted { background: rgba(148, 163, 184, 0.16); color: #94a3b8; }
  .alert { padding: 0.65rem 0.85rem; border-radius: 8px; font-size: 0.9rem; }
  .alert-error { background: rgba(239, 68, 68, 0.14); border: 1px solid rgba(239, 68, 68, 0.35); color: #fca5a5; }
  .alert-ok { background: rgba(34, 197, 94, 0.14); border: 1px solid rgba(34, 197, 94, 0.35); color: #86efac; }
  .job-list { display: grid; gap: 0.75rem; }
  .job-card { border: 1px solid var(--border-subtle, #262c3a); border-radius: 8px; padding: 0.75rem; display: grid; gap: 0.45rem; }
  .job-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 0.75rem; }
  .job-badges { display: flex; align-items: center; gap: 0.45rem; }
  .job-meta { display: flex; flex-wrap: wrap; gap: 0.75rem; }
  .progress-track { height: 6px; background: rgba(148, 163, 184, 0.2); border-radius: 999px; overflow: hidden; }
  .progress-fill { height: 100%; background: #3b82f6; transition: width 0.3s ease; }
  .error-details pre { white-space: pre-wrap; margin: 0.35rem 0 0; font-size: 0.8rem; color: #fca5a5; }
  .muted { opacity: 0.72; }
  .small { font-size: 0.84rem; }
</style>
