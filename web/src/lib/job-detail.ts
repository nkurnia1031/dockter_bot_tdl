import { formatBytes, textValue } from '$lib/presentation';
import { operatorTdlLogText } from '$lib/tdl-lanes';

type AnyRecord = Record<string, any>;

export type JobSummaryFact = {
  label: string;
  value: string;
  mono?: boolean;
};

export type FailedJobItem = {
  name: string;
  status: string;
  statusLabel: string;
  path?: string;
  folder?: string;
  error?: string;
  errorCode?: string;
  reason?: string;
  profile?: string;
  meta: string[];
  originalIndex?: number;
  raw: AnyRecord;
};

export type PublicDownloadLinkItem = {
  name: string;
  relativePath?: string;
  publicUrl: string;
  downloadStatus: string;
  linkStatus: string;
  error?: string;
  raw: AnyRecord;
};

export type ErrorLogExcerpt = {
  source: 'command' | 'log_snapshot' | 'event' | 'none';
  title: string;
  command?: string;
  lines: string[];
  returncode?: number | null;
  durationSeconds?: number | null;
  truncated: boolean;
};

const STORAGE_STATUS_LABELS: Record<string, string> = {
  succeeded: 'Berhasil',
  failed: 'Gagal',
  pending: 'Menunggu',
  sending: 'Mengirim',
  retrying: 'Retry berjalan',
  skipped: 'Dilewati · target sudah ada',
  retained_existing_target: 'Sumber disimpan · target sudah ada',
  partial: 'Selesai sebagian',
  cancelled: 'Dibatalkan',
  deleted: 'Dihapus',
  needs_reconciliation: 'Perlu verifikasi',
  retained_conflict: 'Disimpan · target bentrok',
  retained_ambiguous: 'Disimpan · hasil belum pasti',
  retained_upload_failed: 'Disimpan · upload gagal',
  retained_unverified: 'Disimpan · belum terverifikasi',
  skipped_source_changed: 'Dilewati · sumber berubah',
  cleanup_skipped_source_changed: 'Dilewati · sumber berubah',
  cleanup_failed: 'Gagal menghapus',
  retained_unsafe_path: 'Disimpan · path tidak aman'
};

const STORAGE_PROBLEM_CLEANUP_STATUSES = new Set([
  'cleanup_failed',
  'cleanup_skipped_source_changed',
  'skipped_source_changed',
  'retained_ambiguous',
  'retained_unsafe_path',
  'retained_unverified',
  'retained_upload_failed'
]);

function isRoutineStorageItem(item: AnyRecord): boolean {
  const status = String(item.status || '');
  const cleanupStatus = String(item.cleanup_status || '');
  return (status === 'succeeded' || status === 'skipped') && !STORAGE_PROBLEM_CLEANUP_STATUSES.has(cleanupStatus);
}

const MEDIA_UTILITIES = new Set(['video_convert', 'image_compress', 'media_pipeline']);

const SKIPPED_GENERIC_RESULT_KEYS = new Set([
  'message',
  'outcome',
  'failed',
  'items',
  'details',
  'archive_results',
  'results',
  'profiles',
  'deleted',
  'missing',
  'succeeded',
  'uploaded_items',
  'skipped_items',
  'failed_archives',
  'report',
  'flatten_preview',
  'summary',
  'log',
  'output',
  'output_tail',
  'command',
  'stdout',
  'stderr',
  'progress'
]);

export function storageStatusLabel(status: string): string {
  return STORAGE_STATUS_LABELS[status] || status;
}

function unwrapResult(job: AnyRecord | null | undefined): AnyRecord {
  const raw = job?.result;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
  if (raw.value && typeof raw.value === 'object' && !Array.isArray(raw.value)) {
    return raw.value as AnyRecord;
  }
  return raw as AnyRecord;
}

function hasOwn(obj: AnyRecord | null | undefined, key: string): boolean {
  return Boolean(obj && Object.prototype.hasOwnProperty.call(obj, key) && obj[key] !== undefined && obj[key] !== null);
}

function countValue(value: unknown): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? Math.max(0, Math.trunc(parsed)) : 0;
}

function addFact(
  facts: JobSummaryFact[],
  label: string,
  value: unknown,
  options?: { mono?: boolean; forceZero?: boolean }
): void {
  if (value === null || value === undefined || value === '') return;
  if (typeof value === 'object') return;
  if (typeof value === 'number' && !options?.forceZero && value === 0) return;
  facts.push({
    label,
    value: typeof value === 'boolean' ? textValue(value) : String(value),
    ...(options?.mono ? { mono: true } : {})
  });
}

