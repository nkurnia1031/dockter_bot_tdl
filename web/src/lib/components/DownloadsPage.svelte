<script lang="ts">
  import { onMount } from 'svelte';
  import { Modal } from 'flowbite-svelte';
  import { modalMotion } from '$lib/motion';
  import { api, post, remove } from '$lib/api';
  import { normalizeTdlChatRef } from '$lib/chatRef';
  import {
    applyPikpakRangeSelection,
    comparePikpakNames,
    type SizeFilter,
    type SortMode
  } from '$lib/pikpak-explorer-utils';
  import { formatBytes, formatDate } from '$lib/presentation';
  import { session } from '$lib/session.svelte';
  import { profileOptionLabel, runtimeReadinessFor } from '$lib/profile-catalog';
  import JobTable from './JobTable.svelte';
  import {
    Activity,
    Archive,
    Boxes,
    CheckSquare,
    Download,
    FastForward,
    History,
    Play,
    RefreshCw,
    RotateCcw,
    Search,
    SlidersHorizontal,
    Trash2
  } from '@lucide/svelte';

  type Artifact = {
    id: string;
    filename: string;
    profile?: string;
    worker?: string;
    status: string;
    chat_ref?: string;
    label?: string;
    message_count?: number;
    media_count?: number;
    photo_count?: number;
    video_count?: number;
    json_bytes?: number;
    expected_media_bytes?: number;
    actual_downloaded_bytes?: number;
    error?: string;
    created_at?: string;
    completed_at?: string;
    archived_at?: string;
    available?: boolean | number;
    missing_at?: string;
  };
  type WorkspaceTab = 'artifacts' | 'jobs';
  type Tab = 'pending' | 'failed' | 'processing' | 'history' | 'archived';
  type ArtifactListQuery = { archived: boolean; status?: string; available?: boolean };

  const tabs: Array<{ key: Tab; label: string }> = [
    { key: 'pending', label: 'Pending' },
    { key: 'failed', label: 'Failed' },
    { key: 'processing', label: 'Sedang diproses' },
    { key: 'history', label: 'History' },
    { key: 'archived', label: 'Archived' }
  ];
  const terminal = ['downloaded', 'failed', 'deleted'];
  const MIB_100 = 100 * 1024 * 1024;
  const GIB_1 = 1024 * 1024 * 1024;
  const wait = (milliseconds: number) => new Promise((resolve) => setTimeout(resolve, milliseconds));

  let workspaceTab = $state<WorkspaceTab>('artifacts');
  let activeTab = $state<Tab>('pending');
  let artifacts = $state<Artifact[]>([]);
  let activeDownloadJobs = $state<Record<string, any>[]>([]);
  let selected = $state<string[]>([]);
  let lastAnchorId = $state<string | null>(null);
  let dragging = $state(false);
  let dragAnchorId: string | null = null;
  let dragSelectState = true;
  let dragBaseSelectedIds: string[] = [];
  let pending = $state(false);
  let syncing = $state(false);
  let catalogRefreshing = $state(false);
  let advancedFiltersOpen = $state(false);
  let quickSearch = $state('');
  let sizeFilter = $state<SizeFilter>('all');
  let sortMode = $state<SortMode>('modified_desc');
  let pageSize = $state<number>(20);
  let currentPage = $state<number>(1);
  let message = $state('');
  let profileFilter = $state('');
  let workerFilter = $state('');
  let labelFilter = $state('');
  let chatRefFilter = $state('');
  let confirm = $state<'delete' | 'purge' | null>(null);
  let generation = 0;

  let profileOptions = $derived(session.profileCatalog);
  let workerOptions = $derived(
    [...new Set([...session.workers.map((item) => item.name), ...artifacts.map((item) => item.worker || 'local')])].sort()
  );
  function artifactSizeBytes(item: Artifact): number {
    const value = Number(item.actual_downloaded_bytes ?? item.expected_media_bytes ?? item.json_bytes ?? 0);
    return Number.isFinite(value) && value > 0 ? value : 0;
  }

  function artifactTimestamp(item: Artifact): number {
    return Date.parse(item.completed_at || item.created_at || '') || 0;
  }

  function isArtifactSelectable(item: Artifact): boolean {
    return Boolean(item.available ?? true) && ['pending', 'failed'].includes(item.status);
  }

  let filtered = $derived(
    artifacts.filter((item) => {
      const label = (item.label || '').toLocaleLowerCase();
      const filename = (item.filename || '').toLocaleLowerCase();
      const normalizedChatRef = normalizeTdlChatRef(item.chat_ref || '');
      const chatRef = (normalizedChatRef || (item.chat_ref || '').replace(/^@+/, '')).toLocaleLowerCase();
      const normalizedFilter =
        normalizeTdlChatRef(chatRefFilter) || chatRefFilter.trim().replace(/^@+/, '').toLocaleLowerCase();
      const searchNeedle = quickSearch.trim().toLocaleLowerCase();
      const sizeBytes = artifactSizeBytes(item);
      const matchesSize =
        sizeFilter === 'all' ||
        (sizeFilter === 'small' && sizeBytes > 0 && sizeBytes < MIB_100) ||
        (sizeFilter === 'medium' && sizeBytes >= MIB_100 && sizeBytes <= GIB_1) ||
        (sizeFilter === 'large' && sizeBytes > GIB_1);
      return (
        (!profileFilter || item.profile === profileFilter) &&
        (!workerFilter || (item.worker || 'local') === workerFilter) &&
        (!labelFilter.trim() || label.includes(labelFilter.trim().toLocaleLowerCase())) &&
        (!chatRefFilter.trim() || chatRef.includes(normalizedFilter)) &&
        (!searchNeedle || filename.includes(searchNeedle) || label.includes(searchNeedle) || chatRef.includes(searchNeedle)) &&
        matchesSize
      );
    })
  );
  let visible = $derived.by(() => {
    const matched = filtered.filter((item) =>
      activeTab === 'pending'
        ? Boolean(item.available ?? true) && ['pending', 'failed'].includes(item.status)
        : activeTab === 'failed'
          ? Boolean(item.available ?? true) && item.status === 'failed'
          : activeTab === 'processing'
            ? Boolean(item.available ?? true) && item.status === 'processing'
            : activeTab === 'history'
              ? !item.archived_at && (terminal.includes(item.status) || item.available === false || item.available === 0)
              : Boolean(item.archived_at) || item.status === 'archived'
    );
    return [...matched].sort((left, right) => {
      if (sortMode === 'name_asc') return comparePikpakNames(left.filename, right.filename);
      if (sortMode === 'name_desc') return comparePikpakNames(right.filename, left.filename);
      if (sortMode === 'size_desc') return artifactSizeBytes(right) - artifactSizeBytes(left) || comparePikpakNames(left.filename, right.filename);
      if (sortMode === 'size_asc') return artifactSizeBytes(left) - artifactSizeBytes(right) || comparePikpakNames(left.filename, right.filename);
      if (sortMode === 'modified_asc') return artifactTimestamp(left) - artifactTimestamp(right) || left.id.localeCompare(right.id);
      return artifactTimestamp(right) - artifactTimestamp(left) || right.id.localeCompare(left.id);
    });
  });
  function downloadReadiness(item: Artifact) {
    return runtimeReadinessFor(session.runtimeReadiness, item.profile || null, item.worker || 'local', 'download');
  }
  let selectable = $derived(visible.filter(isArtifactSelectable));
  let selectableIds = $derived(selectable.map((item) => item.id));
  let selectedIdSet = $derived(new Set(selected));
  let selectedItems = $derived(artifacts.filter((item) => selectedIdSet.has(item.id)));
  let selectedEstimatedBytes = $derived(
    selectedItems.reduce((sum, item) => {
      const value = Number(item.actual_downloaded_bytes ?? item.expected_media_bytes ?? 0);
      return Number.isFinite(value) && value > 0 ? sum + value : sum;
    }, 0)
  );
  let allVisibleSelected = $derived(selectable.length > 0 && selectable.every((item) => selectedIdSet.has(item.id)));
  let totalPages = $derived(pageSize <= 0 ? 1 : Math.max(1, Math.ceil(visible.length / pageSize)));
  let safePage = $derived(Math.min(Math.max(1, currentPage), totalPages));
  let paginated = $derived(
    pageSize <= 0
      ? visible
      : visible.slice((safePage - 1) * pageSize, safePage * pageSize)
  );
  let pageSelectable = $derived(paginated.filter(isArtifactSelectable));
  let allPageSelected = $derived(pageSelectable.length > 0 && pageSelectable.every((item) => selectedIdSet.has(item.id)));
  let pageStart = $derived(visible.length === 0 ? 0 : (safePage - 1) * (pageSize <= 0 ? visible.length : pageSize) + 1);
  let pageEnd = $derived(visible.length === 0 ? 0 : Math.min(visible.length, pageStart + paginated.length - 1));
  let hasAdvancedFilterValues = $derived(Boolean(labelFilter.trim() || chatRefFilter.trim()));
  let leadActiveJob = $derived(activeDownloadJobs[0] || null);

  function queriesForTab(tab: Tab): ArtifactListQuery[] {
    if (tab === 'pending')
      return [
        { archived: false, status: 'pending' },
        { archived: false, status: 'failed' }
      ];
    if (tab === 'failed') return [{ archived: false, status: 'failed' }];
    if (tab === 'processing') return [{ archived: false, status: 'processing' }];
    if (tab === 'history')
      return [
        { archived: false, status: 'downloaded' },
        { archived: false, status: 'failed' },
        { archived: false, status: 'deleted' },
        { archived: false, available: false }
      ];
    return [{ archived: true }];
  }

  async function loadArtifacts(query: ArtifactListQuery, request: number): Promise<Artifact[]> {
    const params = new URLSearchParams({ scope: 'global', limit: '200', offset: '0', archived: String(query.archived) });
    if (query.status) params.set('status', query.status);
    if (query.available !== undefined) params.set('available', String(query.available));
    if (profileFilter) params.set('profile', profileFilter);
    if (workerFilter) params.set('worker', workerFilter);
    if (labelFilter.trim()) params.set('label', labelFilter.trim());
    if (chatRefFilter.trim()) params.set('chat_ref', chatRefFilter.trim());
    const page = await api<{ items: Artifact[]; total?: number }>(`/downloads/artifacts?${params}`);
    if (request !== generation) return [];
    return page.items || [];
  }

  async function load(request = generation) {
    const pages = await Promise.all(queriesForTab(activeTab).map((query) => loadArtifacts(query, request)));
    if (request !== generation) return;
    const byId = new Map<string, Artifact>();
    for (const item of pages.flat()) byId.set(item.id, item);
    artifacts = [...byId.values()].sort((left, right) => {
      const leftCreated = Date.parse(left.created_at || '') || 0;
      const rightCreated = Date.parse(right.created_at || '') || 0;
      return rightCreated - leftCreated || right.id.localeCompare(left.id);
    });
    selected = selected.filter((id) => artifacts.some((item) => item.id === id));
  }

  async function refreshCatalog() {
    if (catalogRefreshing) return;
    catalogRefreshing = true;
    message = '';
    const request = ++generation;
    try {
      await Promise.all([load(request), session.refreshProfileCatalog()]);
      if (request === generation) message = 'Katalog unduhan dan status profil diperbarui.';
    } catch (cause) {
      if (request === generation)
        message = cause instanceof Error ? cause.message : 'Katalog unduhan gagal diperbarui.';
    } finally {
      catalogRefreshing = false;
    }
  }

  function selectAll() {
    selected = allVisibleSelected
      ? selected.filter((id) => !selectable.some((item) => item.id === id))
      : [...new Set([...selected, ...selectable.map((item) => item.id)])];
    lastAnchorId = null;
  }

  function toggleSelectPage() {
    if (!pageSelectable.length) return;
    const pageIds = new Set(pageSelectable.map((item) => item.id));
    selected = allPageSelected
      ? selected.filter((id) => !pageIds.has(id))
      : [...new Set([...selected, ...pageSelectable.map((item) => item.id)])];
    lastAnchorId = null;
  }

  function handleCheckboxClick(item: Artifact, event: MouseEvent) {
    if (!isArtifactSelectable(item)) return;
    const nextSelected = !selectedIdSet.has(item.id);
    if (event.shiftKey && lastAnchorId) {
      selected = applyPikpakRangeSelection(selected, selectableIds, lastAnchorId, item.id, nextSelected);
    } else {
      selected = nextSelected ? [...selected, item.id] : selected.filter((id) => id !== item.id);
    }
    lastAnchorId = item.id;
  }

  function handleRowPointerDown(item: Artifact, event: PointerEvent) {
    if (!isArtifactSelectable(item) || pending || syncing) return;
    if (event.pointerType === 'touch' || event.isPrimary === false) return;
    if (typeof event.button === 'number' && event.button !== 0) return;
    if (event.target instanceof Element && event.target.closest('button, input, a, select, textarea')) return;

    const nextSelected = !selectedIdSet.has(item.id);
    if (event.shiftKey && lastAnchorId) {
      event.preventDefault();
      selected = applyPikpakRangeSelection(selected, selectableIds, lastAnchorId, item.id, nextSelected);
      lastAnchorId = item.id;
      return;
    }

    event.preventDefault();
    dragging = true;
    dragAnchorId = item.id;
    dragSelectState = nextSelected;
    dragBaseSelectedIds = [...selected];
    selected = nextSelected ? [...selected, item.id] : selected.filter((id) => id !== item.id);
    lastAnchorId = item.id;
  }

  function handleRowPointerEnter(item: Artifact) {
    if (!dragging || !dragAnchorId || !isArtifactSelectable(item)) return;
    selected = applyPikpakRangeSelection(dragBaseSelectedIds, selectableIds, dragAnchorId, item.id, dragSelectState);
    lastAnchorId = item.id;
  }

  function stopDragSelect() {
    if (!dragging) return;
    dragging = false;
    dragAnchorId = null;
    dragBaseSelectedIds = [];
  }

  async function start(ids: string[], priority: 'normal' | 'next' = 'normal') {
    if (!ids.length) return;
    pending = true;
    try {
      const result = await post<{ groups?: Array<{ profile: string; worker: string; job_id: string }> }>(
        '/downloads/batch',
        { artifact_ids: ids, priority }
      );
      selected = [];
      message = `${ids.length} artifact dikelompokkan otomatis berdasarkan profile-worker dan masuk antrean.${result.groups?.length ? ` ${result.groups.length} job dibuat.` : ''}`;
      workspaceTab = 'jobs';
      await load();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Download gagal dibuat.';
    } finally {
      pending = false;
    }
  }

  async function startAll() {
    await start(selectable.map((item) => item.id));
  }

  async function deleteSelected() {
    if (!selected.length) return;
    pending = true;
    try {
      await post('/downloads/artifacts/actions/delete', { artifact_ids: selected });
      message = `Permintaan hapus dikirim untuk ${selected.length} artifact.`;
      selected = [];
      await load();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Artifact gagal dihapus.';
    } finally {
      pending = false;
    }
  }

  async function clearFailed() {
    pending = true;
    try {
      const result = await post<{ jobs?: unknown[] }>('/downloads/clear-failed?scope=global');
      message = `Artifact failed dibersihkan pada ${result.jobs?.length || 0} origin.`;
      await load();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Clear failed gagal.';
    } finally {
      pending = false;
    }
  }

  async function reconcile() {
    const request = ++generation;
    syncing = true;
    pending = true;
    selected = [];
    message = 'Menyinkronkan inventory seluruh profile-worker...';
    try {
      const params = new URLSearchParams({ scope: 'global' });
      if (profileFilter) params.set('profile', profileFilter);
      if (workerFilter) params.set('worker', workerFilter);
      const result = await post<{ jobs?: Array<{ id: string }>; id?: string }>(
        `/downloads/artifacts/reconcile?${params}`
      );
      const jobs = result.jobs || (result.id ? [{ id: result.id }] : []);
      while (jobs.length && request === generation) {
        const states = await Promise.all(
          jobs.map((item) => api<{ status: string; error?: { message?: string } }>(`/jobs/${item.id}`))
        );
        const finished = states.filter((item) => ['succeeded', 'failed', 'cancelled'].includes(item.status));
        if (finished.length === states.length) {
          const failed = finished.find((item) => item.status !== 'succeeded');
          if (failed) throw new Error(failed.error?.message || 'Inventory worker gagal.');
          break;
        }
        await wait(800);
      }
      await load(request);
      if (request === generation) message = '';
    } catch (cause) {
      if (request === generation)
        message = cause instanceof Error ? cause.message : 'Inventory gagal disinkronkan.';
    } finally {
      if (request === generation) {
        syncing = false;
        pending = false;
      }
    }
  }

  async function archive(item: Artifact) {
    await post(`/downloads/artifacts/${item.id}/archive`);
    await load();
  }

  async function restore(item: Artifact) {
    await post(`/downloads/artifacts/${item.id}/restore`);
    await load();
  }

  async function destructive() {
    if (confirm === 'delete') await deleteSelected();
    if (confirm === 'purge') for (const item of selectedItems) await remove(`/downloads/artifacts/${item.id}`);
    confirm = null;
    selected = [];
    await load();
  }

  async function changeFilter() {
    const request = ++generation;
    selected = [];
    currentPage = 1;
    syncing = false;
    pending = true;
    try {
      await load(request);
    } catch (cause) {
      if (request === generation) message = cause instanceof Error ? cause.message : 'Artifact gagal dimuat.';
    } finally {
      if (request === generation) pending = false;
    }
  }

  onMount(() => {
    let disposed = false;
    void session.refreshProfileCatalog();
    const onJobFinished = () => {
      void session.refreshProfileCatalog();
    };
    window.addEventListener('tme3:job-finished', onJobFinished);
    void (async () => {
      try {
        await load();
      } catch (cause) {
        if (!disposed) message = cause instanceof Error ? cause.message : 'Artifact gagal dimuat.';
      }
    })();
    return () => {
      disposed = true;
      generation += 1;
      window.removeEventListener('tme3:job-finished', onJobFinished);
    };
  });
