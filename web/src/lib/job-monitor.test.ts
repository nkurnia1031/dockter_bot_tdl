import { afterEach, describe, expect, it, vi } from 'vitest';
import { computePollDelayMs, jobMonitor } from './job-monitor.svelte';

describe('shared job monitor store', () => {
  afterEach(() => {
    jobMonitor.reset();
    vi.unstubAllGlobals();
  });

  it('coalesces concurrent metrics requests and reuses short TTL cache', async () => {
    const fetcher = vi.fn(async () => new Response(JSON.stringify({ active_jobs: 2 }), {
      status: 200,
      headers: { ETag: 'W/"metrics-1"' }
    }));
    vi.stubGlobal('fetch', fetcher);
    const release = jobMonitor.registerSubscriber();

    const [first, second, third] = await Promise.all([
      jobMonitor.fetchMetrics('/jobs/metrics?scope=current'),
      jobMonitor.fetchMetrics('/jobs/metrics?scope=current'),
      jobMonitor.fetchMetrics('/jobs/metrics?scope=current')
    ]);

    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(first).toEqual({ active_jobs: 2 });
    expect(second).toEqual({ active_jobs: 2 });
    expect(third).toEqual({ active_jobs: 2 });

    const cached = await jobMonitor.fetchMetrics('/jobs/metrics?scope=current');
    expect(cached).toEqual({ active_jobs: 2 });
    expect(fetcher).toHaveBeenCalledTimes(1);

    release();
  });

  it('sends If-None-Match and preserves cached items on HTTP 304 Not Modified', async () => {
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ items: [{ id: 'job-1', status: 'running' }] }), {
        status: 200,
        headers: { ETag: 'W/"jobs-v1"' }
      }))
      .mockResolvedValueOnce(new Response(null, {
        status: 304,
        headers: { ETag: 'W/"jobs-v1"' }
      }));
    vi.stubGlobal('fetch', fetcher);
    const release = jobMonitor.registerSubscriber();

    const first = await jobMonitor.fetchJobs('/jobs?limit=30&scope=current&view=summary');
    expect(first).toEqual({ items: [{ id: 'job-1', status: 'running' }], notModified: false });

    const second = await jobMonitor.fetchJobs('/jobs?limit=30&scope=current&view=summary', { quiet: true });
    expect(second).toEqual({ items: [{ id: 'job-1', status: 'running' }], notModified: true });
    expect(new Headers(fetcher.mock.calls[1][1].headers).get('if-none-match')).toBe('W/"jobs-v1"');

    release();
  });

  it('computes adaptive backoff delays for activity, feature, hidden, and lite modes', () => {
    expect(computePollDelayMs({
      isLite: false, pollingMode: 'activity', view: 'all', visible: true,
      hasActive: true, idleStreak: 2, reportHasActiveStorageAction: false, liteReportActive: false
    })).toBe(2000);

    expect(computePollDelayMs({
      isLite: false, pollingMode: 'activity', view: 'all', visible: true,
      hasActive: false, idleStreak: 0, reportHasActiveStorageAction: false, liteReportActive: false
    })).toBe(10_000);

    expect(computePollDelayMs({
      isLite: false, pollingMode: 'activity', view: 'all', visible: true,
      hasActive: false, idleStreak: 1, reportHasActiveStorageAction: false, liteReportActive: false
    })).toBe(20_000);

    expect(computePollDelayMs({
      isLite: false, pollingMode: 'activity', view: 'all', visible: true,
      hasActive: false, idleStreak: 5, reportHasActiveStorageAction: false, liteReportActive: false
    })).toBe(30_000);

    expect(computePollDelayMs({
      isLite: false, pollingMode: 'active', view: 'all', visible: true,
      hasActive: false, idleStreak: 0, reportHasActiveStorageAction: false, liteReportActive: false
    })).toBeUndefined();

    expect(computePollDelayMs({
      isLite: false, pollingMode: 'activity', view: 'all', visible: false,
      hasActive: true, idleStreak: 0, reportHasActiveStorageAction: false, liteReportActive: false
    })).toBeUndefined();

    expect(computePollDelayMs({
      isLite: true, pollingMode: 'activity', view: 'all', visible: true,
      hasActive: true, idleStreak: 0, reportHasActiveStorageAction: false, liteReportActive: false
    })).toBe(10_000);
  });
});
