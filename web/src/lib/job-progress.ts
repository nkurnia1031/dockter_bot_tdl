export type JobLike = Record<string, any>;

const MEDIA_UTILITIES = new Set(['video_convert', 'image_compress', 'media_pipeline']);
const VIDEO_UTILITIES = new Set(['video_convert', 'media_pipeline']);

export type VideoCpuMode = 'safe' | 'aggressive';

export function isMediaUtilityJob(job: JobLike): boolean {
  return job.kind === 'utility' && MEDIA_UTILITIES.has(String(job.payload?.utility || ''));
}

export function utilityCpuMode(job: JobLike): VideoCpuMode | null {
  if (job.kind !== 'utility' || !VIDEO_UTILITIES.has(String(job.payload?.utility || ''))) {
    return null;
  }
  return job.payload?.video_options?.cpu_mode === 'aggressive' ? 'aggressive' : 'safe';
}

export function utilityCpuModeLabel(mode: VideoCpuMode): string {
  return mode === 'aggressive' ? 'Agresif' : 'Hemat';
}

export function utilityCpuModeBadgeClass(mode: VideoCpuMode): string {
  return mode === 'aggressive' ? 'badge paused' : 'badge queued';
}

export type MediaTypeProgress = {
  total: number;
  running: number;
  succeeded: number;
  failed: number;
  skipped: number;
};

export type MediaProgress = {
  scanComplete: boolean;
  video: MediaTypeProgress;
  image: MediaTypeProgress;
  skipped: {
    estimatedSavingsBelowThreshold: number;
    recodeOutputExists: number;
  };
};

export type NormalizedProgress = {
  phase: string;
  message: string;
  batch: Record<string, any>;
  overall: Record<string, any>;
  item: Record<string, any>;
  activeItems: Record<string, any>[];
  recentErrors: Record<string, any>[];
  transfer: Record<string, any>;
  counters: { succeeded: number; failed: number; skipped: number; ambiguous: number };
  media?: MediaProgress;
  indeterminate: boolean;
  elapsedSeconds?: number;
};

const number = (value: unknown): number | undefined => {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
};

const count = (value: unknown): number => Math.max(0, Math.trunc(number(value) || 0));

function normalizeMediaProgress(job: JobLike, raw: Record<string, any>): MediaProgress | undefined {
  const result = job.result?.value || job.result || {};
  const media = raw.counters?.media || result.summary?.media;
  if (!media || typeof media !== 'object' || Array.isArray(media)) return undefined;
  const typeCounts = (value: unknown): MediaTypeProgress => {
    const counts = value && typeof value === 'object' && !Array.isArray(value)
      ? value as Record<string, unknown>
      : {};
    return {
      total: count(counts.total),
      running: count(counts.running),
      succeeded: count(counts.succeeded),
      failed: count(counts.failed),
      skipped: count(counts.skipped),
    };
  };
  const skipped = media.skipped && typeof media.skipped === 'object' && !Array.isArray(media.skipped)
    ? media.skipped as Record<string, unknown>
    : {};
  return {
    scanComplete: media.scan_complete !== false,
    video: typeCounts(media.video),
    image: typeCounts(media.image),
    skipped: {
      estimatedSavingsBelowThreshold: count(skipped.estimated_savings_below_threshold),
      recodeOutputExists: count(skipped.recode_output_exists),
    },
  };
}

export function clampPercent(value: unknown): number | undefined {
  const parsed = number(value);
  return parsed === undefined ? undefined : Math.min(100, Math.max(0, parsed));
}

function extractRecentErrors(raw: Record<string, any>): Record<string, any>[] {
  const list = Array.isArray(raw.recent_errors)
    ? raw.recent_errors
    : Array.isArray(raw.storage_transfer?.recent_errors)
      ? raw.storage_transfer.recent_errors
      : [];
  return list.filter(
    (entry: unknown): entry is Record<string, any> =>
      Boolean(entry && typeof entry === 'object' && !Array.isArray(entry) && (entry as Record<string, any>).error)
  );
}

