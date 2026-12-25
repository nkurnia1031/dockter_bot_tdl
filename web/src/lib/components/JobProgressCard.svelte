<script lang="ts">
  import { formatBytes, formatDate } from '$lib/presentation';
  import { formatDuration, isMediaUtilityJob, normalizeJobProgress, phaseLabel, utilityCpuMode, utilityCpuModeBadgeClass, utilityCpuModeLabel } from '$lib/job-progress';
  import { ChevronDown, Clock3, FileText, Gauge, Pause, Play, SquareTerminal, Timer, XCircle } from '@lucide/svelte';
  import MediaProgressSummary from './MediaProgressSummary.svelte';

  let { job, liteMode = false, onReport, onLog, onTerminate, onPauseToggle, actionPending = false }: {
    job: Record<string, any>;
    liteMode?: boolean;
    onReport: () => void;
    onLog: () => void;
    onTerminate: () => void;
    onPauseToggle?: () => void;
    actionPending?: boolean;
  } = $props();

  let expanded = $state(false);
  const progress = $derived(normalizeJobProgress(job));
  const mediaSummary = $derived(isMediaUtilityJob(job) && progress.media?.scanComplete ? progress.media : null);
  const overallPercent = $derived(progress.overall.percent);
  const itemPercent = $derived(progress.item.percent);
  const activePercent = $derived(overallPercent ?? itemPercent);
  const uploadTelemetryMissing = $derived(
    job.kind === 'storage_upload' && progress.activeItems.some((active) => active.indeterminate)
  );
  const downloadFileItems = $derived(
    job.kind === 'download' ? progress.activeItems : []
  );
  const transferLegItems = $derived(
    job.kind === 'storage_transfer' ? progress.activeItems : []
  );
  const transferInFlightCount = $derived(
    transferLegItems.filter((item) =>
      ['transferring', 'uploading', 'staging'].includes(String(item.status || ''))
    ).length
  );

  function transferLegStatusLabel(item: Record<string, any>): string {
    const status = String(item.status || 'transferring');
    if (status === 'uploading') return 'Mengunggah';
    if (status === 'staging') return 'Staging';
    if (status === 'done') return 'Selesai';
    if (status === 'skipped') return 'Dilewati';
    if (status === 'ambiguous') return 'Ambigu';
    if (status === 'failed') return 'Gagal';
    return 'Mentransfer';
  }

  function transferLegBadgeClass(status: unknown): string {
    const normalized = String(status || 'transferring');
    if (normalized === 'failed') return 'border-rose-500/30 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    if (normalized === 'ambiguous') return 'border-amber-500/30 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    if (normalized === 'done') return 'border-emerald-500/30 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    if (normalized === 'skipped') return 'border-slate-400/30 bg-slate-500/15 text-slate-600 dark:text-slate-300';
    return 'border-sky-500/30 bg-sky-500/15 text-sky-700 dark:text-sky-200';
  }
  const downloadStalledCount = $derived(
    downloadFileItems.filter((item) => item.status === 'stalled').length
  );
  const downloadRetryingCount = $derived(
    downloadFileItems.filter((item) => item.status === 'retrying').length
  );
  const downloadSkippedCount = $derived(
    downloadFileItems.filter((item) => item.status === 'skipped').length
  );
  const downloadDoneCount = $derived(
    downloadFileItems.filter((item) => item.status === 'done').length
  );

  function downloadItemStatusLabel(item: Record<string, any>): string {
    const status = String(item.status || 'downloading');
    if (status === 'stalled') {
      return item.stalled_seconds ? `Stuck ${formatDuration(item.stalled_seconds)}` : 'Stuck';
    }
    if (status === 'retrying') return 'Retry 1x';
    if (status === 'skipped') return 'Di-skip';
    if (status === 'done') return 'Selesai';
    return 'Downloading';
  }

  function downloadItemBadgeClass(status: unknown): string {
    const key = String(status || 'downloading');
    if (key === 'stalled') return 'bg-rose-500/15 text-rose-400 border-rose-500/30';
    if (key === 'retrying') return 'bg-amber-500/15 text-amber-300 border-amber-500/30';
    if (key === 'skipped') return 'bg-slate-500/20 text-slate-300 border-slate-500/30';
    if (key === 'done') return 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30';
    return 'bg-sky-500/15 text-sky-300 border-sky-500/30';
  }
  const showIndeterminate = $derived(
    progress.indeterminate && (activePercent === undefined || uploadTelemetryMissing)
  );
  const speed = $derived(progress.transfer.speed_bps ? `${formatBytes(progress.transfer.speed_bps)}/dtk` : progress.transfer.speed_text || 'Menghitung...');
  const pikpakMeta = $derived(job.kind === 'pikpak_download' ? (job.progress?.pikpak || {}) : null);
  const pikpakAccountLabel = $derived(
    job.kind === 'pikpak_download'
      ? String(pikpakMeta?.account_label || job.payload?.account_label || job.payload?.account_id || '')
      : ''
  );
  const pikpakDetailHref = $derived(
    job.kind === 'pikpak_download' && job.worker && (pikpakMeta?.batch_id || job.payload?.batch_id) && !pikpakMeta?.preparing
      ? `/pikpak/?worker=${encodeURIComponent(String(job.worker))}&batch=${encodeURIComponent(String(pikpakMeta?.batch_id || job.payload?.batch_id))}`
      : ''
  );
  const transferHeadline = $derived.by(() => {
    if (job.kind !== 'storage_transfer') return '';
    const srcLabel = String(job.payload?.source?.label || '').trim();
    const destLabels = Array.isArray(job.payload?.destinations)
      ? job.payload.destinations.map((d: any) => String(d?.label || '').trim()).filter(Boolean)
      : [];
    if (srcLabel && destLabels.length) return `${srcLabel} → ${destLabels.join(', ')}`;
    return 'Transfer Storage';
  });
  const headline = $derived(
    job.kind === 'tts'
      ? job.payload?.title || progress.message
      : job.kind === 'pikpak_download'
        ? `Unduhan PikPak · ${pikpakMeta?.target_dir || job.payload?.directory || '/workspace/aria2'}`
        : job.kind === 'storage_transfer' && transferLegItems.length > 0
          ? transferHeadline
          : progress.batch.name || progress.item.name || progress.message
  );
  const elapsed = $derived(formatDuration(progress.elapsedSeconds ?? ((Date.now() - new Date(job.created_at).getTime()) / 1000)));
  const timing = $derived(job.progress?.timing || {});
  const observability = $derived(job.progress?.observability || {});
  const queueWaitSeconds = $derived(
    job.status === 'queued' && timing.queued_at
      ? Math.max(0, (Date.now() - Date.parse(timing.queued_at)) / 1000)
      : timing.queue_wait_seconds
  );
  const phaseElapsedSeconds = $derived(
    observability.phase_started_at && ['dispatched', 'running'].includes(job.status)
      ? Math.max(0, (Date.now() - Date.parse(observability.phase_started_at)) / 1000)
      : observability.phase_elapsed_seconds
  );
  const eventLatency = $derived(observability.event_latency?.average_ms);
  const stageId = $derived(job.payload?.quick_retry?.stage_job_id || (job.payload?.quick_mode ? job.id : null));
  const cpuMode = $derived(utilityCpuMode(job));
  const storageDownloadResult = $derived(job.result?.value || job.result || {});
  const storageDownloadItems = $derived(
    job.kind === 'storage_download' && Array.isArray(storageDownloadResult.items)
      ? storageDownloadResult.items
      : []
  );
  const cancelRequest = $derived(job.progress?.cancel_request || null);
  const expectedMediaBytes = $derived.by(() => {
    if (!['export', 'download'].includes(String(job?.kind || ''))) return null;
    const raw =
      job?.result?.expected_media_bytes ??
      job?.payload?.expected_media_bytes ??
      job?.progress?.expected_media_bytes;
    const num = Number(raw);
    return Number.isFinite(num) && num > 0 ? num : null;
  });
  const liteWorkerRefresh = $derived(job.progress?.lite_worker_refresh || null);
  const liteOverallSummary = $derived(liteWorkerRefresh ? formatLiteOverallSummary(liteWorkerRefresh) : null);
  const liteProgressUpdatedAt = $derived(liteWorkerRefresh?.worker_updated_at || liteWorkerRefresh?.progress_updated_at);
  const liteStatus = $derived(({ queued: 'Menunggu', dispatched: 'Berjalan', running: 'Berjalan', paused: 'Dijeda' } as Record<string, string>)[job.status] || job.status);
  const liteTitle = $derived(job.kind === 'tts'
    ? job.payload?.title || 'TTS'
    : job.kind === 'pikpak_download'
      ? `Unduhan PikPak${pikpakAccountLabel ? ` (${pikpakAccountLabel})` : ''}`
      : job.kind === 'utility'
      ? job.payload?.utility || 'Utility'
      : job.kind === 'storage_upload'
        ? `Upload ${job.payload?.provider || 'Storage'}`
        : job.kind.replaceAll('_', ' '));

  function liteUnitLabel(value: unknown): string {
    const labels: Record<string, string> = {
      archives: 'arsip', bytes: 'byte', files: 'file', folders: 'folder',
      items: 'item', json: 'JSON', messages: 'pesan',
    };
    const unit = String(value || '');
    return labels[unit] || unit;
  }

  function formatLiteOverallSummary(summary: Record<string, any>): string | null {
    const completed = typeof summary.completed === 'number' ? String(summary.completed) : null;
    const total = typeof summary.total === 'number' ? String(summary.total) : null;
    const unit = summary.unit ? ` ${liteUnitLabel(summary.unit)}` : '';
    if (completed !== null && total !== null) return `${completed}/${total}${unit} diproses`;
    if (completed !== null) return `${completed}${unit} diproses`;
    if (typeof summary.processed === 'number') return `${summary.processed} hasil diproses`;
    return null;
  }
