<script lang="ts">
  import { api } from '$lib/api';
  import { formatBytes } from '$lib/presentation';
  import { HardDrive, RefreshCw, X } from '@lucide/svelte';

  type WorkerDiskItem = {
    worker: string;
    reachable: boolean;
    path?: string;
    total_bytes?: number;
    used_bytes?: number;
    free_bytes?: number;
    used_percent?: number;
    error?: string;
    checked_at?: string;
  };

  const TWO_GIB = 2 * 1024 ** 3;

  type Props = {
    open?: boolean;
    onOpenChange?: (next: boolean) => void;
  };

  let { open: controlledOpen = undefined, onOpenChange = undefined }: Props = $props();
  let internalOpen = $state(false);
  const isOpen = $derived(controlledOpen !== undefined ? controlledOpen : internalOpen);
  let loading = $state(false);
  let error = $state('');
  let items = $state<WorkerDiskItem[]>([]);
  let hasLoaded = $state(false);
  let requestSeq = 0;

  function setOpen(next: boolean) {
    if (onOpenChange) {
      onOpenChange(next);
    } else {
      internalOpen = next;
    }
    if (next) void refresh();
  }

  function handleWindowKeydown(event: KeyboardEvent) {
    if (event.defaultPrevented || event.key !== 'Escape' || !isOpen) return;
    event.preventDefault();
    setOpen(false);
  }

  async function refresh() {
    const seq = ++requestSeq;
    loading = true;
    error = '';
    try {
      const data = await api<{ items?: WorkerDiskItem[] }>('/workers/workspace-disk', { quiet: true });
      if (seq !== requestSeq) return;
      items = Array.isArray(data?.items) ? data.items : [];
      hasLoaded = true;
    } catch (cause) {
      if (seq !== requestSeq) return;
      error = cause instanceof Error ? cause.message : 'Gagal memuat ruang disk worker.';
    } finally {
      if (seq === requestSeq) loading = false;
    }
  }

  function toggle() {
    setOpen(!isOpen);
  }

  const SEVERITY_STYLES = {
    critical: {
      text: 'text-rose-600 dark:text-rose-400',
      bar: 'bg-rose-500',
    },
    low: {
      text: 'text-amber-600 dark:text-amber-400',
      bar: 'bg-amber-500',
    },
    ok: {
      text: 'text-emerald-600 dark:text-emerald-400',
      bar: 'bg-sky-500',
    },
  } as const;

  function diskSeverity(item: WorkerDiskItem): 'critical' | 'low' | 'ok' {
    const totalBytes = Number(item.total_bytes ?? 0);
    const freeBytes = Number(item.free_bytes ?? 0);
    const usedPercent = Number(item.used_percent ?? 0);
    const freePercent = totalBytes > 0 ? (freeBytes / totalBytes) * 100 : 100;
    if (usedPercent >= 92 || freeBytes < TWO_GIB) return 'critical';
    if (freePercent < 15) return 'low';
    return 'ok';
  }
  const maxTotalBytes = $derived(
    items.reduce((max, item) => (item.reachable ? Math.max(max, Number(item.total_bytes ?? 0)) : max), 0),
  );
  const sortedItems = $derived(
    [...items].sort((a, b) => {
      if (a.reachable !== b.reachable) return a.reachable ? -1 : 1;
      return Number(b.free_bytes ?? 0) - Number(a.free_bytes ?? 0);
    }),
  );
</script>

<svelte:window onkeydown={handleWindowKeydown} />

<div class="workspace-disk-widget">
  {#if isOpen}
    <div
      class="fixed bottom-[7.5rem] right-4 z-[85] w-[min(92vw,24rem)] space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-4 shadow-2xl"
      role="dialog"
      aria-label="Panel ruang disk Workspace"
    >
      <header class="flex items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <HardDrive size={16} class="text-sky-500" />
          <h2 class="text-sm font-extrabold">Ruang disk Workspace</h2>
        </div>
        <div class="flex items-center gap-1">
          <button
            type="button"
            class="icon-button !h-8 !w-8"
            aria-label="Muat ulang ruang disk"
            title="Muat ulang"
            disabled={loading}
            onclick={() => void refresh()}
          >
            <RefreshCw size={14} class={loading ? 'animate-spin' : ''} />
          </button>
          <button
            type="button"
            class="icon-button !h-8 !w-8"
            aria-label="Tutup panel ruang disk"
            title="Tutup"
            onclick={() => setOpen(false)}
          >
            <X size={14} />
          </button>
        </div>
      </header>

      {#if error}
        <p class="rounded-xl bg-rose-50 p-2.5 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">
          {error}
        </p>
      {/if}

      {#if loading && !hasLoaded}
        <p class="muted text-xs">Memeriksa ruang disk worker…</p>
      {:else if !items.length}
        <p class="muted text-xs">Tidak ada worker aktif terdaftar.</p>
      {:else}
        <ul class="max-h-72 space-y-2.5 overflow-y-auto pr-0.5">
          {#each sortedItems as item (item.worker)}
            <li class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5 text-xs">
              {#if item.reachable}
                {@const severity = diskSeverity(item)}
                {@const styles = SEVERITY_STYLES[severity]}
                {@const pct = Math.min(100, Math.max(0, Number(item.used_percent ?? 0)))}
                {@const trackPct = maxTotalBytes > 0 ? Math.max(6, Math.min(100, (Number(item.total_bytes ?? 0) / maxTotalBytes) * 100)) : 100}
                <div class="flex items-center justify-between gap-2">
                  <strong class="truncate font-mono text-[11px]" title={item.worker}>{item.worker}</strong>
                  <span class="shrink-0 font-bold {styles.text}">
                    Sisa {formatBytes(item.free_bytes ?? 0)}
                  </span>
                </div>
                <div class="mt-1.5 h-2 w-full overflow-hidden rounded-full bg-[var(--panel)]/40">
                  <div
                    class="flex h-full overflow-hidden rounded-full bg-emerald-500/35"
                    style="width: {trackPct.toFixed(1)}%"
                    title="Kapasitas relatif terhadap disk terbesar"
                  >
                    <div
                      class="h-full transition-all {styles.bar}"
                      style="width: {pct}%"
                    ></div>
                  </div>
                </div>
                <div class="muted mt-1 flex items-center justify-between gap-2 text-[11px]">
                  <span>{formatBytes(item.used_bytes ?? 0)} / {formatBytes(item.total_bytes ?? 0)} ({pct.toFixed(1)}%)</span>
                  {#if severity !== 'ok'}
                    <span class="font-semibold {styles.text}">
                      Ruang menipis
                    </span>
                  {/if}
                </div>
              {:else}
                <div class="flex items-center justify-between gap-2">
                  <strong class="truncate font-mono text-[11px]" title={item.worker}>{item.worker}</strong>
                  <span class="rounded bg-rose-100 px-1.5 py-0.5 text-[11px] font-semibold text-rose-800 dark:bg-rose-950 dark:text-rose-200">
                    {item.error || 'Tidak terjangkau'}
                  </span>
                </div>
              {/if}
            </li>
          {/each}
        </ul>
      {/if}
    </div>
  {/if}

  <button
    type="button"
    class="fixed bottom-4 right-4 z-[85] flex h-11 w-11 items-center justify-center rounded-full border border-[var(--line)] bg-[var(--panel-strong)] text-[var(--ink)] shadow-lg transition hover:scale-105 hover:border-sky-500/60"
    aria-label="Ruang disk Workspace"
    aria-expanded={isOpen}
    title="Ruang disk Workspace"
    onclick={toggle}
  >
    <HardDrive size={19} />
  </button>
</div>
