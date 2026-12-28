<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { api } from '$lib/api';
  import { gatewayMode } from '$lib/gateway-mode.svelte';
  import { jobMonitor, type MonitorJob } from '$lib/job-monitor.svelte';
  import { formatDuration, normalizeJobProgress, phaseLabel } from '$lib/job-progress';
  import { formatBytes, jobMessage, textValue } from '$lib/presentation';
  import { Activity, Boxes, ChevronRight, FileText, RefreshCw, X } from '@lucide/svelte';

  type Props = {
    open?: boolean;
    onOpenChange?: (next: boolean) => void;
  };

  type Aria2LinkTask = {
    gid: string;
    kind: string;
    file_name: string;
    status: string;
    completed_bytes: number;
    total_bytes: number;
    speed_bytes_per_second: number;
    error_code?: string;
    reason_code?: string;
    error_message?: string;
    refresh_attempts?: number;
    retry_after_seconds?: number;
    route?: 'non' | 'tor' | string;
    directory?: string;
    path?: string;
    target_dir?: string;
    worker: string;
  };

  type JobEventItem = {
    sequence?: number;
    event_type?: string;
    status?: string;
    message?: string;
    created_at?: string;
    progress?: Record<string, any>;
    error?: Record<string, any> | string | null;
  };

  const ACTIVE_GATEWAY_STATUSES = 'queued,dispatched,running,paused';
  const ACTIVE_ARIA2_STATUSES = new Set(['active', 'waiting', 'queued', 'refreshing', 'paused', 'held']);
  const TERMINAL_GATEWAY_STATUSES = new Set(['succeeded', 'failed', 'cancelled']);
  const MAX_JOB_PAGES = 20;
  const JOB_PAGE_LIMIT = 100;
  const FULL_ACTIVE_POLL_MS = 2000;
  const LITE_ACTIVE_POLL_MS = 10_000;
  const IDLE_BACKOFF_MS = [10_000, 20_000, 30_000] as const;

  let { open: controlledOpen = undefined, onOpenChange = undefined }: Props = $props();
  let internalOpen = $state(false);
  const isOpen = $derived(controlledOpen !== undefined ? controlledOpen : internalOpen);
  const isLite = $derived($gatewayMode === 'lite');

  let gatewayJobs = $state<MonitorJob[]>([]);
  let aria2Tasks = $state<Aria2LinkTask[]>([]);
  let loading = $state(false);
  let loadError = $state('');
  let hasLoaded = $state(false);

  // Read-only detail modal state (either Gateway job or Aria2 Links task)
  let detailKind = $state<'none' | 'gateway' | 'aria2'>('none');
  let selectedJob = $state<MonitorJob | null>(null);
  let selectedJobEvents = $state<JobEventItem[]>([]);
  let selectedJobLogLines = $state<string[]>([]);
  let detailLoading = $state(false);
  let detailError = $state('');
  let detailLogOpen = $state(false);

  let selectedTask = $state<Aria2LinkTask | null>(null);
  let selectedTaskTerminal = $state(false);

  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let idleStreak = 0;
  let fetchSeq = 0;
  let detailSeq = 0;
  let unmounted = false;
  let cachedWorkers: string[] = [];
  let workersFetchedAt = 0;

  const totalActiveCount = $derived(gatewayJobs.length + aria2Tasks.length);

  function setOpen(next: boolean) {
    if (onOpenChange) {
      onOpenChange(next);
    } else {
      internalOpen = next;
    }
    if (next) {
      void refreshAll({ force: true });
    }
  }

  function toggle() {
    setOpen(!isOpen);
  }

  function clearTimer() {
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function isTabVisible(): boolean {
    if (typeof document === 'undefined') return true;
    return document.visibilityState !== 'hidden';
  }

  function scheduleNextPoll() {
    clearTimer();
    if (unmounted || !isTabVisible()) return;
    const hasActive = totalActiveCount > 0 || (detailKind === 'gateway' && selectedJob && !TERMINAL_GATEWAY_STATUSES.has(String(selectedJob.status || '')));
    let delayMs: number;
    if (hasActive) {
      idleStreak = 0;
      delayMs = isLite ? LITE_ACTIVE_POLL_MS : FULL_ACTIVE_POLL_MS;
    } else {
      const idx = Math.max(0, Math.min(IDLE_BACKOFF_MS.length - 1, idleStreak));
      delayMs = IDLE_BACKOFF_MS[idx];
      idleStreak = Math.min(IDLE_BACKOFF_MS.length - 1, idleStreak + 1);
    }
    pollTimer = setTimeout(() => {
      pollTimer = null;
      void refreshAll();
    }, delayMs);
  }

  function compareJobsFifo(a: MonitorJob, b: MonitorJob): number {
    const timeA = String(a.created_at || '');
    const timeB = String(b.created_at || '');
    if (timeA !== timeB) return timeA.localeCompare(timeB);
    return String(a.id || '').localeCompare(String(b.id || ''));
  }

  function compareTasksStable(a: Aria2LinkTask, b: Aria2LinkTask): number {
    const workerCmp = String(a.worker || '').localeCompare(String(b.worker || ''));
    if (workerCmp !== 0) return workerCmp;
    return String(a.gid || '').localeCompare(String(b.gid || ''));
  }

  async function fetchAllGatewayActiveJobs(): Promise<MonitorJob[]> {
    const byId = new Map<string, MonitorJob>();
    let offset = 0;
    for (let pageIndex = 0; pageIndex < MAX_JOB_PAGES; pageIndex += 1) {
      const path = `/jobs?scope=global&view=summary&status=${ACTIVE_GATEWAY_STATUSES}&limit=${JOB_PAGE_LIMIT}&offset=${offset}`;
      const res = await jobMonitor.fetchJobs(path, { quiet: true });
      const items = Array.isArray(res.items) ? res.items : [];
      for (const item of items) {
        if (item && typeof item === 'object' && item.id) {
          byId.set(String(item.id), item);
        }
      }
      const nextOffset = res.next_offset;
      if (typeof nextOffset !== 'number' || nextOffset <= offset || items.length === 0) {
        break;
      }
      offset = nextOffset;
    }
    return [...byId.values()].sort(compareJobsFifo);
  }

  async function resolveEnabledWorkers(force = false): Promise<string[]> {
    if (isLite) return [];
    const now = Date.now();
    if (!force && cachedWorkers.length > 0 && now - workersFetchedAt < 30_000) {
      return cachedWorkers;
    }
    try {
      const res = await api<{ items?: Array<{ name?: string; enabled?: boolean }> }>('/workers', { quiet: true });
      const names = (Array.isArray(res?.items) ? res.items : [])
        .filter((w) => w && w.name && w.enabled !== false)
        .map((w) => String(w.name));
      cachedWorkers = [...new Set(names)].sort((a, b) => a.localeCompare(b));
      workersFetchedAt = now;
      return cachedWorkers;
    } catch {
      return cachedWorkers;
    }
  }

  async function fetchAllAria2ActiveTasks(forceWorkers = false) {
    const workers = await resolveEnabledWorkers(forceWorkers);
    const unavailable: string[] = [];
    const results = await Promise.allSettled(
      workers.map(async (workerName) => {
        const res = await api<{ items?: Record<string, any>[] }>(
          `/workers/${encodeURIComponent(workerName)}/aria2/links/tasks`,
          { quiet: true }
        );
        if (!Array.isArray(res?.items)) throw new Error('Respons task Aria2 tidak valid');
        const rawItems = res.items;
        return rawItems
          .filter((item) => item && ACTIVE_ARIA2_STATUSES.has(String(item.status || '').toLowerCase()))
          .map((item) => ({
            gid: String(item.gid || ''),
            kind: String(item.kind || 'direct'),
            file_name: String(item.file_name || item.gid || 'Task Aria2'),
            status: String(item.status || 'waiting').toLowerCase(),
            completed_bytes: Math.max(0, Number(item.completed_bytes || 0)),
            total_bytes: Math.max(0, Number(item.total_bytes || 0)),
            speed_bytes_per_second: Math.max(0, Number(item.speed_bytes_per_second || 0)),
            error_code: item.error_code ? String(item.error_code) : '',
            reason_code: item.reason_code ? String(item.reason_code) : '',
            error_message: item.error_message ? String(item.error_message) : '',
            refresh_attempts: Number(item.refresh_attempts || 0),
            retry_after_seconds: Number(item.retry_after_seconds || 0),
            route: item.route ? String(item.route) : 'non',
            directory: item.directory ? String(item.directory) : '',
            path: item.path ? String(item.path) : '',
            target_dir: item.target_dir ? String(item.target_dir) : '',
            worker: workerName,
          }))
          .filter((t) => Boolean(t.gid));
      })
    );
    const merged: Aria2LinkTask[] = [];
    for (const [index, settled] of results.entries()) {
      if (settled.status === 'fulfilled') {
        merged.push(...settled.value);
      } else {
        const worker = workers[index];
        unavailable.push(worker);
        merged.push(...aria2Tasks.filter((task) => task.worker === worker));
      }
    }
    return { tasks: merged.sort(compareTasksStable), unavailable };
  }

  async function refreshAll({ force = false }: { force?: boolean } = {}) {
    if (unmounted || $gatewayMode === null) return;
    const seq = ++fetchSeq;
    loading = true;
    try {
      if (force) jobMonitor.invalidate();
      const [jobs, { tasks, unavailable }] = await Promise.all([
        fetchAllGatewayActiveJobs(),
        fetchAllAria2ActiveTasks(force),
      ]);
      if (unmounted || seq !== fetchSeq) return;
      gatewayJobs = jobs;
      aria2Tasks = tasks;
      loadError = unavailable.length
        ? `Status Aria2 belum diperbarui untuk ${unavailable.join(', ')}. Menampilkan data terakhir.`
        : '';
      hasLoaded = true;

      // Keep open detail modal synchronized (including terminal transition)
      if (detailKind === 'gateway' && selectedJob?.id) {
        const stillActive = jobs.find((j) => String(j.id) === String(selectedJob?.id));
        if (stillActive) {
          selectedJob = { ...selectedJob, ...stillActive };
        }
        if (!TERMINAL_GATEWAY_STATUSES.has(String(selectedJob.status || ''))) {
          void loadGatewayJobDetail(String(selectedJob.id), { silent: true });
        }
      } else if (detailKind === 'aria2' && selectedTask) {
        const match = tasks.find((t) => t.worker === selectedTask?.worker && t.gid === selectedTask?.gid);
        if (match) {
          selectedTask = match;
          selectedTaskTerminal = false;
        } else {
          selectedTaskTerminal = true;
        }
      }
    } catch (cause) {
      if (unmounted || seq !== fetchSeq) return;
      loadError = cause instanceof Error ? cause.message : 'Gagal memuat daftar monitor aktif.';
    } finally {
      if (!unmounted && seq === fetchSeq) {
        loading = false;
        scheduleNextPoll();
      }
    }
  }

  async function loadGatewayJobDetail(jobId: string, { silent = false }: { silent?: boolean } = {}) {
    const seq = ++detailSeq;
    if (!silent) {
      detailLoading = true;
      detailError = '';
    }
    try {
      const detail = await api<MonitorJob>(`/jobs/${encodeURIComponent(jobId)}`, { quiet: true });
      if (unmounted || seq !== detailSeq || detailKind !== 'gateway') return;
      if (detail && typeof detail === 'object') {
        selectedJob = { ...(selectedJob || {}), ...detail };
      }
      if (!isLite) {
        const [eventsRes, logRes] = await Promise.allSettled([
          api<{ items?: JobEventItem[] }>(`/jobs/${encodeURIComponent(jobId)}/events`, { quiet: true }),
          api<{ log?: { lines?: string[] }; lines?: string[] }>(`/jobs/${encodeURIComponent(jobId)}/log-snapshot`, { quiet: true }),
        ]);
        if (unmounted || seq !== detailSeq || detailKind !== 'gateway') return;
        if (eventsRes.status === 'fulfilled') {
          selectedJobEvents = Array.isArray(eventsRes.value?.items) ? eventsRes.value.items : [];
        }
        if (logRes.status === 'fulfilled') {
          const lines = logRes.value?.log?.lines ?? logRes.value?.lines ?? [];
          selectedJobLogLines = Array.isArray(lines) ? lines.map((l) => String(l)) : [];
        }
      } else {
        selectedJobEvents = [];
        selectedJobLogLines = [];
      }
    } catch (cause) {
      if (unmounted || seq !== detailSeq || detailKind !== 'gateway') return;
      if (!silent) {
        detailError = cause instanceof Error ? cause.message : 'Detail job tidak dapat dimuat.';
      }
    } finally {
      if (!unmounted && seq === detailSeq) {
        detailLoading = false;
      }
    }
  }

  function openGatewayDetail(job: MonitorJob) {
    detailKind = 'gateway';
    selectedJob = { ...job };
    selectedTask = null;
    selectedTaskTerminal = false;
    selectedJobEvents = [];
    selectedJobLogLines = [];
    detailError = '';
    detailLogOpen = false;
    void loadGatewayJobDetail(String(job.id));
  }

  function openAria2Detail(task: Aria2LinkTask) {
    detailKind = 'aria2';
    selectedTask = { ...task };
    selectedTaskTerminal = false;
    selectedJob = null;
    selectedJobEvents = [];
    selectedJobLogLines = [];
    detailError = '';
  }

  function closeDetail() {
    detailSeq += 1;
    detailKind = 'none';
    detailLoading = false;
    selectedJob = null;
    selectedTask = null;
    selectedTaskTerminal = false;
    selectedJobEvents = [];
    selectedJobLogLines = [];
    detailError = '';
    detailLogOpen = false;
  }

  function handleWindowKeydown(event: KeyboardEvent) {
    if (event.defaultPrevented || event.key !== 'Escape') return;
    if (detailKind !== 'none') {
      event.preventDefault();
      closeDetail();
      return;
    }
    if (isOpen) {
      event.preventDefault();
      setOpen(false);
    }
  }

  function jobKindTitle(job: MonitorJob): string {
    const labels: Record<string, string> = {
      export: 'Export',
      download: 'Download',
      quick_mode: 'Quick Mode',
      storage_upload: 'Upload Storage',
      storage_download: 'Download Storage',
      storage_sync: 'Sync Storage',
      storage_rclone_manage: 'Kelola Rclone',
      storage_transfer: 'Transfer Storage',
      pikpak_download: 'Download PikPak/TeraBox',
      chat_send: 'Kirim ke Chat',
      tts: 'TTS',
      utility: 'Utility',
      backup: 'Backup',
    };
    const raw = String(job.kind || 'job');
    return labels[raw] || raw.replaceAll('_', ' ');
  }

  function statusBadgeClass(status: string): string {
    const s = String(status || '').toLowerCase();
    if (s === 'succeeded' || s === 'complete') return 'badge succeeded';
    if (s === 'failed' || s === 'error') return 'badge failed';
    if (s === 'paused' || s === 'held' || s === 'cancelled') return 'badge paused';
    if (s === 'running' || s === 'active' || s === 'refreshing') return 'badge running';
    return 'badge queued';
  }

  function taskPercent(task: Aria2LinkTask): number | undefined {
    if (task.total_bytes > 0) {
      return Math.min(100, Math.max(0, (task.completed_bytes * 100) / task.total_bytes));
    }
    return undefined;
  }

  function routeLabel(route: string | undefined): string {
    return route === 'tor' ? 'Tor' : 'Direct';
  }

  function taskPathLabel(task: Aria2LinkTask): string {
    return task.path || task.directory || task.target_dir || '—';
  }

  function taskErrorLabel(task: Aria2LinkTask): string {
    return [task.error_message, task.reason_code, task.error_code].filter(Boolean).join(' · ');
  }

  onMount(() => {
    const releaseMonitor = jobMonitor.registerSubscriber();
    const onMutation = () => {
      idleStreak = 0;
      void refreshAll({ force: true });
    };
    const onVisibility = () => {
      if (isTabVisible()) {
        idleStreak = 0;
        void refreshAll();
      } else {
        clearTimer();
      }
    };
    window.addEventListener('tme3:data-mutated', onMutation);
    window.addEventListener('tme3:jobs-changed', onMutation);
    window.addEventListener('tme3:job-finished', onMutation);
    window.addEventListener('tme3:aria2-tasks-changed', onMutation);
    document.addEventListener('visibilitychange', onVisibility);
    void refreshAll();

    return () => {
      unmounted = true;
      clearTimer();
      releaseMonitor();
      window.removeEventListener('tme3:data-mutated', onMutation);
      window.removeEventListener('tme3:jobs-changed', onMutation);
      window.removeEventListener('tme3:job-finished', onMutation);
      window.removeEventListener('tme3:aria2-tasks-changed', onMutation);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  });

  onDestroy(() => {
    unmounted = true;
    clearTimer();
  });
</script>

<svelte:window onkeydown={handleWindowKeydown} />

<div class="active-job-mini-tray">
  {#if isOpen}
    <div
      class="fixed bottom-[7.5rem] right-4 z-[86] flex max-h-[min(70vh,32rem)] w-[min(92vw,26rem)] flex-col rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-4 shadow-2xl"
      role="dialog"
      aria-label="Mini tray monitor aktif"
    >
      <header class="mb-3 flex items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <Activity size={16} class="text-sky-500" />
          <h2 class="text-sm font-extrabold">Mini tray monitor aktif</h2>
          <span class="badge running">{totalActiveCount}</span>
        </div>
        <div class="flex items-center gap-1">
          <button
            type="button"
            class="icon-button !h-8 !w-8"
            aria-label="Muat ulang monitor aktif"
            title="Muat ulang"
            disabled={loading}
            onclick={() => void refreshAll({ force: true })}
          >
            <RefreshCw size={14} class={loading ? 'animate-spin' : ''} />
          </button>
          <button
            type="button"
            class="icon-button !h-8 !w-8"
            aria-label="Tutup mini tray monitor aktif"
            title="Tutup"
            onclick={() => setOpen(false)}
          >
            <X size={14} />
          </button>
        </div>
      </header>

      {#if loadError}
        <p class="mb-2 rounded-xl bg-rose-50 p-2.5 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">
          {loadError}
        </p>
      {/if}

      <div class="min-h-0 flex-1 space-y-2 overflow-y-auto pr-0.5">
        {#if loading && !hasLoaded}
          <p class="muted text-xs">Memuat job dan task aktif…</p>
        {:else if totalActiveCount === 0}
          <p class="muted py-6 text-center text-xs">Tidak ada job atau task aktif saat ini.</p>
        {:else}
          {#each gatewayJobs as job (job.id)}
            {@const progress = normalizeJobProgress(job)}
            {@const pct = progress.overall.percent ?? progress.item.percent}
            {@const speed = Number(progress.transfer?.speed_bps || 0)}
            {@const eta = progress.transfer?.eta_seconds}
            <article class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5 text-xs">
              <div class="flex items-start justify-between gap-2">
                <div class="min-w-0 flex-1">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-bold text-sky-600 dark:text-sky-300">Gateway</span>
                    <strong class="truncate">{jobKindTitle(job)}</strong>
                    <span class={statusBadgeClass(job.status)}>{job.status}</span>
                  </div>
                  <p class="muted mt-0.5 truncate text-[11px]" title={progress.message || jobMessage(job)}>
                    {progress.item?.name || progress.message || jobMessage(job)}
                  </p>
                </div>
                <button
                  type="button"
                  class="button secondary shrink-0 !px-2 !py-1 text-[11px]"
                  aria-label={`Detail ${jobKindTitle(job)} ${String(job.id).slice(0, 8)}`}
                  onclick={() => openGatewayDetail(job)}
                >
                  Detail <ChevronRight size={12} />
                </button>
              </div>

              <div class="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-[var(--panel)]/40">
                {#if pct !== undefined}
                  <div class="h-full rounded-full bg-sky-500 transition-all" style={`width:${pct.toFixed(1)}%`}></div>
                {:else}
                  <div class="h-full w-1/3 animate-pulse rounded-full bg-sky-500/70" aria-label="Progres tak tentu"></div>
                {/if}
              </div>

              <div class="muted mt-1.5 flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 text-[11px]">
                <span>
                  {pct !== undefined ? `${pct.toFixed(1)}%` : phaseLabel(progress.phase)}
                  {#if speed > 0} · {formatBytes(speed)}/dtk{/if}
                  {#if eta !== undefined && eta !== null && Number.isFinite(Number(eta))} · ETA {formatDuration(eta)}{/if}
                </span>
                <span class="truncate font-mono text-[10px]">
                  {job.worker || '—'} · {job.profile || '—'}
                </span>
              </div>
            </article>
          {/each}

          {#each aria2Tasks as task (`${task.worker}:${task.gid}`)}
            {@const pct = taskPercent(task)}
            <article class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5 text-xs">
              <div class="flex items-start justify-between gap-2">
                <div class="min-w-0 flex-1">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span class="rounded bg-violet-500/15 px-1.5 py-0.5 text-[10px] font-bold text-violet-600 dark:text-violet-300">Aria2 Links</span>
                    <strong class="truncate" title={task.file_name}>{task.file_name}</strong>
                    <span class={statusBadgeClass(task.status)}>{task.status}</span>
                  </div>
                  <p class="muted mt-0.5 truncate font-mono text-[10px]">
                    {task.kind} · {routeLabel(task.route)}
                  </p>
                </div>
                <button
                  type="button"
                  class="button secondary shrink-0 !px-2 !py-1 text-[11px]"
                  aria-label={`Detail Aria2 ${task.file_name}`}
                  onclick={() => openAria2Detail(task)}
                >
                  Detail <ChevronRight size={12} />
                </button>
              </div>

              <div class="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-[var(--panel)]/40">
                {#if pct !== undefined}
                  <div class="h-full rounded-full bg-violet-500 transition-all" style={`width:${pct.toFixed(1)}%`}></div>
                {:else}
                  <div class="h-full w-1/3 animate-pulse rounded-full bg-violet-500/70" aria-label="Progres tak tentu"></div>
                {/if}
              </div>

              <div class="muted mt-1.5 flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 text-[11px]">
                <span>
                  {pct !== undefined ? `${pct.toFixed(1)}%` : 'Berjalan'}
                  {#if task.speed_bytes_per_second > 0} · {formatBytes(task.speed_bytes_per_second)}/dtk{/if}
                  {#if task.total_bytes > 0} · {formatBytes(task.completed_bytes)} / {formatBytes(task.total_bytes)}{/if}
                </span>
                <span class="truncate font-mono text-[10px]">{task.worker}</span>
              </div>
            </article>
          {/each}
        {/if}
      </div>
    </div>
  {/if}

  {#if totalActiveCount > 0}
    <button
      type="button"
      class="fixed bottom-[4.25rem] right-4 z-[85] flex h-11 w-11 items-center justify-center rounded-full border border-[var(--line)] bg-[var(--panel-strong)] text-[var(--ink)] shadow-lg transition hover:scale-105 hover:border-sky-500/60"
      aria-label={`Mini tray monitor aktif (${totalActiveCount} aktif)`}
      aria-expanded={isOpen}
      title={`Mini tray monitor aktif (${totalActiveCount} aktif)`}
      onclick={toggle}
    >
      <Activity size={19} class="text-sky-500" />
      <span
        data-testid="active-job-mini-tray-badge"
        class="absolute -right-1 -top-1 flex min-h-5 min-w-5 items-center justify-center rounded-full bg-sky-500 px-1 text-[10px] font-black text-white shadow"
      >
        {totalActiveCount}
      </span>
    </button>
  {/if}
</div>

{#if detailKind === 'gateway' && selectedJob}
  {@const progress = normalizeJobProgress(selectedJob)}
  {@const pct = progress.overall.percent ?? progress.item.percent}
  {@const speed = Number(progress.transfer?.speed_bps || 0)}
  {@const eta = progress.transfer?.eta_seconds}
  <div
    class="fixed inset-0 z-[95] flex items-center justify-center bg-slate-950/60 p-4 backdrop-blur-xs"
    role="presentation"
    onclick={(event) => { if (event.target === event.currentTarget) closeDetail(); }}
  >
    <div
      class="flex max-h-[85vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] shadow-2xl"
      role="dialog"
      aria-modal="true"
      aria-label={`Detail job ${jobKindTitle(selectedJob)}`}
    >
      <header class="flex items-center justify-between gap-2 border-b border-[var(--line)] px-4 py-3">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <span class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-bold text-sky-600 dark:text-sky-300">Gateway</span>
            <h2 class="truncate text-sm font-extrabold">{jobKindTitle(selectedJob)}</h2>
            <span class={statusBadgeClass(selectedJob.status)}>{selectedJob.status}</span>
          </div>
          <p class="muted mt-0.5 truncate font-mono text-[11px]">#{selectedJob.id}</p>
        </div>
        <button
          type="button"
          class="icon-button !h-8 !w-8 shrink-0"
          aria-label="Tutup detail job"
          onclick={closeDetail}
        >
          <X size={15} />
        </button>
      </header>

      <div class="min-h-0 flex-1 space-y-3 overflow-y-auto p-4 text-xs">
        {#if detailLoading}
          <p class="muted">Memuat detail job…</p>
        {/if}
        {#if detailError}
          <p class="rounded-xl bg-rose-50 p-2.5 text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">{detailError}</p>
        {/if}

        <div class="grid gap-2 sm:grid-cols-2">
          <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5">
            <span class="muted block text-[10px] font-bold uppercase">Worker</span>
            <strong class="font-mono">{selectedJob.worker || '—'}</strong>
          </div>
          <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5">
            <span class="muted block text-[10px] font-bold uppercase">Profil</span>
            <strong class="font-mono">{selectedJob.profile || '—'}</strong>
          </div>
        </div>

        <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-3 space-y-2">
          <div class="flex items-center justify-between gap-2">
            <strong>{phaseLabel(progress.phase)}</strong>
            <span class="font-mono">{pct !== undefined ? `${pct.toFixed(1)}%` : 'Tak tentu'}</span>
          </div>
          <div class="h-2 w-full overflow-hidden rounded-full bg-[var(--panel)]/40">
            {#if pct !== undefined}
              <div class="h-full rounded-full bg-sky-500 transition-all" style={`width:${pct.toFixed(1)}%`}></div>
            {:else}
              <div class="h-full w-1/3 animate-pulse rounded-full bg-sky-500/70"></div>
            {/if}
          </div>
          <p class="muted break-words">{progress.message || jobMessage(selectedJob)}</p>
          <div class="flex flex-wrap gap-3 text-[11px]">
            {#if speed > 0}<span>Kecepatan: <b>{formatBytes(speed)}/dtk</b></span>{/if}
            {#if eta !== undefined && eta !== null && Number.isFinite(Number(eta))}<span>ETA: <b>{formatDuration(eta)}</b></span>{/if}
            {#if progress.counters.succeeded || progress.counters.failed || progress.counters.skipped}
              <span>Berhasil: <b>{progress.counters.succeeded}</b> · Gagal: <b>{progress.counters.failed}</b> · Dilewati: <b>{progress.counters.skipped}</b></span>
            {/if}
          </div>
        </div>

        {#if selectedJob.error}
          <section class="rounded-xl border border-rose-300 bg-rose-50 p-3 text-rose-900 dark:border-rose-900 dark:bg-rose-950/60 dark:text-rose-200" role="alert">
            <strong class="block text-[11px] uppercase">Error</strong>
            <p class="mt-1 break-words">{textValue(selectedJob.error?.message || selectedJob.error)}</p>
          </section>
        {/if}

        {#if !isLite && selectedJobEvents.length}
          <section class="space-y-1.5">
            <h3 class="muted text-[11px] font-bold uppercase">Milestone / Event ({selectedJobEvents.length})</h3>
            <ul class="max-h-40 space-y-1 overflow-y-auto rounded-xl border border-[var(--line)] p-2">
              {#each selectedJobEvents as ev, idx (`${ev.sequence ?? idx}:${ev.event_type ?? ''}`)}
                <li class="flex items-start justify-between gap-2 border-b border-[var(--line)]/50 pb-1 last:border-b-0 last:pb-0">
                  <span class="min-w-0 flex-1 break-words">
                    <b class="font-mono">{ev.event_type || ev.status || 'event'}</b>
                    {#if ev.message || ev.progress?.message} — {ev.message || ev.progress?.message}{/if}
                  </span>
                  {#if ev.status}<span class={statusBadgeClass(ev.status)}>{ev.status}</span>{/if}
                </li>
              {/each}
            </ul>
          </section>
        {/if}

        {#if !isLite && selectedJobLogLines.length}
          <section class="space-y-1.5">
            <button
              type="button"
              class="button secondary !px-2.5 !py-1 text-xs"
              onclick={() => { detailLogOpen = !detailLogOpen; }}
            >
              <FileText size={13} />{detailLogOpen ? 'Sembunyikan Log' : `Lihat Log (${selectedJobLogLines.length} baris)`}
            </button>
            {#if detailLogOpen}
              <pre class="max-h-52 overflow-auto rounded-xl border border-[var(--line)] bg-slate-950 p-3 font-mono text-[11px] text-slate-100">{selectedJobLogLines.join('\n')}</pre>
            {/if}
          </section>
        {/if}
      </div>
    </div>
  </div>
{:else if detailKind === 'aria2' && selectedTask}
  {@const pct = taskPercent(selectedTask)}
  {@const errText = taskErrorLabel(selectedTask)}
  <div
    class="fixed inset-0 z-[95] flex items-center justify-center bg-slate-950/60 p-4 backdrop-blur-xs"
    role="presentation"
    onclick={(event) => { if (event.target === event.currentTarget) closeDetail(); }}
  >
    <div
      class="flex max-h-[85vh] w-full max-w-xl flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] shadow-2xl"
      role="dialog"
      aria-modal="true"
      aria-label={`Detail task Aria2 ${selectedTask.file_name}`}
    >
      <header class="flex items-center justify-between gap-2 border-b border-[var(--line)] px-4 py-3">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <span class="rounded bg-violet-500/15 px-1.5 py-0.5 text-[10px] font-bold text-violet-600 dark:text-violet-300">Aria2 Links</span>
            <h2 class="truncate text-sm font-extrabold">{selectedTask.file_name}</h2>
            <span class={selectedTaskTerminal ? 'badge queued' : statusBadgeClass(selectedTask.status)}>
              {selectedTaskTerminal ? 'selesai / terminal' : selectedTask.status}
            </span>
          </div>
          <p class="muted mt-0.5 truncate font-mono text-[11px]">GID: {selectedTask.gid} · {selectedTask.kind}</p>
        </div>
        <button
          type="button"
          class="icon-button !h-8 !w-8 shrink-0"
          aria-label="Tutup detail task Aria2"
          onclick={closeDetail}
        >
          <X size={15} />
        </button>
      </header>

      <div class="min-h-0 flex-1 space-y-3 overflow-y-auto p-4 text-xs">
        <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-3 space-y-2">
          <div class="flex items-center justify-between gap-2">
            <strong>Progres unduhan</strong>
            <span class="font-mono">{pct !== undefined ? `${pct.toFixed(1)}%` : 'Tak tentu'}</span>
          </div>
          <div class="h-2 w-full overflow-hidden rounded-full bg-[var(--panel)]/40">
            {#if pct !== undefined}
              <div class="h-full rounded-full bg-violet-500 transition-all" style={`width:${pct.toFixed(1)}%`}></div>
            {:else}
              <div class="h-full w-1/3 animate-pulse rounded-full bg-violet-500/70"></div>
            {/if}
          </div>
          <div class="flex flex-wrap gap-3 text-[11px]">
            <span>Ukuran: <b>{selectedTask.total_bytes > 0 ? `${formatBytes(selectedTask.completed_bytes)} / ${formatBytes(selectedTask.total_bytes)}` : 'Tidak diketahui'}</b></span>
            <span>Kecepatan: <b>{selectedTask.speed_bytes_per_second > 0 ? `${formatBytes(selectedTask.speed_bytes_per_second)}/dtk` : '0 B/dtk'}</b></span>
          </div>
        </div>

        <div class="grid gap-2 sm:grid-cols-2">
          <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5">
            <span class="muted block text-[10px] font-bold uppercase">Worker</span>
            <strong class="font-mono">{selectedTask.worker}</strong>
          </div>
          <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5">
            <span class="muted block text-[10px] font-bold uppercase">Rute jaringan</span>
            <strong>{routeLabel(selectedTask.route)}{selectedTask.refresh_attempts ? ` · refresh ${selectedTask.refresh_attempts}×` : ''}</strong>
          </div>
          <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5 sm:col-span-2">
            <span class="muted block text-[10px] font-bold uppercase">Path tujuan</span>
            <strong class="break-all font-mono">{taskPathLabel(selectedTask)}</strong>
          </div>
        </div>

        {#if errText}
          <section class="rounded-xl border border-rose-300 bg-rose-50 p-3 text-rose-900 dark:border-rose-900 dark:bg-rose-950/60 dark:text-rose-200" role="alert">
            <strong class="block text-[11px] uppercase">Error</strong>
            <p class="mt-1 break-words">{errText}</p>
          </section>
        {/if}
      </div>
    </div>
  </div>
{/if}
