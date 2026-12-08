<script lang="ts">
  import { onMount } from 'svelte';
  import { Modal, Toast } from 'flowbite-svelte';
  import { modalMotion } from '$lib/motion';
  import { AlertTriangle, ClipboardList, Copy, Download, FileText, RefreshCw, SquareTerminal, XCircle } from '@lucide/svelte';
  import { api, post } from '$lib/api';
  import { gatewayMode } from '$lib/gateway-mode.svelte';
  import { computePollDelayMs, jobMonitor } from '$lib/job-monitor.svelte';
  import { formatBytes, formatDate, jobMessage, resultEntries, textValue } from '$lib/presentation';
  import { formatDuration, isMediaUtilityJob, normalizeJobProgress, phaseLabel, utilityCpuMode, utilityCpuModeBadgeClass, utilityCpuModeLabel } from '$lib/job-progress';
  import { operatorTdlLogText } from '$lib/tdl-lanes';
  import JobProgressCard from './JobProgressCard.svelte';
  import MediaProgressSummary from './MediaProgressSummary.svelte';

  type Job = Record<string, any>;
  type JobEvent = Record<string, any>;
  type PollingMode = 'active' | 'activity';
  let { kind = '', title = 'Aktivitas terbaru', worker = '', profile = '', scope = 'global', status = '', quickMode = false, retryable = false, view = 'all', pollingMode = 'active', onActiveJobsChange }: { kind?: string; title?: string; worker?: string; profile?: string; scope?: 'current'|'global'; status?: string; quickMode?: boolean; retryable?: boolean; view?: 'all'|'active'|'history'; pollingMode?: PollingMode; onActiveJobsChange?: (jobs: Job[]) => void } = $props();
  let jobs = $state<Job[]>([]);
  let monitorMetrics = $state<Record<string, any> | null>(null);
  let error = $state('');
  let selected = $state<Job | null>(null);
  let events = $state<JobEvent[]>([]);
  let reportOpen = $state(false);
  let logOpen = $state(false);
  let confirmOpen = $state(false);
  let confirmTarget = $state<'one'|'all'>('one');
  let detailTab = $state<'summary'|'milestones'|'raw'>('summary');
  let loadingEvents = $state(false);
  let liveLog = $state<Record<string, any> | null>(null);
  let toastOpen = $state(false);
  let toastMessage = $state('');
  let retrying = $state<Record<string, boolean>>({});
  let retryingStorageItems = $state<Record<string, boolean>>({});
  let reconciling = $state<Record<string, boolean>>({});
  let reconcilingStorageItems = $state<Record<string, boolean>>({});
  let jobActionPending = $state<Record<string, boolean>>({});
  let lastRefreshed = $state<Date | null>(null);
  let refreshingLiteProgress = $state(false);
  let mounted = false;
  let loadGeneration = 0;
  let pollTimer: ReturnType<typeof setTimeout> | undefined;
  let hasLoaded = false;
  let idleStreak = 0;
  let lastJobSignature = '';
  const isLite = $derived($gatewayMode === 'lite');

  const activeStates = ['queued', 'dispatched', 'running', 'paused'];
  const active = (job: Job) => activeStates.includes(job.status);
  const visibleJobs = $derived(isLite ? jobs.filter((job) => job.kind !== 'backup_node') : jobs);
  const activeJobs = $derived(visibleJobs.filter(active).sort((left, right) => {
    // Progress updates change updated_at, which must not move cards on each
    // poll. Keep active jobs in FIFO creation order with a deterministic tie-break.
    const leftCreatedAt = Date.parse(String(left.created_at || ''));
    const rightCreatedAt = Date.parse(String(right.created_at || ''));
    if (Number.isFinite(leftCreatedAt) && Number.isFinite(rightCreatedAt) && leftCreatedAt !== rightCreatedAt) {
      return leftCreatedAt - rightCreatedAt;
    }
    if (Number.isFinite(leftCreatedAt) !== Number.isFinite(rightCreatedAt)) {
      return Number.isFinite(leftCreatedAt) ? -1 : 1;
    }
    return String(left.id || '').localeCompare(String(right.id || ''));
  }));
  $effect(() => {
    onActiveJobsChange?.(activeJobs);
  });
  const canRefreshLiteProgress = $derived(isLite && pollingMode === 'activity' && view !== 'history' && activeJobs.length > 0);
  const historyJobs = $derived(visibleJobs.filter((job) => !active(job)));
  const liteStatusLabel = (status: string) => ({
    queued: 'Menunggu', dispatched: 'Berjalan', running: 'Berjalan', paused: 'Dijeda',
    succeeded: 'Berhasil', failed: 'Gagal', cancelled: 'Dibatalkan'
  } as Record<string, string>)[status] || status;
  const newestFirst = (items: JobEvent[]) => [...items].sort((left, right) => Number(right.sequence || 0) - Number(left.sequence || 0));
  const operatorEvent = (event: JobEvent): JobEvent => {
    const result = event.result && typeof event.result === 'object'
      ? { ...event.result }
      : event.result;
    if (Array.isArray(result?.command)) result.command = result.command.map(operatorTdlLogText);
    if (Array.isArray(result?.output_tail)) result.output_tail = result.output_tail.map(operatorTdlLogText);
    return {
      ...event,
      result,
      progress: event.progress && typeof event.progress === 'object'
        ? { ...event.progress, message: operatorTdlLogText(String(event.progress.message || '')) }
        : event.progress,
      error: event.error && typeof event.error === 'object'
        ? { ...event.error, message: operatorTdlLogText(String(event.error.message || '')) }
        : event.error
    };
  };
  const milestones = $derived(newestFirst(events.filter((event) => !['log.snapshot', 'progress.snapshot'].includes(event.event_type))).map(operatorEvent));
  const latestSnapshot = $derived(newestFirst(events.filter((event) => event.event_type === 'log.snapshot' && Array.isArray(event.result?.log?.lines)))[0]);
  const liveLogLines = $derived(liveLog?.log?.lines);
  const rawLogLines = $derived(Array.isArray(liveLogLines) && liveLogLines.length ? liveLogLines : latestSnapshot?.result?.log?.lines || []);
  const logLines = $derived(
    (liveLog?.log?.order || latestSnapshot?.result?.log?.order) === 'newest_first'
      ? rawLogLines
      : [...rawLogLines].reverse()
  );
  const selectedProgress = $derived(selected ? normalizeJobProgress(selected) : null);

  function formatClock(d: Date | null): string {
    if (!d) return '-';
    return d.toLocaleTimeString('id-ID', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function ttsTitle(job: Job): string {
    const title = job.payload?.title;
    return typeof title === 'string' && title.trim() ? title.trim() : 'Judul tidak tersedia';
  }

  function utilityOperationLabel(job: Job): string {
    const labels: Record<string, string> = {
      pindah: 'Pindah / group',
      compress: 'Compress 7z',
      extract: 'Extract',
      export: 'Organizer export',
      flatten: 'Flatten',
      video_convert: 'Konversi video',
      image_compress: 'Kompres gambar',
      media_pipeline: 'Video + gambar',
    };
    return labels[String(job.payload?.utility || '')] || 'Utility';
  }

  function utilityFolders(job: Job): string[] {
    return Array.isArray(job.payload?.folders)
      ? job.payload.folders.filter((folder: unknown): folder is string => typeof folder === 'string' && folder.trim().length > 0)
      : [];
  }

  function utilityHistorySummary(job: Job): string {
    const result = job.result?.value || job.result || {};
    const summary = result?.summary && typeof result.summary === 'object' ? result.summary : {};
    const utility = String(job.payload?.utility || '');
    const count = (value: unknown) => {
      const number = Number(value);
      return Number.isFinite(number) ? Math.max(0, Math.trunc(number)) : 0;
    };
    const has = (key: string) => Object.prototype.hasOwnProperty.call(summary, key);

    if (utility === 'extract' && (has('archives_succeeded') || has('archives_failed'))) {
      const partial = count(summary.archives_partial);
      return `${count(summary.archives_succeeded)} arsip berhasil · ${count(summary.archives_failed)} gagal${partial ? ` · ${partial} parsial` : ''}`;
    }
    if (utility === 'flatten' && (has('moves') || has('replaced') || has('deleted') || has('skipped'))) {
      return `${count(summary.moves)} operasi · ${count(summary.replaced)} diganti · ${count(summary.suffixed)} suffix · ${count(summary.deleted)} folder kosong dihapus · ${count(summary.skipped)} dilewati`;
    }
    if (['video_convert', 'image_compress', 'media_pipeline'].includes(utility) && has('files_total')) {
      return `${count(summary.files_succeeded)} file berhasil · ${count(summary.files_failed)} gagal · ${count(summary.files_skipped)} dilewati`;
    }
    if (utility === 'export' && (has('groups_created') || has('items_moved') || has('unresolved_groups'))) {
      return `${count(summary.groups_created)} grup dibuat · ${count(summary.items_moved)} item dipindah · ${count(summary.unresolved_groups)} belum terkelompok`;
    }
    if (utility === 'pindah' && (has('folders_processed') || has('folders_failed'))) {
      return `${count(summary.folders_processed)} folder diproses · ${count(summary.folders_failed)} gagal · ${count(summary.temporary_json_removed)} JSON sementara dibersihkan`;
    }
    if (utility === 'compress' && (has('files_before') || has('files_after'))) {
      return `${count(summary.files_before)} → ${count(summary.files_after)} file · ${formatBytes(count(summary.bytes_before))} → ${formatBytes(count(summary.bytes_after))}`;
    }
    if (has('folders_processed') || has('folders_failed')) {
      return `${count(summary.folders_processed)} folder diproses · ${count(summary.folders_failed)} gagal`;
    }
    return jobMessage(job);
  }

  function expectedMediaBytes(job: Job): number | null {
    if (!['export', 'download'].includes(String(job?.kind || ''))) return null;
    const raw =
      job?.result?.expected_media_bytes ??
      job?.payload?.expected_media_bytes ??
      job?.progress?.expected_media_bytes;
    const num = Number(raw);
    return Number.isFinite(num) && num > 0 ? num : null;
  }

  function utilityFolderTitle(job: Job): string {
    return utilityFolders(job).join('\n');
  }

  function workerStatusLabel(status: string): string {
    return ({ busy: 'sibuk', stale: 'heartbeat terlambat', unresponsive: 'tidak merespons', paused: 'dijeda', queued: 'antre', idle: 'idle', disabled: 'nonaktif' } as Record<string, string>)[status] || status;
  }

  function storageStatusLabel(status: string): string {
    return ({
      succeeded: 'Berhasil', failed: 'Gagal', pending: 'Menunggu', sending: 'Mengirim',
      retrying: 'Retry berjalan',
      skipped: 'Dilewati · target sudah ada', retained_existing_target: 'Sumber disimpan · target sudah ada',
      partial: 'Selesai sebagian', cancelled: 'Dibatalkan', deleted: 'Dihapus',
      needs_reconciliation: 'Perlu verifikasi',
      retained_conflict: 'Disimpan · target bentrok', retained_ambiguous: 'Disimpan · hasil belum pasti',
      retained_upload_failed: 'Disimpan · upload gagal', retained_unverified: 'Disimpan · belum terverifikasi',
      skipped_source_changed: 'Dilewati · sumber berubah', cleanup_failed: 'Gagal menghapus',
      retained_unsafe_path: 'Disimpan · path tidak aman'
    } as Record<string, string>)[status] || status;
  }

  function storageItemConfirmedMissing(item: Job): boolean {
    return item?.reconciliation?.status === 'failed'
      && Number(item.reconciliation.match_count) === 0;
  }

  function storageItemRetryInProgress(job: Job): boolean {
    const result = job.result?.value || job.result;
    return Array.isArray(result?.items)
      && result.items.some((item: Job) => item?.status === 'retrying');
  }

  function reportResultEntries(job: Job): Array<[string, string]> {
    const result = job.result?.value || job.result;
    if (job.kind !== 'storage_download' || !result || typeof result !== 'object' || Array.isArray(result)) {
      const entries = resultEntries(result);
      return isLite ? entries.filter(([key]) => !/(log|output|command|progress|stdout|stderr)/i.test(key)) : entries;
    }
    const summary = { ...(result as Record<string, unknown>) };
    delete summary.items;
    const entries = resultEntries(summary);
    return isLite ? entries.filter(([key]) => !/(log|output|command|progress|stdout|stderr)/i.test(key)) : entries;
  }

  function liteJobMessage(job: Job): string {
    const result = job.result?.value || job.result || {};
    if (active(job)) return job.status === 'queued' ? 'Menunggu worker' : job.status === 'paused' ? 'Job dijeda' : 'Job sedang berjalan';
    const message = result.message || result.status || job.error?.message;
    return message ? textValue(message).replaceAll('_', ' ') : 'Job selesai';
  }

  function stopPolling() {
    if (pollTimer !== undefined) clearTimeout(pollTimer);
    pollTimer = undefined;
  }

  function schedulePolling() {
    stopPolling();
    const reportHasActiveStorageAction = reportOpen
      && selected?.kind === 'storage_upload'
      && Boolean(activeStorageReconciliation(selected) || storageItemRetryInProgress(selected));
    const liteReportActive = isLite && reportOpen && Boolean(selected && active(selected));
    if (!mounted) return;
    const visible = typeof document === 'undefined' || document.visibilityState === 'visible';
    const delay = computePollDelayMs({
      isLite,
      pollingMode,
      view,
      visible,
      hasActive: activeJobs.length > 0,
      idleStreak,
      reportHasActiveStorageAction,
      liteReportActive
    });
    if (delay === undefined) return;
    pollTimer = setTimeout(() => { void load({ scheduled: true }); }, delay);
  }

  function jobListSignature(items: Job[]): string {
    return items.map((item) => `${item.id}:${item.status}:${item.updated_at || ''}`).join('|');
  }

  async function load({ scheduled = false, manual = false }: { scheduled?: boolean; manual?: boolean } = {}) {
    if (!scheduled) {
      stopPolling();
      idleStreak = 0;
    }
    const request = ++loadGeneration;
    const previousActiveIds = new Set(jobs.filter(active).map((job) => String(job.id)));
    try {
      const params = new URLSearchParams({ limit: '30', scope, view: 'summary' });
      if (profile) params.set('profile', profile);
      if (worker) params.set('worker', worker);
      if (view === 'active') {
        params.set('status', 'queued,dispatched,running,paused');
      } else if (view === 'history') {
        params.set('status', status || 'succeeded,failed,cancelled');
      } else if (status) {
        params.set('status', status);
      }
      if (quickMode) params.set('quick_mode', 'true');
      const queryPaths: string[] = [];
      if (kind === 'storage_upload') {
        const storageParams = new URLSearchParams(params);
        storageParams.set('kind', 'storage_upload,storage_reconcile');
        queryPaths.push(`/jobs?${storageParams.toString()}`);
        if (view === 'history' && reportOpen && selected?.kind === 'storage_upload') {
          const activeReconcileParams = new URLSearchParams({
            limit: '10',
            scope,
            kind: 'storage_reconcile',
            status: 'queued,dispatched,running,paused',
            view: 'summary'
          });
          if (profile) activeReconcileParams.set('profile', profile);
          if (worker) activeReconcileParams.set('worker', worker);
          queryPaths.push(`/jobs?${activeReconcileParams.toString()}`);
        }
      } else {
        if (kind) params.set('kind', kind);
        queryPaths.push(`/jobs?${params.toString()}`);
      }
      const selectedReportId = reportOpen && selected && (selected.kind === 'storage_upload' || active(selected))
        ? String(selected.id)
        : '';
      const selectedReportRequest = selectedReportId
        ? api<Job>(`/jobs/${encodeURIComponent(selectedReportId)}`, { quiet: scheduled }).catch(() => null)
        : Promise.resolve(null);
      const metricsParams = new URLSearchParams({ scope });
      if (profile) metricsParams.set('profile', profile);
      if (worker) metricsParams.set('worker', worker);
      const shouldRefreshMetrics = !isLite && view !== 'history' && (!scheduled || pollingMode === 'activity');
      const [jobResponses, nextMetrics, selectedReport] = await Promise.all([
        Promise.all(queryPaths.map((path) => jobMonitor.fetchJobs(path, { quiet: scheduled }))),
        !shouldRefreshMetrics
          ? Promise.resolve(undefined)
          : jobMonitor.fetchMetrics(`/jobs/metrics?${metricsParams.toString()}`, { quiet: scheduled, force: manual }).catch(() => null),
        selectedReportRequest,
      ]);
      const allNotModified = jobResponses.every((response) => response.notModified);
      const seenIds = new Set<string>();
      let next = jobResponses
        .flatMap((response) => response.items || [])
        .filter((item) => {
          const id = String(item?.id || '');
          if (!id || seenIds.has(id)) return false;
          seenIds.add(id);
          return true;
        })
        .sort((left, right) => Date.parse(String(right.created_at || '')) - Date.parse(String(left.created_at || '')))
        .slice(0, 30);
      if (request !== loadGeneration) return;
      if (selectedReport && selected?.id === selectedReportId) {
        next = next.map((job) => job.id === selectedReport.id ? selectedReport : job);
      }
      const nextSignature = jobListSignature(next);
      const nextHasActive = (isLite ? next.filter((job) => job.kind !== 'backup_node') : next).some(active);
      if (nextHasActive || !scheduled || (!allNotModified && nextSignature !== lastJobSignature)) {
        idleStreak = 0;
      } else {
        idleStreak = Math.min(idleStreak + 1, 2);
      }
      lastJobSignature = nextSignature;
      if (!allNotModified || !hasLoaded || Boolean(selectedReport)) {
        jobs = next;
      }
      if (nextMetrics !== undefined) monitorMetrics = nextMetrics;
      lastRefreshed = new Date();
      if (selectedReport && selected?.id === selectedReportId) selected = selectedReport;
      else if (selected) {
        const match = next.find((job) => job.id === selected?.id);
        if (match) {
          selected = (reportOpen || logOpen)
            ? { ...match, result: selected.result ?? match.result }
            : match;
        }
      }
      if (view === 'active' && hasLoaded) {
        const currentActiveIds = new Set(next.filter(active).map((job) => String(job.id)));
        const finished = [...previousActiveIds].filter((id) => !currentActiveIds.has(id));
        if (finished.length && typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('tme3:job-finished', { detail: { jobIds: finished } }));
        }
      }
      hasLoaded = true;
      error = '';
      schedulePolling();
    } catch (cause) {
      if (request !== loadGeneration) return;
      error = cause instanceof Error ? cause.message : 'Tidak dapat memuat job.';
      schedulePolling();
    }
  }
  async function refreshActivity() {
    if (!canRefreshLiteProgress) {
      await load({ manual: true });
      return;
    }
    refreshingLiteProgress = true;
    error = '';
    try {
      await api('/jobs/refresh-active', { method: 'POST', body: JSON.stringify({}) });
      jobMonitor.invalidate();
      await load({ manual: true });
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Tidak dapat menyegarkan progres worker.';
    } finally {
      refreshingLiteProgress = false;
    }
  }
  async function loadEvents() {
    if (!selected) return;
    const jobId = selected.id;
    loadingEvents = true;
    try {
      if (isLite) {
        const job = await api<Job>(`/jobs/${encodeURIComponent(jobId)}`);
        if (selected?.id !== jobId) return;
        selected = job;
        events = [];
        liveLog = null;
        return;
      }
      const [job, eventResponse, snapshot] = await Promise.all([
        api<Job>(`/jobs/${jobId}`),
        api<{items:JobEvent[]}>(`/jobs/${jobId}/events?after_sequence=0`),
        api<Record<string, any>>(`/jobs/${jobId}/log-snapshot`).catch(() => null)
      ]);
      if (selected?.id !== jobId) return;
      selected = job;
      events = eventResponse.items || [];
      liveLog = snapshot;
    }
    catch (cause) { error = cause instanceof Error ? cause.message : 'Tidak dapat memuat event.'; }
    finally { loadingEvents = false; }
  }
  async function openReport(job: Job) {
    selected = job;
    events = [];
    liveLog = null;
    detailTab = 'summary';
    reportOpen = true;
    await loadEvents();
    schedulePolling();
  }
  async function openLog(job: Job) { selected = job; events = []; liveLog = null; logOpen = true; await loadEvents(); }
  function requestTerminate(target: 'one'|'all', job?: Job) { if (job) selected = job; confirmTarget = target; confirmOpen = true; }
  function hasAmbiguousStorageFiles(job: Job): boolean {
    if (job.storage_needs_reconciliation) return true;
    const items = job.result?.value?.items || job.result?.items;
    return Array.isArray(items) && items.some((item) => item?.status === 'needs_reconciliation');
  }
  async function terminate() {
    try {
      let response: Record<string, any> | null = null;
      if (confirmTarget === 'all') {
        const params = new URLSearchParams();
        if (scope === 'global') params.set('scope', 'global');
        if (kind) params.set('kind', kind);
        if (quickMode) { params.set('kind', 'export'); params.set('quick_mode', 'true'); }
        const query = params.toString();
        response = await post(`/jobs/terminate-active${query ? `?${query}` : ''}`);
      }
      else if (selected) response = await post(`/jobs/${selected.id}/cancel`);
      if (confirmTarget === 'all') {
        const accepted = Number(response?.cancel_requested || 0);
        const queued = Number(response?.cancelled_queued || 0);
        const unknown = Number(response?.not_confirmed || 0);
        toastMessage = `${accepted} permintaan diterima, ${queued} job antrean dibatalkan${unknown ? `, ${unknown} belum dikonfirmasi worker` : ''}.`;
      } else {
        toastMessage = 'Permintaan berhenti diterima; menunggu konfirmasi worker.';
      }
      toastOpen = true; confirmOpen = false; await load();
    } catch (cause) { error = cause instanceof Error ? cause.message : 'Job gagal dihentikan.'; }
  }
  async function retry(job: Job) {
    const quick = Boolean(job.payload?.quick_mode);
    const tts = job.kind === 'tts';
    const storage = job.kind === 'storage_upload';
    const chatSend = job.kind === 'chat_send';
    const confirmation = storage
      ? 'Retry hanya mengirim file yang dipastikan belum diterima Telegram. File dengan hasil ambigu tidak ikut dikirim. Lanjutkan?'
      : chatSend ? 'Retry hanya mengirim file yang dipastikan gagal sebelum terkirim. File ambigu tidak akan diulang. Lanjutkan?'
      : tts ? 'Kirim ulang audio TTS ke chat tujuan?' : quick ? 'Jalankan ulang Quick Mode dari export awal?' : 'Jalankan ulang export dari awal?';
    if ((storage || chatSend || job.status === 'succeeded') && !window.confirm(confirmation)) return;
    retrying = { ...retrying, [job.id]: true };
    try {
      await post(chatSend
        ? `/chat-send/jobs/${encodeURIComponent(job.id)}/retry`
        : tts ? `/tts/jobs/${encodeURIComponent(job.id)}/retry` : `/jobs/${encodeURIComponent(job.id)}/retry`);
      toastMessage = job.status === 'succeeded'
        ? (storage ? 'Retry upload Storage masuk antrean.' : chatSend ? 'Retry file aman Kirim ke Chat masuk antrean.' : tts ? 'Kirim ulang TTS masuk antrean.' : quick ? 'Quick Mode baru masuk antrean.' : 'Export baru masuk antrean.')
        : (storage ? 'Retry upload Storage masuk antrean.' : chatSend ? 'Retry file aman Kirim ke Chat masuk antrean.' : tts ? 'Retry TTS masuk antrean.' : quick ? 'Retry Quick Mode masuk antrean.' : 'Retry export masuk antrean.');
      toastOpen = true;
      await load();
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Retry job gagal dibuat.';
    } finally {
      const next = { ...retrying };
      delete next[job.id];
      retrying = next;
    }
  }
  async function retryStorageItem(job: Job, itemIndex: number) {
    const key = `${job.id}:${itemIndex}`;
    if (!window.confirm('Verifikasi lengkap memastikan file ini belum ada di tujuan. Kirim ulang file ini saja?')) return;
    retryingStorageItems = { ...retryingStorageItems, [key]: true };
    try {
      await post(`/jobs/${encodeURIComponent(job.id)}/retry?item_index=${itemIndex}`);
      toastMessage = 'Retry file Storage masuk antrean.';
      toastOpen = true;
      await load();
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Retry file Storage gagal dibuat.';
    } finally {
      const next = { ...retryingStorageItems };
      delete next[key];
      retryingStorageItems = next;
    }
  }
  async function reconcile(job: Job) {
    reconciling = { ...reconciling, [job.id]: true };
    try {
      await post(`/jobs/${encodeURIComponent(job.id)}/reconcile`);
      toastMessage = 'Verifikasi tujuan Storage masuk antrean.';
      toastOpen = true;
      await load();
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Rekonsiliasi Storage gagal dibuat.';
    } finally {
      const next = { ...reconciling };
      delete next[job.id];
      reconciling = next;
    }
  }
  async function reconcileStorageItem(job: Job, itemIndex: number) {
    const key = `${job.id}:${itemIndex}`;
    reconcilingStorageItems = { ...reconcilingStorageItems, [key]: true };
    try {
      await post(`/jobs/${encodeURIComponent(job.id)}/reconcile?item_index=${itemIndex}`);
      toastMessage = 'Verifikasi file Storage masuk antrean.';
      toastOpen = true;
      await load();
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Verifikasi file Storage gagal dibuat.';
    } finally {
      const next = { ...reconcilingStorageItems };
      delete next[key];
      reconcilingStorageItems = next;
    }
  }
  function activeStorageReconciliation(job: Job): Job | undefined {
    return jobs.find((candidate) => candidate.kind === 'storage_reconcile'
      && active(candidate)
      && candidate.payload?.source_job_id === job.id);
  }
  function storageItemReconciliation(job: Job, itemIndex: number): Job | undefined {
    const candidate = activeStorageReconciliation(job);
    if (!candidate) return undefined;
    const activeIndex = candidate.payload?.item_index;
    return activeIndex === undefined || activeIndex === null || Number(activeIndex) === itemIndex
      ? candidate
      : undefined;
  }
  async function togglePause(job: Job) {
    jobActionPending = { ...jobActionPending, [job.id]: true };
    try {
      await post(`/jobs/${encodeURIComponent(job.id)}/${job.status === 'paused' ? 'resume' : 'pause'}`);
      toastMessage = job.status === 'paused' ? 'Job masuk kembali ke antrean.' : job.kind === 'tts' ? 'TTS akan dijeda setelah batch aktif selesai.' : 'Job Quick Mode dijeda.';
      toastOpen = true;
      await load();
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Kontrol pause/resume gagal.';
    } finally {
      const next = { ...jobActionPending };
      delete next[job.id];
      jobActionPending = next;
    }
  }
  async function copy(value: string) { await navigator.clipboard?.writeText(value); toastMessage = 'Disalin ke clipboard.'; toastOpen = true; }
  function backupVerificationReport(job: Job | null) {
    const result = job?.result?.value || job?.result || {};
    const report = result?.report;
    return job?.kind === 'backup_verify' && report && typeof report === 'object' ? report : null;
  }
  function downloadBackupVerificationReport(job: Job) {
    const report = backupVerificationReport(job);
    if (!report) return;
    const safePart = (value: unknown) => String(value || '').replace(/[^A-Za-z0-9_.-]/g, '_').slice(0, 80) || 'unknown';
    const url = URL.createObjectURL(new Blob([`${JSON.stringify(report, null, 2)}\n`], { type: 'application/json' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = `backup-verification-${safePart(report.worker)}-${safePart(report.profile)}-${safePart(report.run_id)}.json`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  const eventLine = (event: JobEvent) => {
    const batch = event.progress?.batch;
    const item = event.progress?.item;
    const position = batch?.index ? `JSON ${batch.index}/${batch.total || '?'} ${batch.name || ''}` : '';
    const media = item?.index ? `File ${item.index}/${item.total || '?'} ${item.name || ''}` : '';
    const detail = [position, media, event.progress?.message || event.error?.message || event.result?.status].filter(Boolean).join(' · ');
    return operatorTdlLogText(`#${event.sequence} [${event.status}] ${event.event_type}: ${textValue(detail, 'Event tercatat')}`);
  };
  const informativeEvents = $derived(newestFirst(events.filter((event) =>
    event.event_type.startsWith('download.')
    || event.event_type === 'artifact.missing'
    || (!logLines.length && !['log.snapshot', 'progress.snapshot'].includes(event.event_type))
  )).map(eventLine));
  const displayLogLines = $derived([
    ...informativeEvents,
    ...(informativeEvents.length && logLines.length ? ['──────── raw worker output ────────'] : []),
    ...logLines.map(operatorTdlLogText)
  ]);
  onMount(() => {
    mounted = true;
    const unregisterSubscriber = jobMonitor.registerSubscriber();
    const refresh = () => {
      jobMonitor.invalidate();
      if (view !== 'history') void load();
    };
    const jobFinished = () => {
      jobMonitor.invalidate();
      if (view === 'history') void load();
    };
    const contextRefresh = () => {
      jobMonitor.invalidate();
      loadGeneration += 1;
      jobs = [];
      monitorMetrics = null;
      selected = null;
      events = [];
      liveLog = null;
      reportOpen = false;
      logOpen = false;
      idleStreak = 0;
      lastJobSignature = '';
      void load();
    };
    const visibilityChanged = () => {
      if (document.visibilityState !== 'visible') {
        stopPolling();
        return;
      }
      const reportActionActive = reportOpen
        && selected?.kind === 'storage_upload'
        && Boolean(activeStorageReconciliation(selected) || storageItemRetryInProgress(selected));
      const liteReportActive = isLite && reportOpen && Boolean(selected && active(selected));
      if ((isLite && (activeJobs.length || liteReportActive)) || pollingMode === 'activity' || activeJobs.length || reportActionActive) void load();
    };
    window.addEventListener('tme3:data-mutated', refresh);
    window.addEventListener('tme3:context-changed', contextRefresh);
    window.addEventListener('tme3:job-finished', jobFinished);
    document.addEventListener('visibilitychange', visibilityChanged);
    void load();
    return () => {
      mounted = false;
      stopPolling();
      unregisterSubscriber();
      window.removeEventListener('tme3:data-mutated', refresh);
      window.removeEventListener('tme3:context-changed', contextRefresh);
      window.removeEventListener('tme3:job-finished', jobFinished);
      document.removeEventListener('visibilitychange', visibilityChanged);
    };
  });
</script>

<section class="card mt-7 overflow-hidden">
  <div class="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--line)] px-4 py-4 sm:px-5">
    <div><p class="eyebrow">{view === 'history' ? 'HISTORY' : 'JOB MONITOR'}</p><h2 class="mt-1 text-lg font-extrabold">{title}</h2></div>
    <div class="flex flex-wrap items-center gap-2">
      {#if view === 'history'}
        <span class="muted text-xs">Refresh manual atau saat job selesai</span>
      {:else if isLite && activeJobs.length}
        <span class="badge running">Status Lite · 10 dtk saat aktif</span>
      {:else if isLite}
        <span class="muted text-xs">Lite · refresh manual saat idle</span>
      {:else if pollingMode === 'activity'}
        <span class="badge running">Live · 2 dtk aktif / 10–30 dtk idle</span>
      {:else if activeJobs.length}
        <span class="badge running">Progress otomatis · job aktif</span>
      {:else}
        <span class="muted text-xs">Refresh manual</span>
      {/if}
      {#if lastRefreshed}
        <span class="muted text-xs">Terakhir diperbarui: {formatClock(lastRefreshed)}</span>
      {/if}
      {#if view !== 'history'}<button class="button danger" onclick={() => requestTerminate('all')}><XCircle size={16}/>Terminate semua aktif</button>{/if}
      <button class="button secondary" onclick={() => { void refreshActivity(); }} disabled={refreshingLiteProgress} aria-label={canRefreshLiteProgress ? 'Refresh status worker' : view === 'active' ? 'Refresh monitor' : 'Refresh daftar job'}><RefreshCw size={16} class={refreshingLiteProgress ? 'animate-spin' : ''}/>{refreshingLiteProgress ? 'Menyegarkan…' : canRefreshLiteProgress ? 'Refresh status worker' : 'Refresh'}</button>
    </div>
  </div>
  {#if error}<p class="m-4 rounded-xl bg-rose-50 p-3 text-sm text-rose-700 dark:bg-rose-950 dark:text-rose-200">{error}</p>{/if}

  {#if view !== 'history' && monitorMetrics}
    <div class="border-b border-[var(--line)] px-4 py-3 sm:px-5">
      <div class="grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
        <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] px-3 py-2"><small class="muted">Aktif · dispatch / running</small><b class="mt-1 block text-sm">{monitorMetrics.active_jobs || 0} job</b></div>
        <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] px-3 py-2"><small class="muted">Antrean</small><b class="mt-1 block text-sm">{monitorMetrics.queued_jobs || 0} job</b></div>
        <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] px-3 py-2"><small class="muted">Rata-rata waktu tunggu · 24 jam</small><b class="mt-1 block text-sm">{monitorMetrics.average_queue_wait_seconds != null ? formatDuration(monitorMetrics.average_queue_wait_seconds) : 'Belum ada data'}</b></div>
        <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] px-3 py-2"><small class="muted">Latensi event worker</small><b class="mt-1 block text-sm">{monitorMetrics.event_latency?.average_ms != null ? `${Math.round(monitorMetrics.event_latency.average_ms)} ms · ${monitorMetrics.event_latency.count} event` : 'Belum ada data'}</b></div>
      </div>
      {#if monitorMetrics.workers?.length}
        <div class="mt-2 flex flex-wrap gap-2" aria-label="Status worker">
          {#each monitorMetrics.workers as item (item.worker)}
            <span class={`rounded-full border px-2.5 py-1 text-xs font-semibold ${item.status === 'stale' ? 'border-amber-300 bg-amber-50 text-amber-800 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-200' : item.status === 'unresponsive' ? 'border-rose-300 bg-rose-50 text-rose-800 dark:border-rose-900 dark:bg-rose-950 dark:text-rose-200' : item.status === 'disabled' ? 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300' : 'border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-900 dark:bg-emerald-950 dark:text-emerald-200'}`} title={item.status === 'unresponsive' ? 'Worker dikarantina sampai proses lama terkonfirmasi berhenti' : item.last_seen_at ? `Event terakhir ${item.last_seen_age_seconds ?? '?'} detik lalu` : 'Belum ada event worker'}>
              {item.worker} · {workerStatusLabel(item.status)} · {item.active_jobs} aktif · {item.queued_jobs} antre
            </span>
          {/each}
        </div>
      {/if}
    </div>
  {/if}

  {#if view !== 'history' && activeJobs.length}
    <div class="border-b border-[var(--line)] bg-[var(--brand-soft)]/20 p-4 sm:p-5">
      <div class="mb-3 flex items-center justify-between"><h3 class="font-extrabold">Sedang berjalan</h3><span class="badge running">{activeJobs.length} aktif / antre</span></div>
      <div class="space-y-2.5">
        {#each activeJobs as job (job.id)}
          <JobProgressCard job={job} liteMode={isLite} onReport={() => openReport(job)} onLog={() => openLog(job)} onTerminate={() => requestTerminate('one', job)} onPauseToggle={(job.kind === 'tts' || (job.kind === 'pikpak_download' && !job.progress?.pikpak?.preparing) || (quickMode && job.payload?.quick_mode)) ? () => togglePause(job) : undefined} actionPending={Boolean(jobActionPending[job.id])}/>
        {/each}
      </div>
    </div>
  {/if}

  {#if view !== 'active' && historyJobs.length}<div class="px-4 pt-4 sm:px-5"><h3 class="text-sm font-extrabold">History terbaru</h3></div>{/if}
  <div class="divide-y divide-[var(--line)] px-4 sm:px-5">
    {#each (view === 'active' ? [] : historyJobs) as job (job.id)}
      {@const stageId = job.payload?.quick_retry?.stage_job_id || (job.payload?.quick_mode ? job.id : null)}
      {@const mediaSummary = isMediaUtilityJob(job) ? normalizeJobProgress(job).media : undefined}
      {@const cpuMode = utilityCpuMode(job)}
      {@const estBytes = expectedMediaBytes(job)}
      <article class="grid gap-3 py-4 lg:grid-cols-[minmax(0,1fr)_auto] lg:items-center">
        <div class="min-w-0">
          {#if job.kind === 'tts'}
            <h3 class="mb-1 break-words text-base font-bold leading-snug text-slate-900 dark:text-slate-100" style="overflow-wrap:anywhere" title={ttsTitle(job)}>{ttsTitle(job)}</h3>
          {/if}
          <div class="flex flex-wrap items-center gap-2">
            {#if job.id}
              <span class="font-mono text-xs font-semibold text-slate-500" title="Job ID: {job.id}">#{job.id.slice(0, 8)}</span>
            {/if}
            <b class="capitalize">{job.kind === 'tts' ? 'TTS' : job.kind === 'pikpak_download' ? 'Unduhan PikPak' : job.kind === 'utility' ? utilityOperationLabel(job) : job.kind === 'storage_reconcile' ? 'Storage reconcile' : job.kind === 'storage_rclone_manage' ? `Rclone ${job.payload?.action || 'manage'}` : job.kind.replaceAll('_',' ')}</b>
            {#if job.kind === 'pikpak_download' && (job.progress?.pikpak?.account_label || job.payload?.account_label)}
              <span class="rounded bg-violet-100 px-1.5 py-0.5 text-xs font-bold text-violet-800 dark:bg-violet-950 dark:text-violet-200" title="Akun PikPak">{job.progress?.pikpak?.account_label || job.payload?.account_label}</span>
            {/if}
            {#if cpuMode}<span class={utilityCpuModeBadgeClass(cpuMode)} title="Mode CPU">{utilityCpuModeLabel(cpuMode)}</span>{/if}
            {#if estBytes}<span class="rounded bg-sky-100 px-1.5 py-0.5 text-xs font-bold text-sky-800 dark:bg-sky-950 dark:text-sky-200" title="Estimasi ukuran media">Est. {formatBytes(estBytes)}</span>{/if}
            {#if job.payload?.quick_mode}<span class="badge running">Quick Mode</span>{/if}
            {#if stageId}
              <span class="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600 dark:bg-slate-800 dark:text-slate-300" title="Staging folder: {stageId}">📁 {String(stageId).slice(0, 8)}</span>
            {/if}
            <span class={`badge ${job.status}`}>{isLite ? liteStatusLabel(job.status) : job.status}</span>
            {#if job.profile}<span class="badge" title="Profil">{job.profile}</span>{/if}
            <span class="muted text-xs">{job.worker || '-'}</span>
          </div>
          {#if job.kind === 'pikpak_download'}
            {@const pk = job.progress?.pikpak || {}}
            <p class="muted mt-1 truncate font-mono text-xs">{pk.target_dir || job.payload?.directory || '/workspace/aria2'}</p>
            {#if pk.total_files !== undefined && !pk.preparing}
              <p class="muted mt-0.5 truncate text-xs">{pk.total_files} file · {pk.total_folders ?? 0} folder · {formatBytes(pk.completed_bytes || 0)} / {formatBytes(pk.total_bytes || 0)}</p>
            {:else}
              <p class="muted mt-0.5 truncate text-sm">{isLite ? liteJobMessage(job) : jobMessage(job)}</p>
            {/if}
          {:else if job.kind === 'utility'}
            {@const folders = utilityFolders(job)}
            {#if folders.length}
              <p class="muted mt-1 flex min-w-0 items-center gap-2 truncate text-xs" title={utilityFolderTitle(job)}>
                <span class="truncate font-mono">{folders[0]}</span>
                {#if folders.length > 1}<span class="badge shrink-0">+{folders.length - 1} folder</span>{/if}
              </p>
            {/if}
            <p class="muted mt-1 truncate text-sm">{utilityHistorySummary(job)}</p>
          {:else}
            <p class="muted mt-1 truncate text-sm">{isLite ? liteJobMessage(job) : jobMessage(job)}</p>
          {/if}
          {#if mediaSummary?.scanComplete}
            <MediaProgressSummary media={mediaSummary}/>
          {/if}
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <small class="muted mr-auto whitespace-nowrap lg:mr-0">{formatDate(job.updated_at)}</small>
          {#if job.kind === 'pikpak_download' && job.worker && (job.progress?.pikpak?.batch_id || job.payload?.batch_id) && !job.progress?.pikpak?.preparing}
            <a href={`/pikpak/?worker=${encodeURIComponent(String(job.worker))}&batch=${encodeURIComponent(String(job.progress?.pikpak?.batch_id || job.payload?.batch_id))}`} class="button secondary">Detail di PikPak</a>
          {/if}
          <button class="button secondary" onclick={() => openReport(job)}><FileText size={15}/>Report</button>
          {#if !isLite}<button class="button secondary" onclick={() => openLog(job)}><SquareTerminal size={15}/>Log</button>{/if}
          {#if job.kind === 'storage_upload' && ['failed','cancelled'].includes(job.status) && hasAmbiguousStorageFiles(job)}
            {@const activeReconcile = activeStorageReconciliation(job)}
            <button class="button secondary" onclick={() => reconcile(job)} disabled={reconciling[job.id] || Boolean(activeReconcile)}><RefreshCw size={15} class={reconciling[job.id] || activeReconcile ? 'animate-spin' : ''}/>{activeReconcile ? 'Verifikasi berjalan' : 'Rekonsiliasi'}</button>
          {/if}
          {#if retryable && ['export','tts'].includes(job.kind) && ['failed','cancelled','succeeded'].includes(job.status)}
            <button class="button secondary" onclick={() => retry(job)} disabled={retrying[job.id]}><RefreshCw size={15} class={retrying[job.id] ? 'animate-spin' : ''}/>{job.status === 'succeeded' ? 'Jalankan lagi' : 'Retry'}</button>
          {/if}
          {#if retryable && job.kind === 'storage_upload' && job.retryable && ['failed','cancelled'].includes(job.status)}
            <button class="button secondary" onclick={() => retry(job)} disabled={retrying[job.id]}><RefreshCw size={15} class={retrying[job.id] ? 'animate-spin' : ''}/>Retry file aman</button>
          {/if}
          {#if retryable && job.kind === 'chat_send' && job.retryable && ['failed','cancelled'].includes(job.status)}
            <button class="button secondary" onclick={() => retry(job)} disabled={retrying[job.id]}><RefreshCw size={15} class={retrying[job.id] ? 'animate-spin' : ''}/>Retry file aman</button>
          {/if}
        </div>
      </article>
    {/each}
    {#if !historyJobs.length && !activeJobs.length}<div class="py-14 text-center"><ClipboardList class="mx-auto mb-2 text-violet-500"/><b>{view === 'active' ? 'Tidak ada job yang sedang berjalan atau antri.' : 'Belum ada job.'}</b></div>{/if}
  </div>
</section>

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} bind:open={reportOpen} title={selected ? `Detail ${selected.kind.replaceAll('_',' ')}` : 'Detail job'} size="xl" classes={{body:'!p-0'}}>
  {#if selected}<div class="flex max-h-[78dvh] min-h-0 flex-col">
    <div class="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--line)] bg-[var(--brand-soft)] px-4 py-3"><div><div class="flex flex-wrap gap-2"><span class={`badge ${selected.status}`}>{isLite ? liteStatusLabel(selected.status) : selected.status}</span><span class="muted text-sm">{selected.profile} · {selected.worker}</span>{#if selected.kind==='storage_upload'}<span class="badge">{selected.payload?.provider || 'telegram'}</span><span class="muted text-sm">{selected.payload?.provider==='rclone'?`Tujuan rclone: ${selected.payload?.rclone_destination || 'root'}${selected.payload?.rclone_path?`/${selected.payload.rclone_path}`:''}`:`Tujuan Telegram: ${selected.payload?.destination_folder_path || 'My Drive'}`}</span><span class="muted text-sm">{selected.payload?.transfer_mode || 'copy'}</span>{/if}</div><p class="mt-2 font-mono text-xs">{selected.id}</p></div>{#if backupVerificationReport(selected)}<button class="button secondary" onclick={() => downloadBackupVerificationReport(selected!)}><Download size={15}/>Unduh JSON verifikasi</button>{/if}</div>
    <div class="min-h-0 flex-1 overflow-y-auto p-4 sm:p-5">
      {#if !isLite}<div class="mb-4 flex gap-1 overflow-x-auto rounded-xl bg-[var(--brand-soft)] p-1">
        <button class={`rounded-lg px-3 py-2 text-sm font-bold ${detailTab === 'summary' ? 'bg-[var(--panel-strong)] shadow-sm' : 'muted'}`} onclick={() => detailTab = 'summary'}>Ringkasan</button>
        <button class={`rounded-lg px-3 py-2 text-sm font-bold ${detailTab === 'milestones' ? 'bg-[var(--panel-strong)] shadow-sm' : 'muted'}`} onclick={() => detailTab = 'milestones'}>Milestone</button>
        <button class={`rounded-lg px-3 py-2 text-sm font-bold ${detailTab === 'raw' ? 'bg-[var(--panel-strong)] shadow-sm' : 'muted'}`} onclick={() => detailTab = 'raw'}>Raw JSON</button>
      </div>{/if}
      {#if isLite || detailTab === 'summary'}
        {@const utilityResult = selected.result?.value || selected.result || {}}
        {#if selected.kind === 'utility'}
          {@const folders = utilityFolders(selected)}
          {@const selectedCpuMode = utilityCpuMode(selected)}
          <section class="record-card mb-4" aria-label="Ringkasan Utility">
            <div class="flex flex-wrap items-center gap-2">
              <h3 class="font-bold">{utilityOperationLabel(selected)}</h3>
              {#if selectedCpuMode}<span class={utilityCpuModeBadgeClass(selectedCpuMode)} title="Mode CPU">{utilityCpuModeLabel(selectedCpuMode)}</span>{/if}
            </div>
            <p class="muted mt-1 text-sm">{utilityHistorySummary(selected)}</p>
            {#if folders.length}
              <div class="mt-3">
                <h4 class="muted text-xs font-bold uppercase tracking-wide">Folder yang dipilih</h4>
                <ul class="mt-1 space-y-1">
                  {#each folders as folder}<li class="break-all font-mono text-xs">{folder}</li>{/each}
                </ul>
              </div>
            {/if}
          </section>
        {/if}
        {#if selected.kind === 'utility' && selected.payload?.utility === 'extract' && Array.isArray(utilityResult.archive_results)}
          <section class="record-card mb-4">
            <h3 class="font-bold">Hasil Extract per arsip</h3>
            <p class="muted mt-1 text-sm">{utilityResult.summary?.archives_succeeded || 0} berhasil · {utilityResult.summary?.archives_failed || 0} gagal</p>
            <div class="mt-2 space-y-2">
              {#each utilityResult.archive_results as item, index (`${item.folder || ''}:${item.path || item.name || index}`)}
                <article class="rounded-lg border border-[var(--line)] p-3">
                  <div class="flex flex-wrap items-center gap-2">
                    <b class="break-all text-sm">{item.name || `Arsip ${index + 1}`}</b>
                    <span class={`badge ${item.status === 'succeeded' ? 'succeeded' : 'failed'}`}>{item.status === 'succeeded' ? 'Berhasil' : 'Gagal'}</span>
                    <span class="muted text-xs">{item.pass === 'retry' ? 'Retry pool' : 'Password awal'} · {item.attempt_count || 0} percobaan</span>
                    {#if item.cleanup_status === 'failed'}<span class="text-xs font-semibold text-amber-700">Hasil diekstrak, arsip sumber belum terhapus</span>{/if}
                  </div>
                  {#if item.error}<p class="mt-1 break-words text-sm text-rose-700">{item.error}</p>{/if}
                </article>
              {/each}
            </div>
          </section>
        {/if}
        {#if selected.kind === 'utility' && selected.payload?.utility === 'flatten' && selected.payload?.flatten_action === 'preview' && Array.isArray(utilityResult.details)}
          <section class="record-card mb-4">
            <h3 class="font-bold">Preview Flatten tersimpan</h3>
            <p class="muted mt-1 text-sm">{utilityResult.summary?.moves || 0} operasi · {utilityResult.summary?.replaced || 0} file diganti · {utilityResult.summary?.suffixed || 0} file diberi suffix · {utilityResult.summary?.deleted || 0} folder kosong dihapus · {utilityResult.summary?.skipped || 0} dilewati</p>
            {#each utilityResult.details as detail}
              <article class="mt-3 rounded-lg border border-[var(--line)] p-3">
                <h4 class="break-all font-mono text-xs font-bold">{detail.folder}</h4>
                {#each detail.flatten_preview?.passes || [] as pass}
                  <p class="muted mt-2 text-xs font-semibold">Putaran {pass.index}</p>
                  <ul class="mt-1 space-y-1 text-sm">
                    {#each pass.actions || [] as action, index (`${pass.index}:${index}`)}
                      <li>{action.type === 'delete_empty' ? `Hapus folder kosong: ${action.folder}` : action.type === 'move' ? `Pindah ${action.source} → ${action.destination}${action.collision_reason === 'different_size' ? ' · ukuran berbeda, file disimpan dengan suffix' : action.collision ? ' · nama bentrok, path diberi suffix' : ''}` : action.type === 'replace' ? `Ganti ${action.destination} dengan ${action.source} (ukuran sama)` : action.type === 'merge' ? `Gabungkan ${action.source} ke ${action.destination}${action.merge_summary ? ` · ${action.merge_summary.added} ditambahkan, ${action.merge_summary.replaced} diganti, ${action.merge_summary.suffixed} diberi suffix` : ''}` : `Lewati ${action.folder} (${action.item_count} item)`}</li>
                    {/each}
                  </ul>
                {/each}
              </article>
            {/each}
          </section>
        {/if}
        {#if selected.kind === 'utility' && ['video_convert', 'image_compress', 'media_pipeline'].includes(String(selected.payload?.utility || '')) && Array.isArray(utilityResult.details)}
          <section class="record-card mb-4" aria-label="Hasil konversi media per file">
            <h3 class="font-bold">Hasil konversi media per file</h3>
            <p class="muted mt-1 text-sm">{utilityResult.summary?.files_succeeded || 0} berhasil · {utilityResult.summary?.files_failed || 0} gagal · {utilityResult.summary?.files_skipped || 0} dilewati</p>
            <div class="mt-2 space-y-2">
              {#each utilityResult.details as item, index (`${item.file || 'file'}:${index}`)}
                <article class="rounded-lg border border-[var(--line)] p-3">
                  <div class="flex flex-wrap items-center gap-2">
                    <b class="break-all text-sm">{String(item.file || `File ${index + 1}`).split('/').pop()}</b>
                    <span class={`badge ${item.status === 'succeeded' ? 'succeeded' : item.status === 'skipped' ? 'skipped' : 'failed'}`}>{item.status === 'succeeded' ? 'Berhasil' : item.status === 'skipped' ? 'Dilewati' : 'Gagal'}</span>
                    {#if typeof item.estimated_savings_percent === 'number'}<span class="muted text-xs">Perkiraan hemat {item.estimated_savings_percent.toFixed(1)}% · ambang {item.minimum_estimated_savings_percent ?? 40}%</span>{/if}
                  </div>
                  {#if item.reason}<p class="muted mt-1 break-words text-sm">{item.reason}</p>{/if}
                  {#if item.error}<p class="mt-1 break-words text-sm text-rose-700">{item.error}</p>{/if}
                </article>
              {/each}
            </div>
          </section>
        {/if}
        {#if selected.kind === 'chat_send' && Array.isArray(utilityResult.items)}
          <section class="record-card mb-4" aria-label="Hasil kirim ke chat per file">
            <h3 class="font-bold">Hasil Kirim ke Chat per file</h3>
            <p class="muted mt-1 text-sm">{utilityResult.succeeded || 0} terkirim · {utilityResult.failed || 0} gagal · {utilityResult.ambiguous || 0} belum terkonfirmasi</p>
            <div class="mt-2 space-y-2">
              {#each utilityResult.items as item, index (`${item.path || item.name || 'file'}:${index}`)}
                <article class="rounded-lg border border-[var(--line)] p-3">
                  <div class="flex flex-wrap items-center gap-2">
                    <b class="break-all text-sm">{item.name || item.path || `File ${index + 1}`}</b>
                    <span class="badge {item.status === 'succeeded' ? 'succeeded' : item.status === 'failed' ? 'failed' : 'queued'}">{item.status === 'succeeded' ? 'Terkirim' : item.status === 'ambiguous' ? 'Belum pasti' : item.status === 'cancelled' ? 'Dibatalkan' : 'Gagal'}</span>
                    {#if item.profile}<span class="muted text-xs">Profil {item.profile}</span>{/if}
                    {#if item.retryable}<span class="text-xs font-semibold text-amber-700">Aman untuk Retry</span>{/if}
                    {#if item.cleanup_status}<span class={`text-xs font-semibold ${item.cleanup_status === 'deleted' ? 'text-emerald-700' : 'text-amber-700'}`}>Sumber: {item.cleanup_status}</span>{/if}
                  </div>
                  <small class="muted mt-1 block break-all">{item.path}</small>
                  {#if item.error_code}<small class="mt-1 block text-rose-700 dark:text-rose-300">{item.error_code}</small>{/if}
                  {#if item.attempts?.length > 1}
                    <details class="mt-2"><summary class="muted cursor-pointer text-xs">Percobaan profil ({item.attempts.length})</summary><ul class="mt-1 space-y-1 text-xs">{#each item.attempts as attempt}<li>{attempt.profile} · {attempt.status}{#if attempt.error_code} · {attempt.error_code}{/if}</li>{/each}</ul></details>
                  {/if}
                </article>
              {/each}
            </div>
          </section>
        {/if}
        {#if selected.kind === 'storage_upload' && Array.isArray(selected.result?.value?.items || selected.result?.items)}
          {@const storageItems = selected.result?.value?.items || selected.result?.items || []}
          <section class="record-card mb-4">
            <h3 class="font-bold">Hasil per file</h3>
            <div class="mt-2 space-y-2">
              {#each storageItems as item, index (item.path || index)}
                {@const itemKey = `${selected.id}:${index}`}
                {@const activeReconcile = activeStorageReconciliation(selected)}
                {@const itemReconcile = storageItemReconciliation(selected, index)}
                <article class="rounded-lg border border-[var(--line)] p-3">
                  <div class="flex flex-wrap items-center gap-2">
                    <b class="break-all text-sm">{item.name || item.path || `File ${index + 1}`}</b>
                    <span class={`badge ${item.status === 'succeeded' ? 'succeeded' : item.status === 'skipped' ? 'skipped' : item.status === 'needs_reconciliation' || item.status === 'failed' ? 'failed' : 'queued'}`}>{storageStatusLabel(item.status || 'unknown')}</span>
                    {#if item.upload_status}<span class="muted text-xs">Upload: {storageStatusLabel(item.upload_status)}</span>{/if}
                    {#if item.cleanup_status && item.cleanup_status!=='not_requested'}<span class={`text-xs font-semibold ${item.cleanup_status==='deleted'?'text-emerald-700':'text-amber-700'}`}>Sumber: {storageStatusLabel(item.cleanup_status)}</span>{/if}
                    {#if item.profile}<span class="muted text-xs">Upload {item.profile}</span>{/if}
                    <span class="muted text-xs">Percobaan {item.attempt || 0}</span>
                    {#if item.retryable}<span class="text-xs font-semibold text-amber-700">Bisa diulang dengan aman</span>{/if}
                  </div>
                  {#if item.error}<p class="mt-1 break-words text-sm text-rose-700">{item.error}</p>{:else if item.reason}<p class="mt-1 break-words text-sm muted">{item.reason}</p>{/if}
                  {#if item.attempts?.length}
                    <details class="mt-2">
                      <summary class="muted cursor-pointer text-xs">Riwayat percobaan ({item.attempts.length})</summary>
                      <ul class="mt-1 space-y-1 text-xs">
                        {#each item.attempts as attempt}
                          <li>{attempt.attempt} · {attempt.profile || 'tanpa lane'} · {attempt.status}{#if attempt.error_code} · {attempt.error_code}{/if}</li>
                        {/each}
                      </ul>
                    </details>
                  {/if}
                  {#if item.status === 'retrying'}
                    <div class="mt-3">
                      <button class="button secondary" disabled>
                        <RefreshCw size={15} class="animate-spin"/>Retry berjalan
                      </button>
                    </div>
                  {:else if item.status === 'needs_reconciliation' && ['failed','cancelled'].includes(selected.status)}
                    <div class="mt-3">
                      <button class="button secondary" onclick={() => reconcileStorageItem(selected!, index)} disabled={Boolean(reconcilingStorageItems[itemKey] || activeReconcile)}>
                        <RefreshCw size={15} class={reconcilingStorageItems[itemKey] || itemReconcile ? 'animate-spin' : ''}/>
                        {#if reconcilingStorageItems[itemKey] || itemReconcile}Memverifikasi…{:else if activeReconcile}Verifikasi lain berjalan{:else}Verifikasi file{/if}
                      </button>
                    </div>
                  {:else if item.status === 'failed' && item.retryable === true && storageItemConfirmedMissing(item) && ['failed','cancelled'].includes(selected.status)}
                    <div class="mt-3">
                      <button class="button secondary" onclick={() => retryStorageItem(selected!, index)} disabled={Boolean(retryingStorageItems[itemKey])}>
                        <RefreshCw size={15} class={retryingStorageItems[itemKey] ? 'animate-spin' : ''}/>
                        {retryingStorageItems[itemKey] ? 'Mengirim ulang…' : 'Retry file'}
                      </button>
                    </div>
                  {/if}
                </article>
              {/each}
            </div>
          </section>
        {/if}
        {#if selected.kind === 'storage_download' && Array.isArray(selected.result?.value?.items || selected.result?.items)}
          {@const downloadResult = selected.result?.value || selected.result || {}}
          {@const downloadItems = downloadResult.items || []}
          <section class="record-card mb-4" aria-label="Hasil download per file">
            <h3 class="font-bold">Hasil download per file</h3>
            <p class="muted mt-1 text-sm">{downloadResult.succeeded || 0} berhasil · {downloadResult.failed || 0} gagal · {downloadResult.cancelled_items || 0} dibatalkan · {downloadResult.public_links_failed || 0} link gagal</p>
            <div class="mt-2 space-y-2">
              {#each downloadItems as item, index (`${item.relative_path || item.name || 'file'}:${index}`)}
                <article class="rounded-lg border border-[var(--line)] p-3">
                  <div class="flex flex-wrap items-center gap-2">
                    <b class="break-all text-sm">{item.name || `File ${index + 1}`}</b>
                    <span class={`badge ${item.download_status === 'succeeded' ? 'succeeded' : item.download_status === 'cancelled' ? 'queued' : 'failed'}`}>{item.download_status === 'succeeded' ? 'Download berhasil' : item.download_status === 'cancelled' ? 'Dibatalkan' : 'Download gagal'}</span>
                    {#if item.link_status === 'succeeded'}<span class="text-xs font-semibold text-emerald-700">Link siap</span>
                    {:else if item.link_status === 'failed'}<span class="text-xs font-semibold text-rose-700">Link gagal dibuat</span>
                    {:else if item.link_status === 'not_created'}<span class="muted text-xs">Link tidak dibuat</span>
                    {:else if item.link_status === 'not_requested'}<span class="muted text-xs">Tanpa link publik</span>{/if}
                  </div>
                  {#if item.relative_path && item.relative_path !== item.name}<p class="muted mt-1 break-all text-xs">{item.relative_path}</p>{/if}
                  {#if item.public_url}<a class="mt-1 block break-all text-sm text-violet-700 underline dark:text-violet-300" href={item.public_url} target="_blank" rel="noopener noreferrer">{item.public_url}</a>{/if}
                  {#if item.error}<p class="mt-1 break-words text-sm text-rose-700">{item.error}</p>{/if}
                </article>
              {/each}
            </div>
          </section>
        {/if}
        {#if selected.kind === 'storage_rclone_manage' && Array.isArray(selected.result?.value?.items || selected.result?.items)}
          {@const manageResult = selected.result?.value || selected.result || {}}
          {@const manageItems = manageResult.items || []}
          <section class="record-card mb-4" aria-label="Hasil operasi rclone">
            <h3 class="font-bold">Hasil {selected.payload?.action || 'operasi'} rclone</h3>
            <p class="muted mt-1 text-sm">{manageResult.succeeded || 0} berhasil · {manageResult.failed || 0} gagal · {manageResult.skipped || 0} dilewati</p>
            <div class="mt-2 space-y-2">
              {#each manageItems as item, index (`${item.path || 'item'}:${index}`)}
                <article class="rounded-lg border border-[var(--line)] p-3">
                  <div class="flex flex-wrap items-center gap-2">
                    <b class="break-all text-sm">{item.path || `Item ${index + 1}`}</b>
                    <span class={`badge ${item.status === 'succeeded' ? 'succeeded' : item.status === 'cancelled' ? 'queued' : 'failed'}`}>{storageStatusLabel(item.status || 'unknown')}</span>
                    {#if item.target_path}<span class="muted break-all text-xs">Tujuan: {item.target_path}</span>{/if}
                    {#if item.cleanup_status && item.cleanup_status!=='not_requested'}<span class={`text-xs font-semibold ${item.cleanup_status==='deleted'?'text-emerald-700':'text-amber-700'}`}>Sumber: {storageStatusLabel(item.cleanup_status)}</span>{/if}
                  </div>
                  {#if item.error}<p class="mt-1 break-words text-sm text-rose-700">{item.error}</p>{/if}
                  {#if item.error_code}<p class="muted mt-1 text-xs">{item.error_code}</p>{/if}
                </article>
              {/each}
            </div>
          </section>
        {/if}
        {#if selected.kind === 'storage_reconcile' && Array.isArray(selected.result?.value?.items || selected.result?.items)}
          {@const reconciliationItems = selected.result?.value?.items || selected.result?.items || []}
          <section class="record-card mb-4">
            <h3 class="font-bold">Hasil verifikasi tujuan</h3>
            <p class="muted mt-1 text-sm">Job sumber: #{String(selected.payload?.source_job_id || '').slice(0, 8)} · tidak menampilkan caption atau path lokal.</p>
            <div class="mt-2 space-y-2">
              {#each reconciliationItems as item, index (item.index ?? index)}
                <article class="rounded-lg border border-[var(--line)] p-3">
                  <div class="flex flex-wrap items-center gap-2">
                    <b class="break-all text-sm">{item.name || `File ${index + 1}`}</b>
                    <span class={`badge ${item.status === 'succeeded' ? 'succeeded' : item.status === 'needs_reconciliation' ? 'failed' : 'queued'}`}>{item.status || 'unknown'}</span>
                    {#if item.profile}<span class="muted text-xs">Upload {item.profile}</span>{/if}
                    <span class="muted text-xs">{(selected.payload?.provider || selected.result?.value?.provider) === 'rclone' ? 'Path dan ukuran cocok' : 'Caption cocok'}: {item.match_count || 0}</span>
                    {#if item.retryable}<span class="text-xs font-semibold text-amber-700">Aman untuk Retry</span>{/if}
                  </div>
                  {#if item.error}<p class="mt-1 break-words text-sm text-rose-700">{item.error}</p>{/if}
                </article>
              {/each}
            </div>
          </section>
        {/if}
        {#if !isLite && active(selected) && selectedProgress}
          <div class="mb-4 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3.5 sm:p-4">
            <div class="mb-2 flex justify-between gap-2 text-xs">
              <b>Progress ({phaseLabel(selectedProgress.phase)})</b>
              <span class="font-mono">{selectedProgress.overall.current ?? 0}{selectedProgress.overall.total ? ` / ${selectedProgress.overall.total}` : ''} ({selectedProgress.overall.percent !== undefined ? `${selectedProgress.overall.percent.toFixed(1)}%` : selectedProgress.item.percent !== undefined ? `${selectedProgress.item.percent.toFixed(1)}%` : '...'})</span>
            </div>
            <div class={`progress-track !h-2.5 ${selectedProgress.indeterminate ? 'indeterminate' : ''}`}>
              <div class="progress-fill" style={`width:${selectedProgress.overall.percent ?? selectedProgress.item.percent ?? 0}%`}></div>
            </div>
          </div>
        {/if}
        <div class="grid gap-3 sm:grid-cols-2"><div class="record-card sm:col-span-2"><p class="muted text-xs font-bold uppercase">Pesan akhir</p><p class="mt-1 font-semibold">{isLite ? liteJobMessage(selected) : jobMessage(selected)}</p></div><div class="record-card"><p class="muted text-xs font-bold uppercase">Mulai</p><p class="mt-1 break-words text-sm font-semibold">{formatDate(selected.started_at || selected.created_at)}</p></div><div class="record-card"><p class="muted text-xs font-bold uppercase">Selesai</p><p class="mt-1 break-words text-sm font-semibold">{selected.finished_at ? formatDate(selected.finished_at) : 'Masih berjalan'}</p></div>{#if selected.export_start_id || selected.export_end_id}<div class="record-card"><p class="muted text-xs font-bold uppercase">Rentang message ID</p><p class="mt-1 break-words text-sm font-semibold">{selected.export_start_id || '?'} – {selected.export_end_id || '?'}</p></div>{/if}{#if !isLite && selected.progress?.staging_path && !selected.progress?.staging_cleaned}<div class="record-card border-amber-200 bg-amber-50 sm:col-span-2 dark:border-amber-900 dark:bg-amber-950"><p class="muted text-xs font-bold uppercase">Staging untuk diagnosis/retry</p><p class="mt-1 break-all font-mono text-xs font-semibold">{selected.progress.staging_path}</p></div>{/if}{#each reportResultEntries(selected) as [key,value]}<div class="record-card"><p class="muted text-xs font-bold uppercase">{key.replaceAll('_',' ')}</p><p class="mt-1 break-words text-sm font-semibold">{value}</p></div>{/each}{#if selected.error}<div class="record-card border-rose-200 bg-rose-50 sm:col-span-2 dark:border-rose-900 dark:bg-rose-950"><b class="text-rose-600">Error</b><p class="mt-1 break-words text-sm">{textValue(selected.error?.message || selected.error)}</p></div>{/if}</div>
      {:else if !isLite && detailTab === 'milestones'}
        <div class="space-y-2">{#each milestones as event}<article class="record-card"><div class="flex flex-wrap justify-between gap-2"><div><span class={`badge ${event.status}`}>{event.status}</span><b class="ml-2 text-sm">{event.event_type.replaceAll('_',' ')}</b></div><small class="muted">#{event.sequence} · {formatDate(event.created_at)}</small></div>{#if event.event_type === 'command.started' || event.event_type === 'command.completed'}<p class="mt-2 break-all font-mono text-xs">$ {(event.result?.command || []).join(' ')}</p>{#if event.event_type === 'command.started'}<p class="muted mt-2 text-sm">Command dikirim, menunggu hasil...</p>{:else}{#if event.result?.output_tail?.length}<pre class="terminal mt-2 max-h-48 overflow-auto whitespace-pre-wrap p-3 text-xs">{event.result.output_tail.join('\n')}</pre>{/if}<p class="muted mt-2 text-xs">exit {event.result?.returncode ?? '?'} · {event.result?.duration_seconds ?? 0}s{event.result?.output_truncated ? ' · output lama dipangkas' : ''}</p>{/if}{:else}<p class="muted mt-2 text-sm">{event.progress?.message || event.error?.message || event.result?.status || 'Milestone tercatat.'}</p>{/if}</article>{:else}<p class="muted py-8 text-center">Belum ada milestone.</p>{/each}</div>
      {:else}
        <div class="mb-2 flex justify-end"><button class="button secondary" onclick={() => copy(JSON.stringify({job:selected,events}, null, 2))}><Copy size={14}/>Salin</button></div><pre class="terminal max-h-[48dvh] overflow-auto p-4 text-xs">{JSON.stringify({job:selected,events}, null, 2)}</pre>
      {/if}
    </div>
    {#if active(selected)}<div class="shrink-0 border-t border-[var(--line)] p-3 text-right"><button class="button danger" onclick={() => requestTerminate('one', selected!)}><XCircle size={15}/>Terminate job</button></div>{/if}
  </div>{/if}
</Modal>

{#if !isLite}<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} bind:open={logOpen} title={selected ? `Log ${selected.id.slice(0,12)}` : 'Log job'} size="xl" classes={{body:'!p-0'}}>
  {#if selected}<div class="flex h-[78dvh] min-h-0 flex-col bg-[#080d19] text-slate-100">
    <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-700 px-4 py-3"><div><b>{displayLogLines.length} baris</b>{#if liveLog?.log?.truncated || latestSnapshot?.result?.log?.truncated}<span class="ml-2 text-xs text-amber-300">log lama dipangkas · terbaru di atas</span>{/if}</div><div class="flex gap-2"><button class="button secondary !border-slate-600 !bg-slate-800 !text-white" onclick={loadEvents} disabled={loadingEvents}><RefreshCw class={loadingEvents ? 'animate-spin' : ''} size={15}/>Refresh</button><button class="button secondary !border-slate-600 !bg-slate-800 !text-white" onclick={() => copy(displayLogLines.join('\n'))}><Copy size={15}/>Copy</button></div></div>
    {#if selectedProgress}<div class="grid shrink-0 gap-2 border-b border-slate-700 bg-slate-900/80 p-3 text-xs sm:grid-cols-4">
      <div class="rounded-lg border border-slate-700 p-2"><span class="text-slate-400">JSON</span><b class="mt-1 block truncate text-white">{selectedProgress.batch.name || 'Menunggu JSON'}</b><span class="text-violet-300">{selectedProgress.batch.index ? `${selectedProgress.batch.index}/${selectedProgress.batch.total || '?'}` : '-'}</span></div>
      <div class="rounded-lg border border-slate-700 p-2"><span class="text-slate-400">File aktif</span><b class="mt-1 block truncate text-white">{selectedProgress.item.name || 'Menunggu media'}</b><span class="text-sky-300">{selectedProgress.item.index ? `${selectedProgress.item.index}/${selectedProgress.item.total || '?'}` : '-'}</span></div>
      <div class="rounded-lg border border-slate-700 p-2"><span class="text-slate-400">Speed</span><b class="mt-1 block text-white">{selectedProgress.transfer.speed_bps ? `${formatBytes(selectedProgress.transfer.speed_bps)}/dtk` : 'Menghitung...'}</b></div>
      <div class="rounded-lg border border-slate-700 p-2"><span class="text-slate-400">ETA</span><b class="mt-1 block text-white">{selectedProgress.transfer.eta_seconds !== undefined ? formatDuration(selectedProgress.transfer.eta_seconds) : 'Menghitung...'}</b></div>
    </div>{/if}
    <pre class="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-words p-4 font-mono text-xs leading-6 text-emerald-200">{displayLogLines.join('\n') || 'Snapshot log belum tersedia. Tekan Refresh untuk mencoba lagi.'}</pre>
  </div>{/if}
</Modal>{/if}

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} bind:open={confirmOpen} title={confirmTarget === 'all' ? 'Terminate semua job aktif?' : 'Terminate job ini?'} size="sm" permanent>
  <div class="flex gap-3"><AlertTriangle class="shrink-0 text-rose-600" size={23}/><p>Sinyal seperti Ctrl+C akan dikirim. Proses dapat membutuhkan beberapa saat untuk mengirim status terakhir.</p></div><div class="mt-5 flex justify-end gap-2"><button class="button secondary" onclick={() => confirmOpen = false}>Batal</button><button class="button danger" onclick={terminate}>Terminate</button></div>
</Modal>
<Toast bind:toastStatus={toastOpen} position="bottom-right" color="primary">{toastMessage}</Toast>
