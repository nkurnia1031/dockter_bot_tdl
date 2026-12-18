import * as apiClient from '$lib/api';

function getApiConditional(): typeof apiClient.apiConditional | undefined {
  try {
    const candidate = apiClient.apiConditional;
    return typeof candidate === 'function' ? candidate : undefined;
  } catch {
    return undefined;
  }
}

async function fetchConditional<T>(
  path: string,
  etag?: string | null,
  init: apiClient.ApiRequestInit = {}
): Promise<apiClient.ConditionalApiResult<T>> {
  const conditional = getApiConditional();
  if (conditional) {
    return conditional<T>(path, etag, init);
  }
  const data = await apiClient.api<T>(path, init);
  return { notModified: false, data, etag: null };
}

export type ExportJob = {
  id: string;
  status: string;
  payload?: Record<string, any>;
  progress?: Record<string, any>;
  result?: { value?: Record<string, any> } & Record<string, any>;
  error?: { message?: string } | null;
};

export type ExportNotice = {
  job: ExportJob;
  chatRefHint?: string;
  quickModeHint?: boolean;
};

type DismissTimerState = {
  timer: ReturnType<typeof setTimeout> | undefined;
  startedAt: number;
  remainingMs: number;
  paused: boolean;
};

export const EXPORT_NOTICE_STORAGE_KEY = 'tme3-export-notices';
export const EXPORT_NOTICE_POLL_MS = 2000;
export const EXPORT_SUCCESS_AUTO_DISMISS_MS = 8000;
export const ACTIVE_EXPORT_STATUSES = ['queued', 'dispatched', 'running'] as const;

const MAX_NOTICES = 4;

export function isExportJob(value: unknown): value is ExportJob {
  if (!value || typeof value !== 'object') return false;
  const job = value as Partial<ExportJob>;
  return typeof job.id === 'string' && Boolean(job.id) && typeof job.status === 'string';
}

export function isActiveExportStatus(status: string): boolean {
  return (ACTIVE_EXPORT_STATUSES as readonly string[]).includes(status);
}

export function exportResultValue(job: ExportJob): Record<string, any> {
  const value = job.result?.value;
  if (value && typeof value === 'object') return value;
  return job.result && typeof job.result === 'object' ? job.result : {};
}

export function exportCompletionText(job: ExportJob): string {
  const value = exportResultValue(job);
  const messages = value.message_count ?? value.exported_count ?? 0;
  if (value.artifact_deleted) return `${messages} pesan · 0 media · JSON dihapus otomatis`;
  const media = value.media_count;
  const mediaText = typeof media === 'number' ? `${media} media` : value.has_media ? 'media tersedia' : '0 media';
  const details = [
    typeof value.photo_count === 'number' ? `${value.photo_count} foto` : '',
    typeof value.video_count === 'number' ? `${value.video_count} video` : ''
  ].filter(Boolean).join(' · ');
  return `${messages} pesan · ${mediaText}${details ? ` · ${details}` : ''}`;
}

export function quickCompletionDetails(value: Record<string, any>): string {
  if (!value.quick_mode) return '';
  const archiveCount = Array.isArray(value.archive_names) ? value.archive_names.length : 0;
  const parts = ['Quick Mode'];
  if (archiveCount) parts.push(`${archiveCount} arsip`);
  if (value.thumbnail_name) parts.push(`thumbnail ${value.thumbnail_name}`);
  if (value.thumbnail_uploaded_as_photo) parts.push('thumbnail sebagai foto');
  if (value.storage_folder) parts.push(String(value.storage_folder));
  if (value.rclone_uploaded_count) {
    parts.push(`${value.rclone_uploaded_count} arsip ke ${value.rclone_destination || 'Google Drive'}`);
  }
  return parts.join(' / ');
}

export function exportQuickAction(notice: ExportNotice): { href: string; label: string } | null {
  if (notice.job.status !== 'succeeded') return null;
  const value = exportResultValue(notice.job);
  const quick = Boolean(value.quick_mode || notice.job.payload?.quick_mode || notice.quickModeHint);
  if (quick) return { href: '/quick-mode/', label: 'Buka Quick Mode' };
  if (value.artifact_deleted) return null;
  const jobId = String(notice.job.id || '').trim();
  const href = jobId
    ? `/export-download/?tab=download&export_job_id=${encodeURIComponent(jobId)}`
    : '/export-download/?tab=download';
  return { href, label: 'Buka Download' };
}

