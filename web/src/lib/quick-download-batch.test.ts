import { describe, expect, it } from 'vitest';
import { detectQuickDownloadProvider } from './quick-download.svelte';
import {
  buildAriaBatchEnqueuePayload,
  classifyAriaPreviewItems,
  classifyCloudShareInspect,
  MAX_BATCH_URLS,
  parseQuickDownloadUrls,
  runWithConcurrency,
  summarizeBatchProviders,
} from './quick-download-batch';

describe('quick-download-batch', () => {
  it('parses newline-separated URLs, deduplicates, reports invalid lines, and enforces MAX_BATCH_URLS', () => {
    const parsed = parseQuickDownloadUrls(
      [
        '  https://xapd.online/d/a1  ',
        'not-a-valid-url',
        'https://xapd.online/d/a1',
        'https://1024terabox.com/s/1demo',
        '',
        'https://droplink.co/xyz',
      ].join('\n')
    );

    expect(parsed.urls).toEqual([
      'https://xapd.online/d/a1',
      'https://1024terabox.com/s/1demo',
      'https://droplink.co/xyz',
    ]);
    expect(parsed.invalidLines).toEqual(['not-a-valid-url']);
    expect(parsed.duplicateCount).toBe(1);
    expect(parsed.truncatedCount).toBe(0);

    const many = Array.from({ length: MAX_BATCH_URLS + 5 }, (_, i) => `https://xapd.online/d/id${i}`).join('\n');
    const capped = parseQuickDownloadUrls(many);
    expect(capped.urls).toHaveLength(MAX_BATCH_URLS);
    expect(capped.truncatedCount).toBe(5);
  });

  it('summarizes detected providers and honors manual override', () => {
    const urls = [
      'https://xapd.online/d/a1',
      'https://tribunvideo.com/e/b2',
      'https://1024terabox.com/s/1demo',
      'https://droplink.co/xyz',
    ];
    expect(summarizeBatchProviders(urls, 'auto')).toEqual([
      { provider: 'vidoy', label: 'Vidoy', count: 2 },
      { provider: 'terabox', label: 'TeraBox', count: 1 },
      { provider: 'getlink', label: 'GetLink', count: 1 },
    ]);
    expect(summarizeBatchProviders(urls, 'vidoy')).toEqual([
      { provider: 'vidoy', label: 'Vidoy', count: 4 },
    ]);
  });

  it('enforces the 1-file batch rule for Aria2 preview items (ready vs folder vs failed)', () => {
    const { ready, folders, failed } = classifyAriaPreviewItems(
      [
        { url: 'https://xapd.online/d/one', provider: 'vidoy' },
        { url: 'https://bunkr.cr/a/album1', provider: 'bunkr' },
        { url: 'https://xapd.online/d/dead', provider: 'vidoy' },
        { url: 'https://unknown-mirror.online/e/v1', provider: 'direct' },
      ],
      [
        {
          source_index: 0,
          kind: 'resolved_direct',
          title: 'clip1.mp4',
          files: [
            {
              item_id: 'one',
              file_name: 'clip1.mp4',
              size_bytes: 5000,
              direct_url: 'https://cdn.example/1.mp4',
              headers: { Referer: 'https://xapd.online/' },
            },
          ],
        },
        {
          source_index: 1,
          kind: 'album',
          title: 'Album',
          files: [
            { item_id: 'a', file_name: 'a.mp4', size_bytes: 100 },
            { item_id: 'b', file_name: 'b.mp4', size_bytes: 200 },
          ],
        },
        {
          source_index: 2,
          kind: 'error',
          title: '',
          files: [],
          error: 'HTTP 404',
        },
        {
          source_index: 3,
          kind: 'resolved_direct',
          title: 'mirror.mp4',
          files: [
            {
              item_id: 'v1',
              file_name: 'mirror.mp4',
              size_bytes: 9000,
              direct_url: 'https://cdn.example/2.mp4',
              headers: { Referer: 'https://unknown-mirror.online/' },
            },
          ],
        },
      ]
    );

    expect(ready).toHaveLength(2);
    expect(ready[0]).toMatchObject({ provider: 'vidoy', fileName: 'clip1.mp4', size: 5000 });
    expect(ready[1]).toMatchObject({ provider: 'vidoy', fileName: 'mirror.mp4', size: 9000 });
    expect(folders).toEqual([
      {
        url: 'https://bunkr.cr/a/album1',
        provider: 'bunkr',
        reason: 'Folder / Album (2 file)',
        itemCount: 2,
      },
    ]);
    expect(failed).toEqual([
      { url: 'https://xapd.online/d/dead', provider: 'vidoy', error: 'HTTP 404' },
    ]);
  });

  it('enforces the 1-file batch rule for Cloud Share inspect responses', () => {
    const singleFile = classifyCloudShareInspect(
      'https://1024terabox.com/s/1single',
      'terabox',
      {
        provider: 'terabox',
        share_id: '1single',
        items: [{ id: 'f1', kind: 'drive#file', name: 'movie.mp4', size: 123456 }],
      },
      0
    );
    expect(singleFile.kind).toBe('ready');

    const singleFolder = classifyCloudShareInspect(
      'https://1024terabox.com/s/1folder',
      'terabox',
      {
        provider: 'terabox',
        share_id: '1folder',
        items: [{ id: 'd1', kind: 'drive#folder', name: 'Season 1', size: 0 }],
      },
      1
    );
    expect(singleFolder).toEqual({
      kind: 'folder',
      item: {
        url: 'https://1024terabox.com/s/1folder',
        provider: 'terabox',
        reason: 'Folder (Season 1)',
        itemCount: 1,
      },
    });

    const multiFiles = classifyCloudShareInspect(
      'https://disk.yandex.ru/d/multi',
      'yandex',
      {
        provider: 'yandex',
        share_id: 'multi',
        items: [
          { id: '1', kind: 'drive#file', name: 'ep1.mp4', size: 10 },
          { id: '2', kind: 'drive#file', name: 'ep2.mp4', size: 20 },
        ],
      },
      2
    );
    expect(multiFiles.kind).toBe('folder');

    const locked = classifyCloudShareInspect(
      'https://mypikpak.com/s/locked',
      'pikpak',
      { provider: 'pikpak', share_id: 'locked', needs_pass_code: true, items: [] },
      3
    );
    expect(locked.kind).toBe('folder');
  });

  it('builds a clean Aria2 batch enqueue payload and respects bounded concurrency', async () => {
    const payload = buildAriaBatchEnqueuePayload(
      [
        {
          id: 'aria2:0:one',
          channel: 'aria2',
          provider: 'vidoy',
          sourceUrl: 'https://xapd.online/d/one',
          kind: 'resolved_direct',
          itemId: 'one',
          fileName: 'clip1.mp4',
          size: 5000,
          directUrl: 'https://cdn.example/1.mp4',
          headers: { Referer: 'https://xapd.online/' },
        },
      ],
      { directory: '/workspace/roni', route: 'non', manualProvider: 'vidoy' }
    );
    expect(payload).toEqual({
      sources: ['https://xapd.online/d/one'],
      selections: { '0': ['one'] },
      directory: '/workspace/roni',
      route: 'non',
      resolver: 'vidoy',
      resolved_items: {
        '0': {
          direct_url: 'https://cdn.example/1.mp4',
          file_name: 'clip1.mp4',
          item_id: 'one',
          headers: { Referer: 'https://xapd.online/' },
        },
      },
    });

    let active = 0;
    let maxActive = 0;
    const out = await runWithConcurrency([1, 2, 3, 4, 5], 2, async (n) => {
      active += 1;
      maxActive = Math.max(maxActive, active);
      await Promise.resolve();
      active -= 1;
      return n * 10;
    });
    expect(out).toEqual([10, 20, 30, 40, 50]);
    expect(maxActive).toBeLessThanOrEqual(2);
  });

  it('detects UC Drive share hosts and classifies 1-file vs multi-file UC Drive previews', () => {
    expect(detectQuickDownloadProvider('https://uc-share.com/s/0c37e741dd974')).toBe('ucdrive');
    expect(detectQuickDownloadProvider('https://www.uc-share.com/s/0c37e741dd974')).toBe('ucdrive');
    expect(detectQuickDownloadProvider('https://drive.ucweb.com/s/0c37e741dd974')).toBe('ucdrive');
    expect(detectQuickDownloadProvider('https://www.drive.ucweb.com/s/0c37e741dd974')).toBe('ucdrive');
    expect(detectQuickDownloadProvider('https://drive.uc.cn/s/0c37e741dd974')).toBe('ucdrive');
    expect(detectQuickDownloadProvider('https://fast.uc.cn/s/0c37e741dd974')).toBe('ucdrive');
    expect(detectQuickDownloadProvider('https://uc-share.com/about')).toBe('direct');

    expect(
      summarizeBatchProviders(
        ['https://uc-share.com/s/0c37e741dd974', 'https://drive.ucweb.com/s/abc123'],
        'auto'
      )
    ).toEqual([{ provider: 'ucdrive', label: 'UC Drive', count: 2 }]);

    const { ready, folders, failed } = classifyAriaPreviewItems(
      [
        { url: 'https://uc-share.com/s/single1', provider: 'ucdrive' },
        { url: 'https://drive.ucweb.com/s/album2', provider: 'ucdrive' },
      ],
      [
        {
          source_index: 0,
          kind: 'resolved_direct',
          title: 'uc-single.mp4',
          files: [
            {
              item_id: 'fid1',
              file_name: 'uc-single.mp4',
              size_bytes: 10485760,
              direct_url: 'https://dl.uc.cn/file/uc-single.mp4',
              headers: { 'User-Agent': 'UCBrowser' },
            },
          ],
        },
        {
          source_index: 1,
          kind: 'album',
          title: 'UC Multi',
          files: [
            { item_id: 'f1', file_name: 'part1.mp4', size_bytes: 1000 },
            { item_id: 'f2', file_name: 'part2.mp4', size_bytes: 2000 },
          ],
        },
      ]
    );

    expect(failed).toEqual([]);
    expect(ready).toHaveLength(1);
    expect(ready[0]).toMatchObject({
      channel: 'aria2',
      provider: 'ucdrive',
      fileName: 'uc-single.mp4',
      size: 10485760,
      directUrl: 'https://dl.uc.cn/file/uc-single.mp4',
    });
    expect(folders).toEqual([
      {
        url: 'https://drive.ucweb.com/s/album2',
        provider: 'ucdrive',
        reason: 'Folder / Album (2 file)',
        itemCount: 2,
      },
    ]);
  });

  it('detects Vidoy folder (/f/<id>) URLs and routes multi-file Vidoy albums to folders while 1-file Vidoy enters ready', () => {
    expect(detectQuickDownloadProvider('https://xapd.online/f/xkctaehoy5o?p=1')).toBe('vidoy');
    expect(detectQuickDownloadProvider('https://tribunvideo.com/f/abc123')).toBe('vidoy');
    expect(detectQuickDownloadProvider('https://twgd.online/f/xyz789')).toBe('vidoy');

    const { ready, folders, failed } = classifyAriaPreviewItems(
      [
        { url: 'https://xapd.online/d/m630njbaaoif', provider: 'vidoy' },
        { url: 'https://xapd.online/f/xkctaehoy5o?p=1', provider: 'vidoy' },
      ],
      [
        {
          source_index: 0,
          kind: 'resolved_direct',
          title: 'single-clip.mp4',
          files: [
            {
              item_id: 'm630njbaaoif',
              file_name: 'single-clip.mp4',
              size_bytes: 5242880,
              direct_url: 'https://cdn.example/single-clip.mp4',
              headers: { Referer: 'https://xapd.online/' },
            },
          ],
        },
        {
          source_index: 1,
          kind: 'album',
          title: 'Vidoy Folder',
          files: [
            { item_id: 'v1', file_name: 'clip-1.mp4', size_bytes: 1024000 },
            { item_id: 'v2', file_name: 'clip-2.mp4', size_bytes: 2048000 },
          ],
        },
      ]
    );

    expect(failed).toEqual([]);
    expect(ready).toHaveLength(1);
    expect(ready[0]).toMatchObject({
      channel: 'aria2',
      provider: 'vidoy',
      sourceUrl: 'https://xapd.online/d/m630njbaaoif',
      fileName: 'single-clip.mp4',
      size: 5242880,
      directUrl: 'https://cdn.example/single-clip.mp4',
    });
    expect(folders).toEqual([
      {
        url: 'https://xapd.online/f/xkctaehoy5o?p=1',
        provider: 'vidoy',
        reason: 'Folder / Album (2 file)',
        itemCount: 2,
      },
    ]);
  });

  it('detects VirtuaVixen model/video URLs, rejects WordPress/root paths, and classifies album vs resolved_direct', () => {
    expect(detectQuickDownloadProvider('https://virtuavixen.com/model/petualangan-roni/')).toBe('virtuavixen');
    expect(detectQuickDownloadProvider('https://www.virtuavixen.com/model/petualangan-roni/page/2/')).toBe('virtuavixen');
    expect(detectQuickDownloadProvider('https://virtuavixen.com/roni-adventure-hospital-arc-1-demo/')).toBe('virtuavixen');

    // Excluded WordPress system paths and root fall back to direct
    expect(detectQuickDownloadProvider('https://virtuavixen.com/')).toBe('direct');
    expect(detectQuickDownloadProvider('https://virtuavixen.com/wp-admin/')).toBe('direct');
    expect(detectQuickDownloadProvider('https://virtuavixen.com/wp-json/wp/v2/posts')).toBe('direct');
    expect(detectQuickDownloadProvider('https://virtuavixen.com/wp-content/uploads/a.jpg')).toBe('direct');
    expect(detectQuickDownloadProvider('https://virtuavixen.com/wp-includes/js/a.js')).toBe('direct');
    expect(detectQuickDownloadProvider('https://virtuavixen.com/wp-login.php')).toBe('direct');
    expect(detectQuickDownloadProvider('https://virtuavixen.com/feed/')).toBe('direct');
    expect(detectQuickDownloadProvider('https://virtuavixen.com/ai-porn-studio/')).toBe('direct');
    expect(detectQuickDownloadProvider('https://virtuavixen.com/submit-video/')).toBe('direct');

    expect(
      summarizeBatchProviders(
        [
          'https://virtuavixen.com/model/petualangan-roni/',
          'https://virtuavixen.com/roni-adventure-hospital-arc-1-demo/',
        ],
        'auto'
      )
    ).toEqual([{ provider: 'virtuavixen', label: 'VirtuaVixen', count: 2 }]);

    const { ready, folders, failed } = classifyAriaPreviewItems(
      [
        { url: 'https://virtuavixen.com/roni-adventure-hospital-arc-1-demo/', provider: 'virtuavixen' },
        { url: 'https://virtuavixen.com/model/petualangan-roni/', provider: 'virtuavixen' },
      ],
      [
        {
          source_index: 0,
          kind: 'resolved_direct',
          title: 'roni-arc-1.mp4',
          files: [
            {
              item_id: 'vv-1',
              file_name: 'roni-arc-1.mp4',
              size_bytes: 12345678,
              direct_url: 'https://cdn.virtuavixen.com/hls/arc1/master.m3u8',
              headers: { Referer: 'https://virtuavixen.com/' },
            },
          ],
        },
        {
          source_index: 1,
          kind: 'album',
          title: 'Petualangan Roni',
          files: [
            { item_id: 'vv-a', file_name: 'ep1.mp4', size_bytes: 1000 },
            { item_id: 'vv-b', file_name: 'ep2.mp4', size_bytes: 2000 },
          ],
        },
      ]
    );

    expect(failed).toEqual([]);
    expect(ready).toHaveLength(1);
    expect(ready[0]).toMatchObject({
      channel: 'aria2',
      provider: 'virtuavixen',
      sourceUrl: 'https://virtuavixen.com/roni-adventure-hospital-arc-1-demo/',
      fileName: 'roni-arc-1.mp4',
      size: 12345678,
      directUrl: 'https://cdn.virtuavixen.com/hls/arc1/master.m3u8',
    });
    expect(folders).toEqual([
      {
        url: 'https://virtuavixen.com/model/petualangan-roni/',
        provider: 'virtuavixen',
        reason: 'Folder / Album (2 file)',
        itemCount: 2,
      },
    ]);

    const payloadWithCookie = buildAriaBatchEnqueuePayload(
      ready.filter((item): item is Extract<typeof item, { channel: 'aria2' }> => item.channel === 'aria2'),
      {
        directory: '/workspace/vv',
        route: 'non',
        manualProvider: 'auto',
        optionalCookie: '  wordpress_logged_in_abc=123  ',
      }
    );
    expect(payloadWithCookie).toMatchObject({
      optional_cookie: 'wordpress_logged_in_abc=123',
    });
  });
});
