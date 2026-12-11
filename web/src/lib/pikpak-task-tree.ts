export type PikpakTaskLike = {
  task_key: string;
  gid: string;
  account_id: string;
  file_id: string;
  file_name: string;
  relative_dir: string;
  destination: string;
  expected_size: number;
  status: string;
  reason_code: string;
  reason_message: string;
  captcha_url?: string;
  cleanup_status?: string;
  cleanup_message?: string;
  completed_length: number;
  total_length: number;
  download_speed: number;
};

export type PikpakTaskGroupSummary = {
  totalTasks: number;
  doneTasks: number;
  activeTasks: number;
  pausedTasks: number;
  errorTasks: number;
  cancelledTasks: number;
  allTerminal: boolean;
  completedBytes: number;
  totalBytes: number;
  percent: number;
  downloadSpeed: number;
  directFileCount: number;
  directFolderCount: number;
};

export type PikpakTaskFolderNode<T extends PikpakTaskLike = PikpakTaskLike> = {
  id: string;
  name: string;
  relativePath: string;
  directFiles: T[];
  subfolders: PikpakTaskFolderNode<T>[];
  allTasks: T[];
  summary: PikpakTaskGroupSummary;
};

export type PikpakTaskBatch<T extends PikpakTaskLike = PikpakTaskLike> = {
  id: string;
  targetDir: string;
  directFiles: T[];
  subfolders: PikpakTaskFolderNode<T>[];
  allTasks: T[];
  summary: PikpakTaskGroupSummary;
};

const PAUSABLE_STATUSES = new Set(['active', 'queued', 'pending', 'refreshing']);
const RESUMABLE_STATUSES = new Set(['paused', 'captcha_blocked', 'error']);
const RESUMABLE_CLEANUP_STATUSES = new Set(['error', 'captcha_blocked']);
const DONE_STATUSES = new Set(['complete', 'skipped']);
const TERMINAL_STATUSES = new Set(['complete', 'skipped', 'cancelled']);

function normalizeSlashPath(raw: string): string {
  return String(raw || '').replaceAll('\\', '/').replace(/\/+/g, '/').replace(/\/$/, '');
}

function splitRelativeSegments(relativeDir: string): string[] {
  return normalizeSlashPath(relativeDir)
    .split('/')
    .map((part) => part.trim())
    .filter((part) => part.length > 0 && part !== '.' && part !== '..');
}

export function deriveTargetDir(task: PikpakTaskLike): string {
  const dest = normalizeSlashPath(task.destination);
  if (!dest) return '/workspace';
  const relSegments = splitRelativeSegments(task.relative_dir);
  const parts = dest.split('/');
  if (parts.length > 1) {
    parts.pop();
  }
  // Strip trailing relative_dir segments
  let matched = true;
  if (relSegments.length > 0 && parts.length >= relSegments.length) {
    const start = parts.length - relSegments.length;
    for (let i = 0; i < relSegments.length; i += 1) {
      if (parts[start + i] !== relSegments[i]) {
        matched = false;
        break;
      }
    }
    if (matched) {
      parts.splice(start, relSegments.length);
    }
  }
  const joined = parts.join('/');
  return joined || '/';
}

function summarizeTasks<T extends PikpakTaskLike>(
  tasks: T[],
  directFileCount: number,
  directFolderCount: number,
): PikpakTaskGroupSummary {
  let doneTasks = 0;
  let activeTasks = 0;
  let pausedTasks = 0;
  let errorTasks = 0;
  let cancelledTasks = 0;
  let completedBytes = 0;
  let totalBytes = 0;
  let downloadSpeed = 0;

  for (const task of tasks) {
    if (DONE_STATUSES.has(task.status)) doneTasks += 1;
    else if (PAUSABLE_STATUSES.has(task.status)) activeTasks += 1;
    else if (task.status === 'paused') pausedTasks += 1;
    else if (task.status === 'error' || task.status === 'captcha_blocked') errorTasks += 1;
    else if (task.status === 'cancelled') cancelledTasks += 1;

    const total = Number(task.total_length || task.expected_size || 0);
    const completed = DONE_STATUSES.has(task.status) && total > 0
      ? Math.max(Number(task.completed_length || 0), total)
      : Number(task.completed_length || 0);
    completedBytes += Math.max(0, completed);
    totalBytes += Math.max(0, total);
    downloadSpeed += Math.max(0, Number(task.download_speed || 0));
  }

  const totalTasks = tasks.length;
  const percent = totalBytes > 0
    ? Math.min(100, Math.round((completedBytes / totalBytes) * 100))
    : totalTasks > 0
      ? Math.round((doneTasks / totalTasks) * 100)
      : 0;

  return {
    totalTasks,
    doneTasks,
    activeTasks,
    pausedTasks,
    errorTasks,
    cancelledTasks,
    allTerminal: totalTasks > 0 && activeTasks === 0 && pausedTasks === 0 && errorTasks === 0,
    completedBytes,
    totalBytes,
    percent,
    downloadSpeed,
    directFileCount,
    directFolderCount,
  };
}

