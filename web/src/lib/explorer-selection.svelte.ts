import {
  applyExplorerRangeSelection,
  filterAndSortExplorerEntries,
  paginateExplorerEntries,
  summarizeExplorerSelection,
  toggleExplorerIds,
  type ExplorerEntry,
  type ExplorerPagination,
  type ExplorerSelectionSummary,
  type ExplorerSizeFilter,
  type ExplorerSortMode,
} from './explorer-selection';

export type ExplorerSelectionControllerOptions<T = unknown> = {
  initialPageSize?: number;
  initialSortMode?: ExplorerSortMode;
  initialSizeFilter?: ExplorerSizeFilter;
  foldersFirst?: boolean;
  predicate?: (entry: ExplorerEntry<T>) => boolean;
  formatBytes?: (bytes: number) => string;
  partialSuffix?: string;
  unknownOnlyLabel?: string;
  canInteract?: () => boolean;
  /** Keep selected entries that are no longer in the loaded list (server-side search/batches). */
  retainOffscreen?: boolean;
};

export type ExplorerSelectionController<T = unknown> = {
  readonly allEntries: ReadonlyArray<ExplorerEntry<T>>;
  readonly visibleEntries: ExplorerEntry<T>[];
  readonly selectableEntries: ExplorerEntry<T>[];
  readonly selectableIds: string[];
  readonly pagination: ExplorerPagination<ExplorerEntry<T>>;
  readonly pageEntries: ExplorerEntry<T>[];
  readonly pageSelectableEntries: ExplorerEntry<T>[];
  readonly selectedIds: string[];
  readonly selectedIdSet: Set<string>;
  readonly selectedEntries: ExplorerEntry<T>[];
  readonly selectedCount: number;
  readonly selectionSummary: ExplorerSelectionSummary;
  readonly allPageSelected: boolean;
  readonly allVisibleSelected: boolean;
  readonly dragging: boolean;
  readonly lastAnchorId: string | null;
  query: string;
  sizeFilter: ExplorerSizeFilter;
  sortMode: ExplorerSortMode;
  page: number;
  pageSize: number;
  isSelected: (id: string) => boolean;
  isSelectable: (entry: ExplorerEntry<T>) => boolean;
  setQuery: (value: string) => void;
  setSizeFilter: (value: ExplorerSizeFilter) => void;
  setSortMode: (value: ExplorerSortMode) => void;
  setPage: (nextPage: number) => void;
  setPageSize: (nextPageSize: number) => void;
  resetPage: () => void;
  clearSelection: () => void;
  setSelectedIds: (ids: string[]) => void;
  pruneSelection: () => void;
  resetForFolderChange: (options?: { clearQuery?: boolean }) => void;
  toggleSelectCurrentPage: () => void;
  toggleSelectAllMatching: () => void;
  handleCheckboxClick: (id: string, event: MouseEvent) => void;
  handleRowPointerDown: (id: string, event: PointerEvent) => void;
  handleRowPointerEnter: (id: string) => void;
  stopDragSelect: () => void;
};

