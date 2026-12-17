<script lang="ts">
  import { onMount } from 'svelte';
  import { Modal, Toast } from 'flowbite-svelte';
  import { modalMotion } from '$lib/motion';
  import { AlertTriangle, ClipboardList, Copy, Download, FileText, RefreshCw, SquareTerminal, XCircle } from '@lucide/svelte';
  import { api, post, type ApiError } from '$lib/api';
  import { gatewayMode } from '$lib/gateway-mode.svelte';
  import { computePollDelayMs, jobMonitor } from '$lib/job-monitor.svelte';
  import { formatBytes, formatDate, jobMessage, textValue } from '$lib/presentation';
  import { formatDuration, isMediaUtilityJob, normalizeJobProgress, phaseLabel, utilityCpuMode, utilityCpuModeBadgeClass, utilityCpuModeLabel } from '$lib/job-progress';
  import { operatorTdlLogText } from '$lib/tdl-lanes';
  import {
    cleanWorkerLogLines,
    extractErrorLogExcerpt,
    extractFailedItems,
    extractJobSummaryFacts,
    extractPublicLinks,
    storageStatusLabel,
    type ErrorLogExcerpt
  } from '$lib/job-detail';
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
  let detailTab = $state<'summary'|'milestones'>('summary');
  let loadingEvents = $state(false);
  let liveLog = $state<Record<string, any> | null>(null);
  let toastOpen = $state(false);
  let toastMessage = $state('');
  let retrying = $state<Record<string, boolean>>({});
  let retryingStorageItems = $state<Record<string, boolean>>({});
  let reconciling = $state<Record<string, boolean>>({});
  type ArchiveLinkState = {
    available: boolean;
    file_count: number;
    link: { id: string; url: string; file_name: string; expires_at?: string | null } | null;
    loading?: boolean;
    checked?: boolean;
    error?: string;
  };
  let archiveLinks = $state<Record<string, ArchiveLinkState>>({});

  function isSingleJsonDownloadJob(job: Job): boolean {
    if (job.kind !== 'download' || job.status !== 'succeeded') return false;
    const keys = job.payload?.artifact_keys;
    return Array.isArray(keys) && keys.length === 1 && Boolean(String(keys[0] || '').trim());
  }

  function setArchiveLink(jobId: string, patch: Partial<ArchiveLinkState>) {
    const prev = archiveLinks[jobId];
    archiveLinks = {
      ...archiveLinks,
      [jobId]: {
        available: prev?.available ?? true,
        file_count: prev?.file_count ?? 0,
        link: prev?.link ?? null,
        loading: prev?.loading ?? false,
        checked: prev?.checked ?? false,
        ...patch,
      },
    };
  }

  async function checkDownloadArchiveLink(job: Job) {
    if (!isSingleJsonDownloadJob(job)) return;
    try {
      const res = await api<{ ok: boolean; data: { available: boolean; file_count: number; link: ArchiveLinkState['link'] } }>(
        `/jobs/${encodeURIComponent(job.id)}/download-link`,
        { quiet: true },
      );
      setArchiveLink(job.id, {
        available: Boolean(res.data?.available),
        file_count: Number(res.data?.file_count || 0),
        link: res.data?.link ?? null,
        loading: false,
        checked: true,
        error: undefined,
      });
    } catch {
      // Passive status check should never interrupt opening the job report.
    }
  }

  async function createDownloadArchiveLink(job: Job) {
    setArchiveLink(job.id, { loading: true, error: undefined });
    try {
      const res = await api<{ ok: boolean; data: { available: boolean; file_count: number; link: ArchiveLinkState['link'] } }>(
        `/jobs/${encodeURIComponent(job.id)}/download-link`,
        { method: 'POST' },
      );
      setArchiveLink(job.id, {
        available: Boolean(res.data?.available),
        file_count: Number(res.data?.file_count || 0),
        link: res.data?.link ?? null,
        loading: false,
        checked: true,
      });
    } catch (cause) {
      const apiErr = cause as ApiError;
      const msg = cause instanceof Error ? cause.message : 'Gagal membuat link download.';
      const unavailable = apiErr?.status === 404 || apiErr?.code === 'DOWNLOAD_ARCHIVE_UNAVAILABLE';
      setArchiveLink(job.id, {
        available: unavailable ? false : archiveLinks[job.id]?.available ?? true,
        file_count: unavailable ? 0 : archiveLinks[job.id]?.file_count ?? 0,
        link: unavailable ? null : archiveLinks[job.id]?.link ?? null,
        loading: false,
        checked: unavailable ? true : archiveLinks[job.id]?.checked ?? false,
        error: msg,
      });
      if (!unavailable) error = msg;
    }
  }

  async function deleteDownloadArchiveLink(job: Job, linkId: string) {
    setArchiveLink(job.id, { loading: true, checked: true, error: undefined });
    try {
      await api(`/jobs/${encodeURIComponent(job.id)}/download-link/${encodeURIComponent(linkId)}`, { method: 'DELETE' });
      setArchiveLink(job.id, { link: null, loading: false, checked: true });
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal menghapus link download.';
      setArchiveLink(job.id, { loading: false, checked: true });
    }
  }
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
  const HISTORY_PAGE_SIZE = 10;
  let historyPage = $state(0);
  let historyTotal = $state(0);
  let historyNextOffset = $state<number | null>(null);
  const historyTotalPages = $derived(Math.max(1, Math.ceil(historyTotal / HISTORY_PAGE_SIZE)));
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
    if (Array.isArray(result?.output_tail)) result.output_tail = cleanWorkerLogLines(result.output_tail);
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
  const selectedSummaryFacts = $derived(extractJobSummaryFacts(selected, { isLite }));
  const selectedFailedItems = $derived(extractFailedItems(selected));
  const selectedPublicLinks = $derived(extractPublicLinks(selected));
  const selectedFailedWithoutPublic = $derived(
    selectedFailedItems.filter((item) => !selectedPublicLinks.some((pub) => pub.raw === item.raw))
  );
  const selectedErrorLog = $derived<ErrorLogExcerpt>(
    isLite
      ? { source: 'none', title: '', lines: [], truncated: false }
      : extractErrorLogExcerpt(selected, events, liveLogLines, {
          logOrder: (liveLog?.log?.order || latestSnapshot?.result?.log?.order) === 'oldest_first' ? 'oldest_first' : 'newest_first'
        })
  );
  const selectedSafelinkUrl = $derived(
    selected?.kind === 'safelink_resolve'
      ? String(selected.result?.value?.destination_url || selected.result?.destination_url || '').trim()
      : ''
  );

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

  function storageItemConfirmedMissing(item: Job): boolean {
    return item?.reconciliation?.status === 'failed'
      && Number(item.reconciliation.match_count) === 0;
  }

  function storageItemRetryInProgress(job: Job): boolean {
    const result = job.result?.value || job.result;
    return Array.isArray(result?.items)
      && result.items.some((item: Job) => item?.status === 'retrying');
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

  function goToHistoryPage(nextPage: number) {
    historyPage = Math.max(0, nextPage);
    void load({ manual: true });
  }

  async function load({ scheduled = false, manual = false }: { scheduled?: boolean; manual?: boolean } = {}) {
    if (!scheduled) {
      stopPolling();
      idleStreak = 0;
    }
    const request = ++loadGeneration;
    const previousActiveIds = new Set(jobs.filter(active).map((job) => String(job.id)));
    try {
      const baseParams = new URLSearchParams({ scope, view: 'summary' });
      if (profile) baseParams.set('profile', profile);
      if (worker) baseParams.set('worker', worker);
      if (quickMode) baseParams.set('quick_mode', 'true');
      const applyKind = (target: URLSearchParams, overrideKind?: string) => {
        if (overrideKind) target.set('kind', overrideKind);
        else if (kind === 'storage_upload') target.set('kind', 'storage_upload,storage_reconcile');
        else if (kind) target.set('kind', kind);
      };

      const queryPaths: string[] = [];
      let historyQueryIndex = -1;

      if (view === 'active') {
        const activeParams = new URLSearchParams(baseParams);
        activeParams.set('limit', '30');
        activeParams.set('status', 'queued,dispatched,running,paused');
        applyKind(activeParams);
        queryPaths.push(`/jobs?${activeParams.toString()}`);
      } else if (view === 'history') {
        const histParams = new URLSearchParams(baseParams);
        histParams.set('limit', String(HISTORY_PAGE_SIZE));
        histParams.set('offset', String(historyPage * HISTORY_PAGE_SIZE));
        histParams.set('status', status || 'succeeded,failed,cancelled');
        applyKind(histParams);
        historyQueryIndex = queryPaths.length;
        queryPaths.push(`/jobs?${histParams.toString()}`);
        if (kind === 'storage_upload' && reportOpen && selected?.kind === 'storage_upload') {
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
      } else if (historyPage === 0) {
        const combinedParams = new URLSearchParams(baseParams);
        combinedParams.set('limit', '30');
        if (status) combinedParams.set('status', status);
        applyKind(combinedParams);
        historyQueryIndex = queryPaths.length;
        queryPaths.push(`/jobs?${combinedParams.toString()}`);
      } else {
        const activeParams = new URLSearchParams(baseParams);
        activeParams.set('limit', '30');
        activeParams.set('status', 'queued,dispatched,running,paused');
        applyKind(activeParams);
        queryPaths.push(`/jobs?${activeParams.toString()}`);

        const histParams = new URLSearchParams(baseParams);
        histParams.set('limit', String(HISTORY_PAGE_SIZE));
        histParams.set('offset', String(historyPage * HISTORY_PAGE_SIZE));
        histParams.set('status', status || 'succeeded,failed,cancelled');
        applyKind(histParams);
        historyQueryIndex = queryPaths.length;
        queryPaths.push(`/jobs?${histParams.toString()}`);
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
      if (request !== loadGeneration) return;
      const allNotModified = jobResponses.every((response) => response.notModified);
      if (historyQueryIndex >= 0) {
        const histResp = jobResponses[historyQueryIndex];
        if (histResp && (!histResp.notModified || !hasLoaded)) {
          const histItems = histResp.items || [];
          const activeInCombined = view === 'all' && historyPage === 0
            ? histItems.filter(active).length
            : 0;
          const rawTotal = typeof histResp.total === 'number'
            ? Math.max(0, histResp.total - activeInCombined)
            : histItems.filter((item) => !active(item)).length;
          historyTotal = rawTotal;
          historyNextOffset = histResp.next_offset ?? (rawTotal > (historyPage + 1) * HISTORY_PAGE_SIZE ? (historyPage + 1) * HISTORY_PAGE_SIZE : null);
          const totalPages = Math.max(1, Math.ceil(historyTotal / HISTORY_PAGE_SIZE));
          if (historyPage > 0 && historyPage >= totalPages) {
            historyPage = totalPages - 1;
            void load({ scheduled });
            return;
          }
        }
      }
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
        .slice(0, 40);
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
      const skipSnapshot = selected?.status === 'succeeded';
      const [job, eventResponse, snapshot] = await Promise.all([
        api<Job>(`/jobs/${jobId}`),
        api<{items:JobEvent[]}>(`/jobs/${jobId}/events?after_sequence=0`),
        skipSnapshot
          ? Promise.resolve(null)
          : api<Record<string, any>>(`/jobs/${jobId}/log-snapshot`).catch(() => null)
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
    if (isSingleJsonDownloadJob(job) && !archiveLinks[job.id]?.checked) {
      void checkDownloadArchiveLink(job);
    }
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
    const storageTransfer = job.kind === 'storage_transfer';
    const chatSend = job.kind === 'chat_send';
    const confirmation = storageTransfer
      ? 'Retry hanya mengulang leg tujuan atau cleanup sumber yang belum selesai tanpa menyalin ulang tujuan yang sudah selesai. Lanjutkan?'
      : storage
      ? 'Retry hanya mengirim file yang dipastikan belum diterima Telegram. File dengan hasil ambigu tidak ikut dikirim. Lanjutkan?'
      : chatSend ? 'Retry hanya mengirim file yang dipastikan gagal sebelum terkirim. File ambigu tidak akan diulang. Lanjutkan?'
      : tts ? 'Kirim ulang audio TTS ke chat tujuan?' : quick ? 'Jalankan ulang Quick Mode dari export awal?' : 'Jalankan ulang export dari awal?';
    if ((storage || storageTransfer || chatSend || job.status === 'succeeded') && !window.confirm(confirmation)) return;
    retrying = { ...retrying, [job.id]: true };
    try {
      await post(storageTransfer
        ? `/storage/transfer/jobs/${encodeURIComponent(job.id)}/retry`
        : chatSend
        ? `/chat-send/jobs/${encodeURIComponent(job.id)}/retry`
        : tts ? `/tts/jobs/${encodeURIComponent(job.id)}/retry` : `/jobs/${encodeURIComponent(job.id)}/retry`);
      toastMessage = storageTransfer
        ? 'Retry transfer Storage masuk antrean.'
        : job.status === 'succeeded'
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
  const cleanedLogLines = $derived(cleanWorkerLogLines(logLines));
  const displayLogLines = $derived([
    ...informativeEvents,
    ...(informativeEvents.length && cleanedLogLines.length ? ['──────── raw worker output ────────'] : []),
    ...cleanedLogLines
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
      historyPage = 0;
      historyTotal = 0;
      historyNextOffset = null;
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
    {#each (view === 'active' ? [] : historyJobs.slice(0, HISTORY_PAGE_SIZE)) as job (job.id)}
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
          {#if isSingleJsonDownloadJob(job)}
            {@const arc = archiveLinks[job.id]}
            {#if arc?.link}
              <a href={arc.link.url} target="_blank" rel="noopener" class="button secondary" title="Berlaku 1 jam (otomatis terhapus)"><Download size={15}/>Unduh ZIP</a>
              <button class="button secondary" onclick={() => void copy(arc.link!.url)} title="Salin link download"><Copy size={15}/>Salin</button>
              <button class="button secondary" onclick={() => deleteDownloadArchiveLink(job, arc.link!.id)} disabled={Boolean(arc.loading)} title="Hapus file ZIP sementara"><XCircle size={15}/>Hapus Link</button>
            {:else}
              <button class="button secondary" onclick={() => createDownloadArchiveLink(job)} disabled={Boolean(arc?.loading) || Boolean(arc?.checked && !arc?.available)} title={arc?.checked && !arc?.available ? 'Folder/file hasil download tidak lagi tersedia di worker' : 'Buat arsip ZIP sementara (otomatis terhapus dalam 1 jam)'}>
                <Download size={15}/>{arc?.loading ? 'Membuat ZIP...' : arc?.checked && !arc?.available ? 'File tidak tersedia' : 'Buat Link Download'}
              </button>
            {/if}
          {/if}
          {#if !isLite && job.status !== 'succeeded'}<button class="button secondary" onclick={() => openLog(job)}><SquareTerminal size={15}/>Log</button>{/if}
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
          {#if retryable && job.kind === 'storage_transfer' && ['failed','cancelled'].includes(job.status) && (job.retryable ?? job.result?.value?.retryable ?? job.result?.retryable)}
            <button class="button secondary" onclick={() => retry(job)} disabled={retrying[job.id]}><RefreshCw size={15} class={retrying[job.id] ? 'animate-spin' : ''}/>Retry leg belum selesai</button>
          {/if}
        </div>
      </article>
    {/each}
    {#if view !== 'active' && historyTotal > HISTORY_PAGE_SIZE}
      <div class="flex flex-wrap items-center justify-between gap-2 py-3 text-xs">
        <span class="muted">{historyTotal} item</span>
        <div class="flex items-center gap-2">
          <button
            type="button"
            class="button secondary !px-2.5 !py-1 text-xs"
            disabled={historyPage === 0}
            onclick={() => goToHistoryPage(historyPage - 1)}
          >
            Sebelumnya
          </button>
          <span class="font-semibold">Halaman {historyPage + 1} / {historyTotalPages}</span>
          <button
            type="button"
            class="button secondary !px-2.5 !py-1 text-xs"
            disabled={historyNextOffset === null && historyPage + 1 >= historyTotalPages}
            onclick={() => goToHistoryPage(historyPage + 1)}
          >
            Berikutnya
          </button>
        </div>
      </div>
    {/if}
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
      </div>{/if}
      {#if isLite || detailTab === 'summary'}
        {@const utilityResult = selected.result?.value || selected.result || {}}
        {#if selected.status === 'failed' || selected.status === 'cancelled' || selected.error}
          <section class="record-card mb-4 border-rose-200 bg-rose-50 dark:border-rose-900 dark:bg-rose-950" aria-label="Ringkasan error">
            <div class="flex flex-wrap items-center gap-2">
              <b class="text-rose-700 dark:text-rose-200">{selected.status === 'cancelled' ? 'Job dibatalkan' : 'Error'}</b>
              {#if selected.error?.code}<span class="rounded bg-rose-100 px-2 py-0.5 font-mono text-xs font-semibold text-rose-800 dark:bg-rose-900 dark:text-rose-100">{selected.error.code}</span>{/if}
            </div>
            <p class="mt-1 break-words text-sm">{textValue(selected.error?.message || selected.error || (selected.status === 'cancelled' ? 'Operasi dibatalkan sebelum selesai.' : jobMessage(selected)))}</p>
          </section>
        {/if}
        {#if selected.kind === 'storage_transfer'}
          {@const xfer = utilityResult || {}}
          {@const dests = Array.isArray(xfer.destinations) ? xfer.destinations : []}
          {@const legs = Array.isArray(xfer.legs) ? xfer.legs : []}
          {@const cleanups = Array.isArray(xfer.source_cleanup) ? xfer.source_cleanup : []}
          {@const syncPruned = Array.isArray(xfer.sync_pruned) ? xfer.sync_pruned : []}
          <section class="record-card mb-4 space-y-3" aria-label="Ringkasan Transfer Storage">
            <div class="flex flex-wrap items-center gap-2">
              <h3 class="font-bold">Transfer Storage ({String(xfer.mode || selected.payload?.mode || 'copy').toUpperCase()})</h3>
              {#if xfer.worker_pinned}<span class="badge">Worker pinned</span>{/if}
            </div>
            {#if dests.length}
              <div class="space-y-1.5">
                <h4 class="muted text-xs font-bold uppercase tracking-wide">Per Tujuan</h4>
                {#each dests as d (d.destination_id)}
                  <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] px-2.5 py-1.5 text-xs">
                    <span class="font-mono font-semibold">{d.label}</span>
                    <span>{d.succeeded} berhasil · {d.skipped_duplicate || 0} duplikat · {d.failed || 0} gagal{d.ambiguous ? ` · ${d.ambiguous} ambigu` : ''}{d.sync_deleted ? ` · ${d.sync_deleted} ekstra dihapus` : ''}{d.sync_prune_failed ? ` · ${d.sync_prune_failed} gagal hapus` : ''}</span>
                  </div>
                {/each}
              </div>
            {/if}
            {#if legs.length}
              <div class="space-y-1">
                <h4 class="muted text-xs font-bold uppercase tracking-wide">Detail per File & Tujuan ({legs.length})</h4>
                <div class="max-h-48 divide-y divide-[var(--line)] overflow-y-auto rounded-lg border border-[var(--line)] text-xs">
                  {#each legs as leg (leg.leg_key)}
                    <div class="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5">
                      <span class="min-w-0 flex-1 truncate font-mono">{leg.relative_path || leg.source_name} → {leg.destination_label}</span>
                      <span class={`badge ${leg.status === 'succeeded' || leg.status === 'skipped_duplicate' ? 'succeeded' : leg.status === 'ambiguous' ? 'paused' : 'failed'}`}>{leg.status}{leg.collision && leg.collision !== 'none' ? ` (${leg.collision})` : ''}{leg.fallback_used ? ' · fallback relay' : ''}</span>
                      {#if leg.error}<p class="w-full text-rose-700 dark:text-rose-300">{leg.error}</p>{/if}
                    </div>
                  {/each}
                </div>
              </div>
            {/if}
            {#if cleanups.length}
              <div class="space-y-1">
                <h4 class="muted text-xs font-bold uppercase tracking-wide">Pembersihan Sumber (Move)</h4>
                {#each cleanups as item (item.source_key)}
                  <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--line)] px-2.5 py-1.5 text-xs">
                    <span class="font-mono">{item.source_name || item.source_key}</span>
                    <span class={`badge ${item.status === 'deleted' ? 'succeeded' : item.status === 'retained' ? 'paused' : 'failed'}`}>{item.status}</span>
                    {#if item.error}<p class="w-full text-rose-700 dark:text-rose-300">{item.error}</p>{/if}
                  </div>
                {/each}
              </div>
            {/if}
            {#if syncPruned.length}
              <div class="space-y-1">
                <h4 class="muted text-xs font-bold uppercase tracking-wide">Pembersihan File Ekstra (Sync) ({syncPruned.length})</h4>
                <div class="max-h-40 divide-y divide-[var(--line)] overflow-y-auto rounded-lg border border-[var(--line)] text-xs">
                  {#each syncPruned as item, idx (`${item.destination_id}:${item.path}:${idx}`)}
                    <div class="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5">
                      <span class="min-w-0 flex-1 truncate font-mono">{item.path}</span>
                      <span class={`badge ${item.status === 'deleted' ? 'succeeded' : 'failed'}`}>{item.status}</span>
                      {#if item.error}<p class="w-full text-rose-700 dark:text-rose-300">{item.error}</p>{/if}
                    </div>
                  {/each}
                </div>
              </div>
            {/if}
          </section>
        {/if}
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
        <div class="mb-4 grid gap-3 sm:grid-cols-2">
          <div class="record-card sm:col-span-2"><p class="muted text-xs font-bold uppercase">Pesan akhir</p><p class="mt-1 font-semibold">{isLite ? liteJobMessage(selected) : jobMessage(selected)}</p></div>
          <div class="record-card"><p class="muted text-xs font-bold uppercase">Mulai</p><p class="mt-1 break-words text-sm font-semibold">{formatDate(selected.started_at || selected.created_at)}</p></div>
          <div class="record-card"><p class="muted text-xs font-bold uppercase">Selesai</p><p class="mt-1 break-words text-sm font-semibold">{selected.finished_at ? formatDate(selected.finished_at) : 'Masih berjalan'}</p></div>
          {#if selected.export_start_id || selected.export_end_id}<div class="record-card"><p class="muted text-xs font-bold uppercase">Rentang message ID</p><p class="mt-1 break-words text-sm font-semibold">{selected.export_start_id || '?'} – {selected.export_end_id || '?'}</p></div>{/if}
          {#if !isLite && selected.progress?.staging_path && !selected.progress?.staging_cleaned}<div class="record-card border-amber-200 bg-amber-50 sm:col-span-2 dark:border-amber-900 dark:bg-amber-950"><p class="muted text-xs font-bold uppercase">Staging untuk diagnosis/retry</p><p class="mt-1 break-all font-mono text-xs font-semibold">{selected.progress.staging_path}</p></div>{/if}
          {#each selectedSummaryFacts as fact (`${fact.label}:${fact.value}`)}
            <div class="record-card"><p class="muted text-xs font-bold uppercase">{fact.label}</p><p class={`mt-1 break-words text-sm font-semibold ${fact.mono ? 'font-mono text-xs' : ''}`}>{fact.value}</p></div>
          {/each}
        </div>
        {#if selectedSafelinkUrl}
          <section class="record-card mb-4" aria-label="Hasil Safelink">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h3 class="font-bold">URL tujuan teratasi</h3>
              <button class="button secondary" onclick={() => copy(selectedSafelinkUrl)}><Copy size={14}/>Salin</button>
            </div>
            <a class="mt-2 block break-all text-sm font-semibold text-violet-700 underline dark:text-violet-300" href={selectedSafelinkUrl} target="_blank" rel="noopener noreferrer">{selectedSafelinkUrl}</a>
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
        {#if selected.kind === 'storage_download' && (selectedPublicLinks.length || selectedFailedWithoutPublic.length)}
          {@const downloadResult = selected.result?.value || selected.result || {}}
          <section class="record-card mb-4" aria-label="Hasil download per file">
            <h3 class="font-bold">Hasil download per file</h3>
            <p class="muted mt-1 text-sm">{downloadResult.succeeded || 0} berhasil · {downloadResult.failed || 0} gagal · {downloadResult.cancelled_items || 0} dibatalkan · {downloadResult.public_links_failed || 0} link gagal</p>
            <div class="mt-2 space-y-2">
              {#each selectedPublicLinks as pub, index (`pub:${pub.relativePath || pub.name}:${index}`)}
                <article class="rounded-lg border border-[var(--line)] p-3">
                  <div class="flex flex-wrap items-center gap-2">
                    <b class="break-all text-sm">{pub.name}</b>
                    <span class={`badge ${pub.downloadStatus === 'succeeded' ? 'succeeded' : pub.downloadStatus === 'cancelled' ? 'queued' : 'failed'}`}>{pub.downloadStatus === 'succeeded' ? 'Download berhasil' : pub.downloadStatus === 'cancelled' ? 'Dibatalkan' : 'Download gagal'}</span>
                    {#if pub.linkStatus === 'succeeded'}<span class="text-xs font-semibold text-emerald-700">Link siap</span>
                    {:else if pub.linkStatus === 'failed'}<span class="text-xs font-semibold text-rose-700">Link gagal dibuat</span>{/if}
                  </div>
                  {#if pub.relativePath && pub.relativePath !== pub.name}<p class="muted mt-1 break-all text-xs">{pub.relativePath}</p>{/if}
                  <a class="mt-1 block break-all text-sm text-violet-700 underline dark:text-violet-300" href={pub.publicUrl} target="_blank" rel="noopener noreferrer">{pub.publicUrl}</a>
                  {#if pub.error}<p class="mt-1 break-words text-sm text-rose-700">{pub.error}</p>{/if}
                </article>
              {/each}
              {#each selectedFailedWithoutPublic as item, index (`fail:${item.path || item.name}:${index}`)}
                <article class="rounded-lg border border-[var(--line)] p-3">
                  <div class="flex flex-wrap items-center gap-2">
                    <b class="break-all text-sm">{item.name}</b>
                    <span class={`badge ${item.status === 'cancelled' ? 'queued' : 'failed'}`}>{item.statusLabel}</span>
                    {#each item.meta as chip}<span class="muted text-xs">{chip}</span>{/each}
                  </div>
                  {#if item.path && item.path !== item.name}<p class="muted mt-1 break-all text-xs">{item.path}</p>{/if}
                  {#if item.error}<p class="mt-1 break-words text-sm text-rose-700">{item.error}</p>{/if}
                </article>
              {/each}
            </div>
          </section>
        {/if}
        {#if selected.kind === 'storage_upload' && selectedFailedItems.length}
          <section class="record-card mb-4">
            <h3 class="font-bold">Hasil per file</h3>
            <div class="mt-2 space-y-2">
              {#each selectedFailedItems as entry (entry.path || entry.originalIndex || entry.name)}
                {@const index = entry.originalIndex ?? 0}
                {@const item = entry.raw}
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
        {#if !['storage_upload', 'storage_download', 'storage_reconcile'].includes(selected.kind) && selectedFailedItems.length}
          <section class="record-card mb-4" aria-label="Item gagal atau bermasalah">
            <h3 class="font-bold">File / item bermasalah ({selectedFailedItems.length})</h3>
            <div class="mt-2 space-y-2">
              {#each selectedFailedItems as entry, index (`${entry.folder || ''}:${entry.path || entry.name}:${index}`)}
                <article class="rounded-lg border border-[var(--line)] p-3">
                  <div class="flex flex-wrap items-center gap-2">
                    <b class="break-all text-sm">{entry.name}</b>
                    <span class={`badge ${entry.status === 'cancelled' ? 'queued' : 'failed'}`}>{entry.statusLabel}</span>
                    {#each entry.meta as chip}<span class="muted text-xs">{chip}</span>{/each}
                  </div>
                  {#if entry.path && entry.path !== entry.name}<p class="muted mt-1 break-all font-mono text-xs">{entry.path}</p>
                  {:else if entry.folder && entry.folder !== entry.name}<p class="muted mt-1 break-all font-mono text-xs">{entry.folder}</p>{/if}
                  {#if entry.errorCode}<p class="mt-1 text-xs font-semibold text-rose-700 dark:text-rose-300">{entry.errorCode}</p>{/if}
                  {#if entry.error}<p class="mt-1 break-words text-sm text-rose-700">{entry.error}</p>
                  {:else if entry.reason}<p class="muted mt-1 break-words text-sm">{entry.reason}</p>{/if}
                  {#if entry.raw?.attempts?.length > 1}
                    <details class="mt-2"><summary class="muted cursor-pointer text-xs">Percobaan ({entry.raw.attempts.length})</summary><ul class="mt-1 space-y-1 text-xs">{#each entry.raw.attempts as attempt}<li>{attempt.profile || attempt.attempt} · {attempt.status}{#if attempt.error_code} · {attempt.error_code}{/if}</li>{/each}</ul></details>
                  {/if}
                </article>
              {/each}
            </div>
          </section>
        {/if}
        {#if !isLite && (['failed', 'cancelled'].includes(selected.status) || Boolean(selected.error)) && selectedErrorLog.lines.length && (!loadingEvents || selectedErrorLog.source !== 'event')}
          <section class="record-card mb-4" aria-label="Cuplikan Log Error">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 class="font-bold">{selectedErrorLog.title || 'Cuplikan Log Error'}</h3>
                {#if selectedErrorLog.command || (selectedErrorLog.returncode !== undefined && selectedErrorLog.returncode !== null)}
                  <p class="muted mt-0.5 break-all font-mono text-xs">
                    {#if selectedErrorLog.command}$ {selectedErrorLog.command}{/if}
                    {#if selectedErrorLog.returncode !== undefined && selectedErrorLog.returncode !== null} · exit {selectedErrorLog.returncode}{/if}
                  </p>
                {/if}
              </div>
              <div class="flex flex-wrap gap-2">
                <button class="button secondary" onclick={() => copy(selectedErrorLog.lines.join('\n'))}><Copy size={14}/>Salin</button>
                <button class="button secondary" onclick={() => { reportOpen = false; logOpen = true; }}><SquareTerminal size={14}/>Buka Log Lengkap</button>
              </div>
            </div>
            <pre class="terminal mt-3 max-h-60 overflow-auto whitespace-pre-wrap break-words p-3 text-xs">{selectedErrorLog.lines.join('\n')}</pre>
          </section>
        {/if}
        {#if !isLite}
          <details class="mt-4 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3">
            <summary class="muted cursor-pointer text-xs font-bold">Raw JSON (Debug)</summary>
            <div class="mt-3">
              <div class="mb-2 flex justify-end"><button class="button secondary" onclick={() => copy(JSON.stringify({job:selected,events}, null, 2))}><Copy size={14}/>Salin</button></div>
              <pre class="terminal max-h-[48dvh] overflow-auto p-4 text-xs">{JSON.stringify({job:selected,events}, null, 2)}</pre>
            </div>
          </details>
        {/if}
      {:else if !isLite && detailTab === 'milestones'}
        <div class="space-y-2">{#each milestones as event}<article class="record-card"><div class="flex flex-wrap justify-between gap-2"><div><span class={`badge ${event.status}`}>{event.status}</span><b class="ml-2 text-sm">{event.event_type.replaceAll('_',' ')}</b></div><small class="muted">#{event.sequence} · {formatDate(event.created_at)}</small></div>{#if event.event_type === 'command.started' || event.event_type === 'command.completed'}<p class="mt-2 break-all font-mono text-xs">$ {(event.result?.command || []).join(' ')}</p>{#if event.event_type === 'command.started'}<p class="muted mt-2 text-sm">Command dikirim, menunggu hasil...</p>{:else}{#if event.result?.output_tail?.length}<pre class="terminal mt-2 max-h-48 overflow-auto whitespace-pre-wrap p-3 text-xs">{event.result.output_tail.join('\n')}</pre>{/if}<p class="muted mt-2 text-xs">exit {event.result?.returncode ?? '?'} · {event.result?.duration_seconds ?? 0}s{event.result?.output_truncated ? ' · output lama dipangkas' : ''}</p>{/if}{:else}<p class="muted mt-2 text-sm">{event.progress?.message || event.error?.message || event.result?.status || 'Milestone tercatat.'}</p>{/if}</article>{:else}<p class="muted py-8 text-center">Belum ada milestone.</p>{/each}</div>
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
