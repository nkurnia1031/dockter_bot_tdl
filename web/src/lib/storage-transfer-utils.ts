import { formatExplorerBytes, type ExplorerEntry } from '$lib/explorer-selection';

export type TransferEndpointKind = 'rclone' | 'workspace' | 'telegram';

export type TransferBrowserItem = {
  key: string;
  name: string;
  path: string;
  is_dir: boolean;
  size: number | null;
  size_known: boolean;
  size_incomplete: boolean;
  modified_at?: string | number | null;
  item_id?: number | null;
  message_id?: number | null;
  folder_id?: number | null;
  folder_path?: string;
  keywords?: string;
  file_count?: number | null;
  folder_count?: number | null;
  selectable?: boolean;
};

function parseNonNegativeNumber(raw: unknown): number | null {
  if (raw === null || raw === undefined || raw === '') return null;
  const num = Number(raw);
  if (!Number.isFinite(num) || num < 0) return null;
  return num;
}

export function resolveTransferItemSize(
  raw: Record<string, unknown>,
  isDir: boolean
): { size: number | null; size_known: boolean; size_incomplete: boolean } {
  if (!isDir) {
    const candidate = raw.size !== undefined ? raw.size : raw.file_size;
    const size = parseNonNegativeNumber(candidate);
    if (size === null) {
      return { size: null, size_known: false, size_incomplete: true };
    }
    return { size, size_known: true, size_incomplete: false };
  }

  const candidate =
    raw.size_bytes !== undefined
      ? raw.size_bytes
      : raw.total_size !== undefined
        ? raw.total_size
        : raw.size;
  const size = parseNonNegativeNumber(candidate);

  if (raw.size_complete === true) {
    return { size: size ?? 0, size_known: true, size_incomplete: false };
  }
  if (raw.size_complete === false) {
    return { size, size_known: false, size_incomplete: true };
  }
  if (size !== null && size > 0) {
    return { size, size_known: true, size_incomplete: false };
  }
  return { size, size_known: false, size_incomplete: true };
}

export function transferItemToExplorerEntry(
  item: TransferBrowserItem
): ExplorerEntry<TransferBrowserItem> {
  return {
    id: item.key,
    name: item.name,
    kind: item.is_dir ? 'folder' : 'file',
    size: item.size,
    sizeKnown: item.size_known,
    sizeIncomplete: item.size_incomplete,
    modifiedAt: item.modified_at ?? null,
    searchText: [item.path, item.folder_path, item.keywords].filter(Boolean).join(' '),
    selectable: item.selectable,
    raw: item,
  };
}

export function formatTransferEntrySize(item: TransferBrowserItem): string {
  if (item.is_dir) {
    if (item.size !== null && item.size > 0) {
      return item.size_incomplete
        ? `${formatExplorerBytes(item.size)}+ (parsial)`
        : formatExplorerBytes(item.size);
    }
    if (item.size_known && item.size === 0) {
      return '0 B';
    }
    return 'Folder';
  }
  if (item.size_known && item.size !== null) {
    return formatExplorerBytes(item.size);
  }
  return 'Ukuran tidak diketahui';
}