export function createExplorerSelection<T = unknown>(
  getEntries: () => ReadonlyArray<ExplorerEntry<T>>,
  options: ExplorerSelectionControllerOptions<T> = {}
): ExplorerSelectionController<T> {
  let query = $state('');
  let sizeFilter = $state<ExplorerSizeFilter>(options.initialSizeFilter ?? 'all');
  let sortMode = $state<ExplorerSortMode>(options.initialSortMode ?? 'name_asc');
  let page = $state(1);
  let pageSize = $state(options.initialPageSize ?? 10);
  let selectedIds = $state<string[]>([]);
  let lastAnchorId = $state<string | null>(null);
  let dragging = $state(false);

  let dragAnchorId: string | null = null;
  let dragSelectState = true;
  let dragBaseSelectedIds: string[] = [];

  const allEntries = $derived(getEntries());
  const visibleEntries = $derived(
    filterAndSortExplorerEntries(allEntries, {
      query,
      sizeFilter,
      sortMode,
      foldersFirst: options.foldersFirst ?? true,
      predicate: options.predicate,
    })
  );
  const selectableEntries = $derived(
    visibleEntries.filter((entry) => entry.selectable !== false)
  );
  const selectableIds = $derived(selectableEntries.map((entry) => entry.id));
  const selectableIdSet = $derived(new Set(selectableIds));
  const pagination = $derived(paginateExplorerEntries(visibleEntries, page, pageSize));
  const pageEntries = $derived(pagination.items);
  const pageSelectableEntries = $derived(
    pageEntries.filter((entry) => entry.selectable !== false)
  );
  const selectedIdSet = $derived(new Set(selectedIds));
  const retainedEntries = new Map<string, ExplorerEntry<T>>();
  const selectedEntries = $derived.by(() => {
    if (!options.retainOffscreen) {
      return allEntries.filter((entry) => selectedIdSet.has(entry.id));
    }
    const byId = new Map(allEntries.map((entry) => [entry.id, entry] as const));
    const result: ExplorerEntry<T>[] = [];
    for (const id of selectedIds) {
      const live = byId.get(id);
      if (live) retainedEntries.set(id, live);
      const entry = live ?? retainedEntries.get(id);
      if (entry) result.push(entry);
    }
    return result;
  });
  const selectedCount = $derived(selectedEntries.length);
  const selectionSummary = $derived(
    summarizeExplorerSelection(selectedEntries, {
      formatBytes: options.formatBytes,
      partialSuffix: options.partialSuffix,
      unknownOnlyLabel: options.unknownOnlyLabel,
    })
  );
  const allPageSelected = $derived(
    pageSelectableEntries.length > 0 &&
      pageSelectableEntries.every((entry) => selectedIdSet.has(entry.id))
  );
  const allVisibleSelected = $derived(
    selectableEntries.length > 0 &&
      selectableEntries.every((entry) => selectedIdSet.has(entry.id))
  );

  function canInteract(): boolean {
    return options.canInteract ? options.canInteract() : true;
  }

  function resetPage() {
    page = 1;
  }

  function setQuery(value: string) {
    query = value;
    page = 1;
  }

  function setSizeFilter(value: ExplorerSizeFilter) {
    sizeFilter = value;
    page = 1;
  }

  function setSortMode(value: ExplorerSortMode) {
    sortMode = value;
    page = 1;
  }

  function setPage(nextPage: number) {
    const max = Math.max(1, pagination.totalPages);
    const parsed = Number.isFinite(nextPage) ? Math.trunc(nextPage) : 1;
    page = Math.min(max, Math.max(1, parsed));
  }

  function setPageSize(nextPageSize: number) {
    pageSize = nextPageSize;
    page = 1;
  }

  function clearSelection() {
    retainedEntries.clear();
    selectedIds = [];
    lastAnchorId = null;
  }

  function setSelectedIds(ids: string[]) {
    selectedIds = [...new Set(ids)];
    lastAnchorId = null;
  }

  function pruneSelection() {
    if (options.retainOffscreen) return;
    const validIds = new Set(allEntries.map((entry) => entry.id));
    selectedIds = selectedIds.filter((id) => validIds.has(id));
    if (lastAnchorId && !validIds.has(lastAnchorId)) {
      lastAnchorId = null;
    }
  }

  function resetForFolderChange(resetOpts?: { clearQuery?: boolean }) {
    clearSelection();
    resetPage();
    if (resetOpts?.clearQuery) {
      query = '';
    }
  }

  function toggleSelectCurrentPage() {
    if (!canInteract()) return;
    const pageIds = pageSelectableEntries.map((entry) => entry.id);
    if (!pageIds.length) return;
    selectedIds = toggleExplorerIds(selectedIds, pageIds, !allPageSelected);
    lastAnchorId = null;
  }

  function toggleSelectAllMatching() {
    if (!canInteract()) return;
    if (!selectableIds.length) return;
    selectedIds = toggleExplorerIds(selectedIds, selectableIds, !allVisibleSelected);
    lastAnchorId = null;
  }

  function handleCheckboxClick(id: string, event: MouseEvent) {
    if (!canInteract() || !selectableIdSet.has(id)) return;
    const nextSelected = !selectedIdSet.has(id);
    if (event.shiftKey && lastAnchorId) {
      selectedIds = applyExplorerRangeSelection(
        selectedIds,
        selectableIds,
        lastAnchorId,
        id,
        nextSelected
      );
    } else {
      selectedIds = nextSelected
        ? [...selectedIds, id]
        : selectedIds.filter((item) => item !== id);
    }
    lastAnchorId = id;
  }

  function handleRowPointerDown(id: string, event: PointerEvent) {
    if (!canInteract() || !selectableIdSet.has(id)) return;
    if (event.pointerType === 'touch' || event.isPrimary === false) return;
    if (typeof event.button === 'number' && event.button !== 0) return;
    if (
      event.target instanceof Element &&
      event.target.closest('button, input, a, select, textarea')
    ) {
      return;
    }

    const nextSelected = !selectedIdSet.has(id);
    if (event.shiftKey && lastAnchorId) {
      event.preventDefault();
      selectedIds = applyExplorerRangeSelection(
        selectedIds,
        selectableIds,
        lastAnchorId,
        id,
        nextSelected
      );
      lastAnchorId = id;
      return;
    }

    event.preventDefault();
    dragging = true;
    dragAnchorId = id;
    dragBaseSelectedIds = [...selectedIds];
    dragSelectState = nextSelected;
    selectedIds = applyExplorerRangeSelection(
      dragBaseSelectedIds,
      selectableIds,
      id,
      id,
      dragSelectState
    );
    lastAnchorId = id;
  }

  function handleRowPointerEnter(id: string) {
    if (!dragging || !dragAnchorId || !selectableIdSet.has(id)) return;
    selectedIds = applyExplorerRangeSelection(
      dragBaseSelectedIds,
      selectableIds,
      dragAnchorId,
      id,
      dragSelectState
    );
    lastAnchorId = id;
  }

  function stopDragSelect() {
    if (!dragging) return;
    dragging = false;
    dragAnchorId = null;
    dragBaseSelectedIds = [];
  }

  return {
    get allEntries() {
      return allEntries;
    },
    get visibleEntries() {
      return visibleEntries;
    },
    get selectableEntries() {
      return selectableEntries;
    },
    get selectableIds() {
      return selectableIds;
    },
    get pagination() {
      return pagination;
    },
    get pageEntries() {
      return pageEntries;
    },
    get pageSelectableEntries() {
      return pageSelectableEntries;
    },
    get selectedIds() {
      return selectedIds;
    },
    get selectedIdSet() {
      return selectedIdSet;
    },
    get selectedEntries() {
      return selectedEntries;
    },
    get selectedCount() {
      return selectedCount;
    },
    get selectionSummary() {
      return selectionSummary;
    },
    get allPageSelected() {
      return allPageSelected;
    },
    get allVisibleSelected() {
      return allVisibleSelected;
    },
    get dragging() {
      return dragging;
    },
    get lastAnchorId() {
      return lastAnchorId;
    },
    get query() {
      return query;
    },
    set query(value: string) {
      setQuery(value);
    },
    get sizeFilter() {
      return sizeFilter;
    },
    set sizeFilter(value: ExplorerSizeFilter) {
      setSizeFilter(value);
    },
    get sortMode() {
      return sortMode;
    },
    set sortMode(value: ExplorerSortMode) {
      setSortMode(value);
    },
    get page() {
      return page;
    },
    set page(value: number) {
      setPage(value);
    },
    get pageSize() {
      return pageSize;
    },
    set pageSize(value: number) {
      setPageSize(value);
    },
    isSelected: (id: string) => selectedIdSet.has(id),
    isSelectable: (entry: ExplorerEntry<T>) => entry.selectable !== false,
    setQuery,
    setSizeFilter,
    setSortMode,
    setPage,
    setPageSize,
    resetPage,
    clearSelection,
    setSelectedIds,
    pruneSelection,
    resetForFolderChange,
    toggleSelectCurrentPage,
    toggleSelectAllMatching,
    handleCheckboxClick,
    handleRowPointerDown,
    handleRowPointerEnter,
    stopDragSelect,
  };
}
