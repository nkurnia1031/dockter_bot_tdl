<script lang="ts">
  import { untrack } from 'svelte';
  import {
    AlertTriangle,
    Download,
    FileText,
    Folder,
    Lock,
    RefreshCw,
    X,
  } from '@lucide/svelte';
  import { api, post } from '$lib/api';
  import ExplorerPagination from '$lib/components/ExplorerPagination.svelte';
  import ExplorerSelectionBar from '$lib/components/ExplorerSelectionBar.svelte';
  import ExplorerSelectionToolbar from '$lib/components/ExplorerSelectionToolbar.svelte';
  import WorkspaceExplorer from '$lib/components/WorkspaceExplorer.svelte';
  import {
    formatExplorerBytes,
    type ExplorerEntry,
    type ExplorerSizeFilter,
    type ExplorerSortMode,
  } from '$lib/explorer-selection';
  import { createExplorerSelection } from '$lib/explorer-selection.svelte';
  import { resolvePikpakWorkspaceTarget } from '$lib/pikpak-explorer-utils';

  const PAGE_SIZE = 10;

  type WorkerOption = {
    name: string;
    enabled?: boolean;
  };

  type ShareEntry = {
    id: string;
    kind: 'drive#folder' | 'drive#file';
    name: string;
    path?: string;
    size?: number | null;
    modified_time?: string;
  };

  type Crumb = {
    id: string;
    name: string;
  };

  type ShareInspectResponse = {
    provider?: 'pikpak' | 'terabox';
    share_id: string;
    title?: string;
    needs_pass_code?: boolean;
    status_text?: string;
    items?: ShareEntry[];
  };

  export type TeraBoxQueuedResult = {
    job_id?: string;
    batch_id?: string;
    worker: string;
    directory: string;
    count: number;
  };

  const WORKER_STORAGE_KEY = 'tme3-pikpak-worker';
  const FOLDER_STORAGE_PREFIX = 'tme3-pikpak-folder:';

  let {
    open = false,
    shareUrl = '',
    onclose,
    onqueued,
  }: {
    open: boolean;
    shareUrl: string;
    onclose: () => void;
    onqueued?: (result: TeraBoxQueuedResult) => void;
  } = $props();

  let workers = $state<WorkerOption[]>([]);
  let loadingWorkers = $state(false);
  let selectedWorker = $state('');
  let selectedFolders = $state<string[]>([]);
  let browsedFolder = $state('/workspace');
  let initialFolder = $state('/workspace');
  let explorerLoading = $state(false);
  let subfolder = $state('');
  let includeShareRoot = $state(false);
  let lastBrowsedFolder = '/workspace';

  let shareId = $state('');
  let shareTitle = $state('');
  let passCode = $state('');
  let needsPassCode = $state(false);
  let passCodeHint = $state('');
  let breadcrumbs = $state<Crumb[]>([{ id: '', name: 'Root Share' }]);
  let entries = $state<ShareEntry[]>([]);
  let loadingShare = $state(false);
  let shareError = $state('');
  let submitting = $state(false);
  let submitError = $state('');
  let inspectSeq = 0;

  function parseOptionalSize(raw: unknown): number | null {
    if (raw === null || raw === undefined || raw === '') return null;
    const value = Number(raw);
    if (!Number.isFinite(value) || value < 0) return null;
    return value;
  }

  function shareEntryToExplorerEntry(entry: ShareEntry): ExplorerEntry<ShareEntry> {
    const isFolder = entry.kind === 'drive#folder';
    const numericSize = parseOptionalSize(entry.size);
    return {
      id: entry.id,
      name: entry.name,
      kind: isFolder ? 'folder' : 'file',
      size: numericSize,
      sizeKnown: isFolder ? numericSize !== null && numericSize > 0 : numericSize !== null,
      modifiedAt: entry.modified_time || null,
      raw: entry,
    };
  }

  function formatShareEntrySize(entry: ShareEntry): string {
    const numericSize = parseOptionalSize(entry.size);
    if (entry.kind === 'drive#folder') {
      return numericSize !== null && numericSize > 0 ? formatExplorerBytes(numericSize) : 'Folder';
    }
    return numericSize !== null ? formatExplorerBytes(numericSize) : 'Ukuran tidak diketahui';
  }

  let explorerEntries = $derived(entries.map(shareEntryToExplorerEntry));
  const selection = createExplorerSelection<ShareEntry>(() => explorerEntries, {
    initialPageSize: PAGE_SIZE,
    initialSortMode: 'name_asc',
    canInteract: () => !loadingShare && !submitting,
  });
  let pageEntries = $derived(selection.pageEntries.map((item) => item.raw!));
  let selectedEntries = $derived(selection.selectedEntries.map((item) => item.raw!));

  function readStorage(key: string): string {
    try {
      if (typeof localStorage === 'undefined') return '';
      return String(localStorage.getItem(key) || '').trim();
    } catch {
      return '';
    }
  }

  function writeStorage(key: string, value: string): void {
    try {
      if (typeof localStorage === 'undefined') return;
      localStorage.setItem(key, value);
    } catch {
      // Ignore storage errors
    }
  }

  function pickInitialWorker(list: WorkerOption[]): string {
    const saved = readStorage(WORKER_STORAGE_KEY);
    if (saved && list.some((w) => w.name === saved && w.enabled !== false)) {
      return saved;
    }
    const firstEnabled = list.find((w) => w.enabled !== false);
    return firstEnabled?.name || list[0]?.name || '';
  }

  function readSavedFolder(workerName: string): string {
    if (!workerName) return '/workspace';
    const raw = readStorage(`${FOLDER_STORAGE_PREFIX}${workerName}`);
    if (!raw) return '/workspace';
    const checked = resolvePikpakWorkspaceTarget(raw, '');
    return checked.error ? '/workspace' : checked.path;
  }

  function applyWorkerFolder(workerName: string) {
    const savedDir = readSavedFolder(workerName);
    selectedFolders = [];
    lastBrowsedFolder = savedDir;
    browsedFolder = savedDir;
    initialFolder = savedDir;
  }

  async function loadWorkers() {
    loadingWorkers = true;
    try {
      const res = await api<{ items?: WorkerOption[] }>('/workers');
      const list = Array.isArray(res.items) ? res.items : [];
      workers = list;
      const chosen = pickInitialWorker(list);
      selectedWorker = chosen;
      applyWorkerFolder(chosen);
    } catch {
      workers = [];
    } finally {
      loadingWorkers = false;
    }
  }

  async function inspectShare(parentId = '', options?: { resetBreadcrumbs?: boolean }) {
    const cleanUrl = shareUrl.trim();
    if (!cleanUrl) return;
    const seq = ++inspectSeq;
    loadingShare = true;
    shareError = '';
    submitError = '';
    selection.clearSelection();
    try {
      const res = await post<ShareInspectResponse>('/pikpak/shares/inspect', {
        url: cleanUrl,
        pass_code: passCode.trim(),
        parent_id: parentId,
      });
      if (seq !== inspectSeq) return;
      shareId = res.share_id || '';
      shareTitle = res.title || 'Share TeraBox';
      if (res.needs_pass_code) {
        needsPassCode = true;
        passCodeHint =
          res.status_text || 'Link share TeraBox ini dilindungi kode ekstraksi.';
        entries = [];
        return;
      }
      needsPassCode = false;
      passCodeHint = '';
      if (options?.resetBreadcrumbs) {
        breadcrumbs = [{ id: '', name: shareTitle || 'Root Share' }];
      }
      const nextEntries = Array.isArray(res.items)
        ? res.items.map((item) => ({ ...item, size: parseOptionalSize(item.size) }))
        : [];
      entries = nextEntries;
      if (nextEntries.length === 1 && nextEntries[0].kind === 'drive#file') {
        selection.setSelectedIds([nextEntries[0].id]);
      } else {
        selection.clearSelection();
      }
    } catch (cause) {
      if (seq !== inspectSeq) return;
      shareError =
        cause instanceof Error ? cause.message : 'Isi link share TeraBox tidak dapat dimuat.';
      entries = [];
    } finally {
      if (seq === inspectSeq) loadingShare = false;
    }
  }

  function resetAndLoad() {
    shareId = '';
    shareTitle = '';
    passCode = '';
    needsPassCode = false;
    passCodeHint = '';
    breadcrumbs = [{ id: '', name: 'Root Share' }];
    entries = [];
    shareError = '';
    submitError = '';
    subfolder = '';
    includeShareRoot = false;
    selection.resetForFolderChange({ clearQuery: true });
    selection.setSizeFilter('all');
    selection.setSortMode('name_asc');
    void loadWorkers();
    void inspectShare('', { resetBreadcrumbs: true });
  }

  let wasOpen = false;
  let lastUrl = '';
  $effect(() => {
    const isOpen = open;
    const url = shareUrl;
    if (isOpen && (!wasOpen || url !== lastUrl)) {
      wasOpen = true;
      lastUrl = url;
      untrack(() => resetAndLoad());
    } else if (!isOpen && wasOpen) {
      wasOpen = false;
    }
  });

  $effect(() => {
    const currentDir = browsedFolder;
    if (currentDir !== lastBrowsedFolder) {
      lastBrowsedFolder = currentDir;
      untrack(() => {
        selectedFolders = [];
      });
    }
  });

  let selectedWorkerEnabled = $derived(
    Boolean(selectedWorker && workers.some((w) => w.name === selectedWorker && w.enabled !== false))
  );
  let baseFolder = $derived(selectedFolders[0] || browsedFolder);
  let resolvedTarget = $derived(resolvePikpakWorkspaceTarget(baseFolder, subfolder));
  let displayError = $derived(submitError || resolvedTarget.error);

  async function openFolder(entry: ShareEntry) {
    if (entry.kind !== 'drive#folder') return;
    const nextParentId = entry.path || entry.id;
    breadcrumbs = [...breadcrumbs, { id: nextParentId, name: entry.name }];
    selection.resetForFolderChange({ clearQuery: true });
    await inspectShare(nextParentId);
  }

  async function jumpCrumb(index: number) {
    const target = breadcrumbs[index];
    if (!target) return;
    breadcrumbs = breadcrumbs.slice(0, index + 1);
    selection.resetForFolderChange({ clearQuery: true });
    await inspectShare(target.id);
  }

  function handleWorkerChange() {
    applyWorkerFolder(selectedWorker);
    submitError = '';
  }

  async function handleConfirm() {
    if (submitting) return;
    if (!shareId) {
      submitError = 'Isi link share TeraBox belum dimuat.';
      return;
    }
    if (!selectedEntries.length) {
      submitError = 'Pilih minimal satu file atau folder TeraBox.';
      return;
    }
    if (!selectedWorker || !selectedWorkerEnabled) {
      submitError = 'Pilih worker yang aktif terlebih dahulu.';
      return;
    }
    const target = resolvePikpakWorkspaceTarget(baseFolder, subfolder);
    if (target.error || !target.path) {
      submitError = target.error || 'Folder tujuan workspace tidak valid.';
      return;
    }
    submitError = '';
    submitting = true;
    try {
      writeStorage(WORKER_STORAGE_KEY, selectedWorker);
      writeStorage(`${FOLDER_STORAGE_PREFIX}${selectedWorker}`, target.path);
      const res = await post<TeraBoxQueuedResult>('/pikpak/shares/terabox/downloads', {
        share_id: shareId,
        share_url: shareUrl.trim(),
        pass_code: passCode.trim(),
        selections: selectedEntries.map((item) => ({
          id: item.id,
          kind: item.kind,
          name: item.name,
          size: item.size && item.size > 0 ? item.size : 0,
          path: item.path || '',
        })),
        worker: selectedWorker,
        directory: target.path,
        include_share_root: includeShareRoot,
      });
      onqueued?.({
        job_id: res.job_id,
        batch_id: res.batch_id,
        worker: res.worker || selectedWorker,
        directory: res.directory || target.path,
        count: Number(res.count || selectedEntries.length),
      });
      onclose();
    } catch (cause) {
      submitError =
        cause instanceof Error ? cause.message : 'Gagal mengirim unduhan TeraBox ke worker.';
    } finally {
      submitting = false;
    }
  }

  function handleWindowKeydown(event: KeyboardEvent) {
    if (open && event.key === 'Escape' && !submitting) {
      event.preventDefault();
      onclose();
    }
  }
