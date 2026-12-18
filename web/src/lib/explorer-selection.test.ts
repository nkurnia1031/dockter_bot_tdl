import { describe, expect, it } from 'vitest';
import {
  applyExplorerRangeSelection,
  compareExplorerNames,
  filterAndSortExplorerEntries,
  formatExplorerBytes,
  isExplorerEntrySizeKnown,
  paginateExplorerEntries,
  summarizeExplorerSelection,
  toggleExplorerIds,
  type ExplorerEntry,
} from './explorer-selection';
import { createExplorerSelection } from './explorer-selection.svelte';

const MIB = 1024 * 1024;
const GIB = 1024 * 1024 * 1024;

const sampleEntries: ExplorerEntry<{ tag?: string }>[] = [
  {
    id: 'dir-2',
    name: 'Folder 10',
    kind: 'folder',
    size: 250 * MIB,
    totalCount: 4,
    modifiedAt: '2026-12-02T00:00:00Z',
  },
  {
    id: 'dir-1',
    name: 'Folder 2',
    kind: 'folder',
    size: null,
    modifiedAt: '2026-12-05T00:00:00Z',
  },
  {
    id: 'file-small',
    name: 'Clip 2.mp4',
    kind: 'file',
    size: 12 * MIB,
    modifiedAt: '2026-12-06T00:00:00Z',
    searchText: 'anime bonus',
  },
  {
    id: 'file-medium',
    name: 'Clip 10.mp4',
    kind: 'file',
    size: 300 * MIB,
    modifiedAt: '2026-12-04T00:00:00Z',
  },
  {
    id: 'file-large',
    name: 'Movie.mkv',
    kind: 'file',
    size: 2 * GIB,
    modifiedAt: '2026-12-01T00:00:00Z',
  },
];

