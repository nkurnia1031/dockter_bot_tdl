import { api, post } from '$lib/api';
import {
  detectQuickDownloadProvider,
  type QuickDownloadOpenOptions,
  type QuickDownloadResult,
  type ResolvedProvider,
} from '$lib/quick-download.svelte';

export type GatewayJobLike = Record<string, any>;
export type Aria2LinkAction = 'pause' | 'resume' | 'cancel' | 'remove' | 'retry' | 'route';
export type PikpakAction = 'pause' | 'resume' | 'cancel';

const SLICEDRIVE_HOST_RE = /^(?:[a-z0-9-]+\.)*slicedrive\.my\.id$/i;
const EXTRA_TERABOX_HOSTS = new Set([
  'dm.1024tera.com',
  'nephobox.com',
  'www.nephobox.com',
]);

export type GetlinkQuickDownloadTarget = {
  url: string;
  provider: Exclude<ResolvedProvider, 'getlink'>;
  serviceLabel: string;
};

export function generateIdempotencyKey(prefix = 'act'): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `${prefix}-${crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function cleanHttpUrl(rawUrl: string | null | undefined): string {
  const candidate = String(rawUrl || '')
    .trim()
    .replace(/[\u2026]+$/g, '')
    .replace(/(?:%e2%80%a6)+$/i, '');
  if (!candidate) return '';
  try {
    const parsed = new URL(candidate);
    if (
      (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') ||
      !parsed.hostname ||
      parsed.username ||
      parsed.password
    ) {
      return '';
    }
    return parsed.href;
  } catch {
    return '';
  }
}

/**
 * Returns a Quick Download target when `rawUrl` belongs to any registered
 * download/resolver service (TeraBox, Yandex Disk, PikPak, Bunkr,
 * Tribunvideo/twgd, SliceDrive, or UC Drive).
 */
export function getlinkQuickDownloadTarget(
  rawUrl: string | null | undefined
): GetlinkQuickDownloadTarget | null {
  const url = cleanHttpUrl(rawUrl);
  if (!url) return null;
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  const host = parsed.hostname.toLowerCase();
  const provider = detectQuickDownloadProvider(url);
  if (!provider || provider === 'getlink') return null;

  if (provider === 'terabox' || EXTRA_TERABOX_HOSTS.has(host)) {
    const segments = parsed.pathname.split('/').filter(Boolean);
    const hasShare =
      (segments.length === 2 && segments[0].toLowerCase() === 's' && Boolean(segments[1])) ||
      (parsed.pathname.toLowerCase().startsWith('/sharing/link') &&
        Boolean(parsed.searchParams.get('surl')?.trim()));
    if (!hasShare) return null;
    return { url, provider: 'terabox', serviceLabel: 'TeraBox' };
  }
  if (provider === 'yandex') {
    const segments = parsed.pathname.split('/').filter(Boolean);
    const hasYandexShare =
      (segments.length >= 2 && (segments[0] === 'd' || segments[0] === 'i') && Boolean(segments[1])) ||
      (segments[0] === 'public' && Boolean(parsed.searchParams.get('hash')?.trim()));
    if (!hasYandexShare) return null;
    return { url, provider: 'yandex', serviceLabel: 'Yandex Disk' };
  }
  if (provider === 'pikpak') {
    const segments = parsed.pathname.split('/').filter(Boolean);
    if (segments.length < 2 || segments[0].toLowerCase() !== 's') return null;
    return { url, provider: 'pikpak', serviceLabel: 'PikPak' };
  }
  if (provider === 'bunkr') {
    const segments = parsed.pathname.split('/').filter(Boolean);
    if (segments.length < 2 || !['a', 'f', 'v'].includes(segments[segments.length - 2].toLowerCase())) {
      return null;
    }
    return { url, provider: 'bunkr', serviceLabel: 'Bunkr' };
  }
  if (provider === 'ucdrive') {
    return { url, provider: 'ucdrive', serviceLabel: 'UC Drive' };
  }
  if (provider === 'vidoy') {
    return { url, provider: 'vidoy', serviceLabel: 'Vidoy' };
  }
  if (SLICEDRIVE_HOST_RE.test(host)) {
    const fragmentId = parsed.hash.replace(/^#\/?/, '').trim();
    if (fragmentId) {
      return { url, provider: 'slicedrive', serviceLabel: 'SliceDrive' };
    }
    return null;
  }
  return null;
}

/**
 * Deduplicates non-null Getlink Quick Download targets by URL while preserving order.
 */
export function collectBatchQuickDownloadTargets(
  targets: ReadonlyArray<GetlinkQuickDownloadTarget | null | undefined>
): GetlinkQuickDownloadTarget[] {
  const seen = new Set<string>();
  const unique: GetlinkQuickDownloadTarget[] = [];
  for (const target of targets) {
    if (!target || !target.url || seen.has(target.url)) continue;
    seen.add(target.url);
    unique.push(target);
  }
  return unique;
}

/**
 * Builds QuickDownloadOpenOptions for one or more Getlink download targets.
 * Multiple targets join into newline-separated URLs with provider='auto' so
 * QuickDownloadWizard automatically launches Multi-Link Batch Mode.
 */
export function buildBatchQuickDownloadOpenOptions(
  targets: ReadonlyArray<GetlinkQuickDownloadTarget | null | undefined>,
  onQueued?: (result: QuickDownloadResult) => void
): QuickDownloadOpenOptions | null {
  const unique = collectBatchQuickDownloadTargets(targets);
  if (!unique.length) return null;
  if (unique.length === 1) {
    return {
      url: unique[0].url,
      provider: unique[0].provider,
      autoInspect: true,
      onQueued,
    };
  }
  return {
    url: unique.map((item) => item.url).join('\n'),
    provider: 'auto',
    autoInspect: true,
    onQueued,
  };
}

export function isGatewayJobActive(job: GatewayJobLike): boolean {
  return ['queued', 'dispatched', 'running', 'paused'].includes(String(job?.status || ''));
}

export function isGatewayJobRetryable(job: GatewayJobLike): boolean {
  if (!job || isGatewayJobActive(job)) return false;
  if (job.retryable === true) return true;
  const kind = String(job.kind || '');
  const status = String(job.status || '');
  if (kind === 'export' && ['succeeded', 'failed', 'cancelled'].includes(status)) return true;
  if (kind === 'tts' && status === 'failed') return true;
  if (kind === 'storage_transfer' && ['failed', 'cancelled'].includes(status)) return true;
  if (kind === 'safelink_resolve' && ['failed', 'cancelled'].includes(status)) return true;
  if (kind === 'pikpak_download' && status === 'failed') {
    const provider = String(job.payload?.provider || '').toLowerCase();
    const shareId = String(job.payload?.share_id || '').trim();
    const selections = job.payload?.selections;
    return (provider === 'terabox' || provider === 'yandex') && Boolean(shareId) && Array.isArray(selections) && selections.length > 0;
  }
  return false;
}

export function canPauseGatewayJob(job: GatewayJobLike): boolean {
  if (!job || !isGatewayJobActive(job)) return false;
  const status = String(job.status || '');
  if (status === 'paused') return false;
  if (job.kind === 'export' && Boolean(job.payload?.quick_mode)) return true;
  if (job.kind === 'tts') return true;
  if (job.kind === 'pikpak_download' && Boolean(job.worker) && Boolean(job.payload?.batch_id || job.progress?.pikpak?.batch_id)) {
    return Number(job.progress?.pikpak?.pausable_count ?? 1) > 0;
  }
  return false;
}

export function canResumeGatewayJob(job: GatewayJobLike): boolean {
  if (!job) return false;
  const status = String(job.status || '');
  if (status === 'paused') {
    return (
      (job.kind === 'export' && Boolean(job.payload?.quick_mode)) ||
      job.kind === 'tts' ||
      job.kind === 'pikpak_download'
    );
  }
  if (
    job.kind === 'pikpak_download' &&
    isGatewayJobActive(job) &&
    Number(job.progress?.pikpak?.resumable_count || 0) > 0
  ) {
    return true;
  }
  return false;
}

export function retryConfirmationMessage(job: GatewayJobLike): string | null {
  const kind = String(job.kind || '');
  if (kind === 'storage_transfer') {
    return 'Retry hanya mengulang leg tujuan atau cleanup sumber yang belum selesai tanpa menyalin ulang tujuan yang sudah selesai. Lanjutkan?';
  }
  if (kind === 'storage_upload') {
    return 'Retry hanya mengirim file yang dipastikan belum diterima Telegram. File dengan hasil ambigu tidak ikut dikirim. Lanjutkan?';
  }
  if (kind === 'chat_send') {
    return 'Retry hanya mengirim file yang dipastikan gagal sebelum terkirim. File ambigu tidak akan diulang. Lanjutkan?';
  }
  if (String(job.status || '') === 'succeeded') {
    if (kind === 'tts') return 'Kirim ulang audio TTS ke chat tujuan?';
    if (job.payload?.quick_mode) return 'Jalankan ulang Quick Mode dari export awal?';
    return 'Jalankan ulang job ini dari awal?';
  }
  return null;
}

export async function retryGatewayJob(job: GatewayJobLike): Promise<unknown> {
  const id = encodeURIComponent(String(job.id));
  const kind = String(job.kind || '');
  if (kind === 'storage_transfer') {
    return post(`/storage/transfer/jobs/${id}/retry`);
  }
  if (kind === 'chat_send') {
    return api(`/chat-send/jobs/${id}/retry`, {
      method: 'POST',
      headers: { 'Idempotency-Key': generateIdempotencyKey('chat-retry') },
      body: JSON.stringify({}),
    });
  }
  if (kind === 'safelink_resolve') {
    return api(`/safelink/jobs/${id}/retry`, {
      method: 'POST',
      headers: { 'Idempotency-Key': generateIdempotencyKey('safelink-retry') },
      body: JSON.stringify({}),
    });
  }
  if (kind === 'tts') {
    return post(`/tts/jobs/${id}/retry`);
  }
  if (kind === 'pikpak_download') {
    return api(`/pikpak/jobs/${id}/retry`, { method: 'POST' });
  }
  return post(`/jobs/${id}/retry`);
}

export async function cancelGatewayJob(jobId: string): Promise<unknown> {
  return post(`/jobs/${encodeURIComponent(jobId)}/cancel`);
}

export async function pauseGatewayJob(job: GatewayJobLike): Promise<unknown> {
  if (job.kind === 'pikpak_download') {
    const batchId = String(job.payload?.batch_id || job.progress?.pikpak?.batch_id || '').trim();
    const worker = String(job.worker || '').trim();
    if (worker && batchId) {
      return controlPikpakBatch(worker, batchId, 'pause');
    }
  }
  return post(`/jobs/${encodeURIComponent(String(job.id))}/pause`);
}

export async function resumeGatewayJob(job: GatewayJobLike): Promise<unknown> {
  if (job.kind === 'pikpak_download') {
    const batchId = String(job.payload?.batch_id || job.progress?.pikpak?.batch_id || '').trim();
    const worker = String(job.worker || '').trim();
    if (worker && batchId) {
      return controlPikpakBatch(worker, batchId, 'resume');
    }
  }
  return post(`/jobs/${encodeURIComponent(String(job.id))}/resume`);
}

export async function archiveGatewayJob(jobId: string): Promise<unknown> {
  return post(`/jobs/${encodeURIComponent(jobId)}/archive`);
}

export async function restoreGatewayJob(jobId: string): Promise<unknown> {
  return post(`/jobs/${encodeURIComponent(jobId)}/restore`);
}

export async function purgeGatewayJob(jobId: string): Promise<unknown> {
  return api(`/jobs/${encodeURIComponent(jobId)}`, { method: 'DELETE' });
}

export async function reconcileGatewayJob(jobId: string, itemIndex?: number): Promise<unknown> {
  const qs = typeof itemIndex === 'number' ? `?item_index=${itemIndex}` : '';
  return post(`/jobs/${encodeURIComponent(jobId)}/reconcile${qs}`);
}

export async function retryStorageUploadItem(jobId: string, itemIndex: number): Promise<unknown> {
  return post(`/jobs/${encodeURIComponent(jobId)}/retry?item_index=${itemIndex}`);
}

export async function controlAria2LinkTask(
  worker: string,
  gid: string,
  action: Aria2LinkAction,
  payload?: Record<string, unknown>
): Promise<unknown> {
  return api(
    `/workers/${encodeURIComponent(worker)}/aria2/links/tasks/${encodeURIComponent(gid)}/${action}`,
    {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    }
  );
}

export async function controlPikpakBatch(
  worker: string,
  batchId: string,
  action: PikpakAction
): Promise<unknown> {
  return api(`/pikpak/workers/${encodeURIComponent(worker)}/batches/${action}`, {
    method: 'POST',
    body: JSON.stringify({ batch_id: batchId }),
  });
}

export async function controlPikpakTask(
  worker: string,
  taskKey: string,
  action: PikpakAction
): Promise<unknown> {
  return api(
    `/pikpak/workers/${encodeURIComponent(worker)}/tasks/${encodeURIComponent(taskKey)}/${action}`,
    { method: 'POST' }
  );
}

export async function cancelGetlinkJob(jobId: string): Promise<unknown> {
  return api(`/decrypt/getlink/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' });
}

