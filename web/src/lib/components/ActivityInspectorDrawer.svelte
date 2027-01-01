<script lang="ts">
  import { api } from '$lib/api';
  import { formatRecorderDuration, type ActivityItem } from '$lib/activity-manager.svelte';
  import {
    controlAria2LinkTask,
    controlPikpakTask,
    reconcileGatewayJob,
    retryStorageUploadItem,
  } from '$lib/job-actions';
  import {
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
    Maximize2,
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
    item: ActivityItem | null;
    isLite: boolean;
    busy?: boolean;
    onClose: () => void;
    onOpenDetailModal: (item: ActivityItem) => void;
    onOpenLogModal: (item: ActivityItem) => void;
    onActionPause: (item: ActivityItem) => void;
    onActionResume: (item: ActivityItem) => void;
    onActionCancel: (item: ActivityItem) => void;
    onActionRetry: (item: ActivityItem) => void;
    onActionRemove: (item: ActivityItem) => void;
    onActionArchive: (item: ActivityItem) => void;
    onActionRestore: (item: ActivityItem) => void;
    onActionPurge: (item: ActivityItem) => void;
    onActionQuickDownload: (item: ActivityItem) => void;
    onActionRetryShareDownload: (item: ActivityItem) => void;
    onMutated: (notice?: string) => void;
  };

  let {
    item,
    isLite,
    busy = false,
    onClose,
    onOpenDetailModal,
    onOpenLogModal,
    onActionPause,
    onActionResume,
    onActionCancel,
    onActionRetry,
    onActionRemove,
    onActionArchive,
    onActionRestore,
    onActionPurge,
    onActionQuickDownload,
    onActionRetryShareDownload,
    onMutated,
  }: Props = $props();

  let pikpakTasks = $state<PikpakTaskLike[]>([]);
  let pikpakLoading = $state(false);
  let pikpakError = $state('');
  let localError = $state('');
  let localBusyKey = $state('');
  let copiedText = $state('');
  let loadedBatchKey = '';

  const isPikpakJob = $derived(
    item?.source === 'gateway' &&
      item.kind === 'pikpak_download' &&
      Boolean(item.worker && (item.gatewayJob?.payload?.batch_id || item.gatewayJob?.progress?.pikpak?.batch_id))
  );
  const pikpakBatchId = $derived(
    String(item?.gatewayJob?.payload?.batch_id || item?.gatewayJob?.progress?.pikpak?.batch_id || '').trim()
  );
  const pikpakBatches = $derived(buildPikpakTaskBatches(pikpakTasks));

  const gwSummaryFacts = $derived(
    item?.gatewayJob ? extractJobSummaryFacts(item.gatewayJob, { isLite }) : []
  );
  const gwFailedItems = $derived(
    item?.gatewayJob ? extractFailedItems(item.gatewayJob) : []
  );
  const gwPublicLinks = $derived(
    item?.gatewayJob ? extractPublicLinks(item.gatewayJob) : []
  );
  const gwProgress = $derived(
    item?.gatewayJob ? normalizeJobProgress(item.gatewayJob) : null
  );

  async function loadPikpakTree(worker: string, batchId: string) {
    pikpakLoading = true;
    pikpakError = '';
    try {
      const res = await api<{ items?: PikpakTaskLike[] }>(
        `/pikpak/workers/${encodeURIComponent(worker)}/tasks?batch_id=${encodeURIComponent(batchId)}`,
        { quiet: true }
      );
      pikpakTasks = Array.isArray(res?.items) ? res.items : [];
    } catch (cause) {
      pikpakError = cause instanceof Error ? cause.message : 'Gagal memuat daftar file batch.';
      pikpakTasks = [];
    } finally {
      pikpakLoading = false;
    }
  }

  $effect(() => {
    const key = isPikpakJob && item ? `${item.worker}:${pikpakBatchId}` : '';
    if (!key) {
      loadedBatchKey = '';
      pikpakTasks = [];
      pikpakError = '';
      return;
    }
    if (key !== loadedBatchKey && item) {
      loadedBatchKey = key;
      void loadPikpakTree(item.worker, pikpakBatchId);
    }
  });

  async function handlePikpakTaskControl(taskKey: string, action: 'pause' | 'resume' | 'cancel') {
    if (!item || !item.worker) return;
    localBusyKey = `pp:${taskKey}:${action}`;
    localError = '';
    try {
      await controlPikpakTask(item.worker, taskKey, action);
      await loadPikpakTree(item.worker, pikpakBatchId);
      onMutated(`Aksi ${action} diterapkan pada file batch.`);
    } catch (cause) {
      localError = cause instanceof Error ? cause.message : 'Aksi file gagal.';
    } finally {
      localBusyKey = '';
    }
  }

  async function handleAria2RouteSwitch(nextRoute: 'non' | 'tor') {
    if (!item?.aria2Task) return;
    localBusyKey = `route:${item.id}`;
    localError = '';
    try {
      await controlAria2LinkTask(item.worker, item.id, 'route', { route: nextRoute });
      onMutated(`Rute jaringan diubah ke ${nextRoute === 'tor' ? 'Tor' : 'Direct'}.`);
    } catch (cause) {
      localError = cause instanceof Error ? cause.message : 'Gagal mengganti rute jaringan.';
    } finally {
      localBusyKey = '';
    }
  }

  async function handleReconcile(jobId: string, itemIndex?: number) {
    localBusyKey = `rec:${jobId}:${itemIndex ?? 'all'}`;
    localError = '';
    try {
      await reconcileGatewayJob(jobId, itemIndex);
      onMutated('Verifikasi tujuan Storage masuk antrean.');
    } catch (cause) {
      localError = cause instanceof Error ? cause.message : 'Verifikasi Storage gagal.';
    } finally {
      localBusyKey = '';
    }
  }

  async function handleRetryStorageItem(jobId: string, itemIndex: number) {
    localBusyKey = `ritem:${jobId}:${itemIndex}`;
    localError = '';
    try {
      await retryStorageUploadItem(jobId, itemIndex);
      onMutated('Retry file Storage masuk antrean.');
    } catch (cause) {
      localError = cause instanceof Error ? cause.message : 'Retry file Storage gagal.';
    } finally {
      localBusyKey = '';
    }
  }

  async function copyValue(value: string) {
    if (!value) return;
    try {
      await navigator.clipboard.writeText(value);
      copiedText = value;
      setTimeout(() => {
        if (copiedText === value) copiedText = '';
      }, 1600);
    } catch {
      localError = 'Clipboard tidak dapat diakses.';
    }
  }
