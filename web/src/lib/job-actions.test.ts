import { beforeEach, describe, expect, it, vi } from 'vitest';

const mockApi = vi.hoisted(() => vi.fn());
const mockPost = vi.hoisted(() => vi.fn());

vi.mock('$lib/api', () => ({ api: mockApi, post: mockPost }));

import {
  buildBatchQuickDownloadOpenOptions,
  collectBatchQuickDownloadTargets,
  controlAria2LinkTask,
  deleteGetlinkJob,
  forceRemoveAria2LinkTask,
  getlinkQuickDownloadTarget,
  isGatewayJobRetryable,
  retryGatewayJob,
  scanWorkerOrphans,
} from './job-actions';

describe('job-actions dispatcher', () => {
  beforeEach(() => {
    mockApi.mockReset().mockResolvedValue({});
    mockPost.mockReset().mockResolvedValue({});
  });

  it('detects Quick Download targets for all registered resolver/download services', () => {
    expect(getlinkQuickDownloadTarget('https://1024terabox.com/s/1demo')?.provider).toBe('terabox');
    expect(getlinkQuickDownloadTarget('https://disk.yandex.ru/d/abc123')?.provider).toBe('yandex');
    expect(getlinkQuickDownloadTarget('https://mypikpak.com/s/sp123')?.provider).toBe('pikpak');
    expect(getlinkQuickDownloadTarget('https://bunkr.cr/a/album1')?.provider).toBe('bunkr');
    expect(getlinkQuickDownloadTarget('https://tribunvideo.com/e/syw9founo976')).toEqual({
      url: 'https://tribunvideo.com/e/syw9founo976',
      provider: 'vidoy',
      serviceLabel: 'Vidoy',
    });
    expect(getlinkQuickDownloadTarget('https://xapd.online/e/mgbd9s7pss0k')).toEqual({
      url: 'https://xapd.online/e/mgbd9s7pss0k',
      provider: 'vidoy',
      serviceLabel: 'Vidoy',
    });
    expect(getlinkQuickDownloadTarget('https://xapd.online/d/m630njbaaoif')).toEqual({
      url: 'https://xapd.online/d/m630njbaaoif',
      provider: 'vidoy',
      serviceLabel: 'Vidoy',
    });
    expect(getlinkQuickDownloadTarget('https://xapd.online/f/xkctaehoy5o?p=1')).toEqual({
      url: 'https://xapd.online/f/xkctaehoy5o?p=1',
      provider: 'vidoy',
      serviceLabel: 'Vidoy',
    });
    expect(getlinkQuickDownloadTarget('https://cdn.slicedrive.my.id/#/J1027Hi.mp4')).toEqual({
      url: 'https://cdn.slicedrive.my.id/#/J1027Hi.mp4',
      provider: 'slicedrive',
      serviceLabel: 'SliceDrive',
    });
    expect(getlinkQuickDownloadTarget('https://uc-share.com/s/0c37e741dd974')).toEqual({
      url: 'https://uc-share.com/s/0c37e741dd974',
      provider: 'ucdrive',
      serviceLabel: 'UC Drive',
    });
    expect(getlinkQuickDownloadTarget('https://drive.ucweb.com/s/0c37e741dd974')).toEqual({
      url: 'https://drive.ucweb.com/s/0c37e741dd974',
      provider: 'ucdrive',
      serviceLabel: 'UC Drive',
    });
    // Rejects Getlink intermediates and arbitrary non-resolver URLs
    expect(getlinkQuickDownloadTarget('https://droplink.co/abc')).toBeNull();
    expect(getlinkQuickDownloadTarget('https://example.org/blog-post')).toBeNull();
  });

  it('deduplicates Getlink download targets and builds single vs batch QuickDownload options', () => {
    const slice = getlinkQuickDownloadTarget('https://cdn.slicedrive.my.id/#/J1027Hi.mp4');
    const ucdrive = getlinkQuickDownloadTarget('https://uc-share.com/s/0c37e741dd974');

    expect(collectBatchQuickDownloadTargets([null, undefined, slice, slice, ucdrive])).toEqual([
      slice,
      ucdrive,
    ]);
    expect(buildBatchQuickDownloadOpenOptions([null, undefined])).toBeNull();
    expect(buildBatchQuickDownloadOpenOptions([slice, slice])).toEqual({
      url: 'https://cdn.slicedrive.my.id/#/J1027Hi.mp4',
      provider: 'slicedrive',
      autoInspect: true,
      onQueued: undefined,
    });
    expect(buildBatchQuickDownloadOpenOptions([slice, ucdrive])).toEqual({
      url: 'https://cdn.slicedrive.my.id/#/J1027Hi.mp4\nhttps://uc-share.com/s/0c37e741dd974',
      provider: 'auto',
      autoInspect: true,
      onQueued: undefined,
    });
  });

  it('routes retries to provider-specific endpoints and attaches Idempotency-Key for chat_send and safelink_resolve', async () => {
    await retryGatewayJob({ id: 'j-chat', kind: 'chat_send', status: 'failed' });
    expect(mockApi).toHaveBeenCalledWith(
      '/chat-send/jobs/j-chat/retry',
      expect.objectContaining({
        method: 'POST',
        headers: expect.objectContaining({ 'Idempotency-Key': expect.stringMatching(/^chat-retry-/) }),
      })
    );

    await retryGatewayJob({ id: 'j-safe', kind: 'safelink_resolve', status: 'failed' });
    expect(mockApi).toHaveBeenCalledWith(
      '/safelink/jobs/j-safe/retry',
      expect.objectContaining({
        method: 'POST',
        headers: expect.objectContaining({ 'Idempotency-Key': expect.stringMatching(/^safelink-retry-/) }),
      })
    );

    await retryGatewayJob({ id: 'j-tb', kind: 'pikpak_download', status: 'failed' });
    expect(mockApi).toHaveBeenCalledWith('/pikpak/jobs/j-tb/retry', { method: 'POST' });

    await retryGatewayJob({ id: 'j-tr', kind: 'storage_transfer', status: 'failed' });
    expect(mockPost).toHaveBeenCalledWith('/storage/transfer/jobs/j-tr/retry');

    await retryGatewayJob({ id: 'j-tts', kind: 'tts', status: 'failed' });
    expect(mockPost).toHaveBeenCalledWith('/tts/jobs/j-tts/retry');

    await retryGatewayJob({ id: 'j-exp', kind: 'export', status: 'failed' });
    expect(mockPost).toHaveBeenCalledWith('/jobs/j-exp/retry');
  });

  it('evaluates retryability across all retryable Gateway job kinds and dispatches Aria2 link controls', async () => {
    expect(isGatewayJobRetryable({ kind: 'tts', status: 'failed' })).toBe(true);
    expect(isGatewayJobRetryable({ kind: 'storage_transfer', status: 'cancelled' })).toBe(true);
    expect(
      isGatewayJobRetryable({
        kind: 'pikpak_download',
        status: 'failed',
        payload: { provider: 'terabox', share_id: '1x', selections: [{ id: '1' }] },
      })
    ).toBe(true);
    expect(isGatewayJobRetryable({ kind: 'export', status: 'running' })).toBe(false);

    await controlAria2LinkTask('bot.utama.naufix.space', '0000000000000001', 'retry');
    expect(mockApi).toHaveBeenCalledWith(
      '/workers/bot.utama.naufix.space/aria2/links/tasks/0000000000000001/retry',
      { method: 'POST', body: '{}' }
    );
  });

  it('dispatches force-delete helpers and orphan-scan endpoints', async () => {
    await deleteGetlinkJob('gl-123');
    expect(mockApi).toHaveBeenCalledWith('/decrypt/getlink/jobs/gl-123', { method: 'DELETE' });

    await forceRemoveAria2LinkTask('worker-1', '1122334455667788');
    expect(mockApi).toHaveBeenCalledWith(
      '/workers/worker-1/aria2/links/tasks/1122334455667788/remove',
      { method: 'POST', body: JSON.stringify({ force: true }) }
    );

    await scanWorkerOrphans();
    expect(mockApi).toHaveBeenCalledWith('/workers/orphan-scan', { method: 'POST', body: '{}' });

    await scanWorkerOrphans('worker-2');
    expect(mockApi).toHaveBeenCalledWith('/workers/worker-2/orphan-scan', {
      method: 'POST',
      body: '{}',
    });
  });
});
