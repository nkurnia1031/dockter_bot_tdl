import { api } from '$lib/api';
import {
  canPauseGatewayJob,
  canResumeGatewayJob,
  getlinkQuickDownloadTarget,
  isGatewayJobActive,
  isGatewayJobRetryable,
  type GatewayJobLike,
  type GetlinkQuickDownloadTarget,
} from '$lib/job-actions';
import { jobMonitor } from '$lib/job-monitor.svelte';
import {
  normalizeJobProgress,
  phaseLabel,
  utilityCpuMode,
  utilityCpuModeLabel,
} from '$lib/job-progress';
import { formatBytes, jobMessage } from '$lib/presentation';

export type ActivityTabId =
  | 'all'
  | 'active'
  | 'downloads'
  | 'storage'
  | 'processing'
  | 'resolver'
  | 'system';

export type ActivitySource = 'gateway' | 'aria2' | 'getlink' | 'web_recorder';
export type ActivityStatusFilter = 'all' | 'active' | 'failed' | 'succeeded' | 'cancelled' | 'archived';

export type Aria2LinkTaskRecord = {
  gid: string;
  kind: string;
  file_name: string;
  status: string;
  completed_bytes: number;
  total_bytes: number;
  speed_bytes_per_second: number;
  error_code: string;
  error_message: string;
  reason_code: string;
  refresh_attempts: number;
  retry_after_seconds: number;
  route: string;
  route_change_allowed: boolean;
  retryable: boolean;
  path: string;
  updated_at: number;
  worker: string;
};

export type GetlinkShareDownloadInfo = {
  downloaded: boolean;
  status?: 'processing' | 'failed' | 'cancelled' | 'succeeded';
  label?: string;
  job_id?: string;
  file_names: string[];
  total_files: number;
};

export type GetlinkJobRecord = {
  id: string;
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled';
  target_url: string;
  final_url?: string | null;
  last_log_line?: string | null;
  error_message?: string | null;
  error_log?: string | null;
  created_at: string;
  updated_at: string;
  finished_at?: string | null;
  terabox_download?: GetlinkShareDownloadInfo | null;
  yandex_download?: GetlinkShareDownloadInfo | null;
};

export type WebRecorderJobRecord = {
  id: string;
  url: string;
  output_subdir: string;
  use_tor: boolean;
  has_cookies: boolean;
  state: string;
  title: string;
  current_time: number;
  duration: number;
  percent: number;
  width: number;
  height: number;
  size_bytes: number;
  output_file: string;
  filename: string;
  stopped_by: string;
  message: string;
  error: string;
  created_at: string;
  updated_at: string;
};

export type ActivityItem = {
  uid: string;
  id: string;
  source: ActivitySource;
  kind: string;
  category: Exclude<ActivityTabId, 'all' | 'active'>;
  sourceLabel: string;
  title: string;
  subtitle: string;
  status: string;
  statusLabel: string;
  badgeClass: string;
  extraBadges: string[];
  isActive: boolean;
  isFailed: boolean;
  isSucceeded: boolean;
  isCancelled: boolean;
  archived: boolean;
  progressPercent?: number;
  progressText: string;
  speedBps: number;
  etaSeconds?: number | null;
  worker: string;
  profile: string;
  route?: string;
  createdAtMs: number;
  updatedAtMs: number;
  retryable: boolean;
  canPause: boolean;
  canResume: boolean;
  canCancel: boolean;
  canRemove: boolean;
  canArchive: boolean;
  canRestore: boolean;
  canPurge: boolean;
  needsReconcile: boolean;
  hasLog: boolean;
  quickDownloadTarget: GetlinkQuickDownloadTarget | null;
  shareDownload: GetlinkShareDownloadInfo | null;
  searchText: string;
  gatewayJob?: GatewayJobLike;
  aria2Task?: Aria2LinkTaskRecord;
  getlinkJob?: GetlinkJobRecord;
  webRecorderJob?: WebRecorderJobRecord;
};

