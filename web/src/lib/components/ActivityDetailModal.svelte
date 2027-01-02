<script lang="ts">
  import { untrack } from 'svelte';
  import { api } from '$lib/api';
  import { formatRecorderDuration, type ActivityItem } from '$lib/activity-manager.svelte';
  import {
    controlAria2LinkTask,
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
  import { formatDuration, normalizeJobProgress, phaseLabel } from '$lib/job-progress';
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
    Archive,
    ArchiveRestore,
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
    Trash2,
    X,
  } from '@lucide/svelte';

  type Props = {
    open: boolean;
    item: ActivityItem | null;
    isLite: boolean;
    busy?: boolean;
    onClose: () => void;
    onOpenLogModal: (item: ActivityItem) => void;
    onActionPause: (item: ActivityItem) => void;
    onActionResume: (item: ActivityItem) => void;
    onActionCancel: (item: ActivityItem) => void;
    onActionRetry: (item: ActivityItem) => void;
    onActionArchive: (item: ActivityItem) => void;
    onActionRestore: (item: ActivityItem) => void;
    onActionDelete: (item: ActivityItem) => void;
    onActionQuickDownload: (item: ActivityItem) => void;
    onActionRetryShareDownload: (item: ActivityItem) => void;
    onMutated: (notice?: string) => void;
  };

  let {
    open,
    item,
    isLite,
    busy = false,
    onClose,
    onOpenLogModal,
    onActionPause,
    onActionResume,
    onActionCancel,
    onActionRetry,
    onActionArchive,
    onActionRestore,
    onActionDelete,
    onActionQuickDownload,
    onActionRetryShareDownload,
    onMutated,
  }: Props = $props();

  let tab = $state<'summary' | 'files' | 'milestones'>('summary');
  let fullJob = $state<Record<string, any> | null>(null);
  let events = $state<Record<string, any>[]>([]);
  let pikpakTasks = $state<PikpakTaskLike[]>([]);
  let loading = $state(false);
  let pikpakRefreshing = $state(false);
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
  const pikpakBatchId = $derived(
    String(effectiveJob?.payload?.batch_id || effectiveJob?.progress?.pikpak?.batch_id || '').trim()
  );
  const isPikpakJob = $derived(
    item?.source === 'gateway' &&
      item.kind === 'pikpak_download' &&
      Boolean(item.worker && pikpakBatchId)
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
  const gwProgress = $derived(
    effectiveJob ? normalizeJobProgress(effectiveJob) : null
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
        const resolvedJob = jobRes && jobRes.id ? jobRes : (target.gatewayJob || null);
        fullJob = resolvedJob;
        events = Array.isArray(eventsRes?.items) ? eventsRes.items : [];

        const batchId = String(resolvedJob?.payload?.batch_id || resolvedJob?.progress?.pikpak?.batch_id || '').trim();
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

  async function refreshPikpakTasks() {
    if (!item?.worker || !pikpakBatchId) return;
    const seq = detailSeq;
    pikpakRefreshing = true;
    actionError = '';
    try {
      const ppRes = await api<{ items?: PikpakTaskLike[] }>(
        `/pikpak/workers/${encodeURIComponent(item.worker)}/tasks?batch_id=${encodeURIComponent(pikpakBatchId)}`,
        { quiet: true }
      );
      if (seq !== detailSeq) return;
      pikpakTasks = Array.isArray(ppRes?.items) ? ppRes.items : [];
    } catch (cause) {
      if (seq !== detailSeq) return;
      actionError = cause instanceof Error ? cause.message : 'Gagal memuat ulang daftar file batch.';
    } finally {
      if (seq === detailSeq) pikpakRefreshing = false;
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
      await refreshPikpakTasks();
      onMutated(`Aksi ${action} diterapkan pada file batch.`);
    } catch (cause) {
      actionError = cause instanceof Error ? cause.message : 'Aksi file gagal.';
    } finally {
      busyKey = '';
    }
  }

  async function handleAria2RouteSwitch(nextRoute: 'non' | 'tor') {
    if (!item?.aria2Task) return;
    busyKey = `route:${item.id}`;
    actionError = '';
    try {
      await controlAria2LinkTask(item.worker, item.id, 'route', { route: nextRoute });
      onMutated(`Rute jaringan diubah ke ${nextRoute === 'tor' ? 'Tor' : 'Direct'}.`);
    } catch (cause) {
      actionError = cause instanceof Error ? cause.message : 'Gagal mengganti rute jaringan.';
    } finally {
      busyKey = '';
    }
  }

  async function handleReconcileJob(jobId: string) {
    busyKey = `rec:${jobId}:all`;
    actionError = '';
    try {
      await reconcileGatewayJob(jobId);
      onMutated('Verifikasi tujuan Storage masuk antrean.');
    } catch (cause) {
      actionError = cause instanceof Error ? cause.message : 'Verifikasi Storage gagal.';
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
        <span class="truncate font-semibold" title={task.file_name}>{task.file_name}</span>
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
        <button
          type="button"
          class="icon-button !h-6 !w-6"
          title="Jeda file"
          aria-label={`Jeda ${task.file_name}`}
          disabled={Boolean(busyKey)}
          onclick={() => void handlePikpakTask(task.task_key, 'pause')}
        >
          <Pause size={11} />
        </button>
      {/if}
      {#if isPikpakTaskResumable(task)}
        <button
          type="button"
          class="icon-button !h-6 !w-6"
          title="Lanjutkan / Retry file"
          aria-label={`Lanjutkan ${task.file_name}`}
          disabled={Boolean(busyKey)}
          onclick={() => void handlePikpakTask(task.task_key, 'resume')}
        >
          <Play size={11} />
        </button>
      {/if}
      {#if !isPikpakTaskTerminal(task)}
        <button
          type="button"
          class="icon-button !h-6 !w-6"
          title="Batalkan file"
          aria-label={`Batalkan ${task.file_name}`}
          disabled={Boolean(busyKey)}
          onclick={() => void handlePikpakTask(task.task_key, 'cancel')}
        >
          <Square size={11} />
        </button>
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
            {#each current.extraBadges as badge}
              <span class="rounded border border-[var(--line)] px-1.5 py-0.5 text-[10px] font-semibold">{badge}</span>
            {/each}
            <span class="muted font-mono text-[11px]">{current.worker}</span>
          </div>
          <h2 class="mt-1 truncate text-base font-extrabold" title={current.title}>{current.title}</h2>
          <p class="muted truncate font-mono text-[11px]">{current.subtitle}</p>
        </div>
        <div class="flex shrink-0 items-center gap-1.5">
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

      <!-- Consolidated Action Bar -->
      <div class="flex flex-wrap items-center gap-1.5 border-b border-[var(--line)] bg-[var(--surface-soft)]/40 px-4 py-2 text-xs">
        {#if current.canPause}
          <button type="button" class="button secondary !px-2.5 !py-1 text-[11px]" disabled={busy} onclick={() => onActionPause(current)}>
            <Pause size={12} />Jeda
          </button>
        {/if}
        {#if current.canResume}
          <button type="button" class="button primary !px-2.5 !py-1 text-[11px]" disabled={busy} onclick={() => onActionResume(current)}>
            <Play size={12} />Lanjutkan
          </button>
        {/if}
        {#if current.canCancel}
          <button type="button" class="button danger !px-2.5 !py-1 text-[11px]" disabled={busy} onclick={() => onActionCancel(current)}>
            <Square size={12} />Hentikan
          </button>
        {/if}
        {#if current.retryable}
          <button type="button" class="button primary !px-2.5 !py-1 text-[11px]" disabled={busy} onclick={() => onActionRetry(current)}>
            <RotateCcw size={12} />Retry
          </button>
        {/if}
        {#if current.quickDownloadTarget}
          <button type="button" class="button primary !px-2.5 !py-1 text-[11px]" disabled={busy} onclick={() => onActionQuickDownload(current)}>
            <Download size={12} />Download ({current.quickDownloadTarget.serviceLabel})
          </button>
        {/if}
        {#if current.source === 'getlink' && current.shareDownload?.status === 'failed' && current.shareDownload.job_id}
          <button type="button" class="button secondary !px-2.5 !py-1 text-[11px]" disabled={busy} onclick={() => onActionRetryShareDownload(current)}>
            <RotateCcw size={12} />Retry Unduhan
          </button>
        {/if}
        {#if current.needsReconcile && current.source === 'gateway'}
          <button
            type="button"
            class="button secondary !px-2.5 !py-1 text-[11px]"
            disabled={Boolean(busyKey)}
            onclick={() => void handleReconcileJob(current.id)}
          >
            <RefreshCw size={12} />Verifikasi Storage
          </button>
        {/if}
        {#if current.canArchive}
          <button type="button" class="button secondary !px-2.5 !py-1 text-[11px]" disabled={busy} onclick={() => onActionArchive(current)}>
            <Archive size={12} />Arsipkan
          </button>
        {/if}
        {#if current.canRestore}
          <button type="button" class="button secondary !px-2.5 !py-1 text-[11px]" disabled={busy} onclick={() => onActionRestore(current)}>
            <ArchiveRestore size={12} />Pulihkan
          </button>
        {/if}
        <button
          type="button"
          class="button danger !px-2.5 !py-1 text-[11px] ml-auto"
          disabled={busy}
          onclick={() => onActionDelete(current)}
        >
          <Trash2 size={12} />{current.isActive ? 'Batal & Hapus' : 'Hapus Permanen'}
        </button>
      </div>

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
          <!-- Progress summary card -->
          <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/40 p-3 space-y-1.5">
            <div class="flex items-center justify-between gap-2 text-[11px]">
              <span class="font-bold">{current.progressText}</span>
              <span class="muted font-mono">
                {#if current.speedBps > 0}{formatBytes(current.speedBps)}/dtk{/if}
                {#if current.etaSeconds !== null && current.etaSeconds !== undefined} · ETA {formatDuration(current.etaSeconds)}{/if}
              </span>
            </div>
            {#if current.progressPercent !== undefined || current.isActive}
              <div class="h-1.5 w-full overflow-hidden rounded-full bg-[var(--panel)]/40">
                {#if current.progressPercent !== undefined}
                  <div class="h-full rounded-full bg-sky-500 transition-all" style={`width:${current.progressPercent.toFixed(1)}%`}></div>
                {:else}
                  <div class="h-full w-1/3 animate-pulse rounded-full bg-sky-500/70"></div>
                {/if}
              </div>
            {/if}
            <div class="muted flex flex-wrap justify-between gap-1 font-mono text-[10px]">
              <span>Worker: {current.worker}</span>
              {#if current.updatedAtMs}<span>Diperbarui: {formatDate(new Date(current.updatedAtMs).toISOString())}</span>{/if}
            </div>
          </div>

          {#if current.source === 'gateway' && effectiveJob}
            {#if gwProgress}
              <p class="text-sm font-semibold">
                <span class="muted font-normal">Fase:</span> {phaseLabel(gwProgress.phase)} · {gwProgress.message || jobMessage(effectiveJob)}
              </p>
            {:else}
              <p class="text-sm font-semibold">{jobMessage(effectiveJob)}</p>
            {/if}

            {#if effectiveJob.error}
              <div class="rounded-xl border border-rose-300/70 bg-rose-50/70 p-3 text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
                <div class="font-bold">Error</div>
                <p class="mt-0.5 break-words font-mono text-[11px]">
                  {typeof effectiveJob.error === 'object'
                    ? [effectiveJob.error.code, effectiveJob.error.message].filter(Boolean).join(': ')
                    : String(effectiveJob.error)}
                </p>
              </div>
            {/if}

            {#if summaryFacts.length}
              <dl class="grid gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/40 p-3 sm:grid-cols-2 lg:grid-cols-3">
                {#each summaryFacts as fact}
                  <div class="min-w-0">
                    <dt class="muted text-[10px] uppercase">{fact.label}</dt>
                    <dd class={`truncate font-semibold ${fact.mono ? 'font-mono' : ''}`} title={fact.value}>{fact.value}</dd>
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
              <details class="rounded-xl border border-rose-300/70 bg-rose-50/50 p-3 dark:border-rose-900 dark:bg-rose-950/40">
                <summary class="cursor-pointer font-bold">{errorExcerpt.title}</summary>
                <pre class="mt-2 max-h-56 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px]">{errorExcerpt.lines.join('\n')}</pre>
              </details>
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
              <div><dt class="muted text-[10px]">Retry Otomatis</dt><dd class="font-semibold">{t.retryable ? 'Tersedia' : 'Tidak tersedia'}</dd></div>
            </dl>
            {#if t.route_change_allowed}
              <div class="flex items-center justify-between gap-2 rounded-xl border border-[var(--line)] p-3 text-xs">
                <span>Ganti rute jaringan saat dijeda:</span>
                <button
                  type="button"
                  class="button secondary !px-3 !py-1 text-xs"
                  disabled={Boolean(busyKey)}
                  onclick={() => void handleAria2RouteSwitch(t.route === 'tor' ? 'non' : 'tor')}
                >
                  Pindah ke {t.route === 'tor' ? 'Direct' : 'Tor'}
                </button>
              </div>
            {/if}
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
                  {#if current.shareDownload}
                    <div class="muted text-[11px]">
                      Status unduhan: <strong class="text-[var(--ink)]">{current.shareDownload.label || current.shareDownload.status}</strong>
                      {#if current.shareDownload.file_names?.length}
                        · {current.shareDownload.file_names.slice(0, 2).join(', ')}
                      {/if}
                    </div>
                  {/if}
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
              {#if !isLite && gl.last_log_line && current.isActive}
                <div class="rounded-xl border border-[var(--line)] bg-[var(--panel)] p-3 font-mono text-[11px]">
                  {gl.last_log_line}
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
          <div class="flex items-center justify-between gap-2">
            <h3 class="font-bold">Pohon File Batch ({pikpakTasks.length})</h3>
            <button
              type="button"
              class="button secondary !px-2.5 !py-1 text-[11px]"
              disabled={pikpakRefreshing}
              onclick={() => void refreshPikpakTasks()}
            >
              <RefreshCw size={12} class={pikpakRefreshing ? 'animate-spin' : ''} />Muat ulang
            </button>
          </div>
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
