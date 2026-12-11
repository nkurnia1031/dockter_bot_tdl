import { describe, expect, it } from 'vitest';
import {
  buildPikpakTaskBatches,
  cancellablePikpakTasks,
  formatDirectFolderCounts,
  pausablePikpakTasks,
  resumablePikpakTasks,
  type PikpakTaskLike,
} from './pikpak-task-tree';

function makeTask(overrides: Partial<PikpakTaskLike> & { task_key: string; file_name: string }): PikpakTaskLike {
  const rel = overrides.relative_dir ?? '';
  const target = '/workspace/aria2';
  const defaultDest = rel ? `${target}/${rel}/${overrides.file_name}` : `${target}/${overrides.file_name}`;
  return {
    gid: '',
    account_id: 'acc-1',
    file_id: overrides.task_key,
    relative_dir: rel,
    destination: defaultDest,
    expected_size: 1000,
    status: 'active',
    reason_code: '',
    reason_message: '',
    completed_length: 0,
    total_length: 1000,
    download_speed: 0,
    ...overrides,
  };
}

describe('pikpak-task-tree', () => {
  it('groups tasks by target_dir into batches and builds nested collapsible folders with direct counts', () => {
    const tasks: PikpakTaskLike[] = [
      // Batch /workspace/aria2 -> Folder A has 2 direct files + 2 direct subfolders (Sub1, Sub2)
      makeTask({
        task_key: 't1',
        file_name: 'a1.mp4',
        relative_dir: 'Folder A',
        status: 'complete',
        completed_length: 1000,
        total_length: 1000,
      }),
      makeTask({
        task_key: 't2',
        file_name: 'a2.mp4',
        relative_dir: 'Folder A',
        status: 'active',
        completed_length: 500,
        total_length: 1000,
        download_speed: 250,
      }),
      makeTask({
        task_key: 't3',
        file_name: 'sub1.mkv',
        relative_dir: 'Folder A/Sub1',
        status: 'paused',
        completed_length: 200,
        total_length: 2000,
      }),
      makeTask({
        task_key: 't4',
        file_name: 'deep.mkv',
        relative_dir: 'Folder A/Sub2/Deep',
        status: 'pending',
        completed_length: 0,
        total_length: 1000,
      }),
      // Single root file directly in /workspace/aria2
      makeTask({
        task_key: 't5',
        file_name: 'root.jpg',
        relative_dir: '',
        status: 'active',
        completed_length: 300,
        total_length: 1000,
      }),
      // Second batch targeting /workspace/biasa (all terminal)
      makeTask({
        task_key: 't6',
        file_name: 'done.zip',
        relative_dir: 'Arsip',
        destination: '/workspace/biasa/Arsip/done.zip',
        status: 'complete',
        completed_length: 500,
        total_length: 500,
      }),
    ];

    const batches = buildPikpakTaskBatches(tasks);
    expect(batches).toHaveLength(2);

    // Active batch first
    const ariaBatch = batches[0];
    expect(ariaBatch.id).toBe('batch:/workspace/aria2');
    expect(ariaBatch.targetDir).toBe('/workspace/aria2');
    expect(ariaBatch.directFiles.map((f) => f.file_name)).toEqual(['root.jpg']);
    expect(ariaBatch.summary.directFileCount).toBe(1);
    expect(ariaBatch.summary.directFolderCount).toBe(1);
    expect(ariaBatch.summary.totalTasks).toBe(5);
    expect(ariaBatch.summary.doneTasks).toBe(1);
    expect(ariaBatch.summary.completedBytes).toBe(2000);
    expect(ariaBatch.summary.totalBytes).toBe(6000);
    expect(ariaBatch.summary.percent).toBe(33);
    expect(ariaBatch.summary.downloadSpeed).toBe(250);
    expect(ariaBatch.summary.allTerminal).toBe(false);

    // Folder A: 2 direct files, 2 direct subfolders (Sub1, Sub2) — NOT counting Deep directly!
    const folderA = ariaBatch.subfolders[0];
    expect(folderA.id).toBe('folder:/workspace/aria2/Folder A');
    expect(folderA.name).toBe('Folder A');
    expect(folderA.directFiles.map((f) => f.file_name)).toEqual(['a1.mp4', 'a2.mp4']);
    expect(folderA.summary.directFileCount).toBe(2);
    expect(folderA.summary.directFolderCount).toBe(2);
    expect(formatDirectFolderCounts(folderA.summary)).toBe('2 file · 2 folder');
    expect(folderA.summary.totalTasks).toBe(4);
    expect(folderA.summary.doneTasks).toBe(1);
    expect(folderA.allTasks).toHaveLength(4);

    // Sub2 has 0 direct files, 1 direct subfolder (Deep)
    const sub2 = folderA.subfolders[1];
    expect(sub2.name).toBe('Sub2');
    expect(sub2.summary.directFileCount).toBe(0);
    expect(sub2.summary.directFolderCount).toBe(1);
    expect(formatDirectFolderCounts(sub2.summary)).toBe('0 file · 1 folder');
    expect(sub2.subfolders[0].name).toBe('Deep');
    expect(formatDirectFolderCounts(sub2.subfolders[0].summary)).toBe('1 file');

    // Terminal batch second
    const biasaBatch = batches[1];
    expect(biasaBatch.targetDir).toBe('/workspace/biasa');
    expect(biasaBatch.summary.allTerminal).toBe(true);
  });

  it('filters eligible tasks for batch/folder bulk actions', () => {
    const items = [
      makeTask({ task_key: '1', file_name: 'a', status: 'active' }),
      makeTask({ task_key: '2', file_name: 'b', status: 'pending' }),
      makeTask({ task_key: '3', file_name: 'c', status: 'paused' }),
      makeTask({ task_key: '4', file_name: 'd', status: 'captcha_blocked' }),
      makeTask({ task_key: '5', file_name: 'e', status: 'error' }),
      makeTask({ task_key: '6', file_name: 'f', status: 'complete', cleanup_status: 'done' }),
      makeTask({ task_key: '7', file_name: 'g', status: 'cancelled' }),
      makeTask({ task_key: '8', file_name: 'h', status: 'complete', cleanup_status: 'error' }),
      makeTask({ task_key: '9', file_name: 'i', status: 'skipped', cleanup_status: 'captcha_blocked' }),
    ];

    expect(pausablePikpakTasks(items).map((t) => t.task_key)).toEqual(['1', '2']);
    expect(resumablePikpakTasks(items).map((t) => t.task_key)).toEqual(['3', '4', '5', '8', '9']);
    expect(cancellablePikpakTasks(items).map((t) => t.task_key)).toEqual(['1', '2', '3', '4', '5']);
  });
});