describe('explorer-selection pure utilities', () => {
  it('compares names naturally with numeric ordering', () => {
    const names = ['10', '2', '1', '100', 'Episode 10.mkv', 'Episode 2.mkv'];
    expect([...names].sort(compareExplorerNames)).toEqual([
      '1',
      '2',
      '10',
      '100',
      'Episode 2.mkv',
      'Episode 10.mkv',
    ]);
  });

  it('determines whether entry sizes are known or incomplete', () => {
    expect(isExplorerEntrySizeKnown({ kind: 'file', size: 1024 })).toBe(true);
    expect(isExplorerEntrySizeKnown({ kind: 'file', size: 0 })).toBe(true);
    expect(isExplorerEntrySizeKnown({ kind: 'file', size: null })).toBe(false);
    expect(isExplorerEntrySizeKnown({ kind: 'file', size: undefined })).toBe(false);
    expect(isExplorerEntrySizeKnown({ kind: 'file', size: 1024, sizeIncomplete: true })).toBe(false);
    expect(isExplorerEntrySizeKnown({ kind: 'folder', size: 512 })).toBe(true);
    expect(isExplorerEntrySizeKnown({ kind: 'folder', size: 512, sizeIncomplete: true })).toBe(false);
    expect(isExplorerEntrySizeKnown({ kind: 'folder', size: 0 })).toBe(false);
    expect(isExplorerEntrySizeKnown({ kind: 'folder', size: 0, sizeKnown: true })).toBe(true);
  });

  it('filters by query (name + searchText) and size buckets, and sorts with folders first', () => {
    expect(
      filterAndSortExplorerEntries(sampleEntries, {
        query: '',
        sizeFilter: 'all',
        sortMode: 'name_asc',
      }).map((e) => e.id)
    ).toEqual(['dir-1', 'dir-2', 'file-small', 'file-medium', 'file-large']);

    expect(
      filterAndSortExplorerEntries(sampleEntries, {
        query: 'anime',
        sizeFilter: 'all',
        sortMode: 'name_asc',
      }).map((e) => e.id)
    ).toEqual(['file-small']);

    expect(
      filterAndSortExplorerEntries(sampleEntries, {
        query: '',
        sizeFilter: 'medium',
        sortMode: 'size_desc',
      }).map((e) => e.id)
    ).toEqual(['dir-2', 'file-medium']);

    expect(
      filterAndSortExplorerEntries(sampleEntries, {
        query: '',
        sizeFilter: 'large',
        sortMode: 'name_asc',
      }).map((e) => e.id)
    ).toEqual(['file-large']);

    expect(
      filterAndSortExplorerEntries(sampleEntries, {
        query: '',
        sizeFilter: 'all',
        sortMode: 'modified_desc',
        foldersFirst: false,
      }).map((e) => e.id)
    ).toEqual(['file-small', 'dir-1', 'file-medium', 'dir-2', 'file-large']);
  });

  it('paginates entries with clamping and supports pageSize 0 as all items', () => {
    const items = Array.from({ length: 25 }, (_, i) => `item-${i + 1}`);
    const p1 = paginateExplorerEntries(items, 1, 10);
    expect(p1).toMatchObject({
      page: 1,
      pageSize: 10,
      totalPages: 3,
      totalItems: 25,
      startIndex: 1,
      endIndex: 10,
    });
    expect(p1.items).toHaveLength(10);

    expect(paginateExplorerEntries(items, 99, 10).page).toBe(3);
    expect(paginateExplorerEntries(items, 0, 10).page).toBe(1);

    const all = paginateExplorerEntries(items, 2, 0);
    expect(all).toMatchObject({
      page: 1,
      pageSize: 0,
      totalPages: 1,
      totalItems: 25,
      startIndex: 1,
      endIndex: 25,
    });
    expect(all.items).toHaveLength(25);
  });

  it('summarizes combined size and marks partial when any selected entry has unknown or incomplete size', () => {
    const complete = summarizeExplorerSelection([
      { id: 'f1', name: 'a.mp4', kind: 'file', size: 10 * MIB },
      { id: 'd1', name: 'Folder', kind: 'folder', size: 20 * MIB },
    ]);
    expect(complete).toEqual({
      count: 2,
      bytes: 30 * MIB,
      partial: false,
      unknownCount: 0,
      hasKnownBytes: true,
      sizeLabel: '30 MiB',
    });

    const partialMixed = summarizeExplorerSelection([
      { id: 'f1', name: 'a.mp4', kind: 'file', size: 120 * MIB },
      { id: 'd-unknown', name: 'UnknownDir', kind: 'folder', size: 0 },
    ]);
    expect(partialMixed).toEqual({
      count: 2,
      bytes: 120 * MIB,
      partial: true,
      unknownCount: 1,
      hasKnownBytes: true,
      sizeLabel: '120 MiB+ (parsial)',
    });

    const partialIncompleteFolder = summarizeExplorerSelection([
      { id: 'd-inc', name: 'PartialDir', kind: 'folder', size: 50 * MIB, sizeIncomplete: true },
    ]);
    expect(partialIncompleteFolder.partial).toBe(true);
    expect(partialIncompleteFolder.sizeLabel).toBe('50 MiB+ (parsial)');

    const partialOnlyUnknown = summarizeExplorerSelection([
      { id: 'd-unknown', name: 'UnknownDir', kind: 'folder', size: null },
    ]);
    expect(partialOnlyUnknown).toEqual({
      count: 1,
      bytes: 0,
      partial: true,
      unknownCount: 1,
      hasKnownBytes: false,
      sizeLabel: 'ukuran parsial',
    });

    expect(formatExplorerBytes(1024)).toBe('1.0 KiB');
  });

  it('applies range selection and batch toggle while preserving unrelated selections', () => {
    const ordered = ['a', 'b', 'c', 'd', 'e'];
    expect(applyExplorerRangeSelection(['e'], ordered, 'b', 'd', true)).toEqual(['e', 'b', 'c', 'd']);
    expect(applyExplorerRangeSelection(['a', 'b', 'c', 'd', 'e'], ordered, 'd', 'b', false)).toEqual([
      'a',
      'e',
    ]);
    expect(toggleExplorerIds(['x', 'a'], ['a', 'b'], true)).toEqual(['x', 'a', 'b']);
    expect(toggleExplorerIds(['x', 'a', 'b'], ['a', 'b'], false)).toEqual(['x']);
  });
});

