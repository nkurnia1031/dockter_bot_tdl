<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { gatewayMode } from '$lib/gateway-mode.svelte';
  import { formatBytes } from '$lib/presentation';
  import { Download, RefreshCw } from '@lucide/svelte';

  type Aria2ActivityTask = {
    gid: string;
    kind: string;
    file_name: string;
    status: string;
    completed_bytes: number;
    total_bytes: number;
    speed_bytes_per_second: number;
    error_code: string;
    reason_code: string;
    error_message: string;
    route: string;
    path: string;
    updated_at: number;
    worker: string;
  };

  const ACTIVE_STATUSES = new Set(['active', 'waiting', 'queued', 'refreshing', 'paused', 'held']);
  const POLL_ACTIVE_MS = 3000;
  const STATUS_META: Record<string, { label: string; badgeClass: string }> = {
    complete: { label: 'selesai', badgeClass: 'badge succeeded' },
    succeeded: { label: 'selesai', badgeClass: 'badge succeeded' },
    error: { label: 'gagal', badgeClass: 'badge failed' },
    failed: { label: 'gagal', badgeClass: 'badge failed' },
    removed: { label: 'dibatalkan', badgeClass: 'badge cancelled' },
    cancelled: { label: 'dibatalkan', badgeClass: 'badge cancelled' },
    active: { label: 'berjalan', badgeClass: 'badge running' },
    refreshing: { label: 'menyegarkan', badgeClass: 'badge running' },
    waiting: { label: 'antre', badgeClass: 'badge queued' },
    queued: { label: 'antre', badgeClass: 'badge queued' },
    paused: { label: 'dijeda', badgeClass: 'badge queued' },
    held: { label: 'ditahan', badgeClass: 'badge queued' },
  };

  const isLite = $derived($gatewayMode === 'lite');
  let tasks = $state<Aria2ActivityTask[]>([]);
  let loading = $state(false);
  let loadError = $state('');

  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let fetchSeq = 0;
  let unmounted = false;

  const activeCount = $derived(
    tasks.filter((t) => ACTIVE_STATUSES.has(t.status)).length
  );

  function clearTimer() {
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function schedulePoll() {
    clearTimer();
    if (unmounted || $gatewayMode !== 'full') return;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
    if (activeCount > 0) {
      pollTimer = setTimeout(() => {
        pollTimer = null;
        void loadTasks();
      }, POLL_ACTIVE_MS);
    }
  }

  function statusMeta(status: string): { label: string; badgeClass: string } {
    const key = status.toLowerCase();
    return STATUS_META[key] || { label: key, badgeClass: 'badge queued' };
  }

  function taskPercent(task: Aria2ActivityTask): number | undefined {
    if (task.total_bytes > 0) {
      return Math.min(100, Math.max(0, (task.completed_bytes * 100) / task.total_bytes));
    }
    if (task.status === 'complete') return 100;
    return undefined;
  }

  async function loadTasks() {
    if (unmounted || $gatewayMode !== 'full') return;
    const seq = ++fetchSeq;
    loading = true;
    try {
      const workerRes = await api<{ items?: Array<{ name?: string; enabled?: boolean }> }>('/workers', { quiet: true });
      const workers = (Array.isArray(workerRes?.items) ? workerRes.items : [])
        .filter((w) => w && w.name && w.enabled !== false)
        .map((w) => String(w.name));
      const settled = await Promise.allSettled(
        workers.map(async (workerName) => {
          const res = await api<{ items?: Record<string, unknown>[] }>(
            `/workers/${encodeURIComponent(workerName)}/aria2/links/tasks`,
            { quiet: true }
          );
          if (!Array.isArray(res?.items)) throw new Error('Respons task Aria2 tidak valid');
          return res.items
            .map((item) => ({
              gid: String(item.gid || ''),
              kind: String(item.kind || 'direct'),
              file_name: String(item.file_name || item.gid || 'Task Aria2'),
              status: String(item.status || 'queued').toLowerCase(),
              completed_bytes: Math.max(0, Number(item.completed_bytes || 0)),
              total_bytes: Math.max(0, Number(item.total_bytes || 0)),
              speed_bytes_per_second: Math.max(0, Number(item.speed_bytes_per_second || 0)),
              error_code: item.error_code ? String(item.error_code) : '',
              reason_code: item.reason_code ? String(item.reason_code) : '',
              error_message: item.error_message ? String(item.error_message) : '',
              route: item.route ? String(item.route) : 'non',
              path: String(item.path || item.directory || item.target_dir || ''),
              updated_at: Number(item.updated_at || 0),
              worker: workerName,
            }))
            .filter((t) => Boolean(t.gid));
        })
      );
      if (unmounted || seq !== fetchSeq) return;
      const unavailable: string[] = [];
      const merged: Aria2ActivityTask[] = [];
      for (const [idx, result] of settled.entries()) {
        if (result.status === 'fulfilled') {
          merged.push(...result.value);
        } else {
          unavailable.push(workers[idx]);
          merged.push(...tasks.filter((t) => t.worker === workers[idx]));
        }
      }
      merged.sort((a, b) => {
        const aActive = ACTIVE_STATUSES.has(a.status) ? 1 : 0;
        const bActive = ACTIVE_STATUSES.has(b.status) ? 1 : 0;
        if (aActive !== bActive) return bActive - aActive;
        if (a.updated_at !== b.updated_at) return b.updated_at - a.updated_at;
        return a.worker.localeCompare(b.worker) || a.gid.localeCompare(b.gid);
      });
      tasks = merged.slice(0, 50);
      loadError = unavailable.length
        ? `Status Aria2 belum diperbarui untuk ${unavailable.join(', ')}.`
        : '';
    } catch (cause) {
      if (unmounted || seq !== fetchSeq) return;
      loadError = cause instanceof Error ? cause.message : 'Gagal memuat aktivitas Aria2.';
    } finally {
      if (seq === fetchSeq) {
        loading = false;
        schedulePoll();
      }
    }
  }

  $effect(() => {
    if ($gatewayMode === 'full') {
      void loadTasks();
    } else {
      clearTimer();
      tasks = [];
      loadError = '';
    }
  });

  onMount(() => {
    const onMutation = () => {
      void loadTasks();
    };
    const onVisibility = () => {
      if (document.visibilityState === 'visible') {
        void loadTasks();
      } else {
        clearTimer();
      }
    };
    window.addEventListener('tme3:aria2-tasks-changed', onMutation);
    window.addEventListener('tme3:jobs-changed', onMutation);
    window.addEventListener('tme3:data-mutated', onMutation);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      unmounted = true;
      clearTimer();
      window.removeEventListener('tme3:aria2-tasks-changed', onMutation);
      window.removeEventListener('tme3:jobs-changed', onMutation);
      window.removeEventListener('tme3:data-mutated', onMutation);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  });
</script>

{#if !isLite && (tasks.length > 0 || loadError)}
  <section class="panel mt-6 p-4 sm:p-5" aria-label="Aktivitas Unduh Cepat Aria2">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <Download size={17} class="text-sky-500" />
        <h2 class="text-base font-extrabold">Unduh Cepat &amp; Aria2 Links</h2>
        {#if activeCount > 0}
          <span class="badge running">{activeCount} aktif</span>
        {/if}
      </div>
      <button
        type="button"
        class="button secondary !px-3 !py-1.5 text-xs"
        disabled={loading}
        onclick={() => void loadTasks()}
      >
        <RefreshCw size={14} class={loading ? 'animate-spin' : ''} />Refresh
      </button>
    </div>

    {#if loadError}
      <p class="mt-3 rounded-xl bg-rose-50 p-2.5 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">
        {loadError}
      </p>
    {/if}

    <div class="mt-3 space-y-2">
      {#each tasks as task (`${task.worker}:${task.gid}`)}
        {@const pct = taskPercent(task)}
        {@const meta = statusMeta(task.status)}
        {@const errText = [task.error_message, task.reason_code, task.error_code].filter(Boolean).join(' · ')}
        <article class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-3 text-xs">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
              <span class="rounded bg-violet-500/15 px-1.5 py-0.5 text-[10px] font-bold uppercase text-violet-600 dark:text-violet-300">
                Aria2 · {task.kind}
              </span>
              <strong class="truncate">{task.file_name}</strong>
              <span class={meta.badgeClass}>{meta.label}</span>
            </div>
            <span class="muted shrink-0 font-mono text-[11px]">
              {task.worker} · {task.route === 'tor' ? 'Tor' : 'Direct'}
            </span>
          </div>

          {#if pct !== undefined || ACTIVE_STATUSES.has(task.status)}
            <div class="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-[var(--panel)]/40">
              {#if pct !== undefined}
                <div class="h-full rounded-full bg-sky-500 transition-all" style={`width:${pct.toFixed(1)}%`}></div>
              {:else}
                <div class="h-full w-1/3 animate-pulse rounded-full bg-sky-500/70"></div>
              {/if}
            </div>
          {/if}

          <div class="muted mt-1.5 flex flex-wrap items-center justify-between gap-2 text-[11px]">
            <span>
              {#if task.total_bytes > 0}
                {formatBytes(task.completed_bytes)} / {formatBytes(task.total_bytes)}
                {#if pct !== undefined} ({pct.toFixed(1)}%){/if}
              {:else if task.completed_bytes > 0}
                {formatBytes(task.completed_bytes)}
              {:else}
                {meta.label}
              {/if}
              {#if task.speed_bytes_per_second > 0}
                · {formatBytes(task.speed_bytes_per_second)}/dtk
              {/if}
            </span>
            {#if task.path}
              <span class="truncate font-mono text-[10px]" title={task.path}>{task.path}</span>
            {/if}
          </div>

          {#if errText && (task.status === 'error' || task.status === 'failed' || task.status === 'held')}
            <p class="mt-1.5 text-[11px] text-rose-700 dark:text-rose-300">{errText}</p>
          {/if}
        </article>
      {/each}
    </div>
  </section>
{/if}
