<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import {
    ArrowLeft,
    Check,
    ChevronDown,
    ChevronRight,
    Cloud,
    Download,
    FileText,
    Film,
    Folder,
    FolderInput,
    FolderPlus,
    KeyRound,
    Link2,
    Pause,
    Pencil,
    Play,
    RefreshCw,
    Save,
    Trash2,
    Users,
    X,
  } from '@lucide/svelte';
  import { api, patch, post, put, remove } from '$lib/api';
  import ExplorerPagination from '$lib/components/ExplorerPagination.svelte';
  import ExplorerSelectionBar from '$lib/components/ExplorerSelectionBar.svelte';
  import ExplorerSelectionToolbar from '$lib/components/ExplorerSelectionToolbar.svelte';
  import PikpakFolderPickerModal from '$lib/components/PikpakFolderPickerModal.svelte';
  import PikpakShareImportPanel from '$lib/components/PikpakShareImportPanel.svelte';
  import SharedLinkListPanel from '$lib/components/SharedLinkListPanel.svelte';
  import PikpakWorkerDownloadModal from '$lib/components/PikpakWorkerDownloadModal.svelte';
  import { createExplorerSelection } from '$lib/explorer-selection.svelte';
  import {
    canPikpakManage,
    canPikpakWrite,
    driveEntryToExplorerEntry,
    formatPikpakBytes,
    formatPikpakEntrySize,
    type Crumb,
    type DriveEntry,
    type SizeFilter,
    type SortMode,
  } from '$lib/pikpak-explorer-utils';
  import {
    buildPikpakTaskBatches,
    cancellablePikpakTasks,
    formatDirectFolderCounts,
    isPikpakTaskPausable,
    isPikpakTaskResumable,
    isPikpakTaskTerminal,
    pausablePikpakTasks,
    resumablePikpakTasks,
    type PikpakTaskBatch,
    type PikpakTaskFolderNode,
    type PikpakTaskGroupSummary,
  } from '$lib/pikpak-task-tree';

  type PikpakTab = 'explorer' | 'share' | 'downloads' | 'accounts';

  type Account = {
    id: string;
    label: string;
    status: string;
    scope?: string[];
    expires_at?: number | null;
    user_type?: number | null;
    quota?: Record<string, string>;
    link_check?: { ok: boolean | null; reason: string };
  };

  type AccountListResponse = {
    items: Account[];
    active_account_id?: string | null;
  };

  type WorkerInfo = {
    name: string;
    enabled?: boolean;
  };

  type PikpakTask = {
    task_key: string;
    gid: string;
    account_id: string;
    file_id: string;
    file_name: string;
    relative_dir: string;
    destination: string;
    expected_size: number;
    status: string;
    cleanup_status?: string;
    cleanup_message?: string;
    reason_code: string;
    reason_message: string;
    captcha_url?: string;
    completed_length: number;
    total_length: number;
    download_speed: number;
  };

  const COOKIE_GUIDANCE =
    'File cookie Netscape tidak didukung oleh PikPak karena web PikPak menyimpan sesi di localStorage, bukan HTTP Cookie. Buat Token pribadi PikPak di pengaturan akun web mypikpak.com lalu tempel di sini.';
  const ACTIVE_TASK_STATUSES = new Set(['pending', 'queued', 'active', 'refreshing']);

  let activeTab = $state<PikpakTab>('explorer');
  let initialTabResolved = $state(false);
  let deepLinkDownloads = $state(false);

  let accounts = $state<Account[]>([]);
  let activeAccountId = $state<string | null>(null);
  let token = $state('');
  let label = $state('');
  let loading = $state(false);
  let submitting = $state(false);
  let busyAccountId = $state('');
  let editingLabelId = $state('');
  let editingLabelValue = $state('');
  let replacingTokenId = $state('');
  let replacingTokenValue = $state('');
  let error = $state('');
  let notice = $state('');

  // Explorer state
  const EXPLORER_PAGE_SIZE = 10;
  let breadcrumbs = $state<Crumb[]>([{ id: '', name: 'Root' }]);
  let entries = $state<DriveEntry[]>([]);
  let loadingFiles = $state(false);
  let filesError = $state('');
  let explorerSeq = 0;

  // Explorer write-action modal state
  let createFolderDialogOpen = $state(false);
  let newFolderName = $state('');
  let createFolderSubmitting = $state(false);
  let createFolderError = $state('');

  let renameTarget = $state<DriveEntry | null>(null);
  let renameValue = $state('');
  let renameSubmitting = $state(false);
  let renameError = $state('');

  let moveDialogOpen = $state(false);
  let moveTargets = $state<DriveEntry[]>([]);
  let moveSubmitting = $state(false);
  let moveError = $state('');

  let trashDialogOpen = $state(false);
  let trashTargets = $state<DriveEntry[]>([]);
  let trashSubmitting = $state(false);
  let trashError = $state('');

  // Workers & download dialog state
  let workers = $state<WorkerInfo[]>([]);
  let downloadDialogOpen = $state(false);
  let downloadTargets = $state<DriveEntry[]>([]);
  let downloadSubmitting = $state(false);
  let downloadError = $state('');

  type PikpakBatchSummary = {
    worker: string;
    batch_id: string;
    job_id?: string;
    account_id?: string;
    account_label?: string;
    target_dir: string;
    phase?: string;
    message?: string;
    sample_names?: string[];
    selected_count?: number;
    total_files: number;
    total_folders: number;
    done_tasks: number;
    error_count?: number;
    total_bytes: number;
    completed_bytes: number;
    download_speed: number;
    percent: number;
    has_active: boolean;
    pausable_count: number;
    resumable_count: number;
    cancellable_count: number;
    all_terminal: boolean;
    cleaned_tasks?: number;
    cleanup_pending_count?: number;
    cleanup_error_count?: number;
    folder_cleanup_status?: string;
    folder_cleanup_message?: string;
    preparing?: boolean;
    error?: string;
    retryable?: boolean;
    created_at: number;
    updated_at: number;
  };

  // Task panel state (2-phase: Ringkasan lintas worker -> Detail 1 batch)
  let taskWorkerFilter = $state('');
  let batchSummaries = $state<PikpakBatchSummary[]>([]);
  const BATCH_PAGE_SIZE = 10;
  let batchPage = $state(0);
  let totalBatchPages = $derived(Math.max(1, Math.ceil(batchSummaries.length / BATCH_PAGE_SIZE)));
  let currentBatchPage = $derived(Math.min(batchPage, totalBatchPages - 1));
  let paginatedBatches = $derived(
    batchSummaries.slice(currentBatchPage * BATCH_PAGE_SIZE, (currentBatchPage + 1) * BATCH_PAGE_SIZE),
  );
  let loadingBatches = $state(false);
  let selectedDetailBatch = $state<PikpakBatchSummary | null>(null);
  let tasks = $state<PikpakTask[]>([]);
  let loadingTasks = $state(false);
  let busyTaskKey = $state('');
  let busyGroupId = $state('');
  let busyBatchKey = $state('');
  let tasksError = $state('');
  let tasksNotice = $state('');
  let convertedBatchKeys = $state<Record<string, boolean>>({});
  let taskPollTimer: ReturnType<typeof setInterval> | null = null;
  let expandedTaskNodes = $state<Record<string, boolean>>({});
  let taskBatches = $derived(buildPikpakTaskBatches(tasks));

  let activeAccount = $derived(accounts.find((a) => a.id === activeAccountId) ?? null);
  let activeAccountValid = $derived(activeAccount?.status === 'valid');
  let canWriteDrive = $derived(
    Boolean(activeAccountValid && canPikpakWrite(activeAccount?.scope))
  );
  let canTrashDrive = $derived(
    Boolean(activeAccountValid && canPikpakManage(activeAccount?.scope))
  );
  let writeDisabledReason = $derived.by(() => {
    if (!activeAccount) return 'Pilih akun PikPak aktif terlebih dahulu.';
    if (!activeAccountValid) return 'Akun aktif memerlukan token baru.';
    if (!canPikpakWrite(activeAccount.scope)) {
      return 'Token akun aktif hanya memiliki izin baca (files:read). Butuh izin files:write atau files:manage.';
    }
    return '';
  });
  let trashDisabledReason = $derived.by(() => {
    if (!activeAccount) return 'Pilih akun PikPak aktif terlebih dahulu.';
    if (!activeAccountValid) return 'Akun aktif memerlukan token baru.';
    if (!canPikpakManage(activeAccount.scope)) {
      return 'Token akun aktif tidak memiliki izin files:manage untuk mengunduh/menghapus otomatis item ke Trash.';
    }
    return '';
  });
  let activeBatchCount = $derived(batchSummaries.filter(isBatchPollingNeeded).length);
  let currentFolder = $derived(breadcrumbs[breadcrumbs.length - 1] ?? { id: '', name: 'Root' });
  let downloadSummary = $derived(
    downloadTargets.length === 1
      ? `Item: ${downloadTargets[0].name}`
      : `${downloadTargets.length} item dipilih`
  );
  let explorerEntries = $derived(entries.map(driveEntryToExplorerEntry));
  const explorerSelection = createExplorerSelection<DriveEntry>(() => explorerEntries, {
    initialPageSize: EXPLORER_PAGE_SIZE,
    initialSortMode: 'name_asc',
  });
  let pageEntries = $derived(explorerSelection.pageEntries.map((item) => item.raw!));
  let selectedEntries = $derived(explorerSelection.selectedEntries.map((item) => item.raw!));

  const formatBytes = formatPikpakBytes;

  function looksLikeNetscapeCookie(raw: string): boolean {
    for (const line of raw.split(/\r?\n/)) {
      const stripped = line.trim();
      if (!stripped) continue;
      const lower = stripped.toLowerCase();
      if (
        lower.startsWith('# netscape http cookie file') ||
        lower.startsWith('# http cookie file') ||
        lower.startsWith('#httponly_')
      ) {
        return true;
      }
      if (!stripped.startsWith('#')) {
        const parts = stripped.split('\t');
        if (
          parts.length >= 7 &&
          ['TRUE', 'FALSE'].includes(parts[1].toUpperCase()) &&
          ['TRUE', 'FALSE'].includes(parts[3].toUpperCase())
        ) {
          return true;
        }
      }
    }
    return false;
  }

  function progressPercent(task: PikpakTask): number {
    if (task.status === 'complete') return 100;
    const total = Number(task.total_length || task.expected_size || 0);
    if (!total) return 0;
    return Math.min(100, Math.round((Number(task.completed_length || 0) / total) * 100));
  }

  function taskStatusLabel(status: string): string {
    const labels: Record<string, string> = {
      pending: 'Menunggu slot',
      queued: 'Antre di Aria2',
      active: 'Mengunduh',
      paused: 'Dijeda',
      refreshing: 'Menyegarkan link',
      captcha_blocked: 'Tertahan captcha',
      complete: 'Selesai',
      skipped: 'Dilewati',
      cancelled: 'Dibatalkan',
      error: 'Gagal',
    };
    return labels[status] || status;
  }

  function stopTaskPolling() {
    if (taskPollTimer !== null) {
      clearInterval(taskPollTimer);
      taskPollTimer = null;
    }
  }

  function isBatchPollingNeeded(batch: PikpakBatchSummary): boolean {
    return (
      Boolean(batch.has_active) ||
      (batch.cleanup_pending_count || 0) > 0 ||
      batch.folder_cleanup_status === 'pending'
    );
  }

  function syncTaskPolling() {
    if (selectedDetailBatch) {
      const hasActive = tasks.some(
        (t) =>
          ACTIVE_TASK_STATUSES.has(t.status) ||
          (t.cleanup_status === 'pending' && (t.status === 'complete' || t.status === 'skipped'))
      );
      if (hasActive && taskPollTimer === null) {
        taskPollTimer = setInterval(() => {
          if (selectedDetailBatch) void loadDetailTasks(selectedDetailBatch, true);
        }, 3000);
      } else if (!hasActive) {
        stopTaskPolling();
      }
      return;
    }
    const activeWorkers = [
      ...new Set(batchSummaries.filter(isBatchPollingNeeded).map((b) => b.worker)),
    ];
    if (activeWorkers.length > 0 && taskPollTimer === null) {
      taskPollTimer = setInterval(() => {
        void loadBatches(true, activeWorkers);
      }, 3000);
    } else if (activeWorkers.length === 0) {
      stopTaskPolling();
    }
  }

  async function loadWorkers() {
    try {
      const data = await api<{ items?: WorkerInfo[]; workers?: WorkerInfo[] }>('/workers');
      const list = data.items || data.workers || [];
      workers = list;
      await loadBatches();
      if (typeof window !== 'undefined') {
        const params = new URLSearchParams(window.location.search);
        const deepWorker = (params.get('worker') || '').trim();
        const deepBatch = (params.get('batch') || '').trim();
        if (deepWorker && deepBatch) {
          deepLinkDownloads = true;
          activeTab = 'downloads';
          initialTabResolved = true;
          const found = batchSummaries.find(
            (b) => b.worker === deepWorker && b.batch_id === deepBatch && !b.preparing
          );
          if (found) {
            openBatchDetail(found);
          } else {
            openBatchDetail({
              worker: deepWorker,
              batch_id: deepBatch,
              target_dir: '',
              total_files: 0,
              total_folders: 0,
              done_tasks: 0,
              total_bytes: 0,
              completed_bytes: 0,
              download_speed: 0,
              percent: 0,
              has_active: true,
              pausable_count: 0,
              resumable_count: 0,
              cancellable_count: 0,
              all_terminal: false,
              created_at: 0,
              updated_at: 0,
            });
          }
        }
      }
    } catch {
      workers = [];
    }
  }

  function batchTargetWorkers(onlyWorkers?: string[]): string[] {
    if (onlyWorkers && onlyWorkers.length > 0) return onlyWorkers;
    if (taskWorkerFilter) return [taskWorkerFilter];
    return workers.filter((w) => w.enabled !== false).map((w) => w.name);
  }

  async function loadBatches(quiet = false, onlyWorkers?: string[]) {
    const targets = batchTargetWorkers(onlyWorkers);
    if (!targets.length) {
      if (!onlyWorkers) batchSummaries = [];
      stopTaskPolling();
      return;
    }
    if (!quiet) loadingBatches = true;
    if (!quiet) tasksError = '';
    try {
      const settled = await Promise.allSettled(
        targets.map(async (workerName) => {
          const data = await api<{ items: Array<Omit<PikpakBatchSummary, 'worker'>> }>(
            `/pikpak/workers/${encodeURIComponent(workerName)}/batches`,
            { quiet }
          );
          return (data.items || []).map((item) => ({ ...item, worker: workerName }));
        })
      );
      const fetched: PikpakBatchSummary[] = [];
      const failedWorkers: string[] = [];
      settled.forEach((res, idx) => {
        if (res.status === 'fulfilled') {
          fetched.push(...res.value);
        } else {
          failedWorkers.push(targets[idx]);
        }
      });
      if (onlyWorkers) {
        const refreshedSet = new Set(targets);
        const kept = batchSummaries.filter((b) => !refreshedSet.has(b.worker));
        batchSummaries = [...kept, ...fetched].sort(
          (a, b) => Number(b.has_active) - Number(a.has_active) || b.created_at - a.created_at
        );
      } else {
        batchSummaries = fetched.sort(
          (a, b) => Number(b.has_active) - Number(a.has_active) || b.created_at - a.created_at
        );
        if (failedWorkers.length === targets.length) {
          tasksError = 'Daftar batch tugas PikPak tidak dapat dimuat.';
        } else if (failedWorkers.length > 0) {
          tasksError = `Sebagian worker tidak terjangkau: ${failedWorkers.join(', ')}`;
        }
      }
      syncTaskPolling();
    } finally {
      if (!quiet) loadingBatches = false;
    }
  }

  async function loadDetailTasks(batch: PikpakBatchSummary, quiet = false) {
    if (!quiet) loadingTasks = true;
    tasksError = '';
    try {
      const data = await api<{ items: PikpakTask[] }>(
        `/pikpak/workers/${encodeURIComponent(batch.worker)}/tasks?batch_id=${encodeURIComponent(batch.batch_id)}`,
        { quiet }
      );
      if (
        !selectedDetailBatch ||
        selectedDetailBatch.worker !== batch.worker ||
        selectedDetailBatch.batch_id !== batch.batch_id
      ) {
        return;
      }
      tasks = data.items || [];
      syncTaskPolling();
    } catch (cause) {
      if (
        !selectedDetailBatch ||
        selectedDetailBatch.worker !== batch.worker ||
        selectedDetailBatch.batch_id !== batch.batch_id
      ) {
        return;
      }
      tasksError = cause instanceof Error ? cause.message : 'Detail tugas PikPak tidak dapat dimuat.';
      stopTaskPolling();
    } finally {
      if (!quiet) loadingTasks = false;
    }
  }

  function openBatchDetail(batch: PikpakBatchSummary) {
    stopTaskPolling();
    selectedDetailBatch = batch;
    tasks = [];
    expandedTaskNodes = {};
    void loadDetailTasks(batch);
  }

  function closeBatchDetail() {
    stopTaskPolling();
    selectedDetailBatch = null;
    tasks = [];
    expandedTaskNodes = {};
    void loadBatches(true);
  }

  function safeCaptchaUrl(raw?: string): string {
    const clean = String(raw || '').trim();
    return /^https:\/\//i.test(clean) ? clean : '';
  }

  async function controlTask(task: PikpakTask, action: 'pause' | 'resume' | 'cancel') {
    const detail = selectedDetailBatch;
    if (!detail || busyTaskKey || busyGroupId) return;
    busyTaskKey = task.task_key;
    tasksError = '';
    try {
      await post<{ item: PikpakTask }>(
        `/pikpak/workers/${encodeURIComponent(detail.worker)}/tasks/${encodeURIComponent(task.task_key)}/${action}`
      );
      await loadDetailTasks(detail, true);
    } catch (cause) {
      tasksError =
        cause instanceof Error ? cause.message : 'Gagal menjalankan aksi tugas PikPak.';
    } finally {
      busyTaskKey = '';
    }
  }

  function formatBatchFileSummary(batch: PikpakBatchSummary): string {
    const names = (batch.sample_names || [])
      .map((name) => String(name || '').trim())
      .filter(Boolean);
    if (!names.length) return '';
    const totalCount = Math.max(
      Number(batch.selected_count || 0),
      Number(batch.total_files || 0),
      names.length,
    );
    const remaining = Math.max(0, totalCount - names.length);
    return remaining > 0 ? `${names.join(', ')} (+${remaining} lainnya)` : names.join(', ');
  }

  async function retryFailedBatch(batch: PikpakBatchSummary) {
    if (!batch.job_id || busyBatchKey) return;
    const key = `${batch.worker}:${batch.batch_id}`;
    busyBatchKey = key;
    tasksError = '';
    try {
      await post<{ accepted: boolean; job_id: string; batch_id: string }>(
        `/pikpak/jobs/${encodeURIComponent(batch.job_id)}/retry`,
        {},
      );
      await loadBatches(true, [batch.worker]);
    } catch (cause) {
      tasksError =
        cause instanceof Error ? cause.message : 'Gagal mengulang batch unduhan.';
    } finally {
      busyBatchKey = '';
    }
  }

  async function queueBatchVideoConvert(batch: PikpakBatchSummary) {
    const targetDir = String(batch.target_dir || '').trim();
    if (!targetDir || !batch.worker || busyBatchKey) return;
    const key = `${batch.worker}:${batch.batch_id}`;
    busyBatchKey = key;
    tasksError = '';
    tasksNotice = '';
    try {
      await post('/utility/jobs', {
        utility: 'video_convert',
        folders: [targetDir],
        worker: batch.worker,
        video_options: {
          codec: 'h265',
          resolution: '720p',
          crf: 23,
          speed: 'veryfast',
          cpu_mode: 'safe',
        },
      });
      convertedBatchKeys = { ...convertedBatchKeys, [key]: true };
      tasksNotice = `Job convert x265 720p CRF 23 masuk antrean untuk ${targetDir} (${batch.worker}).`;
    } catch (cause) {
      tasksError =
        cause instanceof Error ? cause.message : 'Gagal membuat job convert video.';
    } finally {
      busyBatchKey = '';
    }
  }

  async function controlBatchSummary(
    batch: PikpakBatchSummary,
    action: 'pause' | 'resume' | 'cancel',
  ) {
    const key = `${batch.worker}:${batch.batch_id}`;
    if (busyBatchKey) return;
    busyBatchKey = key;
    tasksError = '';
    try {
      await post<{ batch_id: string; action: string; updated: number }>(
        `/pikpak/workers/${encodeURIComponent(batch.worker)}/batches/${action}`,
        { batch_id: batch.batch_id }
      );
      await loadBatches(true, [batch.worker]);
    } catch (cause) {
      tasksError =
        cause instanceof Error ? cause.message : 'Gagal menjalankan aksi batch PikPak.';
    } finally {
      busyBatchKey = '';
    }
  }

  function isBatchExpanded(batch: PikpakTaskBatch<PikpakTask>): boolean {
    if (batch.id in expandedTaskNodes) return expandedTaskNodes[batch.id];
    return true;
  }

  function isFolderExpanded(folder: PikpakTaskFolderNode<PikpakTask>): boolean {
    if (folder.id in expandedTaskNodes) return expandedTaskNodes[folder.id];
    return false;
  }

  function toggleTaskNode(id: string, currentlyExpanded: boolean) {
    expandedTaskNodes = { ...expandedTaskNodes, [id]: !currentlyExpanded };
  }

  function changeTaskWorker() {
    stopTaskPolling();
    selectedDetailBatch = null;
    tasks = [];
    expandedTaskNodes = {};
    batchPage = 0;
    void loadBatches();
  }

  async function controlTaskGroup(
    nodeId: string,
    label: string,
    groupTasks: PikpakTask[],
    action: 'pause' | 'resume' | 'cancel',
  ) {
    const detail = selectedDetailBatch;
    if (!detail || busyTaskKey || busyGroupId) return;
    const eligible =
      action === 'pause'
        ? pausablePikpakTasks(groupTasks)
        : action === 'resume'
          ? resumablePikpakTasks(groupTasks)
          : cancellablePikpakTasks(groupTasks);
    if (!eligible.length) return;
    if (
      action === 'cancel' &&
      typeof window !== 'undefined' &&
      !window.confirm(`Batalkan ${eligible.length} tugas di ${label}?`)
    ) {
      return;
    }
    busyGroupId = nodeId;
    tasksError = '';
    let firstError = '';
    try {
      for (const task of eligible) {
        try {
          await post<{ item: PikpakTask }>(
            `/pikpak/workers/${encodeURIComponent(detail.worker)}/tasks/${encodeURIComponent(task.task_key)}/${action}`
          );
        } catch (cause) {
          if (!firstError) {
            firstError =
              cause instanceof Error ? cause.message : 'Sebagian aksi tugas PikPak gagal.';
          }
        }
      }
      await loadDetailTasks(detail, true);
      if (firstError) tasksError = firstError;
    } finally {
      busyGroupId = '';
    }
  }

  function openDownloadDialog(items: DriveEntry[]) {
    if (!items.length || !activeAccountId || !canTrashDrive) return;
    downloadTargets = items;
    downloadError = '';
    downloadDialogOpen = true;
  }

  function closeDownloadDialog() {
    if (downloadSubmitting) return;
    downloadDialogOpen = false;
    downloadTargets = [];
    downloadError = '';
  }

  async function confirmDownload(target: { worker: string; directory: string }) {
    if (downloadSubmitting || !activeAccountId || !canTrashDrive) return;
    downloadSubmitting = true;
    downloadError = '';
    error = '';
    notice = '';
    try {
      const res = await post<{
        accepted?: boolean;
        job_id?: string;
        worker: string;
        directory?: string;
        account_id: string;
        account_label?: string;
        batch_id?: string;
        items?: Array<{ file_name: string; status: string; reason_code?: string }>;
      }>(`/pikpak/accounts/${encodeURIComponent(activeAccountId)}/downloads`, {
        worker: target.worker,
        directory: target.directory,
        items: downloadTargets.map((item) => ({
          id: item.id,
          kind: item.kind,
          name: item.name,
          size: item.size || 0,
        })),
      });
      const outDir = res.directory || target.directory;
      const outWorker = res.worker || target.worker;
      if (res.accepted) {
        notice = `Permintaan unduhan diterima untuk ${outWorker} → ${outDir}; sumber PikPak otomatis masuk ke Trash setelah selesai.`;
      } else {
        const count = res.items?.length || 0;
        const skipped = (res.items || []).filter((i) => i.status === 'skipped').length;
        notice =
          `Unduhan PikPak dikirim ke ${outWorker} (${outDir}): ${count} item` +
          (skipped ? ` (${skipped} dilewati karena sudah ada).` : '.');
      }
      downloadDialogOpen = false;
      downloadTargets = [];
      explorerSelection.clearSelection();
      selectedDetailBatch = null;
      await loadBatches();
    } catch (cause) {
      downloadError =
        cause instanceof Error ? cause.message : 'Unduhan PikPak gagal dikirim ke Worker.';
    } finally {
      downloadSubmitting = false;
    }
  }

  async function loadFolder(accountId: string | null, folderId: string) {
    const seq = ++explorerSeq;
    filesError = '';
    explorerSelection.resetForFolderChange();
    if (!accountId) {
      entries = [];
      loadingFiles = false;
      return;
    }
    const target = accounts.find((a) => a.id === accountId);
    if (target && target.status !== 'valid') {
      entries = [];
      filesError = 'Akun aktif memerlukan token baru sebelum Explorer PikPak dapat dimuat.';
      loadingFiles = false;
      return;
    }
    loadingFiles = true;
    try {
      const data = await api<{ items: DriveEntry[] }>(
        `/pikpak/accounts/${encodeURIComponent(accountId)}/files?parent_id=${encodeURIComponent(folderId)}`
      );
      if (seq !== explorerSeq) return;
      entries = data.items || [];
    } catch (cause) {
      if (seq !== explorerSeq) return;
      entries = [];
      filesError = cause instanceof Error ? cause.message : 'Isi folder PikPak tidak dapat dimuat.';
      const code = (cause as { code?: string })?.code;
      if (code === 'PIKPAK_TOKEN_REJECTED') {
        await load(false);
      }
    } finally {
      if (seq === explorerSeq) loadingFiles = false;
    }
  }

  async function load(reloadExplorer = true) {
    loading = true;
    try {
      const data = await api<AccountListResponse>('/pikpak/accounts');
      accounts = data.items;
      const nextActive = data.active_account_id ?? data.items[0]?.id ?? null;
      const accountChanged = nextActive !== activeAccountId;
      activeAccountId = nextActive;
      if (!initialTabResolved && !deepLinkDownloads) {
        activeTab = data.items.length > 0 ? 'explorer' : 'accounts';
        initialTabResolved = true;
      }
      if (accountChanged) {
        breadcrumbs = [{ id: '', name: 'Root' }];
        explorerSelection.resetForFolderChange({ clearQuery: true });
      }
      loading = false;
      if (reloadExplorer) {
        await loadFolder(activeAccountId, breadcrumbs[breadcrumbs.length - 1]?.id ?? '');
      }
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Daftar akun PikPak tidak dapat dimuat.';
      loading = false;
    }
  }

  async function openFolder(folder: DriveEntry) {
    if (!activeAccountId) return;
    breadcrumbs = [...breadcrumbs, { id: folder.id, name: folder.name }];
    explorerSelection.resetForFolderChange({ clearQuery: true });
    await loadFolder(activeAccountId, folder.id);
  }

  async function jumpBreadcrumb(index: number) {
    if (!activeAccountId) return;
    breadcrumbs = breadcrumbs.slice(0, index + 1);
    explorerSelection.resetForFolderChange({ clearQuery: true });
    await loadFolder(activeAccountId, breadcrumbs[breadcrumbs.length - 1]?.id ?? '');
  }

  function openCreateFolderDialog() {
    if (!canWriteDrive) return;
    newFolderName = '';
    createFolderError = '';
    createFolderDialogOpen = true;
  }

  function closeCreateFolderDialog() {
    if (createFolderSubmitting) return;
    createFolderDialogOpen = false;
    newFolderName = '';
    createFolderError = '';
  }

  async function confirmCreateFolder() {
    const clean = newFolderName.trim();
    if (!clean || !activeAccountId || createFolderSubmitting) return;
    createFolderSubmitting = true;
    createFolderError = '';
    error = '';
    notice = '';
    try {
      const res = await post<{ item: DriveEntry }>(
        `/pikpak/accounts/${encodeURIComponent(activeAccountId)}/folders`,
        { parent_id: currentFolder.id, name: clean }
      );
      createFolderDialogOpen = false;
      newFolderName = '';
      notice = `Folder "${res.item?.name || clean}" berhasil dibuat.`;
      await loadFolder(activeAccountId, currentFolder.id);
    } catch (cause) {
      createFolderError =
        cause instanceof Error ? cause.message : 'Gagal membuat folder baru di PikPak.';
    } finally {
      createFolderSubmitting = false;
    }
  }

  function openRenameDialog(item: DriveEntry) {
    if (!canWriteDrive) return;
    renameTarget = item;
    renameValue = item.name;
    renameError = '';
  }

  function closeRenameDialog() {
    if (renameSubmitting) return;
    renameTarget = null;
    renameValue = '';
    renameError = '';
  }

  async function confirmRename() {
    const target = renameTarget;
    const clean = renameValue.trim();
    if (!target || !clean || !activeAccountId || renameSubmitting) return;
    renameSubmitting = true;
    renameError = '';
    error = '';
    notice = '';
    try {
      const res = await patch<{ item: DriveEntry }>(
        `/pikpak/accounts/${encodeURIComponent(activeAccountId)}/files/${encodeURIComponent(target.id)}`,
        { name: clean }
      );
      renameTarget = null;
      renameValue = '';
      notice = `Nama item diubah menjadi "${res.item?.name || clean}".`;
      await loadFolder(activeAccountId, currentFolder.id);
    } catch (cause) {
      renameError = cause instanceof Error ? cause.message : 'Gagal mengganti nama item PikPak.';
    } finally {
      renameSubmitting = false;
    }
  }

  function openMoveDialog(items: DriveEntry[]) {
    if (!items.length || !canWriteDrive) return;
    moveTargets = items;
    moveError = '';
    moveDialogOpen = true;
  }

  function closeMoveDialog() {
    if (moveSubmitting) return;
    moveDialogOpen = false;
    moveTargets = [];
    moveError = '';
  }

  async function confirmMove(destination: Crumb) {
    if (!activeAccountId || !moveTargets.length || moveSubmitting) return;
    moveSubmitting = true;
    moveError = '';
    error = '';
    notice = '';
    try {
      const res = await post<{ status: string; task_id?: string; parent_id: string }>(
        `/pikpak/accounts/${encodeURIComponent(activeAccountId)}/files/move`,
        {
          ids: moveTargets.map((item) => item.id),
          parent_id: destination.id,
        }
      );
      const count = moveTargets.length;
      moveDialogOpen = false;
      moveTargets = [];
      explorerSelection.clearSelection();
      notice =
        res.status === 'pending'
          ? `Pemindahan ${count} item ke "${destination.name}" diterima dan sedang diproses di server PikPak${res.task_id ? ` (ID tugas: ${res.task_id})` : ''}. Klik Muat ulang setelah beberapa detik.`
          : `${count} item berhasil dipindahkan ke "${destination.name}".`;
      if (res.status !== 'pending') {
        await loadFolder(activeAccountId, currentFolder.id);
      }
    } catch (cause) {
      moveError = cause instanceof Error ? cause.message : 'Gagal memindahkan item PikPak.';
    } finally {
      moveSubmitting = false;
    }
  }

  function openTrashDialog(items: DriveEntry[]) {
    if (!items.length || !canTrashDrive) return;
    trashTargets = items;
    trashError = '';
    trashDialogOpen = true;
  }

  function closeTrashDialog() {
    if (trashSubmitting) return;
    trashDialogOpen = false;
    trashTargets = [];
    trashError = '';
  }

  async function confirmTrash() {
    if (!activeAccountId || !trashTargets.length || trashSubmitting) return;
    trashSubmitting = true;
    trashError = '';
    error = '';
    notice = '';
    try {
      const res = await post<{ status: string; task_id?: string }>(
        `/pikpak/accounts/${encodeURIComponent(activeAccountId)}/files/trash`,
        { ids: trashTargets.map((item) => item.id) }
      );
      const count = trashTargets.length;
      trashDialogOpen = false;
      trashTargets = [];
      explorerSelection.clearSelection();
      notice =
        res.status === 'pending'
          ? `Penghapusan ${count} item ke Trash diterima dan sedang diproses di server PikPak${res.task_id ? ` (ID tugas: ${res.task_id})` : ''}. Klik Muat ulang setelah beberapa detik.`
          : `${count} item berhasil dipindahkan ke Trash PikPak.`;
      if (res.status !== 'pending') {
        await loadFolder(activeAccountId, currentFolder.id);
      }
    } catch (cause) {
      trashError =
        cause instanceof Error ? cause.message : 'Gagal memindahkan item ke Trash PikPak.';
    } finally {
      trashSubmitting = false;
    }
  }

  async function handleQuickAccountSwitch(event: Event) {
    const nextId = (event.currentTarget as HTMLSelectElement).value;
    const found = accounts.find((a) => a.id === nextId);
    if (found && found.id !== activeAccountId) {
      await activate(found);
    }
  }

  function handleDriveFolderMutated(targetParentId: string) {
    if (activeAccountId && targetParentId === currentFolder.id) {
      void loadFolder(activeAccountId, currentFolder.id);
    }
  }

  function handleShareImportQueued() {
    selectedDetailBatch = null;
    void loadBatches();
  }

  function handleOpenWorkerDownloads(workerName: string) {
    selectedDetailBatch = null;
    taskWorkerFilter = workerName;
    activeTab = 'downloads';
    initialTabResolved = true;
    void loadBatches();
  }

  async function submit() {
    if (submitting) return;
    error = '';
    notice = '';
    submitting = true;
    try {
      const { item, active_account_id } = await post<{
        item: Account;
        active_account_id?: string | null;
      }>('/pikpak/accounts', { token, label });
      token = '';
      label = '';
      if (active_account_id !== undefined) activeAccountId = active_account_id;
      const link = item.link_check;
      notice =
        `Akun ${item.label} tersimpan. ` +
        (link?.ok === true
          ? 'Akses drive OK dan Link unduh berhasil dibuat.'
          : link?.ok === false
            ? 'Akses drive OK, tetapi pembuatan link unduh gagal.'
            : 'Akses drive OK; belum ada file untuk menguji link unduh.');
      await load(true);
    } catch (cause) {
      token = '';
      error = cause instanceof Error ? cause.message : 'Akun PikPak tidak dapat disimpan.';
    } finally {
      submitting = false;
    }
  }

  async function handleCookieFileCheck(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = '';
    if (!file) return;
    error = '';
    notice = '';
    try {
      const text = await file.text();
      if (looksLikeNetscapeCookie(text)) {
        error = COOKIE_GUIDANCE;
        return;
      }
      error =
        'File yang diunggah bukan Token pribadi PikPak. Tempel langsung Token pribadi PikPak di kolom token.';
    } catch {
      error = COOKIE_GUIDANCE;
    }
  }

  async function activate(account: Account) {
    if (busyAccountId) return;
    error = '';
    notice = '';
    busyAccountId = account.id;
    try {
      const res = await post<{ item: Account; active_account_id?: string | null }>(
        `/pikpak/accounts/${encodeURIComponent(account.id)}/activate`
      );
      activeAccountId = res.active_account_id ?? account.id;
      breadcrumbs = [{ id: '', name: 'Root' }];
      explorerSelection.resetForFolderChange({ clearQuery: true });
      notice = `Akun aktif berpindah ke ${account.label}.`;
      await loadFolder(activeAccountId, '');
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal berpindah akun PikPak.';
    } finally {
      busyAccountId = '';
    }
  }

  function startRename(account: Account) {
    editingLabelId = account.id;
    editingLabelValue = account.label;
    replacingTokenId = '';
    replacingTokenValue = '';
  }

  async function saveRename(account: Account) {
    if (busyAccountId) return;
    error = '';
    notice = '';
    busyAccountId = account.id;
    try {
      const { item } = await patch<{ item: Account }>(
        `/pikpak/accounts/${encodeURIComponent(account.id)}`,
        { label: editingLabelValue }
      );
      editingLabelId = '';
      editingLabelValue = '';
      notice = `Label akun diperbarui menjadi ${item.label}.`;
      await load(false);
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal mengubah label akun PikPak.';
    } finally {
      busyAccountId = '';
    }
  }

  function startReplaceToken(account: Account) {
    replacingTokenId = account.id;
    replacingTokenValue = '';
    editingLabelId = '';
    editingLabelValue = '';
  }

  async function saveReplaceToken(account: Account) {
    if (busyAccountId) return;
    error = '';
    notice = '';
    busyAccountId = account.id;
    try {
      const { item } = await put<{ item: Account }>(
        `/pikpak/accounts/${encodeURIComponent(account.id)}/token`,
        { token: replacingTokenValue }
      );
      replacingTokenId = '';
      replacingTokenValue = '';
      notice = `Token akun ${item.label} diperbarui dan valid.`;
      await load(account.id === activeAccountId);
    } catch (cause) {
      replacingTokenValue = '';
      error = cause instanceof Error ? cause.message : 'Gagal mengganti token akun PikPak.';
      await load(false);
    } finally {
      busyAccountId = '';
    }
  }

  async function deleteAccount(account: Account) {
    if (busyAccountId) return;
    error = '';
    notice = '';
    busyAccountId = account.id;
    try {
      const res = await remove<{ deleted: boolean; active_account_id?: string | null }>(
        `/pikpak/accounts/${encodeURIComponent(account.id)}`
      );
      activeAccountId = res.active_account_id ?? null;
      if (editingLabelId === account.id) editingLabelId = '';
      if (replacingTokenId === account.id) {
        replacingTokenId = '';
        replacingTokenValue = '';
      }
      notice = `Akun ${account.label} dihapus.`;
      await load(true);
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal menghapus akun PikPak.';
    } finally {
      busyAccountId = '';
    }
  }

  const statusLabel = (status: string) => (status === 'valid' ? 'Valid' : 'Perlu token baru');
  const tierLabel = (userType?: number | null) =>
    userType === 1 ? 'VIP' : userType === 2 ? 'Free' : userType != null ? 'Standar' : '';
  const expiry = (value?: number | null) => (value ? new Date(value * 1000).toLocaleString() : '-');

  onMount(() => {
    if (typeof window !== 'undefined') {
      const params = new URLSearchParams(window.location.search);
      if ((params.get('worker') || '').trim() && (params.get('batch') || '').trim()) {
        deepLinkDownloads = true;
        activeTab = 'downloads';
        initialTabResolved = true;
      }
    }
    void load(true);
    void loadWorkers();
  });

  onDestroy(() => {
    stopTaskPolling();
  });
