import type { DriveEntry } from '$lib/pikpak-explorer-utils';

export type SharedLinkFileItem = {
  file_key: string;
  file_name: string;
  relative_path: string;
  kind: string;
  size_bytes: number | null;
  item_count?: number;
  status: string;
  worker: string;
  batch_id: string;
  task_ref: string;
  error_message: string;
  updated_at: string;
};

export type SharedLinkStatusCounts = {
  total: number;
  complete: number;
  failed: number;
  active: number;
  pending: number;
};

export type SharedLinkBadgeKind =
  | 'active'
  | 'active_partial'
  | 'imported'
  | 'partial'
  | 'failed'
  | 'cancelled'
  | null;

export type SharedLinkStatusFilter = 'all' | 'failed' | 'active' | 'pending' | 'complete';

export type SharedLinkNode = DriveEntry & {
  folderPath: string;
  folderKey: string;
  scanned: boolean;
  status: string;
  worker: string;
  error_message: string;
  badge: SharedLinkBadgeKind;
  counts: SharedLinkStatusCounts;
  leafFileKeys: string[];
};

export const ACTIVE_SHARED_STATUSES = new Set(['queued', 'running']);
export const FAILED_SHARED_STATUSES = new Set(['failed', 'cancelled']);

export function normalizeRelPath(relativePath: string, fileName: string): string[] {
  const cleaned = String(relativePath || fileName || '')
    .replace(/\\/g, '/')
    .replace(/^\/+|\/+$/g, '');
  if (!cleaned) return [fileName || 'unnamed'];
  const parts = cleaned.split('/').filter((seg) => seg.length > 0 && seg !== '.');
  return parts.length > 0 ? parts : [fileName || 'unnamed'];
}

export function computeFileBadge(status: string): SharedLinkBadgeKind {
  if (ACTIVE_SHARED_STATUSES.has(status)) return 'active';
  if (status === 'complete') return 'imported';
  if (status === 'failed') return 'failed';
  if (status === 'cancelled') return 'cancelled';
  return null;
}

export function computeFolderBadge(counts: SharedLinkStatusCounts): SharedLinkBadgeKind {
  if (counts.total <= 0) return null;
  if (counts.active === counts.total) return 'active';
  if (counts.active > 0) return 'active_partial';
  if (counts.complete === counts.total) return 'imported';
  if (counts.failed > 0 && counts.complete === 0) return 'failed';
  if (counts.complete > 0) return 'partial';
  return null;
}

function addFileToCounts(counts: SharedLinkStatusCounts, status: string): void {
  counts.total += 1;
  if (status === 'complete') counts.complete += 1;
  else if (FAILED_SHARED_STATUSES.has(status)) counts.failed += 1;
  else if (ACTIVE_SHARED_STATUSES.has(status)) counts.active += 1;
  else counts.pending += 1;
}

export function matchesStatusFilter(
  node: SharedLinkNode,
  filter: SharedLinkStatusFilter
): boolean {
  if (filter === 'all') return true;
  if (node.kind === 'drive#folder' && node.counts.total > 0) {
    if (filter === 'failed') return node.counts.failed > 0;
    if (filter === 'active') return node.counts.active > 0;
    if (filter === 'pending') return node.counts.pending > 0;
    return node.counts.complete > 0;
  }
  if (filter === 'failed') return FAILED_SHARED_STATUSES.has(node.status);
  if (filter === 'active') return ACTIVE_SHARED_STATUSES.has(node.status);
  if (filter === 'pending') return node.status === 'pending';
  return node.status === 'complete';
}