function readStoredIds(): string[] {
  if (typeof sessionStorage === 'undefined') return [];
  try {
    const saved = JSON.parse(sessionStorage.getItem(EXPORT_NOTICE_STORAGE_KEY) || '[]');
    return Array.isArray(saved)
      ? saved.filter((id): id is string => typeof id === 'string' && Boolean(id.trim())).slice(0, MAX_NOTICES)
      : [];
  } catch {
    return [];
  }
}

class ExportNoticesStore {
  items = $state<ExportNotice[]>([]);

  private pollTimer: ReturnType<typeof setTimeout> | undefined;
  private pollEtag: string | null = null;
  private pollKey = '';
  private pollingInFlight = false;
  private dismissTimers = new Map<string, DismissTimerState>();
  private attachments = 0;
  private hydrated = false;
  private generation = 0;

  private persist(): void {
    if (typeof sessionStorage === 'undefined') return;
    try {
      sessionStorage.setItem(
        EXPORT_NOTICE_STORAGE_KEY,
        JSON.stringify(this.items.map((item) => item.job.id))
      );
    } catch {
      // Ignore storage quota or private-mode errors.
    }
  }

  private clearPollTimer(): void {
    if (this.pollTimer !== undefined) {
      clearTimeout(this.pollTimer);
      this.pollTimer = undefined;
    }
  }

  private clearDismissTimer(jobId: string): void {
    const state = this.dismissTimers.get(jobId);
    if (state?.timer !== undefined) clearTimeout(state.timer);
    this.dismissTimers.delete(jobId);
  }

  private scheduleAutoDismiss(jobId: string, delayMs = EXPORT_SUCCESS_AUTO_DISMISS_MS): void {
    this.clearDismissTimer(jobId);
    const state: DismissTimerState = {
      timer: undefined,
      startedAt: Date.now(),
      remainingMs: delayMs,
      paused: false
    };
    state.timer = setTimeout(() => {
      this.dismissTimers.delete(jobId);
      this.dismiss(jobId);
    }, delayMs);
    this.dismissTimers.set(jobId, state);
  }

  pauseAutoDismiss(jobId: string): void {
    const state = this.dismissTimers.get(jobId);
    if (!state || state.paused) return;
    if (state.timer !== undefined) {
      clearTimeout(state.timer);
      state.timer = undefined;
    }
    state.remainingMs = Math.max(500, state.remainingMs - (Date.now() - state.startedAt));
    state.paused = true;
  }

  resumeAutoDismiss(jobId: string): void {
    const state = this.dismissTimers.get(jobId);
    if (!state || !state.paused) return;
    const notice = this.items.find((item) => item.job.id === jobId);
    if (!notice || notice.job.status !== 'succeeded') {
      this.clearDismissTimer(jobId);
      return;
    }
    state.paused = false;
    state.startedAt = Date.now();
    state.timer = setTimeout(() => {
      this.dismissTimers.delete(jobId);
      this.dismiss(jobId);
    }, state.remainingMs);
  }

  private activeIds(): string[] {
    return this.items
      .filter((item) => isActiveExportStatus(item.job.status))
      .map((item) => item.job.id);
  }

  private isVisible(): boolean {
    return typeof document === 'undefined' || document.visibilityState === 'visible';
  }

  private schedulePoll(): void {
    this.clearPollTimer();
    if (!this.isVisible()) return;
    if (!this.activeIds().length) return;
    const gen = this.generation;
    this.pollTimer = setTimeout(() => {
      this.pollTimer = undefined;
      if (gen !== this.generation) return;
      void this.pollActive();
    }, EXPORT_NOTICE_POLL_MS);
  }

  remember(job: ExportJob, hints?: { chatRef?: string; quickMode?: boolean }): void {
    if (!isExportJob(job)) return;
    const existingIndex = this.items.findIndex((item) => item.job.id === job.id);
    if (existingIndex >= 0) {
      const existing = this.items[existingIndex];
      const nextNotice: ExportNotice = {
        job,
        chatRefHint: hints?.chatRef ?? existing.chatRefHint,
        quickModeHint: hints?.quickMode ?? existing.quickModeHint
      };
      this.items = [
        ...this.items.slice(0, existingIndex),
        nextNotice,
        ...this.items.slice(existingIndex + 1)
      ];
    } else {
      const next = [
        { job, chatRefHint: hints?.chatRef, quickModeHint: hints?.quickMode },
        ...this.items
      ];
      const removed = next.slice(MAX_NOTICES);
      for (const dropped of removed) this.clearDismissTimer(dropped.job.id);
      this.items = next.slice(0, MAX_NOTICES);
    }
    this.persist();
    if (job.status === 'succeeded') {
      this.scheduleAutoDismiss(job.id);
    } else {
      this.clearDismissTimer(job.id);
    }
    this.pollEtag = null;
    this.schedulePoll();
  }