export function normalizeJobProgress(job: JobLike): NormalizedProgress {
  const raw = job.progress || {};
  const recentErrors = extractRecentErrors(raw);
  if (raw.phase && (raw.overall || raw.item || raw.transfer || raw.counters || raw.active_items || recentErrors.length)) {
    return {
      phase: String(raw.phase),
      message: String(raw.message || `${job.kind} sedang diproses`),
      batch: { ...(raw.batch || {}) },
      overall: { ...(raw.overall || {}), percent: clampPercent(raw.overall?.percent) },
      item: { ...(raw.item || {}), percent: clampPercent(raw.item?.percent) },
      activeItems: Array.isArray(raw.active_items)
        ? raw.active_items
            .filter((active: unknown): active is Record<string, any> => Boolean(active && typeof active === 'object' && !Array.isArray(active)))
            .map((active: Record<string, any>) => ({ ...active, percent: clampPercent(active.percent) }))
        : [],
      recentErrors,
      transfer: raw.transfer || {},
      counters: {
        succeeded: number(raw.counters?.succeeded) || 0,
        failed: number(raw.counters?.failed) || 0,
        skipped: number(raw.counters?.skipped) || 0,
        ambiguous: number(raw.counters?.ambiguous) || 0
      },
      media: normalizeMediaProgress(job, raw),
      indeterminate: Boolean(raw.indeterminate),
      elapsedSeconds: number(raw.elapsed_seconds)
    };
  }

  const total = number(raw.total ?? raw.total_json);
  const current = number(raw.current ?? raw.current_json_index);
  const percent = clampPercent(total && current !== undefined ? current * 100 / total : raw.tdl_percent);
  return {
    phase: String(raw.phase || (job.status === 'running' ? 'processing' : job.status || 'queued')),
    message: String(raw.message || raw.tdl_line || raw.current_json_name || 'Menunggu proses'),
    batch: {
      name: raw.current_json_name,
      index: number(raw.current_json_index),
      total: number(raw.total_json),
      unit: raw.total_json ? 'json' : undefined
    },
    overall: { current, total, percent, unit: raw.total_json ? 'json' : 'files' },
    item: {
      name: raw.tdl_file_name || raw.current_json_name || raw.message,
      index: number(raw.tdl_fraction_current),
      total: number(raw.tdl_fraction_total ?? raw.current_media_total),
      percent: clampPercent(raw.tdl_percent)
    },
    activeItems: [],
    recentErrors,
    transfer: {
      speed_bps: number(raw.tdl_speed_bps),
      speed_text: raw.tdl_speed,
      eta_seconds: number(raw.tdl_eta_seconds),
      bytes_current: number(raw.tdl_bytes_current)
    },
    counters: {
      succeeded: number(raw.success_count ?? raw.succeeded) || 0,
      failed: number(raw.failed_count ?? raw.failed) || 0,
      skipped: number(raw.skipped) || 0,
      ambiguous: number(raw.ambiguous) || 0
    },
    media: normalizeMediaProgress(job, raw),
    indeterminate: percent === undefined,
    elapsedSeconds: number(raw.elapsed_seconds)
  };
}

export function formatDuration(value: unknown): string {
  const seconds = Math.max(0, Math.round(number(value) || 0));
  if (seconds < 60) return `${seconds} dtk`;
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const rest = seconds % 60;
  return [hours ? `${hours}j` : '', minutes ? `${minutes}m` : '', !hours && rest ? `${rest}d` : ''].filter(Boolean).join(' ');
}

export function phaseLabel(value: string): string {
  const labels: Record<string,string> = {
    scanning: 'Memindai file',
    connecting: 'Menghubungkan Telegram',
    exporting: 'Mengekspor chat',
    uploading: 'Mengupload file',
    uploading_parts: 'Mengupload part',
    resolving_message: 'Menunggu Telegram',
    hashing: 'Memverifikasi file',
    registering: 'Menyimpan metadata',
    staging: 'Menyiapkan backup',
    compressing: 'Mengompres',
    extracting: 'Mengekstrak',
    archive_attempt: 'Mencoba arsip',
    archive_extracting: 'Mengekstrak arsip',
    archive_retrying: 'Mencoba ulang arsip',
    archive_completed: 'Arsip selesai',
    archive_failed: 'Arsip gagal',
    flatten_preview_started: 'Meninjau Flatten',
    flatten_preview_completed: 'Preview Flatten selesai',
    flatten_preflight_started: 'Memeriksa preview Flatten',
    flatten_action_completed: 'Menerapkan Flatten',
    flatten_folder_completed: 'Folder Flatten selesai',
    downloading: 'Mendownload media',
    throttled_cooldown: 'Cooldown Telegram (speed limit)',
    thumbnailing: 'Membuat thumbnail',
    processing_json: 'Memproses JSON',
    media_preflight_started: 'Memperkirakan penghematan',
    media_scan_completed: 'Pemindaian media selesai',
    media_archive_started: 'Menyusun arsip gambar',
    media_archive_completed: 'Arsip gambar selesai',
    item_skipped: 'File dilewati',
    transferring: 'Mentransfer file',
    sync_pruning: 'Membersihkan file ekstra (Sync)',
    cleanup: 'Membersihkan staging',
    completed: 'Selesai',
    succeeded: 'Selesai',
    partial_failure: 'Selesai sebagian',
    failed: 'Gagal',
    cancelled: 'Dibatalkan',
    needs_reconciliation: 'Perlu rekonsiliasi',
    starting: 'Memulai',
    synthesizing: 'Membuat audio',
    merging: 'Menggabungkan audio',
    telegram_delivery: 'Mengirim ke Telegram'
  };
  return labels[value] || value.replaceAll('_', ' ');
}
