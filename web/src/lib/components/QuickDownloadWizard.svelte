<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { goto } from '$app/navigation';
  import { api, post } from '$lib/api';
  import ExplorerPagination from '$lib/components/ExplorerPagination.svelte';
  import ExplorerSelectionBar from '$lib/components/ExplorerSelectionBar.svelte';
  import ExplorerSelectionToolbar from '$lib/components/ExplorerSelectionToolbar.svelte';
  import {
    formatExplorerBytes,
    type ExplorerEntry,
    type ExplorerSizeFilter,
    type ExplorerSortMode,
  } from '$lib/explorer-selection';
  import { createExplorerSelection } from '$lib/explorer-selection.svelte';
  import {
    resolvePikpakWorkspaceTarget,
  } from '$lib/pikpak-explorer-utils';
  import {
    detectQuickDownloadProvider,
    providerDisplayLabel,
    quickDownload,
    type QuickDownloadProvider,
    type QuickDownloadResult,
    type ResolvedProvider,
  } from '$lib/quick-download.svelte';
  import { detectSafelinkEncryptedInput } from '$lib/quick-add.svelte';
  import WorkspaceExplorer from './WorkspaceExplorer.svelte';
  import {
    ArrowLeft,
    ArrowRight,
    Download,
    ExternalLink,
    FileText,
    Folder,
    KeyRound,
    Link2,
    Lock,
    RefreshCw,
    Search,
    X,
  } from '@lucide/svelte';

  type Props = {
    embedded?: boolean;
    onSwitchToDecrypt?: (raw: string, mode: 'safelink' | 'getlink') => void;
    onSubmitted?: (result: QuickDownloadResult) => void;
  };

  let { embedded = false, onSwitchToDecrypt, onSubmitted }: Props = $props();

  type WorkerOption = { name: string; enabled?: boolean };
  type PikpakAccountOption = { id: string; email?: string; label?: string; status?: string };
  type AriaPreviewFile = {
    item_id: string;
    source_url?: string;
    file_name: string;
    size_bytes?: number | null;
    size?: number | null;
    thumbnail_url?: string;
    direct_url?: string;
    headers?: Record<string, string>;
  };
  type AriaPreviewItem = {
    source_index: number;
    kind: string;
    title: string;
    files: AriaPreviewFile[];
    error?: string;
  };
  type FlatAriaFile = {
    key: string;
    sourceIndex: number;
    kind: string;
    itemId: string;
    fileName: string;
    size: number | null;
    directUrl?: string;
    headers?: Record<string, string>;
  };
  type ShareEntry = {
    id: string;
    kind: 'drive#folder' | 'drive#file';
    name: string;
    path?: string;
    size: number;
  };
  type Crumb = { id: string; name: string };

  const PAGE_SIZE = 10;

  let step = $state<'input' | 'select' | 'destination'>('input');
  let urlInput = $state('');
  let urlInputEl = $state<HTMLInputElement | null>(null);
  let manualProvider = $state<QuickDownloadProvider>('auto');
  let activeProvider = $state<ResolvedProvider | null>(null);

  let workers = $state<WorkerOption[]>([]);
  let loadingWorkers = $state(false);
  let utamaWorker = $state('');
  let destWorker = $state('');
  let selectedFolders = $state<string[]>([]);
  let browsedFolder = $state('/workspace');
  let initialFolder = $state('/workspace');
  let subfolder = $state('');
  let ariaRoute = $state<'non' | 'tor'>('non');

  // PikPak accounts (Step 2 for PikPak)
  let pikpakAccounts = $state<PikpakAccountOption[]>([]);
  let loadingAccounts = $state(false);
  let selectedAccountId = $state('');

  // Inspection / selection state
  let inspecting = $state(false);
  let inspectError = $state('');
  let submitting = $state(false);
  let submitError = $state('');

  // Direct / Bunkr preview state
  let ariaPreviewItems = $state<AriaPreviewItem[]>([]);

  // PikPak / TeraBox share state
  let shareId = $state('');
  let shareTitle = $state('');
  let passCode = $state('');
  let passCodeToken = $state('');
  let needsPassCode = $state(false);
  let passCodeHint = $state('');
  let breadcrumbs = $state<Crumb[]>([{ id: '', name: 'Root Share' }]);
  let shareEntries = $state<ShareEntry[]>([]);
  let includeShareRoot = $state(false);

  let lastOpenedSeq = 0;
  let inspectSeq = 0;

  type Aria2Provider = 'direct' | 'vidoy' | 'slicedrive' | 'bunkr';

  function isAria2Provider(provider: ResolvedProvider | null): provider is Aria2Provider {
    return (
      provider === 'direct' ||
      provider === 'vidoy' ||
      provider === 'slicedrive' ||
      provider === 'bunkr'
    );
  }

  const detectedProvider = $derived(detectQuickDownloadProvider(urlInput));
  const detectedSafelink = $derived(detectSafelinkEncryptedInput(urlInput));
  const effectiveProvider = $derived<ResolvedProvider | null>(
    !detectedProvider
      ? null
      : manualProvider === 'auto'
        ? detectedProvider
        : manualProvider
  );

  // Flattened Aria2 preview files (for Direct / Bunkr)
  const flatAriaFiles = $derived.by(() => {
    const list: FlatAriaFile[] = [];
    for (const src of ariaPreviewItems) {
      for (const f of src.files || []) {
        const rawSize = f.size_bytes ?? f.size;
        const sizeNum = rawSize !== undefined && rawSize !== null && Number(rawSize) > 0 ? Number(rawSize) : null;
        list.push({
          key: `${src.source_index}:${f.item_id}`,
          sourceIndex: src.source_index,
          kind: src.kind || 'direct',
          itemId: f.item_id,
          fileName: f.file_name || f.item_id,
          size: sizeNum,
          directUrl: f.direct_url,
          headers: f.headers,
        });
      }
    }
    return list;
  });

  const ariaExplorerEntries = $derived<ExplorerEntry<FlatAriaFile>[]>(
    flatAriaFiles.map((f) => ({
      id: f.key,
      name: f.fileName,
      kind: 'file',
      size: f.size,
      sizeKnown: f.size !== null,
      raw: f,
    }))
  );
  const ariaSelection = createExplorerSelection<FlatAriaFile>(() => ariaExplorerEntries, {
    initialPageSize: PAGE_SIZE,
    initialSortMode: 'name_asc',
    foldersFirst: false,
  });
  function isSingleResolvedDirectItems(
    items: AriaPreviewItem[],
    provider: ResolvedProvider | null
  ): boolean {
    if (
      (provider !== 'direct' && provider !== 'vidoy' && provider !== 'slicedrive') ||
      items.length !== 1
    ) {
      return false;
    }
    const item = items[0];
    return (
      item.kind === 'resolved_direct' &&
      Array.isArray(item.files) &&
      item.files.length === 1 &&
      Boolean(item.files[0]?.direct_url)
    );
  }

  const isSingleDirectFile = $derived(
    (activeProvider === 'direct' || activeProvider === 'vidoy' || activeProvider === 'slicedrive') &&
      flatAriaFiles.length === 1
  );
  const isResolvedSingleDirect = $derived(
    isSingleResolvedDirectItems(ariaPreviewItems, activeProvider)
  );
  const ariaHasKnownSizes = $derived(flatAriaFiles.some((f) => f.size !== null));
  const selectedAriaFiles = $derived(ariaSelection.selectedEntries.map((e) => e.raw!));

  const shareExplorerEntries = $derived<ExplorerEntry<ShareEntry>[]>(
    shareEntries.map((entry) => {
      const sizeNum = Number.isFinite(Number(entry.size)) ? Number(entry.size) : null;
      return {
        id: entry.id,
        name: entry.name,
        kind: entry.kind === 'drive#folder' ? 'folder' : 'file',
        size: sizeNum,
        sizeKnown: entry.kind === 'drive#folder' ? sizeNum !== null && sizeNum > 0 : sizeNum !== null && sizeNum >= 0,
        raw: entry,
      };
    })
  );
  const shareSelection = createExplorerSelection<ShareEntry>(() => shareExplorerEntries, {
    initialPageSize: PAGE_SIZE,
    initialSortMode: 'name_asc',
    foldersFirst: true,
  });
  const selectedShareEntries = $derived(shareSelection.selectedEntries.map((e) => e.raw!));

  const activeSelectionSummary = $derived(
    isAria2Provider(activeProvider)
      ? ariaSelection.selectionSummary
      : shareSelection.selectionSummary
  );
  const selectedCount = $derived(activeSelectionSummary.count);

  const workspaceTarget = $derived.by(() => {
    const base = selectedFolders[0] || browsedFolder || '/workspace';
    return resolvePikpakWorkspaceTarget(base, subfolder);
  });

  function stopAllDragSelect() {
    ariaSelection.stopDragSelect();
    shareSelection.stopDragSelect();
  }

  function pickUtamaWorker(list: WorkerOption[]): string {
    const enabled = list.filter((w) => w.enabled !== false);
    const utama = enabled.find((w) => w.name.includes('utama') || w.name === 'local');
    return utama?.name || enabled[0]?.name || list[0]?.name || '';
  }

  async function ensureWorkersLoaded() {
    if (workers.length > 0) return;
    loadingWorkers = true;
    try {
      const res = await api<{ items?: WorkerOption[] }>('/workers', { quiet: true });
      const list = Array.isArray(res?.items) ? res.items : [];
      workers = list;
      const u = pickUtamaWorker(list);
      utamaWorker = u;
      if (!destWorker) destWorker = u;
    } catch {
      workers = [];
    } finally {
      loadingWorkers = false;
    }
  }

  async function ensurePikpakAccountsLoaded() {
    loadingAccounts = true;
    try {
      const res = await api<{ items?: PikpakAccountOption[] }>('/pikpak/accounts', { quiet: true });
      const list = Array.isArray(res?.items) ? res.items : [];
      pikpakAccounts = list;
      if (!selectedAccountId && list.length) {
        selectedAccountId = list[0].id;
      }
    } catch {
      pikpakAccounts = [];
    } finally {
      loadingAccounts = false;
    }
  }

  function resetWizardState(url: string, provider: QuickDownloadProvider) {
    step = 'input';
    urlInput = url;
    manualProvider = provider;
    activeProvider = null;
    inspectError = '';
    submitError = '';
    ariaPreviewItems = [];
    ariaSelection.resetForFolderChange({ clearQuery: true });
    ariaSelection.setSizeFilter('all');
    ariaSelection.setSortMode('name_asc');
    shareId = '';
    shareTitle = '';
    passCode = '';
    passCodeToken = '';
    needsPassCode = false;
    passCodeHint = '';
    breadcrumbs = [{ id: '', name: 'Root Share' }];
    shareEntries = [];
    includeShareRoot = false;
    shareSelection.resetForFolderChange({ clearQuery: true });
    shareSelection.setSizeFilter('all');
    shareSelection.setSortMode('name_asc');
    selectedFolders = [];
    browsedFolder = '/workspace';
    initialFolder = '/workspace';
    subfolder = '';
    ariaRoute = 'non';
  }

  $effect(() => {
    const open = quickDownload.isOpen;
    const seq = quickDownload.requestSeq;
    if (!open) return;
    if (seq === lastOpenedSeq) return;
    lastOpenedSeq = seq;
    untrack(() => {
      inspectSeq += 1;
      resetWizardState(quickDownload.initialUrl, quickDownload.initialProvider);
      void tick().then(() => {
        if (quickDownload.isOpen && step === 'input') {
          urlInputEl?.focus();
        }
      });
      void (async () => {
        await ensureWorkersLoaded();
        if (!quickDownload.isOpen || quickDownload.requestSeq !== seq) return;
        if (quickDownload.autoInspect && quickDownload.initialUrl) {
          await startInspection();
        }
      })();
    });
  });

  async function startInspection() {
    const cleanUrl = urlInput.trim();
    const detected = detectQuickDownloadProvider(cleanUrl);
    const provider = effectiveProvider;
    if (!cleanUrl || !detected || !provider) {
      inspectError = 'Masukkan URL http:// atau https:// yang valid terlebih dahulu.';
      return;
    }
    if (provider === 'getlink') {
      await handoffToGetlink();
      return;
    }
    const openedSeq = quickDownload.requestSeq;
    activeProvider = provider;
    inspectError = '';
    submitError = '';
    await ensureWorkersLoaded();
    if (!quickDownload.isOpen || quickDownload.requestSeq !== openedSeq) return;

    if (isAria2Provider(provider)) {
      await inspectAria2Source(cleanUrl, provider);
    } else {
      await inspectCloudShare(cleanUrl, '', { resetBreadcrumbs: true });
    }
  }

  async function handoffToGetlink() {
    const cleanUrl = urlInput.trim();
    if (!detectQuickDownloadProvider(cleanUrl)) {
      inspectError = 'Masukkan URL http:// atau https:// yang valid terlebih dahulu.';
      return;
    }
    if (embedded && onSwitchToDecrypt) {
      onSwitchToDecrypt(cleanUrl, 'getlink');
      return;
    }
    quickDownload.close();
    await goto(`/decrypt/?url=${encodeURIComponent(cleanUrl)}`);
  }

  async function inspectAria2Source(cleanUrl: string, provider: Aria2Provider) {
    const previewWorker = utamaWorker || pickUtamaWorker(workers);
    if (!previewWorker) {
      inspectError = 'Worker utama tidak tersedia untuk pratinjau.';
      return;
    }
    const openedSeq = quickDownload.requestSeq;
    const seq = ++inspectSeq;
    inspecting = true;
    try {
      const previewBody: Record<string, unknown> = { sources: [cleanUrl] };
      if (manualProvider !== 'auto') {
        previewBody.resolver = provider;
      }
      const res = await api<{ items?: AriaPreviewItem[] }>(
        `/workers/${encodeURIComponent(previewWorker)}/aria2/links/preview`,
        {
          method: 'POST',
          body: JSON.stringify(previewBody),
        }
      );
      if (!quickDownload.isOpen || quickDownload.requestSeq !== openedSeq || seq !== inspectSeq) return;
      const items = Array.isArray(res?.items) ? res.items : [];
      const firstErr = items.find((i) => i.error)?.error;
      ariaPreviewItems = items;
      const allKeys: string[] = [];
      for (const src of items) {
        for (const f of src.files || []) {
          allKeys.push(`${src.source_index}:${f.item_id}`);
        }
      }
      if (!allKeys.length) {
        inspectError = firstErr || 'Tidak ada file yang ditemukan dari URL tersebut.';
        return;
      }
      ariaSelection.resetForFolderChange({ clearQuery: true });
      ariaSelection.setSizeFilter('all');
      ariaSelection.setSortMode('name_asc');
      ariaSelection.setSelectedIds(allKeys);
      step = isSingleResolvedDirectItems(items, provider) ? 'destination' : 'select';
    } catch (cause) {
      if (!quickDownload.isOpen || quickDownload.requestSeq !== openedSeq || seq !== inspectSeq) return;
      inspectError = cause instanceof Error ? cause.message : 'Gagal memeriksa URL.';
    } finally {
      if (seq === inspectSeq) inspecting = false;
    }
  }

  async function inspectCloudShare(
    cleanUrl: string,
    parentId = '',
    options?: { resetBreadcrumbs?: boolean }
  ) {
    const openedSeq = quickDownload.requestSeq;
    const seq = ++inspectSeq;
    inspecting = true;
    inspectError = '';
    shareSelection.resetForFolderChange({ clearQuery: options?.resetBreadcrumbs });
    try {
      const body: Record<string, string> = {
        url: cleanUrl,
        pass_code: passCode.trim(),
        parent_id: parentId,
      };
      if (parentId && passCodeToken) {
        body.pass_code_token = passCodeToken;
      }
      const res = await post<{
        provider?: 'pikpak' | 'terabox' | 'yandex';
        share_id?: string;
        title?: string;
        pass_code_token?: string;
        needs_pass_code?: boolean;
        status_text?: string;
        items?: ShareEntry[];
      }>('/pikpak/shares/inspect', body);
      if (!quickDownload.isOpen || quickDownload.requestSeq !== openedSeq || seq !== inspectSeq) return;
      shareId = String(res.share_id || '');
      shareTitle = String(
        res.title ||
          (activeProvider === 'terabox'
            ? 'Share TeraBox'
            : activeProvider === 'yandex'
              ? 'Share Yandex Disk'
              : 'Share PikPak')
      );
      if (res.pass_code_token) passCodeToken = String(res.pass_code_token);
      if (res.needs_pass_code) {
        needsPassCode = true;
        passCodeHint = res.status_text || 'Share ini membutuhkan kode ekstraksi / passcode.';
        shareEntries = [];
        step = 'select';
        return;
      }
      needsPassCode = false;
      passCodeHint = '';
      if (options?.resetBreadcrumbs) {
        breadcrumbs = [{ id: '', name: shareTitle || 'Root Share' }];
      }
      shareEntries = Array.isArray(res.items) ? res.items : [];
      if (
        (activeProvider === 'terabox' || activeProvider === 'yandex') &&
        shareEntries.length === 1 &&
        shareEntries[0].kind !== 'drive#folder'
      ) {
        shareSelection.setSelectedIds([shareEntries[0].id]);
      }
      step = 'select';
    } catch (cause) {
      if (!quickDownload.isOpen || quickDownload.requestSeq !== openedSeq || seq !== inspectSeq) return;
      inspectError = cause instanceof Error ? cause.message : 'Gagal memuat isi link share.';
    } finally {
      if (seq === inspectSeq) inspecting = false;
    }
  }

  function openShareFolder(entry: ShareEntry) {
    if (entry.kind !== 'drive#folder') return;
    const nextParentId =
      activeProvider === 'terabox' || activeProvider === 'yandex' ? (entry.path || entry.id) : entry.id;
    breadcrumbs = [...breadcrumbs, { id: nextParentId, name: entry.name }];
    shareSelection.resetForFolderChange({ clearQuery: true });
    void inspectCloudShare(urlInput.trim(), nextParentId);
  }

  function goToBreadcrumb(index: number) {
    const target = breadcrumbs[index];
    if (!target) return;
    breadcrumbs = breadcrumbs.slice(0, index + 1);
    shareSelection.resetForFolderChange({ clearQuery: true });
    void inspectCloudShare(urlInput.trim(), target.id);
  }

  async function goToDestinationStep() {
    if (selectedCount === 0) return;
    submitError = '';
    step = 'destination';
    await ensureWorkersLoaded();
    if (activeProvider === 'pikpak') {
      await ensurePikpakAccountsLoaded();
    }
  }

  function goBackToSelect() {
    submitError = '';
    step = isResolvedSingleDirect ? 'input' : 'select';
  }

  async function submitDownload() {
    if (!activeProvider || !destWorker || workspaceTarget.error || selectedCount === 0) return;
    if (activeProvider === 'pikpak' && !selectedAccountId) {
      submitError = 'Pilih akun PikPak yang valid terlebih dahulu.';
      return;
    }
    const openedSeq = quickDownload.requestSeq;
    const onQueuedCb = quickDownload.onQueued;
    submitting = true;
    submitError = '';
    try {
      let result: QuickDownloadResult;
      if (isAria2Provider(activeProvider)) {
        const selections: Record<string, string[]> = {};
        const resolvedItems: Record<
          string,
          { direct_url: string; file_name: string; item_id: string; headers?: Record<string, string> }
        > = {};
        for (const f of selectedAriaFiles) {
          const key = String(f.sourceIndex);
          selections[key] = [...(selections[key] || []), f.itemId];
          if (f.directUrl) {
            resolvedItems[key] = {
              direct_url: f.directUrl,
              file_name: f.fileName,
              item_id: f.itemId,
              ...(f.headers && Object.keys(f.headers).length ? { headers: f.headers } : {}),
            };
          }
        }
        const enqueueBody: Record<string, unknown> = {
          sources: [urlInput.trim()],
          selections,
          directory: workspaceTarget.path,
          route: ariaRoute,
        };
        if (manualProvider !== 'auto') {
          enqueueBody.resolver = activeProvider;
        }
        if (Object.keys(resolvedItems).length > 0) {
          enqueueBody.resolved_items = resolvedItems;
        }
        await api(`/workers/${encodeURIComponent(destWorker)}/aria2/links/enqueue`, {
          method: 'POST',
          body: JSON.stringify(enqueueBody),
        });
        result = {
          provider: activeProvider,
          worker: destWorker,
          directory: workspaceTarget.path,
          count: selectedAriaFiles.length,
        };
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('tme3:aria2-tasks-changed'));
        }
      } else if (activeProvider === 'pikpak') {
        const res = await post<{ job_id?: string; batch_id?: string; worker?: string; directory?: string; count?: number }>(
          `/pikpak/accounts/${encodeURIComponent(selectedAccountId)}/shares/import`,
          {
            share_id: shareId,
            pass_code_token: passCodeToken,
            file_ids: selectedShareEntries.map((e) => e.id),
            selected_names: selectedShareEntries.map((e) => e.name),
            worker: destWorker,
            directory: workspaceTarget.path,
          }
        );
        result = {
          provider: 'pikpak',
          job_id: res.job_id,
          batch_id: res.batch_id,
          worker: res.worker || destWorker,
          directory: res.directory || workspaceTarget.path,
          count: Number(res.count || selectedShareEntries.length),
        };
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('tme3:jobs-changed'));
        }
      } else if (activeProvider === 'yandex') {
        const res = await post<{ job_id?: string; batch_id?: string; worker?: string; directory?: string; count?: number }>(
          '/pikpak/shares/yandex/downloads',
          {
            share_id: shareId,
            share_url: urlInput.trim(),
            selections: selectedShareEntries.map((e) => {
              const meta = e as ShareEntry & { mime_type?: string; media_type?: string; is_video?: boolean };
              return {
                id: e.id,
                kind: e.kind,
                name: e.name,
                size: e.size || 0,
                path: e.path || '',
                mime_type: meta.mime_type || '',
                media_type: meta.media_type || '',
                is_video: Boolean(meta.is_video),
              };
            }),
            worker: destWorker,
            directory: workspaceTarget.path,
            include_share_root: includeShareRoot,
          }
        );
        result = {
          provider: 'yandex',
          job_id: res.job_id,
          batch_id: res.batch_id,
          worker: res.worker || destWorker,
          directory: res.directory || workspaceTarget.path,
          count: Number(res.count || selectedShareEntries.length),
        };
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('tme3:jobs-changed'));
        }
      } else {
        const res = await post<{ job_id?: string; batch_id?: string; worker?: string; directory?: string; count?: number }>(
          '/pikpak/shares/terabox/downloads',
          {
            share_id: shareId,
            share_url: urlInput.trim(),
            pass_code: passCode.trim(),
            selections: selectedShareEntries.map((e) => ({
              id: e.id,
              kind: e.kind,
              name: e.name,
              size: e.size || 0,
              path: e.path || '',
            })),
            worker: destWorker,
            directory: workspaceTarget.path,
            include_share_root: includeShareRoot,
          }
        );
        result = {
          provider: 'terabox',
          job_id: res.job_id,
          batch_id: res.batch_id,
          worker: res.worker || destWorker,
          directory: res.directory || workspaceTarget.path,
          count: Number(res.count || selectedShareEntries.length),
        };
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('tme3:jobs-changed'));
        }
      }
      if (quickDownload.requestSeq === openedSeq) {
        onQueuedCb?.(result);
        onSubmitted?.(result);
        quickDownload.close();
      }
    } catch (cause) {
      if (quickDownload.requestSeq === openedSeq) {
        submitError = cause instanceof Error ? cause.message : 'Gagal mengirim unduhan ke antrean.';
      }
    } finally {
      if (quickDownload.requestSeq === openedSeq) submitting = false;
    }
  }

  function handleWindowKeydown(event: KeyboardEvent) {
    if (embedded || !quickDownload.isOpen || event.defaultPrevented || event.key !== 'Escape') return;
    event.preventDefault();
    quickDownload.close();
  }