describe('createExplorerSelection reactive controller', () => {
  function makeEntries(count: number): ExplorerEntry[] {
    return Array.from({ length: count }, (_, idx) => ({
      id: `id-${idx + 1}`,
      name: `Item ${idx + 1}.mp4`,
      kind: 'file',
      size: (idx + 1) * MIB,
      modifiedAt: `2026-12-${String((idx % 28) + 1).padStart(2, '0')}T00:00:00Z`,
    }));
  }

  it('preserves selected items across page, search, filter, and sort changes', () => {
    const entries = makeEntries(25);
    const controller = createExplorerSelection(() => entries, {
      initialPageSize: 10,
      initialSortMode: 'name_asc',
    });

    // Select items on page 1
    controller.toggleSelectCurrentPage();
    expect(controller.selectedCount).toBe(10);
    expect(controller.allPageSelected).toBe(true);
    expect(controller.allVisibleSelected).toBe(false);

    // Move to page 2 -> selection preserved
    controller.setPage(2);
    expect(controller.page).toBe(2);
    expect(controller.selectedCount).toBe(10);
    expect(controller.allPageSelected).toBe(false);

    // Filter with search -> resets page to 1, preserves selection
    controller.setQuery('Item 25');
    expect(controller.page).toBe(1);
    expect(controller.visibleEntries.map((e) => e.id)).toEqual(['id-25']);
    expect(controller.selectedCount).toBe(10);

    // Select all matching in current filtered view adds id-25 without dropping existing 10
    controller.toggleSelectAllMatching();
    expect(controller.selectedCount).toBe(11);
    expect(controller.isSelected('id-25')).toBe(true);

    // Change sort & size filter -> preserves all 11 selections
    controller.setQuery('');
    controller.setSortMode('size_desc');
    expect(controller.selectedCount).toBe(11);
    controller.setSizeFilter('small');
    expect(controller.selectedCount).toBe(11);

    // Clear selection
    controller.clearSelection();
    expect(controller.selectedCount).toBe(0);
    expect(controller.selectedIds).toEqual([]);
  });

  it('supports Shift-click range selection and pointer-drag block selection', () => {
    const entries = makeEntries(6);
    const controller = createExplorerSelection(() => entries, { initialPageSize: 10 });

    // Shift-click from id-2 to id-4
    controller.handleCheckboxClick('id-2', { shiftKey: false } as MouseEvent);
    controller.handleCheckboxClick('id-4', { shiftKey: true } as MouseEvent);
    expect(controller.selectedIds).toEqual(['id-2', 'id-3', 'id-4']);

    // Pointer-drag from id-5 to id-6 adds both while keeping id-2..id-4
    const preventDefault = () => {};
    controller.handleRowPointerDown('id-5', {
      pointerType: 'mouse',
      isPrimary: true,
      button: 0,
      shiftKey: false,
      target: null,
      preventDefault,
    } as unknown as PointerEvent);
    expect(controller.dragging).toBe(true);
    controller.handleRowPointerEnter('id-6');
    controller.stopDragSelect();
    expect(controller.dragging).toBe(false);
    expect(controller.selectedIds).toEqual(['id-2', 'id-3', 'id-4', 'id-5', 'id-6']);
  });

  it('skips non-selectable entries during select-page, select-all, and interactions', () => {
    const entries: ExplorerEntry[] = [
      { id: 's1', name: 'a.json', kind: 'file', size: 100, selectable: true },
      { id: 'u1', name: 'b.json', kind: 'file', size: 200, selectable: false },
      { id: 's2', name: 'c.json', kind: 'file', size: 300, selectable: true },
    ];
    const controller = createExplorerSelection(() => entries, { initialPageSize: 10 });

    controller.toggleSelectCurrentPage();
    expect(controller.selectedIds).toEqual(['s1', 's2']);
    expect(controller.allPageSelected).toBe(true);
    expect(controller.allVisibleSelected).toBe(true);

    // Clicking non-selectable does nothing
    controller.handleCheckboxClick('u1', { shiftKey: false } as MouseEvent);
    expect(controller.selectedIds).toEqual(['s1', 's2']);
  });
});

describe('retainOffscreen', () => {
  it('keeps selected entries after they leave the loaded list', () => {
    let entries = [
      { id: 'a', name: 'a', kind: 'file' as const, size: 10 },
      { id: 'b', name: 'b', kind: 'file' as const, size: 20 },
    ];
    const sel = createExplorerSelection(() => entries, { retainOffscreen: true });
    sel.setSelectedIds(['a', 'b']);
    expect(sel.selectedCount).toBe(2);
    entries = [entries[1]];
    expect(sel.selectedCount).toBe(2);
    expect(sel.selectionSummary.bytes).toBe(30);
    sel.clearSelection();
    expect(sel.selectedCount).toBe(0);
  });
});