function formatKeyLabel(key: string): string {
  const words = key.replaceAll('_', ' ').trim();
  if (!words) return key;
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function cleanWorkerLogLines(lines: unknown): string[] {
  if (!Array.isArray(lines)) return [];
  const cleaned: string[] = [];
  for (const entry of lines) {
    if (entry === null || entry === undefined) continue;
    const rawParts = String(entry).split(/\r?\n|\r/);
    for (const part of rawParts) {
      const line = part.replace(/\s+$/, '');
      if (!line.trim()) continue;
      const trimmedStart = line.trimStart();
      if (trimmedStart === 'TME3_PROGRESS' || trimmedStart.startsWith('TME3_PROGRESS ')) {
        continue;
      }
      cleaned.push(operatorTdlLogText(line));
    }
  }
  return cleaned;
}

export function extractJobSummaryFacts(
  job: AnyRecord | null | undefined,
  options?: { isLite?: boolean }
): JobSummaryFact[] {
  if (!job || typeof job !== 'object') return [];
  const isLite = Boolean(options?.isLite);
  const kind = String(job.kind || '');
  const payload = job.payload && typeof job.payload === 'object' ? (job.payload as AnyRecord) : {};
  const result = unwrapResult(job);
  const facts: JobSummaryFact[] = [];

  if (kind === 'utility') {
    const utility = String(payload.utility || result.utility || '');
    const summary = result.summary && typeof result.summary === 'object' ? (result.summary as AnyRecord) : {};
    if (utility === 'extract') {
      if (hasOwn(summary, 'archives_processed')) {
        facts.push({ label: 'Arsip diproses', value: String(countValue(summary.archives_processed)) });
      }
      if (hasOwn(summary, 'archives_succeeded') || hasOwn(summary, 'archives_failed')) {
        facts.push({ label: 'Arsip berhasil', value: String(countValue(summary.archives_succeeded)) });
        if (countValue(summary.archives_partial) > 0) {
          facts.push({ label: 'Arsip parsial', value: String(countValue(summary.archives_partial)) });
        }
        facts.push({ label: 'Arsip gagal', value: String(countValue(summary.archives_failed)) });
      }
      if (hasOwn(summary, 'folders_processed') || hasOwn(summary, 'folders_failed')) {
        facts.push({ label: 'Folder berhasil', value: String(countValue(summary.folders_processed)) });
        facts.push({ label: 'Folder gagal', value: String(countValue(summary.folders_failed)) });
      }
    } else if (utility === 'flatten') {
      facts.push({ label: 'Operasi pindah', value: String(countValue(summary.moves)) });
      facts.push({ label: 'Diganti', value: String(countValue(summary.replaced)) });
      facts.push({ label: 'Suffix', value: String(countValue(summary.suffixed)) });
      facts.push({ label: 'Folder kosong dihapus', value: String(countValue(summary.deleted)) });
      facts.push({ label: 'Dilewati', value: String(countValue(summary.skipped)) });
    } else if (MEDIA_UTILITIES.has(utility)) {
      if (hasOwn(summary, 'files_total') || hasOwn(summary, 'files_succeeded') || hasOwn(summary, 'files_failed')) {
        facts.push({ label: 'Total file', value: String(countValue(summary.files_total)) });
        facts.push({ label: 'Berhasil', value: String(countValue(summary.files_succeeded)) });
        facts.push({ label: 'Dilewati', value: String(countValue(summary.files_skipped)) });
        facts.push({ label: 'Gagal', value: String(countValue(summary.files_failed)) });
      }
    } else if (utility === 'export') {
      facts.push({ label: 'Grup dibuat', value: String(countValue(summary.groups_created)) });
      facts.push({ label: 'Item dipindah', value: String(countValue(summary.items_moved)) });
      facts.push({ label: 'Belum terkelompok', value: String(countValue(summary.unresolved_groups)) });
    } else if (utility === 'pindah') {
      facts.push({ label: 'Folder diproses', value: String(countValue(summary.folders_processed)) });
      facts.push({ label: 'Folder gagal', value: String(countValue(summary.folders_failed)) });
      facts.push({ label: 'JSON sementara dihapus', value: String(countValue(summary.temporary_json_removed)) });
    } else if (utility === 'compress') {
      if (hasOwn(summary, 'files_before') || hasOwn(summary, 'files_after')) {
        facts.push({ label: 'File', value: `${countValue(summary.files_before)} → ${countValue(summary.files_after)}` });
      }
      if (hasOwn(summary, 'bytes_before') || hasOwn(summary, 'bytes_after')) {
        facts.push({ label: 'Ukuran', value: `${formatBytes(summary.bytes_before || 0)} → ${formatBytes(summary.bytes_after || 0)}` });
      }
      if (hasOwn(summary, 'folders_processed') || hasOwn(summary, 'folders_failed')) {
        facts.push({ label: 'Folder berhasil', value: String(countValue(summary.folders_processed)) });
        facts.push({ label: 'Folder gagal', value: String(countValue(summary.folders_failed)) });
      }
    } else if (hasOwn(summary, 'folders_processed') || hasOwn(summary, 'folders_failed')) {
      facts.push({ label: 'Folder berhasil', value: String(countValue(summary.folders_processed)) });
      facts.push({ label: 'Folder gagal', value: String(countValue(summary.folders_failed)) });
    }
    return facts;
  }

  if (kind === 'storage_upload') {
    addFact(facts, 'Provider', result.provider || payload.provider || 'telegram');
    addFact(facts, 'Mode transfer', result.transfer_mode || payload.transfer_mode);
    if (hasOwn(result, 'total')) facts.push({ label: 'Total file', value: String(countValue(result.total)) });
    if (hasOwn(result, 'succeeded')) facts.push({ label: 'Berhasil', value: String(countValue(result.succeeded)) });
    if (hasOwn(result, 'skipped')) facts.push({ label: 'Dilewati', value: String(countValue(result.skipped)) });
    if (hasOwn(result, 'failed') || hasOwn(result, 'failed_count')) {
      const failedCount = hasOwn(result, 'failed_count')
        ? countValue(result.failed_count)
        : Array.isArray(result.failed)
          ? result.failed.length
          : countValue(result.failed);
      facts.push({ label: 'Gagal', value: String(failedCount) });
    } else if (Array.isArray(result.items)) {
      const failedCount = result.items.filter(
        (item: unknown) => Boolean(item && typeof item === 'object' && ['failed', 'cleanup_failed'].includes(String((item as AnyRecord).status || '')))
      ).length;
      if (failedCount > 0) facts.push({ label: 'Gagal', value: String(failedCount) });
    }
    if (countValue(result.ambiguous) > 0) {
      facts.push({ label: 'Perlu verifikasi', value: String(countValue(result.ambiguous)) });
    }
    if (countValue(result.cleanup_deleted) > 0) {
      facts.push({ label: 'Sumber dihapus', value: String(countValue(result.cleanup_deleted)) });
    }
    return facts;
  }

  if (kind === 'storage_rclone_manage') {
    addFact(facts, 'Aksi', payload.action || result.action);
    if (hasOwn(result, 'succeeded')) facts.push({ label: 'Berhasil', value: String(countValue(result.succeeded)) });
    if (hasOwn(result, 'failed')) {
      const failedCount = Array.isArray(result.failed) ? result.failed.length : countValue(result.failed);
      facts.push({ label: 'Gagal', value: String(failedCount) });
    }
    if (hasOwn(result, 'skipped')) facts.push({ label: 'Dilewati', value: String(countValue(result.skipped)) });
    return facts;
  }

  if (kind === 'storage_download') {
    if (hasOwn(result, 'total')) facts.push({ label: 'Total file', value: String(countValue(result.total)) });
    facts.push({ label: 'Berhasil', value: String(countValue(result.succeeded)) });
    facts.push({ label: 'Gagal', value: String(countValue(result.failed)) });
    if (countValue(result.cancelled_items) > 0) {
      facts.push({ label: 'Dibatalkan', value: String(countValue(result.cancelled_items)) });
    }
    if (countValue(result.public_links_failed) > 0) {
      facts.push({ label: 'Link gagal', value: String(countValue(result.public_links_failed)) });
    }
    return facts;
  }

  if (kind === 'chat_send') {
    if (hasOwn(result, 'total')) facts.push({ label: 'Total file', value: String(countValue(result.total)) });
    facts.push({ label: 'Terkirim', value: String(countValue(result.succeeded)) });
    facts.push({ label: 'Gagal', value: String(countValue(result.failed)) });
    if (countValue(result.ambiguous) > 0) {
      facts.push({ label: 'Belum terkonfirmasi', value: String(countValue(result.ambiguous)) });
    }
    return facts;
  }

  if (kind === 'export') {
    addFact(facts, 'Source', payload.source_title || payload.source_label || result.source || payload.chat_id);
    if (payload.quick_mode) {
      addFact(facts, 'Status Quick Mode', result.quick_mode_status || job.progress?.phase || result.status);
    }
    const countVal = result.count ?? result.total_items ?? result.media_count;
    if (countVal !== undefined && countVal !== null && typeof countVal !== 'object') {
      facts.push({ label: 'Item diekspor', value: String(countVal) });
    }
    const bytesVal = result.expected_media_bytes ?? payload.expected_media_bytes ?? job.progress?.expected_media_bytes;
    if (Number.isFinite(Number(bytesVal)) && Number(bytesVal) > 0) {
      facts.push({ label: 'Estimasi ukuran', value: formatBytes(bytesVal) });
    }
    addFact(facts, 'Output', typeof result.output === 'string' ? result.output : undefined, { mono: true });
    return facts;
  }

  if (kind === 'download') {
    const total = result.total ?? result.count;
    if (total !== undefined) facts.push({ label: 'Total item', value: String(countValue(total)) });
    if (hasOwn(result, 'downloaded') || hasOwn(result, 'succeeded')) {
      facts.push({ label: 'Berhasil', value: String(countValue(result.downloaded ?? result.succeeded)) });
    }
    if (hasOwn(result, 'failed') && typeof result.failed === 'number') {
      facts.push({ label: 'Gagal', value: String(countValue(result.failed)) });
    }
    return facts;
  }

  if (kind === 'artifact_delete') {
    const deleted = hasOwn(result, 'deleted_count')
      ? countValue(result.deleted_count)
      : Array.isArray(result.deleted)
        ? result.deleted.length
        : 0;
    const missing = hasOwn(result, 'missing_count')
      ? countValue(result.missing_count)
      : Array.isArray(result.missing)
        ? result.missing.length
        : 0;
    const failed = hasOwn(result, 'failed_count')
      ? countValue(result.failed_count)
      : Array.isArray(result.failed)
        ? result.failed.length
        : 0;
    facts.push({ label: 'Dihapus', value: String(deleted) });
    if (missing > 0) facts.push({ label: 'Tidak ditemukan', value: String(missing) });
    facts.push({ label: 'Gagal', value: String(failed) });
    return facts;
  }

  if (kind === 'leave') {
    const succeeded = hasOwn(result, 'succeeded_count')
      ? countValue(result.succeeded_count)
      : Array.isArray(result.succeeded)
        ? result.succeeded.length
        : 0;
    const failed = hasOwn(result, 'failed_count')
      ? countValue(result.failed_count)
      : Array.isArray(result.failed)
        ? result.failed.length
        : 0;
    facts.push({ label: 'Berhasil keluar', value: String(succeeded) });
    facts.push({ label: 'Gagal', value: String(failed) });
    return facts;
  }

  if (kind === 'tts') {
    addFact(facts, 'Judul', payload.title || result.title);
    if (hasOwn(result, 'parts_completed') || hasOwn(result, 'parts')) {
      facts.push({ label: 'Bagian', value: String(result.parts_completed ?? result.parts) });
    }
    addFact(facts, 'Status', result.status);
    return facts;
  }

  if (kind === 'safelink_resolve') {
    addFact(facts, 'URL tujuan', result.destination_url, { mono: true });
    addFact(facts, 'Host', result.host);
    addFact(facts, 'Status', result.status);
    return facts;
  }

  if (kind === 'backup_verify') {
    const report = result.report && typeof result.report === 'object' ? (result.report as AnyRecord) : result;
    addFact(facts, 'Status verifikasi', report.status);
    addFact(facts, 'Profil', report.profile || job.profile);
    addFact(facts, 'Worker', report.worker || job.worker);
    addFact(facts, 'Run ID', report.run_id, { mono: true });
    addFact(facts, 'Integritas', report.integrity);
    addFact(facts, 'Dekripsi', report.decryption);
    if (hasOwn(report, 'part_count')) {
      facts.push({ label: 'Jumlah part', value: String(countValue(report.part_count)) });
    }
    return facts;
  }

  if (kind === 'pikpak_download') {
    const pk = (job.progress?.pikpak && typeof job.progress.pikpak === 'object'
      ? job.progress.pikpak
      : result.pikpak && typeof result.pikpak === 'object'
        ? result.pikpak
        : result) as AnyRecord;
    addFact(facts, 'Akun', pk.account_label || payload.account_label);
    addFact(facts, 'Folder tujuan', pk.target_dir || payload.directory, { mono: true });
    if (hasOwn(pk, 'total_files')) facts.push({ label: 'Total file', value: String(countValue(pk.total_files)) });
    if (hasOwn(pk, 'total_folders')) facts.push({ label: 'Total folder', value: String(countValue(pk.total_folders)) });
    if (hasOwn(pk, 'total_bytes')) {
      facts.push({ label: 'Ukuran selesai', value: `${formatBytes(pk.completed_bytes || 0)} / ${formatBytes(pk.total_bytes || 0)}` });
    }
    return facts;
  }

  for (const [key, value] of Object.entries(result)) {
    if (SKIPPED_GENERIC_RESULT_KEYS.has(key)) continue;
    if (isLite && /(log|output|command|progress|stdout|stderr)/i.test(key)) continue;
    if (value === null || value === undefined || value === '' || typeof value === 'object') continue;
    addFact(facts, formatKeyLabel(key), value, { forceZero: typeof value === 'number' });
  }
  return facts;
}

export function extractFailedItems(job: AnyRecord | null | undefined): FailedJobItem[] {
  if (!job || typeof job !== 'object') return [];
  const kind = String(job.kind || '');
  const payload = job.payload && typeof job.payload === 'object' ? (job.payload as AnyRecord) : {};
  const result = unwrapResult(job);

  if (kind === 'utility') {
    const utility = String(payload.utility || result.utility || '');
    if (utility === 'extract') {
      const candidates: AnyRecord[] = [];
      if (Array.isArray(result.archive_results)) {
        for (const entry of result.archive_results) {
          if (entry && typeof entry === 'object') candidates.push(entry as AnyRecord);
        }
      }
      if (Array.isArray(result.details)) {
        for (const detail of result.details) {
          if (detail && typeof detail === 'object' && Array.isArray(detail.archive_results)) {
            for (const nested of detail.archive_results) {
              if (nested && typeof nested === 'object') {
                candidates.push({
                  ...(detail.folder ? { folder: detail.folder } : {}),
                  ...(nested as AnyRecord)
                });
              }
            }
          }
        }
      }
      if (Array.isArray(result.summary?.failed_archives)) {
        for (const entry of result.summary.failed_archives) {
          if (entry && typeof entry === 'object') candidates.push(entry as AnyRecord);
        }
      }

      const deduped = new Map<string, AnyRecord>();
      const failedFoldersWithArchive = new Set<string>();
      for (let i = 0; i < candidates.length; i += 1) {
        const entry = candidates[i];
        const status = String(entry.status || '');
        const cleanupStatus = String(entry.cleanup_status || '');
        const isProblem =
          status !== 'succeeded' ||
          Boolean(entry.partial) ||
          cleanupStatus === 'failed' ||
          cleanupStatus === 'cleanup_failed';
        if (!isProblem) continue;
        const pathVal = String(entry.path || '');
        const nameVal = String(entry.name || '');
        const key = pathVal || nameVal ? `${pathVal}::${nameVal}` : `__anon__::${i}`;
        const existing = deduped.get(key);
        if (!existing) {
          deduped.set(key, { ...entry });
        } else {
          const merged: AnyRecord = { ...existing };
          if (entry.folder && !merged.folder) merged.folder = entry.folder;
          for (const [k, v] of Object.entries(entry)) {
            if (v !== undefined && v !== null && v !== '' && (merged[k] === undefined || merged[k] === null || merged[k] === '')) {
              merged[k] = v;
            }
          }
          deduped.set(key, merged);
        }
      }

      const items: FailedJobItem[] = [];
      for (const entry of deduped.values()) {
        if (entry.folder) failedFoldersWithArchive.add(String(entry.folder));
        const status = String(entry.status || 'failed');
        const passLabel = entry.pass === 'retry' ? 'Retry pool' : entry.pass ? 'Password awal' : '';
        const meta = [
          passLabel,
          entry.attempt_count !== undefined ? `${entry.attempt_count} percobaan` : '',
          entry.cleanup_status === 'failed' ? 'Hasil diekstrak, arsip sumber belum terhapus' : ''
        ].filter(Boolean);
        items.push({
          name: String(entry.name || entry.path || 'Arsip'),
          status,
          statusLabel: entry.partial ? 'Parsial' : status === 'succeeded' ? 'Cleanup gagal' : 'Gagal',
          path: typeof entry.path === 'string' ? entry.path : undefined,
          folder: typeof entry.folder === 'string' ? entry.folder : undefined,
          error: typeof entry.error === 'string' ? entry.error : undefined,
          meta,
          raw: entry
        });
      }

      if (result.failed && typeof result.failed === 'object' && !Array.isArray(result.failed)) {
        for (const [folderPath, reason] of Object.entries(result.failed as Record<string, unknown>)) {
          if (failedFoldersWithArchive.has(folderPath)) continue;
          items.push({
            name: folderPath,
            status: 'failed',
            statusLabel: 'Gagal',
            folder: folderPath,
            error: textValue(reason),
            meta: [],
            raw: { folder: folderPath, error: reason }
          });
        }
      }
      return items;
    }

    if (MEDIA_UTILITIES.has(utility)) {
      const items: FailedJobItem[] = [];
      if (Array.isArray(result.details)) {
        for (const entry of result.details) {
          if (!entry || typeof entry !== 'object') continue;
          const status = String(entry.status || '');
          if (status === 'succeeded' || status === 'skipped') continue;
          const fullFile = String(entry.file || entry.path || entry.name || 'File');
          const shortName = fullFile.split('/').pop() || fullFile;
          items.push({
            name: shortName,
            status: status || 'failed',
            statusLabel: 'Gagal',
            path: fullFile,
            error: typeof entry.error === 'string' ? entry.error : undefined,
            reason: typeof entry.reason === 'string' ? entry.reason : undefined,
            meta: [],
            raw: entry as AnyRecord
          });
        }
      }
      if (!items.length && result.failed && typeof result.failed === 'object' && !Array.isArray(result.failed)) {
        for (const [filePath, reason] of Object.entries(result.failed as Record<string, unknown>)) {
          const shortName = filePath.split('/').pop() || filePath;
          items.push({
            name: shortName,
            status: 'failed',
            statusLabel: 'Gagal',
            path: filePath,
            error: textValue(reason),
            meta: [],
            raw: { file: filePath, error: reason }
          });
        }
      }
      return items;
    }

    const items: FailedJobItem[] = [];
    if (result.failed && typeof result.failed === 'object' && !Array.isArray(result.failed)) {
      for (const [target, reason] of Object.entries(result.failed as Record<string, unknown>)) {
        items.push({
          name: target,
          status: 'failed',
          statusLabel: 'Gagal',
          folder: target,
          error: textValue(reason),
          meta: [],
          raw: { folder: target, error: reason }
        });
      }
    }
    return items;
  }

  if (kind === 'storage_upload') {
    const rawItems = Array.isArray(result.items) ? result.items : [];
    const items: FailedJobItem[] = [];
    for (let index = 0; index < rawItems.length; index += 1) {
      const item = rawItems[index];
      if (!item || typeof item !== 'object' || isRoutineStorageItem(item as AnyRecord)) continue;
      const status = String(item.status || '');
      const cleanupStatus = String(item.cleanup_status || '');
      const meta: string[] = [];
      if (item.upload_status) meta.push(`Upload: ${storageStatusLabel(String(item.upload_status))}`);
      if (cleanupStatus && cleanupStatus !== 'not_requested') meta.push(`Sumber: ${storageStatusLabel(cleanupStatus)}`);
      if (item.profile) meta.push(`Upload ${item.profile}`);
      items.push({
        name: String(item.name || item.path || `File ${index + 1}`),
        status: status || 'unknown',
        statusLabel: storageStatusLabel(status || 'unknown'),
        path: typeof item.path === 'string' ? item.path : undefined,
        error: typeof item.error === 'string' ? item.error : undefined,
        errorCode: typeof item.error_code === 'string' ? item.error_code : undefined,
        reason: typeof item.reason === 'string' ? item.reason : undefined,
        profile: typeof item.profile === 'string' ? item.profile : undefined,
        meta,
        originalIndex: index,
        raw: item as AnyRecord
      });
    }
    return items;
  }

  if (kind === 'storage_download') {
    const rawItems = Array.isArray(result.items) ? result.items : [];
    const items: FailedJobItem[] = [];
    for (let index = 0; index < rawItems.length; index += 1) {
      const item = rawItems[index];
      if (!item || typeof item !== 'object') continue;
      const dlStatus = String(item.download_status || '');
      const linkStatus = String(item.link_status || '');
      if (dlStatus === 'succeeded' && linkStatus !== 'failed' && !item.error) continue;
      const meta: string[] = [];
      if (linkStatus === 'failed') meta.push('Link gagal dibuat');
      else if (linkStatus === 'not_created') meta.push('Link tidak dibuat');
      items.push({
        name: String(item.name || `File ${index + 1}`),
        status: dlStatus || 'failed',
        statusLabel: dlStatus === 'succeeded' ? 'Link gagal dibuat' : dlStatus === 'cancelled' ? 'Dibatalkan' : 'Download gagal',
        path: typeof item.relative_path === 'string' ? item.relative_path : undefined,
        error: typeof item.error === 'string' ? item.error : undefined,
        meta,
        originalIndex: index,
        raw: item as AnyRecord
      });
    }
    return items;
  }

  if (kind === 'storage_rclone_manage' || kind === 'chat_send') {
    const rawItems = Array.isArray(result.items) ? result.items : [];
    const items: FailedJobItem[] = [];
    for (let index = 0; index < rawItems.length; index += 1) {
      const item = rawItems[index];
      if (!item || typeof item !== 'object' || isRoutineStorageItem(item as AnyRecord)) continue;
      const status = String(item.status || '');
      const cleanupStatus = String(item.cleanup_status || '');
      const meta: string[] = [];
      if (item.profile) meta.push(`Profil ${item.profile}`);
      if (item.target_path) meta.push(`Tujuan: ${item.target_path}`);
      if (cleanupStatus && cleanupStatus !== 'not_requested') meta.push(`Sumber: ${storageStatusLabel(cleanupStatus)}`);
      items.push({
        name: String(item.name || item.path || `Item ${index + 1}`),
        status: status || 'failed',
        statusLabel: kind === 'chat_send'
          ? (status === 'ambiguous' ? 'Belum pasti' : status === 'cancelled' ? 'Dibatalkan' : 'Gagal')
          : storageStatusLabel(status || 'unknown'),
        path: typeof item.path === 'string' ? item.path : undefined,
        error: typeof item.error === 'string' ? item.error : undefined,
        errorCode: typeof item.error_code === 'string' ? item.error_code : undefined,
        profile: typeof item.profile === 'string' ? item.profile : undefined,
        meta,
        originalIndex: index,
        raw: item as AnyRecord
      });
    }
    return items;
  }

  if (kind === 'download') {
    const rawResults = Array.isArray(result.results) ? result.results : [];
    return rawResults
      .filter((entry: unknown): entry is AnyRecord => {
        if (!entry || typeof entry !== 'object') return false;
        const st = String((entry as AnyRecord).status || '');
        return !['succeeded', 'success', 'success_deleted', 'skipped'].includes(st) || Boolean((entry as AnyRecord).error);
      })
      .map((entry, idx) => ({
        name: String(entry.name || entry.file || entry.json_path || entry.url || `Item ${idx + 1}`),
        status: String(entry.status || 'failed'),
        statusLabel: 'Gagal',
        path: typeof entry.path === 'string' ? entry.path : undefined,
        error: typeof entry.error === 'string' ? entry.error : undefined,
        errorCode: typeof entry.code === 'string' ? entry.code : undefined,
        meta: [],
        raw: entry
      }));
  }

  if (kind === 'artifact_delete') {
    const rawFailed = Array.isArray(result.failed) ? result.failed : [];
    return rawFailed
      .filter((entry: unknown): entry is AnyRecord => Boolean(entry && typeof entry === 'object'))
      .map((entry, idx) => ({
        name: String(entry.artifact_key || entry.name || `Artifact ${idx + 1}`),
        status: 'failed',
        statusLabel: 'Gagal hapus',
        error: typeof entry.error === 'string' ? entry.error : undefined,
        errorCode: typeof entry.reason_code === 'string' ? entry.reason_code : undefined,
        meta: [],
        raw: entry
      }));
  }

  if (kind === 'leave') {
    const rawFailed = Array.isArray(result.failed)
      ? result.failed
      : result.failed && typeof result.failed === 'object'
        ? Object.entries(result.failed as Record<string, unknown>).map(([chat, err]) => ({ chat, error: err }))
        : [];
    return rawFailed.map((entry: AnyRecord, idx: number) => ({
      name: String(entry.chat || entry.title || entry.id || `Chat ${idx + 1}`),
      status: 'failed',
      statusLabel: 'Gagal keluar',
      error: entry.error ? textValue(entry.error) : undefined,
      meta: [],
      raw: entry
    }));
  }

  if (kind === 'tdl_access_verify') {
    const profiles = Array.isArray(result.profiles) ? result.profiles : [];
    return profiles
      .filter((entry: unknown): entry is AnyRecord => Boolean(entry && typeof entry === 'object' && !(entry as AnyRecord).ready))
      .map((entry, idx) => ({
        name: String(entry.profile || entry.name || `Profil ${idx + 1}`),
        status: 'failed',
        statusLabel: 'Belum siap',
        error: typeof entry.error === 'string' ? entry.error : undefined,
        errorCode: typeof entry.reason_code === 'string' ? entry.reason_code : undefined,
        meta: [],
        raw: entry
      }));
  }

  return [];
}

export function extractPublicLinks(job: AnyRecord | null | undefined): PublicDownloadLinkItem[] {
  if (!job || job.kind !== 'storage_download') return [];
  const result = unwrapResult(job);
  const items = Array.isArray(result.items) ? result.items : [];
  return items
    .filter((item: unknown): item is AnyRecord => Boolean(item && typeof item === 'object' && typeof (item as AnyRecord).public_url === 'string' && (item as AnyRecord).public_url.trim()))
    .map((item, idx) => ({
      name: String(item.name || `File ${idx + 1}`),
      relativePath: typeof item.relative_path === 'string' ? item.relative_path : undefined,
      publicUrl: String(item.public_url),
      downloadStatus: String(item.download_status || 'succeeded'),
      linkStatus: String(item.link_status || 'succeeded'),
      error: typeof item.error === 'string' ? item.error : undefined,
      raw: item
    }));
}

function buildCommandExcerpt(event: AnyRecord, maxLines: number, title: string): ErrorLogExcerpt {
  const res = event.result || {};
  const cleaned = cleanWorkerLogLines(res.output_tail);
  const rc = typeof res.returncode === 'number'
    ? res.returncode
    : res.returncode !== undefined && res.returncode !== null && Number.isFinite(Number(res.returncode))
      ? Number(res.returncode)
      : null;
  return {
    source: 'command',
    title,
    command: Array.isArray(res.command) ? res.command.map(String).map(operatorTdlLogText).join(' ') : undefined,
    lines: cleaned.slice(-maxLines),
    returncode: rc,
    durationSeconds: typeof res.duration_seconds === 'number' ? res.duration_seconds : null,
    truncated: Boolean(res.output_truncated) || cleaned.length > maxLines
  };
}

export function extractErrorLogExcerpt(
  job: AnyRecord | null | undefined,
  events: AnyRecord[] = [],
  liveLogLines: unknown = null,
  options?: { maxLines?: number; logOrder?: 'newest_first' | 'oldest_first' }
): ErrorLogExcerpt {
  const status = String(job?.status || '');
  if (!job || (!['failed', 'cancelled'].includes(status) && !job.error)) {
    return { source: 'none', title: '', lines: [], truncated: false };
  }
  const maxLines = Math.max(1, options?.maxLines ?? 15);
  const newestFirstEvents = [...(Array.isArray(events) ? events : [])].sort(
    (left, right) => Number(right?.sequence || 0) - Number(left?.sequence || 0)
  );

  const failedCommand = newestFirstEvents.find((event) => {
    if (event?.event_type !== 'command.completed') return false;
    const rc = Number(event?.result?.returncode);
    const tail = cleanWorkerLogLines(event?.result?.output_tail);
    return Number.isFinite(rc) && rc !== 0 && tail.length > 0;
  });

  if (failedCommand) {
    return buildCommandExcerpt(failedCommand, maxLines, 'Output Command Gagal');
  }

  const latestLogSnapshot = newestFirstEvents.find(
    (event) => event?.event_type === 'log.snapshot' && Array.isArray(event?.result?.log?.lines)
  );
  const cleanedLive = cleanWorkerLogLines(liveLogLines);
  const rawSnapshotLines = latestLogSnapshot?.result?.log?.lines;
  const cleanedSnapshot = cleanWorkerLogLines(rawSnapshotLines);
  const activeLines = cleanedLive.length ? cleanedLive : cleanedSnapshot;
  if (activeLines.length > 0) {
    const order = cleanedLive.length
      ? (options?.logOrder || 'newest_first')
      : (latestLogSnapshot?.result?.log?.order === 'oldest_first' ? 'oldest_first' : 'newest_first');
    const sliced = order === 'newest_first' ? activeLines.slice(0, maxLines) : activeLines.slice(-maxLines);
    return {
      source: 'log_snapshot',
      title: 'Cuplikan Log Error',
      lines: sliced,
      truncated: Boolean(latestLogSnapshot?.result?.log?.truncated) || activeLines.length > maxLines
    };
  }

  const anyCommand = newestFirstEvents.find(
    (event) => event?.event_type === 'command.completed' && cleanWorkerLogLines(event?.result?.output_tail).length > 0
  );
  if (anyCommand) {
    return buildCommandExcerpt(anyCommand, maxLines, 'Output Command Terakhir');
  }

  const errorMessages: string[] = [];
  for (const event of newestFirstEvents) {
    const msg = event?.error?.message;
    if (typeof msg === 'string' && msg.trim()) {
      const formatted = operatorTdlLogText(msg.trim());
      if (!errorMessages.includes(formatted)) errorMessages.push(formatted);
    }
    if (errorMessages.length >= maxLines) break;
  }
  if (errorMessages.length === 0 && typeof job.error?.message === 'string' && job.error.message.trim()) {
    errorMessages.push(operatorTdlLogText(job.error.message.trim()));
  }
  if (errorMessages.length > 0) {
    return {
      source: 'event',
      title: 'Detail Error Terakhir',
      lines: errorMessages,
      truncated: false
    };
  }

  return { source: 'none', title: '', lines: [], truncated: false };
}
