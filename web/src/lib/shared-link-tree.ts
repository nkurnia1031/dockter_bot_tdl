import type { DriveEntry } from '$lib/pikpak-explorer-utils';

export type SharedLinkFileItem = {
  file_key: string;
  file_name: string;
  relative_path: string;
  kind: string;
  size_bytes: number | null;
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
  if (node.kind === 'drive#folder') {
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
    size: number;
    counts: SharedLinkStatusCounts;
    leafFileKeys: string[];
    latestUpdated: string;
  };

  const folders = new Map<string, FolderAcc>();
  const directFiles: SharedLinkNode[] = [];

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
      let acc = folders.get(folderName);
      if (!acc) {
        acc = {
          name: folderName,
          folderPath: nextPath,
          size: 0,
          counts: { total: 0, complete: 0, failed: 0, active: 0, pending: 0 },
          leafFileKeys: [],
          latestUpdated: file.updated_at || '',
        };
        folders.set(folderName, acc);
      }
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

  const folderNodes: SharedLinkNode[] = Array.from(folders.values()).map((acc) => ({
    id: `__dir__:${acc.folderPath}`,
    kind: 'drive#folder',
    name: acc.name,
    size: acc.size,
    modified_time: acc.latestUpdated,
    path: acc.folderPath,
    folderPath: acc.folderPath,
    status: acc.counts.failed > 0 ? 'failed' : acc.counts.complete === acc.counts.total ? 'complete' : 'pending',
    worker: '',
    error_message: '',
    badge: computeFolderBadge(acc.counts),
    counts: acc.counts,
    leafFileKeys: acc.leafFileKeys,
  }));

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