export function buildSharedLinkFolderEntries(
  files: SharedLinkFileItem[],
  currentFolderPath: string
): SharedLinkNode[] {
  const prefix = currentFolderPath
    ? currentFolderPath.replace(/^\/+|\/+$/g, '').split('/').filter(Boolean)
    : [];

  type FolderAcc = {
    name: string;
    folderPath: string;
    folderKey: string;
    scanned: boolean;
    selfStatus: string;
    size: number;
    reportedSize: number;
    reportedCount: number;
    counts: SharedLinkStatusCounts;
    leafFileKeys: string[];
    latestUpdated: string;
  };

  const folders = new Map<string, FolderAcc>();
  const directFiles: SharedLinkNode[] = [];

  function ensureFolder(folderName: string, nextPath: string, updatedAt: string): FolderAcc {
    let acc = folders.get(folderName);
    if (!acc) {
      acc = {
        name: folderName,
        folderPath: nextPath,
        folderKey: '',
        scanned: false,
        selfStatus: 'pending',
        size: 0,
        reportedSize: 0,
        reportedCount: 0,
        counts: { total: 0, complete: 0, failed: 0, active: 0, pending: 0 },
        leafFileKeys: [],
        latestUpdated: updatedAt || '',
      };
      folders.set(folderName, acc);
    }
    return acc;
  }

  for (const file of files) {
    const parts = normalizeRelPath(file.relative_path, file.file_name);
    if (parts.length <= prefix.length) continue;
    let matchesPrefix = true;
    for (let i = 0; i < prefix.length; i += 1) {
      if (parts[i] !== prefix[i]) {
        matchesPrefix = false;
        break;
      }
    }
    if (!matchesPrefix) continue;

    if (file.kind === 'folder') {
      const folderName = parts[prefix.length];
      const nextPath = prefix.length ? `${prefix.join('/')}/${folderName}` : folderName;
      const acc = ensureFolder(folderName, nextPath, file.updated_at || '');
      if (parts.length === prefix.length + 1) {
        acc.folderKey = file.file_key;
        if (file.task_ref === 'scanned') acc.scanned = true;
        if (file.status && file.status !== 'pending') acc.selfStatus = file.status;
        if (file.size_bytes !== null && file.size_bytes > 0) {
          acc.reportedSize = Math.max(acc.reportedSize, file.size_bytes);
        }
        if (typeof file.item_count === 'number' && file.item_count > 0) {
          acc.reportedCount = Math.max(acc.reportedCount, file.item_count);
        }
      } else {
        // Has nested child folder -> parent folder was already scanned; include unscanned child folder key & rollup
        acc.scanned = true;
        if (file.task_ref !== 'scanned') {
          if (file.file_key) acc.leafFileKeys.push(file.file_key);
          if (file.size_bytes !== null && file.size_bytes > 0) acc.size += file.size_bytes;
          if (typeof file.item_count === 'number' && file.item_count > 0) {
            acc.reportedCount += file.item_count;
          }
        }
      }
      if (file.updated_at && file.updated_at > acc.latestUpdated) {
        acc.latestUpdated = file.updated_at;
      }
      continue;
    }

    if (parts.length === prefix.length + 1) {
      const counts: SharedLinkStatusCounts = {
        total: 0,
        complete: 0,
        failed: 0,
        active: 0,
        pending: 0,
      };
      addFileToCounts(counts, file.status);
      directFiles.push({
        id: file.file_key,
        kind: 'drive#file',
        name: parts[prefix.length],
        size: file.size_bytes !== null && file.size_bytes >= 0 ? file.size_bytes : 0,
        modified_time: file.updated_at || '',
        path: file.relative_path || file.file_name,
        folderPath: currentFolderPath,
        folderKey: '',
        scanned: true,
        status: file.status,
        worker: file.worker,
        error_message: file.error_message,
        badge: computeFileBadge(file.status),
        counts,
        leafFileKeys: [file.file_key],
      });
    } else {
      const folderName = parts[prefix.length];
      const nextPath = prefix.length ? `${prefix.join('/')}/${folderName}` : folderName;
      const acc = ensureFolder(folderName, nextPath, file.updated_at || '');
      acc.scanned = true;
      if (file.size_bytes !== null && file.size_bytes > 0) {
        acc.size += file.size_bytes;
      }
      addFileToCounts(acc.counts, file.status);
      acc.leafFileKeys.push(file.file_key);
      if (file.updated_at && file.updated_at > acc.latestUpdated) {
        acc.latestUpdated = file.updated_at;
      }
    }
  }

  const folderNodes: SharedLinkNode[] = Array.from(folders.values()).map((acc) => {
    const badge = acc.counts.total > 0 ? computeFolderBadge(acc.counts) : computeFileBadge(acc.selfStatus);
    const leafKeys =
      acc.leafFileKeys.length > 0
        ? acc.leafFileKeys
        : acc.folderKey
          ? [acc.folderKey]
          : [];
    const effectiveSize = Math.max(acc.size, acc.reportedSize);
    const effectiveCount = Math.max(acc.counts.total, acc.reportedCount);
    return {
      id: `__dir__:${acc.folderPath}`,
      kind: 'drive#folder',
      name: acc.name,
      size: effectiveSize,
      total_count: effectiveCount,
      modified_time: acc.latestUpdated,
      path: acc.folderPath,
      folderPath: acc.folderPath,
      folderKey: acc.folderKey,
      scanned: acc.scanned,
      status:
        acc.counts.total > 0
          ? acc.counts.failed > 0
            ? 'failed'
            : acc.counts.complete === acc.counts.total
              ? 'complete'
              : 'pending'
          : acc.selfStatus,
      worker: '',
      error_message: '',
      badge,
      counts: acc.counts,
      leafFileKeys: leafKeys,
    };
  });

  return [...folderNodes, ...directFiles];
}

export function expandSelectedNodesToFileKeys(nodes: SharedLinkNode[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const node of nodes) {
    for (const key of node.leafFileKeys) {
      if (key && !seen.has(key)) {
        seen.add(key);
        out.push(key);
      }
    }
  }
  return out;
}
