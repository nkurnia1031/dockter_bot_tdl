import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  EXPORT_NOTICE_POLL_MS,
  EXPORT_NOTICE_STORAGE_KEY,
  EXPORT_SUCCESS_AUTO_DISMISS_MS,
  exportNotices
} from './export-notices.svelte';

describe('global export notices store', () => {
  const visibilityDescriptor = Object.getOwnPropertyDescriptor(document, 'visibilityState');

  afterEach(() => {
    exportNotices.reset();
    sessionStorage.clear();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    if (visibilityDescriptor) Object.defineProperty(document, 'visibilityState', visibilityDescriptor);
    else delete (document as any).visibilityState;
  });

  it('batches active export IDs with ETag/304 quietly, emits completion, and auto-dismisses succeeded after 8s with hover pause', async () => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });

    const requestEvents: string[] = [];
    const onRequest = (event: Event) => requestEvents.push(event.type);
    const completedEvents: CustomEvent[] = [];
    const onCompleted = (event: Event) => completedEvents.push(event as CustomEvent);
    window.addEventListener('tme3:request-start', onRequest);
    window.addEventListener('tme3:export-completed', onCompleted);

    let pollCall = 0;
    const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      expect(url).toContain('/api/v1/jobs?');
      expect(decodeURIComponent(url)).toContain('ids=exp-2,exp-1');
      expect(url).toContain('scope=global');
      expect(url).toContain('view=summary');
      pollCall += 1;
      if (pollCall === 1) {
        return new Response(JSON.stringify({
          items: [
            { id: 'exp-1', status: 'running', progress: { message: 'Mengambil pesan' } },
            { id: 'exp-2', status: 'queued', progress: { message: 'Antre' } }
          ]
        }), { status: 200, headers: { ETag: 'W/"batch-1"' } });
      }
      if (pollCall === 2) {
        expect(new Headers(init?.headers).get('if-none-match')).toBe('W/"batch-1"');
        return new Response(null, { status: 304, headers: { ETag: 'W/"batch-1"' } });
      }
      return new Response(JSON.stringify({
        items: [
          {
            id: 'exp-1',
            status: 'succeeded',
            result: { value: { chat_ref: '@demo', message_count: 10, media_count: 4 } }
          },
          {
            id: 'exp-2',
            status: 'failed',
            error: { message: 'Chat tidak ditemukan' }
          }
        ]
      }), { status: 200, headers: { ETag: 'W/"batch-2"' } });
    });
    vi.stubGlobal('fetch', fetcher);

    const detach = exportNotices.attach();
    exportNotices.remember({ id: 'exp-1', status: 'queued', progress: { message: 'Menunggu' } });
    exportNotices.remember({ id: 'exp-2', status: 'queued', progress: { message: 'Menunggu' } });
    expect(JSON.parse(sessionStorage.getItem(EXPORT_NOTICE_STORAGE_KEY) || '[]')).toEqual(['exp-2', 'exp-1']);

    await vi.advanceTimersByTimeAsync(EXPORT_NOTICE_POLL_MS);
    expect(pollCall).toBe(1);
    expect(exportNotices.items.find((n) => n.job.id === 'exp-1')?.job.status).toBe('running');

    await vi.advanceTimersByTimeAsync(EXPORT_NOTICE_POLL_MS);
    expect(pollCall).toBe(2);

    await vi.advanceTimersByTimeAsync(EXPORT_NOTICE_POLL_MS);
    expect(pollCall).toBe(3);
    expect(completedEvents).toHaveLength(1);
    expect(completedEvents[0].detail.jobIds).toEqual(['exp-2', 'exp-1']);
    expect(requestEvents).toEqual([]);

    // No further polling once all notices are terminal.
    await vi.advanceTimersByTimeAsync(5000);
    expect(pollCall).toBe(3);

    // Pause auto-dismiss on hover at 5s mark; notice should remain past 8s while hovered.
    exportNotices.pauseAutoDismiss('exp-1');
    await vi.advanceTimersByTimeAsync(10_000);
    expect(exportNotices.items.some((n) => n.job.id === 'exp-1')).toBe(true);
    expect(exportNotices.items.some((n) => n.job.id === 'exp-2')).toBe(true);

    // Resume auto-dismiss; remaining ~3s elapses and exp-1 dismisses while failed exp-2 persists.
    exportNotices.resumeAutoDismiss('exp-1');
    await vi.advanceTimersByTimeAsync(EXPORT_SUCCESS_AUTO_DISMISS_MS);
    expect(exportNotices.items.some((n) => n.job.id === 'exp-1')).toBe(false);
    expect(exportNotices.items.some((n) => n.job.id === 'exp-2')).toBe(true);

    exportNotices.dismiss('exp-2');
    expect(exportNotices.items).toHaveLength(0);

    detach();
    window.removeEventListener('tme3:request-start', onRequest);
    window.removeEventListener('tme3:export-completed', onCompleted);
  });

  it('pauses active export polling while tab is hidden and resumes when visible', async () => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });

    const fetcher = vi.fn(async () => new Response(JSON.stringify({
      items: [{ id: 'exp-hidden', status: 'running' }]
    }), { status: 200 }));
    vi.stubGlobal('fetch', fetcher);

    const detach = exportNotices.attach();
    exportNotices.remember({ id: 'exp-hidden', status: 'queued' });

    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetcher).not.toHaveBeenCalled();

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await Promise.resolve();
    await Promise.resolve();
    expect(fetcher).toHaveBeenCalledTimes(1);

    detach();
  });
});
