export type ExplorerEntryKind = 'file' | 'folder';

export type ExplorerSortMode =
  | 'name_asc'
  | 'name_desc'
  | 'size_desc'
  | 'size_asc'
  | 'modified_desc'
  | 'modified_asc'
  | 'type_asc'
  | 'type_desc';

export type ExplorerSizeFilter = 'all' | 'small' | 'medium' | 'large';

export type ExplorerEntry<T = unknown> = {
  id: string;
  name: string;
  kind: ExplorerEntryKind;
  size?: number | null;
  sizeKnown?: boolean;
  sizeIncomplete?: boolean;
  totalCount?: number | null;
  modifiedAt?: string | number | null;
  type?: string | null;
  selectable?: boolean;
  searchText?: string;
  raw?: T;
};

export type ExplorerPagination<T> = {
  items: T[];
  page: number;
  pageSize: number;
  totalPages: number;
  totalItems: number;
  startIndex: number;
  endIndex: number;
};

export type ExplorerSelectionSummary = {
  count: number;
  bytes: number;
  partial: boolean;
  unknownCount: number;
  hasKnownBytes: boolean;
  sizeLabel: string;
};

export type ExplorerFilterOptions<T = unknown> = {
  query?: string;
  sizeFilter?: ExplorerSizeFilter;
  sortMode?: ExplorerSortMode;
  foldersFirst?: boolean;
  predicate?: (entry: ExplorerEntry<T>) => boolean;
};

export type ExplorerSummaryOptions = {
  formatBytes?: (bytes: number) => string;
  partialSuffix?: string;
  unknownOnlyLabel?: string;
};

const MIB_100 = 100 * 1024 * 1024;
const GIB_1 = 1024 * 1024 * 1024;