export type ActivityTabDef = {
  id: ActivityTabId;
  label: string;
  shortcut: string;
};

export const ACTIVITY_TABS: readonly ActivityTabDef[] = [
  { id: 'all', label: 'Semua', shortcut: '1' },
  { id: 'active', label: 'Aktif', shortcut: '2' },
  { id: 'downloads', label: 'Unduhan', shortcut: '3' },
  { id: 'storage', label: 'Transfer & Storage', shortcut: '4' },
  { id: 'processing', label: 'Pemrosesan', shortcut: '5' },
  { id: 'resolver', label: 'Resolver & Getlink', shortcut: '6' },
  { id: 'system', label: 'Sistem', shortcut: '7' },
] as const;

const ACTIVE_ARIA2_STATUSES = new Set(['active', 'waiting', 'refreshing', 'paused', 'held']);
const ACTIVE_GETLINK_STATUSES = new Set(['queued', 'running']);
const ACTIVE_WEB_RECORDER_STATUSES = new Set(['queued', 'opening', 'starting_player', 'recording', 'remuxing']);

export function classifyGatewayKind(kind: string): Exclude<ActivityTabId, 'all' | 'active'> {
  if (kind === 'download' || kind === 'pikpak_download') return 'downloads';
  if (
    kind === 'storage_upload' ||
    kind === 'storage_download' ||
    kind === 'storage_transfer' ||
    kind === 'storage_reconcile' ||
    kind === 'storage_sync' ||
    kind === 'storage_rclone_manage' ||
    kind === 'chat_send'
  ) {
    return 'storage';
  }
  if (kind === 'export' || kind === 'utility' || kind === 'tts') return 'processing';
  if (kind === 'safelink_resolve') return 'resolver';
  return 'system';
}

function gatewayKindTitle(job: GatewayJobLike): string {
  const kind = String(job.kind || '');
  const payload = job.payload || {};
  if (kind === 'export') return payload.quick_mode ? 'Quick Mode' : 'Export';
  if (kind === 'download') return 'Unduhan TDL';
  if (kind === 'pikpak_download') {
    const provider = String(payload.provider || '').toLowerCase();
    if (provider === 'terabox') return 'Unduhan TeraBox';
    if (provider === 'yandex') return 'Unduhan Yandex';
    return 'Unduhan PikPak';
  }
  if (kind === 'storage_upload') return 'Upload Storage';
  if (kind === 'storage_download') return 'Unduh Storage';
  if (kind === 'storage_transfer') return 'Transfer Storage';
  if (kind === 'storage_reconcile') return 'Rekonsiliasi Storage';
  if (kind === 'storage_sync') return 'Sync Storage';
  if (kind === 'storage_rclone_manage') return 'Kelola Rclone';
  if (kind === 'chat_send') return 'Kirim ke Chat';
  if (kind === 'tts') return 'Audio TTS';
  if (kind === 'utility') return 'Utility Workspace';
  if (kind === 'safelink_resolve') return 'Safelink Resolver';
  if (kind === 'backup_node') return 'Backup Node';
  if (kind === 'backup_verify') return 'Verifikasi Backup';
  if (kind === 'tdl_access_verify') return 'Verifikasi Sesi TDL';
  return kind || 'Job';
}

function gatewayDisplayTitle(job: GatewayJobLike): string {
  const payload = job.payload || {};
  const progress = normalizeJobProgress(job);
  if (job.kind === 'tts' && payload.title) return String(payload.title);
  if (job.kind === 'pikpak_download') {
    const names = Array.isArray(payload.selected_names) ? payload.selected_names.filter(Boolean) : [];
    if (names.length === 1) return String(names[0]);
    if (names.length > 1) return `${names[0]} (+${names.length - 1})`;
    if (payload.directory) return `${gatewayKindTitle(job)} → ${payload.directory}`;
  }
  if (job.kind === 'storage_transfer') {
    const src = String(payload.source_name || payload.source_remote || '');
    const dst = String(payload.destination_name || payload.destination_remote || '');
    if (src && dst) return `${src} → ${dst}`;
  }
  if (progress.item?.name) return String(progress.item.name);
  const msg = progress.message || jobMessage(job);
  if (msg && msg !== job.status) return `${gatewayKindTitle(job)} · ${msg}`;
  return gatewayKindTitle(job);
}

