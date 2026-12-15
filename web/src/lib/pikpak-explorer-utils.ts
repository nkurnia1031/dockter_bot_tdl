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
export type SortMode =
  | 'name_asc'
  | 'name_desc'
  | 'size_desc'
  | 'size_asc'
  | 'modified_desc'
  | 'modified_asc';
export type SizeFilter = 'all' | 'small' | 'medium' | 'large';

const MIB_100 = 100 * 1024 * 1024;
const GIB_1 = 1024 * 1024 * 1024;

export function formatPikpakBytes(raw?: string | number | null): string {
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
  let bytes = 0;
  let partial = false;
  for (const item of entries) {
    const size = Number(item.size || 0);
    if (size > 0) {
      bytes += size;
    } else if (item.kind === 'drive#folder') {
      partial = true;
    }
  }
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
  return a.localeCompare(b, undefined, { numeric: true, sensitivity: 'base' });
}

function parseTimestamp(raw?: string): number {
  if (!raw) return 0;
  const ts = Date.parse(raw);
  return Number.isFinite(ts) ? ts : 0;
}

export function filterAndSortPikpakEntries(
  entries: DriveEntry[],
  filterText: string,
  sizeFilter: SizeFilter,
  sortMode: SortMode,
): DriveEntry[] {
  const query = filterText.trim().toLowerCase();
  const filtered = entries.filter((item) => {
    if (query && !item.name.toLowerCase().includes(query)) return false;
    if (sizeFilter === 'all') return true;
    const size = Number(item.size || 0);
    if (item.kind === 'drive#folder' && size <= 0) return false;
    if (sizeFilter === 'small') return size < MIB_100;
    if (sizeFilter === 'medium') return size >= MIB_100 && size <= GIB_1;
    return size > GIB_1;
  });

  return [...filtered].sort((a, b) => {
    const aFolder = a.kind === 'drive#folder' ? 0 : 1;
    const bFolder = b.kind === 'drive#folder' ? 0 : 1;
    if (aFolder !== bFolder) return aFolder - bFolder;
    if (sortMode === 'name_desc') return comparePikpakNames(b.name, a.name);
    if (sortMode === 'size_desc') {
      return (b.size || 0) - (a.size || 0) || comparePikpakNames(a.name, b.name);
    }
    if (sortMode === 'size_asc') {
      return (a.size || 0) - (b.size || 0) || comparePikpakNames(a.name, b.name);
    }
    if (sortMode === 'modified_desc') {
      return (
        parseTimestamp(b.modified_time || b.created_time) -
          parseTimestamp(a.modified_time || a.created_time) || comparePikpakNames(a.name, b.name)
      );
    }
    if (sortMode === 'modified_asc') {
      return (
        parseTimestamp(a.modified_time || a.created_time) -
          parseTimestamp(b.modified_time || b.created_time) || comparePikpakNames(a.name, b.name)
      );
    }
    return comparePikpakNames(a.name, b.name);
  });
}

export type PaginatedResult<T> = {
  items: T[];
  page: number;
  pageSize: number;
  totalPages: number;
  totalItems: number;
  startIndex: number;
  endIndex: number;
};

export function paginatePikpakEntries<T>(
  entries: T[],
  page: number,
  pageSize = 10,
): PaginatedResult<T> {
  const safePageSize = Math.max(1, Math.floor(pageSize) || 10);
  const totalItems = entries.length;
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

export function applyPikpakRangeSelection(
  selectedIds: string[],
  orderedIds: string[],
  anchorId: string | null,
  targetId: string,
  selectTarget: boolean,
): string[] {
  const targetIdx = orderedIds.indexOf(targetId);
  if (targetIdx === -1) return selectedIds;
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
