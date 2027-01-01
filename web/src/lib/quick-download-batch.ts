import {
  detectQuickDownloadProvider,
  providerDisplayLabel,
  type QuickDownloadProvider,
  type ResolvedProvider,
} from '$lib/quick-download.svelte';

export const MAX_BATCH_URLS = 50;

export type Aria2BatchProvider = 'direct' | 'vidoy' | 'slicedrive' | 'ucdrive' | 'virtuavixen' | 'bunkr';
export type CloudShareBatchProvider = 'terabox' | 'yandex' | 'pikpak';

export type ParsedUrlBatch = {
  urls: string[];
  invalidLines: string[];
  duplicateCount: number;
  truncatedCount: number;
  totalValidBeforeCap: number;
};

export type ProviderCountSummary = {
  provider: ResolvedProvider;
  label: string;
  count: number;
};

export type AriaPreviewFileLike = {
  item_id: string;
  source_url?: string;
  file_name: string;
  size_bytes?: number | null;
  size?: number | null;
  thumbnail_url?: string;
  direct_url?: string;
  headers?: Record<string, string>;
};

export type AriaPreviewItemLike = {
  source_index: number;
  kind: string;
  title: string;
  files: AriaPreviewFileLike[];
  error?: string;
};

export type CloudShareEntryLike = {
  id: string;
  kind: 'drive#folder' | 'drive#file';
  name: string;
  path?: string;
  size: number;
  mime_type?: string;
  media_type?: string;
  is_video?: boolean;
};

export type CloudShareInspectResponseLike = {
  provider?: CloudShareBatchProvider;
  share_id?: string;
  title?: string;
  pass_code_token?: string;
  needs_pass_code?: boolean;
  status_text?: string;
  items?: CloudShareEntryLike[];
};

export type BatchReadyItem =
  | {
      id: string;
      channel: 'aria2';
      provider: Aria2BatchProvider;
      sourceUrl: string;
      kind: string;
      itemId: string;
      fileName: string;
      size: number | null;
      directUrl?: string;
      headers?: Record<string, string>;
    }
  | {
      id: string;
      channel: 'cloud';
      provider: CloudShareBatchProvider;
      sourceUrl: string;
      shareId: string;
      passCodeToken: string;
      fileName: string;
      size: number | null;
      entry: CloudShareEntryLike;
    };

export type BatchFolderItem = {
  url: string;
  provider: ResolvedProvider;
  reason: string;
  itemCount?: number;
};

export type BatchFailedItem = {
  url: string;
  provider: ResolvedProvider;
  error: string;
};

export function isAria2Provider(provider: ResolvedProvider | null): provider is Aria2BatchProvider {
  return (
    provider === 'direct' ||
    provider === 'vidoy' ||
    provider === 'slicedrive' ||
    provider === 'ucdrive' ||
    provider === 'virtuavixen' ||
    provider === 'bunkr'
  );
}

export function isCloudShareProvider(
  provider: ResolvedProvider | null
): provider is CloudShareBatchProvider {
  return provider === 'terabox' || provider === 'yandex' || provider === 'pikpak';
}

export function shortProviderBadge(provider: ResolvedProvider): string {
  switch (provider) {
    case 'vidoy':
      return 'Vidoy';
    case 'slicedrive':
      return 'SliceDrive';
    case 'ucdrive':
      return 'UC Drive';
    case 'virtuavixen':
      return 'VirtuaVixen';
    case 'bunkr':
      return 'Bunkr';
    case 'direct':
      return 'Direct';
    case 'terabox':
      return 'TeraBox';
    case 'yandex':
      return 'Yandex';
    case 'pikpak':
      return 'PikPak';
    case 'getlink':
      return 'GetLink';
  }
}

/**
 * Parse newline-separated URLs from the Quick Download textarea.
 * Deduplicates identical URLs (preserving order), flags non-HTTP(S) lines,
 * and caps valid URLs at MAX_BATCH_URLS.
 */
