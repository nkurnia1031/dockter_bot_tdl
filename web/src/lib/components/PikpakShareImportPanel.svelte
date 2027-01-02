<script lang="ts">
  import {
    FileText,
    Folder,
    Import,
    Link2,
    Lock,
    RefreshCw,
  } from '@lucide/svelte';
  import { api, post } from '$lib/api';
  import ExplorerPagination from '$lib/components/ExplorerPagination.svelte';
  import ExplorerSelectionBar from '$lib/components/ExplorerSelectionBar.svelte';
  import ExplorerSelectionToolbar from '$lib/components/ExplorerSelectionToolbar.svelte';
  import PikpakWorkerDownloadModal from '$lib/components/PikpakWorkerDownloadModal.svelte';
  import TeraBoxSessionManager from '$lib/components/TeraBoxSessionManager.svelte';
  import YandexSessionManager from '$lib/components/YandexSessionManager.svelte';
  import { createExplorerSelection } from '$lib/explorer-selection.svelte';
  import {
    canPikpakManage,
    driveEntryToExplorerEntry,
    formatPikpakEntrySize,
    formatPikpakSelectionSize,
    type Crumb,
    type DriveEntry,
    type SizeFilter,
    type SortMode,
  } from '$lib/pikpak-explorer-utils';

  const PAGE_SIZE = 10;

  type AccountSummary = {
    id: string;
    label: string;
    status: string;
    scope?: string[];
  };

  type WorkerSummary = {
    name: string;
    enabled?: boolean;
  };

  type QueuedShareImport = {
    provider?: 'pikpak' | 'terabox' | 'yandex';
    job_id?: string;
    batch_id?: string;
    worker: string;
    directory: string;
    count: number;
  };

  type SharedLinkMeta = {
    saved?: boolean;
    link_id?: string;
    exceeds_6gb?: boolean;
    total_bytes?: number;
    total_files?: number;
    size_complete?: boolean;
  };

  type ShareInspectResponse = {
    provider?: 'pikpak' | 'terabox' | 'yandex';
    share_id: string;
    url: string;
    title: string;
    owner: string;
    status: string;
    status_text: string;
    needs_pass_code: boolean;
    file_count: number;
    parent_id: string;
    pass_code_token: string;
    items: DriveEntry[];
    shared_link?: SharedLinkMeta;
  };

  let {
    activeAccount = null,
    workers = [],
    onqueued,
    onviewdownloads,
  }: {
    activeAccount?: AccountSummary | null;
    workers?: WorkerSummary[];
    onqueued?: (result: QueuedShareImport) => void;
    onviewdownloads?: (worker: string) => void;
  } = $props();

  let shareUrlInput = $state('');
  let shareProvider = $state<'pikpak' | 'terabox' | 'yandex'>('pikpak');
  let passCodeInput = $state('');
  let showUrlForm = $state(true);
  let loadingShare = $state(false);
  let shareError = $state('');
  let lastQueuedImport = $state<QueuedShareImport | null>(null);

  let loadedUrl = $state('');
  let shareId = $state('');
  let shareTitle = $state('');
  let shareOwner = $state('');
  let shareFileCount = $state(0);
  let passCodeToken = $state('');
  let needsPassCode = $state(false);
  let passCodeHint = $state('');
  let sharedLinkSaved = $state(false);
  let sharedLinkExceeds6gb = $state(false);
  let savingSharedLink = $state(false);
  let sharedLinkNotice = $state('');

  let breadcrumbs = $state<Crumb[]>([{ id: '', name: 'Root Share' }]);
  let entries = $state<DriveEntry[]>([]);
  let importedFileIds = $state<string[]>([]);
  let importedNames = $state<string[]>([]);
  let activeFileIds = $state<string[]>([]);
  let activeNames = $state<string[]>([]);
  let folderChildrenById = $state<Record<string, { id: string; name: string }[]>>({});
  let reqSeq = 0;

  // Import -> Worker download modal state
  let importDialogOpen = $state(false);
  let importTargets = $state<DriveEntry[]>([]);
  let importSubmitting = $state(false);
  let importError = $state('');

  let isShareOpen = $derived(Boolean(shareId && !needsPassCode));
  let hasManageAccess = $derived(
    Boolean(activeAccount && activeAccount.status === 'valid' && canPikpakManage(activeAccount.scope))
  );
  let canImportSelection = $derived(shareProvider === 'terabox' || shareProvider === 'yandex' || hasManageAccess);
  let importDisabledReason = $derived.by(() => {
    if (shareProvider === 'terabox' || shareProvider === 'yandex') return '';
    if (!activeAccount) return 'Pilih akun PikPak aktif terlebih dahulu untuk mengimpor & mengunduh.';
    if (activeAccount.status !== 'valid') return 'Akun PikPak aktif memerlukan token baru.';
    if (!canPikpakManage(activeAccount.scope)) {
      return 'Token akun aktif membutuhkan izin files:manage karena item hasil impor akan otomatis dihapus ke Trash PikPak setelah selesai diunduh ke worker.';
    }
    return '';
  });

  let currentShareFolder = $derived(
    breadcrumbs[breadcrumbs.length - 1] ?? { id: '', name: 'Root Share' }
  );
  let explorerEntries = $derived(entries.map(driveEntryToExplorerEntry));
  const selection = createExplorerSelection<DriveEntry>(() => explorerEntries, {
    initialPageSize: PAGE_SIZE,
    initialSortMode: 'name_asc',
  });
  let pageEntries = $derived(selection.pageEntries.map((item) => item.raw!));
  let selectedEntries = $derived(selection.selectedEntries.map((item) => item.raw!));
  let importSubtitle = $derived.by(() => {
    if (!importTargets.length) return '';
    const prefix =
      importTargets.length === 1
        ? `Item: ${importTargets[0].name}`
        : `${importTargets.length} item dipilih`;
    const sizeLabel = formatPikpakSelectionSize(importTargets);
    const suffix = shareProvider === 'terabox' ? ' · TeraBox' : ` · akun ${activeAccount?.label || ''}`;
    return `${prefix}${sizeLabel ? ` (${sizeLabel})` : ''}${suffix}`;
  });

  function normalizeStringList(values: unknown): string[] {
    return Array.isArray(values)
      ? values.map((item: unknown) => String(item || '').trim()).filter(Boolean)
      : [];
  }

  function resetShareBadgeState() {
    folderChildrenById = {};
    importedFileIds = [];
    importedNames = [];
    activeFileIds = [];
    activeNames = [];
    sharedLinkSaved = false;
    sharedLinkExceeds6gb = false;
    sharedLinkNotice = '';
  }

  async function fetchShareFolder(
    url: string,
    parentId: string,
    options?: { resetBreadcrumbs?: boolean; passCode?: string; token?: string }
  ) {
    const cleanUrl = url.trim();
    if (!cleanUrl) return;
    const seq = ++reqSeq;
    loadingShare = true;
    shareError = '';
    selection.resetForFolderChange();
    if (options?.resetBreadcrumbs) {
      resetShareBadgeState();
    }
    try {
      const res = await post<ShareInspectResponse>('/pikpak/shares/inspect', {
        url: cleanUrl,
        pass_code: options?.passCode ?? passCodeInput.trim(),
        parent_id: parentId,
        pass_code_token: options?.token ?? passCodeToken,
      });
      if (seq !== reqSeq) return;
      loadedUrl = res.url || cleanUrl;
      shareProvider = res.provider || 'pikpak';
      shareId = res.share_id;
      if (!parentId) {
        shareTitle = res.title || res.share_id;
        shareOwner = res.owner || '';
        shareFileCount = Number(res.file_count || 0);
        sharedLinkSaved = Boolean(res.shared_link?.saved);
        sharedLinkExceeds6gb = Boolean(res.shared_link?.exceeds_6gb);
        sharedLinkNotice = '';
        if (res.shared_link?.saved && typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('tme3:shared-links-changed'));
        }
      }
      if (res.pass_code_token) {
        passCodeToken = res.pass_code_token;
      }
      needsPassCode = Boolean(res.needs_pass_code);
      if (needsPassCode) {
        showUrlForm = true;
        passCodeHint =
          res.status === 'PASS_CODE_ERROR'
            ? 'Kode ekstraksi salah. Periksa kembali lalu coba lagi.'
            : 'Link share ini dilindungi kode ekstraksi. Masukkan kode ekstraksi untuk membuka isinya.';
        entries = [];
        resetShareBadgeState();
        return;
      }
      passCodeHint = '';
      showUrlForm = false;
      if (options?.resetBreadcrumbs) {
        breadcrumbs = [{ id: '', name: res.title || 'Root Share' }];
      }
      entries = res.items || [];
      if (
        (shareProvider === 'terabox' || shareProvider === 'yandex') &&
        entries.length === 1 &&
        entries[0].kind !== 'drive#folder'
      ) {
        selection.setSelectedIds([entries[0].id]);
      }
      const currentParentKey = parentId || '__root__';
      folderChildrenById = {
        ...folderChildrenById,
        [currentParentKey]: entries
          .filter((item) => Boolean(item.id))
          .map((item) => ({ id: item.id, name: String(item.name || '').trim() }))
      };
      if (res.share_id && shareProvider === 'pikpak') {
        await refreshImportStatus(res.share_id, seq);
      }
    } catch (cause) {
      if (seq !== reqSeq) return;
      if (
        cause &&
        typeof cause === 'object' &&
        'code' in cause &&
        cause.code === 'TERABOX_SESSION_INVALID'
      ) {
        window.dispatchEvent(new Event('tme3:terabox-session-invalid'));
      }
      shareError =
        cause instanceof Error ? cause.message : 'Isi link share PikPak tidak dapat dimuat.';
      if (options?.resetBreadcrumbs) {
        entries = [];
      }
    } finally {
      if (seq === reqSeq) loadingShare = false;
    }
  }

  async function refreshImportStatus(targetShareId: string, expectedSeq: number) {
    const cleanId = targetShareId.trim();
    if (!cleanId) return;
    try {
      const res = await api<{
        share_id?: string;
        imported_file_ids?: string[];
        imported_names?: string[];
        active_file_ids?: string[];
        active_names?: string[];
      }>(
        `/pikpak/shares/${encodeURIComponent(cleanId)}/import-status`
      );
      if (expectedSeq !== reqSeq) return;
      importedFileIds = normalizeStringList(res.imported_file_ids);
      importedNames = normalizeStringList(res.imported_names);
      activeFileIds = normalizeStringList(res.active_file_ids);
      activeNames = normalizeStringList(res.active_names);
    } catch {
      // Ignore status fetch failures so share browsing remains usable
    }
  }

  let importBadgeById = $derived.by(() => {
    const map: Record<string, 'active' | 'active_partial' | 'imported' | 'partial'> = {};
    if (shareProvider !== 'pikpak') return map;

    const isActive = (id: string, name: string) =>
      activeFileIds.includes(id) || (Boolean(name) && activeNames.includes(name));
    const isImported = (id: string, name: string) =>
      importedFileIds.includes(id) || (Boolean(name) && importedNames.includes(name));
    const singleRootWrapperFolder =
      breadcrumbs.length === 1 &&
      entries.length === 1 &&
      entries[0].kind === 'drive#folder';
    const hasNonRootActive =
      (activeFileIds.length > 0 || activeNames.length > 0) &&
      (activeFileIds.some((id) => !entries.some((item) => item.id === id)) ||
        activeNames.some((name) => !entries.some((item) => String(item.name || '').trim() === name)));
    const hasNonRootImports =
      (importedFileIds.length > 0 || importedNames.length > 0) &&
      (importedFileIds.some((id) => !entries.some((item) => item.id === id)) ||
        importedNames.some((name) => !entries.some((item) => String(item.name || '').trim() === name)));

    for (const entry of entries) {
      const entryName = String(entry.name || '').trim();
      if (isActive(entry.id, entryName)) {
        map[entry.id] = 'active';
      } else if (entry.kind === 'drive#folder') {
        const children = folderChildrenById[entry.id];
        if (children && children.length > 0) {
          const activeCount = children.filter((child) => isActive(child.id, child.name)).length;
          if (activeCount === children.length) {
            map[entry.id] = 'active';
            continue;
          }
          if (activeCount > 0) {
            map[entry.id] = 'active_partial';
            continue;
          }
          if (isImported(entry.id, entryName)) {
            map[entry.id] = 'imported';
            continue;
          }
          const importedCount = children.filter((child) => isImported(child.id, child.name)).length;
          if (importedCount === children.length) {
            map[entry.id] = 'imported';
          } else if (importedCount > 0) {
            map[entry.id] = 'partial';
          }
        } else if (isImported(entry.id, entryName)) {
          map[entry.id] = 'imported';
        } else if (children === undefined && singleRootWrapperFolder) {
          if (hasNonRootActive) {
            map[entry.id] = 'active_partial';
          } else if (hasNonRootImports) {
            map[entry.id] = 'partial';
          }
        }
      } else if (isImported(entry.id, entryName)) {
        map[entry.id] = 'imported';
      }
    }
    return map;
  });

  async function submitShareInspect() {
    lastQueuedImport = null;
    selection.setQuery('');
    selection.setSizeFilter('all');
    selection.resetPage();
    passCodeToken = '';
    if (!passCodeInput.trim()) {
      try {
        const parsed = new URL(shareUrlInput.trim());
        passCodeInput = parsed.searchParams.get('pwd') || parsed.searchParams.get('pass_code') || '';
      } catch {
        // The Gateway returns the provider-specific invalid-link message.
      }
    }
    await fetchShareFolder(shareUrlInput, '', {
      resetBreadcrumbs: true,
      passCode: passCodeInput.trim(),
      token: '',
    });
  }

  async function openShareFolder(folder: DriveEntry) {
    if (!loadedUrl) return;
    const parentId =
      shareProvider === 'terabox' || shareProvider === 'yandex' ? folder.path || folder.id : folder.id;
    breadcrumbs = [...breadcrumbs, { id: parentId, name: folder.name }];
    selection.resetForFolderChange({ clearQuery: true });
    await fetchShareFolder(loadedUrl, parentId);
  }

  async function jumpBreadcrumb(index: number) {
    if (!loadedUrl) return;
    breadcrumbs = breadcrumbs.slice(0, index + 1);
    selection.resetForFolderChange({ clearQuery: true });
    const target = breadcrumbs[breadcrumbs.length - 1];
    await fetchShareFolder(loadedUrl, target?.id ?? '');
  }

  function openImportDialog(items: DriveEntry[]) {
    if (!items.length || !canImportSelection) return;
    importTargets = items;
    importError = '';
    importDialogOpen = true;
  }

  function closeImportDialog() {
    if (importSubmitting) return;
    importDialogOpen = false;
    importTargets = [];
    importError = '';
  }

  async function saveCurrentShareToList() {
    const targetUrl = loadedUrl || shareUrlInput.trim();
    if (!targetUrl || !shareId || savingSharedLink) return;
    savingSharedLink = true;
    sharedLinkNotice = '';
    shareError = '';
    try {
      const files = entries
        .filter((item) => item.kind !== 'drive#folder')
        .map((item) => ({
          file_key: item.id,
          file_name: item.name,
          relative_path: item.path || item.name,
          kind: 'file',
          size_bytes: typeof item.size === 'number' && item.size >= 0 ? item.size : null,
          status: 'pending',
        }));
      await post('/shared-links', {
        provider: shareProvider,
        url: targetUrl,
        share_id: shareId,
        title: shareTitle || shareId,
        pass_code: passCodeInput.trim(),
        pass_code_token: passCodeToken,
        files,
        size_complete: !entries.some((item) => item.kind === 'drive#folder'),
        account_id: shareProvider === 'pikpak' ? activeAccount?.id || '' : '',
      });
      sharedLinkSaved = true;
      sharedLinkNotice = 'Disimpan ke Shared Link Map.';
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('tme3:shared-links-changed'));
      }
    } catch (cause) {
      shareError = cause instanceof Error ? cause.message : 'Gagal menyimpan share ke daftar.';
    } finally {
      savingSharedLink = false;
    }
  }

  async function confirmImport(target: { worker: string; directory: string; includeShareRoot?: boolean }) {
    if ((shareProvider === 'pikpak' && !activeAccount) || !shareId || !importTargets.length || importSubmitting) return;
    importSubmitting = true;
    importError = '';
    shareError = '';
    lastQueuedImport = null;
    try {
      const res =
        shareProvider === 'terabox'
          ? await post<QueuedShareImport>('/pikpak/shares/terabox/downloads', {
              share_id: shareId,
              share_url: loadedUrl || shareUrlInput.trim(),
              pass_code: passCodeInput.trim(),
              selections: importTargets.map((item) => ({
                id: item.id,
                kind: item.kind,
                name: item.name,
                size: item.size || 0,
                path: item.path || '',
              })),
              worker: target.worker,
              directory: target.directory,
              include_share_root: Boolean(target.includeShareRoot),
            })
          : shareProvider === 'yandex'
            ? await post<QueuedShareImport>('/pikpak/shares/yandex/downloads', {
                share_id: shareId,
                share_url: loadedUrl || shareUrlInput.trim(),
                selections: importTargets.map((item) => {
                  const meta = item as DriveEntry & { mime_type?: string; media_type?: string; is_video?: boolean };
                  return {
                    id: item.id,
                    kind: item.kind,
                    name: item.name,
                    size: item.size || 0,
                    path: item.path || '',
                    mime_type: meta.mime_type || '',
                    media_type: meta.media_type || '',
                    is_video: Boolean(meta.is_video),
                  };
                }),
                worker: target.worker,
                directory: target.directory,
                include_share_root: Boolean(target.includeShareRoot),
              })
            : await post<
                QueuedShareImport & {
                  file_ids?: string[];
                  selected_names?: string[];
                }
              >(
                `/pikpak/accounts/${encodeURIComponent(activeAccount!.id)}/shares/import`,
                {
                  share_id: shareId,
                  pass_code_token: passCodeToken,
                  file_ids: importTargets.map((item) => item.id),
                  selected_names: importTargets.map((item) => item.name),
                  worker: target.worker,
                  directory: target.directory,
                }
              );
      if (shareProvider === 'pikpak') {
        const resRecord = res as QueuedShareImport & {
          file_ids?: string[];
          selected_names?: string[];
        };
        const submittedIds = normalizeStringList(
          resRecord.file_ids?.length ? resRecord.file_ids : importTargets.map((item) => item.id)
        );
        const submittedNames = normalizeStringList(
          resRecord.selected_names?.length
            ? resRecord.selected_names
            : importTargets.map((item) => item.name)
        );
        activeFileIds = Array.from(new Set([...activeFileIds, ...submittedIds]));
        activeNames = Array.from(new Set([...activeNames, ...submittedNames]));
      }
      const queuedInfo: QueuedShareImport = {
        provider: shareProvider,
        job_id: res.job_id,
        batch_id: res.batch_id,
        worker: res.worker || target.worker,
        directory: res.directory || target.directory,
        count: Number(res.count || importTargets.length),
      };
      lastQueuedImport = queuedInfo;
      importDialogOpen = false;
      importTargets = [];
      selection.clearSelection();
      onqueued?.(queuedInfo);
    } catch (cause) {
      importError =
        cause instanceof Error ? cause.message : 'Gagal mengunduh item dari link share.';
    } finally {
      importSubmitting = false;
    }
  }