  dismiss(jobId: string): void {
    this.clearDismissTimer(jobId);
    const next = this.items.filter((item) => item.job.id !== jobId);
    if (next.length === this.items.length) return;
    this.items = next;
    this.persist();
    this.pollEtag = null;
    if (!this.activeIds().length) this.clearPollTimer();
  }

  async restoreFromStorage(): Promise<void> {
    if (this.hydrated) return;
    this.hydrated = true;
    const saved = readStoredIds();
    if (!saved.length) return;
    const gen = this.generation;
    try {
      const params = new URLSearchParams({
        ids: saved.join(','),
        scope: 'global',
        view: 'summary',
        limit: String(MAX_NOTICES)
      });
      const response = await fetchConditional<{ items?: unknown[] }>(
        `/jobs?${params.toString()}`,
        null,
        { quiet: true }
      );
      if (gen !== this.generation || response.notModified) return;
      const fetched = Array.isArray(response.data?.items)
        ? response.data.items.filter(isExportJob)
        : [];
      const byId = new Map(fetched.map((job) => [job.id, job]));
      const ordered = saved
        .map((id) => byId.get(id))
        .filter((job): job is ExportJob => Boolean(job));
      for (const job of ordered) {
        if (!this.items.some((item) => item.job.id === job.id)) {
          this.items = [...this.items, { job }].slice(0, MAX_NOTICES);
          if (job.status === 'succeeded') this.scheduleAutoDismiss(job.id);
        }
      }
      this.persist();
      this.schedulePoll();
    } catch {
      // Non-fatal on restore; operator can continue normally.
    }
  }

  async pollActive(): Promise<void> {
    if (this.pollingInFlight) return;
    const ids = this.activeIds();
    if (!ids.length) {
      this.clearPollTimer();
      return;
    }
    const gen = this.generation;
    const key = ids.join(',');
    if (key !== this.pollKey) {
      this.pollKey = key;
      this.pollEtag = null;
    }
    this.pollingInFlight = true;
    try {
      const params = new URLSearchParams({
        ids: key,
        scope: 'global',
        view: 'summary',
        limit: String(MAX_NOTICES)
      });
      const response = await fetchConditional<{ items?: unknown[] }>(
        `/jobs?${params.toString()}`,
        this.pollEtag,
        { quiet: true }
      );
      if (gen !== this.generation) return;
      this.pollEtag = response.etag;
      if (!response.notModified) {
        const fetched = Array.isArray(response.data?.items)
          ? response.data.items.filter(isExportJob)
          : [];
        const byId = new Map(fetched.map((job) => [job.id, job]));
        const completedIds: string[] = [];
        let changed = false;
        const updated = this.items.map((notice) => {
          const nextJob = byId.get(notice.job.id);
          if (!nextJob) return notice;
          changed = true;
          const wasActive = isActiveExportStatus(notice.job.status);
          const nowActive = isActiveExportStatus(nextJob.status);
          if (wasActive && !nowActive) {
            completedIds.push(nextJob.id);
            if (nextJob.status === 'succeeded') {
              this.scheduleAutoDismiss(nextJob.id);
            } else {
              this.clearDismissTimer(nextJob.id);
            }
          }
          return { ...notice, job: nextJob };
        });
        if (changed) {
          this.items = updated;
          this.persist();
        }
        if (completedIds.length && typeof window !== 'undefined') {
          window.dispatchEvent(
            new CustomEvent('tme3:export-completed', { detail: { jobIds: completedIds } })
          );
        }
      }
    } catch {
      // Keep notices intact and retry on the next tick.
    } finally {
      this.pollingInFlight = false;
      if (gen === this.generation) {
        this.schedulePoll();
      }
    }
  }

  attach(): () => void {
    this.attachments += 1;
    const onVisibility = () => {
      if (!this.isVisible()) {
        this.clearPollTimer();
        return;
      }
      if (this.activeIds().length) {
        void this.pollActive();
      }
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibility);
    }
    void this.restoreFromStorage();
    return () => {
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibility);
      }
      this.attachments = Math.max(0, this.attachments - 1);
      if (this.attachments === 0) {
        this.clearPollTimer();
      }
    };
  }

  reset(): void {
    this.generation += 1;
    this.clearPollTimer();
    for (const id of [...this.dismissTimers.keys()]) this.clearDismissTimer(id);
    this.items = [];
    this.pollEtag = null;
    this.pollKey = '';
    this.pollingInFlight = false;
    this.hydrated = false;
  }
}

export const exportNotices = new ExportNoticesStore();