</script>

{#snippet renderPikpakFolder(folder: PikpakTaskFolderNode<PikpakTaskLike>, depth: number)}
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
        {@render renderPikpakFolder(sub, depth + 1)}
      {/each}
      {#each folder.directFiles as task (task.task_key)}
        {@render renderPikpakFileRow(task)}
      {/each}
    </div>
  </details>
{/snippet}

{#snippet renderPikpakFileRow(task: PikpakTaskLike)}
  <div class="rounded-lg border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2 text-[11px]">
    <div class="flex items-start justify-between gap-2">
      <div class="min-w-0 flex-1">
        <div class="flex items-center gap-1.5">
          <FileText size={12} class="shrink-0 text-sky-500" />
          <span class="truncate font-semibold" title={task.file_name}>{task.file_name}</span>
        </div>
        <div class="muted mt-0.5 flex flex-wrap items-center gap-2 font-mono text-[10px]">
          <span>{task.status}</span>
          {#if task.total_length > 0}
            <span>{formatBytes(task.completed_length)} / {formatBytes(task.total_length)}</span>
          {:else if task.expected_size > 0}
            <span>{formatBytes(task.expected_size)}</span>
          {/if}
          {#if task.download_speed > 0}
            <span>{formatBytes(task.download_speed)}/dtk</span>
          {/if}
        </div>
        {#if task.reason_message || task.reason_code}
          <p class="mt-0.5 text-[10px] text-rose-700 dark:text-rose-300">
            {task.reason_message || task.reason_code}
          </p>
        {/if}
        {#if task.captcha_url}
          <a
            href={task.captcha_url}
            target="_blank"
            rel="noopener noreferrer"
            class="mt-1 inline-flex items-center gap-1 text-[10px] font-bold text-amber-600 underline dark:text-amber-300"
          >
            <ExternalLink size={11} />Selesaikan Captcha
          </a>
        {/if}
      </div>
      <div class="flex shrink-0 items-center gap-1">
        {#if isPikpakTaskPausable(task)}
          <button
            type="button"
            class="icon-button !h-6 !w-6"
            title="Jeda file"
            aria-label={`Jeda ${task.file_name}`}
            disabled={Boolean(localBusyKey)}
            onclick={() => void handlePikpakTaskControl(task.task_key, 'pause')}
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
            disabled={Boolean(localBusyKey)}
            onclick={() => void handlePikpakTaskControl(task.task_key, 'resume')}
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
            disabled={Boolean(localBusyKey)}
            onclick={() => void handlePikpakTaskControl(task.task_key, 'cancel')}
          >
            <Square size={11} />
          </button>
        {/if}
      </div>
    </div>
  </div>
{/snippet}

{#if item}
  {@const current = item}
  <aside
    class="flex h-full w-full flex-col border-l border-[var(--line)] bg-[var(--panel-strong)] lg:w-[460px] xl:w-[500px] lg:shrink-0"
    aria-label="Quick Inspector Aktivitas"
    data-testid="activity-inspector-drawer"
  >
    <header class="flex items-start justify-between gap-2 border-b border-[var(--line)] px-3.5 py-2.5">
      <div class="min-w-0 flex-1">
        <div class="flex flex-wrap items-center gap-1.5">
          <span class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-bold uppercase text-sky-600 dark:text-sky-300">
            {current.sourceLabel}
          </span>
          <span class={current.badgeClass}>{current.statusLabel}</span>
          {#each current.extraBadges as badge}
            <span class="rounded border border-[var(--line)] px-1.5 py-0.5 text-[10px] font-semibold">{badge}</span>
          {/each}
        </div>
        <h2 class="mt-1 truncate text-sm font-extrabold" title={current.title}>{current.title}</h2>
        <p class="muted truncate font-mono text-[11px]">{current.subtitle}</p>
      </div>
      <div class="flex shrink-0 items-center gap-1">
        <button
          type="button"
          class="icon-button !h-7 !w-7"
          title="Perluas ke Modal Report Penuh"
          aria-label="Perluas ke modal report"
          onclick={() => onOpenDetailModal(current)}
        >
          <Maximize2 size={13} />
        </button>
        {#if current.hasLog && !isLite}
          <button
            type="button"
            class="icon-button !h-7 !w-7"
            title="Buka Live Log"
            aria-label="Buka modal log"
            onclick={() => onOpenLogModal(current)}
          >
            <SquareTerminal size={13} />
          </button>
        {/if}
        <button
          type="button"
          class="icon-button !h-7 !w-7"
          title="Tutup Inspector"
          aria-label="Tutup Quick Inspector"
          onclick={onClose}
        >
          <X size={14} />
        </button>
      </div>
    </header>

    <!-- Action Bar -->
    <div class="flex flex-wrap items-center gap-1.5 border-b border-[var(--line)] bg-[var(--surface-soft)]/40 px-3.5 py-2 text-xs">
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
          disabled={Boolean(localBusyKey)}
          onclick={() => void handleReconcile(current.id)}
        >
          <RefreshCw size={12} />Verifikasi Storage
        </button>
      {/if}
      <button type="button" class="button secondary !px-2.5 !py-1 text-[11px]" onclick={() => onOpenDetailModal(current)}>
        <FileText size={12} />Report Penuh
      </button>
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
      {#if current.canRemove}
        <button type="button" class="button secondary !px-2.5 !py-1 text-[11px]" disabled={busy} onclick={() => onActionRemove(current)}>
          <Trash2 size={12} />Hapus Daftar
        </button>
      {/if}
      {#if current.canPurge}
        <button type="button" class="button danger !px-2.5 !py-1 text-[11px]" disabled={busy} onclick={() => onActionPurge(current)}>
          <Trash2 size={12} />Purge
        </button>
      {/if}
    </div>

    <div class="min-h-0 flex-1 space-y-3 overflow-y-auto p-3.5 text-xs">
      {#if localError}
        <p class="rounded-lg bg-rose-50 p-2 text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">{localError}</p>
      {/if}

      <!-- Progress summary -->
      <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/40 p-2.5 space-y-1.5">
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

      <!-- Source-specific sections -->
      {#if current.source === 'gateway' && current.gatewayJob}
        {#if gwProgress}
          <p class="muted text-[11px]">
            Fase: <strong class="text-[var(--ink)]">{phaseLabel(gwProgress.phase)}</strong> · {gwProgress.message || jobMessage(current.gatewayJob)}
          </p>
        {/if}

        {#if current.gatewayJob.error}
          <div class="rounded-xl border border-rose-300/70 bg-rose-50/70 p-2.5 text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
            <div class="font-bold">Error</div>
            <p class="mt-0.5 break-words font-mono text-[11px]">
              {typeof current.gatewayJob.error === 'object'
                ? [current.gatewayJob.error.code, current.gatewayJob.error.message].filter(Boolean).join(': ')
                : String(current.gatewayJob.error)}
            </p>
          </div>
        {/if}

        {#if gwSummaryFacts.length}
          <dl class="grid grid-cols-2 gap-1.5 rounded-xl border border-[var(--line)] p-2.5 text-[11px]">
            {#each gwSummaryFacts.slice(0, 8) as fact}
              <div class="min-w-0">
                <dt class="muted text-[10px]">{fact.label}</dt>
                <dd class="truncate font-semibold" class:font-mono={fact.mono} title={fact.value}>{fact.value}</dd>
              </div>
            {/each}
          </dl>
        {/if}

        {#if isPikpakJob}
          <div class="space-y-2">
            <div class="flex items-center justify-between">
              <h3 class="font-bold">Pohon File Batch ({pikpakTasks.length})</h3>
              <button
                type="button"
                class="button secondary !px-2 !py-0.5 text-[10px]"
                disabled={pikpakLoading}
                onclick={() => void loadPikpakTree(current.worker, pikpakBatchId)}
              >
                <RefreshCw size={11} class={pikpakLoading ? 'animate-spin' : ''} />Muat ulang
              </button>
            </div>
            {#if pikpakError}
              <p class="text-[11px] text-rose-700 dark:text-rose-300">{pikpakError}</p>
            {:else if pikpakLoading && !pikpakTasks.length}
              <p class="muted text-[11px]">Memuat daftar file batch…</p>
            {:else if pikpakBatches.length}
              {#each pikpakBatches as batch (batch.id)}
                <div class="space-y-1.5">
                  <div class="muted font-mono text-[10px]">{batch.targetDir}</div>
                  {#each batch.subfolders as folder (folder.id)}
                    {@render renderPikpakFolder(folder, 0)}
                  {/each}
                  {#each batch.directFiles as task (task.task_key)}
                    {@render renderPikpakFileRow(task)}
                  {/each}
                </div>
              {/each}
            {:else}
              <p class="muted text-[11px]">Belum ada task file aktif untuk batch ini.</p>
            {/if}
          </div>
        {/if}

        {#if gwFailedItems.length}
          <div class="space-y-1.5">
            <h3 class="font-bold text-rose-700 dark:text-rose-300">Item Bermasalah ({gwFailedItems.length})</h3>
            {#each gwFailedItems.slice(0, 8) as failed}
              <div class="rounded-lg border border-rose-300/60 bg-rose-50/40 p-2 text-[11px] dark:border-rose-900/70 dark:bg-rose-950/30">
                <div class="flex items-start justify-between gap-2">
                  <div class="min-w-0 flex-1">
                    <div class="truncate font-semibold" title={failed.name}>{failed.name}</div>
                    <div class="muted text-[10px]">{failed.statusLabel}{failed.error ? ` · ${failed.error}` : ''}</div>
                  </div>
                  {#if current.kind === 'storage_upload' && typeof failed.originalIndex === 'number'}
                    {@const origIdx = failed.originalIndex}
                    <div class="flex shrink-0 gap-1">
                      {#if failed.status === 'needs_reconciliation'}
                        <button
                          type="button"
                          class="button secondary !px-2 !py-0.5 text-[10px]"
                          disabled={Boolean(localBusyKey)}
                          onclick={() => void handleReconcile(current.id, origIdx)}
                        >
                          Verifikasi
                        </button>
                      {:else if !current.isActive && failed.status === 'failed' && failed.raw?.retryable === true}
                        <button
                          type="button"
                          class="button secondary !px-2 !py-0.5 text-[10px]"
                          disabled={Boolean(localBusyKey)}
                          onclick={() => void handleRetryStorageItem(current.id, origIdx)}
                        >
                          Retry
                        </button>
                      {/if}
                    </div>
                  {/if}
                </div>
              </div>
            {/each}
          </div>
        {/if}

        {#if gwPublicLinks.length}
          <div class="space-y-1.5">
            <h3 class="font-bold">Tautan Unduhan Publik ({gwPublicLinks.length})</h3>
            {#each gwPublicLinks.slice(0, 5) as link}
              <div class="flex items-center justify-between gap-2 rounded-lg border border-[var(--line)] p-2 text-[11px]">
                <a href={link.publicUrl} target="_blank" rel="noopener noreferrer" class="truncate text-sky-600 underline dark:text-sky-300">
                  {link.name}
                </a>
                <button type="button" class="button secondary !px-2 !py-0.5 text-[10px]" onclick={() => void copyValue(link.publicUrl)}>
                  {copiedText === link.publicUrl ? 'Tersalin' : 'Salin'}
                </button>
              </div>
            {/each}
          </div>
        {/if}
      {:else if current.source === 'aria2' && current.aria2Task}
        {@const task = current.aria2Task}
        <dl class="grid grid-cols-2 gap-2 rounded-xl border border-[var(--line)] p-2.5 text-[11px]">
          <div><dt class="muted text-[10px]">GID</dt><dd class="font-mono font-semibold">{task.gid}</dd></div>
          <div><dt class="muted text-[10px]">Jenis</dt><dd class="font-semibold uppercase">{task.kind}</dd></div>
          <div class="col-span-2"><dt class="muted text-[10px]">Path Tujuan</dt><dd class="break-all font-mono text-[10px]">{task.path || '—'}</dd></div>
          <div><dt class="muted text-[10px]">Rute Jaringan</dt><dd class="font-semibold">{task.route === 'tor' ? 'Tor' : 'Direct'}</dd></div>
          <div><dt class="muted text-[10px]">Retry Otomatis</dt><dd class="font-semibold">{task.retryable ? 'Tersedia' : 'Tidak tersedia'}</dd></div>
        </dl>

        {#if task.route_change_allowed}
          <div class="flex items-center justify-between gap-2 rounded-xl border border-[var(--line)] p-2.5 text-[11px]">
            <span>Ganti rute saat dijeda:</span>
            <button
              type="button"
              class="button secondary !px-2.5 !py-1 text-[11px]"
              disabled={Boolean(localBusyKey)}
              onclick={() => void handleAria2RouteSwitch(task.route === 'tor' ? 'non' : 'tor')}
            >
              Pindah ke {task.route === 'tor' ? 'Direct' : 'Tor'}
            </button>
          </div>
        {/if}

        {#if task.error_message || task.reason_code || task.error_code}
          <div class="rounded-xl border border-rose-300/70 bg-rose-50/70 p-2.5 text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
            <div class="font-bold">Detail Error Aria2</div>
            <p class="mt-0.5 break-words font-mono text-[11px]">
              {[task.error_message, task.reason_code, task.error_code ? `code=${task.error_code}` : ''].filter(Boolean).join(' · ')}
            </p>
          </div>
        {/if}
      {:else if current.source === 'getlink' && current.getlinkJob}
        {@const gl = current.getlinkJob}
        <div class="space-y-2">
          <div class="rounded-xl border border-[var(--line)] p-2.5 text-[11px]">
            <div class="muted text-[10px] font-bold uppercase">URL Sumber</div>
            <p class="mt-0.5 break-all font-mono">{gl.target_url}</p>
          </div>

          {#if gl.final_url}
            {@const finalUrl = gl.final_url}
            <div class="rounded-xl border border-[var(--line)] p-2.5 text-[11px] space-y-2">
              <div class="flex items-center justify-between gap-2">
                <span class="muted text-[10px] font-bold uppercase">URL Tujuan</span>
                <button type="button" class="button secondary !px-2 !py-0.5 text-[10px]" onclick={() => void copyValue(finalUrl)}>
                  <Clipboard size={11} />{copiedText === finalUrl ? 'Tersalin' : 'Salin URL'}
                </button>
              </div>
              <a
                href={finalUrl}
                target="_blank"
                rel="noopener noreferrer"
                class="block break-all font-mono text-sky-600 underline dark:text-sky-300"
              >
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
            </div>
          {/if}

          {#if gl.last_log_line && current.isActive}
            <div class="rounded-xl border border-[var(--line)] bg-[var(--panel)] p-2.5 font-mono text-[11px]">
              {gl.last_log_line}
            </div>
          {/if}

          {#if gl.error_message}
            <div class="rounded-xl border border-rose-300/70 bg-rose-50/70 p-2.5 text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
              {gl.error_message}
            </div>
          {/if}

          {#if !isLite && gl.error_log}
            <details class="rounded-xl border border-[var(--line)] bg-[var(--panel)] p-2.5">
              <summary class="cursor-pointer font-bold text-[11px]">Cuplikan Log Error Getlink</summary>
              <pre class="mt-2 max-h-48 overflow-auto whitespace-pre-wrap break-words font-mono text-[10px]">{gl.error_log}</pre>
            </details>
          {/if}
        </div>
      {:else if current.source === 'web_recorder' && current.webRecorderJob}
        {@const rec = current.webRecorderJob}
        {@const recSubdir = String(rec.output_subdir || '').replace(/^\/+|\/+$/g, '')}
        {@const recBasePath = recSubdir ? `/workspace/${recSubdir}` : '/workspace'}
        {@const recTargetPath = rec.filename ? `${recBasePath}/${rec.filename}` : recBasePath}
        <div class="space-y-2">
          <div class="rounded-xl border border-[var(--line)] p-2.5 text-[11px]">
            <div class="flex items-center justify-between gap-2">
              <span class="muted text-[10px] font-bold uppercase">URL Video</span>
              <button type="button" class="button secondary !px-2 !py-0.5 text-[10px]" onclick={() => void copyValue(rec.url)}>
                <Clipboard size={11} />{copiedText === rec.url ? 'Tersalin' : 'Salin URL'}
              </button>
            </div>
            <p class="mt-0.5 break-all font-mono">{rec.url}</p>
          </div>

          <dl class="grid grid-cols-2 gap-2 rounded-xl border border-[var(--line)] p-2.5 text-[11px]">
            <div class="col-span-2">
              <dt class="muted text-[10px]">Path Tujuan</dt>
              <dd class="break-all font-mono text-[10px]">{recTargetPath}</dd>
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
              <dd class="font-mono font-semibold">{rec.size_bytes > 0 ? formatBytes(rec.size_bytes) : '—'}</dd>
            </div>
            <div>
              <dt class="muted text-[10px]">Rute Jaringan</dt>
              <dd class="font-semibold">{rec.use_tor ? 'Tor Split-Proxy' : 'Direct'}</dd>
            </div>
          </dl>

          {#if rec.message}
            <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/40 p-2.5 text-[11px]">
              <div class="muted text-[10px] font-bold uppercase">Status / Pesan</div>
              <p class="mt-0.5 break-words">{rec.message}</p>
            </div>
          {/if}

          {#if rec.error}
            <div class="rounded-xl border border-rose-300/70 bg-rose-50/70 p-2.5 text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
              <div class="font-bold">Detail Error Rekam Web</div>
              <p class="mt-0.5 break-words font-mono text-[11px]">{rec.error}</p>
            </div>
          {/if}
        </div>
      {/if}
    </div>
  </aside>
{/if}
