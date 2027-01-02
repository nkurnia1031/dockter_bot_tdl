<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { api } from '$lib/api';
  import {
    ACTIVITY_TABS,
    countByTab,
    fetchUnifiedActivitySnapshot,
    filterAndSortActivityItems,
    type ActivityItem,
    type ActivitySource,
    type ActivityStatusFilter,
    type ActivityTabId,
  } from '$lib/activity-manager.svelte';
  import { applyExplorerRangeSelection } from '$lib/explorer-selection';
  import { gatewayMode } from '$lib/gateway-mode.svelte';
  import {
    archiveGatewayJob,
    buildBatchQuickDownloadOpenOptions,
    cancelGatewayJob,
    cancelGetlinkJob,
    cancelWebRecorderJob,
    collectBatchQuickDownloadTargets,
    controlAria2LinkTask,
    deleteGetlinkJob,
    forceRemoveAria2LinkTask,
    pauseGatewayJob,
    purgeGatewayJob,
    removeWebRecorderJob,
    restoreGatewayJob,
    resumeGatewayJob,
    retryConfirmationMessage,
    retryGatewayJob,
    retryGetlinkJob,
    retryShareDownloadJob,
    retryWebRecorderJob,
    scanWorkerOrphans,
  } from '$lib/job-actions';
  import { jobMonitor } from '$lib/job-monitor.svelte';
  import { formatDuration } from '$lib/job-progress';
  import { formatBytes } from '$lib/presentation';
  import { quickAdd } from '$lib/quick-add.svelte';
  import { quickDownload } from '$lib/quick-download.svelte';
  import { session } from '$lib/session.svelte';
  import ActivityDetailModal from './ActivityDetailModal.svelte';
  import ActivityLogModal from './ActivityLogModal.svelte';
  import {
    Activity,
    Archive,
    ArchiveRestore,
    ChevronLeft,
    ChevronRight,
    Download,
    FileText,
    Pause,
    Play,
    Plus,
    RefreshCw,
    RotateCcw,
    ScanSearch,
    Search,
    Square,
    SquareTerminal,
    Trash2,
    X,
  } from '@lucide/svelte';

  const PAGE_SIZE = 25;
  const FULL_ACTIVE_POLL_MS = 2000;
  const LITE_ACTIVE_POLL_MS = 10_000;
  const IDLE_BACKOFF_MS = [10_000, 20_000, 30_000] as const;

  type ConfirmSpec = {
    title: string;
    message: string;
    confirmLabel: string;
    danger?: boolean;
    run: () => Promise<void>;
  };

  type ContextMenuState = {
    x: number;
    y: number;
    mode: 'single' | 'bulk';
    uid: string;
  };

  const isLite = $derived($gatewayMode === 'lite');

  let allItems = $state<ActivityItem[]>([]);
  let metrics = $state<Record<string, any> | null>(null);
  let unavailableWorkers = $state<string[]>([]);
  let loading = $state(false);
  let refreshingLite = $state(false);
  let scanningOrphans = $state(false);
  let hasLoaded = $state(false);
  let error = $state('');
  let notice = $state('');
  let busyUid = $state('');

  // Filters & navigation
  let activeTab = $state<ActivityTabId>('all');
  let searchQuery = $state('');
  let statusFilter = $state<ActivityStatusFilter>('all');
  let workerFilter = $state('');
  let profileFilter = $state('');
  let showArchived = $state(false);
  let currentPage = $state(1);

  // Selection, Drag Select, Context Menu & Modals
  let focusedUid = $state('');
  let checkedUids = $state<string[]>([]);
  let lastAnchorUid = $state<string | null>(null);
  let dragging = $state(false);
  let dragAnchorUid: string | null = null;
  let dragBaseChecked: string[] = [];
  let dragSelectState = true;
  let pointerDownHandledUid = '';

  let contextMenu = $state<ContextMenuState | null>(null);
  let contextMenuEl = $state<HTMLDivElement | null>(null);
  let detailModalOpen = $state(false);
  let detailModalUid = $state('');
  let logModalOpen = $state(false);
  let logModalUid = $state('');
  let confirmSpec = $state<ConfirmSpec | null>(null);
  let confirmRunning = $state(false);

  let searchInputEl = $state<HTMLInputElement | null>(null);
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let noticeTimer: ReturnType<typeof setTimeout> | null = null;
  let idleStreak = 0;
  let fetchSeq = 0;
  let unmounted = false;

  const tabCounts = $derived(countByTab(allItems, showArchived || statusFilter === 'archived'));

  const filteredItems = $derived(
    filterAndSortActivityItems(allItems, {
      tab: activeTab,
      search: searchQuery,
      statusFilter,
      workerFilter,
      profileFilter,
      showArchived: showArchived || statusFilter === 'archived',
    })
  );

  const pageCount = $derived(Math.max(1, Math.ceil(filteredItems.length / PAGE_SIZE)));
  const clampedPage = $derived(Math.min(Math.max(1, currentPage), pageCount));
  const pageItems = $derived(
    filteredItems.slice((clampedPage - 1) * PAGE_SIZE, clampedPage * PAGE_SIZE)
  );
  const pageItemUids = $derived(pageItems.map((item) => item.uid));

  const focusedItem = $derived(
    focusedUid ? allItems.find((item) => item.uid === focusedUid) || null : null
  );
  const detailModalItem = $derived(
    detailModalUid ? allItems.find((item) => item.uid === detailModalUid) || null : null
  );
  const logModalItem = $derived(
    logModalUid ? allItems.find((item) => item.uid === logModalUid) || null : null
  );
  const contextMenuItem = $derived(
    contextMenu ? allItems.find((item) => item.uid === contextMenu!.uid) || null : null
  );

  const checkedItems = $derived(
    checkedUids.length
      ? allItems.filter((item) => checkedUids.includes(item.uid))
      : []
  );
  const checkedStoppable = $derived(checkedItems.filter((item) => item.canCancel));
  const checkedRetryable = $derived(checkedItems.filter((item) => item.retryable));
  const checkedArchivable = $derived(checkedItems.filter((item) => item.canArchive));
  const checkedRemovable = $derived(checkedItems.filter((item) => item.canRemove || item.canPurge));
  const checkedDownloadableGetlinks = $derived(
    collectBatchQuickDownloadTargets(
      checkedItems
        .filter((item) => item.source === 'getlink')
        .map((item) => item.quickDownloadTarget)
    )
  );

  const allPageChecked = $derived(
    pageItems.length > 0 && pageItems.every((item) => checkedUids.includes(item.uid))
  );

  const availableWorkers = $derived.by(() => {
    const set = new Set<string>();
    for (const item of allItems) {
      if (item.worker && item.worker !== '—') set.add(item.worker);
    }
    return [...set].sort((a, b) => a.localeCompare(b));
  });

  const availableProfiles = $derived.by(() => {
    const set = new Set<string>();
    for (const p of session.profileCatalog || []) {
      if (p?.name) set.add(p.name);
    }
    for (const item of allItems) {
      if (item.profile) set.add(item.profile);
    }
    return [...set].sort((a, b) => a.localeCompare(b));
  });

  const totalActiveCount = $derived(allItems.filter((item) => item.isActive).length);
  const totalFailedCount = $derived(
    allItems.filter((item) => !item.archived && (item.isFailed || item.needsReconcile || item.shareDownload?.status === 'failed')).length
  );
  const totalSpeedBps = $derived(
    allItems.reduce((sum, item) => sum + (item.isActive ? item.speedBps : 0), 0)
  );
  const workerMetrics = $derived<Array<{ worker?: string; status?: string; active_jobs?: number }>>(
    Array.isArray(metrics?.workers) ? metrics.workers : []
  );

  function showNotice(msg: string) {
    notice = msg;
    if (noticeTimer !== null) clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => {
      notice = '';
      noticeTimer = null;
    }, 5500);
  }

  function clearPollTimer() {
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function scheduleNextPoll() {
    clearPollTimer();
    if (unmounted) return;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
    let delayMs: number;
    if (totalActiveCount > 0) {
      idleStreak = 0;
      delayMs = isLite ? LITE_ACTIVE_POLL_MS : FULL_ACTIVE_POLL_MS;
    } else if (isLite) {
      // Gateway Lite ADR 0005: no continuous idle polling
      return;
    } else {
      const idx = Math.max(0, Math.min(IDLE_BACKOFF_MS.length - 1, idleStreak));
      delayMs = IDLE_BACKOFF_MS[idx];
      idleStreak = Math.min(IDLE_BACKOFF_MS.length - 1, idleStreak + 1);
    }
    pollTimer = setTimeout(() => {
      pollTimer = null;
      void refreshAll({ quiet: true, force: false });
    }, delayMs);
  }

  async function refreshAll({ quiet = false, force = false }: { quiet?: boolean; force?: boolean } = {}) {
    if (unmounted || $gatewayMode === null) return;
    const seq = ++fetchSeq;
    loading = true;
    try {
      const snap = await fetchUnifiedActivitySnapshot({
        isLite,
        showArchived: showArchived || statusFilter === 'archived',
        quiet,
        force,
      });
      if (unmounted || seq !== fetchSeq) return;
      allItems = snap.items;
      metrics = snap.metrics;
      unavailableWorkers = snap.unavailableWorkers;
      const present = new Set(snap.items.map((item) => item.uid));
      if (checkedUids.some((uid) => !present.has(uid))) {
        checkedUids = checkedUids.filter((uid) => present.has(uid));
      }
      if (lastAnchorUid && !present.has(lastAnchorUid)) {
        lastAnchorUid = null;
      }
      if (contextMenu && !present.has(contextMenu.uid)) {
        contextMenu = null;
      }
      hasLoaded = true;
      error = '';
    } catch (cause) {
      if (unmounted || seq !== fetchSeq) return;
      if (!quiet) {
        error = cause instanceof Error ? cause.message : 'Gagal memuat daftar aktivitas.';
      }
    } finally {
      if (seq === fetchSeq) {
        loading = false;
        scheduleNextPoll();
      }
    }
  }

  async function handleManualRefresh() {
    if (isLite) {
      refreshingLite = true;
      error = '';
      try {
        await api('/jobs/refresh-active', { method: 'POST', body: JSON.stringify({}) });
        jobMonitor.invalidate();
      } catch (cause) {
        error = cause instanceof Error ? cause.message : 'Gagal menyegarkan progres worker.';
      } finally {
        refreshingLite = false;
      }
    }
    await refreshAll({ quiet: false, force: true });
  }

  async function handleScanOrphans() {
    if (scanningOrphans) return;
    scanningOrphans = true;
    error = '';
    try {
      const res = await scanWorkerOrphans();
      const jobsCount = Number(res.total_cancelled_jobs || 0);
      const batchesCount = Number(res.total_cancelled_pikpak_batches || 0);
      const unavailable = Array.isArray(res.unavailable) ? res.unavailable : [];
      const summary =
        jobsCount === 0 && batchesCount === 0
          ? 'Scan Orphan selesai: tidak ditemukan job orphan aktif.'
          : `Scan Orphan selesai: ${jobsCount} job dan ${batchesCount} batch PikPak/TeraBox dibatalkan.`;
      const suffix = unavailable.length ? ` (Belum terjangkau: ${unavailable.join(', ')})` : '';
      showNotice(`${summary}${suffix}`);
      await refreshAll({ quiet: true, force: true });
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal memindai job orphan di worker.';
    } finally {
      scanningOrphans = false;
    }
  }

  function isInteractiveTarget(target: EventTarget | null): boolean {
    return target instanceof Element && Boolean(target.closest('button, input, a, label, select, textarea'));
  }

  function toggleRowSelection(uid: string, shiftKey = false) {
    const nextSelected = !checkedUids.includes(uid);
    if (shiftKey && lastAnchorUid && pageItemUids.includes(lastAnchorUid) && pageItemUids.includes(uid)) {
      checkedUids = applyExplorerRangeSelection(
        checkedUids,
        pageItemUids,
        lastAnchorUid,
        uid,
        nextSelected
      );
    } else {
      checkedUids = nextSelected
        ? [...checkedUids, uid]
        : checkedUids.filter((id) => id !== uid);
    }
    lastAnchorUid = uid;
    focusedUid = uid;
  }

  function handleCheckboxClick(uid: string, ev: MouseEvent) {
    ev.stopPropagation();
    toggleRowSelection(uid, ev.shiftKey);
  }

  function handleRowPointerDown(item: ActivityItem, ev: PointerEvent) {
    if (ev.pointerType === 'touch' || ev.isPrimary === false) return;
    if (typeof ev.button === 'number' && ev.button !== 0) return;
    if (isInteractiveTarget(ev.target)) return;
    contextMenu = null;

    if (ev.shiftKey && lastAnchorUid && pageItemUids.includes(lastAnchorUid)) {
      ev.preventDefault();
      toggleRowSelection(item.uid, true);
      pointerDownHandledUid = item.uid;
      return;
    }

    ev.preventDefault();
    const nextSelected = !checkedUids.includes(item.uid);
    dragging = true;
    dragAnchorUid = item.uid;
    dragBaseChecked = [...checkedUids];
    dragSelectState = nextSelected;
    checkedUids = applyExplorerRangeSelection(
      dragBaseChecked,
      pageItemUids,
      item.uid,
      item.uid,
      dragSelectState
    );
    lastAnchorUid = item.uid;
    focusedUid = item.uid;
    pointerDownHandledUid = item.uid;
  }

  function handleRowPointerEnter(item: ActivityItem) {
    if (!dragging || !dragAnchorUid) return;
    checkedUids = applyExplorerRangeSelection(
      dragBaseChecked,
      pageItemUids,
      dragAnchorUid,
      item.uid,
      dragSelectState
    );
    lastAnchorUid = item.uid;
    focusedUid = item.uid;
  }

  function stopDragSelect() {
    if (!dragging) return;
    dragging = false;
    dragAnchorUid = null;
    dragBaseChecked = [];
  }

  function handleRowClick(item: ActivityItem, ev: MouseEvent) {
    if (isInteractiveTarget(ev.target)) return;
    if (pointerDownHandledUid === item.uid) {
      pointerDownHandledUid = '';
      return;
    }
    contextMenu = null;
    toggleRowSelection(item.uid, ev.shiftKey);
  }

  function toggleCheckPage() {
    if (allPageChecked) {
      const pageSet = new Set(pageItems.map((i) => i.uid));
      checkedUids = checkedUids.filter((uid) => !pageSet.has(uid));
    } else {
      const merged = new Set([...checkedUids, ...pageItems.map((i) => i.uid)]);
      checkedUids = [...merged];
    }
    lastAnchorUid = null;
  }

  function openRowContextMenu(item: ActivityItem, ev: MouseEvent) {
    ev.preventDefault();
    stopDragSelect();
    pointerDownHandledUid = '';
    focusedUid = item.uid;
    const isBulk = checkedUids.includes(item.uid) && checkedItems.length >= 2;
    const vw = typeof window !== 'undefined' ? window.innerWidth : 1280;
    const vh = typeof window !== 'undefined' ? window.innerHeight : 800;
    const menuW = 248;
    const menuH = isBulk ? 290 : 340;
    const x = Math.max(8, Math.min(ev.clientX, vw - menuW - 8));
    const y = Math.max(8, Math.min(ev.clientY, vh - menuH - 8));
    contextMenu = { x, y, mode: isBulk ? 'bulk' : 'single', uid: item.uid };
  }

  function closeContextMenu() {
    if (contextMenu) contextMenu = null;
  }

  function handleWindowPointerDown(ev: PointerEvent) {
    if (!contextMenu) return;
    if (contextMenuEl && ev.target instanceof Node && contextMenuEl.contains(ev.target)) {
      return;
    }
    contextMenu = null;
  }

  function notifyGlobalMutation(source: ActivityItem['source']) {
    if (typeof window === 'undefined') return;
    if (source === 'aria2') {
      window.dispatchEvent(new CustomEvent('tme3:aria2-tasks-changed'));
    } else if (source === 'web_recorder') {
      window.dispatchEvent(new CustomEvent('tme3:web-recorder-changed'));
    } else {
      window.dispatchEvent(new CustomEvent('tme3:jobs-changed'));
    }
  }

  async function runSingleAction(item: ActivityItem, fn: () => Promise<void>, successMsg: string) {
    busyUid = item.uid;
    error = '';
    try {
      await fn();
      showNotice(successMsg);
      notifyGlobalMutation(item.source);
      await refreshAll({ quiet: true, force: true });
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Aksi gagal dijalankan.';
    } finally {
      busyUid = '';
    }
  }

  function handlePause(item: ActivityItem) {
    closeContextMenu();
    if (item.source === 'gateway' && item.gatewayJob) {
      void runSingleAction(item, async () => { await pauseGatewayJob(item.gatewayJob!); }, 'Permintaan jeda dikirim.');
    } else if (item.source === 'aria2') {
      void runSingleAction(item, async () => { await controlAria2LinkTask(item.worker, item.id, 'pause'); }, 'Task Aria2 dijeda.');
    }
  }

  function handleResume(item: ActivityItem) {
    closeContextMenu();
    if (item.source === 'gateway' && item.gatewayJob) {
      void runSingleAction(item, async () => { await resumeGatewayJob(item.gatewayJob!); }, 'Job dilanjutkan.');
    } else if (item.source === 'aria2') {
      void runSingleAction(item, async () => { await controlAria2LinkTask(item.worker, item.id, 'resume'); }, 'Task Aria2 dilanjutkan.');
    }
  }

  function handleCancel(item: ActivityItem) {
    closeContextMenu();
    confirmSpec = {
      title: 'Hentikan Job / Task',
      message: `Hentikan "${item.title}" (${item.sourceLabel}) sekarang?`,
      confirmLabel: 'Hentikan',
      danger: true,
      run: async () => {
        if (item.source === 'gateway') await cancelGatewayJob(item.id);
        else if (item.source === 'aria2') await controlAria2LinkTask(item.worker, item.id, 'cancel');
        else if (item.source === 'getlink') await cancelGetlinkJob(item.id);
        else if (item.source === 'web_recorder') await cancelWebRecorderJob(item.id);
        showNotice('Permintaan berhenti dikirim.');
        notifyGlobalMutation(item.source);
        await refreshAll({ quiet: true, force: true });
      },
    };
  }

  function handleRetry(item: ActivityItem) {
    closeContextMenu();
    if (item.source === 'gateway' && item.gatewayJob) {
      const warn = retryConfirmationMessage(item.gatewayJob);
      const exec = async () => {
        await retryGatewayJob(item.gatewayJob!);
        showNotice('Retry job masuk antrean.');
        notifyGlobalMutation('gateway');
        await refreshAll({ quiet: true, force: true });
      };
      if (warn) {
        confirmSpec = {
          title: 'Konfirmasi Retry Job',
          message: warn,
          confirmLabel: 'Jalankan Retry',
          run: exec,
        };
      } else {
        void runSingleAction(item, exec, 'Retry job masuk antrean.');
      }
    } else if (item.source === 'aria2') {
      void runSingleAction(
        item,
        async () => { await controlAria2LinkTask(item.worker, item.id, 'retry'); },
        'Retry task Aria2 masuk antrean.'
      );
    } else if (item.source === 'getlink') {
      void runSingleAction(
        item,
        async () => { await retryGetlinkJob(item.id); },
        'Job Getlink dimasukkan kembali ke antrean.'
      );
    } else if (item.source === 'web_recorder') {
      void runSingleAction(
        item,
        async () => { await retryWebRecorderJob(item.id); },
        'Job Rekam Web dimasukkan kembali ke antrean.'
      );
    }
  }

  function handleArchive(item: ActivityItem) {
    closeContextMenu();
    if (item.source !== 'gateway') return;
    void runSingleAction(
      item,
      async () => { await archiveGatewayJob(item.id); },
      'Job diarsipkan.'
    );
  }

  function handleRestore(item: ActivityItem) {
    closeContextMenu();
    if (item.source !== 'gateway') return;
    void runSingleAction(
      item,
      async () => { await restoreGatewayJob(item.id); },
      'Job dipulihkan dari arsip.'
    );
  }

  async function executeForceDeleteForItem(item: ActivityItem): Promise<{ workerWarning?: string }> {
    if (item.source === 'gateway') {
      const res = (await purgeGatewayJob(item.id)) as { worker_cancel_warning?: string | null } | null;
      return { workerWarning: res?.worker_cancel_warning || undefined };
    }
    if (item.source === 'aria2') {
      await forceRemoveAria2LinkTask(item.worker, item.id);
      return {};
    }
    if (item.source === 'getlink') {
      await deleteGetlinkJob(item.id);
      return {};
    }
    await removeWebRecorderJob(item.id);
    return {};
  }

  function handleForceDelete(item: ActivityItem) {
    closeContextMenu();
    const activeWarning = item.isActive
      ? `Item "${item.title}" (${item.sourceLabel}) masih aktif. Proses akan dibatalkan secara best-effort lalu dihapus permanen dari daftar meskipun worker sedang offline.`
      : `Hapus permanen "${item.title}" (${item.sourceLabel}) dari daftar? Tindakan ini tidak dapat dibatalkan.`;
    confirmSpec = {
      title: item.isActive ? 'Batalkan & Hapus Permanen' : 'Hapus Permanen Aktivitas',
      message: activeWarning,
      confirmLabel: item.isActive ? 'Batalkan & Hapus' : 'Hapus Permanen',
      danger: true,
      run: async () => {
        const res = await executeForceDeleteForItem(item);
        if (detailModalUid === item.uid) {
          detailModalOpen = false;
          detailModalUid = '';
        }
        checkedUids = checkedUids.filter((uid) => uid !== item.uid);
        if (res.workerWarning) {
          showNotice('Job dihapus dari Gateway; worker belum terjangkau (Orphan Scanner akan membersihkan saat terhubung).');
        } else if (item.isActive) {
          showNotice('Item aktif dibatalkan dan dihapus permanen.');
        } else {
          showNotice('Item dihapus permanen.');
        }
        notifyGlobalMutation(item.source);
        await refreshAll({ quiet: true, force: true });
      },
    };
  }

  function handleQuickDownload(item: ActivityItem) {
    closeContextMenu();
    if (!item.quickDownloadTarget) return;
    quickDownload.open({
      url: item.quickDownloadTarget.url,
      provider: item.quickDownloadTarget.provider,
      autoInspect: true,
      onQueued: (res) => {
        showNotice(`Unduhan ${res.count} item masuk ke ${res.worker}.`);
        void refreshAll({ quiet: true, force: true });
      },
    });
  }

  function triggerBulkDownload() {
    closeContextMenu();
    const options = buildBatchQuickDownloadOpenOptions(checkedDownloadableGetlinks, (res) => {
      checkedUids = [];
      showNotice(`Unduhan batch ${res.count} item masuk ke ${res.worker}.`);
      void refreshAll({ quiet: true, force: true });
    });
    if (!options) return;
    quickDownload.open(options);
  }

  function handleRetryShareDownload(item: ActivityItem) {
    closeContextMenu();
    const dlJobId = item.shareDownload?.job_id;
    if (!dlJobId) return;
    void runSingleAction(
      item,
      async () => { await retryShareDownloadJob(dlJobId); },
      'Retry unduhan share masuk antrean.'
    );
  }

  function triggerBulkStop() {
    closeContextMenu();
    const targets = [...checkedStoppable];
    if (!targets.length) return;
    confirmSpec = {
      title: `Hentikan ${targets.length} Job Aktif`,
      message: `Kirim permintaan berhenti ke ${targets.length} item aktif yang dipilih?`,
      confirmLabel: `Hentikan (${targets.length})`,
      danger: true,
      run: async () => {
        let ok = 0;
        let fail = 0;
        const mutatedSources = new Set<ActivitySource>();
        for (const item of targets) {
          try {
            if (item.source === 'gateway') await cancelGatewayJob(item.id);
            else if (item.source === 'aria2') await controlAria2LinkTask(item.worker, item.id, 'cancel');
            else if (item.source === 'getlink') await cancelGetlinkJob(item.id);
            else if (item.source === 'web_recorder') await cancelWebRecorderJob(item.id);
            mutatedSources.add(item.source);
            ok += 1;
          } catch {
            fail += 1;
          }
        }
        checkedUids = [];
        for (const src of mutatedSources) notifyGlobalMutation(src);
        showNotice(`Stop bulk: ${ok} berhasil${fail ? `, ${fail} gagal` : ''}.`);
        await refreshAll({ quiet: true, force: true });
      },
    };
  }

  function triggerBulkRetry() {
    closeContextMenu();
    const targets = [...checkedRetryable];
    if (!targets.length) return;
    confirmSpec = {
      title: `Retry ${targets.length} Item Terpilih`,
      message: `Jalankan ulang ${targets.length} item retryable yang dipilih?`,
      confirmLabel: `Retry (${targets.length})`,
      run: async () => {
        let ok = 0;
        let fail = 0;
        const mutatedSources = new Set<ActivitySource>();
        for (const item of targets) {
          try {
            if (item.source === 'gateway' && item.gatewayJob) await retryGatewayJob(item.gatewayJob);
            else if (item.source === 'aria2') await controlAria2LinkTask(item.worker, item.id, 'retry');
            else if (item.source === 'getlink') await retryGetlinkJob(item.id);
            else if (item.source === 'web_recorder') await retryWebRecorderJob(item.id);
            mutatedSources.add(item.source);
            ok += 1;
          } catch {
            fail += 1;
          }
        }
        checkedUids = [];
        for (const src of mutatedSources) notifyGlobalMutation(src);
        showNotice(`Retry bulk: ${ok} berhasil${fail ? `, ${fail} gagal` : ''}.`);
        await refreshAll({ quiet: true, force: true });
      },
    };
  }

  function triggerBulkArchive() {
    closeContextMenu();
    const targets = [...checkedArchivable];
    if (!targets.length) return;
    confirmSpec = {
      title: `Arsipkan ${targets.length} Job`,
      message: `Pindahkan ${targets.length} job terminal ke arsip?`,
      confirmLabel: `Arsipkan (${targets.length})`,
      run: async () => {
        let ok = 0;
        let fail = 0;
        for (const item of targets) {
          try {
            await archiveGatewayJob(item.id);
            ok += 1;
          } catch {
            fail += 1;
          }
        }
        checkedUids = [];
        showNotice(`Arsip bulk: ${ok} berhasil${fail ? `, ${fail} gagal` : ''}.`);
        await refreshAll({ quiet: true, force: true });
      },
    };
  }

  function triggerBulkDelete() {
    closeContextMenu();
    const targets = [...checkedRemovable];
    if (!targets.length) return;
    const activeCount = targets.filter((item) => item.isActive).length;
    const message =
      activeCount > 0
        ? `${activeCount} dari ${targets.length} item terpilih masih aktif. Semua item aktif akan dibatalkan terlebih dahulu (best-effort) lalu seluruh ${targets.length} item dihapus permanen.`
        : `Hapus permanen ${targets.length} item terpilih? Tindakan ini tidak dapat dibatalkan.`;
    confirmSpec = {
      title: activeCount > 0 ? `Batalkan & Hapus ${targets.length} Item` : `Hapus Permanen ${targets.length} Item`,
      message,
      confirmLabel: `Hapus (${targets.length})`,
      danger: true,
      run: async () => {
        let ok = 0;
        let fail = 0;
        const mutatedSources = new Set<ActivitySource>();
        for (const item of targets) {
          try {
            await executeForceDeleteForItem(item);
            if (detailModalUid === item.uid) {
              detailModalOpen = false;
              detailModalUid = '';
            }
            mutatedSources.add(item.source);
            ok += 1;
          } catch {
            fail += 1;
          }
        }
        checkedUids = [];
        for (const src of mutatedSources) notifyGlobalMutation(src);
        showNotice(`Hapus bulk: ${ok} berhasil${fail ? `, ${fail} gagal` : ''}.`);
        await refreshAll({ quiet: true, force: true });
      },
    };
  }

  async function executeConfirm() {
    if (!confirmSpec || confirmRunning) return;
    confirmRunning = true;
    error = '';
    try {
      await confirmSpec.run();
      confirmSpec = null;
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Operasi gagal dijalankan.';
      confirmSpec = null;
    } finally {
      confirmRunning = false;
    }
  }

  function openDetailModal(item: ActivityItem) {
    closeContextMenu();
    detailModalUid = item.uid;
    detailModalOpen = true;
  }

  function openLogModal(item: ActivityItem) {
    closeContextMenu();
    if (isLite || !item.hasLog) return;
    logModalUid = item.uid;
    logModalOpen = true;
  }

  function handleWindowKeydown(event: KeyboardEvent) {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    const target = event.target as HTMLElement | null;
    const tag = target?.tagName?.toLowerCase() || '';
    const inEditable =
      tag === 'input' || tag === 'textarea' || tag === 'select' || Boolean(target?.isContentEditable);

    if (quickAdd.isOpen || quickDownload.isOpen) return;

    if (event.key === 'Escape') {
      if (contextMenu) { contextMenu = null; return; }
      if (confirmSpec) { confirmSpec = null; return; }
      if (logModalOpen) { logModalOpen = false; return; }
      if (detailModalOpen) { detailModalOpen = false; return; }
      if (checkedUids.length) { checkedUids = []; return; }
      if (focusedUid) { focusedUid = ''; return; }
      return;
    }
    if (inEditable || confirmSpec || detailModalOpen || logModalOpen || contextMenu) return;

    if (event.key === '/') {
      event.preventDefault();
      searchInputEl?.focus();
      return;
    }
    if (event.key === 'n') {
      event.preventDefault();
      quickAdd.open({ isLite });
      return;
    }
    if (event.key === 'R' && event.shiftKey) {
      event.preventDefault();
      void handleManualRefresh();
      return;
    }
    if (event.key >= '1' && event.key <= '7') {
      const idx = Number(event.key) - 1;
      const tabDef = ACTIVITY_TABS[idx];
      if (tabDef) {
        event.preventDefault();
        activeTab = tabDef.id;
        currentPage = 1;
      }
      return;
    }
    if (event.key === 'ArrowDown' || event.key === 'j') {
      if (!pageItems.length) return;
      event.preventDefault();
      const idx = pageItems.findIndex((i) => i.uid === focusedUid);
      const next = pageItems[Math.min(pageItems.length - 1, idx + 1)];
      if (next) focusedUid = next.uid;
      return;
    }
    if (event.key === 'ArrowUp' || event.key === 'k') {
      if (!pageItems.length) return;
      event.preventDefault();
      const idx = pageItems.findIndex((i) => i.uid === focusedUid);
      const prev = pageItems[idx <= 0 ? 0 : idx - 1];
      if (prev) focusedUid = prev.uid;
      return;
    }
    if (!focusedItem) return;
    if (event.key === 'Enter') {
      event.preventDefault();
      openDetailModal(focusedItem);
      return;
    }
    if (event.key === 'l' && focusedItem.hasLog && !isLite) {
      event.preventDefault();
      openLogModal(focusedItem);
      return;
    }
    if (event.key === ' ') {
      event.preventDefault();
      toggleRowSelection(focusedItem.uid, event.shiftKey);
      return;
    }
    if (event.key === 'r' && focusedItem.retryable) {
      event.preventDefault();
      handleRetry(focusedItem);
    }
  }

  $effect(() => {
    const _mode = $gatewayMode;
    const _arch = showArchived || statusFilter === 'archived';
    if (_mode !== null) {
      untrack(() => {
        void refreshAll({ quiet: hasLoaded, force: _arch });
      });
    }
  });

  onMount(() => {
    const releaseMonitor = jobMonitor.registerSubscriber();
    const onMutation = () => {
      idleStreak = 0;
      void refreshAll({ quiet: true, force: true });
    };
    const onVisibility = () => {
      if (document.visibilityState === 'visible') {
        idleStreak = 0;
        void refreshAll({ quiet: true, force: false });
      } else {
        clearPollTimer();
      }
    };
    window.addEventListener('tme3:jobs-changed', onMutation);
    window.addEventListener('tme3:aria2-tasks-changed', onMutation);
    window.addEventListener('tme3:web-recorder-changed', onMutation);
    window.addEventListener('tme3:data-mutated', onMutation);
    window.addEventListener('tme3:job-finished', onMutation);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      unmounted = true;
      clearPollTimer();
      if (noticeTimer !== null) clearTimeout(noticeTimer);
      releaseMonitor();
      window.removeEventListener('tme3:jobs-changed', onMutation);
      window.removeEventListener('tme3:aria2-tasks-changed', onMutation);
      window.removeEventListener('tme3:web-recorder-changed', onMutation);
      window.removeEventListener('tme3:data-mutated', onMutation);
      window.removeEventListener('tme3:job-finished', onMutation);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  });
</script>

<svelte:window
  onkeydown={handleWindowKeydown}
  onpointerup={stopDragSelect}
  onpointercancel={stopDragSelect}
  onblur={stopDragSelect}
  onpointerdown={handleWindowPointerDown}
  onscroll={closeContextMenu}
  onresize={closeContextMenu}
/>

<div
  class="activity-viewport-shell flex h-full min-h-0 flex-1 flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)]"
  data-testid="activity-manager"
>
  <!-- Top IDM Action & Filter Toolbar -->
  <div class="flex flex-wrap items-center justify-between gap-1.5 border-b border-[var(--line)] bg-[var(--surface-soft)]/50 px-2.5 py-1.5 text-xs">
    <div class="flex flex-wrap items-center gap-1.5">
      <div class="mr-1 flex items-center gap-1.5">
        <Activity size={16} class="text-sky-500" />
        <h1 class="!m-0 !text-sm !font-extrabold !tracking-tight">Aktivitas</h1>
      </div>

      <button
        type="button"
        class="button primary !min-h-0 !px-2.5 !py-1.5 text-xs"
        onclick={() => quickAdd.open({ isLite })}
      >
        <Plus size={14} />Tambah Job
      </button>

      {#if checkedItems.length > 0}
        <span class="mx-1 h-4 w-px bg-[var(--line)]" aria-hidden="true"></span>
        <span class="rounded bg-sky-500/15 px-2 py-0.5 text-[11px] font-bold text-sky-600 dark:text-sky-300">
          {checkedItems.length} dipilih
        </span>
        {#if checkedDownloadableGetlinks.length > 0}
          <button type="button" class="button primary !min-h-0 !px-2.5 !py-1 text-xs" onclick={triggerBulkDownload}>
            <Download size={12} />Download Batch ({checkedDownloadableGetlinks.length})
          </button>
        {/if}
        {#if checkedStoppable.length > 0}
          <button type="button" class="button danger !min-h-0 !px-2.5 !py-1 text-xs" onclick={triggerBulkStop}>
            <Square size={12} />Stop ({checkedStoppable.length})
          </button>
        {/if}
        {#if checkedRetryable.length > 0}
          <button type="button" class="button primary !min-h-0 !px-2.5 !py-1 text-xs" onclick={triggerBulkRetry}>
            <RotateCcw size={12} />Retry ({checkedRetryable.length})
          </button>
        {/if}
        {#if checkedArchivable.length > 0}
          <button type="button" class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" onclick={triggerBulkArchive}>
            <Archive size={12} />Arsip ({checkedArchivable.length})
          </button>
        {/if}
        {#if checkedRemovable.length > 0}
          <button type="button" class="button danger !min-h-0 !px-2.5 !py-1 text-xs" onclick={triggerBulkDelete}>
            <Trash2 size={12} />Hapus ({checkedRemovable.length})
          </button>
        {/if}
        <button type="button" class="button secondary !min-h-0 !px-2 !py-1 text-xs" onclick={() => { checkedUids = []; lastAnchorUid = null; }}>
          Bersihkan
        </button>
      {/if}
    </div>

    <div class="flex flex-wrap items-center gap-1.5">
      <div class="relative w-40 sm:w-48">
        <Search size={13} class="muted pointer-events-none absolute left-2.5 top-2" />
        <input
          bind:this={searchInputEl}
          type="search"
          class="field !h-8 w-full !pl-8 !py-1 text-xs"
          placeholder="Cari nama, #id, URL… (/)"
          aria-label="Cari aktivitas"
          value={searchQuery}
          oninput={(ev) => { searchQuery = ev.currentTarget.value; currentPage = 1; }}
        />
      </div>

      <select
        class="field !h-8 !w-auto max-w-full !py-1 text-xs"
        aria-label="Filter status aktivitas"
        value={statusFilter}
        onchange={(ev) => { statusFilter = ev.currentTarget.value as ActivityStatusFilter; currentPage = 1; }}
      >
        <option value="all">Semua status</option>
        <option value="active">Aktif</option>
        <option value="failed">Gagal &amp; Perlu Verifikasi</option>
        <option value="succeeded">Selesai</option>
        <option value="cancelled">Dibatalkan</option>
        <option value="archived">Diarsipkan</option>
      </select>

      {#if availableWorkers.length > 1}
        <select
          class="field !h-8 !w-auto max-w-full !py-1 text-xs"
          aria-label="Filter worker aktivitas"
          value={workerFilter}
          onchange={(ev) => { workerFilter = ev.currentTarget.value; currentPage = 1; }}
        >
          <option value="">Semua worker</option>
          {#each availableWorkers as w (w)}
            <option value={w}>{w}</option>
          {/each}
        </select>
      {/if}

      {#if availableProfiles.length > 1}
        <select
          class="field !h-8 !w-auto max-w-full !py-1 text-xs"
          aria-label="Filter profil aktivitas"
          value={profileFilter}
          onchange={(ev) => { profileFilter = ev.currentTarget.value; currentPage = 1; }}
        >
          <option value="">Semua profil</option>
          {#each availableProfiles as p (p)}
            <option value={p}>{p}</option>
          {/each}
        </select>
      {/if}

      <label class="flex cursor-pointer items-center gap-1 rounded-lg border border-[var(--line)] px-2 py-1 text-[11px]">
        <input type="checkbox" bind:checked={showArchived} onchange={() => { currentPage = 1; }} />
        <span>Arsip</span>
      </label>

      <button
        type="button"
        class="button secondary !min-h-0 !h-8 !px-2 !py-1 text-xs"
        disabled={scanningOrphans}
        aria-label="Scan job orphan di semua worker"
        title="Pindai dan batalkan job orphan aktif di semua worker"
        onclick={() => void handleScanOrphans()}
      >
        <ScanSearch size={13} class={scanningOrphans ? 'animate-pulse' : ''} />
        <span class="hidden sm:inline">{scanningOrphans ? 'Memindai…' : 'Scan Orphan'}</span>
      </button>

      <button
        type="button"
        class="button secondary !min-h-0 !h-8 !px-2 !py-1 text-xs"
        disabled={loading || refreshingLite}
        aria-label={isLite ? 'Refresh status worker' : 'Refresh daftar aktivitas'}
        onclick={() => void handleManualRefresh()}
      >
        <RefreshCw size={13} class={loading || refreshingLite ? 'animate-spin' : ''} />
        <span class="hidden sm:inline">{isLite ? 'Refresh worker' : 'Refresh'}</span>
      </button>
    </div>
  </div>

  <!-- 7 Category Tabs (wraps cleanly, never causes horizontal scroll) -->
  <div
    class="flex flex-wrap items-center gap-1 border-b border-[var(--line)] px-2.5 py-1.5 text-xs"
    role="tablist"
    aria-label="Kategori aktivitas"
  >
    {#each ACTIVITY_TABS as tab (tab.id)}
      {@const count = tabCounts[tab.id]}
      {@const isCurrent = activeTab === tab.id}
      <button
        type="button"
        role="tab"
        aria-selected={isCurrent}
        class="flex shrink-0 items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-bold transition-colors {isCurrent
          ? 'bg-sky-500/15 text-sky-600 dark:text-sky-300 border border-sky-500/35'
          : 'text-[var(--muted)] hover:bg-[var(--surface-soft)] border border-transparent'}"
        onclick={() => { activeTab = tab.id; currentPage = 1; }}
      >
        <span>{tab.label}</span>
        <span
          class="rounded-full px-1.5 py-0.2 font-mono text-[10px] {tab.id === 'active' && count > 0
            ? 'bg-sky-500 text-white'
            : 'bg-[var(--panel)] text-[var(--muted)]'}"
        >
          {count}
        </span>
      </button>
    {/each}
  </div>

  <!-- Alerts / Notices -->
  {#if error || notice || unavailableWorkers.length}
    <div class="space-y-1 border-b border-[var(--line)] px-3 py-1.5 text-xs">
      {#if error}
        <div class="flex items-center justify-between gap-2 rounded-lg bg-rose-50 px-2.5 py-1.5 text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">
          <span>{error}</span>
          <button type="button" aria-label="Tutup error" onclick={() => { error = ''; }}><X size={13} /></button>
        </div>
      {/if}
      {#if notice}
        <div class="flex items-center justify-between gap-2 rounded-lg bg-emerald-50 px-2.5 py-1.5 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200" role="status">
          <span>{notice}</span>
          <button type="button" aria-label="Tutup notifikasi" onclick={() => { notice = ''; }}><X size={13} /></button>
        </div>
      {/if}
      {#if unavailableWorkers.length}
        <p class="muted text-[11px]">
          Worker Aria2 belum terjangkau: <span class="font-mono">{unavailableWorkers.join(', ')}</span>
        </p>
      {/if}
    </div>
  {/if}

  <!-- Full-Width Dense Activity Grid (fits strictly within viewport width, zero horizontal scroll) -->
  <div class="min-h-0 flex-1 overflow-y-auto overflow-x-hidden" onscroll={closeContextMenu}>
    {#if loading && !hasLoaded}
      <div class="muted flex items-center justify-center gap-2 py-12 text-xs">
        <RefreshCw size={15} class="animate-spin" />Memuat seluruh aktivitas…
      </div>
    {:else if !pageItems.length}
      <div class="muted py-12 text-center text-xs">
        Tidak ada aktivitas yang cocok dengan filter saat ini.
      </div>
    {:else}
      <table class={`w-full table-fixed border-collapse text-left text-xs ${dragging ? 'select-none' : ''}`}>
        <thead class="sticky top-0 z-10 border-b border-[var(--line)] bg-[var(--panel-strong)] text-[10px] font-bold uppercase tracking-wider text-[var(--muted)]">
          <tr>
            <th class="w-8 px-2 py-2">
              <input
                type="checkbox"
                aria-label="Pilih semua baris halaman ini"
                checked={allPageChecked}
                onchange={toggleCheckPage}
              />
            </th>
            <th class="px-1.5 py-2">Nama / Target</th>
            <th class="w-[88px] px-1.5 py-2 lg:w-[100px]">Status</th>
            <th class="hidden w-[124px] px-1.5 py-2 sm:table-cell lg:w-[152px]">Progres</th>
            <th class="hidden w-[84px] px-1.5 py-2 text-right lg:table-cell">Kecepatan</th>
            <th class="hidden w-[72px] px-1.5 py-2 text-right xl:table-cell">ETA</th>
            <th class="hidden w-[108px] px-1.5 py-2 xl:table-cell">Worker</th>
            <th class="w-[92px] px-2 py-2 text-right sm:w-[104px] lg:w-[124px]">Aksi</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-[var(--line)]">
          {#each pageItems as item (item.uid)}
            {@const isChecked = checkedUids.includes(item.uid)}
            {@const isFocused = focusedUid === item.uid}
            {@const isBusy = busyUid === item.uid}
            <tr
              data-testid="activity-row"
              data-uid={item.uid}
              data-checked={isChecked ? 'true' : 'false'}
              tabindex="0"
              class="cursor-pointer select-none transition-colors {isChecked
                ? 'bg-sky-500/12'
                : isFocused
                  ? 'bg-[var(--surface-soft)]/80'
                  : 'hover:bg-[var(--surface-soft)]/60'}"
              onpointerdown={(ev) => handleRowPointerDown(item, ev)}
              onpointerenter={() => handleRowPointerEnter(item)}
              onclick={(ev) => handleRowClick(item, ev)}
              oncontextmenu={(ev) => openRowContextMenu(item, ev)}
              onkeydown={(ev) => {
                if (ev.target !== ev.currentTarget) return;
                if (ev.key === 'Enter') {
                  ev.preventDefault();
                  focusedUid = item.uid;
                  openDetailModal(item);
                } else if (ev.key === ' ') {
                  ev.preventDefault();
                  toggleRowSelection(item.uid, ev.shiftKey);
                }
              }}
              ondblclick={(ev) => {
                if (isInteractiveTarget(ev.target)) return;
                openDetailModal(item);
              }}
            >
              <td class="px-2 py-1.5 align-middle">
                <input
                  type="checkbox"
                  aria-label={`Pilih ${item.title}`}
                  checked={isChecked}
                  onclick={(ev) => handleCheckboxClick(item.uid, ev)}
                  onchange={() => {}}
                />
              </td>

              <td class="min-w-0 px-1.5 py-1.5 align-middle">
                <div class="flex min-w-0 items-center gap-1.5">
                  <span class="shrink-0 rounded bg-[var(--surface-soft)] px-1 py-0.5 font-mono text-[9px] font-bold uppercase text-[var(--muted)]">
                    {item.sourceLabel}
                  </span>
                  <span class="min-w-0 truncate font-bold" title={item.title}>{item.title}</span>
                </div>
                <div class="muted mt-0.5 truncate font-mono text-[10px]" title={item.subtitle}>
                  {item.subtitle}
                </div>
                <div class="muted mt-0.5 truncate font-mono text-[10px] sm:hidden" title={item.progressText}>
                  {item.progressText}
                </div>
              </td>

              <td class="overflow-hidden px-1.5 py-1.5 align-middle">
                <div class="flex min-w-0 flex-wrap items-center gap-1">
                  <span class={`${item.badgeClass} max-w-full truncate`} title={item.statusLabel}>{item.statusLabel}</span>
                  {#each item.extraBadges.slice(0, 1) as badge}
                    <span class="max-w-full truncate rounded border border-[var(--line)] px-1 py-0.2 text-[9px] font-semibold" title={badge}>{badge}</span>
                  {/each}
                </div>
              </td>

              <td class="hidden px-1.5 py-1.5 align-middle sm:table-cell">
                {#if item.progressPercent !== undefined || item.isActive}
                  <div class="h-1.5 w-full overflow-hidden rounded-full bg-[var(--panel)]/40">
                    {#if item.progressPercent !== undefined}
                      <div class="h-full rounded-full bg-sky-500 transition-all" style={`width:${item.progressPercent.toFixed(1)}%`}></div>
                    {:else}
                      <div class="h-full w-1/3 animate-pulse rounded-full bg-sky-500/70"></div>
                    {/if}
                  </div>
                {/if}
                <div class="muted mt-0.5 truncate font-mono text-[10px]" title={item.progressText}>
                  {item.progressText}
                </div>
              </td>

              <td class="hidden truncate px-1.5 py-1.5 text-right align-middle font-mono text-[11px] lg:table-cell">
                {item.speedBps > 0 ? `${formatBytes(item.speedBps)}/dtk` : '—'}
              </td>

              <td class="hidden truncate px-1.5 py-1.5 text-right align-middle font-mono text-[11px] xl:table-cell">
                {item.etaSeconds !== null && item.etaSeconds !== undefined ? formatDuration(item.etaSeconds) : '—'}
              </td>

              <td class="hidden truncate px-1.5 py-1.5 align-middle font-mono text-[10px] xl:table-cell" title={item.worker}>
                {item.worker}
              </td>

              <td class="px-2 py-1.5 text-right align-middle">
                <div class="inline-flex flex-wrap items-center justify-end gap-0.5">
                  {#if item.canPause}
                    <button
                      type="button"
                      class="icon-button !h-6 !w-6"
                      title="Jeda"
                      aria-label={`Jeda ${item.title}`}
                      disabled={isBusy}
                      onclick={() => handlePause(item)}
                    >
                      <Pause size={11} />
                    </button>
                  {/if}
                  {#if item.canResume}
                    <button
                      type="button"
                      class="icon-button !h-6 !w-6"
                      title="Lanjutkan"
                      aria-label={`Lanjutkan ${item.title}`}
                      disabled={isBusy}
                      onclick={() => handleResume(item)}
                    >
                      <Play size={11} />
                    </button>
                  {/if}
                  {#if item.canCancel}
                    <button
                      type="button"
                      class="icon-button !h-6 !w-6 text-rose-500"
                      title="Hentikan"
                      aria-label={`Hentikan ${item.title}`}
                      disabled={isBusy}
                      onclick={() => handleCancel(item)}
                    >
                      <Square size={11} />
                    </button>
                  {/if}
                  {#if item.quickDownloadTarget}
                    <button
                      type="button"
                      class="icon-button !h-6 !w-6 text-sky-500"
                      title={`Download (${item.quickDownloadTarget.serviceLabel})`}
                      aria-label={`Download ${item.title}`}
                      disabled={isBusy}
                      onclick={() => handleQuickDownload(item)}
                    >
                      <Download size={11} />
                    </button>
                  {/if}
                  {#if item.source === 'getlink' && item.shareDownload?.status === 'failed' && item.shareDownload.job_id}
                    <button
                      type="button"
                      class="icon-button !h-6 !w-6 text-amber-500"
                      title="Retry Unduhan Share"
                      aria-label={`Retry unduhan ${item.title}`}
                      disabled={isBusy}
                      onclick={() => handleRetryShareDownload(item)}
                    >
                      <RotateCcw size={11} />
                    </button>
                  {:else if item.retryable}
                    <button
                      type="button"
                      class="icon-button !h-6 !w-6 text-sky-500"
                      title="Retry"
                      aria-label={`Retry ${item.title}`}
                      disabled={isBusy}
                      onclick={() => handleRetry(item)}
                    >
                      <RotateCcw size={11} />
                    </button>
                  {/if}
                  <button
                    type="button"
                    class="icon-button !h-6 !w-6"
                    title="Report & Detail Penuh"
                    aria-label={`Report ${item.title}`}
                    onclick={() => openDetailModal(item)}
                  >
                    <FileText size={11} />
                  </button>
                  {#if item.hasLog && !isLite}
                    <button
                      type="button"
                      class="icon-button !h-6 !w-6"
                      title="Live Log"
                      aria-label={`Log ${item.title}`}
                      onclick={() => openLogModal(item)}
                    >
                      <SquareTerminal size={11} />
                    </button>
                  {/if}
                  {#if item.canArchive}
                    <button
                      type="button"
                      class="icon-button !h-6 !w-6"
                      title="Arsipkan"
                      aria-label={`Arsipkan ${item.title}`}
                      disabled={isBusy}
                      onclick={() => handleArchive(item)}
                    >
                      <Archive size={11} />
                    </button>
                  {:else if item.canRestore}
                    <button
                      type="button"
                      class="icon-button !h-6 !w-6"
                      title="Pulihkan dari arsip"
                      aria-label={`Pulihkan ${item.title}`}
                      disabled={isBusy}
                      onclick={() => handleRestore(item)}
                    >
                      <ArchiveRestore size={11} />
                    </button>
                  {/if}
                  <button
                    type="button"
                    class="icon-button !h-6 !w-6 text-rose-500"
                    title={item.isActive ? 'Batalkan & Hapus Permanen' : 'Hapus Permanen'}
                    aria-label={`Hapus ${item.title}`}
                    disabled={isBusy}
                    onclick={() => handleForceDelete(item)}
                  >
                    <Trash2 size={11} />
                  </button>
                </div>
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    {/if}
  </div>

  <!-- Bottom Status & Pagination Bar -->
  <footer class="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] bg-[var(--surface-soft)]/50 px-3 py-1.5 pr-16 text-[11px]">
    <div class="muted flex flex-wrap items-center gap-2 font-mono">
      <span><strong class="text-[var(--ink)]">{totalActiveCount}</strong> aktif</span>
      {#if totalFailedCount > 0}
        <span class="text-rose-600 dark:text-rose-300">· <strong>{totalFailedCount}</strong> bermasalah</span>
      {/if}
      {#if totalSpeedBps > 0}
        <span>· {formatBytes(totalSpeedBps)}/dtk</span>
      {/if}
      {#if workerMetrics.length}
        <span class="hidden lg:inline">
          · Worker: {workerMetrics.slice(0, 6).map((w) => `${w.worker}(${w.status || 'ok'})`).join(', ')}
        </span>
      {/if}
    </div>

    <div class="flex items-center gap-2">
      <span class="muted font-mono">
        {filteredItems.length} item · Hal {clampedPage}/{pageCount}
      </span>
      <button
        type="button"
        class="icon-button !h-7 !w-7"
        aria-label="Halaman sebelumnya"
        disabled={clampedPage <= 1}
        onclick={() => { currentPage = Math.max(1, clampedPage - 1); }}
      >
        <ChevronLeft size={13} />
      </button>
      <button
        type="button"
        class="icon-button !h-7 !w-7"
        aria-label="Halaman berikutnya"
        disabled={clampedPage >= pageCount}
        onclick={() => { currentPage = Math.min(pageCount, clampedPage + 1); }}
      >
        <ChevronRight size={13} />
      </button>
    </div>
  </footer>
</div>

<!-- Adaptive Right-Click Context Menu -->
{#if contextMenu && contextMenuItem}
  <div
    bind:this={contextMenuEl}
    role="menu"
    aria-label={contextMenu.mode === 'bulk' ? `Menu aksi bulk (${checkedItems.length} item)` : `Menu aksi ${contextMenuItem.title}`}
    data-testid="activity-context-menu"
    data-mode={contextMenu.mode}
    class="fixed z-[96] w-60 rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-1.5 text-xs shadow-2xl"
    style={`left:${contextMenu.x}px;top:${contextMenu.y}px;`}
  >
    {#if contextMenu.mode === 'bulk'}
      <div class="muted border-b border-[var(--line)] px-2.5 py-1.5 text-[10px] font-bold uppercase tracking-wider">
        {checkedItems.length} item terpilih
      </div>
      {#if checkedDownloadableGetlinks.length > 0}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={triggerBulkDownload}
        >
          <Download size={13} class="text-sky-500" />Download Batch ({checkedDownloadableGetlinks.length})
        </button>
      {/if}
      {#if checkedStoppable.length > 0}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold text-rose-600 hover:bg-rose-500/10 dark:text-rose-300"
          onclick={triggerBulkStop}
        >
          <Square size={13} />Hentikan Terpilih ({checkedStoppable.length})
        </button>
      {/if}
      {#if checkedRetryable.length > 0}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={triggerBulkRetry}
        >
          <RotateCcw size={13} class="text-sky-500" />Retry Terpilih ({checkedRetryable.length})
        </button>
      {/if}
      {#if checkedArchivable.length > 0}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={triggerBulkArchive}
        >
          <Archive size={13} />Arsipkan Terpilih ({checkedArchivable.length})
        </button>
      {/if}
      <button
        type="button"
        role="menuitem"
        class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
        onclick={() => { checkedUids = []; lastAnchorUid = null; closeContextMenu(); }}
      >
        <X size={13} />Bersihkan Pilihan
      </button>
      <div class="my-1 border-t border-[var(--line)]"></div>
      <button
        type="button"
        role="menuitem"
        class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-bold text-rose-600 hover:bg-rose-500/10 dark:text-rose-300"
        onclick={triggerBulkDelete}
      >
        <Trash2 size={13} />Hapus Permanen ({checkedRemovable.length})
      </button>
    {:else}
      <div class="muted truncate border-b border-[var(--line)] px-2.5 py-1.5 text-[10px] font-bold" title={contextMenuItem.title}>
        {contextMenuItem.title}
      </div>
      <button
        type="button"
        role="menuitem"
        class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
        onclick={() => contextMenuItem && openDetailModal(contextMenuItem)}
      >
        <FileText size={13} />Detail &amp; Report
      </button>
      {#if contextMenuItem.hasLog && !isLite}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={() => contextMenuItem && openLogModal(contextMenuItem)}
        >
          <SquareTerminal size={13} />Lihat Log
        </button>
      {/if}
      {#if contextMenuItem.canPause}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={() => contextMenuItem && handlePause(contextMenuItem)}
        >
          <Pause size={13} />Jeda
        </button>
      {/if}
      {#if contextMenuItem.canResume}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={() => contextMenuItem && handleResume(contextMenuItem)}
        >
          <Play size={13} />Lanjutkan
        </button>
      {/if}
      {#if contextMenuItem.canCancel}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold text-rose-600 hover:bg-rose-500/10 dark:text-rose-300"
          onclick={() => contextMenuItem && handleCancel(contextMenuItem)}
        >
          <Square size={13} />Hentikan
        </button>
      {/if}
      {#if contextMenuItem.quickDownloadTarget}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={() => contextMenuItem && handleQuickDownload(contextMenuItem)}
        >
          <Download size={13} class="text-sky-500" />Download ({contextMenuItem.quickDownloadTarget.serviceLabel})
        </button>
      {/if}
      {#if contextMenuItem.source === 'getlink' && contextMenuItem.shareDownload?.status === 'failed' && contextMenuItem.shareDownload.job_id}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={() => contextMenuItem && handleRetryShareDownload(contextMenuItem)}
        >
          <RotateCcw size={13} class="text-amber-500" />Retry Unduhan Share
        </button>
      {:else if contextMenuItem.retryable}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={() => contextMenuItem && handleRetry(contextMenuItem)}
        >
          <RotateCcw size={13} class="text-sky-500" />Retry
        </button>
      {/if}
      {#if contextMenuItem.canArchive}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={() => contextMenuItem && handleArchive(contextMenuItem)}
        >
          <Archive size={13} />Arsipkan
        </button>
      {:else if contextMenuItem.canRestore}
        <button
          type="button"
          role="menuitem"
          class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-semibold hover:bg-[var(--surface-soft)]"
          onclick={() => contextMenuItem && handleRestore(contextMenuItem)}
        >
          <ArchiveRestore size={13} />Pulihkan
        </button>
      {/if}
      <div class="my-1 border-t border-[var(--line)]"></div>
      <button
        type="button"
        role="menuitem"
        class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-bold text-rose-600 hover:bg-rose-500/10 dark:text-rose-300"
        onclick={() => contextMenuItem && handleForceDelete(contextMenuItem)}
      >
        <Trash2 size={13} />{contextMenuItem.isActive ? 'Batal & Hapus Permanen' : 'Hapus Permanen'}
      </button>
    {/if}
  </div>
{/if}

<!-- Consolidated Full Report / Detail Modal -->
<ActivityDetailModal
  open={detailModalOpen}
  item={detailModalItem}
  {isLite}
  busy={Boolean(detailModalItem && busyUid === detailModalItem.uid)}
  onClose={() => { detailModalOpen = false; }}
  onOpenLogModal={(target) => { detailModalOpen = false; openLogModal(target); }}
  onActionPause={handlePause}
  onActionResume={handleResume}
  onActionCancel={handleCancel}
  onActionRetry={handleRetry}
  onActionArchive={handleArchive}
  onActionRestore={handleRestore}
  onActionDelete={handleForceDelete}
  onActionQuickDownload={handleQuickDownload}
  onActionRetryShareDownload={handleRetryShareDownload}
  onMutated={(msg) => {
    if (msg) showNotice(msg);
    void refreshAll({ quiet: true, force: true });
  }}
/>

<!-- Live Log Modal (non-Lite only) -->
{#if !isLite}
  <ActivityLogModal
    open={logModalOpen}
    item={logModalItem}
    onClose={() => { logModalOpen = false; }}
  />
{/if}

<!-- Unified Confirmation Modal -->
{#if confirmSpec}
  <div
    class="fixed inset-0 z-[98] flex items-center justify-center bg-slate-950/65 p-4 backdrop-blur-xs"
    role="presentation"
    onclick={(ev) => { if (ev.target === ev.currentTarget && !confirmRunning) confirmSpec = null; }}
  >
    <div
      class="w-full max-w-md rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-4 shadow-2xl space-y-3 text-xs"
      role="dialog"
      aria-modal="true"
      aria-label={confirmSpec.title}
      data-testid="activity-confirm-modal"
    >
      <h2 class="text-sm font-extrabold">{confirmSpec.title}</h2>
      <p class="muted leading-5">{confirmSpec.message}</p>
      <div class="flex justify-end gap-2 pt-1">
        <button type="button" class="button secondary !px-3 !py-1.5 text-xs" disabled={confirmRunning} onclick={() => { confirmSpec = null; }}>
          Batal
        </button>
        <button
          type="button"
          class="{confirmSpec.danger ? 'button danger' : 'button primary'} !px-3 !py-1.5 text-xs"
          disabled={confirmRunning}
          onclick={() => void executeConfirm()}
        >
          {confirmRunning ? 'Memproses…' : confirmSpec.confirmLabel}
        </button>
      </div>
    </div>
  </div>
{/if}