</script>

<svelte:window
  onpointerup={explorerSelection.stopDragSelect}
  onpointercancel={explorerSelection.stopDragSelect}
  onblur={explorerSelection.stopDragSelect}
/>

<div class="space-y-6">
  <header class="flex flex-wrap items-start justify-between gap-4">
    <div class="flex flex-wrap items-start gap-3">
      <div
        class="grid size-12 place-items-center rounded-2xl bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-200"
      >
        <Cloud size={23} />
      </div>
      <div>
        <h1 class="text-2xl font-black tracking-tight">PikPak</h1>
        <p class="muted mt-1">
          Kelola drive PikPak, impor link share, dan unduh file/folder ke Worker lewat Aria2.
        </p>
      </div>
    </div>

    {#if accounts.length > 0}
      <div
        class="flex flex-wrap items-center gap-2 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] px-3 py-2 text-xs"
      >
        <label class="muted font-bold" for="pikpak-quick-account">Akun aktif:</label>
        <select
          id="pikpak-quick-account"
          class="field w-44 text-xs"
          aria-label="Pilih akun PikPak aktif"
          value={activeAccountId ?? ''}
          disabled={Boolean(busyAccountId)}
          onchange={(event) => void handleQuickAccountSwitch(event)}
        >
          {#each accounts as acc (acc.id)}
            <option value={acc.id}>
              {acc.label}{acc.status !== 'valid' ? ' (perlu token)' : ''}
            </option>
          {/each}
        </select>
        {#if activeAccount}
          <span
            class="rounded px-1.5 py-0.5 font-bold {activeAccount.status === 'valid'
              ? 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200'
              : 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-200'}"
          >
            {statusLabel(activeAccount.status)}
          </span>
        {/if}
      </div>
    {/if}
  </header>

  <div
    role="tablist"
    aria-label="Navigasi PikPak"
    class="flex flex-wrap gap-2 border-b border-[var(--line)] pb-2"
  >
    <button
      type="button"
      role="tab"
      aria-selected={activeTab === 'explorer'}
      class="button text-xs {activeTab === 'explorer' ? 'primary' : 'secondary'}"
      onclick={() => {
        activeTab = 'explorer';
        initialTabResolved = true;
      }}
    >
      <Folder size={14} /> Explorer
    </button>
    <button
      type="button"
      role="tab"
      aria-selected={activeTab === 'share'}
      class="button text-xs {activeTab === 'share' ? 'primary' : 'secondary'}"
      onclick={() => {
        activeTab = 'share';
        initialTabResolved = true;
      }}
    >
      <Link2 size={14} /> Import Share
    </button>
    <button
      type="button"
      role="tab"
      aria-selected={activeTab === 'downloads'}
      class="button text-xs {activeTab === 'downloads' ? 'primary' : 'secondary'}"
      onclick={() => {
        activeTab = 'downloads';
        initialTabResolved = true;
      }}
    >
      <Download size={14} /> Unduhan Worker
      {#if activeBatchCount > 0}
        <span
          class="rounded-full bg-sky-600 px-1.5 py-0.2 text-[11px] font-bold text-white"
        >
          {activeBatchCount}
        </span>
      {/if}
    </button>
    <button
      type="button"
      role="tab"
      aria-selected={activeTab === 'accounts'}
      class="button text-xs {activeTab === 'accounts' ? 'primary' : 'secondary'}"
      onclick={() => {
        activeTab = 'accounts';
        initialTabResolved = true;
      }}
    >
      <Users size={14} /> Akun ({accounts.length})
    </button>
  </div>

  {#if error}
    <p
      role="alert"
      class="rounded-xl bg-rose-50 p-3 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200"
    >
      {error}
    </p>
  {/if}
  {#if notice}
    <p
      role="status"
      class="rounded-xl bg-emerald-50 p-3 text-sm text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"
    >
      {notice}
    </p>
  {/if}

  {#if activeTab === 'accounts'}
    <section class="grid gap-5 xl:grid-cols-[minmax(20rem,.85fr)_minmax(28rem,1.15fr)]">
      <form
        class="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-4 sm:p-5"
        onsubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <h2 class="text-lg font-extrabold">Tambah akun</h2>
        <label class="block text-sm font-bold" for="pikpak-token">Token pribadi PikPak</label>
        <textarea
          id="pikpak-token"
          class="field"
          rows="4"
          bind:value={token}
          autocomplete="off"
          spellcheck="false"
          disabled={submitting}
          placeholder="eyJ..."
        ></textarea>
        <label class="block text-sm font-bold" for="pikpak-label">Label</label>
        <input
          id="pikpak-label"
          class="field"
          bind:value={label}
          maxlength="80"
          disabled={submitting}
        />
        <p class="muted text-xs">
          Token <code>files:read</code> hanya untuk melihat isi folder. Unduhan PikPak kini
          otomatis menghapus file selesai/terlewati ke Trash, sehingga mengunduh, buat folder, ganti
          nama, pindah, dan hapus ke Trash memerlukan izin <code>files:manage</code> (tambahkan
          <code>files:write</code> / <code>share</code> untuk import share). Akun yang sama (ID
          pengguna PikPak) diperbarui, bukan diduplikasi.
        </p>
        <button
          class="button primary w-full"
          type="submit"
          disabled={submitting || !token.trim() || !label.trim()}
        >
          <Save size={16} />
          {submitting ? 'Memvalidasi…' : 'Simpan & validasi'}
        </button>
        <div class="border-t border-[var(--line)] pt-3">
          <label class="muted block text-xs font-semibold" for="pikpak-cookie-file">
            Cek unggahan berkas teks (.txt)
          </label>
          <input
            id="pikpak-cookie-file"
            class="mt-1 block w-full text-xs"
            type="file"
            accept=".txt,text/plain"
            onchange={handleCookieFileCheck}
          />
        </div>
      </form>

      <div
        class="space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-4 sm:p-5"
      >
        <h2 class="text-lg font-extrabold">Akun tersimpan</h2>
        {#if loading}
          <p class="muted text-sm">Memuat…</p>
        {:else if !accounts.length}
          <p class="muted text-sm">Belum ada akun PikPak.</p>
        {:else}
          <ul class="space-y-2">
            {#each accounts as account (account.id)}
              {@const isActive = account.id === activeAccountId}
              {@const isBusy = busyAccountId === account.id}
              {@const tier = tierLabel(account.user_type)}
              <li
                class="space-y-2 rounded-xl border p-3 text-sm {isActive
                  ? 'border-sky-400 bg-sky-50/40 dark:border-sky-700 dark:bg-sky-950/20'
                  : 'border-[var(--line)]'}"
              >
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex flex-wrap items-center gap-2">
                    <b>{account.label}</b>
                    {#if isActive}
                      <span
                        class="rounded bg-sky-100 px-1.5 py-0.5 text-xs font-bold text-sky-800 dark:bg-sky-950 dark:text-sky-200"
                      >
                        Aktif
                      </span>
                    {/if}
                    {#if tier}
                      <span
                        class="rounded px-1.5 py-0.5 text-xs font-bold {tier === 'VIP'
                          ? 'bg-indigo-100 text-indigo-800 dark:bg-indigo-950 dark:text-indigo-200'
                          : 'bg-[var(--panel)] text-[var(--muted)]'}"
                      >
                        {tier}
                      </span>
                    {/if}
                    <span
                      class="rounded px-1.5 py-0.5 text-xs font-bold {account.status === 'valid'
                        ? 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200'
                        : 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-200'}"
                    >
                      {statusLabel(account.status)}
                    </span>
                  </div>
                  <div class="flex flex-wrap items-center gap-1.5">
                    {#if !isActive}
                      <button
                        type="button"
                        class="button text-xs"
                        aria-label="Gunakan {account.label}"
                        disabled={isBusy}
                        onclick={() => void activate(account)}
                      >
                        <Check size={14} /> Gunakan
                      </button>
                    {/if}
                    <button
                      type="button"
                      class="button text-xs"
                      aria-label="Ubah label {account.label}"
                      disabled={isBusy}
                      onclick={() => startRename(account)}
                    >
                      <Pencil size={14} /> Label
                    </button>
                    <button
                      type="button"
                      class="button text-xs"
                      aria-label="Ganti token {account.label}"
                      disabled={isBusy}
                      onclick={() => startReplaceToken(account)}
                    >
                      <KeyRound size={14} /> Ganti token
                    </button>
                    <button
                      type="button"
                      class="button text-xs text-rose-700 dark:text-rose-300"
                      aria-label="Hapus {account.label}"
                      disabled={isBusy}
                      onclick={() => void deleteAccount(account)}
                    >
                      <Trash2 size={14} /> Hapus
                    </button>
                  </div>
                </div>
                <div class="muted text-xs">
                  <span>{account.id}</span> · berlaku s/d {expiry(account.expires_at)}
                  {#if account.quota?.limit}
                    · {formatBytes(account.quota.usage)} / {formatBytes(account.quota.limit)}
                  {/if}
                  {#if account.scope?.length}
                    · {account.scope.join(' ')}
                  {/if}
                </div>

                {#if editingLabelId === account.id}
                  <form
                    class="flex flex-wrap items-center gap-2 pt-1"
                    onsubmit={(event) => {
                      event.preventDefault();
                      void saveRename(account);
                    }}
                  >
                    <input
                      class="field flex-1 text-xs"
                      aria-label="Label baru {account.label}"
                      bind:value={editingLabelValue}
                      maxlength="80"
                      disabled={isBusy}
                    />
                    <button
                      type="submit"
                      class="button primary text-xs"
                      disabled={isBusy || !editingLabelValue.trim()}
                    >
                      Simpan label
                    </button>
                    <button
                      type="button"
                      class="button text-xs"
                      onclick={() => {
                        editingLabelId = '';
                      }}
                    >
                      Batal
                    </button>
                  </form>
                {/if}

                {#if replacingTokenId === account.id}
                  <form
                    class="space-y-2 pt-1"
                    onsubmit={(event) => {
                      event.preventDefault();
                      void saveReplaceToken(account);
                    }}
                  >
                    <textarea
                      class="field text-xs"
                      rows="3"
                      aria-label="Token baru {account.label}"
                      bind:value={replacingTokenValue}
                      autocomplete="off"
                      spellcheck="false"
                      disabled={isBusy}
                      placeholder="Tempel Token pribadi PikPak baru..."
                    ></textarea>
                    <div class="flex flex-wrap items-center gap-2">
                      <button
                        type="submit"
                        class="button primary text-xs"
                        disabled={isBusy || !replacingTokenValue.trim()}
                      >
                        Simpan token baru
                      </button>
                      <button
                        type="button"
                        class="button text-xs"
                        onclick={() => {
                          replacingTokenId = '';
                          replacingTokenValue = '';
                        }}
                      >
                        Batal
                      </button>
                    </div>
                  </form>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
      </div>
    </section>
  {/if}

  {#if activeTab === 'explorer'}
    <section
      class="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-4 sm:p-5"
    >
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 class="text-lg font-extrabold">Explorer PikPak</h2>
          <p class="muted text-xs">
            {#if activeAccount}
              Akun aktif: <b>{activeAccount.label}</b> ({activeAccount.id})
            {:else}
              Tambahkan dan pilih Akun PikPak di tab Akun untuk menelusuri folder.
            {/if}
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <input
            class="field w-48 text-xs"
            aria-label="Filter nama"
            placeholder="Filter nama di folder ini..."
            value={explorerSelection.query}
            oninput={(event) => explorerSelection.setQuery(event.currentTarget.value)}
            disabled={!activeAccountId}
          />
          <select
            class="field w-40 text-xs"
            aria-label="Filter ukuran"
            value={explorerSelection.sizeFilter}
            onchange={(event) => explorerSelection.setSizeFilter(event.currentTarget.value as SizeFilter)}
            disabled={!activeAccountId}
          >
            <option value="all">Semua ukuran</option>
            <option value="small">&lt; 100 MiB</option>
            <option value="medium">100 MiB – 1 GiB</option>
            <option value="large">&gt; 1 GiB</option>
          </select>
          <select
            class="field w-44 text-xs"
            aria-label="Urutkan"
            value={explorerSelection.sortMode}
            onchange={(event) => explorerSelection.setSortMode(event.currentTarget.value as SortMode)}
            disabled={!activeAccountId}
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
            class="button text-xs"
            disabled={!canWriteDrive}
            title={writeDisabledReason || 'Buat folder baru di folder saat ini'}
            onclick={openCreateFolderDialog}
          >
            <FolderPlus size={14} /> Buat Folder
          </button>
          <button
            type="button"
            class="button text-xs"
            disabled={!activeAccountId || loadingFiles}
            onclick={() => void loadFolder(activeAccountId, currentFolder.id)}
          >
            <RefreshCw size={14} /> Muat ulang
          </button>
        </div>
      </div>

      {#if activeAccountValid && (!canWriteDrive || !canTrashDrive)}
        <p class="rounded-xl bg-amber-50 p-2.5 text-xs text-amber-900 dark:bg-amber-950/60 dark:text-amber-200">
          {#if !canWriteDrive}
            {writeDisabledReason}
          {:else}
            {trashDisabledReason}
          {/if}
        </p>
      {/if}

      <nav aria-label="Breadcrumb PikPak" class="flex flex-wrap items-center gap-1 text-xs">
        {#each breadcrumbs as crumb, index (crumb.id || 'root')}
          {#if index > 0}<span class="muted">/</span>{/if}
          <button
            type="button"
            class="rounded px-2 py-1 font-semibold hover:bg-[var(--panel)] {index ===
            breadcrumbs.length - 1
              ? 'text-[var(--ink)]'
              : 'muted'}"
            onclick={() => void jumpBreadcrumb(index)}
          >
            {crumb.name}
          </button>
        {/each}
      </nav>

      {#if filesError}
        <p
          role="alert"
          class="rounded-xl bg-rose-50 p-3 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200"
        >
          {filesError}
        </p>
      {/if}

      {#if !activeAccountId}
        <p class="muted text-sm">Belum ada akun PikPak aktif.</p>
      {:else if loadingFiles}
        <p class="muted text-sm">Memuat isi folder…</p>
      {:else if !explorerSelection.visibleEntries.length}
        <p class="muted text-sm">
          {explorerSelection.query.trim() || explorerSelection.sizeFilter !== 'all'
            ? 'Tidak ada item yang cocok dengan filter.'
            : 'Folder ini kosong.'}
        </p>
      {:else}
        <ExplorerPagination
          pagination={explorerSelection.pagination}
          showJumpToPage
          testId="pikpak-explorer-pagination"
          onpagechange={explorerSelection.setPage}
        />

        <ExplorerSelectionToolbar
          pageSelectableCount={explorerSelection.pageSelectableEntries.length}
          allMatchingCount={explorerSelection.selectableEntries.length}
          allPageSelected={explorerSelection.allPageSelected}
          allMatchingSelected={explorerSelection.allVisibleSelected}
          ontogglepage={explorerSelection.toggleSelectCurrentPage}
          ontoggleall={explorerSelection.toggleSelectAllMatching}
        />

        <div class="overflow-x-auto">
          <table
            class="w-full text-left text-sm"
            class:select-none={explorerSelection.dragging}
          >
            <thead class="muted border-b border-[var(--line)] text-xs">
              <tr>
                <th class="w-8 py-2 pr-2">
                  <input
                    type="checkbox"
                    aria-label="Pilih semua item"
                    checked={explorerSelection.allPageSelected}
                    onclick={explorerSelection.toggleSelectCurrentPage}
                  />
                </th>
                <th class="py-2 pr-3">Nama</th>
                <th class="py-2 pr-3">Ukuran</th>
                <th class="py-2 pr-3">Diperbarui</th>
                <th class="py-2 text-right">Aksi</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[var(--line)]">
              {#each pageEntries as entry (entry.id)}
                {@const isSelected = explorerSelection.isSelected(entry.id)}
                <tr
                  data-testid="pikpak-explorer-row"
                  data-selected={isSelected ? 'true' : 'false'}
                  class="transition-colors {isSelected
                    ? 'bg-sky-50/75 dark:bg-sky-950/35'
                    : 'hover:bg-[var(--panel)]'}"
                  onpointerdown={(event) => explorerSelection.handleRowPointerDown(entry.id, event)}
                  onpointerenter={() => explorerSelection.handleRowPointerEnter(entry.id)}
                >
                  <td class="py-2.5 pr-2">
                    <input
                      type="checkbox"
                      aria-label="Pilih {entry.name}"
                      checked={isSelected}
                      onclick={(event) => explorerSelection.handleCheckboxClick(entry.id, event)}
                    />
                  </td>
                  <td class="py-2.5 pr-3">
                    {#if entry.kind === 'drive#folder'}
                      <button
                        type="button"
                        class="inline-flex items-center gap-2 font-semibold hover:underline"
                        aria-label="Buka folder {entry.name}"
                        onclick={() => void openFolder(entry)}
                      >
                        <Folder size={16} class="text-amber-600 dark:text-amber-400" />
                        <span data-testid="pikpak-entry-name">{entry.name}</span>
                      </button>
                    {:else}
                      <span class="inline-flex items-center gap-2">
                        <FileText size={16} class="muted" />
                        <span data-testid="pikpak-entry-name">{entry.name}</span>
                      </span>
                    {/if}
                  </td>
                  <td class="muted py-2.5 pr-3 text-xs">
                    {formatPikpakEntrySize(entry)}
                  </td>
                  <td class="muted py-2.5 pr-3 text-xs">
                    {entry.modified_time ? new Date(entry.modified_time).toLocaleString() : '-'}
                  </td>
                  <td class="py-2.5 text-right">
                    <div class="inline-flex flex-wrap items-center justify-end gap-1">
                      <button
                        type="button"
                        class="button text-xs"
                        aria-label="Unduh {entry.name}"
                        disabled={!canTrashDrive}
                        title={trashDisabledReason || `Unduh ${entry.name} ke Worker lalu hapus ke Trash`}
                        onclick={() => openDownloadDialog([entry])}
                      >
                        <Download size={14} /> Download
                      </button>
                      <button
                        type="button"
                        class="button text-xs"
                        aria-label="Ganti nama {entry.name}"
                        disabled={!canWriteDrive}
                        title={writeDisabledReason || `Ganti nama ${entry.name}`}
                        onclick={() => openRenameDialog(entry)}
                      >
                        <Pencil size={13} /> Rename
                      </button>
                      <button
                        type="button"
                        class="button text-xs"
                        aria-label="Pindahkan {entry.name}"
                        disabled={!canWriteDrive}
                        title={writeDisabledReason || `Pindahkan ${entry.name}`}
                        onclick={() => openMoveDialog([entry])}
                      >
                        <FolderInput size={13} /> Pindah
                      </button>
                      <button
                        type="button"
                        class="button text-xs text-rose-700 dark:text-rose-300"
                        aria-label="Hapus ke Trash {entry.name}"
                        disabled={!canTrashDrive}
                        title={trashDisabledReason || `Pindahkan ${entry.name} ke Trash`}
                        onclick={() => openTrashDialog([entry])}
                      >
                        <Trash2 size={13} /> Hapus
                      </button>
                    </div>
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {/if}

      <ExplorerSelectionBar
        summary={explorerSelection.selectionSummary}
        testId="pikpak-explorer-selection-bar"
        clearLabel="Bersihkan pilihan"
        onclear={explorerSelection.clearSelection}
      >
        {#snippet actions()}
          <button
            type="button"
            class="button primary px-2.5 py-1 text-xs"
            disabled={!canTrashDrive}
            title={trashDisabledReason || 'Unduh item terpilih ke Worker lalu hapus ke Trash'}
            onclick={() => openDownloadDialog(selectedEntries)}
          >
            <Download size={14} /> Unduh terpilih ({selectedEntries.length})
          </button>
          <button
            type="button"
            class="button px-2.5 py-1 text-xs"
            disabled={!canWriteDrive}
            title={writeDisabledReason || 'Pindahkan item terpilih'}
            onclick={() => openMoveDialog(selectedEntries)}
          >
            <FolderInput size={14} /> Pindahkan ({selectedEntries.length})
          </button>
          <button
            type="button"
            class="button px-2.5 py-1 text-xs text-rose-700 dark:text-rose-300"
            disabled={!canTrashDrive}
            title={trashDisabledReason || 'Pindahkan item terpilih ke Trash'}
            onclick={() => openTrashDialog(selectedEntries)}
          >
            <Trash2 size={14} /> Hapus ke Trash ({selectedEntries.length})
          </button>
        {/snippet}
      </ExplorerSelectionBar>
    </section>
  {/if}

  {#if activeTab === 'share'}
    <PikpakShareImportPanel
      {activeAccount}
      {workers}
      onqueued={handleShareImportQueued}
      onviewdownloads={handleOpenWorkerDownloads}
    />
    <SharedLinkListPanel
      {workers}
      {activeAccount}
      onqueued={(info) => {
        notice = `${info.count} file dikirim ulang ke worker ${info.worker}.`;
        void loadBatches();
      }}
    />
  {/if}

  {#if activeTab === 'downloads'}
    <section
      class="space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-4 sm:p-5"
    >
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-lg font-extrabold">Tugas Unduhan PikPak</h2>
        <p class="muted text-xs">
          Maks 2 file aktif per akun (split 8) untuk menjaga batas koneksi CDN PikPak. Task yang
          sama juga muncul di tab AriaNg.
        </p>
      </div>
      {#if selectedDetailBatch}
        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="button secondary text-xs"
            onclick={closeBatchDetail}
          >
            <ArrowLeft size={14} /> Kembali ke Ringkasan
          </button>
          <button
            type="button"
            class="button text-xs"
            disabled={loadingTasks}
            onclick={() => selectedDetailBatch && void loadDetailTasks(selectedDetailBatch)}
          >
            <RefreshCw size={14} /> Muat ulang
          </button>
        </div>
      {:else}
        <div class="flex flex-wrap items-center gap-2">
          <select
            class="field w-56 text-xs"
            aria-label="Filter worker tugas PikPak"
            bind:value={taskWorkerFilter}
            onchange={changeTaskWorker}
          >
            <option value="">Semua worker</option>
            {#each workers as w (w.name)}
              <option value={w.name}>
                {w.name}{w.enabled === false ? ' (nonaktif)' : ''}
              </option>
            {/each}
          </select>
          <button
            type="button"
            class="button text-xs"
            disabled={loadingBatches}
            onclick={() => void loadBatches()}
          >
            <RefreshCw size={14} /> Muat ulang
          </button>
        </div>
      {/if}
    </div>

    {#if tasksError}
      <p
        role="alert"
        class="rounded-xl bg-rose-50 p-3 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200"
      >
        {tasksError}
      </p>
    {/if}
    {#if tasksNotice}
      <p
        role="status"
        class="rounded-xl bg-emerald-50 p-3 text-sm text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"
      >
        {tasksNotice}
      </p>
    {/if}

    {#if !selectedDetailBatch}
      {#if loadingBatches}
        <p class="muted text-sm">Memuat ringkasan batch unduhan…</p>
      {:else if !batchSummaries.length}
        <p class="muted text-sm">Belum ada tugas Unduhan PikPak.</p>
      {:else}
        <div class="space-y-3">
          {#each paginatedBatches as batch (`${batch.worker}:${batch.batch_id}`)}
            {@const batchKey = `${batch.worker}:${batch.batch_id}`}
            {@const batchBusy = busyBatchKey === batchKey}
            {@const fileSummary = formatBatchFileSummary(batch)}
            <section class="space-y-2.5 rounded-2xl border border-[var(--line)] bg-[var(--surface-soft)]/30 p-3.5">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="min-w-0 flex-1 space-y-1">
                  <div class="flex min-w-0 flex-wrap items-center gap-2">
                    <Folder size={16} class="shrink-0 text-sky-500" />
                    <span class="break-all font-mono text-xs font-extrabold sm:text-sm">{batch.target_dir}</span>
                    <span class="rounded bg-sky-100 px-2 py-0.5 text-xs font-semibold text-sky-800 dark:bg-sky-950 dark:text-sky-200">
                      {batch.worker}
                    </span>
                    {#if batch.account_label}
                      <span class="rounded bg-violet-100 px-2 py-0.5 text-xs font-semibold text-violet-800 dark:bg-violet-950 dark:text-violet-200">
                        {batch.account_label}
                      </span>
                    {/if}
                    {#if batch.preparing}
                      <span class="rounded bg-amber-100 px-2 py-0.5 text-xs font-semibold text-amber-800 dark:bg-amber-950 dark:text-amber-200">
                        {batch.phase === 'importing_share'
                          ? 'Mengimpor dari link share…'
                          : 'Menyiapkan daftar file…'}
                      </span>
                    {:else if batch.error}
                      <span class="rounded bg-rose-100 px-2 py-0.5 text-xs font-semibold text-rose-800 dark:bg-rose-950 dark:text-rose-200">
                        Gagal
                      </span>
                    {:else if !batch.has_active && ((batch.cleanup_error_count || 0) > 0 || batch.folder_cleanup_status === 'error' || batch.folder_cleanup_status === 'captcha_blocked')}
                      <span
                        class={batch.folder_cleanup_status === 'captcha_blocked'
                          ? 'rounded bg-amber-100 px-2 py-0.5 text-xs font-semibold text-amber-800 dark:bg-amber-950 dark:text-amber-200'
                          : 'rounded bg-rose-100 px-2 py-0.5 text-xs font-semibold text-rose-800 dark:bg-rose-950 dark:text-rose-200'}
                      >
                        {batch.folder_cleanup_status === 'captcha_blocked'
                          ? 'Hapus PikPak tertahan captcha'
                          : 'Gagal hapus di PikPak'}
                      </span>
                    {:else if batch.done_tasks === batch.total_files && ((batch.cleanup_pending_count || 0) > 0 || batch.folder_cleanup_status === 'pending')}
                      <span class="rounded bg-amber-100 px-2 py-0.5 text-xs font-semibold text-amber-800 dark:bg-amber-950 dark:text-amber-200">
                        Membersihkan PikPak…
                      </span>
                    {:else if batch.all_terminal}
                      <span class="rounded bg-emerald-100 px-2 py-0.5 text-xs font-semibold text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">
                        Selesai
                      </span>
                      {#if batch.folder_cleanup_status === 'done' || (batch.cleaned_tasks || 0) > 0}
                        <span class="rounded bg-emerald-100 px-2 py-0.5 text-xs font-semibold text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">
                          Dihapus ke Trash
                        </span>
                      {/if}
                    {/if}
                  </div>
                  {#if fileSummary}
                    <p
                      class="muted flex items-center gap-1.5 text-xs"
                      data-testid="batch-file-summary"
                      title={fileSummary}
                    >
                      <FileText size={13} class="shrink-0" />
                      <span class="truncate">{fileSummary}</span>
                    </p>
                  {/if}
                </div>
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="text-xs font-bold">{batch.percent}%</span>
                  {#if batch.error && batch.retryable && batch.job_id}
                    <button
                      type="button"
                      class="button text-xs"
                      aria-label="Coba lagi batch {batch.worker} {batch.target_dir}"
                      disabled={Boolean(busyBatchKey) && !batchBusy ? true : batchBusy}
                      onclick={() => void retryFailedBatch(batch)}
                    >
                      <RefreshCw size={13} /> Coba lagi
                    </button>
                  {/if}
                  {#if batch.pausable_count > 0}
                    <button
                      type="button"
                      class="button text-xs"
                      aria-label="Jeda batch {batch.worker} {batch.target_dir}"
                      disabled={Boolean(busyBatchKey) && !batchBusy ? true : batchBusy}
                      onclick={() => void controlBatchSummary(batch, 'pause')}
                    >
                      <Pause size={13} /> Jeda
                    </button>
                  {/if}
                  {#if batch.resumable_count > 0}
                    <button
                      type="button"
                      class="button text-xs"
                      aria-label="{(batch.error_count || 0) > 0 ? 'Coba lagi' : 'Lanjutkan'} batch {batch.worker} {batch.target_dir}"
                      disabled={Boolean(busyBatchKey) && !batchBusy ? true : batchBusy}
                      onclick={() => void controlBatchSummary(batch, 'resume')}
                    >
                      {#if (batch.error_count || 0) > 0}
                        <RefreshCw size={13} /> Coba lagi
                      {:else}
                        <Play size={13} /> Lanjutkan
                      {/if}
                    </button>
                  {/if}
                  {#if batch.cancellable_count > 0}
                    <button
                      type="button"
                      class="button text-xs text-rose-700 dark:text-rose-300"
                      aria-label="Batalkan batch {batch.worker} {batch.target_dir}"
                      disabled={Boolean(busyBatchKey) && !batchBusy ? true : batchBusy}
                      onclick={() => void controlBatchSummary(batch, 'cancel')}
                    >
                      <X size={13} /> Batalkan
                    </button>
                  {/if}
                  {#if batch.all_terminal && batch.done_tasks > 0 && !batch.preparing && !batch.error && batch.target_dir}
                    <button
                      type="button"
                      class="button text-xs"
                      aria-label="Convert video batch {batch.worker} {batch.target_dir}"
                      disabled={Boolean(busyBatchKey) || Boolean(convertedBatchKeys[batchKey])}
                      onclick={() => void queueBatchVideoConvert(batch)}
                    >
                      <Film size={13} /> {convertedBatchKeys[batchKey] ? 'Convert dikirim' : 'Convert x265'}
                    </button>
                  {/if}
                  <button
                    type="button"
                    class="button secondary text-xs"
                    aria-label="Detail batch {batch.worker} {batch.target_dir}"
                    disabled={Boolean(batch.preparing) || Boolean(batch.error)}
                    onclick={() => openBatchDetail(batch)}
                  >
                    Detail
                  </button>
                </div>
              </div>
              <div class="h-1.5 w-full overflow-hidden rounded-full bg-[var(--panel)]">
                <div
                  class={`h-full transition-all ${batch.preparing ? 'w-1/3 animate-pulse bg-amber-500' : batch.error ? 'w-full bg-rose-500' : 'bg-sky-500'}`}
                  style={batch.preparing || batch.error ? undefined : `width: ${batch.percent}%`}
                ></div>
              </div>
              {#if batch.preparing}
                <p class="muted text-xs">
                  {batch.message || 'Memindai folder PikPak dan mengirim tugas ke worker di balik layar…'}
                </p>
              {:else if batch.error}
                <p class="text-xs text-rose-700 dark:text-rose-300">{batch.error}</p>
              {:else}
                <div class="muted flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span>{batch.total_files} file · {batch.total_folders} folder</span>
                  <span>
                    {formatBytes(batch.completed_bytes)} / {formatBytes(batch.total_bytes)}
                    {#if batch.download_speed > 0}
                      · {formatBytes(batch.download_speed)}/s
                    {/if}
                  </span>
                </div>
                {#if !batch.has_active && (batch.folder_cleanup_status === 'error' || batch.folder_cleanup_status === 'captcha_blocked') && batch.folder_cleanup_message}
                  <p
                    class={batch.folder_cleanup_status === 'captcha_blocked'
                      ? 'text-xs text-amber-800 dark:text-amber-200'
                      : 'text-xs text-rose-700 dark:text-rose-300'}
                  >
                    {batch.folder_cleanup_message}
                  </p>
                {/if}
              {/if}
            </section>
          {/each}
        </div>
        {#if batchSummaries.length > BATCH_PAGE_SIZE}
          <div class="flex flex-wrap items-center justify-between gap-2 pt-2 text-xs">
            <span class="muted">{batchSummaries.length} batch</span>
            <div class="flex items-center gap-2">
              <button
                type="button"
                class="button secondary !px-2.5 !py-1 text-xs"
                disabled={currentBatchPage === 0}
                onclick={() => { batchPage = Math.max(0, currentBatchPage - 1); }}
              >
                Sebelumnya
              </button>
              <span class="font-semibold">Halaman {currentBatchPage + 1} / {totalBatchPages}</span>
              <button
                type="button"
                class="button secondary !px-2.5 !py-1 text-xs"
                disabled={currentBatchPage + 1 >= totalBatchPages}
                onclick={() => { batchPage = Math.min(totalBatchPages - 1, currentBatchPage + 1); }}
              >
                Berikutnya
              </button>
            </div>
          </div>
        {/if}
      {/if}
    {:else if loadingTasks}
      <p class="muted text-sm">Memuat detail batch {selectedDetailBatch.target_dir}…</p>
    {:else if !tasks.length}
      <p class="muted text-sm">Tidak ada tugas di batch ini.</p>
    {:else}
      {#snippet groupControls(
        nodeId: string,
        kindLabel: string,
        groupLabel: string,
        groupTasks: PikpakTask[],
        summary: PikpakTaskGroupSummary,
      )}
        {@const pausableCount = pausablePikpakTasks(groupTasks).length}
        {@const resumableCount = resumablePikpakTasks(groupTasks).length}
        {@const cancellableCount = cancellablePikpakTasks(groupTasks).length}
        {@const groupBusy = busyGroupId === nodeId || Boolean(busyTaskKey)}
        <div class="flex flex-wrap items-center gap-1.5">
          <span class="text-xs font-bold">{summary.percent}%</span>
          {#if pausableCount > 0}
            <button
              type="button"
              class="button text-xs"
              aria-label="Jeda {kindLabel} {groupLabel}"
              disabled={groupBusy}
              onclick={() => void controlTaskGroup(nodeId, groupLabel, groupTasks, 'pause')}
            >
              <Pause size={13} /> Jeda
            </button>
          {/if}
          {#if resumableCount > 0}
            <button
              type="button"
              class="button text-xs"
              aria-label="Lanjutkan {kindLabel} {groupLabel}"
              disabled={groupBusy}
              onclick={() => void controlTaskGroup(nodeId, groupLabel, groupTasks, 'resume')}
            >
              <Play size={13} /> Lanjutkan
            </button>
          {/if}
          {#if cancellableCount > 0}
            <button
              type="button"
              class="button text-xs text-rose-700 dark:text-rose-300"
              aria-label="Batalkan {kindLabel} {groupLabel}"
              disabled={groupBusy}
              onclick={() => void controlTaskGroup(nodeId, groupLabel, groupTasks, 'cancel')}
            >
              <X size={13} /> Batalkan
            </button>
          {/if}
        </div>
      {/snippet}

      {#snippet groupProgressSummary(summary: PikpakTaskGroupSummary, showTerminalBadge = false)}
        <div class="h-1.5 w-full overflow-hidden rounded-full bg-[var(--panel)]">
          <div class="h-full bg-sky-500 transition-all" style="width: {summary.percent}%"></div>
        </div>
        <div class="muted flex flex-wrap items-center justify-between gap-2 text-xs">
          <span>
            {summary.doneTasks}/{summary.totalTasks} selesai · {formatBytes(summary.completedBytes)} / {formatBytes(summary.totalBytes)}
            {#if summary.downloadSpeed > 0}
              · {formatBytes(summary.downloadSpeed)}/s
            {/if}
          </span>
          {#if showTerminalBadge && summary.allTerminal}
            <span class="rounded bg-emerald-100 px-2 py-0.5 font-semibold text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">
              Selesai
            </span>
          {/if}
        </div>
      {/snippet}

      {#snippet taskItem(task: PikpakTask)}
        {@const pct = progressPercent(task)}
        {@const isTerminal = isPikpakTaskTerminal(task)}
        {@const canPause = isPikpakTaskPausable(task)}
        {@const canResume = isPikpakTaskResumable(task)}
        {@const captchaHref = safeCaptchaUrl(task.captcha_url)}
        {@const taskBusy = busyTaskKey === task.task_key || Boolean(busyGroupId)}
        <li class="space-y-1.5 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-3 text-sm">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="min-w-0">
              <b class="break-all">{task.file_name}</b>
              <span
                class="ml-2 rounded px-1.5 py-0.5 text-xs font-bold {task.status === 'captcha_blocked'
                  ? 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-200'
                  : task.status === 'error'
                    ? 'bg-rose-100 text-rose-800 dark:bg-rose-950 dark:text-rose-200'
                    : 'bg-[var(--panel)] text-[var(--muted)]'}"
              >
                {taskStatusLabel(task.status)}
              </span>
              {#if task.cleanup_status === 'done'}
                <span class="ml-1.5 rounded bg-emerald-100 px-1.5 py-0.5 text-xs font-semibold text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">
                  Dihapus ke Trash
                </span>
              {:else if task.cleanup_status === 'pending' && (task.status === 'complete' || task.status === 'skipped')}
                <span class="ml-1.5 rounded bg-amber-100 px-1.5 py-0.5 text-xs font-semibold text-amber-800 dark:bg-amber-950 dark:text-amber-200">
                  Menunggu hapus PikPak…
                </span>
              {:else if task.cleanup_status === 'captcha_blocked'}
                <span class="ml-1.5 rounded bg-amber-100 px-1.5 py-0.5 text-xs font-semibold text-amber-800 dark:bg-amber-950 dark:text-amber-200">
                  Hapus PikPak tertahan captcha
                </span>
              {:else if task.cleanup_status === 'error'}
                <span class="ml-1.5 rounded bg-rose-100 px-1.5 py-0.5 text-xs font-semibold text-rose-800 dark:bg-rose-950 dark:text-rose-200">
                  Gagal hapus PikPak
                </span>
              {/if}
            </div>
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="text-xs font-bold">{pct}%</span>
              {#if canPause}
                <button
                  type="button"
                  class="button text-xs"
                  aria-label="Jeda {task.file_name}"
                  disabled={taskBusy}
                  onclick={() => void controlTask(task, 'pause')}
                >
                  <Pause size={13} /> Jeda
                </button>
              {/if}
              {#if canResume}
                <button
                  type="button"
                  class="button text-xs"
                  aria-label="Lanjutkan {task.file_name}"
                  disabled={taskBusy}
                  onclick={() => void controlTask(task, 'resume')}
                >
                  <Play size={13} /> Lanjutkan
                </button>
              {/if}
              {#if !isTerminal}
                <button
                  type="button"
                  class="button text-xs text-rose-700 dark:text-rose-300"
                  aria-label="Batalkan {task.file_name}"
                  disabled={taskBusy}
                  onclick={() => void controlTask(task, 'cancel')}
                >
                  <X size={13} /> Batalkan
                </button>
              {/if}
            </div>
          </div>
          <div class="h-1.5 w-full overflow-hidden rounded-full bg-[var(--panel)]">
            <div class="h-full bg-sky-500 transition-all" style="width: {pct}%"></div>
          </div>
          <div class="muted flex flex-wrap items-center justify-between gap-2 text-xs">
            <span>
              {formatBytes(task.completed_length)} / {formatBytes(task.total_length || task.expected_size)}
              {#if task.download_speed > 0}
                · {formatBytes(task.download_speed)}/s
              {/if}
            </span>
            <span class="break-all font-mono">{task.destination}</span>
          </div>
          {#if task.reason_message || captchaHref}
            <p class="text-xs text-amber-700 dark:text-amber-300">
              {task.reason_message}
              {#if captchaHref}
                {' '}
                <a
                  href={captchaHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  class="font-bold underline"
                >
                  Buka verifikasi PikPak
                </a>
              {/if}
            </p>
          {/if}
          {#if task.cleanup_message}
            <p
              class={task.cleanup_status === 'captcha_blocked'
                ? 'text-xs text-amber-800 dark:text-amber-200'
                : 'text-xs text-rose-700 dark:text-rose-300'}
            >
              {task.cleanup_message}
            </p>
          {/if}
        </li>
      {/snippet}

      {#snippet folderNode(folder: PikpakTaskFolderNode<PikpakTask>)}
        {@const expanded = isFolderExpanded(folder)}
        <div class="space-y-2 rounded-xl border border-[var(--line)] p-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <button
              type="button"
              class="flex min-w-0 items-center gap-2 text-left text-sm font-bold hover:opacity-80"
              aria-expanded={expanded}
              aria-label="Toggle folder {folder.name}"
              onclick={() => toggleTaskNode(folder.id, expanded)}
            >
              {#if expanded}
                <ChevronDown size={15} class="shrink-0" />
              {:else}
                <ChevronRight size={15} class="shrink-0" />
              {/if}
              <Folder size={15} class="shrink-0 text-amber-500" />
              <span class="break-all">{folder.name}</span>
              <span class="rounded bg-[var(--panel)] px-2 py-0.5 text-xs font-semibold text-[var(--muted)]">
                {formatDirectFolderCounts(folder.summary)}
              </span>
            </button>
            {@render groupControls(folder.id, 'folder', folder.name, folder.allTasks, folder.summary)}
          </div>
          {@render groupProgressSummary(folder.summary)}
          {#if expanded}
            <div class="space-y-2 border-l-2 border-[var(--line)] pl-3">
              {#if folder.subfolders.length}
                <div class="space-y-2">
                  {#each folder.subfolders as child (child.id)}
                    {@render folderNode(child)}
                  {/each}
                </div>
              {/if}
              {#if folder.directFiles.length}
                <ul class="space-y-2">
                  {#each folder.directFiles as task (task.task_key)}
                    {@render taskItem(task)}
                  {/each}
                </ul>
              {/if}
            </div>
          {/if}
        </div>
      {/snippet}

      <div class="space-y-3">
        {#each taskBatches as batch (batch.id)}
          {@const batchExpanded = isBatchExpanded(batch)}
          <section class="space-y-2.5 rounded-2xl border border-[var(--line)] bg-[var(--surface-soft)]/30 p-3.5">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <button
                type="button"
                class="flex min-w-0 flex-wrap items-center gap-2 text-left text-sm font-extrabold hover:opacity-80"
                aria-expanded={batchExpanded}
                aria-label="Toggle batch {batch.targetDir}"
                onclick={() => toggleTaskNode(batch.id, batchExpanded)}
              >
                {#if batchExpanded}
                  <ChevronDown size={16} class="shrink-0" />
                {:else}
                  <ChevronRight size={16} class="shrink-0" />
                {/if}
                <Folder size={16} class="shrink-0 text-sky-500" />
                <span class="break-all font-mono text-xs sm:text-sm">{batch.targetDir}</span>
                {#if selectedDetailBatch}
                  <span class="rounded bg-sky-100 px-2 py-0.5 text-xs font-semibold text-sky-800 dark:bg-sky-950 dark:text-sky-200">
                    {selectedDetailBatch.worker}
                  </span>
                  {#if selectedDetailBatch.account_label}
                    <span class="rounded bg-violet-100 px-2 py-0.5 text-xs font-semibold text-violet-800 dark:bg-violet-950 dark:text-violet-200">
                      {selectedDetailBatch.account_label}
                    </span>
                  {/if}
                {/if}
                <span class="rounded bg-[var(--panel)] px-2 py-0.5 text-xs font-semibold text-[var(--muted)]">
                  {formatDirectFolderCounts(batch.summary)}
                </span>
              </button>
              {@render groupControls(batch.id, 'batch', batch.targetDir, batch.allTasks, batch.summary)}
            </div>
            {@render groupProgressSummary(batch.summary, true)}
            {#if batchExpanded}
              <div class="space-y-2 pt-1">
                {#each batch.subfolders as folder (folder.id)}
                  {@render folderNode(folder)}
                {/each}
                {#if batch.directFiles.length}
                  <ul class="space-y-2">
                    {#each batch.directFiles as task (task.task_key)}
                      {@render taskItem(task)}
                    {/each}
                  </ul>
                {/if}
              </div>
            {/if}
          </section>
        {/each}
      </div>
    {/if}
  </section>
  {/if}
</div>

<PikpakWorkerDownloadModal
  open={downloadDialogOpen}
  title="Unduh ke Worker (Aria2)"
  confirmLabel="Mulai unduhan"
  summaryText={downloadSummary}
  {workers}
  submitting={downloadSubmitting}
  error={downloadError}
  onclose={closeDownloadDialog}
  onconfirm={confirmDownload}
/>

{#if createFolderDialogOpen}
  <div
    class="fixed inset-0 z-[105] flex items-center justify-center overflow-y-auto bg-black/55 p-3 sm:p-5"
    role="dialog"
    aria-modal="true"
    aria-labelledby="pikpak-create-folder-title"
  >
    <form
      class="w-full max-w-md space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-4 shadow-2xl sm:p-5"
      onsubmit={(event) => {
        event.preventDefault();
        void confirmCreateFolder();
      }}
    >
      <header class="flex items-start justify-between gap-3">
        <div>
          <h2 id="pikpak-create-folder-title" class="text-lg font-extrabold">Buat Folder PikPak</h2>
          <p class="muted mt-1 text-xs">Di dalam: {breadcrumbs.map((c) => c.name).join(' / ')}</p>
        </div>
        <button
          type="button"
          class="button secondary !p-2"
          aria-label="Tutup dialog buat folder"
          disabled={createFolderSubmitting}
          onclick={closeCreateFolderDialog}
        >
          <X size={16} />
        </button>
      </header>

      <div class="space-y-1.5">
        <label class="block text-sm font-bold" for="pikpak-new-folder-name">Nama folder baru</label>
        <input
          id="pikpak-new-folder-name"
          class="field"
          bind:value={newFolderName}
          maxlength="255"
          disabled={createFolderSubmitting}
          placeholder="Masukkan nama folder..."
        />
      </div>

      {#if createFolderError}
        <p
          role="alert"
          class="rounded-xl bg-rose-50 p-3 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200"
        >
          {createFolderError}
        </p>
      {/if}

      <footer class="flex justify-end gap-2">
        <button
          type="button"
          class="button secondary"
          disabled={createFolderSubmitting}
          onclick={closeCreateFolderDialog}
        >
          Batal
        </button>
        <button
          type="submit"
          class="button primary"
          disabled={createFolderSubmitting || !newFolderName.trim()}
        >
          {createFolderSubmitting ? 'Membuat…' : 'Buat Folder'}
        </button>
      </footer>
    </form>
  </div>
{/if}

{#if renameTarget}
  <div
    class="fixed inset-0 z-[105] flex items-center justify-center overflow-y-auto bg-black/55 p-3 sm:p-5"
    role="dialog"
    aria-modal="true"
    aria-labelledby="pikpak-rename-title"
  >
    <form
      class="w-full max-w-md space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-4 shadow-2xl sm:p-5"
      onsubmit={(event) => {
        event.preventDefault();
        void confirmRename();
      }}
    >
      <header class="flex items-start justify-between gap-3">
        <div>
          <h2 id="pikpak-rename-title" class="text-lg font-extrabold">Ganti Nama Item</h2>
          <p class="muted mt-1 break-all text-xs">Item: {renameTarget.name}</p>
        </div>
        <button
          type="button"
          class="button secondary !p-2"
          aria-label="Tutup dialog ganti nama"
          disabled={renameSubmitting}
          onclick={closeRenameDialog}
        >
          <X size={16} />
        </button>
      </header>

      <div class="space-y-1.5">
        <label class="block text-sm font-bold" for="pikpak-rename-input">Nama baru</label>
        <input
          id="pikpak-rename-input"
          class="field"
          bind:value={renameValue}
          maxlength="255"
          disabled={renameSubmitting}
        />
      </div>

      {#if renameError}
        <p
          role="alert"
          class="rounded-xl bg-rose-50 p-3 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200"
        >
          {renameError}
        </p>
      {/if}

      <footer class="flex justify-end gap-2">
        <button
          type="button"
          class="button secondary"
          disabled={renameSubmitting}
          onclick={closeRenameDialog}
        >
          Batal
        </button>
        <button
          type="submit"
          class="button primary"
          disabled={renameSubmitting || !renameValue.trim()}
        >
          {renameSubmitting ? 'Menyimpan…' : 'Simpan nama'}
        </button>
      </footer>
    </form>
  </div>
{/if}

{#if activeAccountId}
  <PikpakFolderPickerModal
    open={moveDialogOpen}
    accountId={activeAccountId}
    title="Pindahkan Item PikPak"
    subtitle={moveTargets.length === 1
      ? `Memindahkan: ${moveTargets[0].name}`
      : `Memindahkan ${moveTargets.length} item terpilih`}
    confirmLabel="Pindahkan ke sini"
    submitting={moveSubmitting}
    externalError={moveError}
    excludedIds={moveTargets.filter((item) => item.kind === 'drive#folder').map((item) => item.id)}
    initialBreadcrumbs={breadcrumbs}
    canCreateFolder={canWriteDrive}
    onclose={closeMoveDialog}
    onconfirm={confirmMove}
    onfoldercreated={handleDriveFolderMutated}
  />
{/if}

{#if trashDialogOpen}
  <div
    class="fixed inset-0 z-[105] flex items-center justify-center overflow-y-auto bg-black/55 p-3 sm:p-5"
    role="dialog"
    aria-modal="true"
    aria-labelledby="pikpak-trash-title"
  >
    <section
      class="w-full max-w-md space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-4 shadow-2xl sm:p-5"
    >
      <header class="flex items-start justify-between gap-3">
        <div>
          <h2 id="pikpak-trash-title" class="text-lg font-extrabold">Hapus ke Trash PikPak</h2>
          <p class="muted mt-1 text-xs">
            Item akan dipindahkan ke Trash (Recycle Bin) PikPak dan masih dapat dipulihkan dari
            web/aplikasi PikPak.
          </p>
        </div>
        <button
          type="button"
          class="button secondary !p-2"
          aria-label="Tutup dialog hapus"
          disabled={trashSubmitting}
          onclick={closeTrashDialog}
        >
          <X size={16} />
        </button>
      </header>

      <div class="rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-3 text-xs">
        <p class="font-bold">{trashTargets.length} item akan dipindahkan ke Trash:</p>
        <ul class="muted mt-1.5 list-disc space-y-0.5 pl-4">
          {#each trashTargets.slice(0, 6) as item (item.id)}
            <li class="break-all">{item.name}</li>
          {/each}
          {#if trashTargets.length > 6}
            <li>…dan {trashTargets.length - 6} item lainnya</li>
          {/if}
        </ul>
      </div>

      {#if trashError}
        <p
          role="alert"
          class="rounded-xl bg-rose-50 p-3 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200"
        >
          {trashError}
        </p>
      {/if}

      <footer class="flex justify-end gap-2">
        <button
          type="button"
          class="button secondary"
          disabled={trashSubmitting}
          onclick={closeTrashDialog}
        >
          Batal
        </button>
        <button
          type="button"
          class="button primary !bg-rose-600 hover:!bg-rose-700"
          disabled={trashSubmitting}
          onclick={() => void confirmTrash()}
        >
          {trashSubmitting ? 'Menghapus…' : 'Pindahkan ke Trash'}
        </button>
      </footer>
    </section>
  </div>
{/if}
