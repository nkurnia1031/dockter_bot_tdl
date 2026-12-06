import { describe, expect, it } from 'vitest';
import {
  canPikpakManage,
  canPikpakWrite,
  filterAndSortPikpakEntries,
  formatPikpakBytes,
  formatPikpakEntrySize,
  formatPikpakSelectionSize,
  type DriveEntry,
} from './pikpak-explorer-utils';

const sample: DriveEntry[] = [
  { id: 'f-z', kind: 'drive#folder', name: 'Zeta', size: 0, modified_time: '2026-12-01T00:00:00Z' },
  { id: 'f-a', kind: 'drive#folder', name: 'AlphaDir', size: 0, modified_time: '2026-12-05T00:00:00Z' },
  { id: 'b', kind: 'drive#file', name: 'Small.mp4', size: 1024, modified_time: '2026-12-06T00:00:00Z' },
  {
    id: 'a',
    kind: 'drive#file',
    name: 'Huge.mkv',
    size: 2 * 1024 * 1024 * 1024,
    modified_time: '2026-12-02T00:00:00Z',
  },
];

describe('pikpak-explorer-utils', () => {
  it('keeps folders first and supports name, size, and modified date sorting', () => {
    expect(filterAndSortPikpakEntries(sample, '', 'all', 'name_asc').map((e) => e.name)).toEqual([
      'AlphaDir',
      'Zeta',
      'Huge.mkv',
      'Small.mp4',
    ]);
    expect(filterAndSortPikpakEntries(sample, '', 'all', 'size_desc').map((e) => e.name)).toEqual([
      'AlphaDir',
      'Zeta',
      'Huge.mkv',
      'Small.mp4',
    ]);
    expect(filterAndSortPikpakEntries(sample, '', 'all', 'modified_desc').map((e) => e.name)).toEqual([
      'AlphaDir',
      'Zeta',
      'Small.mp4',
      'Huge.mkv',
    ]);
    expect(filterAndSortPikpakEntries(sample, '', 'all', 'modified_asc').map((e) => e.name)).toEqual([
      'Zeta',
      'AlphaDir',
      'Huge.mkv',
      'Small.mp4',
    ]);
  });

  it('sorts numeric folder and file names naturally (1, 2, 3, 10, 20, 100)', () => {
    const numbered: DriveEntry[] = [
      { id: '100', kind: 'drive#folder', name: '100', size: 0 },
      { id: '20', kind: 'drive#folder', name: '20', size: 0 },
      { id: '2', kind: 'drive#folder', name: '2', size: 0 },
      { id: '10', kind: 'drive#folder', name: '10', size: 0 },
      { id: '1', kind: 'drive#folder', name: '1', size: 0 },
      { id: '3', kind: 'drive#folder', name: '3', size: 0 },
      { id: 'f10', kind: 'drive#file', name: 'Episode 10.mkv', size: 100 },
      { id: 'f2', kind: 'drive#file', name: 'Episode 2.mkv', size: 100 },
    ];

    expect(
      filterAndSortPikpakEntries(numbered, '', 'all', 'name_asc').map((e) => e.name)
    ).toEqual(['1', '2', '3', '10', '20', '100', 'Episode 2.mkv', 'Episode 10.mkv']);

    expect(
      filterAndSortPikpakEntries(numbered, '', 'all', 'name_desc').map((e) => e.name)
    ).toEqual(['100', '20', '10', '3', '2', '1', 'Episode 10.mkv', 'Episode 2.mkv']);
  });

  it('filters by name and size buckets', () => {
    expect(filterAndSortPikpakEntries(sample, 'huge', 'all', 'name_asc').map((e) => e.id)).toEqual([
      'a',
    ]);
    expect(filterAndSortPikpakEntries(sample, '', 'large', 'name_asc').map((e) => e.id)).toEqual([
      'a',
    ]);
    expect(filterAndSortPikpakEntries(sample, '', 'small', 'name_asc').map((e) => e.id)).toEqual([
      'b',
    ]);
  });

  it('evaluates write and manage permissions from token scopes', () => {
    expect(canPikpakWrite(['files:read'])).toBe(false);
    expect(canPikpakWrite(['files:read', 'files:write'])).toBe(true);
    expect(canPikpakManage(['files:read', 'files:write'])).toBe(false);
    expect(canPikpakManage(['files:read', 'files:write', 'files:manage'])).toBe(true);
    expect(canPikpakWrite(undefined)).toBe(true);
  });

  it('formats byte values and folder sizes cleanly', () => {
    expect(formatPikpakBytes(0)).toBe('0 B');
    expect(formatPikpakBytes(1024)).toBe('1.0 KiB');
    expect(formatPikpakBytes(2 * 1024 * 1024 * 1024)).toBe('2.0 GiB');
    expect(
      formatPikpakEntrySize({
        id: 'd1',
        kind: 'drive#folder',
        name: '425',
        size: 120 * 1024 * 1024,
        total_count: 13,
      })
    ).toBe('120 MiB · 13 item');
    expect(
      formatPikpakEntrySize({ id: 'd2', kind: 'drive#folder', name: 'Empty', size: 0 })
    ).toBe('Folder');

    const withFolderSize: DriveEntry[] = [
      { id: 'd-big', kind: 'drive#folder', name: 'BigDir', size: 2 * 1024 * 1024 * 1024 },
      { id: 'd-zero', kind: 'drive#folder', name: 'ZeroDir', size: 0 },
    ];
    expect(
      filterAndSortPikpakEntries(withFolderSize, '', 'large', 'name_asc').map((e) => e.id)
    ).toEqual(['d-big']);

    expect(
      formatPikpakSelectionSize([
        { id: 'f1', kind: 'drive#file', name: 'a.mp4', size: 1024 },
        { id: 'd1', kind: 'drive#folder', name: 'Known', size: 2048 },
      ])
    ).toBe('3.0 KiB');
    expect(
      formatPikpakSelectionSize([
        { id: 'f1', kind: 'drive#file', name: 'a.mp4', size: 1024 },
        { id: 'd2', kind: 'drive#folder', name: 'Unknown', size: 0 },
      ])
    ).toBe('1.0 KiB+');
    expect(
      formatPikpakSelectionSize([{ id: 'd2', kind: 'drive#folder', name: 'Unknown', size: 0 }])
    ).toBe('');
  });
});