export function formatExplorerBytes(raw?: string | number | null): string {
  const value = Number(raw ?? 0);
  if (!Number.isFinite(value) || value <= 0) return '0 B';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size >= 10 || unit === 0 ? size.toFixed(0) : size.toFixed(1)} ${units[unit]}`;
}

export function compareExplorerNames(a: string, b: string): number {
  return a.localeCompare(b, undefined, { numeric: true, sensitivity: 'base' });
}

function parseModifiedAt(raw?: string | number | null): number {
  if (raw === null || raw === undefined || raw === '') return 0;
  if (typeof raw === 'number') return Number.isFinite(raw) ? raw : 0;
  const ts = Date.parse(raw);
  return Number.isFinite(ts) ? ts : 0;
}

export function isExplorerEntrySizeKnown(
  entry: Pick<ExplorerEntry, 'kind' | 'size' | 'sizeKnown' | 'sizeIncomplete'>
): boolean {
  if (entry.sizeIncomplete === true) return false;
  if (entry.sizeKnown === true) return true;
  if (entry.sizeKnown === false) return false;
  const hasNumericSize = typeof entry.size === 'number' && Number.isFinite(entry.size);
  if (!hasNumericSize) return false;
  if (entry.kind === 'folder') return (entry.size as number) > 0;
  return (entry.size as number) >= 0;
}

export function summarizeExplorerSelection<
  T extends Pick<ExplorerEntry, 'kind' | 'size' | 'sizeKnown' | 'sizeIncomplete'> = ExplorerEntry
>(
  entries: ReadonlyArray<T>,
  options?: ExplorerSummaryOptions
): ExplorerSelectionSummary {
  const formatFn = options?.formatBytes ?? formatExplorerBytes;
  const partialSuffix = options?.partialSuffix ?? '+ (parsial)';
  const unknownOnlyLabel = options?.unknownOnlyLabel ?? 'ukuran parsial';

  let bytes = 0;
  let unknownCount = 0;

  for (const entry of entries) {
    const rawSize = typeof entry.size === 'number' && Number.isFinite(entry.size) ? entry.size : 0;
    if (rawSize > 0) {
      bytes += rawSize;
    }
    if (!isExplorerEntrySizeKnown(entry)) {
      unknownCount += 1;
    }
  }

  const partial = unknownCount > 0;
  const hasKnownBytes = bytes > 0;
  let sizeLabel = '';
  if (hasKnownBytes) {
    sizeLabel = partial ? `${formatFn(bytes)}${partialSuffix}` : formatFn(bytes);
  } else if (partial && entries.length > 0) {
    sizeLabel = unknownOnlyLabel;
  }

  return {
    count: entries.length,
    bytes,
    partial,
    unknownCount,
    hasKnownBytes,
    sizeLabel,
  };
}

export function filterAndSortExplorerEntries<T = unknown>(
  entries: ReadonlyArray<ExplorerEntry<T>>,
  options: ExplorerFilterOptions<T> = {}
): ExplorerEntry<T>[] {
  const query = (options.query ?? '').trim().toLowerCase();
  const sizeFilter = options.sizeFilter ?? 'all';
  const sortMode = options.sortMode ?? 'name_asc';
  const foldersFirst = options.foldersFirst ?? true;
  const predicate = options.predicate;

  const filtered = entries.filter((entry) => {
    if (predicate && !predicate(entry)) return false;
    if (query) {
      const nameMatch = entry.name.toLowerCase().includes(query);
      const extraMatch = entry.searchText ? entry.searchText.toLowerCase().includes(query) : false;
      if (!nameMatch && !extraMatch) return false;
    }
    if (sizeFilter === 'all') return true;
    const size = typeof entry.size === 'number' && Number.isFinite(entry.size) ? entry.size : 0;
    if (entry.kind === 'folder' && size <= 0) return false;
    if (!isExplorerEntrySizeKnown(entry) && size <= 0) return false;
    if (sizeFilter === 'small') return size < MIB_100;
    if (sizeFilter === 'medium') return size >= MIB_100 && size <= GIB_1;
    return size > GIB_1;
  });

  return [...filtered].sort((a, b) => {
    if (foldersFirst) {
      const aFolder = a.kind === 'folder' ? 0 : 1;
      const bFolder = b.kind === 'folder' ? 0 : 1;
      if (aFolder !== bFolder) return aFolder - bFolder;
    }
    if (sortMode === 'name_desc') return compareExplorerNames(b.name, a.name);
    if (sortMode === 'type_asc' || sortMode === 'type_desc') {
      const cmp = compareExplorerNames(a.type || '', b.type || '') || compareExplorerNames(a.name, b.name);
      return sortMode === 'type_desc' ? -cmp : cmp;
    }
    if (sortMode === 'size_desc') {
      return (Number(b.size) || 0) - (Number(a.size) || 0) || compareExplorerNames(a.name, b.name);
    }
    if (sortMode === 'size_asc') {
      return (Number(a.size) || 0) - (Number(b.size) || 0) || compareExplorerNames(a.name, b.name);
    }
    if (sortMode === 'modified_desc') {
      return (
        parseModifiedAt(b.modifiedAt) - parseModifiedAt(a.modifiedAt) ||
        compareExplorerNames(a.name, b.name)
      );
    }
    if (sortMode === 'modified_asc') {
      return (
        parseModifiedAt(a.modifiedAt) - parseModifiedAt(b.modifiedAt) ||
        compareExplorerNames(a.name, b.name)
      );
    }
    return compareExplorerNames(a.name, b.name);
  });
}

export function paginateExplorerEntries<T>(
  entries: ReadonlyArray<T>,
  page: number,
  pageSize = 10
): ExplorerPagination<T> {
  const totalItems = entries.length;
  if (pageSize <= 0) {
    return {
      items: [...entries],
      page: 1,
      pageSize: 0,
      totalPages: 1,
      totalItems,
      startIndex: totalItems > 0 ? 1 : 0,
      endIndex: totalItems,
    };
  }
  const safePageSize = Math.max(1, Math.floor(pageSize) || 10);
  const totalPages = Math.max(1, Math.ceil(totalItems / safePageSize));
  const safePage = Math.min(Math.max(1, Math.floor(page) || 1), totalPages);
  const offset = (safePage - 1) * safePageSize;
  const items = entries.slice(offset, offset + safePageSize);
  return {
    items,
    page: safePage,
    pageSize: safePageSize,
    totalPages,
    totalItems,
    startIndex: items.length > 0 ? offset + 1 : 0,
    endIndex: items.length > 0 ? offset + items.length : 0,
  };
}

export function applyExplorerRangeSelection(
  selectedIds: ReadonlyArray<string>,
  orderedIds: ReadonlyArray<string>,
  anchorId: string | null,
  targetId: string,
  selectTarget: boolean
): string[] {
  const targetIdx = orderedIds.indexOf(targetId);
  if (targetIdx === -1) return [...selectedIds];
  const anchorIdx = anchorId ? orderedIds.indexOf(anchorId) : -1;
  const rangeIds =
    anchorIdx === -1
      ? [targetId]
      : orderedIds.slice(Math.min(anchorIdx, targetIdx), Math.max(anchorIdx, targetIdx) + 1);

  if (selectTarget) {
    const next = [...selectedIds];
    const existing = new Set(selectedIds);
    for (const id of rangeIds) {
      if (!existing.has(id)) {
        next.push(id);
        existing.add(id);
      }
    }
    return next;
  }

  const removeSet = new Set(rangeIds);
  return selectedIds.filter((id) => !removeSet.has(id));
}

export function toggleExplorerIds(
  selectedIds: ReadonlyArray<string>,
  targetIds: ReadonlyArray<string>,
  selectAll: boolean
): string[] {
  if (!targetIds.length) return [...selectedIds];
  if (selectAll) {
    return [...new Set([...selectedIds, ...targetIds])];
  }
  const removeSet = new Set(targetIds);
  return selectedIds.filter((id) => !removeSet.has(id));
}
