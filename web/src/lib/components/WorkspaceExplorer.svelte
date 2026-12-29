<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { api } from '$lib/api';
  import ExplorerPagination from '$lib/components/ExplorerPagination.svelte';
  import ExplorerSelectionBar from '$lib/components/ExplorerSelectionBar.svelte';
  import ExplorerSelectionToolbar from '$lib/components/ExplorerSelectionToolbar.svelte';
  import {
    formatExplorerBytes,
    summarizeExplorerSelection,
    type ExplorerEntry,
    type ExplorerSizeFilter,
    type ExplorerSortMode,
  } from '$lib/explorer-selection';
  import { createExplorerSelection } from '$lib/explorer-selection.svelte';
  import { ChevronLeft, ChevronRight, Folder, FolderCheck, RefreshCw, ServerOff } from '@lucide/svelte';

  type TreeItem = {
    name: string;
    path: string;
    kind: 'directory' | 'file';
    files?: number;
    directories?: number;
    has_children?: boolean;
    size?: number | null;
    size_bytes?: number | null;
    total_size?: number | null;
    recursive_size?: number | null;
    size_known?: boolean;
    size_incomplete?: boolean;
    modified_at?: string | number | null;
    modified_time?: string | number | null;
    mtime?: string | number | null;
  };
  type TreeResponse = { path: string; items: TreeItem[] };

  const PAGE_SIZE = 10;

  let {
    selected = $bindable([]),
    current = $bindable('/workspace'),
    loading = $bindable(false),
    initialPath = '',
    single = false,
    worker = '',
    compact = false,
  }: {
    selected?: string[];
    current?: string;
    loading?: boolean;
    initialPath?: string;
    single?: boolean;
    worker?: string;
    compact?: boolean;
  } = $props();

  let items = $state<TreeItem[]>([]);
  let error = $state('');
  let metadataByPath = $state<Record<string, ExplorerEntry<TreeItem>>>({});

  function isValidWorkspacePath(path: string): boolean {
    const clean = String(path || '').trim().replace(/\/+$/, '');
    if (clean === '/workspace') return true;
    if (!clean.startsWith('/workspace/') || clean.includes('\\')) return false;
    const segs = clean.slice('/workspace/'.length).split('/');
    if (!segs.every((s) => s && s !== '.' && s !== '..')) return false;
    const normalized = `/workspace/${segs.join('/')}`;
    return normalized !== '/workspace/tme3bot' && !normalized.startsWith('/workspace/tme3bot/');
  }

  function normalizeInitialPath(path: string): string {
    const clean = String(path || '').trim().replace(/\/+$/, '');
    if (isValidWorkspacePath(clean)) {
      if (clean === '/workspace') return '/workspace';
      const segs = clean.slice('/workspace/'.length).split('/');
      return `/workspace/${segs.join('/')}`;
    }
    return '/workspace';
  }

  function getFolderSize(item: TreeItem): number | null {
    const raw = item.size_bytes ?? item.total_size ?? item.recursive_size ?? item.size;
    if (typeof raw === 'number' && Number.isFinite(raw) && raw >= 0) return raw;
    return null;
  }

  function getFolderModifiedAt(item: TreeItem): string | number | null {
    return item.modified_at ?? item.modified_time ?? item.mtime ?? null;
  }

  function treeItemToExplorerEntry(item: TreeItem): ExplorerEntry<TreeItem> {
    const size = getFolderSize(item);
    const sizeIncomplete = item.size_incomplete === true;
    const sizeKnown = sizeIncomplete
      ? false
      : typeof item.size_known === 'boolean'
        ? item.size_known
        : size !== null;
    return {
      id: item.path,
      name: item.name,
      kind: 'folder',
      size,
      sizeKnown,
      sizeIncomplete,
      modifiedAt: getFolderModifiedAt(item),
      selectable: isValidWorkspacePath(item.path),
      searchText: item.path,
      raw: item,
    };
  }

  function sameIds(a: ReadonlyArray<string>, b: ReadonlyArray<string>): boolean {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (a[i] !== b[i]) return false;
    }
    return true;
  }

  const folders = $derived(items.filter((item) => item.kind === 'directory'));
  const folderEntries = $derived(folders.map(treeItemToExplorerEntry));
  const hasSizeMetadata = $derived(
    folderEntries.some((entry) => typeof entry.size === 'number' && Number.isFinite(entry.size))
  );
  const hasModifiedMetadata = $derived(
    folderEntries.some(
      (entry) =>
        entry.modifiedAt !== null && entry.modifiedAt !== undefined && entry.modifiedAt !== ''
    )
  );
  const crumbs = $derived(current.split('/').filter(Boolean));

  const selection = createExplorerSelection<TreeItem>(() => folderEntries, {
    initialPageSize: PAGE_SIZE,
    initialSortMode: 'name_asc',
    canInteract: () => !single && !loading,
  });

  const displayedFolders = $derived(
    single ? folders : selection.pageEntries.map((entry) => entry.raw!)
  );

  const selectedSummary = $derived(
    summarizeExplorerSelection(
      selected.map(
        (path) =>
          metadataByPath[path] ?? {
            id: path,
            name: path,
            kind: 'folder' as const,
            size: null,
            sizeKnown: false,
          }
      )
    )
  );

  function syncSelectedFromController() {
    const next = selection.selectedIds.filter((path) => isValidWorkspacePath(path));
    if (!sameIds(selected, next)) {
      selected = next;
    }
  }

  $effect(() => {
    const external = selected;
    untrack(() => {
      if (!sameIds(selection.selectedIds, external)) {
        selection.setSelectedIds(external);
      }
    });
  });

  $effect(() => {
    if (!hasSizeMetadata) {
      untrack(() => {
        if (selection.sizeFilter !== 'all') selection.setSizeFilter('all');
        if (selection.sortMode === 'size_desc' || selection.sortMode === 'size_asc') {
          selection.setSortMode('name_asc');
        }
      });
    }
    if (!hasModifiedMetadata) {
      untrack(() => {
        if (selection.sortMode === 'modified_desc' || selection.sortMode === 'modified_asc') {
          selection.setSortMode('name_asc');
        }
      });
    }
  });

  async function load(path = current, fallbackToRoot = false) {
    if (!isValidWorkspacePath(path)) return;
    const previousPath = current;
    loading = true;
    try {
      const workerQuery = worker ? `&worker=${encodeURIComponent(worker)}` : '';
      const result = await api<TreeResponse>(
        `/utility/tree?path=${encodeURIComponent(path)}${workerQuery}`
      );
      current = result.path;
      items = Array.isArray(result.items) ? result.items : [];
      const nextMeta: Record<string, ExplorerEntry<TreeItem>> = { ...metadataByPath };
      for (const item of items) {
        if (item.kind === 'directory' && isValidWorkspacePath(item.path)) {
          nextMeta[item.path] = treeItemToExplorerEntry(item);
        }
      }
      metadataByPath = nextMeta;
      if (result.path !== previousPath) {
        selection.setQuery('');
        selection.resetPage();
      }
      error = '';
    } catch (cause) {
      if (fallbackToRoot && path !== '/workspace') {
        current = '/workspace';
        await load('/workspace', false);
        return;
      }
      error = cause instanceof Error ? cause.message : 'Worker tidak dapat membaca workspace.';
    } finally {
      loading = false;
    }
  }

  function choose(path: string) {
    if (!isValidWorkspacePath(path)) return;
    if (single) selected = selected.includes(path) ? [] : [path];
    else
      selected = selected.includes(path)
        ? selected.filter((item) => item !== path)
        : [...selected, path];
  }

  function handleCheckboxClick(path: string, event: MouseEvent) {
    if (!isValidWorkspacePath(path)) return;
    selection.handleCheckboxClick(path, event);
    syncSelectedFromController();
  }

  function handleRowPointerDown(path: string, event: PointerEvent) {
    if (single || !isValidWorkspacePath(path)) return;
    selection.handleRowPointerDown(path, event);
    syncSelectedFromController();
  }

  function handleRowPointerEnter(path: string) {
    if (single || !isValidWorkspacePath(path)) return;
    selection.handleRowPointerEnter(path);
    syncSelectedFromController();
  }

  function handleToggleCurrentPage() {
    selection.toggleSelectCurrentPage();
    syncSelectedFromController();
  }

  function handleToggleAllMatching() {
    selection.toggleSelectAllMatching();
    syncSelectedFromController();
  }

  function clearAllSelection() {
    selection.clearSelection();
    selected = [];
  }

  function formatItemSizeLabel(item: TreeItem): string {
    const size = getFolderSize(item);
    if (size === null) return '';
    return item.size_incomplete ? `${formatExplorerBytes(size)}+ (parsial)` : formatExplorerBytes(size);
  }

  function goUp() {
    if (current === '/workspace') return;
    load(current.slice(0, current.lastIndexOf('/')) || '/workspace');
  }

  function openCrumb(index: number) {
    load('/' + crumbs.slice(0, index + 1).join('/'));
  }

  let lastWorker: string | null = null;
  let lastInitialPath = '';
  $effect(() => {
    const w = worker;
    const init = initialPath;
    if (!w) return;
    if (w !== lastWorker || init !== lastInitialPath) {
      const changingWorker = lastWorker !== null && w !== lastWorker;
      lastWorker = w;
      lastInitialPath = init;
      const target = normalizeInitialPath(init);
      untrack(() => {
        current = target;
        if (changingWorker) {
          selected = [];
          metadataByPath = {};
          selection.resetForFolderChange({ clearQuery: true });
          selection.setSizeFilter('all');
          selection.setSortMode('name_asc');
        }
        void load(target, target !== '/workspace');
      });
    }
  });

  onMount(() => {
    if (!worker) {
      const target = normalizeInitialPath(initialPath);
      current = target;
      void load(target, target !== '/workspace');
    }
  });