</script>

<article class="idm-row">
  {#if liteMode}
    <div class="flex flex-wrap items-center justify-between gap-3 p-3.5 sm:p-4">
      <div class="flex min-w-0 items-center gap-2.5">
        <span class={`badge ${job.status === 'paused' ? 'paused' : 'running'} shrink-0`}>{liteStatus}</span>
        <div class="min-w-0">
          <b class="block truncate text-sm font-extrabold text-[var(--ink)]">{liteTitle}</b>
          <div class="flex flex-wrap items-center gap-1.5">
            {#if cpuMode}<span class={utilityCpuModeBadgeClass(cpuMode)} title="Mode CPU">{utilityCpuModeLabel(cpuMode)}</span>{/if}
            {#if expectedMediaBytes}<span class="rounded bg-sky-100 px-1.5 py-0.5 text-xs font-bold text-sky-800 dark:bg-sky-950 dark:text-sky-200" title="Estimasi ukuran media">Est. {formatBytes(expectedMediaBytes)}</span>{/if}
            <span class="muted text-xs">{job.profile || '—'} · {job.worker || '—'}</span>
          </div>
        </div>
      </div>
      <div class="flex items-center gap-2">
        {#if onPauseToggle}
          <button class="button secondary !py-1.5 !px-3 text-xs" onclick={onPauseToggle} disabled={actionPending || !['queued','dispatched','running','paused'].includes(job.status)} aria-label={job.status === 'paused' ? 'Lanjutkan job' : 'Jeda job'}>
            {#if job.status === 'paused'}<Play size={14}/><span>Resume</span>{:else}<Pause size={14}/><span>Pause</span>{/if}
          </button>
        {/if}
        <button class="button secondary !py-1.5 !px-3 text-xs" onclick={onReport}><FileText size={14}/><span>Report</span></button>
        <button class="button danger !py-1.5 !px-3 text-xs" onclick={onTerminate} aria-label="Hentikan job"><XCircle size={14}/><span>Stop</span></button>
      </div>
    </div>
    {#if liteWorkerRefresh}
      <div class="mt-3 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] px-3 py-2.5" aria-label="Ringkasan progres worker">
        <div class="flex flex-wrap items-center gap-2">
          <span class={`badge ${liteWorkerRefresh.stale ? 'failed' : liteWorkerRefresh.state === 'fresh' ? 'succeeded' : 'paused'}`}>
            {liteWorkerRefresh.stale ? 'Data worker stale' : liteWorkerRefresh.state === 'fresh' ? 'Snapshot worker' : 'Menunggu worker'}
          </span>
          {#if liteWorkerRefresh.stage}<span class="muted text-xs">Tahap: {phaseLabel(String(liteWorkerRefresh.stage))}</span>{/if}
          {#if liteWorkerRefresh.status}<span class="muted text-xs">Status: {liteWorkerRefresh.status}</span>{/if}
          {#if liteProgressUpdatedAt}<span class="muted text-xs">Progres terakhir: {formatDate(liteProgressUpdatedAt)}</span>{/if}
        </div>
        {#if liteWorkerRefresh.active_file}<p class="mt-2 truncate text-sm font-semibold" title={liteWorkerRefresh.active_file}>File: {liteWorkerRefresh.active_file}</p>{/if}
        <div class="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-xs font-semibold text-[var(--muted)]">
          {#if liteOverallSummary}<span>{liteOverallSummary}</span>{/if}
          {#if typeof liteWorkerRefresh.succeeded === 'number'}<span>{liteWorkerRefresh.succeeded} berhasil</span>{/if}
          {#if typeof liteWorkerRefresh.failed === 'number'}<span>{liteWorkerRefresh.failed} gagal</span>{/if}
          {#if typeof liteWorkerRefresh.skipped === 'number'}<span>{liteWorkerRefresh.skipped} dilewati</span>{/if}
          {#if typeof liteWorkerRefresh.ambiguous === 'number' && liteWorkerRefresh.ambiguous > 0}<span>{liteWorkerRefresh.ambiguous} ambigu</span>{/if}
          {#if typeof liteWorkerRefresh.cancelled === 'number' && liteWorkerRefresh.cancelled > 0}<span>{liteWorkerRefresh.cancelled} dibatalkan</span>{/if}
          {#if typeof liteWorkerRefresh.retryable === 'number' && liteWorkerRefresh.retryable > 0}<span>{liteWorkerRefresh.retryable} bisa diulang</span>{/if}
          {#if typeof liteWorkerRefresh.percent === 'number'}<span>{Math.round(liteWorkerRefresh.percent)}%</span>{/if}
        </div>
      </div>
    {/if}
  {:else}
  <div class="p-3.5 sm:p-4">
    <div class="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
      <!-- Main Info & Progress Bar (IDM Style) -->
      <div class="min-w-0 flex-1">
        <div class="flex flex-wrap items-center gap-2">
          {#if job.id}
            <span class="font-mono text-xs font-semibold text-slate-500" title="Job ID: {job.id}">#{job.id.slice(0, 8)}</span>
          {/if}
          <span class={`badge ${job.status === 'paused' ? 'paused' : 'running'} shrink-0`}>{job.status === 'paused' ? 'Dijeda' : phaseLabel(progress.phase)}</span>
          {#if cpuMode}<span class={`${utilityCpuModeBadgeClass(cpuMode)} shrink-0`} title="Mode CPU">{utilityCpuModeLabel(cpuMode)}</span>{/if}
          {#if cancelRequest?.status === 'accepted' && ['dispatched','running','paused'].includes(job.status)}
            <span class="rounded bg-amber-100 px-2 py-1 text-xs font-semibold text-amber-900 dark:bg-amber-950 dark:text-amber-200" role="status">
              Permintaan berhenti diterima; menunggu konfirmasi worker
            </span>
          {/if}
          {#if stageId}
            <span class="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600 dark:bg-slate-800 dark:text-slate-300" title="Staging folder: {stageId}">📁 {stageId.slice(0, 8)}</span>
          {/if}
          <b class="truncate text-sm font-extrabold text-[var(--ink)]">{headline}</b>
          {#if progress.batch.index}
            <span class="rounded bg-[var(--brand-soft)] px-1.5 py-0.5 text-xs font-bold text-[var(--brand)]">JSON {progress.batch.index}/{progress.batch.total || '?'}</span>
          {/if}
          {#if progress.item.index}
            <span class="rounded bg-sky-100 px-1.5 py-0.5 text-xs font-bold text-sky-800 dark:bg-sky-950 dark:text-sky-200">{job.kind === 'utility' && job.payload?.utility === 'extract' ? 'Arsip' : 'File'} {progress.item.index}/{progress.item.total || '?'}</span>
          {/if}
          {#if job.kind === 'chat_send' && progress.item.profile}
            <span class="rounded bg-violet-100 px-1.5 py-0.5 text-xs font-bold text-violet-800 dark:bg-violet-950 dark:text-violet-200">Profil {progress.item.profile}</span>
          {/if}
          {#if job.kind === 'utility' && job.payload?.utility === 'extract' && progress.item.pass_name}
            <span class="rounded bg-amber-100 px-1.5 py-0.5 text-xs font-bold text-amber-800 dark:bg-amber-950 dark:text-amber-200">
              {progress.item.pass_name === 'retry' ? 'Retry pool' : 'Password awal'}
            </span>
          {/if}
          {#if job.kind === 'storage_upload' && progress.activeItems.length > 1}
            <span class="rounded bg-violet-100 px-1.5 py-0.5 text-xs font-bold text-violet-800 dark:bg-violet-950 dark:text-violet-200">{progress.activeItems.length} file aktif</span>
          {/if}
          {#if job.kind === 'storage_transfer' && transferInFlightCount > 0}
            <span class="rounded bg-violet-100 px-1.5 py-0.5 text-xs font-bold text-violet-800 dark:bg-violet-950 dark:text-violet-200">{transferInFlightCount} aktif</span>
          {/if}
          {#if pikpakAccountLabel}
            <span class="rounded bg-violet-100 px-1.5 py-0.5 text-xs font-bold text-violet-800 dark:bg-violet-950 dark:text-violet-200" title="Akun PikPak">{pikpakAccountLabel}</span>
          {/if}
          {#if expectedMediaBytes}
            <span class="rounded bg-sky-100 px-1.5 py-0.5 text-xs font-bold text-sky-800 dark:bg-sky-950 dark:text-sky-200" title="Estimasi ukuran media">Est. {formatBytes(expectedMediaBytes)}</span>
          {/if}
          {#if job.profile}
            <span class="badge shrink-0" title="Profil">{job.profile}</span>
          {/if}
          <span class="muted hidden text-xs sm:inline">{job.worker || '-'}</span>
        </div>

        <!-- Progress Bar, Percentage, Speed, ETA, Counters -->
        <div class="mt-2.5 flex flex-col gap-2 sm:flex-row sm:items-center">
          <div class="flex min-w-0 flex-1 items-center gap-2.5">
            <div class={`progress-track flex-1 !h-2.5 ${showIndeterminate ? 'indeterminate' : ''}`}>
              <div class="progress-fill" style={`width:${activePercent ?? 0}%`}></div>
            </div>
            <span class="w-12 shrink-0 text-right font-mono text-xs font-bold text-[var(--ink)]">
              {showIndeterminate ? '...' : activePercent !== undefined ? `${activePercent.toFixed(1)}%` : '...'}
            </span>
          </div>

          <div class="flex flex-wrap items-center gap-3 text-xs font-semibold">
            <span class="flex items-center gap-1 text-[var(--muted)]" title="Kecepatan transfer">
              <Gauge size={13} class="text-[var(--brand)]"/>
              <b>{speed}</b>
            </span>
            <span class="flex items-center gap-1 text-[var(--muted)]" title="Estimasi waktu tersisa">
              <Timer size={13} class="text-[var(--brand)]"/>
              <b>{progress.transfer.eta_seconds !== undefined ? formatDuration(progress.transfer.eta_seconds) : 'Menghitung...'}</b>
            </span>
            <div class="flex items-center gap-1 font-mono text-[11px]">
              <span class="rounded bg-emerald-100 px-1.5 py-0.5 text-emerald-800 dark:bg-emerald-950/70 dark:text-emerald-300" title="Berhasil">
                ✓ <b>{progress.counters.succeeded}</b>
              </span>
              <span class="rounded bg-rose-100 px-1.5 py-0.5 text-rose-800 dark:bg-rose-950/70 dark:text-rose-300" title="Gagal">
                ✕ <b>{progress.counters.failed}</b>
              </span>
              {#if job.kind === 'chat_send' && progress.counters.ambiguous}
                <span class="rounded bg-amber-100 px-1.5 py-0.5 text-amber-800 dark:bg-amber-950/70 dark:text-amber-300" title="Belum terkonfirmasi">
                  ? <b>{progress.counters.ambiguous}</b>
                </span>
              {/if}
            </div>
          </div>
        </div>
        {#if mediaSummary}
          <MediaProgressSummary media={mediaSummary}/>
        {/if}
        {#if pikpakMeta}
          <div class="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-[11px] font-semibold text-[var(--muted)]">
            {#if pikpakMeta.preparing}
              <span>Menyiapkan daftar file PikPak di balik layar…</span>
            {:else}
              <span>{pikpakMeta.total_files ?? 0} file · {pikpakMeta.total_folders ?? 0} folder</span>
              <span>{formatBytes(pikpakMeta.completed_bytes || 0)} / {formatBytes(pikpakMeta.total_bytes || 0)}</span>
            {/if}
          </div>
        {/if}
        {#if progress.overall.files_total !== undefined || progress.overall.bytes_total !== undefined}
          <div class="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-[11px] font-semibold text-[var(--muted)]">
            {#if progress.overall.files_total !== undefined}
              <span>Batch {progress.overall.files_current ?? progress.overall.current ?? 0}/{progress.overall.files_total} file</span>
            {/if}
            {#if progress.overall.bytes_total !== undefined}
              <span>{formatBytes(progress.overall.bytes_current || 0)} / {formatBytes(progress.overall.bytes_total)} batch</span>
            {/if}
          </div>
        {/if}
        {#if progress.item.name && progress.transfer.bytes_current !== undefined && !(job.kind === 'storage_transfer' && transferLegItems.length > 0)}
          <div class="mt-1 flex flex-wrap justify-between gap-2 text-[11px] font-mono text-[var(--muted)]">
            <span class="min-w-0 truncate">{progress.item.name}</span>
            <span>{formatBytes(progress.transfer.bytes_current)}{progress.transfer.bytes_total !== undefined ? ` / ${formatBytes(progress.transfer.bytes_total)}` : ''}</span>
          </div>
        {/if}
        {#if job.kind === 'chat_send' && progress.item.path}
          <div class="mt-1 text-[11px] font-mono text-[var(--muted)]">
            <span class="block break-all">{progress.item.path}</span>
          </div>
        {/if}
        {#if job.kind === 'download' && downloadFileItems.length}
          <div class="mt-2.5 grid gap-2 sm:grid-cols-2" aria-label="Status download aktif per file">
            {#each downloadFileItems.slice(0, 4) as fileItem (`${fileItem.message_id ?? fileItem.name ?? ''}`)}
              <div class={`min-w-0 rounded-lg border p-2 ${fileItem.status === 'stalled' ? 'border-rose-500/40 bg-rose-500/5' : 'border-[var(--line)] bg-[var(--panel-strong)]'}`}>
                <div class="flex items-center justify-between gap-2">
                  <b class="min-w-0 truncate text-[11px] font-semibold text-[var(--ink)]" title={fileItem.name || `ID ${fileItem.message_id || ''}`}>
                    {fileItem.name || `ID ${fileItem.message_id || '?'}`}
                  </b>
                  <span class={`shrink-0 rounded-full border px-1.5 py-0.5 text-[10px] font-bold ${downloadItemBadgeClass(fileItem.status)}`}>
                    {downloadItemStatusLabel(fileItem)}
                  </span>
                </div>
                <div class="progress-track mt-1.5 !h-1.5">
                  <div class="progress-fill" style={`width:${fileItem.percent ?? 0}%`}></div>
                </div>
                <div class="mt-1 flex justify-between gap-2 font-mono text-[10px] text-[var(--muted)]">
                  <span>
                    {formatBytes(fileItem.bytes_current || 0)}
                    {#if fileItem.speed_bps && fileItem.status === 'downloading'}
                      · {formatBytes(fileItem.speed_bps)}/dtk
                    {:else if fileItem.status === 'stalled'}
                      · 0 B/dtk
                    {/if}
                  </span>
                  <span>{fileItem.percent !== undefined ? `${Number(fileItem.percent).toFixed(1)}%` : '0.0%'}</span>
                </div>
              </div>
            {/each}
          </div>
        {/if}
        {#if job.kind === 'storage_upload' && progress.activeItems.length}
          <div class="mt-3 grid gap-2 sm:grid-cols-2" aria-label="Upload Storage aktif per profil">
            {#each progress.activeItems as active (String(active.profile || job.profile) + ':' + String(active.name || '') + ':' + String(active.attempt || 0))}
              <div class="min-w-0 rounded-lg border border-[var(--line)] bg-[var(--panel-strong)] p-2.5">
                <div class="flex items-start justify-between gap-2">
                  <div class="min-w-0">
                    <small class="block text-[11px] font-semibold text-[var(--muted)]">Profil {active.profile || job.profile}</small>
                    <b class="block truncate text-xs font-semibold text-[var(--ink)]" title={active.name || 'File Storage'}>{active.name || 'File Storage'}</b>
                  </div>
                  <span class="shrink-0 text-[10px] font-semibold text-[var(--muted)]">{phaseLabel(String(active.phase || progress.phase))}</span>
                </div>
                <div class={`progress-track mt-2 !h-1.5 ${active.indeterminate ? 'indeterminate' : ''}`}>
                  <div class="progress-fill" style={`width:${active.percent ?? 0}%`}></div>
                </div>
                <div class="mt-1.5 flex justify-between gap-2 font-mono text-[10px] text-[var(--muted)]">
                  {#if active.indeterminate}
                    <span class="font-sans">Progres byte TDL belum tersedia; upload masih berjalan.</span>
                    <span>...</span>
                  {:else}
                    <span>{active.size_bytes ? `${formatBytes(active.bytes_current || 0)} / ${formatBytes(active.size_bytes)}` : 'Ukuran belum diketahui'}</span>
                    <span>{active.percent !== undefined ? `${active.percent.toFixed(0)}%` : '...'}</span>
                  {/if}
                </div>
              </div>
            {/each}
          </div>
        {/if}
        {#if job.kind === 'storage_transfer' && transferLegItems.length}
          <div class="mt-2.5 grid gap-2 sm:grid-cols-2" aria-label="Status transfer aktif per tujuan">
            {#each transferLegItems.slice(0, 4) as leg (`${leg.destination_id ?? leg.destination_label ?? ''}:${leg.leg_key ?? leg.name ?? ''}`)}
              <div class={`min-w-0 rounded-lg border p-2 ${leg.status === 'failed' ? 'border-rose-500/40 bg-rose-500/5' : 'border-[var(--line)] bg-[var(--panel-strong)]'}`}>
                <div class="flex items-start justify-between gap-2">
                  <div class="min-w-0">
                    <small class="block truncate text-[10px] font-semibold text-[var(--muted)]" title={leg.destination_label || ''}>
                      {leg.destination_label || 'Tujuan'}{#if leg.profile} · Profil {leg.profile}{/if}
                    </small>
                    <b class="block truncate text-[11px] font-semibold text-[var(--ink)]" title={leg.name || ''}>
                      {leg.name || 'File'}
                    </b>
                  </div>
                  <span class={`shrink-0 rounded-full border px-1.5 py-0.5 text-[10px] font-bold ${transferLegBadgeClass(leg.status)}`}>
                    {transferLegStatusLabel(leg)}
                  </span>
                </div>
                <div class={`progress-track mt-1.5 !h-1.5 ${leg.indeterminate ? 'indeterminate' : ''}`}>
                  <div class="progress-fill" style={`width:${leg.indeterminate ? 45 : (leg.percent ?? (leg.status === 'done' || leg.status === 'skipped' ? 100 : 0))}%`}></div>
                </div>
                <div class="mt-1 flex justify-between gap-2 font-mono text-[10px] text-[var(--muted)]">
                  {#if leg.indeterminate}
                    <span class="font-sans truncate">Progres byte TDL belum tersedia; unggahan berjalan.</span>
                    <span>...</span>
                  {:else}
                    <span class="truncate">
                      {formatBytes(leg.bytes_current || 0)}{#if leg.bytes_total} / {formatBytes(leg.bytes_total)}{/if}
                      {#if leg.speed_bps && (leg.status === 'transferring' || leg.status === 'uploading')}
                        · {formatBytes(leg.speed_bps)}/dtk
                      {/if}
                    </span>
                    <span>{leg.percent !== undefined ? `${Number(leg.percent).toFixed(1)}%` : (leg.status === 'done' ? '100.0%' : '...')}</span>
                  {/if}
                </div>
                {#if leg.error}
                  <p class="mt-1 break-words text-[10px] font-medium text-rose-700 dark:text-rose-300">{leg.error}</p>
                {/if}
              </div>
            {/each}
          </div>
        {/if}
        {#if progress.recentErrors.length}
          <div class="mt-2.5 rounded-lg border border-rose-500/35 bg-rose-500/5 p-2 text-[11px]" aria-label="Error berjalan">
            <div class="font-bold text-rose-700 dark:text-rose-300">
              Error terbaru ({progress.recentErrors.length})
            </div>
            <ul class="mt-1 space-y-1">
              {#each progress.recentErrors.slice(-5).reverse() as err, i (`${err.leg_key ?? err.name ?? i}:${i}`)}
                <li class="break-words text-rose-800 dark:text-rose-200">
                  <b>{err.name || 'Item'}</b>{#if err.destination_label} <span class="opacity-75">→ {err.destination_label}</span>{/if}: {err.error}
                </li>
              {/each}
            </ul>
          </div>
        {/if}
        <div class="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-[11px] font-semibold text-[var(--muted)]">
          {#if queueWaitSeconds !== undefined}<span>Antre {formatDuration(queueWaitSeconds)}</span>{/if}
          {#if phaseElapsedSeconds !== undefined && job.status !== 'queued'}<span>Fase ini {formatDuration(phaseElapsedSeconds)}</span>{/if}
          {#if eventLatency !== undefined}<span>Latensi event {Math.round(eventLatency)} ms</span>{/if}
        </div>
      </div>

      <!-- Compact Action Buttons -->
      <div class="flex shrink-0 items-center justify-between gap-2 border-t border-[var(--line)] pt-2 lg:border-t-0 lg:pt-0">
        <div class="flex items-center gap-1 text-xs text-[var(--muted)] lg:hidden">
          <Clock3 size={13}/>{elapsed}
        </div>
        <div class="flex items-center gap-2">
          {#if onPauseToggle}
            <button class={`button ${job.status === 'paused' ? '' : 'secondary'} !py-1.5 !px-3 text-xs`} onclick={onPauseToggle} disabled={actionPending || !['queued','dispatched','running','paused'].includes(job.status)} aria-label={job.status === 'paused' ? 'Lanjutkan job' : 'Jeda job'}>
              {#if job.status === 'paused'}<Play size={14}/><span>{actionPending ? 'Melanjutkan...' : 'Resume'}</span>{:else}<Pause size={14}/><span>{actionPending ? 'Menjeda...' : 'Pause'}</span>{/if}
            </button>
          {/if}
          {#if pikpakDetailHref}
            <a href={pikpakDetailHref} class="button secondary !py-1.5 !px-3 text-xs">
              <span>Detail di PikPak</span>
            </a>
          {/if}
          <button class="button secondary !py-1.5 !px-3 text-xs" onclick={() => expanded = !expanded} aria-label="Toggle detail progress">
            <ChevronDown size={14} class={`transition-transform duration-200 ${expanded ? 'rotate-180' : ''}`}/>
            <span>{expanded ? 'Tutup' : 'Detail'}</span>
          </button>
          <button class="button secondary !py-1.5 !px-3 text-xs" onclick={onLog} aria-label="Buka log">
            <SquareTerminal size={14}/>
            <span>Log</span>
          </button>
          <button class="button danger !py-1.5 !px-3 text-xs" onclick={onTerminate} aria-label="Hentikan job">
            <XCircle size={14}/>
            <span>Stop</span>
          </button>
        </div>
      </div>
    </div>
  </div>

  <!-- Expandable Detail Drawer (Collapse) -->
  {#if expanded}
    <div class="border-t border-[var(--line)] bg-[var(--surface-soft)] p-4 sm:p-5">
      <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <b class="text-xs font-extrabold uppercase tracking-wider text-[var(--muted)]">Detail Progress Job</b>
          {#if job.id}
            <span class="font-mono text-xs text-slate-500">#{job.id}</span>
          {/if}
          <span class="badge running">{job.kind === 'tts' ? 'TTS' : job.kind.replaceAll('_',' ')}</span>
          {#if stageId}
            <span class="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">📁 Folder: {stageId}</span>
          {/if}
        </div>
        <div class="flex items-center gap-1 text-xs text-[var(--muted)]">
          <Clock3 size={13}/> Berjalan {elapsed}
        </div>
      </div>

      <!-- Overall Progress -->
      <div>
        <div class="mb-2 flex justify-between gap-3 text-xs">
          <b>Progress keseluruhan</b>
          <span class="muted font-mono">{progress.overall.current ?? 0}{progress.overall.total ? ` / ${progress.overall.total} ${progress.overall.unit || ''}` : ''}{overallPercent !== undefined ? ` (${overallPercent.toFixed(1)}%)` : ''}</span>
        </div>
        <div class={`progress-track ${progress.indeterminate && overallPercent === undefined ? 'indeterminate' : ''}`}>
          <div class="progress-fill" style={`width:${overallPercent ?? 0}%`}></div>
        </div>
      </div>

      {#if job.kind === 'storage_upload' && progress.activeItems.length}
        <section class="mt-4" aria-label="Detail upload Storage aktif per profil">
          <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
            <b class="text-sm font-extrabold">File yang sedang diupload</b>
            <span class="muted text-xs">{progress.activeItems.length} lane aktif</span>
          </div>
          <div class="grid gap-2 sm:grid-cols-2">
            {#each progress.activeItems as active (String(active.profile || job.profile) + ':' + String(active.name || '') + ':' + String(active.attempt || 0))}
              <div class="min-w-0 rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-3.5">
                <div class="flex items-start justify-between gap-3">
                  <div class="min-w-0">
                    <small class="muted block">Profil {active.profile || job.profile}</small>
                    <b class="mt-1 block truncate text-sm" title={active.name || 'File Storage'}>{active.name || 'File Storage'}</b>
                  </div>
                  <span class="muted shrink-0 text-xs">{phaseLabel(String(active.phase || progress.phase))}</span>
                </div>
                <div class="progress-track mt-3 !h-2">
                  <div class="progress-fill" style={`width:${active.percent ?? 0}%`}></div>
                </div>
                <div class="muted mt-2 flex flex-wrap justify-between gap-2 text-xs font-mono">
                  <span>{active.size_bytes ? `${formatBytes(active.bytes_current || 0)} / ${formatBytes(active.size_bytes)}` : 'Ukuran belum diketahui'}</span>
                  <span>{active.percent !== undefined ? `${active.percent.toFixed(0)}%` : 'Sedang diproses'}</span>
                </div>
              </div>
            {/each}
          </div>
        </section>
      {/if}

      {#if job.kind === 'download' && downloadFileItems.length}
        <section class="mt-4" aria-label="Detail status download per file">
          <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
            <b class="text-sm font-extrabold">Status per file</b>
            <span class="muted text-xs">
              {downloadFileItems.length} file terpantau
              {#if downloadStalledCount} · <span class="font-semibold text-rose-400">{downloadStalledCount} stuck</span>{/if}
              {#if downloadRetryingCount} · <span class="font-semibold text-amber-300">{downloadRetryingCount} retry</span>{/if}
              {#if downloadSkippedCount} · {downloadSkippedCount} di-skip{/if}
              {#if downloadDoneCount} · <span class="text-emerald-400">{downloadDoneCount} selesai</span>{/if}
            </span>
          </div>
          <div class="grid max-h-72 gap-2 overflow-y-auto pr-1 sm:grid-cols-2">
            {#each downloadFileItems as fileItem (`detail:${fileItem.message_id ?? fileItem.name ?? ''}`)}
              <div class={`min-w-0 rounded-xl border p-3 ${fileItem.status === 'stalled' ? 'border-rose-500/40 bg-rose-500/5' : 'border-[var(--line)] bg-[var(--panel-strong)]'}`}>
                <div class="flex items-start justify-between gap-2">
                  <div class="min-w-0">
                    <b class="block truncate text-xs font-semibold text-[var(--ink)]" title={fileItem.name || `ID ${fileItem.message_id || ''}`}>
                      {fileItem.name || `ID ${fileItem.message_id || '?'}`}
                    </b>
                    <small class="muted font-mono text-[10px]">
                      {#if fileItem.message_id}#{fileItem.message_id}{/if}
                      {#if fileItem.index}{fileItem.message_id ? ' · ' : ''}File {fileItem.index}/{fileItem.total || '?'}{/if}
                    </small>
                  </div>
                  <span class={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-bold ${downloadItemBadgeClass(fileItem.status)}`}>
                    {downloadItemStatusLabel(fileItem)}
                  </span>
                </div>
                <div class="progress-track mt-2 !h-1.5">
                  <div class="progress-fill" style={`width:${fileItem.percent ?? 0}%`}></div>
                </div>
                <div class="muted mt-1.5 flex flex-wrap justify-between gap-2 font-mono text-[11px]">
                  <span>
                    {formatBytes(fileItem.bytes_current || 0)}
                    {#if fileItem.speed_bps && fileItem.status === 'downloading'}
                      · {formatBytes(fileItem.speed_bps)}/dtk
                    {:else if fileItem.status === 'stalled'}
                      · 0 B/dtk
                    {/if}
                  </span>
                  <span>{fileItem.percent !== undefined ? `${Number(fileItem.percent).toFixed(1)}%` : '0.0%'}</span>
                </div>
              </div>
            {/each}
          </div>
        </section>
      {/if}

      <!-- Active File / Item Progress -->
      {#if job.kind !== 'storage_upload' && !(job.kind === 'download' && downloadFileItems.length) && progress.item.name}
        <div class="mt-4 rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-3.5">
          <div class="flex justify-between gap-3 text-sm">
            <b class="min-w-0 truncate font-semibold">{progress.item.name}</b>
            <span class="muted shrink-0 text-xs">{progress.item.index ? `${job.kind === 'utility' && job.payload?.utility === 'extract' ? 'Arsip' : 'File'} ${progress.item.index}/${progress.item.total || '?'}` : ''}</span>
          </div>
          <div class={`progress-track mt-2.5 !h-2 ${progress.indeterminate && itemPercent === undefined ? 'indeterminate' : ''}`}>
            <div class="progress-fill" style={`width:${itemPercent ?? 0}%`}></div>
          </div>
          <div class="muted mt-2 flex flex-wrap justify-between gap-2 text-xs font-mono">
            <span>{progress.item.size_bytes ? formatBytes(progress.item.size_bytes) : 'Ukuran belum diketahui'}</span>
            <span>{itemPercent !== undefined ? `${itemPercent.toFixed(1)}%` : 'Sedang diproses'}</span>
          </div>
        </div>
      {/if}

      {#if storageDownloadItems.length}
        <section class="mt-4" aria-label="Hasil download per file">
          <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
            <b class="text-sm font-extrabold">Hasil per file</b>
            <span class="muted text-xs">{storageDownloadResult.succeeded || 0} berhasil · {storageDownloadResult.failed || 0} gagal · {storageDownloadResult.cancelled_items || 0} dibatalkan</span>
          </div>
          <ul class="divide-y divide-[var(--line)] rounded-xl border border-[var(--line)]">
            {#each storageDownloadItems as item, index (`${item.relative_path || item.name || 'file'}:${index}`)}
              <li class="flex flex-wrap items-start gap-3 p-3 text-sm">
                <div class="min-w-0 flex-1">
                  <b class="block break-all">{item.name || 'File'}</b>
                  {#if item.relative_path && item.relative_path !== item.name}<small class="muted block break-all">{item.relative_path}</small>{/if}
                  {#if item.error}<small class="mt-1 block text-rose-700 dark:text-rose-300">{item.error}</small>{/if}
                  {#if item.public_url}<a class="mt-1 block break-all text-violet-700 underline dark:text-violet-300" href={item.public_url} target="_blank" rel="noopener noreferrer">{item.public_url}</a>{/if}
                </div>
                <div class="flex shrink-0 flex-col items-end gap-1 text-xs">
                  <span class={item.download_status === 'succeeded' ? 'font-bold text-emerald-700 dark:text-emerald-300' : item.download_status === 'cancelled' ? 'font-bold text-amber-700 dark:text-amber-300' : 'font-bold text-rose-700 dark:text-rose-300'}>
                    {item.download_status === 'succeeded' ? 'Download berhasil' : item.download_status === 'cancelled' ? 'Dibatalkan' : 'Download gagal'}
                  </span>
                  {#if item.link_status === 'succeeded'}<span class="font-semibold text-emerald-700 dark:text-emerald-300">Link siap</span>
                  {:else if item.link_status === 'failed'}<span class="font-semibold text-rose-700 dark:text-rose-300">Link gagal dibuat</span>
                  {:else if item.link_status === 'not_created'}<span class="muted">Link tidak dibuat</span>
                  {:else if item.link_status === 'not_requested'}<span class="muted">Tanpa link publik</span>{/if}
                </div>
              </li>
            {/each}
          </ul>
        </section>
      {/if}

      <!-- Detailed 5 Metrics -->
      <div class="mt-4 grid grid-cols-2 gap-2 sm:grid-cols-5">
        <div class="metric"><Gauge size={15}/><span><small>Speed</small><b>{speed}</b></span></div>
        <div class="metric"><Timer size={15}/><span><small>ETA</small><b>{progress.transfer.eta_seconds !== undefined ? formatDuration(progress.transfer.eta_seconds) : 'Menghitung...'}</b></span></div>
        <div class="metric success"><span><small>Berhasil</small><b>{progress.counters.succeeded}</b></span></div>
        <div class="metric failed"><span><small>Gagal</small><b>{progress.counters.failed}</b></span></div>
        <div class="metric"><span><small>Dilewati</small><b>{progress.counters.skipped}</b></span></div>
      </div>

      <div class="mt-4 grid gap-2 sm:grid-cols-3">
        <div class="rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-3"><small class="muted block">Waktu tunggu antrean</small><b class="mt-1 block text-sm">{queueWaitSeconds !== undefined ? formatDuration(queueWaitSeconds) : 'Belum tersedia'}</b></div>
        <div class="rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-3"><small class="muted block">Durasi fase aktif</small><b class="mt-1 block text-sm">{phaseElapsedSeconds !== undefined ? formatDuration(phaseElapsedSeconds) : 'Belum tersedia'}</b></div>
        <div class="rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-3"><small class="muted block">Rata-rata latensi event</small><b class="mt-1 block text-sm">{eventLatency !== undefined ? `${Math.round(eventLatency)} ms` : 'Belum tersedia'}</b></div>
      </div>
      {#if Object.keys(observability.phase_durations_seconds || {}).length}
        <div class="mt-3 rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-3">
          <b class="text-xs font-extrabold">Durasi per fase</b>
          <div class="mt-2 flex flex-wrap gap-2">
            {#each Object.entries(observability.phase_durations_seconds) as [phase, seconds]}
              <span class="rounded-full bg-[var(--surface-soft)] px-2.5 py-1 text-xs">{phaseLabel(phase)} · {formatDuration(seconds)}</span>
            {/each}
          </div>
        </div>
      {/if}

      <!-- Staging path if present -->
      {#if job.progress?.staging_path && !job.progress?.staging_cleaned}
        <div class="mt-4 rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs dark:border-amber-900 dark:bg-amber-950">
          <b class="text-amber-800 dark:text-amber-200">Staging diagnosis:</b>
          <code class="mt-1 block break-all font-mono">{job.progress.staging_path}</code>
        </div>
      {/if}

      <!-- Drawer Footer Actions -->
      <div class="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-3 text-xs">
        <span class="muted font-mono">{job.id}</span>
        <div class="flex gap-2">
          <button class="button secondary !py-1 !px-2.5" onclick={onReport}>
            <FileText size={14}/> Buka Report Lengkap
          </button>
        </div>
      </div>
    </div>
  {/if}
  {/if}
</article>

<style>
  .idm-row {
    border: 1px solid color-mix(in srgb, var(--brand) 28%, var(--line));
    border-radius: 0.85rem;
    background: linear-gradient(145deg, var(--panel-strong), color-mix(in srgb, var(--brand-soft) 22%, var(--panel-strong)));
    box-shadow: var(--shadow-sm, 0 1px 2px 0 rgb(0 0 0 / 0.05));
    overflow: hidden;
    transition: border-color 0.2s ease, box-shadow 0.2s ease;
  }
  .idm-row:hover {
    border-color: color-mix(in srgb, var(--brand) 45%, var(--line));
  }
  .progress-track {
    position: relative;
    height: 0.65rem;
    overflow: hidden;
    border-radius: 999px;
    background: color-mix(in srgb, var(--brand) 12%, var(--line));
  }
  .progress-fill {
    height: 100%;
    border-radius: inherit;
    background: linear-gradient(90deg, var(--brand), #29b9e8);
    transition: width 0.45s ease;
  }
  .progress-track.indeterminate .progress-fill {
    width: 36% !important;
    animation: indeterminate 1.35s ease-in-out infinite;
  }
  .metric {
    display: flex;
    min-width: 0;
    align-items: center;
    gap: 0.55rem;
    border: 1px solid var(--line);
    border-radius: 0.75rem;
    background: var(--panel-strong);
    padding: 0.65rem 0.7rem;
    color: var(--brand);
  }
  .metric span {
    min-width: 0;
    display: grid;
  }
  .metric small {
    color: var(--muted);
    font-size: 0.68rem;
  }
  .metric b {
    overflow: hidden;
    color: var(--ink);
    font-size: 0.78rem;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .metric.success b {
    color: #07804a;
  }
  .metric.failed b {
    color: #c62550;
  }
  @keyframes indeterminate {
    from {
      transform: translateX(-110%);
    }
    to {
      transform: translateX(310%);
    }
  }
</style>
