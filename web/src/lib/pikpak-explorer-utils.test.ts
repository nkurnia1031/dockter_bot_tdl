import { describe, expect, it } from 'vitest';
import {
  canPikpakManage,
  canPikpakWrite,
  filterAndSortPikpakEntries,
  formatPikpakBytes,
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

  it('formats byte values cleanly', () => {
    expect(formatPikpakBytes(0)).toBe('0 B');
    expect(formatPikpakBytes(1024)).toBe('1.0 KiB');
    expect(formatPikpakBytes(2 * 1024 * 1024 * 1024)).toBe('2.0 GiB');
  });
});