</script>

<svelte:window
  onpointerup={selection.stopDragSelect}
  onpointercancel={selection.stopDragSelect}
  onblur={selection.stopDragSelect}
/>

<div class={`flex flex-col rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] ${compact ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'overflow-hidden'}`}>
  <div class={`flex shrink-0 flex-wrap items-center justify-between gap-1.5 border-b border-[var(--line)] ${compact ? 'px-2.5 py-1.5' : 'px-3 py-2'}`}>
    <div class="flex min-w-0 items-center gap-0.5 text-xs">
      {#each crumbs as crumb, index}
        {#if index}<ChevronRight class="muted shrink-0" size={13} />{/if}
        <button
          type="button"
          class="max-w-36 truncate rounded-md px-1.5 py-0.5 font-semibold hover:bg-[var(--brand-soft)]"
          onclick={() => openCrumb(index)}
        >
          {crumb}
        </button>
      {/each}
    </div>
    <div class="flex items-center gap-1">
      {#if compact && !error}
        <button type="button" class="button secondary !min-h-0 shrink-0 !px-2 !py-0.5 text-[11px]" onclick={() => choose(current)}>
          <FolderCheck size={13} />{selected.includes(current) ? 'Batalkan' : 'Pilih'}
        </button>
      {/if}
      <button
        type="button"
        class="button ghost !min-h-0 size-7 !p-0"
        onclick={goUp}
        disabled={current === '/workspace'}
        aria-label="Folder induk"
      >
        <ChevronLeft size={15} />
      </button>
      <button
        type="button"
        class="button ghost !min-h-0 size-7 !p-0"
        onclick={() => load()}
        aria-label="Refresh folder"
      >
        <RefreshCw class={loading ? 'animate-spin' : ''} size={15} />
      </button>
    </div>
  </div>

  {#if error}
    <div
      class="m-2.5 rounded-xl border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950 dark:text-rose-200"
    >
      <div class="flex gap-2">
        <ServerOff class="shrink-0" size={16} />
        <div>
          <b>Folder worker tidak tersedia.</b>
          <p class="mt-0.5">{error}</p>
        </div>
      </div>
      <button type="button" class="button secondary !min-h-0 mt-2 !px-2.5 !py-1 text-xs" onclick={() => load()}>
        <RefreshCw size={13} />Coba lagi
      </button>
    </div>
  {:else}
    {#if !compact}
      <div
        class="flex shrink-0 items-center justify-between gap-2 border-b border-[var(--line)] bg-[var(--brand-soft)]/40 px-3 py-2"
      >
        <div class="flex min-w-0 items-center gap-2">
          <span class="muted shrink-0 text-[10px] font-bold uppercase">Folder saat ini</span>
          <span class="truncate font-mono text-xs font-semibold">{current}</span>
        </div>
        <button type="button" class="button secondary !min-h-0 shrink-0 !px-2.5 !py-1 text-xs" onclick={() => choose(current)}>
          <FolderCheck size={14} />{selected.includes(current) ? 'Batalkan' : 'Pilih'}
        </button>
      </div>
    {/if}

    {#if !single}
      <div class={`shrink-0 space-y-1.5 border-b border-[var(--line)] bg-[var(--panel)]/40 ${compact ? 'px-2.5 py-1.5' : 'px-3 py-2'}`}>
        <div class="flex flex-wrap items-center gap-1.5">
          <input
            class="field !min-h-0 !w-auto min-w-[140px] flex-1 !py-1 text-xs"
            aria-label="Cari folder di workspace"
            placeholder="Cari folder di workspace..."
            value={selection.query}
            oninput={(event) => selection.setQuery(event.currentTarget.value)}
          />
          {#if hasSizeMetadata}
            <select
              class="field !min-h-0 !w-28 !py-1 text-xs"
              aria-label="Filter ukuran folder"
              value={selection.sizeFilter}
              onchange={(event) =>
                selection.setSizeFilter(event.currentTarget.value as ExplorerSizeFilter)}
            >
              <option value="all">Semua ukuran</option>
              <option value="small">&lt; 100 MiB</option>
              <option value="medium">100 MiB – 1 GiB</option>
              <option value="large">&gt; 1 GiB</option>
            </select>
          {/if}
          <select
            class="field !min-h-0 !w-32 !py-1 text-xs"
            aria-label="Urutkan folder workspace"
            value={selection.sortMode}
            onchange={(event) =>
              selection.setSortMode(event.currentTarget.value as ExplorerSortMode)}
          >
            <option value="name_asc">Nama A–Z</option>
            <option value="name_desc">Nama Z–A</option>
            {#if hasSizeMetadata}
              <option value="size_desc">Ukuran terbesar</option>
              <option value="size_asc">Ukuran terkecil</option>
            {/if}
            {#if hasModifiedMetadata}
              <option value="modified_desc">Terbaru</option>
              <option value="modified_asc">Terlama</option>
            {/if}
          </select>
        </div>

        {#if selection.visibleEntries.length > 0}
          <div class="flex flex-wrap items-center justify-between gap-1.5">
            <ExplorerSelectionToolbar
              pageSelectableCount={selection.pageSelectableEntries.length}
              allMatchingCount={selection.selectableEntries.length}
              allPageSelected={selection.allPageSelected}
              allMatchingSelected={selection.allVisibleSelected}
              disabled={loading}
              showHint={!compact}
              ontogglepage={handleToggleCurrentPage}
              ontoggleall={handleToggleAllMatching}
            />
            <ExplorerPagination
              pagination={selection.pagination}
              pageSizeOptions={[10, 25, 50, 0]}
              showNavWhenSinglePage={false}
              testId="workspace-pagination"
              onpagechange={selection.setPage}
              onpagesizechange={selection.setPageSize}
            />
          </div>
        {/if}
      </div>
    {/if}

    {#if displayedFolders.length > 0}
      <ul
        class={`divide-y divide-[var(--line)] overflow-auto ${compact ? 'min-h-[160px] max-h-[45vh] flex-1 md:min-h-0 lg:max-h-none' : 'max-h-64'} ${!single && selection.dragging ? 'select-none' : ''}`}
      >
        {#each displayedFolders as item (item.path)}
          {@const isSelected = selected.includes(item.path)}
          {@const sizeLabel = formatItemSizeLabel(item)}
          <li
            class={`grid grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-2 transition-colors ${compact ? 'px-2.5 py-1' : 'px-3 py-2'} ${!single && isSelected
              ? 'bg-violet-50/75 dark:bg-violet-950/35'
              : ''}`}
            data-testid="workspace-folder-row"
            data-selected={isSelected ? 'true' : 'false'}
            onpointerdown={(event) => handleRowPointerDown(item.path, event)}
            onpointerenter={() => handleRowPointerEnter(item.path)}
          >
            {#if single}
              <input
                type="radio"
                name="workspace-folder"
                checked={isSelected}
                onchange={() => choose(item.path)}
                aria-label={`Pilih ${item.name}`}
              />
            {:else}
              <input
                type="checkbox"
                class="cursor-pointer"
                checked={isSelected}
                onclick={(event) => handleCheckboxClick(item.path, event)}
                aria-label={`Pilih ${item.name}`}
              />
            {/if}
            <button type="button" class={`flex min-w-0 items-center justify-between gap-x-2 text-left ${compact ? 'flex-nowrap' : 'flex-wrap'}`} onclick={() => load(item.path)}>
              <span class="flex min-w-0 items-center gap-1.5 text-xs font-semibold">
                <Folder class="shrink-0 text-violet-500" size={14} />
                <span class="truncate">{item.name}</span>
              </span>
              <span class="muted shrink-0 text-[11px]">
                {item.directories ?? 0} folder · {item.files ?? 0} file{#if sizeLabel}{' · '}{sizeLabel}{/if}
              </span>
            </button>
            <button
              type="button"
              class={`button ghost !min-h-0 !p-0 ${compact ? 'size-6' : 'size-7'}`}
              onclick={() => load(item.path)}
              aria-label={`Buka ${item.name}`}
            >
              <ChevronRight size={14} />
            </button>
          </li>
        {/each}
      </ul>
    {:else}
      <div class={compact ? 'py-5 text-center text-xs' : 'py-8 text-center text-sm'}>
        <Folder class="mx-auto mb-1.5 text-violet-400" size={24} />
        <p class="font-semibold">
          {!single && (selection.query.trim() || selection.sizeFilter !== 'all')
            ? 'Tidak ada folder yang cocok dengan pencarian/filter.'
            : 'Tidak ada subfolder.'}
        </p>
      </div>
    {/if}
  {/if}
</div>

{#if !single}
  <div class={compact ? 'mt-1.5 shrink-0' : 'mt-2 shrink-0'}>
    <ExplorerSelectionBar
      summary={selectedSummary}
      itemLabel="folder"
      variant="violet"
      sticky={!compact}
      testId="workspace-selection-bar"
      onclear={clearAllSelection}
    />
  </div>
{/if}

{#if selected.length}
  <div class={`flex shrink-0 gap-1.5 ${compact ? 'mt-1 flex-nowrap overflow-x-auto pb-0.5' : 'mt-2 max-h-20 flex-wrap overflow-y-auto'}`}>
    {#each selected as path}
      <button
        type="button"
        class="shrink-0 rounded-full border border-violet-200 bg-violet-50 px-2.5 py-0.5 text-[11px] font-bold text-violet-700 dark:border-violet-900 dark:bg-violet-950 dark:text-violet-200"
        onclick={() => choose(path)}
      >
        {path} ×
      </button>
    {/each}
  </div>
{/if}
