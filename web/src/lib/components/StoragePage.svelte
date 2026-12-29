<script lang="ts">
  import { onMount, tick, untrack } from 'svelte';
  import { Modal } from 'flowbite-svelte';
  import { modalMotion } from '$lib/motion';
  import { api, patch, post, remove } from '$lib/api';
  import { formatBytes, formatDate } from '$lib/presentation';
  import { session } from '$lib/session.svelte';
  import { runtimeReadinessFor, runtimeReadinessForWorker } from '$lib/profile-catalog';
  import { rcloneTypeLabel } from '$lib/rclone-utils';
  import WorkspaceExplorer from './WorkspaceExplorer.svelte';
  import TargetPicker from './TargetPicker.svelte';
  import RcloneConfigManager from './RcloneConfigManager.svelte';
  import StorageTransferPanel from './StorageTransferPanel.svelte';
  import JobTable from './JobTable.svelte';
  import ExplorerPagination from './ExplorerPagination.svelte';
  import ExplorerSelectionBar from './ExplorerSelectionBar.svelte';
  import ExplorerSelectionToolbar from './ExplorerSelectionToolbar.svelte';
  import {
    type ExplorerEntry,
    type ExplorerSizeFilter,
    type ExplorerSortMode,
  } from '$lib/explorer-selection';
  import { createExplorerSelection } from '$lib/explorer-selection.svelte';
  import {
    ArchiveRestore, ArrowUp, ChevronDown, ChevronRight, CirclePlus, Cloud, CloudUpload, Download,
    Copy, File, FileArchive, FileImage, FileText, Film, Folder,
    FolderInput, FolderOpen, Grid2X2, HardDrive, Info, LayoutList, MoreVertical,
    Move, Pencil, RefreshCw, Search, Send, Trash2, X
  } from '@lucide/svelte';

  let {
    embedded = false,
    onJobSubmitted,
  }: {
    embedded?: boolean;
    onJobSubmitted?: (info?: { message?: string }) => void;
  } = $props();

  type FolderEntry = {
    id:number; parent_id:number|null; name:string; path:string; status:string;
    updated_at:string; trashed_at?:string|null; file_count?:number;
    folder_count?:number; size_bytes?:number; size_complete?:boolean
  };
  type Item = {
    id:number; display_name:string; original_name:string; folder?:string;
    folder_id?:number|null; keywords?:string; file_size?:number; mime_type?:string;
    owner_user_id?:number; owner_profile?:string; uploaded_at?:string;
    updated_at?:string; status?:string; trashed_at?:string|null;
    caption_sync_status?:string; recovered_at?:string|null;
    recovered_by_user_id?:number|null; recovered_from_profile?:string|null
  };
  type BrowserResponse = {
    current_folder:FolderEntry|null; breadcrumbs:{id:number;name:string}[];
    folders:FolderEntry[]; items:Item[]; total_folders:number; total_items:number
  };
  type RcloneRemote = {name:string; type:string};
  type RcloneEntry = {id?:string; ambiguous?:boolean; name:string; path:string; is_dir:boolean; size:number|null; updated_at:string; file_count?:number; folder_count?:number; size_bytes?:number; size_complete?:boolean};
  type RcloneBrowserResponse = {path:string; breadcrumbs:string[]; items:RcloneEntry[]; total:number; limit:number; offset:number; backend_type?:string; trash_supported?:boolean; permanent_delete_supported?:boolean};
  type RcloneSummary = {path:string; file_count:number; folder_count:number; size_bytes:number; size_complete:boolean};
  type PublicDownloadLink = {id:string; worker:string; relative_path:string; file_name:string; provider:string; job_id:string; created_at:string; url:string};
  type StorageScanOperation = {operation_id:string; status:string; phase:string; progress?:Record<string, any>; job_id?:string|null; error?:{code?:string;message?:string}|null};
  type StorageScanProfile = {profile:string; ready:boolean; error_code?:string; checked_at?:string};

  let provider = $state<'telegram'|'rclone'|'transfer'|'rclone-config'>('telegram');
  let folderId = $state<number|null>(null);
  let scope = $state<'current'|'global'|'recent'|'trash'>('current');
  let query = $state('');
  let sort = $state('name');
  let order = $state('asc');
  let view = $state<'list'|'grid'>('grid');
  let data = $state<BrowserResponse>({current_folder:null,breadcrumbs:[],folders:[],items:[],total_folders:0,total_items:0});
  type TelegramExplorerRecord =
    | { kind: 'folder'; folder: FolderEntry }
    | { kind: 'item'; item: Item };
  let folderOptions = $state<FolderEntry[]>([]);
  let loading = $state(false);
  let message = $state('');
  let createOpen = $state(false);
  let uploadOpen = $state(false);
  let downloadOpen = $state(false);
  let moveOpen = $state(false);
  let editItem = $state<Item|null>(null);
  let editFolder = $state<FolderEntry|null>(null);
  let editRcloneEntry = $state<RcloneEntry|null>(null);
  let detail = $state<Item|null>(null);
  let detailPanel = $state<HTMLElement | undefined>(undefined);
  let detailCloseButton = $state<HTMLButtonElement | undefined>(undefined);
  let detailTrigger: HTMLElement | null = null;
  let confirmAction = $state<'trash'|'purge'|null>(null);
  let newFolderName = $state('');
  let destinationId = $state<number|null>(null);
  let workspaceFolders = $state<string[]>([]);
  let downloadDestinationFolders = $state<string[]>([]);
  let downloadProfile = $state('');
  let publishPublicLinks = $state(false);
  let downloadSubmitting = $state(false);
  let downloadJobWorkers = $state<Record<string,string>>({});
  let publicLinks = $state<PublicDownloadLink[]>([]);
  let publicLinksLoading = $state(false);
  let linkToRevoke = $state<PublicDownloadLink|null>(null);
  let revokeSubmitting = $state(false);
  let keywords = $state('');
  let rcloneRemotes = $state<RcloneRemote[]>([]);
  let rcloneRemotesLoading = $state(false);
  let selectedRcloneRemote = $state('');
  let rcloneRemotesGeneration = 0;
  let rclonePath = $state('');
  let rcloneView = $state<'active'|'trash'>('active');
  let rcloneConfirmAction = $state<'copy'|'move'|'trash'|'restore'|'purge'|null>(null);
  let rcloneManageConfirmed = $state(false);
  let rclonePurgeConfirmation = $state('');
  let rcloneManageSubmitting = $state(false);
  let remoteTarget = $state('');
  let remoteTargetSelected = $state(false);
  let remoteQuery = $state('');
  let remoteSort = $state('name');
  let remoteOrder = $state('asc');
  let remoteOffset = $state(0);
  let remoteLoading = $state(false);
  let rcloneMutationSubmitting = $state(false);
  let remoteSummaryLoading = $state(false);
  let remoteSummaryReady = $state(false);
  let remoteSummaryFailed = $state(false);
  let remoteGeneration = 0;
  let remoteSummaryGeneration = 0;
  let remoteSummaries = $state<Record<string, RcloneSummary>>({});
  let remoteData = $state<RcloneBrowserResponse>({path:'',breadcrumbs:[],items:[],total:0,limit:100,offset:0});
  let transferMode = $state<'copy'|'move'>('copy');
  let confirmMove = $state(false);
  let displayName = $state('');
  let editKeywords = $state('');
  let worker = $state('');
  let syncProfile = $state('');
  let syncJobId = $state('');
  let syncSubmitting = $state(false);
  let storageScanOperationId = $state('');
  let storageScanWorker = $state('');
  let storageScanStatus = $state('idle');
  let storageScanMessage = $state('');
  let storageScanError = $state('');
  let storageScanProfiles = $state<StorageScanProfile[]>([]);
  let storageScanTimer: ReturnType<typeof setTimeout> | undefined;
  let storageScanGeneration = 0;
  let storageScanRequestActive = false;

  function toExplorerSortMode(field: string, dir: string): ExplorerSortMode {
    const desc = dir === 'desc';
    if (field === 'size') return desc ? 'size_desc' : 'size_asc';
    if (field === 'type') return desc ? 'type_desc' : 'type_asc';
    if (field === 'updated_at') return desc ? 'modified_desc' : 'modified_asc';
    return desc ? 'name_desc' : 'name_asc';
  }

  function rcloneEntryId(entry: RcloneEntry): string {
    return entry.id ? `${entry.path}::${entry.id}` : entry.path;
  }

  const telegramExplorerEntries = $derived<ExplorerEntry<TelegramExplorerRecord>[]>([
    ...data.folders.map((folder): ExplorerEntry<TelegramExplorerRecord> => ({
      id: `folder:${folder.id}`,
      name: folder.name,
      kind: 'folder',
      size: typeof folder.size_bytes === 'number' ? folder.size_bytes : null,
      sizeKnown: folder.size_complete === true ? true : folder.size_complete === false ? false : undefined,
      sizeIncomplete: folder.size_complete === false,
      modifiedAt: folder.updated_at || null,
      type: 'folder',
      selectable: true,
      searchText: folder.path || '',
      raw: { kind: 'folder', folder },
    })),
    ...data.items.map((item): ExplorerEntry<TelegramExplorerRecord> => ({
      id: `item:${item.id}`,
      name: item.display_name,
      kind: 'file',
      size: typeof item.file_size === 'number' ? item.file_size : null,
      sizeKnown: typeof item.file_size === 'number',
      modifiedAt: item.updated_at || item.uploaded_at || null,
      type: item.mime_type || null,
      selectable: true,
      searchText: [item.original_name, item.keywords, item.folder].filter(Boolean).join(' '),
      raw: { kind: 'item', item },
    })),
  ]);

  const telegramSelection = createExplorerSelection<TelegramExplorerRecord>(
    () => telegramExplorerEntries,
    {
      initialPageSize: 10,
      retainOffscreen: true,
      initialSortMode: 'name_asc',
      foldersFirst: true,
      formatBytes: (bytes) => formatBytes(bytes),
    }
  );

  const rcloneExplorerEntries = $derived<ExplorerEntry<RcloneEntry>[]>(
    remoteData.items.map((entry): ExplorerEntry<RcloneEntry> => {
      if (entry.is_dir) {
        if (rcloneView === 'active') {
          const summary = remoteSummaries[entry.path];
          const size = summary
            ? summary.size_bytes
            : remoteSummaryReady
              ? 0
              : null;
          const sizeKnown = summary
            ? summary.size_complete === true
            : remoteSummaryReady;
          const sizeIncomplete = summary ? summary.size_complete === false : false;
          return {
            id: rcloneEntryId(entry),
            name: entry.name,
            kind: 'folder',
            size,
            sizeKnown,
            sizeIncomplete,
            modifiedAt: entry.updated_at || null,
            type: 'folder',
            selectable: !entry.ambiguous,
            searchText: entry.path || '',
            raw: entry,
          };
        }
        const trashSize = typeof entry.size_bytes === 'number'
          ? entry.size_bytes
          : (typeof entry.size === 'number' && entry.size > 0 ? entry.size : null);
        return {
          id: rcloneEntryId(entry),
          name: entry.name,
          kind: 'folder',
          size: trashSize,
          sizeKnown: entry.size_complete === true,
          sizeIncomplete: entry.size_complete === false,
          modifiedAt: entry.updated_at || null,
          type: 'folder',
          selectable: !entry.ambiguous,
          searchText: entry.path || '',
          raw: entry,
        };
      }
      return {
        id: rcloneEntryId(entry),
        name: entry.name,
        kind: 'file',
        size: typeof entry.size === 'number' ? entry.size : null,
        sizeKnown: typeof entry.size === 'number',
        sizeIncomplete: false,
        modifiedAt: entry.updated_at || null,
        type: null,
        selectable: !entry.ambiguous,
        searchText: entry.path || '',
        raw: entry,
      };
    })
  );

  const rcloneSelection = createExplorerSelection<RcloneEntry>(
    () => rcloneExplorerEntries,
    {
      initialPageSize: 10,
      retainOffscreen: true,
      initialSortMode: 'name_asc',
      foldersFirst: true,
      formatBytes: (bytes) => formatBytes(bytes),
    }
  );

  const selectedFolders = $derived(
    telegramSelection.selectedEntries
      .filter((entry) => entry.raw?.kind === 'folder')
      .map((entry) => (entry.raw as { kind: 'folder'; folder: FolderEntry }).folder.id)
  );
  const selectedItems = $derived(
    telegramSelection.selectedEntries
      .filter((entry) => entry.raw?.kind === 'item')
      .map((entry) => (entry.raw as { kind: 'item'; item: Item }).item.id)
  );
  const selectedRclone = $derived(
    rcloneSelection.selectedEntries
      .map((entry) => entry.raw)
      .filter((entry): entry is RcloneEntry => Boolean(entry))
  );
  const selectionCount = $derived(telegramSelection.selectedCount);
  const activeSelectionCount = $derived(provider === 'telegram' ? selectionCount : selectedRclone.length);

  function stopActiveDragSelect() {
    telegramSelection.stopDragSelect();
    rcloneSelection.stopDragSelect();
  }
  const storageReadiness = $derived(
    runtimeReadinessForWorker(session.runtimeReadiness, worker, 'storage')
  );
  const storageReadinessCells = $derived(
    session.runtimeReadiness.cells.filter((cell) =>
      cell.worker === worker && cell.runtime === 'storage'
    )
  );
  const storageReadinessCellViews = $derived(
    storageReadinessCells.map((cell) => {
      const pair = runtimeReadinessFor(session.runtimeReadiness, cell.profile, cell.worker, 'storage');
      const tone = pair.status === 'ready'
        ? 'font-bold text-emerald-600'
        : pair.status === 'offline' || pair.status === 'not_ready'
          ? 'font-bold text-rose-600'
          : 'muted font-bold';
      const label = pair.status === 'ready'
        ? 'Scan: siap'
        : pair.status === 'not_ready'
          ? `Scan: tidak siap · ${pair.reason_code}`
          : pair.status === 'offline'
            ? 'Scan: worker offline'
            : pair.status === 'disabled'
              ? 'Worker nonaktif'
              : 'Belum di-scan';
      return { key: `${cell.worker}:${cell.profile}:${cell.runtime}`, profile: cell.profile, worker: cell.worker, tone, label };
    })
  );
  const workerAdmissionEnabled = $derived(
    session.workers.some((item) => item.name === worker && item.enabled !== false)
  );
  const storageWorkerAvailable = $derived(workerAdmissionEnabled);
  const storageSyncProfiles = $derived(session.current.profiles);
  const rcloneReadiness = $derived(runtimeReadinessFor(session.runtimeReadiness, null, worker, 'rclone_storage'));
  const rcloneWorkerAvailable = $derived(workerAdmissionEnabled);
  const selectedRcloneRemoteInfo = $derived(rcloneRemotes.find((item) => item.name === selectedRcloneRemote) || null);
  const workerPublicUrl = $derived(session.workers.find((item) => item.name === worker)?.public_url || '');
  const downloadProfiles = $derived(workerAdmissionEnabled ? session.current.profiles : []);
  const downloadReadiness = $derived(
    runtimeReadinessFor(session.runtimeReadiness, downloadProfile || null, worker, 'download')
  );
  const storageReadinessStyle = $derived(
    storageReadiness.status === 'ready'
      ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-200'
      : storageReadiness.status === 'offline' || storageReadiness.status === 'not_ready'
        ? 'bg-rose-100 text-rose-700 dark:bg-rose-950 dark:text-rose-200'
        : 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-200'
  );
  const isTrash = $derived(scope === 'trash');
  const currentName = $derived(data.current_folder?.name || (scope === 'trash' ? 'Recycle Bin' : scope === 'recent' ? 'Recent' : scope === 'global' ? 'All Files' : 'My Drive'));

  function openDetail(item: Item, trigger: HTMLElement) {
    detailTrigger = trigger;
    detail = item;
    void tick().then(() => detailCloseButton?.focus());
  }
  function closeDetail() {
    const trigger = detailTrigger;
    detail = null;
    void tick().then(() => {
      if (trigger?.isConnected) trigger.focus();
      detailTrigger = null;
    });
  }
  function handleDetailKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      event.preventDefault();
      closeDetail();
      return;
    }
    if (event.key !== 'Tab' || !detailPanel) return;

    const focusable = Array.from(detailPanel.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )).filter((element) => element.getAttribute('aria-hidden') !== 'true');
    if (!focusable.length) {
      event.preventDefault();
      detailPanel.focus();
      return;
    }

    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    const active = document.activeElement;
    if (event.shiftKey && (active === first || active === detailPanel || !detailPanel.contains(active))) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (active === last || active === detailPanel || !detailPanel.contains(active))) {
      event.preventDefault();
      first.focus();
    }
  }

  function urlFolder() {
    const value = new URLSearchParams(location.search).get('folder');
    return value && value !== 'root' ? Number(value) : null;
  }
  function updateUrl() {
    if (embedded) return;
    const params = new URLSearchParams(location.search);
    if (scope === 'current' && folderId !== null) params.set('folder', String(folderId));
    else params.delete('folder');
    history.replaceState({}, '', `${location.pathname}${params.size ? `?${params}` : ''}`);
  }
  async function load() {
    loading = true;
    try {
      const baseParams = {
        folder_id: folderId === null ? 'root' : String(folderId), scope, q: query,
        sort, order, limit: '100'
      };
      let merged = await api<BrowserResponse>(`/storage/browser?${new URLSearchParams({...baseParams, offset: '0'})}`);
      const seenFolders = new Set(merged.folders.map((f) => f.id));
      const seenItems = new Set(merged.items.map((i) => i.id));
      for (let offset = 100, guard = 0; guard < 200; offset += 100, guard += 1) {
        const loaded = merged.folders.length + merged.items.length;
        const total = Number(merged.total_items ?? 0) + Number(merged.total_folders ?? 0);
        if (!total || loaded >= total) break;
        const next = await api<BrowserResponse>(`/storage/browser?${new URLSearchParams({...baseParams, offset: String(offset)})}`);
        const newFolders = next.folders.filter((f) => !seenFolders.has(f.id));
        const newItems = next.items.filter((i) => !seenItems.has(i.id));
        if (!newFolders.length && !newItems.length) break;
        newFolders.forEach((f) => seenFolders.add(f.id));
        newItems.forEach((i) => seenItems.add(i.id));
        merged = {...merged, folders: [...merged.folders, ...newFolders], items: [...merged.items, ...newItems]};
      }
      data = merged;
      folderOptions = (await api<{items:FolderEntry[]}>('/storage/folders/tree')).items || [];
      message = '';
      updateUrl();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Storage tidak dapat dimuat.';
    } finally { loading = false; }
  }
  async function syncTelegramCatalog() {
    if (!worker || !storageSyncProfiles.includes(syncProfile) || syncSubmitting) return;
    syncSubmitting = true;
    message = '';
    try {
      const job = await post<{id:string}>('/storage/sync', {worker, profile:syncProfile});
      syncJobId = job.id;
      message = `Sinkronisasi channel Telegram masuk antrean untuk profil ${syncProfile}.`;
      onJobSubmitted?.({ message });
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Sinkronisasi Storage gagal dibuat.';
    } finally {
      syncSubmitting = false;
    }
  }
  function stopStorageScanPolling() {
    if (storageScanTimer !== undefined) clearTimeout(storageScanTimer);
    storageScanTimer = undefined;
    storageScanRequestActive = false;
  }
  function scheduleStorageScanPolling(operationId:string, selectedWorker:string, generation:number) {
    if (storageScanTimer !== undefined) clearTimeout(storageScanTimer);
    storageScanTimer = setTimeout(() => void refreshStorageScan(operationId, selectedWorker, generation), 900);
  }
  async function refreshStorageScan(operationId:string, selectedWorker:string, generation:number) {
    if (storageScanRequestActive) {
      scheduleStorageScanPolling(operationId, selectedWorker, generation);
      return;
    }
    storageScanRequestActive = true;
    try {
      const operation = await api<StorageScanOperation>(`/operations/${encodeURIComponent(operationId)}`);
      if (generation !== storageScanGeneration) return;
      storageScanStatus = operation.status;
      storageScanOperationId = operation.operation_id;
      const overall = operation.progress?.overall && typeof operation.progress.overall === 'object'
        ? operation.progress.overall as Record<string, unknown> : {};
      const current = Number(overall.current || 0);
      const total = Number(overall.total || 0);
      storageScanMessage = total
        ? `${operation.progress?.message || operation.phase}: ${current}/${total} profil`
        : String(operation.progress?.message || operation.phase || 'Memeriksa profil worker…');
      if (['succeeded','failed','cancelled'].includes(operation.status)) {
        if (operation.status === 'succeeded') {
          const result = await api<{profiles?:StorageScanProfile[]}>(`/tdl-access/verification?purpose=storage&worker=${encodeURIComponent(selectedWorker)}`);
          if (generation !== storageScanGeneration) return;
          storageScanProfiles = Array.isArray(result.profiles) ? result.profiles : [];
          storageScanError = '';
          storageScanMessage = `Pemeriksaan selesai: ${storageScanProfiles.filter((item)=>item.ready).length}/${storageScanProfiles.length} profil dapat mengirim ke Storage.`;
          void session.refreshProfileCatalog();
        } else {
          storageScanError = operation.error?.message || `Pemeriksaan berakhir dengan status ${operation.status}.`;
        }
        stopStorageScanPolling();
      } else {
        scheduleStorageScanPolling(operationId, selectedWorker, generation);
      }
    } catch (cause) {
      if (generation === storageScanGeneration) {
        storageScanError = cause instanceof Error ? cause.message : 'Progress scan Storage tidak dapat dimuat.';
        scheduleStorageScanPolling(operationId, selectedWorker, generation);
      }
    } finally {
      storageScanRequestActive = false;
    }
  }
  async function scanStorageWorker() {
    if (!worker || !storageWorkerAvailable || storageScanStatus === 'queued' || storageScanStatus === 'running') return;
    stopStorageScanPolling();
    const selectedWorker = worker;
    const generation = ++storageScanGeneration;
    storageScanWorker = selectedWorker;
    storageScanStatus = 'queued';
    storageScanProfiles = [];
    storageScanError = '';
    storageScanMessage = 'Menyiapkan pemeriksaan profil Storage…';
    try {
      const key = globalThis.crypto?.randomUUID?.() || `storage-${Date.now()}-${Math.random().toString(16).slice(2)}`;
      const operation = await api<StorageScanOperation>('/tdl-access/verification', {
        method: 'POST',
        headers: {'Idempotency-Key': key},
        body: JSON.stringify({purpose:'storage',worker:selectedWorker})
      });
      if (generation !== storageScanGeneration) return;
      storageScanOperationId = operation.operation_id;
      storageScanStatus = operation.status;
      if (['succeeded','failed','cancelled'].includes(operation.status)) {
        await refreshStorageScan(operation.operation_id, selectedWorker, generation);
      } else {
        storageScanMessage = 'Scan worker berjalan; menguji profil satu per satu…';
        scheduleStorageScanPolling(operation.operation_id, selectedWorker, generation);
      }
    } catch (cause) {
      if (generation === storageScanGeneration) {
        storageScanStatus = 'failed';
        storageScanError = cause instanceof Error ? cause.message : 'Scan Storage gagal dimulai.';
      }
    }
  }
  async function handleJobFinished(event: Event) {
    void session.refreshProfileCatalog();
    const finishedIds = (event as CustomEvent<{jobIds?:string[]}>).detail?.jobIds || [];
    const finishedDownloads = finishedIds.filter((id) => Boolean(downloadJobWorkers[id]));
    if (finishedDownloads.length) {
      const workersToRefresh = new Set(finishedDownloads.map((id) => downloadJobWorkers[id]));
      const summaries = await Promise.all(finishedDownloads.map(async (id) => {
        try {
          const job = await api<{status:string; result?:{value?:{succeeded?:number;failed?:number;cancelled_items?:number;public_links_failed?:number}}; error?:{message?:string}}>(`/jobs/${encodeURIComponent(id)}`);
          const result = job.result?.value;
          return `Unduhan ${job.status}: ${result?.succeeded ?? 0} berhasil, ${result?.failed ?? 0} gagal, ${result?.cancelled_items ?? 0} dibatalkan. Link gagal: ${result?.public_links_failed ?? 0}.${job.error?.message ? ` ${job.error.message}` : ''}`;
        } catch (cause) {
          return cause instanceof Error ? cause.message : `Hasil unduhan ${id.slice(0, 8)} tidak dapat dimuat.`;
        } finally {
          delete downloadJobWorkers[id];
        }
      }));
      if (workersToRefresh.has(worker)) await loadPublicLinks(worker);
      message = summaries.join(' ');
    }
    if (!syncJobId || !finishedIds.includes(syncJobId)) return;
    const finishedJobId = syncJobId;
    try {
      const job = await api<{status:string; result?:Record<string, any>; error?:{message?:string}}>(`/jobs/${encodeURIComponent(finishedJobId)}`);
      if (job.status === 'succeeded') {
        await load();
        const catalog = job.result?.value?.catalog;
        if (catalog) {
          const historyComplete = job.result?.value?.history_complete === true;
          message = `Sinkronisasi selesai: ${catalog.recovered || 0} dipulihkan, ${catalog.updated || 0} diperbarui, ${catalog.restored || 0} dari Trash dipulihkan, ${catalog.deleted || 0} dihapus, ${catalog.deletion_held || 0} penghapusan ditahan. ${historyComplete ? 'Riwayat lengkap.' : 'Riwayat belum terbukti lengkap; item yang tidak ditemukan dipertahankan.'}`;
        } else {
          message = 'Sinkronisasi katalog Telegram selesai.';
        }
      } else {
        message = job.error?.message || `Sinkronisasi berakhir dengan status ${job.status}.`;
      }
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Hasil sinkronisasi tidak dapat dimuat.';
    }
  }
  function openFolder(id:number|null) {
    folderId = id;
    scope = 'current';
    query = '';
    telegramSelection.setSizeFilter('all');
    telegramSelection.resetForFolderChange({ clearQuery: true });
    void load();
  }
  function chooseScope(next:typeof scope) {
    scope = next;
    folderId = null;
    query = '';
    telegramSelection.setSizeFilter('all');
    telegramSelection.resetForFolderChange({ clearQuery: true });
    void load();
  }
  function clearSelection() { telegramSelection.clearSelection(); }
  function clearRcloneSelection() { rcloneSelection.clearSelection(); }
  function emptyTrash() {
    telegramSelection.setSelectedIds(telegramSelection.selectableIds);
    confirmAction='purge';
  }
  async function createFolder() {
    if (provider === 'rclone') {
      if (!worker || !newFolderName.trim()) return;
      await submitRcloneMutation('create_folder', rclonePath, newFolderName);
      createOpen=false; newFolderName='';
      return;
    }
    await post('/storage/folders', {name:newFolderName,parent_id:folderId});
    createOpen=false; newFolderName=''; await load();
  }
  async function renameFolder() {
    if (!editFolder) return;
    await patch(`/storage/folders/${editFolder.id}`, {name:newFolderName});
    editFolder=null; newFolderName=''; await load();
  }
  function beginRcloneRename(entry:RcloneEntry) {
    editRcloneEntry=entry;
    newFolderName=entry.name;
  }
  async function renameRcloneEntry() {
    if (!editRcloneEntry || !newFolderName.trim()) return;
    await submitRcloneMutation('rename', editRcloneEntry.path, newFolderName);
    editRcloneEntry=null; newFolderName='';
  }
  async function submitRcloneMutation(action:'create_folder'|'rename', path:string, name:string) {
    if (!worker || rcloneMutationSubmitting) return;
    rcloneMutationSubmitting=true;
    try {
      const result=await post<{path:string}>('/storage/rclone/actions', {
        worker,
        ...(selectedRcloneRemote ? { remote: selectedRcloneRemote } : {}),
        action, path, name:name.trim()
      });
      await loadRclone({refreshSummaries:true});
      message=action==='create_folder'
        ? 'Folder rclone dibuat: '+result.path
        : 'Rename rclone berhasil: '+result.path;
    } catch (cause) {
      message=cause instanceof Error?cause.message:'Operasi rclone gagal.';
    } finally {
      rcloneMutationSubmitting=false;
    }
  }
  function openRcloneTrash() {
    rcloneView='trash';
    remoteOffset=0;
    remoteQuery='';
    rcloneSelection.setSizeFilter('all');
    rcloneSelection.resetForFolderChange({ clearQuery: true });
    void loadRclone();
  }
  function openRcloneActive() {
    rcloneView='active';
    remoteOffset=0;
    remoteQuery='';
    rcloneSelection.setSizeFilter('all');
    rcloneSelection.resetForFolderChange({ clearQuery: true });
    void loadRclone({refreshSummaries:true});
  }
  function requestRcloneManage(action:'copy'|'move'|'trash'|'restore'|'purge') {
    if (!selectedRclone.length || !worker) return;
    rcloneManageConfirmed=false;
    rclonePurgeConfirmation='';
    rcloneConfirmAction=action;
  }
  async function confirmRcloneManage() {
    if (!rcloneConfirmAction || !worker || !selectedRclone.length || rcloneManageSubmitting) return;
    const action=rcloneConfirmAction;
    if (action==='move'&&!rcloneManageConfirmed) return;
    if (action==='purge'&&rclonePurgeConfirmation!=='HAPUS') return;
    rcloneManageSubmitting=true;
    try {
      const job=await post<{id:string}>('/storage/rclone/jobs', {
        worker,
        ...(selectedRcloneRemote ? { remote: selectedRcloneRemote } : {}),
        action,
        sources:selectedRclone.map(({path,is_dir,id})=>({path,is_dir,...(id?{id}:{})})),
        destination_path:['copy','move'].includes(action)?rclonePath:'',
        trashed:rcloneView==='trash' && ['restore','purge'].includes(action),
        confirmed:action==='purge'
      });
      rcloneConfirmAction=null;
      clearRcloneSelection();
      message=`Operasi rclone ${action} masuk Activity sebagai job ${job.id.slice(0,8)}.`;
      window.dispatchEvent(new CustomEvent('tme3:data-mutated'));
      await loadRclone({refreshSummaries:rcloneView==='active'});
    } catch (cause) {
      message=cause instanceof Error?cause.message:'Operasi rclone tidak dapat dibuat.';
    } finally {
      rcloneManageSubmitting=false;
    }
  }
  async function saveItem() {
    if (!editItem) return;
    await patch(`/storage/items/${editItem.id}`, {display_name:displayName,keywords:editKeywords});
    editItem=null; await load();
  }
  async function moveSelection() {
    await post('/storage/actions/move', {
      item_ids:selectedItems,folder_ids:selectedFolders,destination_folder_id:destinationId
    });
    moveOpen=false; clearSelection(); await load();
  }
  async function trashOrPurge() {
    if (confirmAction === 'purge') {
      await post('/storage/actions/purge', {item_ids:selectedItems,folder_ids:selectedFolders});
    } else {
      await post('/storage/actions/trash', {item_ids:selectedItems,folder_ids:selectedFolders});
    }
    confirmAction=null; clearSelection(); await load();
  }
  async function restoreSelection() {
    await post('/storage/actions/restore', {item_ids:selectedItems,folder_ids:selectedFolders});
    clearSelection(); await load();
  }
  async function upload() {
    if (!workspaceFolders[0]) return;
    if (!worker || !workerAdmissionEnabled) {
      message = 'Pilih worker aktif untuk menjalankan upload.';
      return;
    }
    if (provider === 'rclone' && transferMode === 'move' && !confirmMove) return;
    const selectedTransferMode=transferMode;
    await post('/storage/uploads', {
      folder_path:workspaceFolders[0], destination_folder_id:provider==='telegram'?destinationId:null,
      provider,
      ...(provider==='rclone' && selectedRcloneRemote ? { rclone_remote: selectedRcloneRemote } : {}),
      rclone_path:provider==='rclone'?remoteTarget:'', transfer_mode:transferMode,
      preserve_structure:true, keywords, worker, move_confirmed:transferMode==='move'&&confirmMove
    });
    uploadOpen=false; workspaceFolders=[]; keywords=''; transferMode='copy'; confirmMove=false;
    message=`Upload ${provider==='telegram'?'Telegram':'rclone'} masuk antrean sebagai ${selectedTransferMode}. Struktur subfolder akan dipertahankan.`;
    onJobSubmitted?.({ message });
  }
  function startDownload() {
    if (provider === 'telegram') downloadProfile = downloadProfiles[0] || '';
    downloadDestinationFolders = [];
    publishPublicLinks = false;
    downloadOpen = true;
  }
  async function downloadSelection() {
    const destinationPath = downloadDestinationFolders[0];
    if (!worker || !destinationPath || downloadSubmitting) return;
    if (!workerAdmissionEnabled) {
      message = 'Pilih worker aktif untuk menjalankan download.';
      return;
    }
    if (provider === 'telegram' && (!downloadProfile || !downloadProfiles.includes(downloadProfile))) {
      message = 'Pilih profil yang dapat Anda gunakan untuk mencoba download.';
      return;
    }
    if (provider === 'rclone' && !selectedRclone.length) {
      message = 'Pilih file atau folder rclone.';
      return;
    }
    downloadSubmitting = true;
    try {
      const body = provider === 'telegram'
        ? {provider, worker, profile:downloadProfile, item_ids:selectedItems, folder_ids:selectedFolders, destination_path:destinationPath, publish_public_links:publishPublicLinks}
        : {provider, worker, ...(selectedRcloneRemote ? { rclone_remote: selectedRcloneRemote } : {}), rclone_sources:selectedRclone.map(({path,is_dir,size})=>({path,is_dir,size})), destination_path:destinationPath, publish_public_links:publishPublicLinks};
      const job = await post<{id:string}>('/storage/downloads', body);
      downloadJobWorkers = {...downloadJobWorkers, [job.id]:worker};
      downloadOpen = false;
      downloadDestinationFolders = [];
      clearSelection();
      clearRcloneSelection();
      message = `Unduhan masuk antrean pada worker ${worker}. Progress per file tersedia di bawah.`;
      onJobSubmitted?.({ message: `Unduhan Storage masuk antrean pada worker ${worker}.` });
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Unduhan Storage gagal dibuat.';
    } finally {
      downloadSubmitting = false;
    }
  }
  async function loadPublicLinks(selectedWorker = worker) {
    if (!selectedWorker) { publicLinks = []; return; }
    publicLinksLoading = true;
    try {
      const result = await api<{items:PublicDownloadLink[]}>(`/storage/download-links?worker=${encodeURIComponent(selectedWorker)}`);
      if (worker === selectedWorker) publicLinks = Array.isArray(result.items) ? result.items : [];
    } catch (cause) {
      if (worker === selectedWorker) {
        publicLinks = [];
        message = cause instanceof Error ? cause.message : 'Daftar link publik tidak dapat dimuat.';
      }
    } finally { publicLinksLoading = false; }
  }
  async function copyPublicLink(link:PublicDownloadLink) {
    await navigator.clipboard.writeText(link.url);
    message = `Link ${link.file_name} disalin.`;
  }
  async function revokePublicLink() {
    if (!linkToRevoke || revokeSubmitting) return;
    revokeSubmitting = true;
    try {
      const link = linkToRevoke;
      const result = await post<{cleanup_status:string}>(`/storage/download-links/${encodeURIComponent(link.id)}/revoke?worker=${encodeURIComponent(link.worker)}`, {confirmed:true});
      linkToRevoke = null;
      await loadPublicLinks(worker);
      message = result.cleanup_status === 'deleted' || result.cleanup_status === 'already_missing'
        ? 'Link dicabut dan file worker dihapus.'
        : `Link dicabut; penghapusan file worker berstatus ${result.cleanup_status}.`;
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Link publik tidak dapat dicabut.';
    } finally { revokeSubmitting = false; }
  }
  async function loadRcloneRemotes(selectedWorker = worker) {
    if (!selectedWorker || provider !== 'rclone' || !rcloneWorkerAvailable) {
      rcloneRemotesLoading = false;
      return;
    }
    const request = ++rcloneRemotesGeneration;
    rcloneRemotesLoading = true;
    try {
      const response = await api<{worker?:string; default_remote?:string; items?:RcloneRemote[]}>(
        `/storage/rclone/remotes?worker=${encodeURIComponent(selectedWorker)}`
      );
      if (request !== rcloneRemotesGeneration || provider !== 'rclone' || worker !== selectedWorker) return;
      const items = Array.isArray(response.items) ? response.items : [];
      rcloneRemotes = items;
      if (!items.some((item) => item.name === selectedRcloneRemote)) {
        const defaultName = String(response.default_remote || '');
        selectedRcloneRemote = items.some((item) => item.name === defaultName)
          ? defaultName
          : (items[0]?.name || '');
      }
    } catch {
      if (request !== rcloneRemotesGeneration || worker !== selectedWorker) return;
      rcloneRemotes = [];
      selectedRcloneRemote = '';
    } finally {
      if (request === rcloneRemotesGeneration) rcloneRemotesLoading = false;
    }
    if (request === rcloneRemotesGeneration && provider === 'rclone' && worker === selectedWorker && rcloneWorkerAvailable) {
      await loadRclone({refreshSummaries:true});
    }
  }
  function selectRcloneRemote(next: string) {
    if (next === selectedRcloneRemote) return;
    selectedRcloneRemote = next;
    remoteGeneration++;
    remoteSummaryGeneration++;
    remoteSummaries = {};
    remoteSummaryLoading = false;
    remoteSummaryFailed = false;
    remoteSummaryReady = false;
    rclonePath = '';
    rcloneView = 'active';
    remoteOffset = 0;
    remoteQuery = '';
    remoteTarget = '';
    remoteTargetSelected = uploadOpen;
    rcloneSelection.setSizeFilter('all');
    rcloneSelection.resetForFolderChange({ clearQuery: true });
    remoteData = {path:'',breadcrumbs:[],items:[],total:0,limit:100,offset:0};
    void loadRclone({refreshSummaries:true});
  }
  async function loadRclone({refreshSummaries=false}:{refreshSummaries?:boolean}={}) {
    if (!worker || provider !== 'rclone' || !rcloneWorkerAvailable) return;
    const request=++remoteGeneration;
    const selectedWorker=worker;
    const selectedRemote=selectedRcloneRemote;
    const selectedPath=rclonePath;
    const selectedView=rcloneView;
    remoteLoading=true;
    try {
      if (selectedView==='trash') {
        const params=new URLSearchParams({worker:selectedWorker,limit:'100',offset:String(remoteOffset)});
        if (selectedRemote) params.set('remote', selectedRemote);
        const response=await api<{supported:boolean;permanent_delete_supported?:boolean;items:RcloneEntry[];total:number;limit:number;offset:number}>(`/storage/rclone/trash?${params}`);
        if (request!==remoteGeneration || provider!=='rclone' || worker!==selectedWorker || selectedRcloneRemote!==selectedRemote || rcloneView!==selectedView) return;
        remoteData={path:'',breadcrumbs:[],items:response.items||[],total:response.total||0,limit:response.limit||100,offset:response.offset||0,trash_supported:response.supported,permanent_delete_supported:response.permanent_delete_supported};
        remoteSummaries={};
        message=response.supported?'':response.permanent_delete_supported
          ?'Trash remote tidak dapat dikelola dari sini; penghapusan permanen tersedia sebagai tindakan terpisah.'
          :'Trash remote tidak dapat dikelola dari sini dan semantik hapus permanen backend belum dapat dipastikan.';
        return;
      }
      const params=new URLSearchParams({worker:selectedWorker,path:selectedPath,q:remoteQuery,sort:remoteSort,order:remoteOrder,limit:'100',offset:String(remoteOffset)});
      if (selectedRemote) params.set('remote', selectedRemote);
      const response=await api<RcloneBrowserResponse>(`/storage/rclone/browser?${params}`);
      if (request!==remoteGeneration || provider!=='rclone' || worker!==selectedWorker || selectedRcloneRemote!==selectedRemote || rclonePath!==selectedPath || rcloneView!==selectedView) return;
      remoteData=response;
      message='';
      const remoteType = (rcloneRemotes.find((item) => item.name === selectedRemote)?.type || '').toLowerCase();
      if (refreshSummaries && remoteType !== 'ftp') void loadRcloneSummaries(selectedWorker, selectedPath, selectedRemote);
    } catch (cause) { message=cause instanceof Error?cause.message:'Remote rclone tidak dapat dimuat.'; }
    finally { if (request===remoteGeneration) remoteLoading=false; }
  }
  async function loadRcloneSummaries(selectedWorker:string, selectedPath:string, selectedRemote = selectedRcloneRemote) {
    const request=++remoteSummaryGeneration;
    remoteSummaries={};
    remoteSummaryFailed=false;
    remoteSummaryReady=false;
    remoteSummaryLoading=true;
    try {
      const params=new URLSearchParams({worker:selectedWorker,path:selectedPath});
      if (selectedRemote) params.set('remote', selectedRemote);
      const response=await api<{summaries:RcloneSummary[]}>(`/storage/rclone/folder-summaries?${params}`);
      if (request!==remoteSummaryGeneration || provider!=='rclone' || worker!==selectedWorker || selectedRcloneRemote!==selectedRemote || rclonePath!==selectedPath) return;
      remoteSummaries=Object.fromEntries((response.summaries||[]).map((item)=>[item.path,item]));
      remoteSummaryReady=true;
    } catch {
      if (request===remoteSummaryGeneration) remoteSummaryFailed=true;
    } finally {
      if (request===remoteSummaryGeneration) remoteSummaryLoading=false;
    }
  }
  function setProvider(next:'telegram'|'rclone'|'transfer'|'rclone-config') {
    provider=next;
    rcloneRemotesGeneration++;
    rcloneRemotes=[];
    selectedRcloneRemote='';
    remoteGeneration++;
    remoteSummaryGeneration++;
    remoteSummaries={};
    remoteSummaryLoading=false;
    remoteSummaryFailed=false;
    remoteSummaryReady=false;
    query='';
    remoteQuery='';
    telegramSelection.setSizeFilter('all');
    rcloneSelection.setSizeFilter('all');
    telegramSelection.resetForFolderChange({ clearQuery: true });
    rcloneSelection.resetForFolderChange({ clearQuery: true });
    if (next==='rclone') { rclonePath=''; rcloneView='active'; remoteOffset=0; remoteTarget=''; remoteTargetSelected=false; }
    else if (next==='telegram') void load();
  }
  function handleWorkerChange() {
    storageScanGeneration++;
    stopStorageScanPolling();
    storageScanOperationId='';
    storageScanWorker='';
    storageScanStatus='idle';
    storageScanMessage='';
    storageScanError='';
    storageScanProfiles=[];
    rcloneRemotes=[];
    selectedRcloneRemote='';
    remoteGeneration++;
    remoteSummaryGeneration++;
    remoteSummaries={};
    remoteSummaryLoading=false;
    remoteSummaryFailed=false;
    remoteSummaryReady=false;
    rclonePath=''; rcloneView='active'; remoteOffset=0; remoteQuery=''; remoteTarget=''; remoteTargetSelected=false;
    rcloneSelection.setSizeFilter('all');
    rcloneSelection.resetForFolderChange({ clearQuery: true });
    publicLinks=[];
    remoteData={path:'',breadcrumbs:[],items:[],total:0,limit:100,offset:0};
    if (provider !== 'rclone' || !rcloneWorkerAvailable) {
      rcloneRemotesGeneration++;
      rcloneRemotesLoading = false;
    }
  }
  function openRemoteFolder(path:string) {
    rcloneView='active';
    remoteSummaryGeneration++;
    remoteSummaries={};
    remoteSummaryLoading=false;
    remoteSummaryReady=false;
    remoteSummaryFailed=false;
    rclonePath=path;
    remoteOffset=0;
    remoteQuery='';
    remoteTarget=path;
    rcloneSelection.setSizeFilter('all');
    rcloneSelection.resetForFolderChange({ clearQuery: true });
    void loadRclone({refreshSummaries:true});
  }
  async function deliver(item:Item) {
    await post(`/storage/items/${item.id}/deliveries`, {method:'telegram'});
    message=`${item.display_name} dikirim ke Telegram.`;
  }
  async function copyFileCode(item:Item) {
    const result=await api<{code:string}>(`/storage/items/${item.id}/deep-link`);
    await navigator.clipboard.writeText(result.code);
    message=`Kode ${item.display_name} disalin. Buka bot, pilih Panggil file dengan kode, lalu tempel kode tersebut.`;
  }
  function startUpload() { if (provider==='telegram') destinationId=folderId; else if (!remoteTargetSelected) {remoteTarget=rclonePath;remoteTargetSelected=true;} transferMode='copy'; confirmMove=false; uploadOpen=true; }
  function startMove() { destinationId=folderId; moveOpen=true; }
  function beginItemEdit(item:Item) {
    editItem=item; displayName=item.display_name; editKeywords=item.keywords || '';
  }
  function beginFolderEdit(folder:FolderEntry) {
    editFolder=folder; newFolderName=folder.name;
  }
  function iconFor(item:Item) {
    if (item.mime_type?.startsWith('image/')) return FileImage;
    if (item.mime_type?.startsWith('video/')) return Film;
    if (/zip|7z|rar|tar|gzip/.test(item.mime_type || item.display_name)) return FileArchive;
    if (/text|json|pdf|document/.test(item.mime_type || '')) return FileText;
    return File;
  }
  function dropOnFolder(event:DragEvent, target:number|null) {
    event.preventDefault();
    const payload=event.dataTransfer?.getData('application/x-tme3-storage');
    if (!payload) return;
    const parsed=JSON.parse(payload);
    post('/storage/actions/move', {
      item_ids:parsed.kind==='item'?[parsed.id]:[],
      folder_ids:parsed.kind==='folder'?[parsed.id]:[],
      destination_folder_id:target
    }).then(load).catch(cause => message=cause instanceof Error?cause.message:'Move gagal.');
  }
  function drag(event:DragEvent,kind:'item'|'folder',id:number) {
    event.dataTransfer?.setData('application/x-tme3-storage',JSON.stringify({kind,id}));
  }

  onMount(() => {
    const tabParam = new URLSearchParams(window.location.search).get('tab');
    if (!embedded && (tabParam === 'rclone-config' || window.location.hash === '#rclone-config')) {
      provider = 'rclone-config';
    } else if (tabParam === 'rclone') {
      provider = 'rclone';
    }
    folderId=embedded ? null : urlFolder();
    view=(localStorage.getItem('storage-view') as 'list'|'grid') || 'grid';
    sort=localStorage.getItem('storage-sort') || 'name';
    telegramSelection.setSortMode(toExplorerSortMode(sort, order));
    void session.refreshProfileCatalog();
    window.addEventListener('tme3:job-finished', handleJobFinished);
    if (provider === 'telegram') load();
    return () => {
      window.removeEventListener('tme3:job-finished', handleJobFinished);
      storageScanGeneration++;
      stopStorageScanPolling();
    };
  });
  $effect(() => {
    if (!storageSyncProfiles.includes(syncProfile)) syncProfile = storageSyncProfiles[0] || '';
  });
  $effect(() => {
    const activeProvider=provider;
    const activeWorker=worker;
    const available=rcloneWorkerAvailable;
    if (activeProvider==='rclone' && activeWorker && available) untrack(() => void loadRcloneRemotes(activeWorker));
  });
  $effect(() => {
    const selectedWorker=worker;
    if (selectedWorker && !embedded) untrack(() => void loadPublicLinks(selectedWorker));
  });
  function setView(next:'list'|'grid') { view=next; localStorage.setItem('storage-view',next); }
  function setSort(next:string) {
    sort=next;
    localStorage.setItem('storage-sort',next);
    telegramSelection.setSortMode(toExplorerSortMode(sort, order));
    void load();
  }
