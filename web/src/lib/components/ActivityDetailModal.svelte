<script lang="ts">
  import { untrack } from 'svelte';
  import { api } from '$lib/api';
  import { formatRecorderDuration, type ActivityItem } from '$lib/activity-manager.svelte';
  import {
    controlPikpakTask,
    reconcileGatewayJob,
    retryStorageUploadItem,
  } from '$lib/job-actions';
  import {
    extractErrorLogExcerpt,
    extractFailedItems,
    extractJobSummaryFacts,
    extractPublicLinks,
  } from '$lib/job-detail';
  import {
    buildPikpakTaskBatches,
    formatDirectFolderCounts,
    isPikpakTaskPausable,
    isPikpakTaskResumable,
    isPikpakTaskTerminal,
    type PikpakTaskFolderNode,
    type PikpakTaskLike,
  } from '$lib/pikpak-task-tree';
  import { formatBytes, formatDate, jobMessage } from '$lib/presentation';
  import {
    Clipboard,
    Download,
    ExternalLink,
    FileText,
    Folder,
    Pause,
    Play,
    RefreshCw,
    RotateCcw,
    Square,
    SquareTerminal,
    X,
  } from '@lucide/svelte';

  type Props = {
    open: boolean;
    item: ActivityItem | null;
    isLite: boolean;
    onClose: () => void;
    onOpenLogModal: (item: ActivityItem) => void;
    onActionRetry: (item: ActivityItem) => void;
    onActionQuickDownload: (item: ActivityItem) => void;
    onActionRetryShareDownload: (item: ActivityItem) => void;
    onMutated: (notice?: string) => void;
  };

  let {
    open,
    item,
    isLite,
    onClose,
    onOpenLogModal,
    onActionRetry,
    onActionQuickDownload,
    onActionRetryShareDownload,
    onMutated,
  }: Props = $props();

  let tab = $state<'summary' | 'files' | 'milestones'>('summary');
  let fullJob = $state<Record<string, any> | null>(null);
  let events = $state<Record<string, any>[]>([]);
  let pikpakTasks = $state<PikpakTaskLike[]>([]);
  let loading = $state(false);
  let actionError = $state('');
  let busyKey = $state('');
  let copiedUrl = $state('');
  let detailSeq = 0;
  let archiveState = $state<{
    available: boolean;
    file_count: number;
    link: { id: string; url: string; file_name: string } | null;
    loading: boolean;
    error?: string;
  } | null>(null);

  const effectiveJob = $derived(fullJob || item?.gatewayJob || null);
  const isPikpakJob = $derived(
    item?.source === 'gateway' &&
      item.kind === 'pikpak_download' &&
      Boolean(item.worker && (effectiveJob?.payload?.batch_id || effectiveJob?.progress?.pikpak?.batch_id))
  );
  const isSingleJsonDownload = $derived(
    item?.source === 'gateway' &&
      item.kind === 'download' &&
      item.status === 'succeeded' &&
      Array.isArray(effectiveJob?.payload?.artifact_keys) &&
      effectiveJob.payload.artifact_keys.length === 1
  );

  const summaryFacts = $derived(
    effectiveJob ? extractJobSummaryFacts(effectiveJob, { isLite }) : []
  );
  const failedItems = $derived(
    effectiveJob ? extractFailedItems(effectiveJob) : []
  );
  const publicLinks = $derived(
    effectiveJob ? extractPublicLinks(effectiveJob) : []
  );
  const errorExcerpt = $derived(
    effectiveJob ? extractErrorLogExcerpt(effectiveJob, events, []) : null
  );
  const pikpakBatches = $derived(buildPikpakTaskBatches(pikpakTasks));
  const unwrappedResult = $derived.by(() => {
    const raw = effectiveJob?.result;
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {} as Record<string, any>;
    const val = (raw as Record<string, any>).value;
    return val && typeof val === 'object' && !Array.isArray(val) ? (val as Record<string, any>) : (raw as Record<string, any>);
  });
  const safelinkUrl = $derived.by(() => {
    if (item?.kind !== 'safelink_resolve') return '';
    const candidate = String(unwrappedResult.final_url || unwrappedResult.destination_url || unwrappedResult.url || '').trim();
    return /^https?:\/\//i.test(candidate) ? candidate : '';
  });

  async function loadDetails(target: ActivityItem) {
    const seq = ++detailSeq;
    loading = true;
    actionError = '';
    fullJob = null;
    events = [];
    pikpakTasks = [];
    archiveState = null;
    try {
      if (target.source === 'gateway') {
        const [jobRes, eventsRes] = await Promise.all([
          api<Record<string, any>>(`/jobs/${encodeURIComponent(target.id)}`, { quiet: true }).catch(() => target.gatewayJob || null),
          isLite
            ? Promise.resolve({ items: [] as Record<string, any>[] })
            : api<{ items?: Record<string, any>[] }>(`/jobs/${encodeURIComponent(target.id)}/events`, { quiet: true }).catch(() => ({ items: [] })),
        ]);
        if (seq !== detailSeq) return;
        fullJob = jobRes;
        events = Array.isArray(eventsRes?.items) ? eventsRes.items : [];

        const batchId = String(jobRes?.payload?.batch_id || jobRes?.progress?.pikpak?.batch_id || '').trim();
        if (target.kind === 'pikpak_download' && target.worker && batchId) {
          const ppRes = await api<{ items?: PikpakTaskLike[] }>(
            `/pikpak/workers/${encodeURIComponent(target.worker)}/tasks?batch_id=${encodeURIComponent(batchId)}`,
            { quiet: true }
          ).catch(() => ({ items: [] }));
          if (seq !== detailSeq) return;
          pikpakTasks = Array.isArray(ppRes?.items) ? ppRes.items : [];
        }

        if (
          target.kind === 'download' &&
          target.status === 'succeeded' &&
          Array.isArray(jobRes?.payload?.artifact_keys) &&
          jobRes.payload.artifact_keys.length === 1
        ) {
          const linkRes = await api<{ data?: { available?: boolean; file_count?: number; link?: { id: string; url: string; file_name: string } | null } }>(
            `/jobs/${encodeURIComponent(target.id)}/download-link`,
            { quiet: true }
          ).catch(() => null);
          if (seq !== detailSeq) return;
          if (linkRes?.data) {
            archiveState = {
              available: Boolean(linkRes.data.available),
              file_count: Number(linkRes.data.file_count || 0),
              link: linkRes.data.link ?? null,
              loading: false,
            };
          }
        }
      }
    } finally {
      if (seq === detailSeq) loading = false;
    }
  }

  $effect(() => {
    const uid = open ? (item?.uid ?? '') : '';
    if (uid) {
      tab = 'summary';
      const current = untrack(() => item);
      if (current) void loadDetails(current);
    } else {
      detailSeq += 1;
    }
  });

  async function createArchiveLink() {
    if (!item || item.source !== 'gateway') return;
    archiveState = {
      available: archiveState?.available ?? true,
      file_count: archiveState?.file_count ?? 0,
      link: archiveState?.link ?? null,
      loading: true,
    };
    try {
      const res = await api<{ data?: { available?: boolean; file_count?: number; link?: { id: string; url: string; file_name: string } | null } }>(
        `/jobs/${encodeURIComponent(item.id)}/download-link`,
        { method: 'POST' }
      );
      archiveState = {
        available: Boolean(res?.data?.available),
        file_count: Number(res?.data?.file_count || 0),
        link: res?.data?.link ?? null,
        loading: false,
      };
    } catch (cause) {
      archiveState = {
        available: archiveState?.available ?? true,
        file_count: archiveState?.file_count ?? 0,
        link: archiveState?.link ?? null,
        loading: false,
        error: cause instanceof Error ? cause.message : 'Gagal membuat link ZIP.',
      };
    }
  }

  function downloadBackupVerifyJson() {
    if (!effectiveJob?.result) return;
    const blob = new Blob([JSON.stringify(effectiveJob.result, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `backup-verify-${String(effectiveJob.id || 'report').slice(0, 8)}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function handlePikpakTask(taskKey: string, action: 'pause' | 'resume' | 'cancel') {
    if (!item?.worker) return;
    busyKey = `pp:${taskKey}:${action}`;
    actionError = '';
    try {
      await controlPikpakTask(item.worker, taskKey, action);
      await loadDetails(item);
      onMutated(`Aksi ${action} diterapkan pada file batch.`);
    } catch (cause) {
      actionError = cause instanceof Error ? cause.message : 'Aksi file gagal.';
    } finally {
      busyKey = '';
    }
  }

  async function handleStorageItemAction(kind: 'reconcile' | 'retry', itemIndex: number) {
    if (!item) return;
    busyKey = `${kind}:${itemIndex}`;
    actionError = '';
    try {
      if (kind === 'reconcile') {
        await reconcileGatewayJob(item.id, itemIndex);
        onMutated('Verifikasi item Storage masuk antrean.');
      } else {
        await retryStorageUploadItem(item.id, itemIndex);
        onMutated('Retry item Storage masuk antrean.');
      }
    } catch (cause) {
      actionError = cause instanceof Error ? cause.message : 'Aksi item gagal.';
    } finally {
      busyKey = '';
    }
  }

  async function copyUrl(url: string) {
    try {
      await navigator.clipboard.writeText(url);
      copiedUrl = url;
      setTimeout(() => {
        if (copiedUrl === url) copiedUrl = '';
      }, 1500);
    } catch {
      actionError = 'Clipboard tidak dapat diakses.';
    }
  }
</script>

{#snippet renderModalPikpakFolder(folder: PikpakTaskFolderNode<PikpakTaskLike>, depth: number)}
  <details class="rounded-lg border border-[var(--line)] bg-[var(--panel)]/40" open={depth < 1}>
    <summary class="flex cursor-pointer items-center justify-between gap-2 px-2.5 py-1.5 text-[11px] font-bold">
      <span class="flex min-w-0 items-center gap-1.5">
        <Folder size={13} class="shrink-0 text-amber-500" />
        <span class="truncate">{folder.name}</span>
      </span>
      <span class="muted shrink-0 font-mono text-[10px]">
        {formatDirectFolderCounts(folder.summary)} · {folder.summary.percent.toFixed(0)}%
      </span>
    </summary>
    <div class="space-y-1.5 border-t border-[var(--line)] p-2">
      {#each folder.subfolders as sub (sub.id)}
        {@render renderModalPikpakFolder(sub, depth + 1)}
      {/each}
      {#each folder.directFiles as task (task.task_key)}
        {@render renderModalPikpakRow(task)}
      {/each}
    </div>
  </details>
{/snippet}

{#snippet renderModalPikpakRow(task: PikpakTaskLike)}
  <div class="flex items-center justify-between gap-2 rounded-lg border border-[var(--line)] p-2 text-[11px]">
    <div class="min-w-0 flex-1">
      <div class="flex items-center gap-1.5">
        <FileText size={12} class="shrink-0 text-sky-500" />
        <span class="truncate font-semibold">{task.file_name}</span>
      </div>
      <div class="muted font-mono text-[10px]">
        {task.status}
        {#if task.total_length > 0} · {formatBytes(task.completed_length)}/{formatBytes(task.total_length)}{/if}
        {#if task.download_speed > 0} · {formatBytes(task.download_speed)}/dtk{/if}
        {#if task.reason_message || task.reason_code} · {task.reason_message || task.reason_code}{/if}
      </div>
      {#if task.captcha_url}
        <a href={task.captcha_url} target="_blank" rel="noopener noreferrer" class="inline-flex items-center gap-1 text-[10px] font-bold text-amber-600 underline dark:text-amber-300">
          <ExternalLink size={11} />Selesaikan Captcha
        </a>
      {/if}
    </div>
    <div class="flex shrink-0 gap-1">
      {#if isPikpakTaskPausable(task)}
        <button type="button" class="icon-button !h-6 !w-6" title="Jeda" disabled={Boolean(busyKey)} onclick={() => void handlePikpakTask(task.task_key, 'pause')}><Pause size={11} /></button>
      {/if}
      {#if isPikpakTaskResumable(task)}
        <button type="button" class="icon-button !h-6 !w-6" title="Lanjutkan / Retry" disabled={Boolean(busyKey)} onclick={() => void handlePikpakTask(task.task_key, 'resume')}><Play size={11} /></button>
      {/if}
      {#if !isPikpakTaskTerminal(task)}
        <button type="button" class="icon-button !h-6 !w-6" title="Batalkan" disabled={Boolean(busyKey)} onclick={() => void handlePikpakTask(task.task_key, 'cancel')}><Square size={11} /></button>
      {/if}
    </div>
  </div>
{/snippet}

{#if open && item}
  {@const current = item}
  <div
    class="fixed inset-0 z-[94] flex items-center justify-center bg-slate-950/65 p-3 sm:p-5 backdrop-blur-xs"
    role="presentation"
    onclick={(ev) => { if (ev.target === ev.currentTarget) onClose(); }}
  >
    <div
      class="flex max-h-[88vh] w-full max-w-4xl flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] shadow-2xl"
      role="dialog"
      aria-modal="true"
      aria-label={`Report Detail ${current.title}`}
      data-testid="activity-detail-modal"
    >
      <header class="flex items-start justify-between gap-3 border-b border-[var(--line)] px-4 py-3">
        <div class="min-w-0 flex-1">
          <div class="flex flex-wrap items-center gap-1.5">
            <span class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-bold uppercase text-sky-600 dark:text-sky-300">
              {current.sourceLabel}
            </span>
            <span class={current.badgeClass}>{current.statusLabel}</span>
            <span class="muted font-mono text-[11px]">{current.worker}</span>
          </div>
          <h2 class="mt-1 truncate text-base font-extrabold" title={current.title}>{current.title}</h2>
          <p class="muted truncate font-mono text-[11px]">{current.subtitle}</p>
        </div>
        <div class="flex shrink-0 items-center gap-1.5">
          {#if current.retryable}
            <button type="button" class="button primary !px-2.5 !py-1 text-xs" onclick={() => onActionRetry(current)}>
              <RotateCcw size={13} />Retry
            </button>
          {/if}
          {#if current.hasLog && !isLite}
            <button type="button" class="button secondary !px-2.5 !py-1 text-xs" onclick={() => onOpenLogModal(current)}>
              <SquareTerminal size={13} />Log
            </button>
          {/if}
          <button type="button" class="icon-button !h-8 !w-8" aria-label="Tutup modal report" onclick={onClose}>
            <X size={15} />
          </button>
        </div>
      </header>

      <!-- Modal Tabs -->
      <div class="flex items-center gap-1 border-b border-[var(--line)] px-4 py-2 text-xs">
        <button
          type="button"
          class={tab === 'summary' ? 'button primary !px-3 !py-1 text-xs' : 'button secondary !px-3 !py-1 text-xs'}
          onclick={() => { tab = 'summary'; }}
        >
          Ringkasan
        </button>
        {#if isPikpakJob}
          <button
            type="button"
            class={tab === 'files' ? 'button primary !px-3 !py-1 text-xs' : 'button secondary !px-3 !py-1 text-xs'}
            onclick={() => { tab = 'files'; }}
          >
            File &amp; Tree ({pikpakTasks.length})
          </button>
        {/if}
        {#if current.source === 'gateway' && !isLite}
          <button
            type="button"
            class={tab === 'milestones' ? 'button primary !px-3 !py-1 text-xs' : 'button secondary !px-3 !py-1 text-xs'}
            onclick={() => { tab = 'milestones'; }}
          >
            Milestone ({events.length})
          </button>
        {/if}
      </div>

      <div class="min-h-0 flex-1 space-y-4 overflow-y-auto p-4 text-xs">
        {#if actionError}
          <p class="rounded-xl bg-rose-50 p-2.5 text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">{actionError}</p>
        {/if}

        {#if loading}
          <p class="muted flex items-center gap-2"><RefreshCw size={14} class="animate-spin" />Memuat detail lengkap…</p>
        {:else if tab === 'summary'}
          {#if current.source === 'gateway' && effectiveJob}
            <p class="text-sm font-semibold">{jobMessage(effectiveJob)}</p>

            {#if summaryFacts.length}
              <dl class="grid gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/40 p-3 sm:grid-cols-2 lg:grid-cols-3">
                {#each summaryFacts as fact}
                  <div class="min-w-0">
                    <dt class="muted text-[10px] uppercase">{fact.label}</dt>
                    <dd class="truncate font-semibold" class:font-mono={fact.mono} title={fact.value}>{fact.value}</dd>
                  </div>
                {/each}
              </dl>
            {/if}

            {#if current.kind === 'storage_transfer'}
              {@const dests = Array.isArray(unwrappedResult.destinations) ? unwrappedResult.destinations : []}
              {@const legs = Array.isArray(unwrappedResult.legs) ? unwrappedResult.legs : []}
              {@const cleanups = Array.isArray(unwrappedResult.source_cleanup) ? unwrappedResult.source_cleanup : []}
              {@const syncPruned = Array.isArray(unwrappedResult.sync_pruned) ? unwrappedResult.sync_pruned : []}
              {#if dests.length || legs.length || cleanups.length || syncPruned.length}
                <section class="space-y-2.5 rounded-xl border border-[var(--line)] p-3" aria-label="Ringkasan Transfer Storage">
                  <div class="flex flex-wrap items-center gap-2">
                    <h3 class="font-bold">Transfer Storage ({String(unwrappedResult.mode || effectiveJob.payload?.mode || 'copy').toUpperCase()})</h3>
                    {#if unwrappedResult.worker_pinned}<span class="badge">Worker pinned</span>{/if}
                  </div>
                  {#if dests.length}
                    <div class="space-y-1">
                      <h4 class="muted text-[10px] font-bold uppercase">Per Tujuan</h4>
                      {#each dests as d, idx (d.destination_id ?? idx)}
                        <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--line)] bg-[var(--surface-soft)]/50 px-2.5 py-1.5 text-[11px]">
                          <span class="font-mono font-semibold">{d.label}</span>
                          <span>{d.succeeded || 0} berhasil · {d.skipped_duplicate || 0} duplikat · {d.failed || 0} gagal{d.ambiguous ? ` · ${d.ambiguous} ambigu` : ''}{d.sync_deleted ? ` · ${d.sync_deleted} ekstra dihapus` : ''}{d.sync_prune_failed ? ` · ${d.sync_prune_failed} gagal hapus` : ''}</span>
                        </div>
                      {/each}
                    </div>
                  {/if}
                  {#if legs.length}
                    <div class="space-y-1">
                      <h4 class="muted text-[10px] font-bold uppercase">Detail per File &amp; Tujuan ({legs.length})</h4>
                      <div class="max-h-48 divide-y divide-[var(--line)] overflow-y-auto rounded-lg border border-[var(--line)] text-[11px]">
                        {#each legs as leg, idx (leg.leg_key ?? idx)}
                          <div class="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5">
                            <span class="min-w-0 flex-1 truncate font-mono">{leg.relative_path || leg.source_name} → {leg.destination_label}</span>
                            <span class={`badge ${leg.status === 'succeeded' || leg.status === 'skipped_duplicate' ? 'succeeded' : leg.status === 'ambiguous' ? 'paused' : 'failed'}`}>
                              {leg.status}{leg.collision && leg.collision !== 'none' ? ` (${leg.collision})` : ''}{leg.fallback_used ? ' · fallback relay' : ''}
                            </span>
                            {#if leg.error}<p class="w-full text-rose-700 dark:text-rose-300">{leg.error}</p>{/if}
                          </div>
                        {/each}
                      </div>
                    </div>
                  {/if}
                  {#if cleanups.length}
                    <div class="space-y-1">
                      <h4 class="muted text-[10px] font-bold uppercase">Pembersihan Sumber (Move)</h4>
                      {#each cleanups as c, idx (c.source_key ?? idx)}
                        <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--line)] px-2.5 py-1.5 text-[11px]">
                          <span class="font-mono">{c.source_name || c.source_key}</span>
                          <span class={`badge ${c.status === 'deleted' ? 'succeeded' : c.status === 'retained' ? 'paused' : 'failed'}`}>{c.status}</span>
                          {#if c.error}<p class="w-full text-rose-700 dark:text-rose-300">{c.error}</p>{/if}
                        </div>
                      {/each}
                    </div>
                  {/if}
                  {#if syncPruned.length}
                    <div class="space-y-1">
                      <h4 class="muted text-[10px] font-bold uppercase">Pembersihan File Ekstra (Sync) ({syncPruned.length})</h4>
                      <div class="max-h-40 divide-y divide-[var(--line)] overflow-y-auto rounded-lg border border-[var(--line)] text-[11px]">
                        {#each syncPruned as sp, idx (`${sp.destination_id ?? ''}:${sp.path ?? ''}:${idx}`)}
                          <div class="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5">
                            <span class="min-w-0 flex-1 truncate font-mono">{sp.path}</span>
                            <span class={`badge ${sp.status === 'deleted' ? 'succeeded' : 'failed'}`}>{sp.status}</span>
                            {#if sp.error}<p class="w-full text-rose-700 dark:text-rose-300">{sp.error}</p>{/if}
                          </div>
                        {/each}
                      </div>
                    </div>
                  {/if}
                </section>
              {/if}
            {/if}

            {#if safelinkUrl}
              <section class="rounded-xl border border-[var(--line)] p-3 space-y-2" aria-label="Hasil Safelink">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <h3 class="font-bold">URL tujuan teratasi</h3>
                  <button type="button" class="button secondary !px-2.5 !py-1 text-xs" onclick={() => void copyUrl(safelinkUrl)}>
                    <Clipboard size={12} />{copiedUrl === safelinkUrl ? 'Tersalin' : 'Salin'}
                  </button>
                </div>
                <a href={safelinkUrl} target="_blank" rel="noopener noreferrer" class="block break-all font-mono text-sky-600 underline dark:text-sky-300">
                  {safelinkUrl}
                </a>
              </section>
            {/if}

            {#if current.kind === 'utility' && effectiveJob.payload?.utility === 'flatten' && effectiveJob.payload?.flatten_action === 'preview' && Array.isArray(unwrappedResult.details)}
              <section class="space-y-2 rounded-xl border border-[var(--line)] p-3" aria-label="Preview Flatten tersimpan">
                <h3 class="font-bold">Preview Flatten tersimpan</h3>
                <p class="muted text-[11px]">
                  {unwrappedResult.summary?.moves || 0} operasi · {unwrappedResult.summary?.replaced || 0} file diganti · {unwrappedResult.summary?.suffixed || 0} file diberi suffix · {unwrappedResult.summary?.deleted || 0} folder kosong dihapus · {unwrappedResult.summary?.skipped || 0} dilewati
                </p>
                {#each unwrappedResult.details as detail, dIdx (detail.folder ?? dIdx)}
                  <article class="rounded-lg border border-[var(--line)] p-2.5">
                    <h4 class="break-all font-mono text-[11px] font-bold">{detail.folder}</h4>
                    {#each detail.flatten_preview?.passes || [] as pass, pIdx (pass.index ?? pIdx)}
                      <p class="muted mt-1.5 text-[10px] font-semibold">Putaran {pass.index}</p>
                      <ul class="mt-1 space-y-0.5 text-[11px]">
                        {#each pass.actions || [] as action, aIdx (`${pass.index ?? pIdx}:${aIdx}`)}
                          <li>{action.type === 'delete_empty' ? `Hapus folder kosong: ${action.folder}` : action.type === 'move' ? `Pindah ${action.source} → ${action.destination}${action.collision_reason === 'different_size' ? ' · ukuran berbeda, file disimpan dengan suffix' : action.collision ? ' · nama bentrok, path diberi suffix' : ''}` : action.type === 'replace' ? `Ganti ${action.destination} dengan ${action.source} (ukuran sama)` : action.type === 'merge' ? `Gabungkan ${action.source} ke ${action.destination}${action.merge_summary ? ` · ${action.merge_summary.added} ditambahkan, ${action.merge_summary.replaced} diganti, ${action.merge_summary.suffixed} diberi suffix` : ''}` : `Lewati ${action.folder} (${action.item_count} item)`}</li>
                        {/each}
                      </ul>
                    {/each}
                  </article>
                {/each}
              </section>
            {/if}

            {#if isSingleJsonDownload}
              <div class="rounded-xl border border-[var(--line)] p-3 space-y-2">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <strong>Unduh Arsip ZIP</strong>
                  {#if !archiveState?.link}
                    <button
                      type="button"
                      class="button primary !px-3 !py-1 text-xs"
                      disabled={archiveState?.loading || archiveState?.available === false}
                      onclick={() => void createArchiveLink()}
                    >
                      <Download size={13} />{archiveState?.loading ? 'Menyiapkan…' : 'Buat Link ZIP'}
                    </button>
                  {/if}
                </div>
                {#if archiveState?.link}
                  {@const archiveLink = archiveState.link}
                  <div class="flex flex-wrap items-center gap-2">
                    <a href={archiveLink.url} target="_blank" rel="noopener noreferrer" class="button primary !px-3 !py-1 text-xs">
                      <Download size={13} />Unduh {archiveLink.file_name}
                    </a>
                    <button type="button" class="button secondary !px-2.5 !py-1 text-xs" onclick={() => void copyUrl(archiveLink.url)}>
                      {copiedUrl === archiveLink.url ? 'Tersalin' : 'Salin Link'}
                    </button>
                  </div>
                {/if}
                {#if archiveState?.error}
                  <p class="text-rose-700 dark:text-rose-300">{archiveState.error}</p>
                {/if}
              </div>
            {/if}

            {#if current.kind === 'backup_verify' && effectiveJob.result}
              <div>
                <button type="button" class="button secondary !px-3 !py-1.5 text-xs" onclick={downloadBackupVerifyJson}>
                  <Download size={13} />Unduh Laporan Verifikasi JSON
                </button>
              </div>
            {/if}

            {#if publicLinks.length}
              <div class="space-y-1.5">
                <h3 class="font-bold">Tautan Unduhan Publik ({publicLinks.length})</h3>
                {#each publicLinks as link}
                  <div class="flex items-center justify-between gap-2 rounded-lg border border-[var(--line)] p-2">
                    <a href={link.publicUrl} target="_blank" rel="noopener noreferrer" class="truncate text-sky-600 underline dark:text-sky-300">
                      {link.name}
                    </a>
                    <button type="button" class="button secondary !px-2 py-0.5 text-[11px]" onclick={() => void copyUrl(link.publicUrl)}>
                      {copiedUrl === link.publicUrl ? 'Tersalin' : 'Salin'}
                    </button>
                  </div>
                {/each}
              </div>
            {/if}

            {#if failedItems.length}
              <div class="space-y-2">
                <h3 class="font-bold text-rose-700 dark:text-rose-300">Daftar Item Bermasalah ({failedItems.length})</h3>
                <div class="space-y-1.5">
                  {#each failedItems as failed}
                    <div class="flex flex-wrap items-start justify-between gap-2 rounded-xl border border-rose-300/60 bg-rose-50/40 p-2.5 dark:border-rose-900/70 dark:bg-rose-950/30">
                      <div class="min-w-0 flex-1">
                        <div class="font-semibold">{failed.name}</div>
                        <div class="muted text-[11px]">{failed.statusLabel}{failed.error ? ` · ${failed.error}` : ''}</div>
                        {#if failed.meta.length}
                          <div class="muted mt-0.5 font-mono text-[10px]">{failed.meta.join(' · ')}</div>
                        {/if}
                      </div>
                      {#if current.kind === 'storage_upload' && typeof failed.originalIndex === 'number'}
                        {@const origIdx = failed.originalIndex}
                        <div class="flex shrink-0 gap-1">
                          {#if failed.status === 'needs_reconciliation'}
                            <button
                              type="button"
                              class="button secondary !px-2.5 !py-1 text-[11px]"
                              disabled={Boolean(busyKey)}
                              onclick={() => void handleStorageItemAction('reconcile', origIdx)}
                            >
                              Verifikasi
                            </button>
                          {:else if !current.isActive && failed.status === 'failed' && failed.raw?.retryable === true}
                            <button
                              type="button"
                              class="button secondary !px-2.5 !py-1 text-[11px]"
                              disabled={Boolean(busyKey)}
                              onclick={() => void handleStorageItemAction('retry', origIdx)}
                            >
                              Retry Item
                            </button>
                          {/if}
                        </div>
                      {/if}
                    </div>
                  {/each}
                </div>
              </div>
            {/if}

            {#if !isLite && errorExcerpt && errorExcerpt.lines.length}
              <div class="rounded-xl border border-rose-300/70 bg-rose-50/50 p-3 dark:border-rose-900 dark:bg-rose-950/40">
                <div class="font-bold">{errorExcerpt.title}</div>
                <pre class="mt-2 max-h-56 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px]">{errorExcerpt.lines.join('\n')}</pre>
              </div>
            {/if}

            {#if !isLite}
              <details class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/30 p-3">
                <summary class="muted cursor-pointer font-bold">Raw JSON (payload &amp; result)</summary>
                <pre class="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words font-mono text-[10px]">{JSON.stringify({ payload: effectiveJob.payload, result: effectiveJob.result, error: effectiveJob.error }, null, 2)}</pre>
              </details>
            {/if}
          {:else if current.source === 'aria2' && current.aria2Task}
            {@const t = current.aria2Task}
            <dl class="grid gap-2 rounded-xl border border-[var(--line)] p-3 sm:grid-cols-2">
              <div><dt class="muted text-[10px]">GID</dt><dd class="font-mono font-semibold">{t.gid}</dd></div>
              <div><dt class="muted text-[10px]">Worker</dt><dd class="font-mono font-semibold">{t.worker}</dd></div>
              <div><dt class="muted text-[10px]">Jenis</dt><dd class="font-semibold uppercase">{t.kind}</dd></div>
              <div><dt class="muted text-[10px]">Rute</dt><dd class="font-semibold">{t.route === 'tor' ? 'Tor' : 'Direct'}</dd></div>
              <div class="sm:col-span-2"><dt class="muted text-[10px]">Path Tujuan</dt><dd class="break-all font-mono">{t.path || '—'}</dd></div>
              <div><dt class="muted text-[10px]">Selesai / Total</dt><dd class="font-mono">{formatBytes(t.completed_bytes)} / {formatBytes(t.total_bytes)}</dd></div>
              <div><dt class="muted text-[10px]">Kecepatan</dt><dd class="font-mono">{t.speed_bytes_per_second > 0 ? `${formatBytes(t.speed_bytes_per_second)}/dtk` : '—'}</dd></div>
            </dl>
            {#if t.error_message || t.reason_code || t.error_code}
              <div class="rounded-xl border border-rose-300/70 bg-rose-50/70 p-3 font-mono text-[11px] text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
                {[t.error_message, t.reason_code, t.error_code ? `code=${t.error_code}` : ''].filter(Boolean).join(' · ')}
              </div>
            {/if}
          {:else if current.source === 'getlink' && current.getlinkJob}
            {@const gl = current.getlinkJob}
            <div class="space-y-3">
              <div class="rounded-xl border border-[var(--line)] p-3">
                <div class="muted text-[10px] font-bold uppercase">URL Sumber</div>
                <p class="mt-1 break-all font-mono">{gl.target_url}</p>
              </div>
              {#if gl.final_url}
                {@const finalUrl = gl.final_url}
                <div class="rounded-xl border border-[var(--line)] p-3 space-y-2">
                  <div class="muted text-[10px] font-bold uppercase">URL Tujuan</div>
                  <a href={finalUrl} target="_blank" rel="noopener noreferrer" class="block break-all font-mono text-sky-600 underline dark:text-sky-300">
                    {finalUrl}
                  </a>
                  <div class="flex flex-wrap gap-2">
                    {#if current.quickDownloadTarget}
                      <button type="button" class="button primary !px-3 !py-1 text-xs" onclick={() => onActionQuickDownload(current)}>
                        <Download size={13} />Download ({current.quickDownloadTarget.serviceLabel})
                      </button>
                    {/if}
                    {#if current.shareDownload?.status === 'failed' && current.shareDownload.job_id}
                      <button type="button" class="button secondary !px-3 !py-1 text-xs" onclick={() => onActionRetryShareDownload(current)}>
                        <RotateCcw size={13} />Retry Unduhan
                      </button>
                    {/if}
                    <button type="button" class="button secondary !px-3 !py-1 text-xs" onclick={() => void copyUrl(finalUrl)}>
                      <Clipboard size={13} />{copiedUrl === finalUrl ? 'Tersalin' : 'Salin URL'}
                    </button>
                  </div>
                </div>
              {/if}
              {#if gl.error_message}
                <p class="rounded-xl bg-rose-50 p-3 text-rose-800 dark:bg-rose-950 dark:text-rose-200">{gl.error_message}</p>
              {/if}
              {#if !isLite && gl.error_log}
                <details class="rounded-xl border border-[var(--line)] bg-[var(--panel)] p-3">
                  <summary class="cursor-pointer font-bold text-[11px]">Cuplikan Log Error Getlink</summary>
                  <pre class="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px]">{gl.error_log}</pre>
                </details>
              {/if}
            </div>
          {:else if current.source === 'web_recorder' && current.webRecorderJob}
            {@const rec = current.webRecorderJob}
            {@const recSubdir = String(rec.output_subdir || '').replace(/^\/+|\/+$/g, '')}
            {@const recBasePath = recSubdir ? `/workspace/${recSubdir}` : '/workspace'}
            {@const recTargetPath = rec.filename ? `${recBasePath}/${rec.filename}` : recBasePath}
            <div class="space-y-3">
              <div class="rounded-xl border border-[var(--line)] p-3">
                <div class="flex items-center justify-between gap-2">
                  <span class="muted text-[10px] font-bold uppercase">URL Video</span>
                  <button type="button" class="button secondary !px-2.5 !py-1 text-xs" onclick={() => void copyUrl(rec.url)}>
                    <Clipboard size={12} />{copiedUrl === rec.url ? 'Tersalin' : 'Salin URL'}
                  </button>
                </div>
                <p class="mt-1 break-all font-mono">{rec.url}</p>
              </div>
              <dl class="grid gap-2 rounded-xl border border-[var(--line)] p-3 sm:grid-cols-2">
                <div class="sm:col-span-2">
                  <dt class="muted text-[10px]">Path Tujuan</dt>
                  <dd class="break-all font-mono">{recTargetPath}</dd>
                </div>
                <div>
                  <dt class="muted text-[10px]">Resolusi</dt>
                  <dd class="font-mono font-semibold">{rec.width > 0 && rec.height > 0 ? `${rec.width}x${rec.height}` : '—'}</dd>
                </div>
                <div>
                  <dt class="muted text-[10px]">Durasi &amp; Progres</dt>
                  <dd class="font-mono font-semibold">
                    {rec.duration > 0
                      ? `${formatRecorderDuration(rec.current_time)} / ${formatRecorderDuration(rec.duration)}`
                      : rec.current_time > 0
                        ? formatRecorderDuration(rec.current_time)
                        : '—'}{Number.isFinite(rec.percent) ? ` (${Math.round(Math.min(100, Math.max(0, rec.percent)))}%)` : ''}
                  </dd>
                </div>
                <div>
                  <dt class="muted text-[10px]">Ukuran</dt>
                  <dd class="font-mono">{rec.size_bytes > 0 ? formatBytes(rec.size_bytes) : '—'}</dd>
                </div>
                <div>
                  <dt class="muted text-[10px]">Rute Jaringan</dt>
                  <dd class="font-semibold">{rec.use_tor ? 'Tor Split-Proxy' : 'Direct'}</dd>
                </div>
              </dl>
              {#if rec.message}
                <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/40 p-3">
                  <div class="muted text-[10px] font-bold uppercase">Status / Pesan</div>
                  <p class="mt-1 break-words">{rec.message}</p>
                </div>
              {/if}
              {#if rec.error}
                <div class="rounded-xl border border-rose-300/70 bg-rose-50/70 p-3 font-mono text-[11px] text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
                  {rec.error}
                </div>
              {/if}
            </div>
          {/if}
        {:else if tab === 'files' && isPikpakJob}
          {#if pikpakBatches.length}
            {#each pikpakBatches as batch (batch.id)}
              <div class="space-y-2">
                <div class="flex items-center justify-between text-[11px]">
                  <span class="font-mono font-bold">{batch.targetDir}</span>
                  <span class="muted">{formatDirectFolderCounts(batch.summary)} · {batch.summary.percent.toFixed(1)}%</span>
                </div>
                <div class="space-y-1.5">
                  {#each batch.subfolders as folder (folder.id)}
                    {@render renderModalPikpakFolder(folder, 0)}
                  {/each}
                  {#each batch.directFiles as task (task.task_key)}
                    {@render renderModalPikpakRow(task)}
                  {/each}
                </div>
              </div>
            {/each}
          {:else}
            <p class="muted">Tidak ada daftar file untuk batch ini.</p>
          {/if}
        {:else if tab === 'milestones' && !isLite}
          {#if events.length}
            <ol class="space-y-1.5">
              {#each events as ev, i (`${ev.sequence ?? i}-${ev.event_type ?? ''}-${i}`)}
                <li class="rounded-lg border border-[var(--line)] p-2 text-[11px]">
                  <div class="flex items-center justify-between gap-2 font-mono text-[10px]">
                    <span class="font-bold">#{ev.sequence} · {ev.event_type} ({ev.status})</span>
                    <span class="muted">{ev.created_at ? formatDate(ev.created_at) : ''}</span>
                  </div>
                  {#if ev.progress?.message || ev.error?.message}
                    <p class="muted mt-0.5">{ev.progress?.message || ev.error?.message}</p>
                  {/if}
                </li>
              {/each}
            </ol>
          {:else}
            <p class="muted">Belum ada event milestone tercatat.</p>
          {/if}
        {/if}
      </div>
    </div>
  </div>
{/if}