</script>

<svelte:window
  onpointerup={selection.stopDragSelect}
  onpointercancel={selection.stopDragSelect}
  onblur={selection.stopDragSelect}
/>

<section
  class="space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-3.5 sm:p-4"
>
  <TeraBoxSessionManager />
  <YandexSessionManager activeShareUrl={loadedUrl || shareUrlInput} />

  {#if isShareOpen}
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="min-w-0 flex-1">
        <div class="flex min-w-0 items-center gap-2">
          <h2 class="truncate text-base font-extrabold" title={shareTitle || shareId}>
            {shareTitle || shareId}
          </h2>
          <span class="muted shrink-0 text-[11px]">
            <code>{shareId}</code>
            {#if shareFileCount > 0}
              · {shareFileCount} item
            {/if}
          </span>
        </div>
        {#if shareOwner}
          <p class="muted truncate text-[11px]">oleh {shareOwner}</p>
        {/if}
      </div>
      <div class="flex shrink-0 flex-wrap items-center gap-1.5">
        {#if sharedLinkSaved}
          <span class="rounded bg-amber-100 px-2 py-1 text-[11px] font-bold text-amber-900 dark:bg-amber-950 dark:text-amber-200">
            {sharedLinkExceeds6gb ? 'Auto-saved (> 6 GB)' : 'Tersimpan di List'}
          </span>
        {:else if !needsPassCode && shareId}
          <button
            type="button"
            class="button secondary shrink-0 px-2.5 py-1 text-xs"
            disabled={savingSharedLink}
            onclick={() => void saveCurrentShareToList()}
          >
            {savingSharedLink ? 'Menyimpan…' : 'Simpan ke List'}
          </button>
        {/if}
        <button
          type="button"
          class="button shrink-0 px-2.5 py-1 text-xs"
          aria-expanded={showUrlForm}
          onclick={() => {
            showUrlForm = !showUrlForm;
          }}
        >
          <Link2 size={13} />
          {showUrlForm ? 'Tutup form' : 'Ganti link'}
        </button>
      </div>
    </div>
    {#if sharedLinkNotice}
      <p role="status" class="text-[11px] font-semibold text-emerald-700 dark:text-emerald-300">
        {sharedLinkNotice}
      </p>
    {/if}
  {:else}
    <div>
      <h2 class="text-lg font-extrabold">Import dari Link Share</h2>
      <p class="muted mt-1 text-xs">
        Tempel tautan berbagi PikPak, TeraBox, atau Yandex Disk untuk menjelajahi isi folder dan memilih item.
        Tautan TeraBox memerlukan sesi TeraBox yang tersimpan di atas.
      </p>
    </div>
  {/if}

  {#if !isShareOpen || showUrlForm}
    <form
      class="grid gap-2.5 rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 p-3 sm:grid-cols-[1fr_10rem_auto]"
      onsubmit={(event) => {
        event.preventDefault();
        void submitShareInspect();
      }}
    >
      <div class="min-w-0">
        <label class="block text-xs font-bold" for="pikpak-share-url">Link Share PikPak, TeraBox, atau Yandex Disk</label>
        <input
          id="pikpak-share-url"
          class="field mt-1 text-sm"
          type="url"
          placeholder="https://mypikpak.com/s/..., https://terabox.com/s/..., atau https://disk.yandex.ru/d/..."
          bind:value={shareUrlInput}
          disabled={loadingShare}
          required
        />
      </div>
      <div>
        <label class="block text-xs font-bold" for="pikpak-share-passcode">
          Kode ekstraksi (opsional)
        </label>
        <input
          id="pikpak-share-passcode"
          class="field mt-1 text-sm"
          type="text"
          placeholder="Kosongkan jika publik"
          maxlength="128"
          bind:value={passCodeInput}
          disabled={loadingShare}
        />
      </div>
      <div class="flex items-end">
        <button
          type="submit"
          class="button primary w-full sm:w-auto"
          disabled={loadingShare || !shareUrlInput.trim()}
        >
          <Link2 size={15} />
          {loadingShare ? 'Memuat…' : 'Buka Link Share'}
        </button>
      </div>
    </form>
  {/if}

  {#if importDisabledReason && shareProvider === 'pikpak'}
    <p class="rounded-xl bg-amber-50 p-2.5 text-xs text-amber-900 dark:bg-amber-950/60 dark:text-amber-200">
      {importDisabledReason} Anda tetap dapat menelusuri isi link share, namun tombol Import &amp;
      Unduh dinonaktifkan hingga akun memiliki izin <code>files:manage</code>.
    </p>
  {/if}

  {#if shareError}
    <p
      role="alert"
      class="rounded-xl bg-rose-50 p-2.5 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200"
    >
      {shareError}
    </p>
  {/if}

  {#if lastQueuedImport}
    <div
      role="status"
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-emerald-300 bg-emerald-50 p-2.5 text-sm text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/70 dark:text-emerald-200"
    >
      <span>
        {#if lastQueuedImport.provider === 'terabox'}
          Antrean unduhan TeraBox <b>{lastQueuedImport.count} item</b> dikirim ke worker
          <b>{lastQueuedImport.worker}</b> → <code class="font-mono">{lastQueuedImport.directory}</code>.
        {:else}
          Antrean impor &amp; unduhan <b>{lastQueuedImport.count} item</b> dikirim ke worker
          <b>{lastQueuedImport.worker}</b> → <code class="font-mono">{lastQueuedImport.directory}</code>.
          Setelah unduhan selesai, file di folder staging PikPak otomatis dipindahkan ke Trash.
        {/if}
      </span>
      {#if onviewdownloads}
        <button
          type="button"
          class="button secondary shrink-0 px-2.5 py-1 text-xs"
          onclick={() => lastQueuedImport && onviewdownloads?.(lastQueuedImport.worker)}
        >
          Lihat Unduhan Worker
        </button>
      {/if}
    </div>
  {/if}

  {#if needsPassCode}
    <div
      role="alert"
      class="flex items-start gap-2 rounded-xl border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200"
    >
      <Lock size={16} class="mt-0.5 shrink-0" />
      <span>{passCodeHint}</span>
    </div>
  {/if}

  {#if isShareOpen}
    <div class="space-y-2.5 border-t border-[var(--line)] pt-3">
      <div class="flex flex-wrap items-center gap-2">
        <input
          class="field !w-auto min-w-[150px] flex-1 text-xs"
          aria-label="Cari nama di folder share"
          placeholder="Cari nama di folder share..."
          value={selection.query}
          oninput={(event) => selection.setQuery(event.currentTarget.value)}
        />
        <select
          class="field !w-32 text-xs"
          aria-label="Filter ukuran share"
          value={selection.sizeFilter}
          onchange={(event) => selection.setSizeFilter(event.currentTarget.value as SizeFilter)}
        >
          <option value="all">Semua ukuran</option>
          <option value="small">&lt; 100 MiB</option>
          <option value="medium">100 MiB – 1 GiB</option>
          <option value="large">&gt; 1 GiB</option>
        </select>
        <select
          class="field !w-36 text-xs"
          aria-label="Urutkan share"
          value={selection.sortMode}
          onchange={(event) => selection.setSortMode(event.currentTarget.value as SortMode)}
        >
          <option value="name_asc">Nama A–Z</option>
          <option value="name_desc">Nama Z–A</option>
          <option value="size_desc">Ukuran terbesar</option>
          <option value="size_asc">Ukuran terkecil</option>
          <option value="modified_desc">Terbaru</option>
          <option value="modified_asc">Terlama</option>
        </select>
        <button
          type="button"
          class="button shrink-0 px-2.5 py-1.5 text-xs"
          aria-label="Muat ulang folder share"
          disabled={loadingShare}
          onclick={() => void fetchShareFolder(loadedUrl, currentShareFolder.id)}
        >
          <RefreshCw size={13} /> Muat ulang
        </button>
      </div>

      <nav aria-label="Breadcrumb Link Share" class="flex flex-wrap items-center gap-1 text-xs">
        {#each breadcrumbs as crumb, index (crumb.id || 'share-root')}
          {#if index > 0}<span class="muted">/</span>{/if}
          <button
            type="button"
            class="rounded px-1.5 py-0.5 font-semibold hover:bg-[var(--panel)] {index ===
            breadcrumbs.length - 1
              ? 'text-[var(--ink)]'
              : 'muted'}"
            onclick={() => void jumpBreadcrumb(index)}
          >
            {crumb.name}
          </button>
        {/each}
      </nav>

      {#if loadingShare}
        <p class="muted py-4 text-sm">Memuat isi link share…</p>
      {:else if !selection.visibleEntries.length}
        <p class="muted py-4 text-sm">
          {selection.query.trim() || selection.sizeFilter !== 'all'
            ? 'Tidak ada item share yang cocok dengan pencarian/filter.'
            : 'Folder share ini kosong.'}
        </p>
      {:else}
        <div class="pt-1">
          <ExplorerPagination
            pagination={selection.pagination}
            showJumpToPage
            testId="pikpak-share-pagination"
            onpagechange={selection.setPage}
          />
        </div>

        <ExplorerSelectionToolbar
          pageSelectableCount={selection.pageSelectableEntries.length}
          allMatchingCount={selection.selectableEntries.length}
          allPageSelected={selection.allPageSelected}
          allMatchingSelected={selection.allVisibleSelected}
          ontogglepage={selection.toggleSelectCurrentPage}
          ontoggleall={selection.toggleSelectAllMatching}
        />

        <ul
          data-testid="pikpak-share-list"
          class="divide-y divide-[var(--line)] overflow-hidden rounded-xl border border-[var(--line)]"
          class:select-none={selection.dragging}
        >
          {#each pageEntries as entry (entry.id)}
            {@const isSelected = selection.isSelected(entry.id)}
            <li
              class="flex items-center gap-2.5 px-2.5 py-2 transition-colors {isSelected
                ? 'bg-sky-50/75 dark:bg-sky-950/35'
                : 'hover:bg-[var(--panel)]'}"
              data-testid="pikpak-share-row"
              data-selected={isSelected ? 'true' : 'false'}
              onpointerdown={(event) => selection.handleRowPointerDown(entry.id, event)}
              onpointerenter={() => selection.handleRowPointerEnter(entry.id)}
            >
              <input
                type="checkbox"
                class="shrink-0 cursor-pointer"
                aria-label="Pilih share {entry.name}"
                checked={isSelected}
                onclick={(event) => selection.handleCheckboxClick(entry.id, event)}
              />
              <div class="min-w-0 flex-1">
                <div class="flex min-w-0 items-center gap-1.5 text-sm">
                  {#if entry.kind === 'drive#folder'}
                    <button
                      type="button"
                      class="inline-flex min-w-0 max-w-full items-center gap-1.5 font-semibold hover:underline"
                      aria-label="Buka folder share {entry.name}"
                      onclick={() => void openShareFolder(entry)}
                    >
                      <Folder size={15} class="shrink-0 text-amber-600 dark:text-amber-400" />
                      <span
                        class="truncate"
                        data-testid="pikpak-share-entry-name"
                        title={entry.name}
                      >
                        {entry.name}
                      </span>
                    </button>
                  {:else}
                    <FileText size={15} class="muted shrink-0" />
                    <span
                      class="truncate"
                      data-testid="pikpak-share-entry-name"
                      title={entry.name}
                    >
                      {entry.name}
                    </span>
                  {/if}
                  {#if importBadgeById[entry.id] === 'active'}
                    <span class="badge running shrink-0 text-[10px]">Dalam job</span>
                  {:else if importBadgeById[entry.id] === 'active_partial'}
                    <span class="badge queued shrink-0 text-[10px]">Dalam job · Partial</span>
                  {:else if importBadgeById[entry.id] === 'imported'}
                    <span class="badge done shrink-0 text-[10px]">Sudah di-import</span>
                  {:else if importBadgeById[entry.id] === 'partial'}
                    <span class="badge queued shrink-0 text-[10px]">Partial</span>
                  {/if}
                </div>
                <div class="muted mt-0.5 flex flex-wrap items-center gap-x-1.5 text-[11px]">
                  <span>{formatPikpakEntrySize(entry)}</span>
                  {#if entry.modified_time}
                    <span>· {new Date(entry.modified_time).toLocaleString()}</span>
                  {/if}
                </div>
              </div>
              <button
                type="button"
                class="button shrink-0 px-2.5 py-1 text-xs"
                aria-label={shareProvider === 'terabox' ? `Unduh ${entry.name} dari TeraBox` : shareProvider === 'yandex' ? `Unduh ${entry.name} dari Yandex Disk` : `Import & Unduh ${entry.name}`}
                disabled={!canImportSelection}
                title={importDisabledReason || `Unduh ${entry.name} ke Worker`}
                onclick={() => openImportDialog([entry])}
              >
                <Import size={13} /> {shareProvider === 'terabox' || shareProvider === 'yandex' ? 'Unduh' : 'Import & Unduh'}
              </button>
            </li>
          {/each}
        </ul>
      {/if}

      <ExplorerSelectionBar
        summary={selection.selectionSummary}
        testId="pikpak-share-sticky-bar"
        onclear={selection.clearSelection}
      >
        {#snippet actions()}
          <button
            type="button"
            class="button primary px-2.5 py-1 text-xs"
            disabled={!canImportSelection}
            title={importDisabledReason || 'Unduh item terpilih ke Worker'}
            onclick={() => openImportDialog(selectedEntries)}
          >
            <Import size={13} /> {shareProvider === 'terabox' || shareProvider === 'yandex' ? 'Unduh' : 'Import & Unduh'} terpilih ({selectedEntries.length})
          </button>
        {/snippet}
      </ExplorerSelectionBar>
    </div>
  {/if}
</section>

{#if (activeAccount && shareProvider === 'pikpak') || shareProvider === 'terabox' || shareProvider === 'yandex'}
  <PikpakWorkerDownloadModal
    open={importDialogOpen}
    title={shareProvider === 'terabox' ? 'Unduh TeraBox ke Worker' : shareProvider === 'yandex' ? 'Unduh Yandex Disk ke Worker' : 'Import & Unduh ke Worker'}
    confirmLabel="Import & Unduh ke Worker"
    summaryText={importSubtitle}
    provider={shareProvider}
    {workers}
    submitting={importSubmitting}
    error={importError}
    onclose={closeImportDialog}
    onconfirm={confirmImport}
  />
{/if}