</script>

<svelte:window
  onkeydown={handleWindowKeydown}
  onpointerup={selection.stopDragSelect}
  onpointercancel={selection.stopDragSelect}
  onblur={selection.stopDragSelect}
/>

{#if open}
  <div
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 p-3 sm:p-5"
    role="dialog"
    aria-modal="true"
    aria-labelledby="terabox-quick-download-title"
  >
    <div
      class="flex max-h-[92vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] shadow-2xl"
    >
      <div class="flex items-start justify-between gap-3 border-b border-[var(--line)] px-4 py-3 sm:px-5">
        <div class="min-w-0">
          <h3 id="terabox-quick-download-title" class="text-base font-black">
            Unduh TeraBox ke Worker
          </h3>
          <p class="muted mt-0.5 truncate font-mono text-xs" title={shareUrl}>{shareUrl}</p>
        </div>
        <button
          type="button"
          class="button secondary !px-2 !py-1.5"
          aria-label="Tutup dialog unduhan TeraBox"
          disabled={submitting}
          onclick={onclose}
        >
          <X size={16} />
        </button>
      </div>

      <div class="flex min-h-0 flex-1 flex-col">
        <div class="flex-1 space-y-4 overflow-y-auto px-4 py-3.5 sm:px-5">
          <!-- Step 1: TeraBox Share Files -->
          <div class="space-y-2.5 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div>
                <p class="text-xs font-extrabold uppercase tracking-wide">1. Pilih file / folder TeraBox</p>
                <nav aria-label="Breadcrumb TeraBox" class="mt-1 flex flex-wrap items-center gap-1 text-xs">
                  {#each breadcrumbs as crumb, idx (`${crumb.id}-${idx}`)}
                    {#if idx > 0}<span class="muted">/</span>{/if}
                    <button
                      type="button"
                      class="hover:underline {idx === breadcrumbs.length - 1 ? 'font-bold' : 'muted'}"
                      disabled={loadingShare}
                      onclick={() => void jumpCrumb(idx)}
                    >
                      {crumb.name}
                    </button>
                  {/each}
                </nav>
              </div>
              <button
                type="button"
                class="button secondary !px-2.5 !py-1 text-xs"
                disabled={loadingShare}
                onclick={() => void inspectShare(breadcrumbs[breadcrumbs.length - 1]?.id || '')}
              >
                <RefreshCw size={13} class={loadingShare ? 'animate-spin' : ''} />Muat ulang
              </button>
            </div>

            {#if needsPassCode}
              <div class="flex flex-wrap items-end gap-2 rounded-lg border border-amber-300 bg-amber-50 p-2.5 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-200">
                <div class="min-w-0 flex-1">
                  <p class="flex items-center gap-1 font-semibold"><Lock size={13} />{passCodeHint}</p>
                  <label class="sr-only" for="terabox-quick-passcode">Kode ekstraksi TeraBox</label>
                  <input
                    id="terabox-quick-passcode"
                    class="field mt-1.5 text-xs"
                    bind:value={passCode}
                    placeholder="Masukkan kode ekstraksi…"
                  />
                </div>
                <button
                  type="button"
                  class="button !px-3 !py-1.5 text-xs"
                  disabled={loadingShare || !passCode.trim()}
                  onclick={() => void inspectShare('', { resetBreadcrumbs: true })}
                >
                  Buka
                </button>
              </div>
            {/if}

            {#if shareError}
              <p role="alert" class="rounded-lg border border-rose-300 bg-rose-50 p-2.5 text-xs text-rose-800 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
                {shareError}
              </p>
            {:else if loadingShare}
              <p class="muted py-4 text-center text-xs" role="status">Memuat isi link share TeraBox…</p>
            {:else if entries.length}
              <div class="flex flex-wrap items-center gap-2">
                <input
                  class="field !w-auto min-w-[140px] flex-1 text-xs"
                  aria-label="Cari nama file/folder TeraBox"
                  placeholder="Cari nama di folder share..."
                  value={selection.query}
                  disabled={loadingShare || submitting}
                  oninput={(event) => selection.setQuery(event.currentTarget.value)}
                />
                <select
                  class="field !w-32 text-xs"
                  aria-label="Filter ukuran TeraBox"
                  value={selection.sizeFilter}
                  disabled={loadingShare || submitting}
                  onchange={(event) =>
                    selection.setSizeFilter(event.currentTarget.value as ExplorerSizeFilter)}
                >
                  <option value="all">Semua ukuran</option>
                  <option value="small">&lt; 100 MiB</option>
                  <option value="medium">100 MiB – 1 GiB</option>
                  <option value="large">&gt; 1 GiB</option>
                </select>
                <select
                  class="field !w-36 text-xs"
                  aria-label="Urutkan item TeraBox"
                  value={selection.sortMode}
                  disabled={loadingShare || submitting}
                  onchange={(event) =>
                    selection.setSortMode(event.currentTarget.value as ExplorerSortMode)}
                >
                  <option value="name_asc">Nama A–Z</option>
                  <option value="name_desc">Nama Z–A</option>
                  <option value="size_desc">Ukuran terbesar</option>
                  <option value="size_asc">Ukuran terkecil</option>
                </select>
              </div>

              {#if !selection.visibleEntries.length}
                <p class="muted py-3 text-center text-xs">
                  Tidak ada item yang cocok dengan pencarian/filter.
                </p>
              {:else}
                <ExplorerPagination
                  pagination={selection.pagination}
                  showJumpToPage
                  testId="terabox-share-pagination"
                  onpagechange={selection.setPage}
                />

                <ExplorerSelectionToolbar
                  pageSelectableCount={selection.pageSelectableEntries.length}
                  allMatchingCount={selection.selectableEntries.length}
                  allPageSelected={selection.allPageSelected}
                  allMatchingSelected={selection.allVisibleSelected}
                  disabled={loadingShare || submitting}
                  ontogglepage={selection.toggleSelectCurrentPage}
                  ontoggleall={selection.toggleSelectAllMatching}
                />

                <ul
                  data-testid="terabox-share-list"
                  class="max-h-60 divide-y divide-[var(--line)] overflow-y-auto rounded-lg border border-[var(--line)] bg-[var(--panel-strong)]"
                  class:select-none={selection.dragging}
                >
                  {#each pageEntries as entry (entry.id)}
                    {@const isSelected = selection.isSelected(entry.id)}
                    <li
                      data-testid="terabox-share-row"
                      data-selected={isSelected ? 'true' : 'false'}
                      class="flex items-center gap-2.5 px-2.5 py-2 text-xs transition-colors {isSelected
                        ? 'bg-sky-50/75 dark:bg-sky-950/35'
                        : 'hover:bg-[var(--panel)]'}"
                      onpointerdown={(event) => selection.handleRowPointerDown(entry.id, event)}
                      onpointerenter={() => selection.handleRowPointerEnter(entry.id)}
                    >
                      <input
                        type="checkbox"
                        class="shrink-0 cursor-pointer"
                        aria-label={`Pilih ${entry.name}`}
                        checked={isSelected}
                        disabled={submitting}
                        onclick={(event) => selection.handleCheckboxClick(entry.id, event)}
                      />
                      <div class="min-w-0 flex-1">
                        {#if entry.kind === 'drive#folder'}
                          <button
                            type="button"
                            class="inline-flex max-w-full items-center gap-1.5 font-semibold hover:underline"
                            onclick={() => void openFolder(entry)}
                          >
                            <Folder size={14} class="shrink-0 text-amber-600 dark:text-amber-400" />
                            <span class="truncate" title={entry.name}>{entry.name}</span>
                          </button>
                        {:else}
                          <span class="inline-flex max-w-full items-center gap-1.5">
                            <FileText size={14} class="muted shrink-0" />
                            <span class="truncate" title={entry.name}>{entry.name}</span>
                          </span>
                        {/if}
                      </div>
                      <span class="muted shrink-0 text-[11px]">{formatShareEntrySize(entry)}</span>
                    </li>
                  {/each}
                </ul>
              {/if}

              <ExplorerSelectionBar
                summary={selection.selectionSummary}
                sticky={false}
                testId="terabox-share-selection-bar"
                disabled={submitting}
                onclear={selection.clearSelection}
              />
            {:else if !needsPassCode}
              <p class="muted py-3 text-center text-xs">Folder share ini kosong.</p>
            {/if}
          </div>

          <!-- Step 2: Worker & Workspace Folder -->
          <div class="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3">
            <p class="text-xs font-extrabold uppercase tracking-wide">2. Pilih Worker &amp; Folder Tujuan</p>

            <label class="block text-xs font-bold">
              Worker tujuan
              <select
                class="field mt-1 text-xs"
                aria-label="Worker tujuan TeraBox"
                bind:value={selectedWorker}
                onchange={handleWorkerChange}
                disabled={submitting || loadingWorkers}
              >
                <option value="" disabled>Pilih worker</option>
                {#each workers as w (w.name)}
                  <option value={w.name} disabled={w.enabled === false}>
                    {w.name}{w.enabled === false ? ' (nonaktif)' : ''}
                  </option>
                {/each}
              </select>
            </label>

            {#if selectedWorker}
              <WorkspaceExplorer
                worker={selectedWorker}
                single={true}
                initialPath={initialFolder}
                bind:selected={selectedFolders}
                bind:current={browsedFolder}
                bind:loading={explorerLoading}
              />
            {/if}

            <div class="grid gap-2 sm:grid-cols-2">
              <label class="block text-xs font-semibold">
                Subfolder tambahan (opsional)
                <input
                  class="field mt-1 text-xs"
                  bind:value={subfolder}
                  placeholder="mis. Anime/Season 1"
                  disabled={submitting}
                />
              </label>
              <div class="rounded-lg border border-[var(--line)] bg-[var(--panel-strong)] p-2 text-xs">
                <span class="muted block text-[11px]">Folder tujuan akhir</span>
                <code class="mt-0.5 block break-all font-mono font-bold" data-testid="terabox-quick-target-dir">
                  {resolvedTarget.path || browsedFolder}
                </code>
              </div>
            </div>

            <label class="flex cursor-pointer items-start gap-2 rounded-lg border border-[var(--line)] bg-[var(--panel-strong)] p-2.5 text-xs">
              <input
                type="checkbox"
                class="mt-0.5 shrink-0 cursor-pointer"
                bind:checked={includeShareRoot}
                disabled={submitting}
              />
              <span>
                <span class="block font-semibold">Sertakan folder root share di path tujuan</span>
                <span class="muted block text-[11px]">
                  Default nonaktif: nama folder teratas share dilewati, sementara subfolder di dalamnya tetap dipertahankan.
                </span>
              </span>
            </label>
          </div>

          {#if displayError}
            <p role="alert" class="flex items-start gap-2 rounded-xl border border-rose-300 bg-rose-50 p-2.5 text-xs text-rose-800 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
              <AlertTriangle size={15} class="mt-0.5 shrink-0" />
              <span>{displayError}</span>
            </p>
          {/if}
        </div>

        <div class="flex flex-wrap items-center justify-end gap-2 border-t border-[var(--line)] px-4 py-3 sm:px-5">
          <button
            type="button"
            class="button secondary"
            disabled={submitting}
            onclick={onclose}
          >
            Batal
          </button>
          <button
            type="button"
            class="button"
            disabled={submitting || loadingShare || !selectedEntries.length || !selectedWorkerEnabled || Boolean(resolvedTarget.error)}
            onclick={() => void handleConfirm()}
          >
            <Download size={15} />
            {submitting ? 'Mengirim…' : 'Unduh ke Worker'}
          </button>
        </div>
      </div>
    </div>
  </div>
{/if}
