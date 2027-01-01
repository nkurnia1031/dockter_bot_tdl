<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import WorkspaceExplorer from './WorkspaceExplorer.svelte';
  import {
    ArrowLeft,
    ArrowRight,
    ChevronDown,
    ChevronRight,
    ExternalLink,
    FolderOutput,
    RefreshCw,
    RotateCcw,
    SlidersHorizontal,
    Square,
    Trash2,
    Video,
  } from '@lucide/svelte';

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
    workspace_worker?: string;
    error?: string;
  };

  type WorkerOption = {
    name: string;
    enabled?: boolean;
    selected?: boolean;
  };

  let {
    embedded = false,
    onSubmitted,
  }: {
    embedded?: boolean;
    onSubmitted?: (info?: { message?: string }) => void;
  } = $props();

  const ACTIVE_STATES = new Set(['queued', 'opening', 'starting_player', 'recording', 'remuxing']);

  let status = $state<RecorderStatus | null>(null);
  let loading = $state(false);
  let submitting = $state(false);
  let busyJobId = $state('');
  let pageVisible = $state(true);
  let error = $state('');
  let notice = $state('');

  let step = $state<1 | 2>(1);
  let urlsInput = $state('');
  let cookiesInput = $state('');
  let useTor = $state(true);
  let showAdvanced = $state(false);
  let filenameInput = $state('');
  let stallTimeoutSec = $state(30);
  let maxDurationSec = $state(3600);

  let workers = $state<WorkerOption[]>([]);
  let selectedWorker = $state('');
  let selectedFolders = $state<string[]>([]);
  let explorerCurrentPath = $state('/workspace');
  let outputSubdir = $state('web-recordings');
  let lastSyncedFolder = '';

  const jobs = $derived(status?.jobs ?? []);
  const hasActiveJobs = $derived(
    Boolean(status?.available) &&
      ((status?.active_jobs ?? 0) > 0 || jobs.some((j) => ACTIVE_STATES.has(j.state)))
  );
  const parsedUrls = $derived(
    urlsInput
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean)
  );
  const effectiveSubdir = $derived(normalizeSubdir(outputSubdir) || 'web-recordings');
  const effectiveWorkspaceWorker = $derived(
    String(status?.workspace_worker || '').trim() || selectedWorker
  );

  function normalizeSubdir(raw: string): string {
    const clean = String(raw || '').trim().replace(/\\/g, '/').replace(/\/+$/, '');
    if (!clean || clean === '/workspace') return '';
    if (clean.startsWith('/workspace/')) {
      return clean.slice('/workspace/'.length).replace(/^\/+/, '');
    }
    if (clean.startsWith('/')) {
      return clean;
    }
    return clean;
  }

  function workspacePathToSubdir(path: string): string {
    const clean = String(path || '').trim().replace(/\\/g, '/').replace(/\/+$/, '');
    if (!clean || clean === '/workspace') return '';
    if (clean.startsWith('/workspace/')) return clean.slice('/workspace/'.length).replace(/^\/+/, '');
    return clean;
  }

  $effect(() => {
    const picked = selectedFolders[0] || '';
    if (picked && picked !== lastSyncedFolder) {
      lastSyncedFolder = picked;
      const rel = workspacePathToSubdir(picked);
      outputSubdir = rel || 'web-recordings';
      if (!rel) {
        selectedFolders = [];
        lastSyncedFolder = '';
      }
    } else if (!picked && lastSyncedFolder) {
      lastSyncedFolder = '';
    }
  });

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

  function statePillClass(state: string): string {
    if (state === 'completed') {
      return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300';
    }
    if (state === 'failed') {
      return 'bg-rose-500/15 text-rose-700 dark:text-rose-300';
    }
    if (state === 'cancelled') {
      return 'bg-slate-500/15 text-slate-600 dark:text-slate-300';
    }
    return 'bg-sky-500/15 text-sky-700 dark:text-sky-300';
  }

  function dispatchRecorderChanged() {
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new Event('tme3:web-recorder-changed'));
    }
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

  async function loadWorkers() {
    try {
      const response = await api<{ items?: WorkerOption[] }>('/workers');
      const enabled = (response?.items ?? []).filter(
        (item) => item && typeof item.name === 'string' && item.name.trim() && item.enabled !== false
      );
      workers = enabled;
      if (!selectedWorker && enabled.length > 0) {
        selectedWorker =
          enabled.find((item) => {
            const lower = item.name.trim().toLowerCase();
            return lower === 'worker-local' || lower === 'local' || lower.includes('utama');
          })?.name || enabled[0].name;
      }
    } catch {
      // Optional for workspace browsing; WorkspaceExplorer still works with default worker.
    }
  }

  function goToStep1() {
    step = 1;
  }

  function goToStep2() {
    if (parsedUrls.length === 0) {
      error = 'Masukkan minimal satu URL halaman video.';
      return;
    }
    error = '';
    step = 2;
  }

  function changeWorker(target: string) {
    if (target === selectedWorker) return;
    selectedWorker = target;
    selectedFolders = [];
    lastSyncedFolder = '';
    explorerCurrentPath = '/workspace';
  }

  async function handleSubmit() {
    const lines = parsedUrls;
    if (lines.length === 0) {
      error = 'Masukkan minimal satu URL halaman video.';
      return;
    }

    submitting = true;
    error = '';
    notice = '';
    let submitted = 0;
    try {
      const targetSubdir = effectiveSubdir;
      const cleanCookies = cookiesInput.trim();
      const cleanFilename = filenameInput.trim();
      const parsedStall = Number.parseInt(String(stallTimeoutSec), 10);
      const parsedMaxDuration = Number.parseInt(String(maxDurationSec), 10);

      for (const url of lines) {
        const payload: Record<string, unknown> = {
          url,
          output_subdir: targetSubdir,
          use_tor: useTor,
        };
        if (cleanCookies) payload.cookies = cleanCookies;
        if (cleanFilename) payload.filename = cleanFilename;
        if (Number.isFinite(parsedStall) && parsedStall >= 10 && parsedStall <= 300) {
          payload.stall_timeout_sec = parsedStall;
        }
        if (Number.isFinite(parsedMaxDuration) && parsedMaxDuration >= 60 && parsedMaxDuration <= 14400) {
          payload.max_duration_sec = parsedMaxDuration;
        }

        await api('/web-recorder/jobs', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
        submitted += 1;
      }

      urlsInput = '';
      cookiesInput = '';
      filenameInput = '';
      step = 1;
      notice = `${submitted} job rekaman ditambahkan ke antrean.`;
      dispatchRecorderChanged();
      onSubmitted?.({ message: notice });
      if (!embedded) {
        await refresh();
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Gagal mengirim job rekaman.';
      error = submitted > 0 ? `${submitted} job masuk, namun sebagian gagal: ${msg}` : msg;
      if (submitted > 0) {
        dispatchRecorderChanged();
      }
    } finally {
      submitting = false;
    }
  }

  async function cancelJob(jobId: string) {
    busyJobId = jobId;
    error = '';
    try {
      await api(`/web-recorder/jobs/${encodeURIComponent(jobId)}/cancel`, {
        method: 'POST',
        body: '{}',
      });
      dispatchRecorderChanged();
      await refresh();
    } catch {
      error = 'Gagal menghentikan job rekaman.';
    } finally {
      busyJobId = '';
    }
  }

  async function retryJob(jobId: string) {
    busyJobId = jobId;
    error = '';
    try {
      await api(`/web-recorder/jobs/${encodeURIComponent(jobId)}/retry`, {
        method: 'POST',
        body: '{}',
      });
      dispatchRecorderChanged();
      await refresh();
    } catch {
      error = 'Gagal mengulang job rekaman.';
    } finally {
      busyJobId = '';
    }
  }

  async function deleteJob(jobId: string) {
    busyJobId = jobId;
    error = '';
    try {
      await api(`/web-recorder/jobs/${encodeURIComponent(jobId)}`, {
        method: 'DELETE',
      });
      dispatchRecorderChanged();
      await refresh();
    } catch {
      error = 'Gagal menghapus job rekaman.';
    } finally {
      busyJobId = '';
    }
  }

  $effect(() => {
    const shouldPoll = !embedded && pageVisible && hasActiveJobs;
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
    const handleRecorderChanged = () => {
      if (!embedded && !loading) void refresh();
    };
    updateVisibility();
    document.addEventListener('visibilitychange', updateVisibility);
    if (!embedded) {
      window.addEventListener('tme3:web-recorder-changed', handleRecorderChanged);
    }
    void refresh();
    void loadWorkers();
    return () => {
      document.removeEventListener('visibilitychange', updateVisibility);
      if (!embedded) {
        window.removeEventListener('tme3:web-recorder-changed', handleRecorderChanged);
      }
    };
  });
</script>

<svelte:head>
  {#if !embedded}
    <title>Web Recorder · tme3bot</title>
  {/if}
</svelte:head>

<div class={embedded ? 'flex flex-col lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'space-y-4'}>
  {#if !embedded}
    <header class="flex flex-wrap items-start justify-between gap-3">
      <div class="flex items-start gap-3">
        <div class="grid size-11 shrink-0 place-items-center rounded-2xl bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-200">
          <Video size={22} />
        </div>
        <div>
          <h1 class="text-2xl font-black tracking-tight">Web Recorder</h1>
          <p class="muted mt-0.5 text-sm">
            Rekam stream &lt;video&gt; langsung dari headless Brave (captureStream + Tor split-proxy) ke Workspace.
          </p>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-1.5">
        {#if status}
          <span
            class={`rounded-full px-2.5 py-1 text-xs font-bold ${
              status.available
                ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                : 'bg-rose-500/15 text-rose-700 dark:text-rose-300'
            }`}
          >
            {status.available ? 'Recorder Aktif' : 'Recorder Offline'}
          </span>
          {#if status.available}
            <span
              class={`rounded-full px-2.5 py-1 text-xs font-bold ${
                status.tor_ready
                  ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                  : 'bg-slate-500/15 text-slate-600 dark:text-slate-300'
              }`}
            >
              {status.tor_ready ? 'Tor Siap' : 'Tor Nonaktif'}
            </span>
          {/if}
        {/if}
        <button
          type="button"
          class="button secondary !min-h-0 !px-2.5 !py-1 text-xs"
          onclick={() => void refresh()}
          disabled={loading}
        >
          <RefreshCw size={13} class={loading ? 'animate-spin' : ''} /> Refresh
        </button>
        <a href="/activity/" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs">
          <ExternalLink size={13} /> Lihat di Aktivitas
        </a>
      </div>
    </header>
  {/if}

  <section
    class={embedded
      ? 'flex flex-col lg:min-h-0 lg:flex-1 lg:overflow-hidden'
      : 'flex max-h-[calc(100dvh-11.5rem)] min-h-[24rem] flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-3.5 sm:p-4'}
  >
    <nav
      class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[var(--line)] pb-2 text-xs"
      aria-label="Langkah wizard Web Recorder"
      data-testid="web-recorder-wizard-steps"
    >
      <div class="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          class={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 font-bold transition-colors ${
            step === 1
              ? 'border-sky-500/40 bg-sky-500/15 text-sky-700 dark:text-sky-300'
              : 'border-transparent text-[var(--muted)] hover:bg-[var(--surface-soft)] hover:text-[var(--ink)]'
          }`}
          aria-current={step === 1 ? 'step' : undefined}
          onclick={goToStep1}
        >
          <span>1. Sumber &amp; Opsi</span>
        </button>
        <ChevronRight size={14} class="muted shrink-0" />
        <button
          type="button"
          class={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 font-bold transition-colors disabled:opacity-50 ${
            step === 2
              ? 'border-sky-500/40 bg-sky-500/15 text-sky-700 dark:text-sky-300'
              : 'border-transparent text-[var(--muted)] hover:bg-[var(--surface-soft)] hover:text-[var(--ink)]'
          }`}
          aria-current={step === 2 ? 'step' : undefined}
          disabled={parsedUrls.length === 0 || submitting}
          onclick={goToStep2}
        >
          <span>2. Folder Output</span>
        </button>
      </div>

      {#if embedded}
        <div class="flex flex-wrap items-center gap-1.5">
          {#if status}
            <span
              class={`rounded-full px-2 py-0.5 text-[11px] font-bold ${
                status.available
                  ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                  : 'bg-rose-500/15 text-rose-700 dark:text-rose-300'
              }`}
            >
              {status.available ? 'Recorder Aktif' : 'Recorder Offline'}
            </span>
            {#if status.available}
              <span
                class={`rounded-full px-2 py-0.5 text-[11px] font-bold ${
                  status.tor_ready
                    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                    : 'bg-slate-500/15 text-slate-600 dark:text-slate-300'
                }`}
              >
                {status.tor_ready ? 'Tor Siap' : 'Tor Nonaktif'}
              </span>
            {/if}
          {/if}
          <button
            type="button"
            class="button ghost !min-h-0 !px-2 !py-0.5 text-[11px]"
            onclick={() => void refresh()}
            disabled={loading}
            aria-label="Refresh status Web Recorder"
          >
            <RefreshCw size={12} class={loading ? 'animate-spin' : ''} /> Refresh
          </button>
        </div>
      {/if}
    </nav>

    {#if error}
      <p
        role="alert"
        class="mt-2 shrink-0 rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-200"
      >
        {error}
      </p>
    {/if}
    {#if notice}
      <p
        role="status"
        class="mt-2 shrink-0 rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-200"
      >
        {notice}
      </p>
    {/if}

    {#if step === 1}
      <div class="flex min-h-0 flex-1 flex-col gap-2.5 overflow-y-auto pt-2.5">
        <div class="space-y-1">
          <label for="wr-urls" class="block text-xs font-bold">
            URL Halaman Video (1 URL per baris)
          </label>
          <textarea
            id="wr-urls"
            rows="4"
            class="field w-full font-mono text-xs"
            bind:value={urlsInput}
            placeholder="https://contoh-situs.com/video-1"
            disabled={submitting}
          ></textarea>
        </div>

        <div class="space-y-1">
          <label for="wr-cookies" class="block text-xs font-bold">
            Cookie Sesi Opsional <span class="muted font-normal">(header Cookie atau JSON, tidak disimpan ke log)</span>
          </label>
          <input
            id="wr-cookies"
            type="password"
            autocomplete="off"
            class="field !min-h-0 !py-1.5 text-xs"
            bind:value={cookiesInput}
            placeholder="name1=val1; name2=val2"
            disabled={submitting}
          />
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 px-3 py-2">
          <label for="wr-tor" class="flex cursor-pointer items-center gap-2 text-xs font-semibold">
            <input id="wr-tor" type="checkbox" bind:checked={useTor} disabled={submitting} />
            <span>Gunakan Tor Split-Proxy <span class="muted font-normal">(origin lewat Tor, segmen CDN langsung)</span></span>
          </label>

          <button
            type="button"
            class="button ghost !min-h-0 !px-2 !py-1 text-xs"
            aria-expanded={showAdvanced}
            onclick={() => (showAdvanced = !showAdvanced)}
          >
            <SlidersHorizontal size={12} />
            Opsi lanjutan
            <ChevronDown size={12} class={`transition-transform ${showAdvanced ? 'rotate-180' : ''}`} />
          </button>
        </div>

        {#if showAdvanced}
          <div class="grid gap-2.5 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/40 p-2.5 sm:grid-cols-3">
            <div class="space-y-1">
              <label for="wr-filename" class="block text-[11px] font-bold">Nama file opsional</label>
              <input
                id="wr-filename"
                type="text"
                class="field !min-h-0 !py-1 text-xs"
                bind:value={filenameInput}
                placeholder="otomatis dari judul"
                maxlength="160"
                disabled={submitting}
              />
            </div>
            <div class="space-y-1">
              <label for="wr-stall-timeout" class="block text-[11px] font-bold">Stall timeout (detik)</label>
              <input
                id="wr-stall-timeout"
                type="number"
                min="10"
                max="300"
                class="field !min-h-0 !py-1 text-xs"
                bind:value={stallTimeoutSec}
                disabled={submitting}
              />
            </div>
            <div class="space-y-1">
              <label for="wr-max-duration" class="block text-[11px] font-bold">Durasi maks (detik)</label>
              <input
                id="wr-max-duration"
                type="number"
                min="60"
                max="14400"
                class="field !min-h-0 !py-1 text-xs"
                bind:value={maxDurationSec}
                disabled={submitting}
              />
            </div>
          </div>
        {/if}
      </div>

      <footer class="mt-2 flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2">
        <span class="muted text-xs font-semibold">
          {parsedUrls.length} URL siap · {useTor ? 'Tor Split-Proxy' : 'Direct'}
        </span>
        <button
          type="button"
          class="button primary !min-h-0 !px-3.5 !py-1.5 text-xs"
          onclick={goToStep2}
          disabled={parsedUrls.length === 0 || submitting}
        >
          Lanjut: Folder Output <ArrowRight size={14} />
        </button>
      </footer>
    {:else}
      <div class={`flex flex-col gap-2 pt-2 ${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'min-h-0 flex-1 overflow-hidden'}`}>
        <div class="shrink-0 space-y-1">
          <label for="wr-subdir" class="block text-xs font-bold">
            Subfolder Output <span class="muted font-normal">(di dalam /workspace Web Recorder — pilih di bawah atau ketik folder baru)</span>
          </label>
          <input
            id="wr-subdir"
            type="text"
            class="field !min-h-0 !py-1.5 font-mono text-xs"
            bind:value={outputSubdir}
            oninput={() => {
              if (selectedFolders.length) {
                selectedFolders = [];
                lastSyncedFolder = '';
              }
            }}
            placeholder="web-recordings"
            maxlength="200"
            disabled={submitting}
          />
        </div>

        <div class={`flex flex-col ${embedded ? 'lg:min-h-0 lg:flex-1' : 'min-h-0 flex-1'}`}>
          <WorkspaceExplorer
            single={true}
            compact={true}
            worker={effectiveWorkspaceWorker}
            bind:selected={selectedFolders}
          />
        </div>

        <div class="flex shrink-0 flex-wrap items-center gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/60 px-3 py-1.5 text-xs">
          <span class="rounded-md bg-sky-500/15 px-2 py-0.5 font-bold text-sky-700 dark:text-sky-300">
            {parsedUrls.length} URL
          </span>
          <span class="rounded-md bg-[var(--surface-soft)] px-2 py-0.5 font-semibold">
            Rute: {useTor ? 'Tor Split-Proxy' : 'Direct'}
          </span>
          {#if effectiveWorkspaceWorker}
            <span class="rounded-md bg-[var(--surface-soft)] px-2 py-0.5 font-mono text-[11px] font-semibold">
              Host: {effectiveWorkspaceWorker}
            </span>
          {/if}
          <span class="flex min-w-0 items-center gap-1 truncate font-mono text-[11px] font-semibold">
            <FolderOutput size={13} class="muted shrink-0" />
            <span class="truncate">/workspace/{effectiveSubdir}</span>
          </span>
        </div>
      </div>

      <footer class="mt-2 flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2">
        <button
          type="button"
          class="button secondary !min-h-0 !px-3 !py-1.5 text-xs"
          onclick={goToStep1}
          disabled={submitting}
        >
          <ArrowLeft size={14} /> Kembali
        </button>
        <button
          type="button"
          class="button primary !min-h-0 !px-3.5 !py-1.5 text-xs"
          onclick={() => void handleSubmit()}
          disabled={submitting || parsedUrls.length === 0}
        >
          <Video size={14} class={submitting ? 'animate-pulse' : ''} />
          {submitting ? 'Mengirim...' : 'Mulai Rekam'}
        </button>
      </footer>
    {/if}
  </section>

  {#if !embedded}
    <section class="card space-y-3 p-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h2 class="text-base font-extrabold">Daftar Job Rekaman ({jobs.length})</h2>
        <a href="/activity/" class="button ghost !min-h-0 !px-2 !py-1 text-xs">
          <ExternalLink size={12} /> Lihat di Aktivitas
        </a>
      </div>

      {#if jobs.length === 0}
        <p class="muted text-xs">Belum ada job rekaman.</p>
      {:else}
        <div class="space-y-2.5">
          {#each jobs as job (job.id)}
            <article class="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/40 p-3">
              <div class="flex flex-wrap items-start justify-between gap-2">
                <div class="min-w-0 flex-1">
                  <strong class="block truncate text-sm font-bold">{job.title || job.url}</strong>
                  <div class="muted truncate text-xs">{job.url}</div>
                </div>

                <div class="flex shrink-0 flex-wrap items-center gap-1.5">
                  <span class={`rounded-full px-2.5 py-0.5 text-[11px] font-bold ${statePillClass(job.state)}`}>
                    {stateLabel(job.state)}
                  </span>

                  {#if ACTIVE_STATES.has(job.state)}
                    <button
                      type="button"
                      class="button secondary !min-h-0 border-rose-500/40 !px-2 !py-1 text-[11px] text-rose-600 hover:bg-rose-500/10 dark:text-rose-300"
                      onclick={() => void cancelJob(job.id)}
                      disabled={busyJobId === job.id}
                    >
                      <Square size={12} /> Stop
                    </button>
                  {:else}
                    <button
                      type="button"
                      class="button secondary !min-h-0 !px-2 !py-1 text-[11px]"
                      onclick={() => void retryJob(job.id)}
                      disabled={busyJobId === job.id}
                    >
                      <RotateCcw size={12} /> Retry
                    </button>
                    <button
                      type="button"
                      class="button secondary !min-h-0 border-rose-500/40 !px-2 !py-1 text-[11px] text-rose-600 hover:bg-rose-500/10 dark:text-rose-300"
                      onclick={() => void deleteJob(job.id)}
                      disabled={busyJobId === job.id}
                    >
                      <Trash2 size={12} /> Hapus
                    </button>
                  {/if}
                </div>
              </div>

              <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
                <span>Progres: {formatDuration(job.current_time)} / {formatDuration(job.duration)} ({job.percent.toFixed(1)}%)</span>
                {#if job.width > 0 && job.height > 0}
                  <span>Resolusi: {job.width}x{job.height}</span>
                {/if}
                <span>Ukuran: {formatBytes(job.size_bytes)}</span>
                <span>Folder: <code class="font-mono text-[11px]">{job.output_subdir}</code></span>
              </div>

              {#if ACTIVE_STATES.has(job.state)}
                <div
                  class="h-1.5 overflow-hidden rounded-full bg-[var(--line)]"
                  aria-label="Progres rekaman"
                >
                  <div
                    class="h-full rounded-full bg-sky-500 transition-all duration-300"
                    style="width: {Math.min(100, Math.max(0, job.percent))}%"
                  ></div>
                </div>
              {/if}

              {#if job.filename}
                <div class="text-xs">
                  File: <code class="font-mono text-[11px]">{job.output_subdir}/{job.filename}</code>
                </div>
              {/if}
              {#if job.message}
                <div class="muted text-xs">{job.message}</div>
              {/if}
              {#if job.error}
                <details class="rounded-lg border border-rose-500/25 bg-rose-500/5 px-2.5 py-1.5 text-xs">
                  <summary class="cursor-pointer font-semibold text-rose-700 dark:text-rose-300">
                    Detail kegagalan
                  </summary>
                  <pre class="mt-1.5 whitespace-pre-wrap font-mono text-[11px] text-rose-700 dark:text-rose-200">{job.error}</pre>
                </details>
              {/if}
            </article>
          {/each}
        </div>
      {/if}
    </section>
  {/if}
</div>
