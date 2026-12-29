<script lang="ts">
  import { untrack } from 'svelte';
  import { api } from '$lib/api';
  import type { ActivityItem } from '$lib/activity-manager.svelte';
  import { cleanWorkerLogLines } from '$lib/job-detail';
  import { formatBytes } from '$lib/presentation';
  import { formatDuration } from '$lib/job-progress';
  import { Clipboard, RefreshCw, Search, SquareTerminal, X } from '@lucide/svelte';

  type Props = {
    open: boolean;
    item: ActivityItem | null;
    onClose: () => void;
  };

  let { open, item, onClose }: Props = $props();

  let lines = $state<string[]>([]);
  let loading = $state(false);
  let error = $state('');
  let filterText = $state('');
  let autoRefresh = $state(true);
  let copied = $state(false);
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let logSeq = 0;

  const visibleLines = $derived.by(() => {
    const q = filterText.trim().toLowerCase();
    if (!q) return lines;
    return lines.filter((line) => line.toLowerCase().includes(q));
  });

  function clearTimer() {
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  async function loadLog(target: ActivityItem) {
    const seq = ++logSeq;
    loading = true;
    error = '';
    try {
      let nextLines: string[] = [];
      if (target.source === 'getlink' && target.getlinkJob) {
        const raw = target.getlinkJob.error_log || target.getlinkJob.last_log_line || '';
        nextLines = raw ? raw.split(/\r?\n/) : [];
      } else if (target.source === 'gateway') {
        const snap = await api<{ lines?: string[]; log?: string | { lines?: string[]; text?: string } }>(
          `/jobs/${encodeURIComponent(target.id)}/log-snapshot`,
          { quiet: true }
        ).catch(() => null);
        const rawLogLines =
          (snap && Array.isArray(snap.lines) && snap.lines.length ? snap.lines : null) ||
          (snap && snap.log && typeof snap.log === 'object' && Array.isArray(snap.log.lines) && snap.log.lines.length
            ? snap.log.lines
            : null) ||
          (snap && snap.log && typeof snap.log === 'object' && typeof snap.log.text === 'string' && snap.log.text.trim()
            ? snap.log.text.split(/\r?\n/)
            : null) ||
          (snap && typeof snap.log === 'string' && snap.log.trim() ? snap.log.split(/\r?\n/) : null);
        if (rawLogLines) {
          nextLines = cleanWorkerLogLines(rawLogLines);
        } else {
          const evRes = await api<{ items?: Record<string, any>[] }>(
            `/jobs/${encodeURIComponent(target.id)}/events`,
            { quiet: true }
          ).catch(() => ({ items: [] }));
          nextLines = (evRes?.items || [])
            .map((ev) => `[${ev.event_type || ev.status}] ${ev.progress?.message || ev.error?.message || ev.message || ''}`.trim())
            .filter(Boolean);
        }
      }
      if (seq !== logSeq) return;
      lines = nextLines;
    } catch (cause) {
      if (seq !== logSeq) return;
      error = cause instanceof Error ? cause.message : 'Gagal memuat log.';
    } finally {
      if (seq === logSeq) {
        loading = false;
        clearTimer();
        if (open && autoRefresh && target.isActive) {
          pollTimer = setTimeout(() => {
            if (open && item && item.uid === target.uid && autoRefresh) {
              void loadLog(item);
            }
          }, 2500);
        }
      }
    }
  }

  $effect(() => {
    const uid = open ? (item?.uid ?? '') : '';
    clearTimer();
    if (uid) {
      filterText = '';
      const current = untrack(() => item);
      if (current) void loadLog(current);
    } else {
      logSeq += 1;
      lines = [];
    }
    return () => clearTimer();
  });

  $effect(() => {
    if (open && autoRefresh && item?.isActive && pollTimer === null && !loading) {
      const current = untrack(() => item);
      if (current) {
        pollTimer = setTimeout(() => {
          pollTimer = null;
          if (open && autoRefresh && item && item.uid === current.uid) {
            void loadLog(item);
          }
        }, 2500);
      }
    } else if (!autoRefresh) {
      clearTimer();
    }
  });

  async function copyLogs() {
    if (!visibleLines.length) return;
    try {
      await navigator.clipboard.writeText(visibleLines.join('\n'));
      copied = true;
      setTimeout(() => { copied = false; }, 1500);
    } catch {
      error = 'Clipboard tidak dapat diakses.';
    }
  }
</script>

{#if open && item}
  {@const current = item}
  <div
    class="fixed inset-0 z-[95] flex items-center justify-center bg-slate-950/65 p-3 sm:p-5 backdrop-blur-xs"
    role="presentation"
    onclick={(ev) => { if (ev.target === ev.currentTarget) onClose(); }}
  >
    <div
      class="flex h-[82vh] w-full max-w-4xl flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] shadow-2xl"
      role="dialog"
      aria-modal="true"
      aria-label={`Live Log ${current.title}`}
      data-testid="activity-log-modal"
    >
      <header class="flex items-center justify-between gap-2 border-b border-[var(--line)] px-4 py-3">
        <div class="flex min-w-0 items-center gap-2">
          <SquareTerminal size={16} class="shrink-0 text-sky-500" />
          <div class="min-w-0">
            <h2 class="truncate text-sm font-extrabold">Live Log · {current.title}</h2>
            <p class="muted truncate font-mono text-[11px]">
              {current.statusLabel}
              {#if current.speedBps > 0} · {formatBytes(current.speedBps)}/dtk{/if}
              {#if current.etaSeconds !== null && current.etaSeconds !== undefined} · ETA {formatDuration(current.etaSeconds)}{/if}
            </p>
          </div>
        </div>
        <button type="button" class="icon-button !h-8 !w-8" aria-label="Tutup modal log" onclick={onClose}>
          <X size={15} />
        </button>
      </header>

      <div class="flex flex-wrap items-center gap-2 border-b border-[var(--line)] px-4 py-2 text-xs">
        <div class="relative min-w-[12rem] flex-1">
          <Search size={13} class="muted pointer-events-none absolute left-2.5 top-2.5" />
          <input
            type="search"
            class="field w-full !pl-8 text-xs"
            placeholder="Filter baris log…"
            aria-label="Filter baris log"
            bind:value={filterText}
          />
        </div>
        {#if current.isActive}
          <label class="flex items-center gap-1.5 text-[11px]">
            <input type="checkbox" bind:checked={autoRefresh} />Auto-refresh
          </label>
        {/if}
        <button type="button" class="button secondary !px-2.5 !py-1 text-xs" disabled={loading} onclick={() => void loadLog(current)}>
          <RefreshCw size={12} class={loading ? 'animate-spin' : ''} />Refresh
        </button>
        <button type="button" class="button secondary !px-2.5 !py-1 text-xs" disabled={!visibleLines.length} onclick={() => void copyLogs()}>
          <Clipboard size={12} />{copied ? 'Tersalin' : 'Salin Log'}
        </button>
      </div>

      <div class="min-h-0 flex-1 overflow-auto bg-slate-950 p-3 font-mono text-[11px] leading-5 text-slate-100">
        {#if error}
          <p class="text-rose-300" role="alert">{error}</p>
        {:else if loading && !lines.length}
          <p class="text-slate-400">Memuat log…</p>
        {:else if visibleLines.length}
          <pre class="whitespace-pre-wrap break-words">{visibleLines.join('\n')}</pre>
        {:else}
          <p class="text-slate-400">Belum ada baris log yang tersedia.</p>
        {/if}
      </div>
    </div>
  </div>
{/if}