</script>

<svelte:window
  onpointerup={stopActiveDragSelect}
  onpointercancel={stopActiveDragSelect}
  onblur={stopActiveDragSelect}
/>

<div class={embedded ? 'flex flex-col gap-2 lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'space-y-3'}>
{#if !embedded}
<header class="flex flex-wrap items-center justify-between gap-2">
  <div class="min-w-0 flex-1">
    <div class="flex flex-wrap items-baseline gap-2">
      <p class="eyebrow">STORAGE</p>
      <h1 class="text-xl font-black tracking-tight sm:text-2xl">Cloud Storage</h1>
    </div>
    <p class="muted mt-0.5 text-xs sm:text-sm">{provider==='telegram'?'Kelola katalog Telegram seperti file hosting—folder bersama untuk seluruh user.':provider==='rclone-config'?'Kelola remote rclone.conf terpusat di Gateway dengan penyamaran rahasia dan sinkronisasi otomatis ke worker.':'Pilih cloud rclone pada worker terpilih, jelajahi folder, atau tentukan tujuan upload.'}</p>
  </div>
  <div class="page-icon shrink-0"><HardDrive size={19}/></div>
</header>
{/if}

<!-- Compact top bar: inline sub-tabs + 1-row TargetPicker -->
<div class="flex shrink-0 flex-wrap items-center justify-between gap-2">
  <div class="inline-flex flex-wrap rounded-xl border border-[var(--line)] bg-[var(--panel)] p-0.5" role="tablist" aria-label="Sumber Storage">
    <button type="button" role="tab" aria-selected={provider==='telegram'} class={`rounded-lg px-3 py-1 text-xs font-bold transition-colors sm:text-sm ${provider==='telegram'?'bg-[var(--brand-soft)] text-[var(--brand)]':'muted hover:text-[var(--ink)]'}`} onclick={() => setProvider('telegram')}>Telegram</button>
    <button type="button" role="tab" aria-selected={provider==='rclone'} class={`rounded-lg px-3 py-1 text-xs font-bold transition-colors sm:text-sm ${provider==='rclone'?'bg-[var(--brand-soft)] text-[var(--brand)]':'muted hover:text-[var(--ink)]'}`} onclick={() => setProvider('rclone')}>Rclone</button>
    <button type="button" role="tab" aria-selected={provider==='transfer'} class={`rounded-lg px-3 py-1 text-xs font-bold transition-colors sm:text-sm ${provider==='transfer'?'bg-[var(--brand-soft)] text-[var(--brand)]':'muted hover:text-[var(--ink)]'}`} onclick={() => setProvider('transfer')}>Transfer</button>
    {#if !embedded}
      <button type="button" role="tab" aria-selected={provider==='rclone-config'} class={`rounded-lg px-3 py-1 text-xs font-bold transition-colors sm:text-sm ${provider==='rclone-config'?'bg-[var(--brand-soft)] text-[var(--brand)]':'muted hover:text-[var(--ink)]'}`} onclick={() => setProvider('rclone-config')}>Konfigurasi Rclone</button>
    {/if}
  </div>
  {#if provider !== 'rclone-config' && provider !== 'transfer'}
    <div class="min-w-[220px] flex-1">
      <TargetPicker purpose="storage" requireProfile={false} requiresVerification={false} readinessRuntime={provider==='telegram'?'storage':'rclone_storage'} allowDisabledWorkerSelection bind:worker onWorkerChange={handleWorkerChange} />
    </div>
  {/if}
  {#if !embedded && provider==='rclone' && selectedRcloneRemote}
    <span class="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-[var(--line)] bg-[var(--surface-soft)] px-2.5 py-1 text-xs font-bold">
      <Cloud size={13} class="text-[var(--brand)]"/>
      <span>{selectedRcloneRemote}</span>
      {#if selectedRcloneRemoteInfo?.type}<span class="muted font-semibold">· {rcloneTypeLabel(selectedRcloneRemoteInfo.type)}</span>{/if}
    </span>
  {/if}
</div>

{#if !embedded}
<section class="card overflow-hidden" aria-label="Link publik Storage">
  <details>
    <summary class="flex cursor-pointer list-none flex-wrap items-center justify-between gap-2 px-3.5 py-2 text-xs sm:text-sm">
      <div class="flex min-w-0 items-center gap-2">
        <ChevronDown size={15} class="muted shrink-0"/>
        <h2 class="font-extrabold">Link unduhan publik</h2>
        <span class="rounded-full bg-[var(--surface-soft)] px-2 py-0.5 text-xs font-bold">{publicLinks.length} aktif</span>
      </div>
      <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" disabled={!worker || publicLinksLoading} onclick={(event) => { event.preventDefault(); void loadPublicLinks(); }}><RefreshCw size={13} class={publicLinksLoading?'animate-spin':''}/>Refresh link</button>
    </summary>
    <div class="border-t border-[var(--line)] px-3.5 pb-3 pt-2.5">
      <p class="muted text-xs">Link aktif tidak kedaluwarsa. Cabut link untuk menonaktifkannya dan menghapus file dari worker.</p>
      {#if publicLinks.length}
        <ul class="mt-2.5 divide-y divide-[var(--line)] rounded-xl border border-[var(--line)]">
          {#each publicLinks as link (link.id)}
            <li class="flex flex-wrap items-center gap-2 p-2.5 text-xs sm:text-sm">
              <div class="min-w-0 flex-1"><b class="block truncate">{link.file_name}</b><span class="muted text-xs">{link.provider} · {formatDate(link.created_at)} · {link.worker}</span><span class="muted mt-0.5 block break-all text-xs">{link.relative_path}</span><a class="mt-0.5 block truncate text-xs text-violet-700 underline dark:text-violet-300" href={link.url} target="_blank" rel="noreferrer">{link.url}</a></div>
              <div class="flex flex-wrap gap-1.5">
                <button class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" onclick={() => copyPublicLink(link)}><Copy size={13}/>Salin link</button>
                <button class="button danger !min-h-0 !px-2.5 !py-1 text-xs" onclick={() => linkToRevoke=link}>Cabut & hapus file</button>
              </div>
            </li>
          {/each}
        </ul>
      {:else}
        <p class="muted mt-2.5 rounded-xl border border-dashed border-[var(--line)] p-3 text-center text-xs">{publicLinksLoading?'Memuat link worker…':'Belum ada link publik aktif pada worker ini.'}</p>
      {/if}
    </div>
  </details>
</section>

{#if provider==='telegram'}
<section class="card overflow-hidden">
  <details open={storageScanStatus !== 'idle'}>
    <summary class="flex cursor-pointer list-none flex-wrap items-center justify-between gap-2 px-3.5 py-2 text-xs sm:text-sm">
      <div class="flex min-w-0 flex-wrap items-center gap-2">
        <ChevronDown size={15} class="muted shrink-0"/>
        <h2 class="font-extrabold">Kesiapan Storage</h2>
        <span class={`rounded-full px-2.5 py-0.5 text-xs font-bold ${storageReadinessStyle}`} role="status">
          {storageReadiness.status === 'ready' ? 'Scan: siap' : storageReadiness.status === 'offline' ? 'Scan: worker offline' : storageReadiness.status === 'disabled' ? 'Worker nonaktif' : storageReadiness.status === 'not_ready' ? 'Scan: tidak siap' : 'Belum di-scan'}
        </span>
      </div>
      <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" onclick={(event) => { event.preventDefault(); void scanStorageWorker(); }} disabled={!storageWorkerAvailable || storageScanStatus==='queued' || storageScanStatus==='running'}>
        <RefreshCw size={13} class={storageScanStatus==='queued' || storageScanStatus==='running'?'animate-spin':''}/>{storageScanStatus==='queued' || storageScanStatus==='running'?'Memindai worker…':'Scan worker'}
      </button>
    </summary>
    <div class="space-y-2.5 border-t border-[var(--line)] px-3.5 pb-3 pt-2.5">
      <p class="muted text-xs">Status scan hanya informasi. Upload akan mencoba profil lokal pada worker ini dan menilai hasil command TDL.</p>
      {#if storageScanWorker===worker && storageScanStatus!=='idle'}
        <div class="rounded-xl border border-[var(--line)] p-2.5 text-xs sm:text-sm" role="status" aria-label="Progress scan Storage">
          <p>{storageScanMessage || 'Memeriksa worker…'}</p>
          {#if storageScanError}<p class="mt-1 text-rose-700">{storageScanError}</p>{/if}
          {#if storageScanProfiles.length}
            <ul class="mt-2 grid gap-1 sm:grid-cols-2 lg:grid-cols-3">
              {#each storageScanProfiles as result (result.profile)}
                <li class="flex justify-between gap-2 rounded-md bg-[var(--surface-soft)] px-2 py-1"><span>{result.profile}</span><b class={result.ready?'text-emerald-600':'text-rose-600'}>{result.ready?'Siap':result.error_code || 'Gagal'}</b></li>
              {/each}
            </ul>
          {/if}
        </div>
      {/if}
      {#if storageReadinessCellViews.length}
        <ul class="grid gap-1.5 text-xs sm:grid-cols-2 lg:grid-cols-3">
          {#each storageReadinessCellViews as cell (cell.key)}
            <li class="flex items-center justify-between gap-2 rounded-lg border border-[var(--line)] px-2.5 py-1.5" aria-label={`Storage ${cell.profile} pada ${cell.worker}`}>
              <b>{cell.profile}</b>
              <span class={cell.tone}>{cell.label}</span>
            </li>
          {/each}
        </ul>
      {:else}
        <p class="muted text-xs">Belum ada hasil scan Storage untuk worker ini.</p>
      {/if}
      {#if storageReadiness.status !== 'ready'}
        <p class="muted text-xs">Hasil scan hanya informasi. Job tetap dapat dicoba; command TDL aktual menentukan hasilnya.</p>
      {/if}
      <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-2.5 sm:p-3">
        <div class="flex flex-wrap items-end justify-between gap-2.5">
          <div class="min-w-[200px] flex-1">
            <h3 class="text-xs font-bold sm:text-sm">Sinkronkan katalog dari Telegram</h3>
            <p class="muted mt-0.5 text-xs">Ekspor metadata channel Storage, cocokkan message ID, lalu perbarui katalog. Tidak mengunduh media.</p>
          </div>
          <label class="text-xs font-semibold">Profil sumber
            <select class="field !min-h-0 mt-1 min-w-36 !py-1 text-xs" bind:value={syncProfile} disabled={!storageSyncProfiles.length}>
              {#each storageSyncProfiles as profile (profile)}<option value={profile}>{profile}</option>{/each}
            </select>
          </label>
          <button type="button" class="button !min-h-0 !px-3 !py-1.5 text-xs" onclick={syncTelegramCatalog} disabled={!worker || !storageSyncProfiles.includes(syncProfile) || syncSubmitting}>
            <RefreshCw size={14} class={syncSubmitting?'animate-spin':''}/>{syncSubmitting?'Menyiapkan…':'Sinkronkan sekarang'}
          </button>
        </div>
        {#if !storageSyncProfiles.length}<p class="muted mt-1.5 text-xs">Tidak ada profil yang diizinkan untuk akun ini.</p>{/if}
      </div>
    </div>
  </details>
</section>
{/if}
{/if}

{#if message}<div class="flex shrink-0 items-center justify-between rounded-xl border border-violet-200 bg-violet-50 px-3 py-2 text-xs text-violet-800 dark:border-violet-900 dark:bg-violet-950 dark:text-violet-100 sm:text-sm"><span>{message}</span><button type="button" aria-label="Tutup pesan" onclick={() => message=''}><X size={15}/></button></div>{/if}

{#if provider==='rclone'}
<section
  class={`card flex flex-col ${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'h-[calc(100dvh-16rem)] min-h-[360px] overflow-hidden'}`}
  aria-label="Browser rclone"
>
  <!-- Pinned Rclone Top Toolbar -->
  <div class={`shrink-0 border-b border-[var(--line)] ${embedded ? 'space-y-1.5 px-2.5 py-2' : 'space-y-2 px-3 py-2.5'}`}>
    {#if embedded}
      <!-- Compact single-row Rclone header + cloud selector for modal -->
      <div class="flex flex-wrap items-center gap-1.5">
        <div class="inline-flex shrink-0 rounded-lg border border-[var(--line)] p-0.5" role="tablist" aria-label="Tampilan rclone">
          <button type="button" role="tab" aria-selected={rcloneView==='active'} class={`rounded-md px-2 py-0.5 text-xs font-bold ${rcloneView==='active'?'bg-[var(--brand-soft)] text-[var(--brand)]':'muted'}`} onclick={openRcloneActive}>Remote</button>
          <button type="button" role="tab" aria-selected={rcloneView==='trash'} class={`rounded-md px-2 py-0.5 text-xs font-bold ${rcloneView==='trash'?'bg-[var(--brand-soft)] text-[var(--brand)]':'muted'}`} onclick={openRcloneTrash}>Trash</button>
        </div>
        <select
          class="field !min-h-0 min-w-[160px] flex-1 !py-1 text-xs"
          aria-label="Pilih cloud Rclone"
          value={selectedRcloneRemote}
          disabled={!rcloneWorkerAvailable || rcloneRemotesLoading || !rcloneRemotes.length}
          onchange={(e) => selectRcloneRemote(e.currentTarget.value)}
        >
          {#if !rcloneRemotes.length}
            <option value="">{rcloneRemotesLoading ? 'Memuat daftar cloud…' : 'Remote default'}</option>
          {:else}
            {#each rcloneRemotes as remoteItem (remoteItem.name)}
              <option value={remoteItem.name}>{remoteItem.name} — {rcloneTypeLabel(remoteItem.type)}</option>
            {/each}
          {/if}
        </select>
        <button
          type="button"
          class="button secondary !min-h-0 !px-2 !py-1 text-xs"
          disabled={!rcloneWorkerAvailable || rcloneRemotesLoading}
          onclick={() => loadRcloneRemotes(worker)}
          title="Muat ulang daftar cloud Rclone"
        >
          <RefreshCw size={13} class={rcloneRemotesLoading ? 'animate-spin' : ''}/>Muat cloud
        </button>
        {#if rcloneView==='active' && (selectedRcloneRemoteInfo?.type || '').toLowerCase() === 'ftp'}
          <button
            type="button"
            class="button secondary !min-h-0 !px-2 !py-1 text-xs"
            disabled={!rcloneWorkerAvailable || remoteLoading || remoteSummaryLoading}
            onclick={() => void loadRcloneSummaries(worker, rclonePath, selectedRcloneRemote)}
            title="Hitung ukuran dan jumlah file folder FTP ini"
          >
            <RefreshCw size={13} class={remoteSummaryLoading ? 'animate-spin' : ''}/>{remoteSummaryLoading ? 'Menghitung...' : 'Hitung ukuran'}
          </button>
        {/if}
        {#if rcloneView==='active'}
          <button type="button" class="button secondary !min-h-0 !px-2 !py-1 text-xs" disabled={!rcloneWorkerAvailable || rcloneMutationSubmitting} onclick={() => {newFolderName='';createOpen=true}}><CirclePlus size={13}/>Folder baru</button>
          <button type="button" class="button !min-h-0 !px-2 !py-1 text-xs" disabled={!rcloneWorkerAvailable} onclick={startUpload}><CloudUpload size={13}/>Upload ke folder ini</button>
        {/if}
      </div>
    {:else}
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex min-w-0 flex-wrap items-center gap-2">
        <h2 class="text-sm font-black sm:text-base">Remote rclone</h2>
        {#if selectedRcloneRemote}
          <span class="rounded-full bg-[var(--brand-soft)] px-2 py-0.5 text-[11px] font-bold text-[var(--brand)]">{selectedRcloneRemote}{selectedRcloneRemoteInfo?.type ? ` · ${rcloneTypeLabel(selectedRcloneRemoteInfo.type)}` : ''}</span>
        {/if}
        <span class="muted text-xs">Worker {worker || 'belum dipilih'} · status {rcloneReadiness.status}</span>
      </div>
      <div class="flex flex-wrap items-center gap-1.5">
        <div class="inline-flex rounded-lg border border-[var(--line)] p-0.5" role="tablist" aria-label="Tampilan rclone">
          <button type="button" role="tab" aria-selected={rcloneView==='active'} class={`rounded-md px-2.5 py-1 text-xs font-bold ${rcloneView==='active'?'bg-[var(--brand-soft)] text-[var(--brand)]':'muted'}`} onclick={openRcloneActive}>Remote</button>
          <button type="button" role="tab" aria-selected={rcloneView==='trash'} class={`rounded-md px-2.5 py-1 text-xs font-bold ${rcloneView==='trash'?'bg-[var(--brand-soft)] text-[var(--brand)]':'muted'}`} onclick={openRcloneTrash}>Trash</button>
        </div>
        {#if rcloneView==='active' && (selectedRcloneRemoteInfo?.type || '').toLowerCase() === 'ftp'}
          <button
            type="button"
            class="button secondary !min-h-0 !px-2.5 !py-1 text-xs"
            disabled={!rcloneWorkerAvailable || remoteLoading || remoteSummaryLoading}
            onclick={() => void loadRcloneSummaries(worker, rclonePath, selectedRcloneRemote)}
            title="Hitung ukuran dan jumlah file folder FTP ini"
          >
            <RefreshCw size={13} class={remoteSummaryLoading ? 'animate-spin' : ''}/>{remoteSummaryLoading ? 'Menghitung...' : 'Hitung ukuran'}
          </button>
        {/if}
        {#if rcloneView==='active'}
          <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" disabled={!rcloneWorkerAvailable || rcloneMutationSubmitting} onclick={() => {newFolderName='';createOpen=true}}><CirclePlus size={14}/>Folder baru</button>
          <button type="button" class="button !min-h-0 !px-2.5 !py-1 text-xs" disabled={!rcloneWorkerAvailable} onclick={startUpload}><CloudUpload size={14}/>Upload ke folder ini</button>
        {/if}
      </div>
    </div>

    <div class="flex flex-wrap items-center gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] px-2.5 py-1.5">
      <label class="flex min-w-[180px] flex-1 items-center gap-2 text-xs font-bold">
        <span class="shrink-0">Pilih cloud Rclone</span>
        <select
          class="field !min-h-0 flex-1 !py-1 text-xs"
          value={selectedRcloneRemote}
          disabled={!rcloneWorkerAvailable || rcloneRemotesLoading || !rcloneRemotes.length}
          onchange={(e) => selectRcloneRemote(e.currentTarget.value)}
        >
          {#if !rcloneRemotes.length}
            <option value="">{rcloneRemotesLoading ? 'Memuat daftar cloud…' : 'Remote default'}</option>
          {:else}
            {#each rcloneRemotes as remoteItem (remoteItem.name)}
              <option value={remoteItem.name}>{remoteItem.name} — {rcloneTypeLabel(remoteItem.type)}</option>
            {/each}
          {/if}
        </select>
      </label>
      <button
        type="button"
        class="button secondary !min-h-0 !px-2.5 !py-1 text-xs"
        disabled={!rcloneWorkerAvailable || rcloneRemotesLoading}
        onclick={() => loadRcloneRemotes(worker)}
        title="Muat ulang daftar cloud Rclone"
      >
        <RefreshCw size={13} class={rcloneRemotesLoading ? 'animate-spin' : ''}/>Muat cloud
      </button>
      {#if rcloneRemotes.length > 1}
        <div class="flex basis-full gap-1 overflow-x-auto pt-0.5 sm:basis-auto" role="group" aria-label="Pilih cepat cloud Rclone">
          {#each rcloneRemotes as remoteItem (remoteItem.name)}
            <button
              type="button"
              class={`shrink-0 rounded-md border px-2 py-0.5 text-[11px] font-bold transition-colors ${selectedRcloneRemote === remoteItem.name ? 'border-[var(--brand)] bg-[var(--brand-soft)] text-[var(--brand)]' : 'border-[var(--line)] bg-[var(--panel)] hover:border-[var(--brand)]'}`}
              onclick={() => selectRcloneRemote(remoteItem.name)}
            >
              <span>{remoteItem.name}</span>
              <span class="ml-1 opacity-70">({rcloneTypeLabel(remoteItem.type)})</span>
            </button>
          {/each}
        </div>
      {/if}
    </div>
    {/if}

    {#if rcloneReadiness.status !== 'ready'}<p class="rounded-lg bg-amber-50 px-2.5 py-1.5 text-xs text-amber-800 dark:bg-amber-950 dark:text-amber-100">Hasil scan rclone: {rcloneReadiness.reason_code || rcloneReadiness.status}. Daftar remote akan menguji command rclone aktual.</p>{/if}
    {#if rcloneView==='trash' && !remoteData.trash_supported}
      <p class="rounded-lg bg-amber-50 px-2.5 py-1.5 text-xs text-amber-900 dark:bg-amber-950 dark:text-amber-100">{remoteData.permanent_delete_supported?'Trash remote tidak dapat dikelola di sini. Hapus permanen tersedia dengan konfirmasi.':'Trash remote tidak dapat dikelola di sini dan backend belum dapat memastikan penghapusan permanen.'}</p>
    {/if}

    <div class="flex flex-wrap items-center gap-1.5">
      {#if rcloneView==='active'}
        <div class="flex min-w-0 basis-full items-center gap-1 overflow-x-auto sm:basis-auto sm:flex-1">
          <button type="button" class="button ghost !min-h-0 shrink-0 !px-2 !py-1 text-xs" onclick={() => openRemoteFolder('')}>Root</button>
          {#each rclonePath.split('/').filter(Boolean) as crumb,index}
            <ChevronRight size={13} class="muted shrink-0"/>
            <button type="button" class="max-w-36 shrink-0 truncate rounded px-1.5 py-0.5 text-xs font-semibold hover:bg-[var(--brand-soft)]" onclick={() => openRemoteFolder(rclonePath.split('/').filter(Boolean).slice(0,index+1).join('/'))}>{crumb}</button>
          {/each}
        </div>
        <input
          class="field !min-h-0 min-w-[130px] flex-1 !py-1 text-xs"
          value={remoteQuery}
          placeholder="Cari di folder ini"
          oninput={(e) => { remoteQuery = e.currentTarget.value; rcloneSelection.setQuery(remoteQuery); }}
          onkeydown={(e) => { if (e.key === 'Enter') { remoteOffset = 0; void loadRclone(); } }}
        />
        <select
          class="field !min-h-0 !w-auto !py-1 text-xs"
          aria-label="Filter ukuran Rclone"
          value={rcloneSelection.sizeFilter}
          onchange={(e) => rcloneSelection.setSizeFilter(e.currentTarget.value as ExplorerSizeFilter)}
        >
          <option value="all">Semua ukuran</option>
          <option value="small">&lt; 100 MiB</option>
          <option value="medium">100 MiB – 1 GiB</option>
          <option value="large">&gt; 1 GiB</option>
        </select>
        <select
          class="field !min-h-0 !w-auto !py-1 text-xs"
          bind:value={remoteSort}
          onchange={() => { remoteOffset = 0; rcloneSelection.setSortMode(toExplorerSortMode(remoteSort, remoteOrder)); void loadRclone(); }}
        >
          <option value="name">Nama</option>
          <option value="updated_at">Terbaru</option>
          <option value="size">Ukuran</option>
          <option value="type">Tipe</option>
        </select>
        <button
          type="button"
          class="button ghost !min-h-0 !px-2 !py-1"
          onclick={() => { remoteOrder = remoteOrder === 'asc' ? 'desc' : 'asc'; rcloneSelection.setSortMode(toExplorerSortMode(remoteSort, remoteOrder)); void loadRclone(); }}
          title="Balik urutan"
        >
          <ArrowUp class={remoteOrder==='desc'?'rotate-180':''} size={14}/>
        </button>
      {/if}
      <button type="button" class="button ghost !min-h-0 !px-2 !py-1" disabled={remoteLoading||!rcloneWorkerAvailable} onclick={()=>loadRclone({refreshSummaries:rcloneView==='active'})} aria-label="Refresh rclone"><RefreshCw class={remoteLoading||remoteSummaryLoading?'animate-spin':''} size={14}/></button>
    </div>

    {#if rcloneSelection.visibleEntries.length}
      <div class="flex flex-wrap items-center justify-between gap-1.5">
        <ExplorerSelectionToolbar
          pageSelectableCount={rcloneSelection.pageSelectableEntries.length}
          allMatchingCount={rcloneSelection.selectableEntries.length}
          allPageSelected={rcloneSelection.allPageSelected}
          allMatchingSelected={rcloneSelection.allVisibleSelected}
          showHint={false}
          ontogglepage={rcloneSelection.toggleSelectCurrentPage}
          ontoggleall={rcloneSelection.toggleSelectAllMatching}
        />
        <ExplorerPagination
          pagination={rcloneSelection.pagination}
          pageSizeOptions={[10, 25, 50, 100]}
          showJumpToPage={!embedded}
          showNavWhenSinglePage={false}
          testId="rclone-pagination"
          onpagechange={rcloneSelection.setPage}
          onpagesizechange={rcloneSelection.setPageSize}
        />
      </div>
    {/if}
  </div>

  <!-- Internally Scrollable Rclone File List -->
  <div class={embedded ? 'min-h-[240px] max-h-[55vh] flex-1 overflow-y-auto p-2.5 lg:min-h-0 lg:max-h-none' : 'min-h-0 flex-1 overflow-y-auto p-2.5'}>
    <div
      class={`divide-y divide-[var(--line)] rounded-xl border border-[var(--line)] ${rcloneSelection.dragging ? 'select-none' : ''}`}
      role="list"
    >
      {#each rcloneSelection.pageEntries as entry (entry.id)}
        {#if entry.raw}
          <div
            class={`flex flex-wrap items-center gap-2 px-2.5 py-2 text-xs transition-colors sm:flex-nowrap sm:gap-2.5 sm:text-sm ${rcloneSelection.isSelected(entry.id) ? 'bg-violet-50/75 dark:bg-violet-950/35' : 'hover:bg-[var(--brand-soft)]'}`}
            role="listitem"
            data-testid="rclone-storage-row"
            data-selected={rcloneSelection.isSelected(entry.id) ? 'true' : 'false'}
            onpointerdown={(event) => rcloneSelection.handleRowPointerDown(entry.id, event)}
            onpointerenter={() => rcloneSelection.handleRowPointerEnter(entry.id)}
          >
            <input
              type="checkbox"
              checked={rcloneSelection.isSelected(entry.id)}
              disabled={entry.raw.ambiguous}
              onclick={(event) => rcloneSelection.handleCheckboxClick(entry.id, event)}
              aria-label={`Pilih ${entry.raw.is_dir?'folder':'file'} ${entry.raw.name}`}
            />
            {#if entry.raw.is_dir}
              <Folder class="shrink-0 text-amber-500" size={17}/>
              {#if rcloneView==='active'}
                <button type="button" class="min-w-0 flex-1 truncate text-left font-bold" onclick={()=>openRemoteFolder(entry.raw!.path)}><span class="block truncate">{entry.raw.name}</span><small class="muted block truncate text-xs font-normal">{#if remoteSummaries[entry.raw.path]}{remoteSummaries[entry.raw.path].file_count} file · {remoteSummaries[entry.raw.path].folder_count} folder · {remoteSummaries[entry.raw.path].size_complete?formatBytes(remoteSummaries[entry.raw.path].size_bytes):'Ukuran tidak lengkap'}{:else if remoteSummaryLoading}Menghitung…{:else if remoteSummaryFailed}Ringkasan gagal dihitung{:else if remoteSummaryReady}0 file · 0 folder · 0 B{:else}Belum dihitung{/if}</small></button>
                <button type="button" class="button secondary !min-h-0 shrink-0 !px-2 !py-1 text-xs" onclick={()=>{remoteTarget=entry.raw!.path;remoteTargetSelected=true;message=`Tujuan upload dipilih: ${selectedRcloneRemote?`${selectedRcloneRemote}:`:''}${entry.raw!.path}`}}>Pilih tujuan</button>
              {:else}
                <span class="min-w-0 flex-1 truncate font-bold">{entry.raw.path}</span>
              {/if}
            {:else}
              <File class="shrink-0 text-violet-500" size={17}/>
              <span class="min-w-0 flex-1 truncate">{rcloneView==='trash'?entry.raw.path:entry.raw.name}</span>
              <span class="muted shrink-0 text-xs">{entry.raw.size===null?'Ukuran tidak tersedia':formatBytes(entry.raw.size)}</span>
            {/if}
            {#if entry.raw.ambiguous}<span class="text-xs font-semibold text-amber-700">Path ganda; aksi item dinonaktifkan</span>{/if}
            {#if rcloneView==='active'}<button type="button" class="button ghost !min-h-0 shrink-0 !p-1" disabled={rcloneMutationSubmitting} aria-label={'Rename '+entry.raw.name} onclick={()=>beginRcloneRename(entry.raw!)}><Pencil size={14}/></button>{/if}
          </div>
        {/if}
      {/each}
      {#if !remoteData.items.length}
        <p class="muted p-8 text-center text-sm">{remoteLoading?'Memuat remote…':'Folder kosong atau tidak ada hasil.'}</p>
      {:else if !rcloneSelection.visibleEntries.length}
        <p class="muted p-8 text-center text-sm">Tidak ada item rclone yang cocok dengan pencarian/filter.</p>
      {/if}
    </div>
  </div>

  <!-- Pinned Bottom Selection Bar & Status Footer -->
  <div class="shrink-0 border-t border-[var(--line)]">
    <ExplorerSelectionBar
      summary={rcloneSelection.selectionSummary}
      variant="violet"
      sticky={false}
      testId="rclone-selection-bar"
      onclear={clearRcloneSelection}
    >
      {#snippet actions()}
        <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" disabled={!rcloneWorkerAvailable} onclick={startDownload}><Download size={13}/>Download {selectedRclone.length} dipilih</button>
        {#if rcloneView==='active'}
          <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" disabled={!rcloneWorkerAvailable || rcloneManageSubmitting} onclick={() => requestRcloneManage('copy')}><Copy size={13}/>Copy ke sini</button>
          <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" disabled={!rcloneWorkerAvailable || rcloneManageSubmitting} onclick={() => requestRcloneManage('move')}><Move size={13}/>Move ke sini</button>
          {#if remoteData.trash_supported}
            <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" disabled={!rcloneWorkerAvailable || rcloneManageSubmitting} onclick={() => requestRcloneManage('trash')}><Trash2 size={13}/>Pindahkan ke Trash</button>
          {/if}
          {#if remoteData.permanent_delete_supported}
            <button type="button" class="button danger !min-h-0 !px-2.5 !py-1 text-xs" disabled={!rcloneWorkerAvailable || rcloneManageSubmitting} onclick={() => requestRcloneManage('purge')}><Trash2 size={13}/>Hapus permanen</button>
          {:else if !remoteData.trash_supported}
            <button type="button" class="button danger !min-h-0 !px-2.5 !py-1 text-xs" disabled><Trash2 size={13}/>Hapus tidak didukung</button>
          {/if}
        {:else}
          <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" disabled={!rcloneWorkerAvailable || rcloneManageSubmitting || !remoteData.trash_supported} onclick={() => requestRcloneManage('restore')}><ArchiveRestore size={13}/>Pulihkan</button>
          <button type="button" class="button danger !min-h-0 !px-2.5 !py-1 text-xs" disabled={!rcloneWorkerAvailable || rcloneManageSubmitting || !remoteData.trash_supported || !remoteData.permanent_delete_supported} onclick={() => requestRcloneManage('purge')}><Trash2 size={13}/>Hapus permanen</button>
        {/if}
      {/snippet}
    </ExplorerSelectionBar>

    <div class="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 text-xs">
      <span class="muted">{remoteData.total} entri{rcloneView==='active'?` · tujuan: ${remoteTargetSelected?(`${selectedRcloneRemote?`${selectedRcloneRemote}:`:''}${remoteTarget||'root'}`):'belum dipilih'}`:''}</span>
      {#if remoteData.total > remoteData.limit}
        <div class="flex items-center gap-1.5">
          <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" disabled={remoteOffset<=0||remoteLoading} onclick={()=>{remoteOffset=Math.max(0,remoteOffset-100);void loadRclone()}}>Batch sebelumnya</button>
          <span class="muted self-center">Batch {Math.floor(remoteOffset/100)+1}</span>
          <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" disabled={remoteOffset+remoteData.limit>=remoteData.total||remoteLoading} onclick={()=>{remoteOffset+=100;void loadRclone()}}>Batch berikutnya</button>
        </div>
      {/if}
    </div>
  </div>
</section>
{:else if provider==='transfer'}
<div class={embedded ? 'flex flex-col lg:min-h-0 lg:flex-1 lg:overflow-hidden' : ''}>
  <StorageTransferPanel {embedded} {onJobSubmitted} />
</div>
{:else if provider==='rclone-config' && !embedded}
<RcloneConfigManager {worker} />
{:else if provider==='telegram'}
<section class={`card flex flex-col ${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'h-[calc(100dvh-16rem)] min-h-[360px] overflow-hidden'}`}>
  <div class={`flex flex-col xl:grid xl:grid-cols-[195px_minmax(0,1fr)] ${embedded ? 'lg:min-h-0 lg:flex-1' : 'min-h-0 flex-1'}`}>
    <aside class="shrink-0 border-b border-[var(--line)] bg-[var(--surface-soft)] px-3 py-1.5 xl:border-b-0 xl:border-r xl:bg-[var(--panel)] xl:p-3">
      <b class="mb-2 hidden text-xs font-extrabold uppercase tracking-wide xl:block">Storage</b>
      <nav class="flex gap-1.5 overflow-x-auto text-xs xl:block xl:space-y-1 xl:overflow-visible xl:text-sm" aria-label="Navigasi Storage">
        <button type="button" class={`storage-nav ${scope==='current'&&folderId===null ? 'active' : ''}`} onclick={() => chooseScope('current')}><HardDrive size={15}/>My Drive</button>
        <button type="button" class={`storage-nav ${scope==='global' ? 'active' : ''}`} onclick={() => chooseScope('global')}><FolderOpen size={15}/>All Files</button>
        <button type="button" class={`storage-nav ${scope==='recent' ? 'active' : ''}`} onclick={() => chooseScope('recent')}><Download size={15}/>Recent</button>
        <button type="button" class={`storage-nav text-rose-600 ${scope==='trash' ? 'active' : ''}`} onclick={() => chooseScope('trash')}><Trash2 size={15}/>Recycle Bin</button>
      </nav>
    </aside>

    <main class={`flex min-w-0 flex-col ${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'min-h-0 flex-1 overflow-hidden'}`}>
      <!-- Pinned Telegram Top Toolbar -->
      <div class={`shrink-0 border-b border-[var(--line)] ${embedded ? 'space-y-1.5 px-2.5 py-2' : 'space-y-2 px-3 py-2.5'}`}>
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex min-w-0 items-center gap-1 overflow-x-auto">
            <button type="button" class="button ghost !min-h-0 !px-2 !py-1 text-xs sm:text-sm" onclick={() => openFolder(null)}>Drive</button>
            {#each data.breadcrumbs as crumb}
              <ChevronRight class="muted shrink-0" size={13}/><button type="button" class="max-w-36 shrink-0 truncate rounded-lg px-2 py-0.5 text-xs font-bold hover:bg-[var(--brand-soft)] sm:text-sm" onclick={() => openFolder(crumb.id)}>{crumb.name}</button>
            {/each}
            <span class="muted ml-1 hidden shrink-0 text-xs sm:inline">· {currentName} ({data.total_folders} folder · {data.total_items} file)</span>
          </div>
          <div class="flex flex-wrap items-center gap-1.5">
            {#if embedded && storageSyncProfiles.length}
              <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" onclick={syncTelegramCatalog} disabled={!worker || !storageSyncProfiles.includes(syncProfile) || syncSubmitting} title="Sinkronkan katalog Telegram">
                <RefreshCw size={13} class={syncSubmitting?'animate-spin':''}/>Sinkronkan
              </button>
            {/if}
            {#if !isTrash}
              <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" onclick={() => createOpen=true}><CirclePlus size={14}/>Folder baru</button>
              <button type="button" class="button !min-h-0 !px-2.5 !py-1 text-xs" onclick={startUpload} disabled={!worker}><CloudUpload size={14}/>Upload</button>
            {:else if data.items.length || data.folders.length}
              <button type="button" class="button danger !min-h-0 !px-2.5 !py-1 text-xs" onclick={emptyTrash}><Trash2 size={14}/>Kosongkan Trash</button>
            {/if}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-1.5">
          <div class="relative min-w-[140px] flex-1">
            <Search class="muted absolute left-2.5 top-1/2 -translate-y-1/2" size={14}/>
            <input
              class="field !min-h-0 !py-1 !pl-8 text-xs"
              value={query}
              placeholder="Cari file atau folder..."
              oninput={(e) => { query = e.currentTarget.value; telegramSelection.setQuery(query); }}
              onkeydown={(e) => { if (e.key === 'Enter') void load(); }}
            />
          </div>
          <select
            class="field !min-h-0 !w-auto !py-1 text-xs"
            aria-label="Filter ukuran Telegram"
            value={telegramSelection.sizeFilter}
            onchange={(e) => telegramSelection.setSizeFilter(e.currentTarget.value as ExplorerSizeFilter)}
          >
            <option value="all">Semua ukuran</option>
            <option value="small">&lt; 100 MiB</option>
            <option value="medium">100 MiB – 1 GiB</option>
            <option value="large">&gt; 1 GiB</option>
          </select>
          <select class="field !min-h-0 !w-auto !py-1 text-xs" value={sort} onchange={(e)=>setSort(e.currentTarget.value)}><option value="name">Nama</option><option value="updated_at">Terbaru</option><option value="size">Ukuran</option><option value="type">Tipe</option></select>
          <button type="button" class="button ghost !min-h-0 !px-2 !py-1" onclick={() => {order=order==='asc'?'desc':'asc';telegramSelection.setSortMode(toExplorerSortMode(sort, order));void load()}} title="Balik urutan"><ArrowUp class={order==='desc'?'rotate-180':''} size={14}/></button>
          <button type="button" class={`view-button ${view==='list' ? 'active' : ''}`} aria-label="Tampilan daftar" onclick={() => setView('list')}><LayoutList size={15}/></button>
          <button type="button" class={`view-button ${view==='grid' ? 'active' : ''}`} aria-label="Tampilan grid" onclick={() => setView('grid')}><Grid2X2 size={15}/></button>
          <button type="button" class="button ghost !min-h-0 !px-2 !py-1" aria-label="Muat ulang Telegram" onclick={load}><RefreshCw class={loading?'animate-spin':''} size={14}/></button>
        </div>

        {#if telegramSelection.visibleEntries.length}
          <div class="flex flex-wrap items-center justify-between gap-1.5">
            <ExplorerSelectionToolbar
              pageSelectableCount={telegramSelection.pageSelectableEntries.length}
              allMatchingCount={telegramSelection.selectableEntries.length}
              allPageSelected={telegramSelection.allPageSelected}
              allMatchingSelected={telegramSelection.allVisibleSelected}
              showHint={false}
              ontogglepage={telegramSelection.toggleSelectCurrentPage}
              ontoggleall={telegramSelection.toggleSelectAllMatching}
            />
            <ExplorerPagination
              pagination={telegramSelection.pagination}
              pageSizeOptions={[10, 25, 50, 100]}
              showJumpToPage={!embedded}
              showNavWhenSinglePage={false}
              testId="telegram-pagination"
              onpagechange={telegramSelection.setPage}
              onpagesizechange={telegramSelection.setPageSize}
            />
          </div>
        {/if}
      </div>

      <!-- Internally Scrollable Telegram File Grid / List -->
      <div class={embedded ? 'min-h-[240px] max-h-[55vh] flex-1 overflow-y-auto p-2.5 lg:min-h-0 lg:max-h-none' : 'min-h-0 flex-1 overflow-y-auto p-2.5'} role="region" aria-label="Isi folder storage" ondragover={(e)=>e.preventDefault()} ondrop={(e)=>dropOnFolder(e,folderId)}>
        <div class="mb-2 flex items-center justify-between gap-2 sm:hidden">
          <h2 class="text-sm font-black">{currentName}</h2>
          <span class="muted text-xs">{data.total_folders} folder · {data.total_items} file</span>
        </div>

        {#if view==='grid'}
          <div
            class={`grid grid-cols-2 gap-2.5 sm:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-5 ${telegramSelection.dragging ? 'select-none' : ''}`}
          >
            {#each telegramSelection.pageEntries as entry (entry.id)}
              {#if entry.raw?.kind === 'folder'}
                <article
                  class={`storage-tile group ${telegramSelection.isSelected(entry.id) ? 'selected' : ''}`}
                  data-testid="telegram-storage-row"
                  data-selected={telegramSelection.isSelected(entry.id) ? 'true' : 'false'}
                  draggable="true"
                  ondragstart={(e)=>{if(telegramSelection.dragging){e.preventDefault();return}drag(e,'folder',entry.raw!.kind==='folder'?entry.raw!.folder.id:0)}}
                  ondragover={(e)=>e.preventDefault()}
                  ondrop={(e)=>{e.stopPropagation();if(entry.raw?.kind==='folder')dropOnFolder(e,entry.raw.folder.id)}}
                  onpointerdown={(event) => telegramSelection.handleRowPointerDown(entry.id, event)}
                  onpointerenter={() => telegramSelection.handleRowPointerEnter(entry.id)}
                >
                  <input
                    type="checkbox"
                    class="absolute left-2.5 top-2.5 size-4 cursor-pointer"
                    checked={telegramSelection.isSelected(entry.id)}
                    onclick={(event) => telegramSelection.handleCheckboxClick(entry.id, event)}
                    aria-label={`Pilih folder ${entry.raw.folder.name}`}
                  />
                  <button type="button" class="w-full pt-4 text-left" ondblclick={() => {if(entry.raw?.kind==='folder')openFolder(entry.raw.folder.id)}} onclick={() => {if(entry.raw?.kind==='folder')openFolder(entry.raw.folder.id)}}>
                    <Folder class="mb-2.5 text-amber-500 transition-transform group-hover:-translate-y-1" size={34} fill="currentColor"/><b class="block truncate text-sm">{entry.raw.folder.name}</b><span class="muted mt-0.5 block text-xs">Folder</span>
                  </button>
                  <button type="button" class="absolute right-1.5 top-1.5 button ghost !min-h-0 !p-1.5" onclick={() => {if(entry.raw?.kind==='folder')beginFolderEdit(entry.raw.folder)}}><MoreVertical size={15}/></button>
                </article>
              {:else if entry.raw?.kind === 'item'}
                {@const Icon=iconFor(entry.raw.item)}
                <article
                  class={`storage-tile group ${telegramSelection.isSelected(entry.id) ? 'selected' : ''}`}
                  data-testid="telegram-storage-row"
                  data-selected={telegramSelection.isSelected(entry.id) ? 'true' : 'false'}
                  draggable="true"
                  ondragstart={(e)=>{if(telegramSelection.dragging){e.preventDefault();return}if(entry.raw?.kind==='item')drag(e,'item',entry.raw.item.id)}}
                  onpointerdown={(event) => telegramSelection.handleRowPointerDown(entry.id, event)}
                  onpointerenter={() => telegramSelection.handleRowPointerEnter(entry.id)}
                >
                  <input
                    type="checkbox"
                    class="absolute left-2.5 top-2.5 size-4 cursor-pointer"
                    checked={telegramSelection.isSelected(entry.id)}
                    onclick={(event) => telegramSelection.handleCheckboxClick(entry.id, event)}
                    aria-label={`Pilih file ${entry.raw.item.display_name}`}
                  />
                  <button type="button" class="w-full pt-4 text-left" onclick={(event) => {if(entry.raw?.kind==='item')openDetail(entry.raw.item, event.currentTarget)}}>
                    <Icon class="mb-2.5 text-violet-500 transition-transform group-hover:-translate-y-1" size={34}/><b class="block truncate text-sm">{entry.raw.item.display_name}</b><span class="muted mt-0.5 block text-xs">{formatBytes(entry.raw.item.file_size)} · {formatDate(entry.raw.item.uploaded_at)}</span>
                  </button>
                  <button type="button" class="absolute right-1.5 top-1.5 button ghost !min-h-0 !p-1.5" aria-label={`Detail ${entry.raw.item.display_name}`} onclick={(event) => {if(entry.raw?.kind==='item')openDetail(entry.raw.item, event.currentTarget)}}><MoreVertical size={15}/></button>
                </article>
              {/if}
            {/each}
          </div>
        {:else}
          <div
            class={`divide-y divide-[var(--line)] overflow-hidden rounded-xl border border-[var(--line)] ${telegramSelection.dragging ? 'select-none' : ''}`}
          >
            {#each telegramSelection.pageEntries as entry (entry.id)}
              {#if entry.raw?.kind === 'folder'}
                <div
                  class={`storage-row ${telegramSelection.isSelected(entry.id) ? 'bg-violet-50/75 dark:bg-violet-950/35' : ''}`}
                  role="listitem"
                  data-testid="telegram-storage-row"
                  data-selected={telegramSelection.isSelected(entry.id) ? 'true' : 'false'}
                  draggable="true"
                  ondragstart={(e)=>{if(telegramSelection.dragging){e.preventDefault();return}if(entry.raw?.kind==='folder')drag(e,'folder',entry.raw.folder.id)}}
                  ondragover={(e)=>e.preventDefault()}
                  ondrop={(e)=>{e.stopPropagation();if(entry.raw?.kind==='folder')dropOnFolder(e,entry.raw.folder.id)}}
                  onpointerdown={(event) => telegramSelection.handleRowPointerDown(entry.id, event)}
                  onpointerenter={() => telegramSelection.handleRowPointerEnter(entry.id)}
                >
                  <input
                    type="checkbox"
                    checked={telegramSelection.isSelected(entry.id)}
                    onclick={(event) => telegramSelection.handleCheckboxClick(entry.id, event)}
                    aria-label={`Pilih folder ${entry.raw.folder.name}`}
                  />
                  <button type="button" class="flex min-w-0 flex-1 items-center gap-2.5 text-left" onclick={() => {if(entry.raw?.kind==='folder')openFolder(entry.raw.folder.id)}}><Folder class="shrink-0 text-amber-500" size={20} fill="currentColor"/><span class="min-w-0"><b class="block truncate text-sm">{entry.raw.folder.name}</b><small class="muted block truncate text-xs">{entry.raw.folder.file_count || 0} file · {entry.raw.folder.folder_count || 0} folder · {entry.raw.folder.size_complete === false ? 'Ukuran tidak lengkap' : formatBytes(entry.raw.folder.size_bytes || 0)}</small></span></button><span class="muted hidden text-xs sm:block">Folder</span><button type="button" class="button ghost !min-h-0 !p-1.5" onclick={() => {if(entry.raw?.kind==='folder')beginFolderEdit(entry.raw.folder)}}><Pencil size={14}/></button>
                </div>
              {:else if entry.raw?.kind === 'item'}
                {@const Icon=iconFor(entry.raw.item)}
                <div
                  class={`storage-row ${telegramSelection.isSelected(entry.id) ? 'bg-violet-50/75 dark:bg-violet-950/35' : ''}`}
                  role="listitem"
                  data-testid="telegram-storage-row"
                  data-selected={telegramSelection.isSelected(entry.id) ? 'true' : 'false'}
                  draggable="true"
                  ondragstart={(e)=>{if(telegramSelection.dragging){e.preventDefault();return}if(entry.raw?.kind==='item')drag(e,'item',entry.raw.item.id)}}
                  onpointerdown={(event) => telegramSelection.handleRowPointerDown(entry.id, event)}
                  onpointerenter={() => telegramSelection.handleRowPointerEnter(entry.id)}
                >
                  <input
                    type="checkbox"
                    checked={telegramSelection.isSelected(entry.id)}
                    onclick={(event) => telegramSelection.handleCheckboxClick(entry.id, event)}
                    aria-label={`Pilih file ${entry.raw.item.display_name}`}
                  />
                  <button type="button" class="flex min-w-0 flex-1 items-center gap-2.5 text-left" onclick={(event) => {if(entry.raw?.kind==='item')openDetail(entry.raw.item, event.currentTarget)}}><Icon class="shrink-0 text-violet-500" size={20}/><span class="min-w-0"><b class="block truncate text-sm">{entry.raw.item.display_name}</b><small class="muted block truncate text-xs">{entry.raw.item.original_name}</small></span></button><span class="muted hidden w-24 text-right text-xs sm:block">{formatBytes(entry.raw.item.file_size)}</span><span class="muted hidden w-32 text-right text-xs md:block">{formatDate(entry.raw.item.uploaded_at)}</span><button type="button" class="button ghost !min-h-0 !p-1.5" aria-label={`Detail ${entry.raw.item.display_name}`} onclick={(event) => {if(entry.raw?.kind==='item')openDetail(entry.raw.item, event.currentTarget)}}><MoreVertical size={15}/></button>
                </div>
              {/if}
            {/each}
          </div>
        {/if}

        {#if !data.folders.length && !data.items.length}
          <div class="py-12 text-center"><FolderOpen class="mx-auto text-violet-300" size={44}/><h3 class="mt-3 text-base font-black">Folder ini kosong</h3><p class="muted mt-1 text-xs sm:text-sm">{isTrash?'Trash masih bersih.':'Buat folder atau upload dari workspace.'}</p></div>
        {:else if !telegramSelection.visibleEntries.length}
          <p class="muted py-10 text-center text-sm">Tidak ada file atau folder yang cocok dengan pencarian/filter.</p>
        {/if}
      </div>

      <!-- Pinned Bottom Selection Bar -->
      {#if telegramSelection.selectedCount > 0}
        <div class="shrink-0 border-t border-[var(--line)]">
          <ExplorerSelectionBar
            summary={telegramSelection.selectionSummary}
            variant="violet"
            sticky={false}
            testId="telegram-selection-bar"
            onclear={clearSelection}
          >
            {#snippet actions()}
              {#if isTrash}
                <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" onclick={restoreSelection}><ArchiveRestore size={13}/>Restore</button>
                <button type="button" class="button danger !min-h-0 !px-2.5 !py-1 text-xs" onclick={() => confirmAction='purge'}><Trash2 size={13}/>Purge</button>
              {:else}
                <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" disabled={!downloadProfiles.length || !workerAdmissionEnabled} onclick={startDownload}><Download size={13}/>Download</button>
                <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" onclick={startMove}><Move size={13}/>Move</button>
                <button type="button" class="button danger !min-h-0 !px-2.5 !py-1 text-xs" onclick={() => confirmAction='trash'}><Trash2 size={13}/>Trash</button>
              {/if}
            {/snippet}
          </ExplorerSelectionBar>
        </div>
      {/if}
    </main>
  </div>
</section>
{/if}

{#if !embedded}
  {#if provider==='telegram'}
    <JobTable kind="storage_download,storage_upload,storage_sync" title="Aktivitas Storage Telegram" retryable={true}/>
  {:else if provider==='rclone'}
    <JobTable kind="storage_download,storage_upload,storage_rclone_manage" title="Aktivitas Storage Rclone" retryable={true}/>
  {:else if provider==='transfer'}
    <JobTable kind="storage_transfer" title="Transfer antar endpoint Storage" retryable={true}/>
  {/if}
{/if}
</div>

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={downloadOpen} onclose={() => downloadOpen=false} title="Download ke worker" size="lg">
  <p class="muted mb-2.5 text-xs sm:text-sm">{activeSelectionCount} pilihan dari {provider==='telegram'?'Telegram Storage':`rclone${selectedRcloneRemote?` (${selectedRcloneRemote})`:''}`} akan diunduh rekursif ke worker {worker}. File yang sudah ada tidak ditimpa.</p>
  {#if provider==='telegram'}
    <label class="block text-xs font-bold sm:text-sm">Profil yang akan dicoba oleh TDL
      <select class="field !min-h-0 mt-1 !py-1.5 text-xs sm:text-sm" bind:value={downloadProfile} disabled={!downloadProfiles.length}>
        {#each downloadProfiles as profile (profile)}<option value={profile}>{profile}</option>{/each}
      </select>
    </label>
    <p class="muted mt-1.5 text-xs">Scan terakhir: {downloadReadiness.status === 'ready' ? 'siap' : downloadReadiness.status === 'not_ready' ? `belum siap (${downloadReadiness.reason_code})` : downloadReadiness.status}. Download tetap mencoba command TDL aktual.</p>
    {#if !downloadProfiles.length}<p class="mt-1.5 text-xs text-rose-700 sm:text-sm">Tidak ada profil yang diizinkan untuk akun ini.</p>{/if}
  {:else if rcloneReadiness.status !== 'ready'}
    <p class="rounded-xl bg-amber-50 p-2.5 text-xs text-amber-900 sm:text-sm">Scan terakhir rclone: {rcloneReadiness.reason_code || rcloneReadiness.status}. Download tetap mencoba command rclone aktual.</p>
  {/if}
  <div class="mt-2.5 flex max-h-80 flex-col"><p class="mb-1.5 text-xs font-bold sm:text-sm">Folder tujuan di /workspace</p><WorkspaceExplorer bind:selected={downloadDestinationFolders} single compact={true} {worker}/></div>
  <label class={`mt-2.5 flex cursor-pointer items-start gap-2.5 rounded-xl border border-[var(--line)] p-2.5 text-xs sm:text-sm ${!workerPublicUrl ? 'opacity-50' : ''}`}>
    <input type="checkbox" bind:checked={publishPublicLinks} disabled={!workerPublicUrl}/>
    <span><b>Buat link publik tanpa kedaluwarsa</b><small class="muted mt-0.5 block">Satu link per file berhasil. Atur domain HTTPS worker di Pengaturan Worker terlebih dahulu. Link dapat dicabut dari daftar di halaman Storage.</small></span>
  </label>
  <div class="mt-3.5 flex justify-end gap-2"><button type="button" class="button secondary" onclick={() => downloadOpen=false}>Batal</button><button type="button" class="button" disabled={!workerAdmissionEnabled || !downloadDestinationFolders.length || !activeSelectionCount || downloadSubmitting || (provider==='telegram'&&!downloadProfiles.includes(downloadProfile))} onclick={downloadSelection}><Download size={15}/>{downloadSubmitting?'Membuat job…':'Mulai download'}</button></div>
</Modal>

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={Boolean(linkToRevoke)} onclose={() => !revokeSubmitting&&(linkToRevoke=null)} title="Cabut link dan hapus file worker?" size="sm">
  <p>Link tidak kedaluwarsa, jadi pencabutan menonaktifkannya. File <b>{linkToRevoke?.file_name}</b> akan dihapus dari worker {linkToRevoke?.worker}, termasuk bila file berubah sejak link dibuat.</p>
  <div class="mt-5 flex justify-end gap-2"><button class="button secondary" disabled={revokeSubmitting} onclick={() => linkToRevoke=null}>Batal</button><button class="button danger" disabled={revokeSubmitting} onclick={revokePublicLink}>{revokeSubmitting?'Mencabut…':'Cabut & hapus file'}</button></div>
</Modal>

{#if detail}
  {@const DetailIcon=iconFor(detail)}
  <div class="fixed inset-0 z-40" transition:modalMotion={{ y: 10, duration: 220 }}>
    <button type="button" class="absolute inset-0 cursor-default bg-black/25 p-0" aria-label="Tutup detail file melalui latar" onclick={closeDetail}></button>
    <dialog open bind:this={detailPanel} aria-modal="true" aria-labelledby="storage-detail-title" tabindex="-1" onkeydown={handleDetailKeydown} class="absolute inset-y-0 left-auto right-0 m-0 w-full max-w-md overflow-auto border-0 border-l border-solid border-[var(--line)] bg-[var(--panel)] p-6 shadow-2xl">
      <div class="sticky top-0 -mx-6 -mt-6 z-10 flex items-center justify-between border-b border-[var(--line)] bg-[var(--panel)] px-6 py-4"><h2 id="storage-detail-title" class="text-xl font-black">Detail file</h2><button bind:this={detailCloseButton} type="button" class="button ghost" aria-label="Tutup detail file" onclick={closeDetail}><X size={18}/></button></div>
      <div class="my-8 text-center"><DetailIcon class="mx-auto text-violet-500" size={68}/><h3 class="mt-4 break-words text-lg font-black">{detail.display_name}</h3><p class="muted mt-1 text-sm">{detail.original_name}</p></div>
      <dl class="grid grid-cols-[110px_1fr] gap-y-3 text-sm"><dt class="muted">Lokasi</dt><dd>{detail.folder||'My Drive'}</dd><dt class="muted">Ukuran</dt><dd>{formatBytes(detail.file_size)}</dd><dt class="muted">Keywords</dt><dd>{detail.keywords||'-'}</dd><dt class="muted">{detail.recovered_at?'Profil sumber':'Uploader'}</dt><dd>{detail.owner_profile||'-'}</dd><dt class="muted">Upload</dt><dd>{formatDate(detail.uploaded_at)}</dd><dt class="muted">Caption</dt><dd>{detail.caption_sync_status||'synced'}</dd>{#if detail.recovered_at}<dt class="muted">Pemulihan</dt><dd>Dipulihkan dari profil {detail.recovered_from_profile||'-'} oleh operator {detail.recovered_by_user_id||'-'}</dd>{/if}</dl>
      <div class="mt-8 grid grid-cols-2 gap-2"><button class="button" onclick={() => deliver(detail!)}><Send size={15}/>Kirim Telegram</button><button class="button secondary" onclick={() => copyFileCode(detail!)}><Copy size={15}/>Salin kode file</button><button class="button secondary" onclick={() => beginItemEdit(detail!)}><Pencil size={15}/>Rename / keyword</button><button class="button secondary" onclick={() => {telegramSelection.setSelectedIds([`item:${detail!.id}`]);detail=null;startMove()}}><FolderInput size={15}/>Move</button><button class="button danger col-span-2" onclick={() => {telegramSelection.setSelectedIds([`item:${detail!.id}`]);detail=null;confirmAction=isTrash?'purge':'trash'}}><Trash2 size={15}/>{isTrash?'Purge permanen':'Pindahkan ke Trash'}</button></div>
    </dialog>
  </div>
{/if}

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={createOpen} onclose={() => createOpen=false} title="Folder baru" size="sm"><label class="text-sm font-bold">Nama folder<input class="field mt-2" bind:value={newFolderName} maxlength="120" placeholder="Dokumen 2026"/></label><p class="muted mt-2 text-xs">Maksimal 120 karakter. Slash, titik tunggal, dan karakter kontrol tidak diperbolehkan.</p><div class="mt-5 flex justify-end gap-2"><button class="button secondary" onclick={() => createOpen=false}>Batal</button><button class="button" disabled={!newFolderName.trim() || rcloneMutationSubmitting} onclick={createFolder}>Buat folder</button></div></Modal>

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={Boolean(editRcloneEntry)} onclose={() => {editRcloneEntry=null;newFolderName=''}} title="Rename file atau folder rclone" size="sm"><label class="text-sm font-bold">Nama file atau folder<input class="field mt-2" bind:value={newFolderName} maxlength="120" aria-label="Nama file atau folder"/></label><p class="muted mt-2 text-xs">Benturan nama gagal tanpa menimpa item yang ada.</p><div class="mt-5 flex justify-end gap-2"><button class="button secondary" onclick={() => {editRcloneEntry=null;newFolderName=''}}>Batal</button><button class="button" disabled={!newFolderName.trim() || rcloneMutationSubmitting} onclick={renameRcloneEntry}>Simpan rename</button></div></Modal>

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={Boolean(rcloneConfirmAction)} onclose={() => !rcloneManageSubmitting&&(rcloneConfirmAction=null)} title={rcloneConfirmAction==='purge'?'Hapus permanen?':rcloneConfirmAction==='move'?'Pindahkan item rclone?':rcloneConfirmAction==='trash'?'Pindahkan ke Trash?':rcloneConfirmAction==='restore'?'Pulihkan item?':'Copy item rclone?'} size="md">
  <p class="text-sm">{#if rcloneConfirmAction==='copy'}{selectedRclone.length} item akan disalin ke <b>{rclonePath||'root remote'}</b>. Item tujuan yang bentrok gagal tanpa overwrite.{:else if rcloneConfirmAction==='move'}{selectedRclone.length} item akan dipindahkan langsung ke <b>{rclonePath||'root remote'}</b> pada remote yang sama. Item tujuan yang bentrok gagal tanpa overwrite.{:else if rcloneConfirmAction==='trash'}{selectedRclone.length} item dipindahkan ke Trash. Item dapat dipulihkan selama backend remote mempertahankannya.{:else if rcloneConfirmAction==='restore'}{selectedRclone.length} item akan dipulihkan ke lokasi asal. Google Drive hanya menyediakan restore seluruh item Trash di folder induk secara rekursif; pilih semua item Trash pada folder induk yang sama dalam satu batch. Jika pilihan tidak mencakup seluruh cakupan, job menolak restore agar item lain tidak ikut berubah. Jika satu item pilihan berbenturan dengan item aktif, seluruh grup folder induk itu dibatalkan sebelum restore; grup folder induk lain tetap diproses.{:else if rcloneView==='trash'}{selectedRclone.length} item Trash akan dihapus permanen dan tidak dapat dipulihkan.{:else}Backend remote ini akan menghapus {selectedRclone.length} item secara permanen dan tidak dapat dipulihkan.{/if}</p>
  {#if rcloneConfirmAction==='purge' && (remoteData.backend_type || selectedRcloneRemoteInfo?.type) === 'terabox'}
    <p role="alert" class="mt-3 rounded-xl border border-rose-400 bg-rose-50 p-3 text-xs font-bold text-rose-900 dark:border-rose-800 dark:bg-rose-950/70 dark:text-rose-100">
      PERINGATAN TERABOX: Hapus permanen pada backend TeraBox (bclone) memanggil <code>/api/recycle/clear</code> yang mengosongkan <u>SELURUH Recycle Bin</u> akun TeraBox Anda, bukan hanya item terpilih!
    </p>
  {/if}
  {#if rcloneConfirmAction==='move'}<label class="mt-4 flex cursor-pointer items-start gap-3 rounded-xl border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-100"><input class="mt-1" type="checkbox" bind:checked={rcloneManageConfirmed}/><span>Saya memahami lokasi item pada remote akan dipindahkan ke folder tujuan.</span></label>{/if}
  {#if rcloneConfirmAction==='purge'}<label class="mt-4 block text-sm font-bold">Ketik HAPUS untuk mengonfirmasi<input class="field mt-2" bind:value={rclonePurgeConfirmation} autocomplete="off"/></label>{/if}
  <div class="mt-5 flex justify-end gap-2"><button class="button secondary" disabled={rcloneManageSubmitting} onclick={() => rcloneConfirmAction=null}>Batal</button><button class={`button ${['trash','purge'].includes(rcloneConfirmAction||'')?'danger':''}`} disabled={rcloneManageSubmitting || (rcloneConfirmAction==='move'&&!rcloneManageConfirmed) || (rcloneConfirmAction==='purge'&&rclonePurgeConfirmation!=='HAPUS')} onclick={confirmRcloneManage}>{rcloneManageSubmitting?'Membuat job…':rcloneConfirmAction==='purge'?'Hapus permanen':rcloneConfirmAction==='move'?'Move':rcloneConfirmAction==='trash'?'Pindahkan ke Trash':rcloneConfirmAction==='restore'?'Pulihkan':'Copy'}</button></div>
</Modal>

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={uploadOpen} onclose={() => uploadOpen=false} title="Upload folder workspace" size="lg">
  <p class="muted mb-2.5 text-xs sm:text-sm">{provider==='telegram'?'Upload akan mencoba profil lokal worker ini.':'Upload akan menjalankan command rclone pada worker ini.'} Semua subfolder sumber dipertahankan.</p><TargetPicker purpose="storage" requireProfile={false} requiresVerification={false} readinessRuntime={provider==='telegram'?'storage':'rclone_storage'} bind:worker onWorkerChange={handleWorkerChange}/><div class="mt-2.5 flex max-h-80 flex-col"><WorkspaceExplorer bind:selected={workspaceFolders} single compact={true} {worker}/></div>
  <div class="mt-2.5 grid gap-2.5 sm:grid-cols-2">
    {#if provider==='telegram'}
      <label class="text-xs font-bold sm:text-sm">Tujuan<select class="field !min-h-0 mt-1 !py-1.5 text-xs sm:text-sm" bind:value={destinationId}><option value={null}>My Drive</option>{#each folderOptions as folder}<option value={folder.id}>{folder.path}</option>{/each}</select></label>
    {:else}
      <div class="space-y-2">
        <label class="block text-xs font-bold sm:text-sm">
          Cloud tujuan Rclone
          <select
            class="field !min-h-0 mt-1 !py-1.5 text-xs sm:text-sm"
            value={selectedRcloneRemote}
            disabled={!rcloneWorkerAvailable || rcloneRemotesLoading || !rcloneRemotes.length}
            onchange={(e) => selectRcloneRemote(e.currentTarget.value)}
          >
            {#if !rcloneRemotes.length}
              <option value="">{rcloneRemotesLoading ? 'Memuat daftar cloud…' : 'Remote default'}</option>
            {:else}
              {#each rcloneRemotes as remoteItem (remoteItem.name)}
                <option value={remoteItem.name}>{remoteItem.name} — {rcloneTypeLabel(remoteItem.type)}</option>
              {/each}
            {/if}
          </select>
        </label>
        <div class="rounded-xl border border-[var(--line)] px-2.5 py-2 text-xs sm:text-sm"><b>Tujuan rclone</b><p class="mt-0.5 break-all">{remoteTargetSelected?(`${selectedRcloneRemote?`${selectedRcloneRemote}:`:''}${remoteTarget||'root'}`):'Pilih folder dari tab Rclone'}</p></div>
      </div>
    {/if}
    <label class="text-xs font-bold sm:text-sm">Keywords opsional<input class="field !min-h-0 mt-1 !py-1.5 text-xs sm:text-sm" bind:value={keywords} placeholder="archive, project"/></label>
  </div>
  <label class="mt-2.5 block text-xs font-bold sm:text-sm">Transfer<select class="field !min-h-0 mt-1 !py-1.5 text-xs sm:text-sm" bind:value={transferMode}><option value="copy">Copy · sumber tetap ada</option><option value="move">Move · hapus sumber setelah upload terkonfirmasi</option></select></label>
  {#if transferMode==='move'}<label class="mt-2 flex cursor-pointer items-start gap-2.5 rounded-xl border border-amber-300 bg-amber-50 p-2.5 text-xs text-amber-900 dark:bg-amber-950 dark:text-amber-100 sm:text-sm"><input class="mt-0.5" type="checkbox" bind:checked={confirmMove}/><span>Saya memahami file Workspace akan dihapus satu per satu hanya setelah upload terverifikasi dan file sumber tidak berubah.</span></label>{/if}
  <div class="mt-2.5 flex gap-2 rounded-xl bg-[var(--brand-soft)] p-2.5 text-xs sm:text-sm"><Info class="shrink-0 text-violet-600" size={16}/><p>{provider==='telegram'?'Batch ini hanya dikirim ke Telegram Storage.':'Batch ini hanya dikirim ke rclone; kegagalan tidak dialihkan ke Telegram.'} File yang bertabrakan di remote tidak akan ditimpa.</p></div>
  <div class="mt-3.5 flex justify-end gap-2"><button type="button" class="button secondary" onclick={() => uploadOpen=false}>Batal</button><button type="button" class="button" disabled={!workspaceFolders.length || !workerAdmissionEnabled || (provider==='rclone'&&!remoteTargetSelected) || (transferMode==='move'&&!confirmMove)} onclick={upload}><CloudUpload size={15}/>Mulai upload</button></div>
</Modal>

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={moveOpen} onclose={() => moveOpen=false} title="Pindahkan ke folder" size="md"><label class="text-sm font-bold">Folder tujuan<select class="field mt-2" bind:value={destinationId}><option value={null}>My Drive</option>{#each folderOptions as folder}<option value={folder.id}>{folder.path}</option>{/each}</select></label><div class="mt-5 flex justify-end gap-2"><button class="button secondary" onclick={() => moveOpen=false}>Batal</button><button class="button" onclick={moveSelection}><Move size={16}/>Pindahkan</button></div></Modal>

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={Boolean(editFolder)} onclose={() => editFolder=null} title="Rename folder" size="sm"><label class="text-sm font-bold">Nama folder<input class="field mt-2" bind:value={newFolderName} maxlength="120"/></label><div class="mt-5 flex justify-end gap-2"><button class="button secondary" onclick={() => editFolder=null}>Batal</button><button class="button" onclick={renameFolder}>Simpan</button></div></Modal>

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={Boolean(editItem)} onclose={() => editItem=null} title="Metadata file" size="md"><label class="block text-sm font-bold">Nama tampilan<input class="field mt-2" bind:value={displayName}/></label><label class="mt-4 block text-sm font-bold">Keywords<input class="field mt-2" bind:value={editKeywords} placeholder="keyword, dipisahkan koma"/></label><p class="muted mt-2 text-xs">Lokasi folder diubah melalui aksi Move. Nama file Telegram asli tidak di-upload ulang.</p><div class="mt-5 flex justify-end gap-2"><button class="button secondary" onclick={() => editItem=null}>Batal</button><button class="button" onclick={saveItem}>Simpan</button></div></Modal>

<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={Boolean(confirmAction)} onclose={() => confirmAction=null} title={confirmAction==='purge'?'Hapus permanen?':'Pindahkan ke Trash?'} size="sm"><p>{confirmAction==='purge'?'Message Telegram dan metadata akan dihapus permanen. Aksi ini tidak dapat dipulihkan.':'File/folder tetap dapat direstore selama 30 hari dan message Telegram belum dihapus.'}</p><div class="mt-5 flex justify-end gap-2"><button class="button secondary" onclick={() => confirmAction=null}>Batal</button><button class="button danger" onclick={trashOrPurge}>{confirmAction==='purge'?'Purge permanen':'Pindahkan'}</button></div></Modal>

<style>
  .storage-nav{display:inline-flex;flex-shrink:0;align-items:center;gap:.45rem;border-radius:.65rem;border:1px solid var(--line);background:var(--panel);padding:.4rem .7rem;text-align:left;font-weight:700;color:var(--muted);transition:background .18s,color .18s,border-color .18s}
  .storage-nav:hover,.storage-nav.active{background:var(--brand-soft);color:var(--brand);border-color:transparent}
  @media(min-width:1280px){.storage-nav{display:flex;width:100%;border-color:transparent;background:transparent;padding:.6rem .7rem;gap:.65rem}}
  .view-button{display:grid;height:2.25rem;width:2.25rem;place-items:center;border-radius:.65rem;border:1px solid var(--line);color:var(--muted)}
  .view-button.active{background:var(--brand-soft);color:var(--brand);border-color:transparent}
  .storage-tile{position:relative;min-width:0;border:1px solid var(--line);border-radius:1rem;padding:1rem;background:var(--panel-strong);transition:transform .18s,border-color .18s,box-shadow .18s}
  .storage-tile:hover{transform:translateY(-2px);border-color:color-mix(in srgb,var(--brand) 35%,var(--line));box-shadow:0 10px 24px #0000000c}
  .storage-tile.selected{border-color:var(--brand);background:var(--brand-soft)}
  .storage-row{display:flex;min-width:0;align-items:center;gap:.8rem;padding:.85rem 1rem;transition:background .15s}
  .storage-row:hover{background:var(--brand-soft)}
  @media(prefers-reduced-motion:reduce){.storage-tile,.storage-nav{transition:none}.storage-tile:hover{transform:none}}
</style>