export function parseQuickDownloadUrls(raw: string, maxUrls = MAX_BATCH_URLS): ParsedUrlBatch {
  const lines = String(raw || '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);

  const seen = new Set<string>();
  const validAll: string[] = [];
  const invalidLines: string[] = [];
  let duplicateCount = 0;

  for (const line of lines) {
    const provider = detectQuickDownloadProvider(line);
    if (!provider) {
      invalidLines.push(line);
      continue;
    }
    if (seen.has(line)) {
      duplicateCount += 1;
      continue;
    }
    seen.add(line);
    validAll.push(line);
  }

  const urls = validAll.slice(0, maxUrls);
  const truncatedCount = Math.max(0, validAll.length - urls.length);

  return {
    urls,
    invalidLines,
    duplicateCount,
    truncatedCount,
    totalValidBeforeCap: validAll.length,
  };
}

export function resolveEffectiveProviderForUrl(
  url: string,
  manualProvider: QuickDownloadProvider
): ResolvedProvider | null {
  const detected = detectQuickDownloadProvider(url);
  if (!detected) return null;
  if (manualProvider !== 'auto') return manualProvider;
  return detected;
}

export function summarizeBatchProviders(
  urls: string[],
  manualProvider: QuickDownloadProvider
): ProviderCountSummary[] {
  const counts = new Map<ResolvedProvider, number>();
  for (const url of urls) {
    const provider = resolveEffectiveProviderForUrl(url, manualProvider);
    if (!provider) continue;
    counts.set(provider, (counts.get(provider) || 0) + 1);
  }
  return Array.from(counts.entries()).map(([provider, count]) => ({
    provider,
    label: shortProviderBadge(provider),
    count,
  }));
}

/**
 * Classify Aria2 Links preview results according to the 1-file batch rule:
 * - Error or 0 files -> failed
 * - Album or >1 file -> folder/multi-file skipped item
 * - Exactly 1 file -> batch ready item
 */
export function classifyAriaPreviewItems(
  sourceEntries: { url: string; provider: Aria2BatchProvider }[],
  previewItems: AriaPreviewItemLike[]
): {
  ready: BatchReadyItem[];
  folders: BatchFolderItem[];
  failed: BatchFailedItem[];
} {
  const ready: BatchReadyItem[] = [];
  const folders: BatchFolderItem[] = [];
  const failed: BatchFailedItem[] = [];

  const byIndex = new Map<number, AriaPreviewItemLike>();
  for (const item of previewItems) {
    byIndex.set(item.source_index, item);
  }

  sourceEntries.forEach((entry, index) => {
    const item = byIndex.get(index);
    if (!item) {
      failed.push({
        url: entry.url,
        provider: entry.provider,
        error: 'Tidak ada respons pratinjau dari worker.',
      });
      return;
    }
    if (item.error) {
      failed.push({
        url: entry.url,
        provider: entry.provider,
        error: item.error,
      });
      return;
    }
    const files = Array.isArray(item.files) ? item.files : [];
    if (files.length === 0) {
      failed.push({
        url: entry.url,
        provider: entry.provider,
        error: 'Tidak ada file ditemukan pada tautan ini.',
      });
      return;
    }
    if (item.kind === 'album' || files.length > 1) {
      folders.push({
        url: entry.url,
        provider: entry.provider,
        reason: `Folder / Album (${files.length} file)`,
        itemCount: files.length,
      });
      return;
    }

    const file = files[0];
    const rawSize = file.size_bytes ?? file.size;
    const sizeNum =
      rawSize !== undefined && rawSize !== null && Number(rawSize) > 0 ? Number(rawSize) : null;
    const resolvedProvider: Aria2BatchProvider =
      entry.provider === 'direct' && item.kind === 'resolved_direct' ? 'vidoy' : entry.provider;

    ready.push({
      id: `aria2:${index}:${file.item_id || entry.url}`,
      channel: 'aria2',
      provider: resolvedProvider,
      sourceUrl: entry.url,
      kind: item.kind || 'direct',
      itemId: file.item_id || '',
      fileName: file.file_name || item.title || file.item_id || 'download',
      size: sizeNum,
      directUrl: file.direct_url,
      headers: file.headers,
    });
  });

  return { ready, folders, failed };
}

/**
 * Classify a Cloud Share (/pikpak/shares/inspect) response according to the 1-file batch rule:
 * - needs_pass_code -> folder/manual-action skipped item
 * - 0 items -> failed
 * - 1 file (kind !== 'drive#folder') -> batch ready item
 * - folder or >1 item -> folder/multi-file skipped item
 */
export function classifyCloudShareInspect(
  url: string,
  expectedProvider: CloudShareBatchProvider,
  res: CloudShareInspectResponseLike,
  uniqueIndex: number
):
  | { kind: 'ready'; item: BatchReadyItem }
  | { kind: 'folder'; item: BatchFolderItem }
  | { kind: 'failed'; item: BatchFailedItem } {
  const provider: CloudShareBatchProvider = res.provider || expectedProvider;
  if (res.needs_pass_code) {
    return {
      kind: 'folder',
      item: {
        url,
        provider,
        reason: 'Butuh passcode — buka terpisah',
      },
    };
  }
  const items = Array.isArray(res.items) ? res.items : [];
  if (items.length === 0) {
    return {
      kind: 'failed',
      item: {
        url,
        provider,
        error: 'Share kosong atau file tidak ditemukan.',
      },
    };
  }
  if (items.length === 1 && items[0].kind !== 'drive#folder') {
    const entry = items[0];
    const sizeNum =
      Number.isFinite(Number(entry.size)) && Number(entry.size) > 0 ? Number(entry.size) : null;
    return {
      kind: 'ready',
      item: {
        id: `cloud:${uniqueIndex}:${provider}:${res.share_id || url}:${entry.id}`,
        channel: 'cloud',
        provider,
        sourceUrl: url,
        shareId: String(res.share_id || ''),
        passCodeToken: String(res.pass_code_token || ''),
        fileName: entry.name || res.title || providerDisplayLabel(provider),
        size: sizeNum,
        entry,
      },
    };
  }

  const hasFolder = items.some((entry) => entry.kind === 'drive#folder');
  const reason =
    items.length === 1 && hasFolder
      ? `Folder (${items[0].name || 'isi folder'})`
      : `Folder / Multi-file (${items.length} item)`;
  return {
    kind: 'folder',
    item: {
      url,
      provider,
      reason,
      itemCount: items.length,
    },
  };
}

export function buildAriaBatchEnqueuePayload(
  selectedAriaItems: Extract<BatchReadyItem, { channel: 'aria2' }>[],
  options: {
    directory: string;
    route: 'non' | 'tor';
    manualProvider: QuickDownloadProvider;
    optionalCookie?: string;
  }
): Record<string, unknown> {
  const sources: string[] = [];
  const selections: Record<string, string[]> = {};
  const resolvedItems: Record<
    string,
    { direct_url: string; file_name: string; item_id: string; headers?: Record<string, string> }
  > = {};

  selectedAriaItems.forEach((item, index) => {
    sources.push(item.sourceUrl);
    const key = String(index);
    selections[key] = [item.itemId];
    if (item.directUrl) {
      resolvedItems[key] = {
        direct_url: item.directUrl,
        file_name: item.fileName,
        item_id: item.itemId,
        ...(item.headers && Object.keys(item.headers).length ? { headers: item.headers } : {}),
      };
    }
  });

  const payload: Record<string, unknown> = {
    sources,
    selections,
    directory: options.directory,
    route: options.route,
  };
  if (
    options.manualProvider !== 'auto' &&
    isAria2Provider(options.manualProvider)
  ) {
    payload.resolver = options.manualProvider;
  }
  const trimmedCookie = String(options.optionalCookie || '').trim();
  if (trimmedCookie) {
    payload.optional_cookie = trimmedCookie;
  }
  if (Object.keys(resolvedItems).length > 0) {
    payload.resolved_items = resolvedItems;
  }
  return payload;
}

export async function runWithConcurrency<T, R>(
  items: T[],
  concurrency: number,
  worker: (item: T, index: number) => Promise<R>
): Promise<R[]> {
  if (!items.length) return [];
  const limit = Math.max(1, Math.min(concurrency, items.length));
  const results = new Array<R>(items.length);
  let cursor = 0;

  async function next() {
    while (cursor < items.length) {
      const idx = cursor++;
      results[idx] = await worker(items[idx], idx);
    }
  }

  await Promise.all(Array.from({ length: limit }, () => next()));
  return results;
}