type MutableFolder<T extends PikpakTaskLike> = {
  name: string;
  relativePath: string;
  directFiles: T[];
  children: Map<string, MutableFolder<T>>;
};

function compareNames(a: string, b: string): number {
  return a.localeCompare(b, undefined, { sensitivity: 'base', numeric: true });
}

function assembleTreeLevel<T extends PikpakTaskLike>(
  targetDir: string,
  rawFiles: T[],
  children: Map<string, MutableFolder<T>>,
): {
  directFiles: T[];
  subfolders: PikpakTaskFolderNode<T>[];
  allTasks: T[];
  summary: PikpakTaskGroupSummary;
} {
  const directFiles = [...rawFiles].sort((a, b) => compareNames(a.file_name, b.file_name));
  const subfolders = Array.from(children.values())
    .sort((a, b) => compareNames(a.name, b.name))
    .map((child) => finalizeFolder(targetDir, child));

  const allTasks: T[] = [...directFiles];
  for (const sub of subfolders) {
    allTasks.push(...sub.allTasks);
  }

  return {
    directFiles,
    subfolders,
    allTasks,
    summary: summarizeTasks(allTasks, directFiles.length, subfolders.length),
  };
}

function finalizeFolder<T extends PikpakTaskLike>(
  targetDir: string,
  node: MutableFolder<T>,
): PikpakTaskFolderNode<T> {
  return {
    id: `folder:${targetDir}/${node.relativePath}`,
    name: node.name,
    relativePath: node.relativePath,
    ...assembleTreeLevel(targetDir, node.directFiles, node.children),
  };
}

export function buildPikpakTaskBatches<T extends PikpakTaskLike>(tasks: T[]): PikpakTaskBatch<T>[] {
  const groups = new Map<string, { directFiles: T[]; children: Map<string, MutableFolder<T>> }>();

  for (const task of tasks) {
    const targetDir = deriveTargetDir(task);
    let group = groups.get(targetDir);
    if (!group) {
      group = { directFiles: [], children: new Map() };
      groups.set(targetDir, group);
    }

    const segments = splitRelativeSegments(task.relative_dir);
    if (segments.length === 0) {
      group.directFiles.push(task);
      continue;
    }

    let currentChildren = group.children;
    let currentFolder: MutableFolder<T> | undefined;
    let builtPath = '';
    for (const seg of segments) {
      builtPath = builtPath ? `${builtPath}/${seg}` : seg;
      let next = currentChildren.get(seg);
      if (!next) {
        next = { name: seg, relativePath: builtPath, directFiles: [], children: new Map() };
        currentChildren.set(seg, next);
      }
      currentFolder = next;
      currentChildren = next.children;
    }
    currentFolder?.directFiles.push(task);
  }

  const batches: PikpakTaskBatch<T>[] = [];
  for (const [targetDir, group] of groups.entries()) {
    batches.push({
      id: `batch:${targetDir}`,
      targetDir,
      ...assembleTreeLevel(targetDir, group.directFiles, group.children),
    });
  }

  return batches.sort((a, b) => Number(a.summary.allTerminal) - Number(b.summary.allTerminal));
}

export function formatDirectFolderCounts(summary: PikpakTaskGroupSummary): string {
  if (summary.directFolderCount > 0) {
    return `${summary.directFileCount} file · ${summary.directFolderCount} folder`;
  }
  return `${summary.directFileCount} file`;
}

export function isPikpakTaskPausable(task: PikpakTaskLike): boolean {
  return PAUSABLE_STATUSES.has(task.status);
}

export function isPikpakTaskResumable(task: PikpakTaskLike): boolean {
  return (
    RESUMABLE_STATUSES.has(task.status) ||
    RESUMABLE_CLEANUP_STATUSES.has(task.cleanup_status || '')
  );
}

export function isPikpakTaskTerminal(task: PikpakTaskLike): boolean {
  return TERMINAL_STATUSES.has(task.status);
}

export function pausablePikpakTasks<T extends PikpakTaskLike>(tasks: T[]): T[] {
  return tasks.filter(isPikpakTaskPausable);
}

export function resumablePikpakTasks<T extends PikpakTaskLike>(tasks: T[]): T[] {
  return tasks.filter(isPikpakTaskResumable);
}

export function cancellablePikpakTasks<T extends PikpakTaskLike>(tasks: T[]): T[] {
  return tasks.filter((task) => !isPikpakTaskTerminal(task));
}