</script>

<svelte:window onpointerup={stopDragSelect} onpointercancel={stopDragSelect} onblur={stopDragSelect} />

<div class="flex flex-col gap-2.5 md:h-[calc(100vh-5.5rem)] md:overflow-hidden">
  <!-- Compact 1-Row Header & Top-Level Workspace Tabs (PikPak / Rclone Principle) -->
  <header class="flex shrink-0 flex-wrap items-center justify-between gap-3">
    <div class="flex items-center gap-3">
      <div class="page-icon !h-10 !w-10"><Boxes size={20} /></div>
      <div>
        <p class="eyebrow text-[10px]">DOWNLOAD</p>
        <h1 class="text-xl font-black tracking-tight sm:text-2xl">Download manager</h1>
      </div>
    </div>

    <div
      role="tablist"
      aria-label="Navigasi Download"
      class="inline-flex items-center gap-1 rounded-xl border border-[var(--line)] bg-[var(--panel)] p-1"
    >
      <button
        type="button"
        role="tab"
        aria-selected={workspaceTab === 'artifacts'}
        class={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-bold transition-colors sm:text-sm ${
          workspaceTab === 'artifacts'
            ? 'bg-[var(--brand-soft)] text-[var(--brand)] shadow-sm'
            : 'muted hover:text-[var(--ink)]'
        }`}
        onclick={() => {
          workspaceTab = 'artifacts';
        }}
      >
        <Boxes size={14} />
        <span>Antrean & Artifact</span>
        <span class="rounded-full bg-[var(--panel-strong)] px-1.5 py-0.2 text-[11px] font-mono">
          {visible.length}
        </span>
      </button>
      <button
        type="button"
        role="tab"
        aria-selected={workspaceTab === 'jobs'}
        class={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-bold transition-colors sm:text-sm ${
          workspaceTab === 'jobs'
            ? 'bg-[var(--brand-soft)] text-[var(--brand)] shadow-sm'
            : 'muted hover:text-[var(--ink)]'
        }`}
        onclick={() => {
          workspaceTab = 'jobs';
        }}
      >
        <Activity size={14} />
        <span>Monitor Job</span>
        {#if activeDownloadJobs.length > 0}
          <span class="rounded-full bg-sky-600 px-1.5 py-0.2 text-[11px] font-bold text-white">
            {activeDownloadJobs.length}
          </span>
        {/if}
      </button>
    </div>
  </header>

  <!-- Compact 1-Line Active Job Bar when viewing Artifacts -->
  {#if workspaceTab === 'artifacts' && activeDownloadJobs.length > 0}
    <div
      class="flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-500/30 bg-sky-500/10 px-3 py-2 text-xs"
      role="status"
      aria-label="Ringkasan job download aktif"
    >
      <div class="flex min-w-0 items-center gap-2">
        <span class="inline-block h-2 w-2 shrink-0 animate-pulse rounded-full bg-sky-400"></span>
        <b class="text-sky-200">{activeDownloadJobs.length} job download berjalan</b>
        {#if leadActiveJob}
          <span class="muted truncate font-mono">
            · {leadActiveJob.profile || '-'} @ {leadActiveJob.worker || 'local'}
            {#if leadActiveJob.progress?.batch?.name}
              · {leadActiveJob.progress.batch.name}
            {/if}
          </span>
        {/if}
      </div>
      <button
        type="button"
        class="button secondary !px-2.5 !py-1 text-xs"
        onclick={() => {
          workspaceTab = 'jobs';
        }}
      >
        <Activity size={13} /> Buka Monitor Job
      </button>
    </div>
  {/if}

  {#if message}
    <p class="shrink-0 rounded-xl bg-[var(--brand-soft)] px-3 py-2 text-xs sm:text-sm">{message}</p>
  {/if}

  <!-- TAB 1: Antrean & Artifact (Viewport-Locked Internal Scroll) -->
  {#if workspaceTab === 'artifacts'}
    <section class="card flex min-h-0 flex-1 flex-col overflow-hidden" aria-label="Antrean dan katalog artifact">
      <!-- Compact Toolbar + 1-Row Filter -->
      <div class="shrink-0 border-b border-[var(--line)] p-3 sm:px-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex max-w-full gap-1 overflow-x-auto rounded-xl bg-[var(--brand-soft)] p-1">
            {#each tabs as tab}
              <button
                class={`rounded-lg px-2.5 py-1.5 text-xs font-bold sm:text-sm ${
                  activeTab === tab.key ? 'bg-[var(--panel-strong)] shadow-sm' : 'muted'
                }`}
                onclick={() => {
                  if (activeTab !== tab.key) {
                    activeTab = tab.key;
                    selected = [];
                    void changeFilter();
                  }
                }}
              >
                {tab.label}
              </button>
            {/each}
          </div>

          <div class="flex flex-wrap gap-1.5">
            <button
              class="button secondary !px-2.5 !py-1.5 text-xs"
              onclick={refreshCatalog}
              disabled={catalogRefreshing || pending || syncing}
              aria-label="Refresh katalog unduhan"
            >
              <RefreshCw class={catalogRefreshing ? 'animate-spin' : ''} size={14} /> Refresh katalog
            </button>
            <button
              class="button secondary !px-2.5 !py-1.5 text-xs"
              onclick={reconcile}
              disabled={pending}
            >
              <RefreshCw class={syncing ? 'animate-spin' : ''} size={14} /> Reconcile global
            </button>
            {#if activeTab === 'pending' || activeTab === 'failed'}
              <button
                class="button secondary !px-2.5 !py-1.5 text-xs"
                onclick={clearFailed}
                disabled={pending || syncing}
              >
                <Trash2 size={14} /> Clear failed
              </button>
              <button
                class="button secondary !px-2.5 !py-1.5 text-xs"
                onclick={startAll}
                disabled={pending || syncing || !selectable.length}
              >
                <Play size={14} /> Mulai semua
              </button>
            {/if}
          </div>
        </div>

        <!-- 1-Row Compact Filter Bar + Quick Search + Size + Sort (PikPak Style) -->
        <div class="mt-2.5 grid gap-2 sm:grid-cols-2 lg:grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)_minmax(0,1fr)_auto_auto_auto_auto_auto]">
          <label class="text-[11px] font-bold uppercase text-[var(--muted)]">
            Cari cepat
            <div class="relative mt-1">
              <Search size={13} class="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-[var(--muted)]" />
              <input
                class="field !py-1.5 !pl-7 text-xs"
                aria-label="Cari cepat artifact"
                bind:value={quickSearch}
                oninput={() => {
                  currentPage = 1;
                }}
                placeholder="Nama file, label, chat..."
              />
            </div>
          </label>
          <label class="text-[11px] font-bold uppercase text-[var(--muted)]">
            Profile
            <select class="field mt-1 !py-1.5 text-xs" bind:value={profileFilter} onchange={changeFilter}>
              <option value="">Semua profile</option>
              {#each profileOptions as item}
                <option value={item.name}>{profileOptionLabel(item)}</option>
              {/each}
            </select>
          </label>
          <label class="text-[11px] font-bold uppercase text-[var(--muted)]">
            Worker / VPS
            <select class="field mt-1 !py-1.5 text-xs" bind:value={workerFilter} onchange={changeFilter}>
              <option value="">Semua worker</option>
              {#each workerOptions as value}
                <option value={value}>{value}</option>
              {/each}
            </select>
          </label>
          <label class="text-[11px] font-bold uppercase text-[var(--muted)]">
            Ukuran
            <select
              class="field mt-1 !py-1.5 text-xs"
              aria-label="Filter ukuran artifact"
              bind:value={sizeFilter}
              onchange={() => {
                currentPage = 1;
              }}
            >
              <option value="all">Semua</option>
              <option value="small">&lt; 100 MB</option>
              <option value="medium">100 MB – 1 GB</option>
              <option value="large">&gt; 1 GB</option>
            </select>
          </label>
          <label class="text-[11px] font-bold uppercase text-[var(--muted)]">
            Urutkan
            <select
              class="field mt-1 !py-1.5 text-xs"
              aria-label="Urutkan artifact"
              bind:value={sortMode}
              onchange={() => {
                currentPage = 1;
              }}
            >
              <option value="modified_desc">Terbaru</option>
              <option value="modified_asc">Terlama</option>
              <option value="name_asc">Nama A→Z</option>
              <option value="name_desc">Nama Z→A</option>
              <option value="size_desc">Ukuran Terbesar</option>
              <option value="size_asc">Ukuran Terkecil</option>
            </select>
          </label>
          <button
            type="button"
            class={`button secondary self-end !px-2.5 !py-1.5 text-xs ${
              advancedFiltersOpen || hasAdvancedFilterValues ? 'border-[var(--brand)] text-[var(--brand)]' : ''
            }`}
            onclick={() => {
              advancedFiltersOpen = !advancedFiltersOpen;
            }}
            aria-expanded={advancedFiltersOpen}
          >
            <SlidersHorizontal size={14} />
            <span>Filter lanjutan{hasAdvancedFilterValues ? ' ●' : ''}</span>
          </button>
          <button
            type="button"
            class={`button secondary self-end !px-2.5 !py-1.5 text-xs ${
              allPageSelected ? 'border-[var(--brand)] text-[var(--brand)]' : ''
            }`}
            onclick={toggleSelectPage}
            disabled={pending || syncing || !pageSelectable.length}
          >
            <CheckSquare size={14} /> {allPageSelected ? 'Batal halaman ini' : `Pilih halaman ini (${pageSelectable.length})`}
          </button>
          <button
            class="button secondary self-end !px-2.5 !py-1.5 text-xs"
            onclick={selectAll}
            disabled={pending || syncing || !selectable.length}
          >
            <CheckSquare size={14} /> {allVisibleSelected ? 'Clear selection' : 'Select all'}
          </button>
        </div>

        {#if advancedFiltersOpen}
          <div class="mt-2 grid gap-2 border-t border-[var(--line)] pt-2 sm:grid-cols-2">
            <label class="text-[11px] font-bold uppercase text-[var(--muted)]">
              Label
              <input
                class="field mt-1 !py-1.5 text-xs"
                bind:value={labelFilter}
                onchange={changeFilter}
                placeholder="Cari label"
              />
            </label>
            <label class="text-[11px] font-bold uppercase text-[var(--muted)]">
              Referensi chat
              <input
                class="field mt-1 !py-1.5 text-xs"
                bind:value={chatRefFilter}
                onchange={changeFilter}
                placeholder="@username, link, ID, atau telepon"
              />
            </label>
          </div>
        {/if}
      </div>

      <!-- Sticky Selection Action Bar -->
      {#if selected.length}
        <div class="flex shrink-0 flex-wrap items-center gap-2 border-b border-[var(--line)] bg-violet-50 px-3 py-2 dark:bg-violet-950">
          <b class="mr-auto text-xs sm:text-sm">
            {selected.length} artifact dipilih{#if selectedEstimatedBytes > 0}{' · '}Est. {formatBytes(selectedEstimatedBytes)}{/if}
          </b>
          <button class="button !px-3 !py-1.5 text-xs" onclick={() => start(selected)} disabled={pending || syncing}>
            <Download size={14} /> Mulai terpilih
          </button>
          <button
            class="button secondary !px-3 !py-1.5 text-xs"
            onclick={() => start(selected, 'next')}
            disabled={pending || syncing}
          >
            <FastForward size={14} /> Berikutnya
          </button>
          <button
            class="button danger !px-3 !py-1.5 text-xs"
            onclick={() => (confirm = 'delete')}
            disabled={pending || syncing}
          >
            <Trash2 size={14} /> Hapus terpilih
          </button>
        </div>
      {/if}

      <!-- Internal Viewport-Locked Unified Responsive List (1-Row Grid >= md, Compact 2-Line < md) -->
      <div class={`min-h-0 flex-1 overflow-y-auto ${dragging ? 'select-none' : ''}`}>
        <div class="sticky top-0 z-10 hidden border-b border-[var(--line)] bg-[var(--panel-strong)] px-3 py-2 text-[11px] font-bold uppercase text-[var(--muted)] md:grid md:grid-cols-[1.75rem_minmax(0,2fr)_minmax(0,1.1fr)_minmax(0,1.1fr)_6.5rem_5.5rem] md:items-center md:gap-2">
          <button
            type="button"
            class={`inline-flex h-4 w-4 items-center justify-center rounded border text-[10px] font-bold transition-colors ${
              allPageSelected
                ? 'border-[var(--brand)] bg-[var(--brand)] text-white'
                : 'border-[var(--line)] bg-[var(--panel)] text-transparent hover:border-[var(--brand)]'
            }`}
            aria-label="Pilih semua di halaman ini"
            title="Pilih semua di halaman ini (tips: Shift+Klik atau klik & seret untuk pilih banyak)"
            disabled={pending || syncing || !pageSelectable.length}
            onclick={toggleSelectPage}
          >
            ✓
          </button>
          <span>Artifact</span>
          <span>Origin</span>
          <span>Media & Ukuran</span>
          <span>Status</span>
          <span class="text-right">Aksi</span>
        </div>

        <ul class="divide-y divide-[var(--line)]">
          {#each paginated as item (item.id)}
            {@const isSelected = selectedIdSet.has(item.id)}
            <li
              class={`px-3 py-2 text-xs transition-colors md:grid md:grid-cols-[1.75rem_minmax(0,2fr)_minmax(0,1.1fr)_minmax(0,1.1fr)_6.5rem_5.5rem] md:items-center md:gap-2 ${
                isSelected ? 'bg-violet-500/12' : 'hover:bg-[var(--brand-soft)]/35'
              } ${isArtifactSelectable(item) ? 'cursor-pointer' : ''}`}
              onpointerdown={(event) => handleRowPointerDown(item, event)}
              onpointerenter={() => handleRowPointerEnter(item)}
            >
              <!-- Checkbox + Filename (row 1 on narrow, col 1-2 on desktop) -->
              <div class="flex items-center gap-2 md:contents">
                <input
                  type="checkbox"
                  class="shrink-0"
                  checked={isSelected}
                  disabled={pending || syncing || !isArtifactSelectable(item)}
                  onclick={(event) => handleCheckboxClick(item, event)}
                />
                <div class="min-w-0 flex-1">
                  <b class="block truncate text-xs font-semibold text-[var(--ink)]" title={item.filename}>{item.filename}</b>
                  <p class="muted truncate text-[11px]">
                    {item.label || item.chat_ref || '-'} · {formatDate(item.completed_at || item.created_at)}
                  </p>
                  {#if item.error}
                    <p class="mt-0.5 truncate text-[11px] text-rose-500" title={item.error}>{item.error}</p>
                  {/if}
                </div>
              </div>

              <!-- Origin + Media + Status + Action (compact row 2 on narrow, cols 3-6 on desktop) -->
              <div class="mt-1.5 flex flex-wrap items-center justify-between gap-2 pl-6 md:contents">
                <div class="flex min-w-0 items-center gap-1.5 md:block">
                  <span class="badge !text-[10px]">{item.profile || '-'}</span>
                  <div class="muted truncate text-[10px] md:mt-0.5" title={item.worker || 'local'}>
                    {item.worker || 'local'}
                  </div>
                </div>

                <div class="flex items-center gap-1.5 md:block">
                  <b class="font-mono text-xs">{formatBytes(item.actual_downloaded_bytes ?? item.expected_media_bytes ?? item.json_bytes)}</b>
                  <div class="muted text-[10px]">
                    {item.message_count ?? '?'} pesan · {item.media_count ?? '?'} media
                    {#if item.photo_count !== undefined || item.video_count !== undefined}
                      ({item.photo_count ?? 0}F/{item.video_count ?? 0}V)
                    {/if}
                  </div>
                </div>

                <div class="flex flex-wrap items-center gap-1">
                  <span class={`badge !text-[10px] ${item.status}`}>{item.status}</span>
                  {#if !(item.available ?? true)}
                    <span class="badge failed !text-[10px]">File tidak tersedia</span>
                  {/if}
                  {#if ['pending', 'failed'].includes(item.status) && downloadReadiness(item).status !== 'ready'}
                    <span class="badge !text-[10px]" title={downloadReadiness(item).reason_code}>Scan terakhir: belum siap</span>
                  {/if}
                </div>

                <div class="flex justify-end gap-1">
                  {#if activeTab === 'archived'}
                    <button class="button secondary !px-2 !py-1 text-[11px]" onclick={() => restore(item)}>
                      <RotateCcw size={12} /> Restore
                    </button>
                    <button
                      class="button danger !px-2 !py-1 text-[11px]"
                      onclick={() => {
                        selected = [item.id];
                        confirm = 'purge';
                      }}
                    >
                      <Trash2 size={12} /> Purge
                    </button>
                  {:else if activeTab === 'history' && item.status === 'downloaded'}
                    <button class="button secondary !px-2 !py-1 text-[11px]" onclick={() => archive(item)}>
                      <Archive size={12} /> Archive
                    </button>
                  {:else if ['pending', 'failed'].includes(item.status) && Boolean(item.available ?? true)}
                    <button
                      class="button secondary !px-2.5 !py-1 text-[11px]"
                      onclick={() => start([item.id])}
                      disabled={pending || syncing}
                    >
                      <Play size={12} /> Mulai
                    </button>
                  {:else}
                    <span class="muted text-[11px]">-</span>
                  {/if}
                </div>
              </div>
            </li>
          {:else}
            <li class="py-12 text-center">
              <History class="mx-auto mb-2 text-violet-400" />
              <b>Tidak ada artifact pada tab ini.</b>
            </li>
          {/each}
        </ul>
      </div>

      <!-- Pinned Pagination Footer (Always visible without page scroll) -->
      {#if visible.length > 0}
        <footer
          class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] bg-[var(--panel-strong)] px-3 py-2 text-xs"
          aria-label="Navigasi halaman artifact"
        >
          <div class="flex items-center gap-2">
            <span class="muted font-mono">
              Menampilkan {pageStart}–{pageEnd} dari {visible.length}
            </span>
            <label class="inline-flex items-center gap-1 text-[11px] font-semibold text-[var(--muted)]">
              <span>Per halaman</span>
              <select
                class="field !w-auto !px-2 !py-1 text-xs"
                aria-label="Jumlah per halaman"
                value={String(pageSize)}
                onchange={(event) => {
                  pageSize = Number(event.currentTarget.value);
                  currentPage = 1;
                }}
              >
                <option value="10">10</option>
                <option value="20">20</option>
                <option value="50">50</option>
                <option value="100">100</option>
                <option value="0">Semua</option>
              </select>
            </label>
          </div>
          {#if totalPages > 1}
            <div class="flex items-center gap-1.5">
              <button
                type="button"
                class="button secondary !px-2.5 !py-1 text-xs"
                disabled={safePage <= 1}
                onclick={() => {
                  currentPage = Math.max(1, safePage - 1);
                }}
              >
                ← Sebelumnya
              </button>
              <span class="px-1.5 font-mono text-xs font-bold">
                Hal {safePage} / {totalPages}
              </span>
              <button
                type="button"
                class="button secondary !px-2.5 !py-1 text-xs"
                disabled={safePage >= totalPages}
                onclick={() => {
                  currentPage = Math.min(totalPages, safePage + 1);
                }}
              >
                Berikutnya →
              </button>
            </div>
          {/if}
        </footer>
      {/if}
    </section>
  {/if}

  <!-- TAB 2: Monitor Job (Always Mounted for Live Badge + Zero-Lag Switch, Viewport-Locked Scroll) -->
  <div class={workspaceTab === 'jobs' ? 'min-h-0 flex-1 overflow-y-auto pr-0.5' : 'hidden'}>
    <JobTable
      kind="download"
      title="Progress & riwayat download"
      scope="global"
      onActiveJobsChange={(items) => {
        activeDownloadJobs = items;
      }}
    />
  </div>
</div>

<Modal
  class="themed-modal"
  transition={modalMotion}
  transitionParams={{ y: 10, duration: 220 }}
  open={Boolean(confirm)}
  onclose={() => (confirm = null)}
  title={confirm === 'purge' ? 'Purge metadata?' : 'Hapus file artifact terpilih?'}
  size="sm"
>
  <p>
    {confirm === 'purge'
      ? 'Metadata akan dihapus permanen.'
      : 'File JSON pending/failed pada worker asal akan dihapus, metadata history tetap dipertahankan.'}
  </p>
  <div class="mt-5 flex justify-end gap-2">
    <button class="button secondary" onclick={() => (confirm = null)}>Batal</button>
    <button class="button danger" onclick={destructive}>Lanjutkan</button>
  </div>
</Modal>