function statusBadgeMeta(status: string): { label: string; badgeClass: string } {
  const s = status.toLowerCase();
  if (s === 'succeeded' || s === 'complete') return { label: 'Selesai', badgeClass: 'badge succeeded' };
  if (s === 'failed' || s === 'error') return { label: 'Gagal', badgeClass: 'badge failed' };
  if (s === 'cancelled' || s === 'removed') return { label: 'Dibatalkan', badgeClass: 'badge cancelled' };
  if (s === 'running' || s === 'active') return { label: 'Berjalan', badgeClass: 'badge running' };
  if (s === 'refreshing') return { label: 'Menyegarkan', badgeClass: 'badge running' };
  if (s === 'paused') return { label: 'Dijeda', badgeClass: 'badge queued' };
  if (s === 'held') return { label: 'Ditahan', badgeClass: 'badge queued' };
  if (s === 'dispatched') return { label: 'Dikirim', badgeClass: 'badge running' };
  if (s === 'queued' || s === 'waiting') return { label: 'Antre', badgeClass: 'badge queued' };
  return { label: status, badgeClass: 'badge queued' };
}

function parseIsoMs(value: unknown): number {
  const parsed = Date.parse(String(value || ''));
  return Number.isFinite(parsed) ? parsed : 0;
}

export function normalizeGatewayJob(job: GatewayJobLike, isLite: boolean): ActivityItem {
  const status = String(job.status || 'queued').toLowerCase();
  const active = isGatewayJobActive(job);
  const progress = normalizeJobProgress(job);
  const pct = progress.overall.percent ?? progress.item.percent;
  const speedBps = Math.max(0, Number(progress.transfer?.speed_bps || 0));
  const etaRaw = progress.transfer?.eta_seconds;
  const etaSeconds =
    etaRaw !== undefined && etaRaw !== null && Number.isFinite(Number(etaRaw))
      ? Number(etaRaw)
      : null;

  let progressText = phaseLabel(progress.phase);
  const bytesTotal = Number(progress.overall?.bytes_total || progress.transfer?.bytes_total || 0);
  const bytesDone = Number(progress.overall?.bytes_current || progress.transfer?.bytes_current || 0);
  if (progress.overall.total && progress.overall.total > 0) {
    progressText = `${progress.overall.current ?? 0}/${progress.overall.total} ${progress.overall.unit || 'item'}`;
  } else if (bytesTotal > 0) {
    progressText = `${formatBytes(bytesDone)} / ${formatBytes(bytesTotal)}`;
  } else if (pct !== undefined) {
    progressText = `${pct.toFixed(1)}%`;
  } else if (!active) {
    progressText = statusBadgeMeta(status).label;
  }

  const extraBadges: string[] = [];
  if (job.payload?.quick_mode) extraBadges.push('Quick Mode');
  if (job.storage_needs_reconciliation) extraBadges.push('Perlu verifikasi');
  if (job.progress?.cancel_requested && active) extraBadges.push('Menghentikan…');
  const cpuMode = utilityCpuMode(job);
  if (cpuMode) extraBadges.push(utilityCpuModeLabel(cpuMode));
  if (job.archived_at) extraBadges.push('Diarsipkan');

  const meta = statusBadgeMeta(status);
  const title = gatewayDisplayTitle(job);
  const idShort = String(job.id || '').slice(0, 8);
  const worker = String(job.worker || '—');
  const profile = String(job.profile || '');
  const subtitle = [
    `#${idShort}`,
    gatewayKindTitle(job),
    profile || null,
  ]
    .filter(Boolean)
    .join(' · ');

  const archived = Boolean(job.archived_at);
  const terminal = !active;
  const hasLog = !isLite && (active || status !== 'succeeded');
  const errMsg = typeof job.error === 'object' ? String(job.error?.message || job.error?.code || '') : String(job.error || '');

  return {
    uid: `gw:${job.id}`,
    id: String(job.id),
    source: 'gateway',
    kind: String(job.kind || ''),
    category: classifyGatewayKind(String(job.kind || '')),
    sourceLabel: job.kind === 'pikpak_download'
      ? (String(job.payload?.provider || 'pikpak').toUpperCase())
      : 'Gateway',
    title,
    subtitle,
    status,
    statusLabel: meta.label,
    badgeClass: meta.badgeClass,
    extraBadges,
    isActive: active,
    isFailed: status === 'failed',
    isSucceeded: status === 'succeeded',
    isCancelled: status === 'cancelled',
    archived,
    progressPercent: pct !== undefined ? Math.min(100, Math.max(0, pct)) : (status === 'succeeded' ? 100 : undefined),
    progressText,
    speedBps,
    etaSeconds,
    worker,
    profile,
    createdAtMs: parseIsoMs(job.created_at),
    updatedAtMs: parseIsoMs(job.updated_at || job.finished_at || job.created_at),
    retryable: isGatewayJobRetryable(job),
    canPause: canPauseGatewayJob(job),
    canResume: canResumeGatewayJob(job),
    canCancel: active,
    canRemove: false,
    canArchive: terminal && !archived,
    canRestore: terminal && archived,
    canPurge: terminal,
    needsReconcile: Boolean(job.storage_needs_reconciliation) && terminal,
    hasLog,
    quickDownloadTarget: null,
    shareDownload: null,
    searchText: [
      job.id,
      job.kind,
      title,
      subtitle,
      worker,
      profile,
      errMsg,
      jobMessage(job),
      job.payload?.directory,
      job.payload?.share_id,
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase(),
    gatewayJob: job,
  };
}

export function normalizeAria2Task(task: Aria2LinkTaskRecord): ActivityItem {
  const status = String(task.status || 'removed').toLowerCase();
  const active = ACTIVE_ARIA2_STATUSES.has(status);
  const pct =
    task.total_bytes > 0
      ? Math.min(100, Math.max(0, (task.completed_bytes * 100) / task.total_bytes))
      : status === 'complete'
        ? 100
        : undefined;
  const speedBps = active ? Math.max(0, Number(task.speed_bytes_per_second || 0)) : 0;
  const remaining = Math.max(0, task.total_bytes - task.completed_bytes);
  const etaSeconds = active && speedBps > 0 && task.total_bytes > 0 ? Math.ceil(remaining / speedBps) : null;
  const meta = statusBadgeMeta(status);

  let progressText = meta.label;
  if (task.total_bytes > 0) {
    progressText = `${formatBytes(task.completed_bytes)} / ${formatBytes(task.total_bytes)}`;
  } else if (task.completed_bytes > 0) {
    progressText = formatBytes(task.completed_bytes);
  }

  const extraBadges: string[] = [task.route === 'tor' ? 'Tor' : 'Direct'];
  if (status === 'refreshing') extraBadges.push('Auto-refresh');

  const updatedAtMs = task.updated_at > 0 ? Math.round(task.updated_at * 1000) : 0;
  const isFailed = status === 'error' || status === 'failed';
  const isCancelled = status === 'removed' || status === 'cancelled';

  return {
    uid: `aria2:${task.worker}:${task.gid}`,
    id: task.gid,
    source: 'aria2',
    kind: task.kind || 'direct',
    category: 'downloads',
    sourceLabel: `Aria2 · ${task.kind || 'direct'}`,
    title: task.file_name || task.gid,
    subtitle: `${task.gid.slice(0, 8)} · ${task.path || 'Workspace'}`,
    status,
    statusLabel: meta.label,
    badgeClass: meta.badgeClass,
    extraBadges,
    isActive: active,
    isFailed,
    isSucceeded: status === 'complete',
    isCancelled,
    archived: false,
    progressPercent: pct,
    progressText,
    speedBps,
    etaSeconds,
    worker: task.worker,
    profile: '',
    route: task.route,
    createdAtMs: updatedAtMs,
    updatedAtMs,
    retryable: Boolean(task.retryable) && (isFailed || isCancelled),
    canPause: status === 'active' || status === 'waiting',
    canResume: status === 'paused',
    canCancel: active,
    canRemove: !active,
    canArchive: false,
    canRestore: false,
    canPurge: false,
    needsReconcile: false,
    hasLog: false,
    quickDownloadTarget: null,
    shareDownload: null,
    searchText: [
      task.gid,
      task.kind,
      task.file_name,
      task.worker,
      task.path,
      task.route,
      task.error_code,
      task.reason_code,
      task.error_message,
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase(),
    aria2Task: task,
  };
}

export function normalizeGetlinkJob(job: GetlinkJobRecord): ActivityItem {
  const status = String(job.status || 'queued').toLowerCase();
  const active = ACTIVE_GETLINK_STATUSES.has(status);
  const meta = statusBadgeMeta(status);
  const shareDownload = job.terabox_download || job.yandex_download || null;
  const quickTarget =
    status === 'succeeded' && job.final_url
      ? getlinkQuickDownloadTarget(job.final_url)
      : null;

  const extraBadges: string[] = [];
  if (quickTarget) extraBadges.push(quickTarget.serviceLabel);
  if (shareDownload?.label) extraBadges.push(shareDownload.label);

  const progressText = active
    ? (job.last_log_line || 'Menunggu output…')
    : status === 'succeeded'
      ? (shareDownload?.label || (quickTarget ? `Siap unduh (${quickTarget.serviceLabel})` : 'URL siap'))
      : (job.error_message || meta.label);

  return {
    uid: `getlink:${job.id}`,
    id: job.id,
    source: 'getlink',
    kind: 'getlink',
    category: 'resolver',
    sourceLabel: 'Getlink',
    title: job.final_url || job.target_url,
    subtitle: `#${job.id.slice(0, 8)} · ${job.target_url}`,
    status,
    statusLabel: meta.label,
    badgeClass: meta.badgeClass,
    extraBadges,
    isActive: active,
    isFailed: status === 'failed',
    isSucceeded: status === 'succeeded',
    isCancelled: status === 'cancelled',
    archived: false,
    progressPercent: status === 'succeeded' ? 100 : undefined,
    progressText,
    speedBps: 0,
    etaSeconds: null,
    worker: 'gateway',
    profile: '',
    createdAtMs: parseIsoMs(job.created_at),
    updatedAtMs: parseIsoMs(job.finished_at || job.updated_at || job.created_at),
    retryable: status === 'failed' || status === 'cancelled',
    canPause: false,
    canResume: false,
    canCancel: active,
    canRemove: false,
    canArchive: false,
    canRestore: false,
    canPurge: false,
    needsReconcile: false,
    hasLog: Boolean(job.error_log || job.last_log_line),
    quickDownloadTarget: quickTarget,
    shareDownload,
    searchText: [
      job.id,
      'getlink',
      job.target_url,
      job.final_url,
      job.last_log_line,
      job.error_message,
      quickTarget?.serviceLabel,
      shareDownload?.label,
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase(),
    getlinkJob: job,
  };
}

export function formatRecorderDuration(sec: number): string {
  const total = Math.max(0, Math.floor(Number.isFinite(sec) ? sec : 0));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n: number) => String(n).padStart(2, '0');
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

function webRecorderStatusMeta(state: string): { label: string; badgeClass: string } {
  switch (state) {
    case 'queued':
      return { label: 'Antre', badgeClass: 'badge queued' };
    case 'opening':
      return { label: 'Membuka', badgeClass: 'badge running' };
    case 'starting_player':
      return { label: 'Memutar', badgeClass: 'badge running' };
    case 'recording':
      return { label: 'Merekam', badgeClass: 'badge running' };
    case 'remuxing':
      return { label: 'Remux MP4', badgeClass: 'badge running' };
    case 'completed':
      return { label: 'Selesai', badgeClass: 'badge succeeded' };
    case 'cancelled':
      return { label: 'Dibatalkan', badgeClass: 'badge cancelled' };
    case 'failed':
      return { label: 'Gagal', badgeClass: 'badge failed' };
    default:
      return { label: state || 'Tidak diketahui', badgeClass: 'badge queued' };
  }
}

export function normalizeWebRecorderJob(job: WebRecorderJobRecord): ActivityItem {
  const state = String(job.state || 'queued').toLowerCase();
  const isActive = ACTIVE_WEB_RECORDER_STATUSES.has(state);
  const isSucceeded = state === 'completed';
  const isFailed = state === 'failed';
  const isCancelled = state === 'cancelled';
  const meta = webRecorderStatusMeta(state);

  const progressPercent = Number.isFinite(job.percent)
    ? Math.min(100, Math.max(0, job.percent))
    : undefined;

  const progressParts: string[] = [];
  if (job.duration > 0) {
    progressParts.push(`${formatRecorderDuration(job.current_time)} / ${formatRecorderDuration(job.duration)}`);
  } else if (job.current_time > 0) {
    progressParts.push(formatRecorderDuration(job.current_time));
  }
  if (progressPercent !== undefined && (job.duration > 0 || progressPercent > 0)) {
    progressParts.push(`${Math.round(progressPercent)}%`);
  }
  if (job.size_bytes > 0) {
    progressParts.push(formatBytes(job.size_bytes));
  }
  const progressText =
    progressParts.length > 0 ? progressParts.join(' · ') : (job.message || job.error || meta.label);

  const subdir = String(job.output_subdir || '').replace(/^\/+|\/+$/g, '');
  const baseDir = subdir ? `/workspace/${subdir}` : '/workspace';
  const subtitle = job.filename ? `${baseDir}/${job.filename}` : baseDir;
  const title = job.title || job.filename || job.url;

  const extraBadges: string[] = [
    job.use_tor ? 'Tor' : 'Direct',
    ...(job.width > 0 && job.height > 0 ? [`${job.width}x${job.height}`] : []),
  ];

  return {
    uid: `web_recorder:${job.id}`,
    id: job.id,
    source: 'web_recorder',
    kind: 'web_recorder',
    category: 'downloads',
    sourceLabel: 'Rekam Web',
    title,
    subtitle,
    status: state,
    statusLabel: meta.label,
    badgeClass: meta.badgeClass,
    extraBadges,
    isActive,
    isFailed,
    isSucceeded,
    isCancelled,
    archived: false,
    progressPercent,
    progressText,
    speedBps: 0,
    etaSeconds: null,
    worker: 'web-recorder',
    profile: '',
    route: job.use_tor ? 'tor' : 'non',
    createdAtMs: parseIsoMs(job.created_at),
    updatedAtMs: parseIsoMs(job.updated_at || job.created_at),
    retryable: isFailed || isCancelled,
    canPause: false,
    canResume: false,
    canCancel: isActive,
    canRemove: !isActive,
    canArchive: false,
    canRestore: false,
    canPurge: false,
    needsReconcile: false,
    hasLog: false,
    quickDownloadTarget: null,
    shareDownload: null,
    searchText: [
      job.id,
      'web_recorder',
      'rekam web',
      title,
      job.filename,
      job.url,
      job.output_subdir,
      job.message,
      job.error,
      job.use_tor ? 'tor' : 'direct',
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase(),
    webRecorderJob: job,
  };
}

export function filterAndSortActivityItems(
  items: ActivityItem[],
  opts: {
    tab: ActivityTabId;
    search: string;
    statusFilter: ActivityStatusFilter;
    workerFilter: string;
    profileFilter: string;
    showArchived: boolean;
  }
): ActivityItem[] {
  const q = opts.search.trim().toLowerCase();
  return items
    .filter((item) => {
      if (opts.statusFilter === 'archived') {
        if (!item.archived) return false;
      } else if (!opts.showArchived && item.archived) {
        return false;
      }

      if (opts.tab === 'active' && !item.isActive) return false;
      if (opts.tab !== 'all' && opts.tab !== 'active' && item.category !== opts.tab) return false;

      if (opts.statusFilter === 'active' && !item.isActive) return false;
      if (opts.statusFilter === 'failed' && !item.isFailed && !item.needsReconcile && item.shareDownload?.status !== 'failed') {
        return false;
      }
      if (opts.statusFilter === 'succeeded' && !item.isSucceeded) return false;
      if (opts.statusFilter === 'cancelled' && !item.isCancelled) return false;

      if (opts.workerFilter && item.worker !== opts.workerFilter) return false;
      if (opts.profileFilter && item.profile !== opts.profileFilter) return false;

      if (q && !item.searchText.includes(q)) return false;
      return true;
    })
    .sort((a, b) => {
      const aActive = a.isActive ? 1 : 0;
      const bActive = b.isActive ? 1 : 0;
      if (aActive !== bActive) return bActive - aActive;
      if (a.updatedAtMs !== b.updatedAtMs) return b.updatedAtMs - a.updatedAtMs;
      return a.uid.localeCompare(b.uid);
    });
}

export function countByTab(items: ActivityItem[], showArchived: boolean): Record<ActivityTabId, number> {
  const counts: Record<ActivityTabId, number> = {
    all: 0,
    active: 0,
    downloads: 0,
    storage: 0,
    processing: 0,
    resolver: 0,
    system: 0,
  };
  for (const item of items) {
    if (!showArchived && item.archived) continue;
    counts.all += 1;
    if (item.isActive) counts.active += 1;
    counts[item.category] += 1;
  }
  return counts;
}

export async function fetchUnifiedActivitySnapshot(opts: {
  isLite: boolean;
  showArchived: boolean;
  quiet: boolean;
  force: boolean;
}): Promise<{
  items: ActivityItem[];
  metrics: Record<string, any> | null;
  unavailableWorkers: string[];
}> {
  const { isLite, showArchived, quiet, force } = opts;
  if (force) jobMonitor.invalidate();

  const jobPaths = [
    '/jobs?scope=global&view=summary&status=queued,dispatched,running,paused&limit=100&offset=0',
    `/jobs?scope=global&view=summary&status=succeeded,failed,cancelled&limit=100&offset=0${showArchived ? '&archived=true' : ''}`,
  ];
  if (showArchived) {
    jobPaths.push('/jobs?scope=global&view=summary&status=succeeded,failed,cancelled&limit=100&offset=0');
  }

  const [jobResponses, metrics, aria2Result, getlinkActive, getlinkHistory, webRecorderJobs] = await Promise.all([
    Promise.all(jobPaths.map((p) => jobMonitor.fetchJobs(p, { quiet }))),
    isLite
      ? Promise.resolve(null)
      : jobMonitor.fetchMetrics('/jobs/metrics?scope=global', { quiet, force }).catch(() => null),
    isLite
      ? Promise.resolve({ items: [] as Aria2LinkTaskRecord[], unavailable: [] as string[] })
      : api<{ items?: Record<string, unknown>[]; unavailable?: string[] }>('/aria2/links/tasks', { quiet: true })
          .then((res) => ({
            items: (Array.isArray(res?.items) ? res.items : [])
              .map((raw) => ({
                gid: String(raw.gid || ''),
                kind: String(raw.kind || 'direct'),
                file_name: String(raw.file_name || raw.gid || 'Task Aria2'),
                status: String(raw.status || 'removed').toLowerCase(),
                completed_bytes: Math.max(0, Number(raw.completed_bytes || 0)),
                total_bytes: Math.max(0, Number(raw.total_bytes || 0)),
                speed_bytes_per_second: Math.max(0, Number(raw.speed_bytes_per_second || 0)),
                error_code: String(raw.error_code || ''),
                error_message: String(raw.error_message || ''),
                reason_code: String(raw.reason_code || ''),
                refresh_attempts: Number(raw.refresh_attempts || 0),
                retry_after_seconds: Number(raw.retry_after_seconds || 0),
                route: String(raw.route || 'non'),
                route_change_allowed: Boolean(raw.route_change_allowed),
                retryable: Boolean(raw.retryable),
                path: String(raw.path || raw.directory || raw.target_dir || ''),
                updated_at: Number(raw.updated_at || 0),
                worker: String(raw.worker || ''),
              }))
              .filter((t) => Boolean(t.gid && t.worker)),
            unavailable: Array.isArray(res?.unavailable) ? res.unavailable.map(String) : [],
          }))
          .catch(() => ({ items: [] as Aria2LinkTaskRecord[], unavailable: [] as string[] })),
    api<{ items?: GetlinkJobRecord[] }>('/decrypt/getlink/jobs?scope=active', { quiet: true })
      .then((res) => (Array.isArray(res?.items) ? res.items : []))
      .catch(() => [] as GetlinkJobRecord[]),
    api<{ items?: GetlinkJobRecord[] }>('/decrypt/getlink/jobs?scope=history&limit=50&offset=0', { quiet: true })
      .then((res) => (Array.isArray(res?.items) ? res.items : []))
      .catch(() => [] as GetlinkJobRecord[]),
    api<{ available?: boolean; jobs?: WebRecorderJobRecord[] }>('/web-recorder/status', { quiet: true })
      .then((res) => (res?.available !== false && Array.isArray(res?.jobs) ? res.jobs : []))
      .catch(() => [] as WebRecorderJobRecord[]),
  ]);

  const seenGw = new Set<string>();
  const gwItems: ActivityItem[] = [];
  for (const resp of jobResponses) {
    for (const raw of resp.items || []) {
      const id = String(raw?.id || '');
      if (!id || seenGw.has(id)) continue;
      if (isLite && raw?.kind === 'backup_node') continue;
      seenGw.add(id);
      gwItems.push(normalizeGatewayJob(raw, isLite));
    }
  }

  const aria2Items = aria2Result.items.map(normalizeAria2Task);

  const seenGl = new Set<string>();
  const getlinkItems: ActivityItem[] = [];
  for (const raw of [...getlinkActive, ...getlinkHistory]) {
    const id = String(raw?.id || '');
    if (!id || seenGl.has(id)) continue;
    seenGl.add(id);
    getlinkItems.push(normalizeGetlinkJob(raw));
  }

  const seenWr = new Set<string>();
  const webRecorderItems: ActivityItem[] = [];
  for (const raw of webRecorderJobs) {
    const id = String(raw?.id || '');
    if (!id || seenWr.has(id)) continue;
    seenWr.add(id);
    webRecorderItems.push(normalizeWebRecorderJob(raw));
  }

  return {
    items: [...gwItems, ...aria2Items, ...getlinkItems, ...webRecorderItems],
    metrics,
    unavailableWorkers: aria2Result.unavailable,
  };
}
