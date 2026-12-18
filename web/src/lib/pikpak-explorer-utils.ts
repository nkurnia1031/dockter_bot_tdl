import {
  applyExplorerRangeSelection,
  compareExplorerNames,
  filterAndSortExplorerEntries,
  formatExplorerBytes,
  paginateExplorerEntries,
  summarizeExplorerSelection,
  type ExplorerEntry,
  type ExplorerPagination,
  type ExplorerSizeFilter,
  type ExplorerSortMode,
} from './explorer-selection';

export type DriveEntry = {
  id: string;
  kind: 'drive#folder' | 'drive#file';
  name: string;
  path?: string;
  parent_id?: string;
  size: number;
  total_count?: number;
  mime_type?: string;
  file_extension?: string;
  modified_time?: string;
  created_time?: string;
  phase?: string;
};

export type Crumb = { id: string; name: string };
export type SortMode = ExplorerSortMode;
export type SizeFilter = ExplorerSizeFilter;

export function driveEntryToExplorerEntry(entry: DriveEntry): ExplorerEntry<DriveEntry> {
  return {
    id: entry.id,
    name: entry.name,
    kind: entry.kind === 'drive#folder' ? 'folder' : 'file',
    size: Number.isFinite(Number(entry.size)) ? Number(entry.size) : null,
    totalCount: entry.total_count ?? null,
    modifiedAt: entry.modified_time || entry.created_time || null,
    type: entry.mime_type || entry.file_extension || null,
    raw: entry,
  };
}

export function formatPikpakBytes(raw?: string | number | null): string {
  return formatExplorerBytes(raw);
}

export function formatPikpakEntrySize(entry: DriveEntry): string {
  if (entry.kind === 'drive#folder') {
    const size = Number(entry.size || 0);
    const count = Number(entry.total_count || 0);
    if (size > 0) {
      return count > 0 ? `${formatPikpakBytes(size)} · ${count} item` : formatPikpakBytes(size);
    }
    return count > 0 ? `Folder · ${count} item` : 'Folder';
  }
  return formatPikpakBytes(entry.size);
}

export function summarizePikpakSelectionSize(entries: DriveEntry[]): {
  bytes: number;
  partial: boolean;
} {
  const { bytes, partial } = summarizeExplorerSelection(entries.map(driveEntryToExplorerEntry));
  return { bytes, partial };
}

export function formatPikpakSelectionSize(entries: DriveEntry[]): string {
  const { bytes, partial } = summarizePikpakSelectionSize(entries);
  if (bytes <= 0) return '';
  return `${formatPikpakBytes(bytes)}${partial ? '+' : ''}`;
}

export function hasPikpakScope(scopes: string[] | undefined, requiredAny: string[]): boolean {
  if (!scopes || scopes.length === 0) return true;
  return requiredAny.some((scope) => scopes.includes(scope));
}

export function canPikpakWrite(scopes?: string[]): boolean {
  return hasPikpakScope(scopes, ['files:write', 'files:manage']);
}

export function canPikpakManage(scopes?: string[]): boolean {
  return hasPikpakScope(scopes, ['files:manage']);
}

export function comparePikpakNames(a: string, b: string): number {
  return compareExplorerNames(a, b);
}

export function filterAndSortPikpakEntries(
  entries: DriveEntry[],
  filterText: string,
  sizeFilter: SizeFilter,
  sortMode: SortMode,
): DriveEntry[] {
  return filterAndSortExplorerEntries(entries.map(driveEntryToExplorerEntry), {
    query: filterText,
    sizeFilter,
    sortMode,
    foldersFirst: true,
  }).map((entry) => entry.raw!);
}

export type PaginatedResult<T> = ExplorerPagination<T>;

export function paginatePikpakEntries<T>(
  entries: T[],
  page: number,
  pageSize = 10,
): PaginatedResult<T> {
  const safePageSize = Math.max(1, Math.floor(pageSize) || 10);
  return paginateExplorerEntries(entries, page, safePageSize);
}

export function applyPikpakRangeSelection(
  selectedIds: string[],
  orderedIds: string[],
  anchorId: string | null,
  targetId: string,
  selectTarget: boolean,
): string[] {
  return applyExplorerRangeSelection(selectedIds, orderedIds, anchorId, targetId, selectTarget);
}

export function resolvePikpakWorkspaceTarget(
  basePath: string,
  subfolder: string
): { path: string; error: string } {
  const rawBase = String(basePath || '').trim();
  if (!rawBase || rawBase.includes('\\') || /[\x00-\x1f\x7f]/.test(rawBase)) {
    return {
      path: '',
      error: 'Pilih folder tujuan di dalam /workspace terlebih dahulu.',
    };
  }

  const trimmedBase = rawBase === '/workspace/' ? '/workspace' : rawBase.replace(/\/+$/, '');
  if (trimmedBase !== '/workspace' && !trimmedBase.startsWith('/workspace/')) {
    return {
      path: '',
      error: 'Folder tujuan harus berada di dalam /workspace.',
    };
  }

  const baseRest = trimmedBase === '/workspace' ? '' : trimmedBase.slice('/workspace/'.length);
  const baseSegments = baseRest ? baseRest.split('/') : [];
  for (const seg of baseSegments) {
    if (!seg || seg === '.' || seg === '..') {
      return {
        path: '',
        error: 'Folder dasar workspace mengandung segmen path yang tidak valid.',
      };
    }
  }
  const cleanBase = baseSegments.length ? `/workspace/${baseSegments.join('/')}` : '/workspace';
  if (cleanBase === '/workspace/tme3bot' || cleanBase.startsWith('/workspace/tme3bot/')) {
    return {
      path: '',
      error: 'Folder /workspace/tme3bot dicadangkan sistem dan tidak dapat dipilih.',
    };
  }

  const rawSub = String(subfolder || '').trim();
  if (!rawSub) {
    return { path: cleanBase, error: '' };
  }
  if (rawSub.startsWith('/') || rawSub.includes('\\') || /[\x00-\x1f\x7f]/.test(rawSub)) {
    return {
      path: '',
      error: 'Nama subfolder opsional tidak boleh diawali / atau memakai karakter ilegal.',
    };
  }
  const strippedSub = rawSub.replace(/\/+$/, '');
  const subSegments = strippedSub ? strippedSub.split('/') : [];
  for (const seg of subSegments) {
    if (!seg || seg === '.' || seg === '..') {
      return {
        path: '',
        error: 'Subfolder tidak valid (hindari "..", ".", atau garis miring ganda).',
      };
    }
  }

  const finalPath = subSegments.length
    ? `${cleanBase === '/workspace' ? '/workspace' : cleanBase}/${subSegments.join('/')}`
    : cleanBase;
  if (finalPath === '/workspace/tme3bot' || finalPath.startsWith('/workspace/tme3bot/')) {
    return {
      path: '',
      error: 'Folder tujuan tidak boleh masuk ke /workspace/tme3bot.',
    };
  }
  return { path: finalPath, error: '' };
}