export async function retryGetlinkJob(jobId: string): Promise<unknown> {
  return api(`/decrypt/getlink/jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST' });
}

export async function retryShareDownloadJob(downloadJobId: string): Promise<unknown> {
  return api(`/pikpak/jobs/${encodeURIComponent(downloadJobId)}/retry`, { method: 'POST' });
}

export async function cancelWebRecorderJob(jobId: string): Promise<unknown> {
  return api(`/web-recorder/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: 'POST',
    body: JSON.stringify({}),
  });
}

export async function retryWebRecorderJob(jobId: string): Promise<unknown> {
  return api(`/web-recorder/jobs/${encodeURIComponent(jobId)}/retry`, {
    method: 'POST',
    body: JSON.stringify({}),
  });
}

export async function removeWebRecorderJob(jobId: string): Promise<unknown> {
  return api(`/web-recorder/jobs/${encodeURIComponent(jobId)}`, {
    method: 'DELETE',
  });
}

export async function deleteGetlinkJob(jobId: string): Promise<unknown> {
  return api(`/decrypt/getlink/jobs/${encodeURIComponent(jobId)}`, {
    method: 'DELETE',
  });
}

export async function forceRemoveAria2LinkTask(worker: string, gid: string): Promise<unknown> {
  return controlAria2LinkTask(worker, gid, 'remove', { force: true });
}