</script>

<svelte:window
  onkeydown={handleWindowKeydown}
  onpointerup={stopAllDragSelect}
  onpointercancel={stopAllDragSelect}
  onblur={stopAllDragSelect}
/>

{#snippet wizardContent()}
  {#if embedded && step !== 'input'}
    <div class="border-b border-[var(--line)] bg-[var(--surface-soft)]/40 px-4 py-2 text-xs">
      <div class="font-extrabold">
        {#if step === 'select'}
          Langkah 1/2 · Pilih file ({activeProvider ? providerDisplayLabel(activeProvider) : ''})
        {:else}
          Langkah 2/2 · Pilih tujuan unduhan
        {/if}
      </div>
      {#if activeProvider}
        <p class="muted mt-0.5 truncate font-mono text-[11px]">{urlInput.trim()}</p>
      {/if}
    </div>
  {/if}

  <div class="min-h-0 flex-1 space-y-3 overflow-y-auto p-4 text-xs">
    {#if step === 'input'}
      <label class="block space-y-1">
        <span class="font-bold">URL sumber (1 URL per wizard)</span>
        <input
          bind:this={urlInputEl}
          type="text"
          class="field w-full text-xs"
          placeholder="https://mypikpak.com/s/... · https://1024terabox.com/s/... · https://disk.yandex.ru/d/... · https://..."
          aria-label="URL sumber unduhan cepat"
          bind:value={urlInput}
        />
      </label>

      {#if detectedSafelink && onSwitchToDecrypt}
        <div
          class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-indigo-400/50 bg-indigo-50/70 p-2.5 text-indigo-950 dark:border-indigo-800 dark:bg-indigo-950/50 dark:text-indigo-200"
          data-testid="safelink-detected-banner"
        >
          <div class="flex min-w-0 items-center gap-2">
            <KeyRound size={15} class="shrink-0 text-indigo-500" />
            <span>
              Terdeteksi <strong>{detectedSafelink.kind === 'url_param' ? 'URL Safelink (?o=)' : 'teks hex terenkripsi'}</strong>. Dekripsi langsung di tab Dekripsi &amp; Getlink?
            </span>
          </div>
          <button
            type="button"
            class="button primary !min-h-0 !px-2.5 !py-1 text-[11px]"
            onclick={() => onSwitchToDecrypt(detectedSafelink.raw, 'safelink')}
          >
            <KeyRound size={12} />Buka di Dekripsi
          </button>
        </div>
      {/if}

          <div class="grid gap-3 sm:grid-cols-2">
            <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5">
              <span class="muted block text-[10px] font-bold uppercase">Deteksi otomatis</span>
              <strong>{detectedProvider ? providerDisplayLabel(detectedProvider) : 'Belum terdeteksi'}</strong>
            </div>
            <label class="block space-y-1">
              <span class="font-bold">Provider (manual jika perlu)</span>
              <select class="field w-full text-xs" aria-label="Pilih provider manual" bind:value={manualProvider}>
                <option value="auto">Otomatis</option>
                <option value="vidoy">Vidoy / Embed Video (Resolver)</option>
                <option value="slicedrive">SliceDrive (Resolver)</option>
                <option value="bunkr">Bunkr (Aria2 Links)</option>
                <option value="direct">Direct URL (Aria2 Links)</option>
                <option value="pikpak">PikPak Share</option>
                <option value="terabox">TeraBox Share</option>
                <option value="yandex">Yandex Disk Share</option>
                <option value="getlink">GetLink (tautan perantara)</option>
              </select>
            </label>
          </div>

          {#if effectiveProvider === 'getlink'}
            <p class="rounded-xl border border-amber-300 bg-amber-50 p-3 text-amber-900 dark:border-amber-900 dark:bg-amber-950/60 dark:text-amber-200">
              Host ini adalah tautan perantara GetLink. Lanjutkan ke halaman GetLink agar URL dipecahkan sesuai aturan retry tanpa dikirim langsung ke Aria2.
            </p>
          {/if}

          {#if inspectError}
            <p class="rounded-xl bg-rose-50 p-2.5 text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">{inspectError}</p>
          {/if}
        {:else if step === 'select'}
          {#if inspecting}
            <p class="muted flex items-center gap-2 py-6 text-xs"><RefreshCw size={14} class="animate-spin" />Memeriksa isi tautan…</p>
          {:else if isAria2Provider(activeProvider)}
            {#if isSingleDirectFile && flatAriaFiles[0]}
              {@const single = flatAriaFiles[0]}
              <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/40 p-3 space-y-1.5">
                <div class="flex items-center justify-between gap-2">
                  <div class="flex min-w-0 items-center gap-2">
                    <FileText size={15} class="shrink-0 text-sky-500" />
                    <span class="truncate font-bold">{single.fileName}</span>
                  </div>
                  <span class="badge queued shrink-0">{single.kind}</span>
                </div>
                <div class="muted flex flex-wrap items-center justify-between gap-2 text-[11px]">
                  <span>Pratinjau via {utamaWorker}</span>
                  <span class="font-mono">
                    {single.size !== null ? formatExplorerBytes(single.size) : 'Ukuran tidak tersedia (tetap dapat dilanjutkan)'}
                  </span>
                </div>
              </div>
            {:else}
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <span class="font-bold">{flatAriaFiles.length} file ditemukan</span>
                  <span class="muted ml-2">(pratinjau via {utamaWorker})</span>
                </div>
              </div>

              <div class="flex flex-wrap items-center gap-2">
                <div class="relative flex-1 min-w-[10rem]">
                  <Search size={13} class="muted pointer-events-none absolute left-2.5 top-2.5" />
                  <input
                    type="search"
                    class="field w-full !pl-8 text-xs"
                    placeholder="Cari file…"
                    aria-label="Cari file pratinjau"
                    value={ariaSelection.query}
                    oninput={(event) => ariaSelection.setQuery(event.currentTarget.value)}
                  />
                </div>
                {#if ariaHasKnownSizes}
                  <select
                    class="field !w-36 text-xs"
                    aria-label="Filter ukuran pratinjau"
                    value={ariaSelection.sizeFilter}
                    onchange={(event) => ariaSelection.setSizeFilter(event.currentTarget.value as ExplorerSizeFilter)}
                  >
                    <option value="all">Semua ukuran</option>
                    <option value="small">&lt; 100 MiB</option>
                    <option value="medium">100 MiB – 1 GiB</option>
                    <option value="large">&gt; 1 GiB</option>
                  </select>
                {/if}
                <select
                  class="field !w-40 text-xs"
                  aria-label="Urutkan pratinjau"
                  value={ariaSelection.sortMode}
                  onchange={(event) => ariaSelection.setSortMode(event.currentTarget.value as ExplorerSortMode)}
                >
                  <option value="name_asc">Nama A–Z</option>
                  <option value="name_desc">Nama Z–A</option>
                  <option value="size_desc">Ukuran terbesar</option>
                  <option value="size_asc">Ukuran terkecil</option>
                </select>
              </div>

              {#if !ariaSelection.visibleEntries.length}
                <p class="muted p-4 text-center">Tidak ada file yang cocok.</p>
              {:else}
                <ExplorerPagination
                  pagination={ariaSelection.pagination}
                  showJumpToPage
                  testId="quick-aria-pagination"
                  onpagechange={ariaSelection.setPage}
                />

                <ExplorerSelectionToolbar
                  pageSelectableCount={ariaSelection.pageSelectableEntries.length}
                  allMatchingCount={ariaSelection.selectableEntries.length}
                  allPageSelected={ariaSelection.allPageSelected}
                  allMatchingSelected={ariaSelection.allVisibleSelected}
                  ontogglepage={ariaSelection.toggleSelectCurrentPage}
                  ontoggleall={ariaSelection.toggleSelectAllMatching}
                />

                <ul
                  class="max-h-64 divide-y divide-[var(--line)] overflow-y-auto rounded-xl border border-[var(--line)]"
                  class:select-none={ariaSelection.dragging}
                >
                  {#each ariaSelection.pageEntries as entry (entry.id)}
                    {@const f = entry.raw!}
                    {@const isSelected = ariaSelection.isSelected(entry.id)}
                    <li
                      data-testid="quick-aria-row"
                      data-selected={isSelected ? 'true' : 'false'}
                      class="flex cursor-pointer items-center gap-2.5 px-3 py-2 transition-colors {isSelected
                        ? 'bg-sky-50/75 dark:bg-sky-950/35'
                        : 'hover:bg-[var(--surface-soft)]/50'}"
                      onpointerdown={(event) => ariaSelection.handleRowPointerDown(entry.id, event)}
                      onpointerenter={() => ariaSelection.handleRowPointerEnter(entry.id)}
                    >
                      <input
                        type="checkbox"
                        aria-label={`Pilih file ${f.fileName}`}
                        checked={isSelected}
                        onclick={(ev) => ariaSelection.handleCheckboxClick(entry.id, ev)}
                      />
                      <FileText size={14} class="shrink-0 text-sky-500" />
                      <span class="min-w-0 flex-1 truncate font-semibold">{f.fileName}</span>
                      <span class="badge queued shrink-0">{f.kind}</span>
                      <span class="muted shrink-0 font-mono text-[11px]">
                        {f.size !== null ? formatExplorerBytes(f.size) : 'Ukuran tidak tersedia'}
                      </span>
                    </li>
                  {/each}
                </ul>
              {/if}

              <ExplorerSelectionBar
                summary={ariaSelection.selectionSummary}
                itemLabel="file"
                testId="quick-aria-selection-bar"
                sticky={false}
                onclear={ariaSelection.clearSelection}
              />
            {/if}
          {:else}
            <!-- PikPak / TeraBox share selection -->
            {#if needsPassCode}
              <div class="space-y-2 rounded-xl border border-amber-300 bg-amber-50 p-3 text-amber-900 dark:border-amber-900 dark:bg-amber-950/60 dark:text-amber-200">
                <p class="flex items-center gap-1.5 font-semibold"><Lock size={14} />{passCodeHint}</p>
                <div class="flex gap-2">
                  <input type="text" class="field flex-1 text-xs" placeholder="Kode ekstraksi / passcode" aria-label="Passcode share" bind:value={passCode} />
                  <button type="button" class="button primary text-xs" onclick={() => void inspectCloudShare(urlInput.trim(), '', { resetBreadcrumbs: true })}>Buka</button>
                </div>
              </div>
            {:else}
              <div class="flex flex-wrap items-center gap-1.5 text-[11px]">
                {#each breadcrumbs as crumb, idx (crumb.id || idx)}
                  {#if idx > 0}<span class="muted">/</span>{/if}
                  <button type="button" class="font-semibold hover:underline" onclick={() => goToBreadcrumb(idx)}>{crumb.name}</button>
                {/each}
              </div>

              <div class="flex flex-wrap items-center gap-2">
                <div class="relative flex-1 min-w-[10rem]">
                  <Search size={13} class="muted pointer-events-none absolute left-2.5 top-2.5" />
                  <input
                    type="search"
                    class="field w-full !pl-8 text-xs"
                    placeholder="Cari file di share…"
                    aria-label="Cari file share"
                    value={shareSelection.query}
                    oninput={(event) => shareSelection.setQuery(event.currentTarget.value)}
                  />
                </div>
                <select
                  class="field !w-36 text-xs"
                  aria-label="Filter ukuran share"
                  value={shareSelection.sizeFilter}
                  onchange={(event) => shareSelection.setSizeFilter(event.currentTarget.value as ExplorerSizeFilter)}
                >
                  <option value="all">Semua ukuran</option>
                  <option value="small">&lt; 100 MiB</option>
                  <option value="medium">100 MiB – 1 GiB</option>
                  <option value="large">&gt; 1 GiB</option>
                </select>
                <select
                  class="field !w-40 text-xs"
                  aria-label="Urutkan file share"
                  value={shareSelection.sortMode}
                  onchange={(event) => shareSelection.setSortMode(event.currentTarget.value as ExplorerSortMode)}
                >
                  <option value="name_asc">Nama A–Z</option>
                  <option value="name_desc">Nama Z–A</option>
                  <option value="size_desc">Ukuran terbesar</option>
                  <option value="size_asc">Ukuran terkecil</option>
                </select>
              </div>

              {#if !shareSelection.visibleEntries.length}
                <p class="muted p-4 text-center">Tidak ada item yang cocok.</p>
              {:else}
                <ExplorerPagination
                  pagination={shareSelection.pagination}
                  showJumpToPage
                  testId="quick-share-pagination"
                  onpagechange={shareSelection.setPage}
                />

                <ExplorerSelectionToolbar
                  pageSelectableCount={shareSelection.pageSelectableEntries.length}
                  allMatchingCount={shareSelection.selectableEntries.length}
                  allPageSelected={shareSelection.allPageSelected}
                  allMatchingSelected={shareSelection.allVisibleSelected}
                  ontogglepage={shareSelection.toggleSelectCurrentPage}
                  ontoggleall={shareSelection.toggleSelectAllMatching}
                />

                <ul
                  class="max-h-60 divide-y divide-[var(--line)] overflow-y-auto rounded-xl border border-[var(--line)]"
                  class:select-none={shareSelection.dragging}
                >
                  {#each shareSelection.pageEntries as item (item.id)}
                    {@const entry = item.raw!}
                    {@const isSelected = shareSelection.isSelected(item.id)}
                    <li
                      data-testid="quick-share-row"
                      data-selected={isSelected ? 'true' : 'false'}
                      class="flex cursor-pointer items-center gap-2 px-3 py-2 transition-colors {isSelected
                        ? 'bg-sky-50/75 dark:bg-sky-950/35'
                        : 'hover:bg-[var(--surface-soft)]/50'}"
                      onpointerdown={(event) => shareSelection.handleRowPointerDown(item.id, event)}
                      onpointerenter={() => shareSelection.handleRowPointerEnter(item.id)}
                    >
                      <input
                        type="checkbox"
                        aria-label={`Pilih item ${entry.name}`}
                        checked={isSelected}
                        onclick={(ev) => shareSelection.handleCheckboxClick(item.id, ev)}
                      />
                      {#if entry.kind === 'drive#folder'}
                        <Folder size={14} class="shrink-0 text-amber-500" />
                        <button type="button" class="min-w-0 flex-1 truncate text-left font-semibold hover:underline" onclick={() => openShareFolder(entry)}>{entry.name}</button>
                      {:else}
                        <FileText size={14} class="shrink-0 text-sky-500" />
                        <span class="min-w-0 flex-1 truncate font-semibold">{entry.name}</span>
                      {/if}
                      <span class="muted shrink-0 font-mono text-[11px]">
                        {entry.size > 0 ? formatExplorerBytes(entry.size) : 'Ukuran tidak tersedia'}
                      </span>
                    </li>
                  {/each}
                </ul>
              {/if}

              <ExplorerSelectionBar
                summary={shareSelection.selectionSummary}
                itemLabel="item"
                testId="quick-share-selection-bar"
                sticky={false}
                onclear={shareSelection.clearSelection}
              />
            {/if}
          {/if}

          {#if inspectError}
            <p class="rounded-xl bg-rose-50 p-2.5 text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">{inspectError}</p>
          {/if}
        {:else}
          <!-- Step 2: Destination selection (compact 2-column 1-viewport layout) -->
          <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 px-2.5 py-1.5 text-[11px]">
            <div>
              <b>{selectedCount} item</b> siap diunduh ({activeProvider ? providerDisplayLabel(activeProvider) : ''})
              {#if activeSelectionSummary.sizeLabel}
                · Total {activeSelectionSummary.sizeLabel}
              {/if}
            </div>
            {#if isResolvedSingleDirect && flatAriaFiles[0]}
              <div class="flex min-w-0 items-center gap-1.5 text-[11px]">
                <span class="max-w-[16rem] truncate font-semibold">{flatAriaFiles[0].fileName}</span>
                <span class="badge queued shrink-0">Direct link &amp; header siap</span>
              </div>
            {/if}
          </div>

          <div class="grid min-h-0 flex-1 gap-3 md:grid-cols-[1.15fr_.85fr]">
            <div class="flex min-h-0 flex-col gap-1.5">
              {#if destWorker}
                <span class="block text-[11px] font-bold">Folder Workspace tujuan</span>
                <WorkspaceExplorer
                  worker={destWorker}
                  initialPath={initialFolder}
                  single={true}
                  compact={true}
                  bind:selected={selectedFolders}
                  bind:current={browsedFolder}
                />
              {/if}
            </div>

            <div class="flex flex-col gap-2.5">
              <label class="block space-y-1">
                <span class="text-[11px] font-bold">Worker tujuan</span>
                <select
                  class="field !py-1.5 w-full text-xs"
                  aria-label="Worker tujuan unduhan"
                  bind:value={destWorker}
                  disabled={loadingWorkers}
                  onchange={() => { selectedFolders = []; browsedFolder = '/workspace'; initialFolder = '/workspace'; }}
                >
                  {#each workers.filter((w) => w.enabled !== false) as w (w.name)}
                    <option value={w.name}>{w.name}</option>
                  {/each}
                </select>
              </label>

              {#if activeProvider === 'pikpak'}
                <label class="block space-y-1">
                  <span class="text-[11px] font-bold">Akun PikPak (wajib)</span>
                  <select
                    class="field !py-1.5 w-full text-xs"
                    aria-label="Akun PikPak tujuan"
                    bind:value={selectedAccountId}
                    disabled={loadingAccounts}
                  >
                    {#if !pikpakAccounts.length}
                      <option value="">Tidak ada akun PikPak</option>
                    {/if}
                    {#each pikpakAccounts as acc (acc.id)}
                      <option value={acc.id}>{acc.label || acc.email || acc.id}</option>
                    {/each}
                  </select>
                </label>
              {:else if isAria2Provider(activeProvider)}
                <label class="block space-y-1">
                  <span class="text-[11px] font-bold">Rute jaringan Aria2</span>
                  <select class="field !py-1.5 w-full text-xs" aria-label="Rute jaringan Aria2" bind:value={ariaRoute}>
                    <option value="non">Direct</option>
                    <option value="tor">Tor</option>
                  </select>
                </label>
              {/if}

              <label class="block space-y-1">
                <span class="muted text-[11px] font-semibold">Subfolder tambahan (opsional)</span>
                <input type="text" class="field !py-1.5 w-full text-xs" placeholder="mis. batch-baru" aria-label="Subfolder tujuan" bind:value={subfolder} />
              </label>

              <p class="muted rounded-lg border border-[var(--line)] bg-[var(--surface-soft)]/40 px-2.5 py-1.5 font-mono text-[11px] break-all">
                Path akhir: <b>{workspaceTarget.error ? workspaceTarget.error : workspaceTarget.path}</b>
              </p>

              {#if activeProvider === 'terabox' || activeProvider === 'yandex'}
                <label class="flex items-start gap-2 rounded-xl border border-[var(--line)] bg-[var(--panel)] p-2 text-xs">
                  <input
                    type="checkbox"
                    class="mt-0.5"
                    bind:checked={includeShareRoot}
                    disabled={submitting}
                  />
                  <span>
                    <span class="block font-bold">
                      Sertakan folder root share {activeProvider === 'yandex' ? 'Yandex Disk' : 'TeraBox'}
                    </span>
                    <span class="muted block text-[10px]">
                      Default: folder root share dihilangkan, subfolder di bawahnya tetap dipertahankan.
                    </span>
                  </span>
                </label>
              {/if}

              {#if submitError}
                <p class="rounded-xl bg-rose-50 p-2 text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">{submitError}</p>
              {/if}
            </div>
          </div>
        {/if}
      </div>

      <footer class="flex items-center justify-between gap-2 border-t border-[var(--line)] px-4 py-3">
        <div>
          {#if step === 'select'}
            <button type="button" class="button secondary text-xs" onclick={() => { step = 'input'; }}>
              <ArrowLeft size={14} />Ganti URL
            </button>
          {:else if step === 'destination'}
            <button type="button" class="button secondary text-xs" onclick={goBackToSelect}>
              <ArrowLeft size={14} />Kembali
            </button>
          {/if}
        </div>
        <div class="flex items-center gap-2">
          <button type="button" class="button secondary text-xs" onclick={() => quickDownload.close()}>Batal</button>
          {#if step === 'input'}
            {#if effectiveProvider === 'getlink'}
              <button type="button" class="button primary text-xs" onclick={() => void handoffToGetlink()}>
                <ExternalLink size={14} />Buka di GetLink
              </button>
            {:else}
              <button
                type="button"
                class="button primary text-xs"
                disabled={inspecting || !urlInput.trim() || !effectiveProvider}
                onclick={() => void startInspection()}
              >
                <ArrowRight size={14} />{inspecting ? 'Memeriksa…' : 'Periksa & Pilih'}
              </button>
            {/if}
          {:else if step === 'select'}
            <button
              type="button"
              class="button primary text-xs"
              disabled={inspecting || needsPassCode || selectedCount === 0}
              onclick={() => void goToDestinationStep()}
            >
              Lanjut <ArrowRight size={14} />
            </button>
          {:else}
            <button
              type="button"
              class="button primary text-xs"
              disabled={submitting || !destWorker || Boolean(workspaceTarget.error) || (activeProvider === 'pikpak' && !selectedAccountId)}
              onclick={() => void submitDownload()}
            >
              <Download size={14} />{submitting ? 'Mengirim…' : 'Mulai Unduh'}
            </button>
          {/if}
        </div>
      </footer>
{/snippet}

{#if embedded}
  <div class="flex min-h-0 flex-1 flex-col">
    {@render wizardContent()}
  </div>
{:else if quickDownload.isOpen}
  <div
    class="fixed inset-0 z-[96] flex items-center justify-center bg-slate-950/60 p-4 backdrop-blur-xs"
    role="presentation"
    onclick={(event) => { if (event.target === event.currentTarget) quickDownload.close(); }}
  >
    <div
      class="flex max-h-[88vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] shadow-2xl"
      role="dialog"
      aria-modal="true"
      aria-label="Wizard unduhan cepat"
    >
      <header class="flex items-center justify-between gap-2 border-b border-[var(--line)] px-4 py-3">
        <div class="min-w-0">
          <div class="flex items-center gap-2">
            <Link2 size={16} class="text-sky-500" />
            <h2 class="truncate text-sm font-extrabold">
              {#if step === 'input'}
                Tambah unduhan cepat
              {:else if step === 'select'}
                Langkah 1/2 · Pilih file ({activeProvider ? providerDisplayLabel(activeProvider) : ''})
              {:else}
                Langkah 2/2 · Pilih tujuan unduhan
              {/if}
            </h2>
          </div>
          {#if activeProvider && step !== 'input'}
            <p class="muted mt-0.5 truncate font-mono text-[11px]">{urlInput.trim()}</p>
          {/if}
        </div>
        <button
          type="button"
          class="icon-button !h-8 !w-8 shrink-0"
          aria-label="Tutup wizard unduhan cepat"
          onclick={() => quickDownload.close()}
        >
          <X size={15} />
        </button>
      </header>
      {@render wizardContent()}
    </div>
  </div>
{/if}
