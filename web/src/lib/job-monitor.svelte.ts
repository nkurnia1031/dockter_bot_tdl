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

export type MonitorJob = Record<string, any>;
export type MonitorMetrics = Record<string, any>;

export type PollDelayInput = {
  isLite: boolean;
  pollingMode: 'active' | 'activity';
  view: 'all' | 'active' | 'history';
  visible: boolean;
  hasActive: boolean;
  idleStreak: number;
  reportHasActiveStorageAction: boolean;
  liteReportActive: boolean;
};

type JobsCacheEntry = {
  items: MonitorJob[];
  total?: number;
  next_offset?: number | null;
  etag: string | null;
  fetchedAt: number;
};

type MetricsCacheEntry = {
  data: MonitorMetrics | null;
  etag: string | null;
  fetchedAt: number;
};

export type JobsFetchResult = {
  items: MonitorJob[];
  total?: number;
  next_offset?: number | null;
  notModified: boolean;
};

const METRICS_TTL_MS = 2000;
const ACTIVE_POLL_MS = 2000;
const LITE_POLL_MS = 10_000;
const IDLE_BACKOFF_MS = [10_000, 20_000, 30_000] as const;

export function computePollDelayMs(input: PollDelayInput): number | undefined {
  if (!input.visible) return undefined;
  if (input.view === 'history' && !input.reportHasActiveStorageAction && !input.liteReportActive) {
    return undefined;
  }
  if (input.isLite) {
    return input.hasActive || input.liteReportActive ? LITE_POLL_MS : undefined;
  }
  if (input.reportHasActiveStorageAction || input.hasActive) {
    return ACTIVE_POLL_MS;
  }
  if (input.pollingMode === 'activity') {
    const index = Math.max(0, Math.min(IDLE_BACKOFF_MS.length - 1, Math.trunc(input.idleStreak)));
    return IDLE_BACKOFF_MS[index];
  }
  return undefined;
}

class SharedJobMonitorStore {
  private jobsCache = new Map<string, JobsCacheEntry>();
  private metricsCache = new Map<string, MetricsCacheEntry>();
  private inFlightJobs = new Map<string, Promise<JobsFetchResult>>();
  private inFlightMetrics = new Map<string, Promise<MonitorMetrics | null>>();
  private subscriberCount = 0;
  private version = 0;

  registerSubscriber(): () => void {
    this.subscriberCount += 1;
    let released = false;
    return () => {
      if (released) return;
      released = true;
      this.subscriberCount = Math.max(0, this.subscriberCount - 1);
      if (this.subscriberCount === 0) {
        this.reset();
      }
    };
  }

  invalidate(): void {
    this.version += 1;
    this.jobsCache.clear();
    this.metricsCache.clear();
    this.inFlightJobs.clear();
    this.inFlightMetrics.clear();
  }

  reset(): void {
    this.invalidate();
  }

  async fetchJobs(
    path: string,
    { quiet = false }: { quiet?: boolean } = {}
  ): Promise<JobsFetchResult> {
    const existing = this.inFlightJobs.get(path);
    if (existing) return existing;

    const requestVersion = this.version;
    const cached = this.jobsCache.get(path);
    const request = (async (): Promise<JobsFetchResult> => {
      const response = await fetchConditional<{ items?: MonitorJob[]; total?: number; next_offset?: number | null }>(
        path,
        cached?.etag ?? null,
        { quiet }
      );
      if (response.notModified) {
        const items = cached?.items ?? [];
        const total = cached?.total;
        const next_offset = cached?.next_offset;
        if (requestVersion === this.version) {
          this.jobsCache.set(path, {
            items,
            total,
            next_offset,
            etag: response.etag ?? cached?.etag ?? null,
            fetchedAt: Date.now()
          });
        }
        return { items, total, next_offset, notModified: true };
      }
      const items = Array.isArray(response.data?.items) ? response.data.items : [];
      const total = typeof response.data?.total === 'number' ? response.data.total : undefined;
      const next_offset = response.data?.next_offset;
      if (requestVersion === this.version) {
        this.jobsCache.set(path, {
          items,
          total,
          next_offset,
          etag: response.etag,
          fetchedAt: Date.now()
        });
      }
      return { items, total, next_offset, notModified: false };
    })();

    this.inFlightJobs.set(path, request);
    try {
      return await request;
    } finally {
      if (this.inFlightJobs.get(path) === request) {
        this.inFlightJobs.delete(path);
      }
    }
  }

  async fetchMetrics(
    path: string,
    { quiet = false, force = false }: { quiet?: boolean; force?: boolean } = {}
  ): Promise<MonitorMetrics | null> {
    const existing = this.inFlightMetrics.get(path);
    if (existing) return existing;

    const cached = this.metricsCache.get(path);
    if (!force && cached && Date.now() - cached.fetchedAt < METRICS_TTL_MS) {
      return cached.data;
    }

    const requestVersion = this.version;
    const request = (async (): Promise<MonitorMetrics | null> => {
      const response = await fetchConditional<MonitorMetrics>(
        path,
        cached?.etag ?? null,
        { quiet }
      );
      if (response.notModified) {
        const data = cached?.data ?? null;
        if (requestVersion === this.version) {
          this.metricsCache.set(path, {
            data,
            etag: response.etag ?? cached?.etag ?? null,
            fetchedAt: Date.now()
          });
        }
        return data;
      }
      const data = response.data ?? null;
      if (requestVersion === this.version) {
        this.metricsCache.set(path, {
          data,
          etag: response.etag,
          fetchedAt: Date.now()
        });
      }
      return data;
    })();

    this.inFlightMetrics.set(path, request);
    try {
      return await request;
    } finally {
      if (this.inFlightMetrics.get(path) === request) {
        this.inFlightMetrics.delete(path);
      }
    }
  }
}

export const jobMonitor = new SharedJobMonitorStore();