export type OrphanScanWorkerResult = {
  worker: string;
  ok: boolean;
  checked?: boolean;
  skipped_reason?: string | null;
  error?: string;
  scanned_jobs?: number;
  scanned_pikpak_batches?: number;
  cancelled_job_ids?: string[];
  cancelled_pikpak_batch_ids?: string[];
  skipped_grace_job_ids?: string[];
  skipped_grace_pikpak_batch_ids?: string[];
  errors?: string[];
};

export type OrphanScanAllResponse = {
  workers: OrphanScanWorkerResult[];
  unavailable: string[];
  total_cancelled_jobs: number;
  total_cancelled_pikpak_batches: number;
};

export async function scanWorkerOrphans(worker: string): Promise<OrphanScanWorkerResult>;
export async function scanWorkerOrphans(): Promise<OrphanScanAllResponse>;
export async function scanWorkerOrphans(
  worker?: string
): Promise<OrphanScanWorkerResult | OrphanScanAllResponse> {
  if (worker && worker.trim()) {
    return api<OrphanScanWorkerResult>(
      `/workers/${encodeURIComponent(worker.trim())}/orphan-scan`,
      { method: 'POST', body: JSON.stringify({}) }
    );
  }
  return api<OrphanScanAllResponse>('/workers/orphan-scan', {
    method: 'POST',
    body: JSON.stringify({}),
  });
}
