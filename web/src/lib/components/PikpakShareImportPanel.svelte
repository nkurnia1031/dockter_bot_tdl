<script lang="ts">
  import { FileText, Folder, Import, Link2, Lock, RefreshCw } from '@lucide/svelte';
  import { post } from '$lib/api';
  import PikpakFolderPickerModal from '$lib/components/PikpakFolderPickerModal.svelte';
  import {
    canPikpakWrite,
    filterAndSortPikpakEntries,
    formatPikpakBytes,
    formatPikpakEntrySize,
    type Crumb,
    type DriveEntry,
    type SizeFilter,
    type SortMode,
  } from '$lib/pikpak-explorer-utils';

  type AccountSummary = {
    id: string;
    label: string;
    status: string;
    scope?: string[];
  };

  type ShareInspectResponse = {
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
  };

  let {
    activeAccount = null,
    defaultTargetBreadcrumbs = [{ id: '', name: 'Root' }],
    onimported,
  }: {
    activeAccount?: AccountSummary | null;
    defaultTargetBreadcrumbs?: Crumb[];
    onimported?: (parentId: string) => void;
  } = $props();

  let shareUrlInput = $state('');
  let passCodeInput = $state('');
  let loadingShare = $state(false);
  let shareError = $state('');
  let shareNotice = $state('');

  let loadedUrl = $state('');
  let shareId = $state('');
  let shareTitle = $state('');
  let shareOwner = $state('');
  let shareFileCount = $state(0);
  let passCodeToken = $state('');
  let needsPassCode = $state(false);
  let passCodeHint = $state('');

  let breadcrumbs = $state<Crumb[]>([{ id: '', name: 'Root Share' }]);
  let entries = $state<DriveEntry[]>([]);
  let selectedIds = $state<string[]>([]);
  let filterText = $state('');
  let sizeFilter = $state<SizeFilter>('all');
  let sortMode = $state<SortMode>('name_asc');
  let reqSeq = 0;

  // Import Folder Picker modal state
  let importDialogOpen = $state(false);
  let importTargets = $state<DriveEntry[]>([]);
  let importSubmitting = $state(false);
  let importError = $state('');

  let hasWriteAccess = $derived(
    Boolean(activeAccount && activeAccount.status === 'valid' && canPikpakWrite(activeAccount.scope))
  );
  let importDisabledReason = $derived.by(() => {
    if (!activeAccount) return 'Pilih akun PikPak aktif terlebih dahulu untuk mengimpor.';
    if (activeAccount.status !== 'valid') return 'Akun PikPak aktif memerlukan token baru.';
    if (!canPikpakWrite(activeAccount.scope)) {
      return 'Token akun aktif hanya read-only; butuh izin files:write atau files:manage untuk Import.';
    }
    return '';
  });

  let currentShareFolder = $derived(
    breadcrumbs[breadcrumbs.length - 1] ?? { id: '', name: 'Root Share' }
  );
  let visibleEntries = $derived(
    filterAndSortPikpakEntries(entries, filterText, sizeFilter, sortMode)
  );
  let selectedEntries = $derived(entries.filter((item) => selectedIds.includes(item.id)));
  let selectedTotalSize = $derived(
    selectedEntries.reduce((sum, item) => sum + Number(item.size || 0), 0)
  );
  let importTargetsTotalSize = $derived(
    importTargets.reduce((sum, item) => sum + Number(item.size || 0), 0)
  );
  let allVisibleSelected = $derived(
    visibleEntries.length > 0 && visibleEntries.every((item) => selectedIds.includes(item.id))
  );

  function toggleSelect(id: string) {
    selectedIds = selectedIds.includes(id)
      ? selectedIds.filter((item) => item !== id)
      : [...selectedIds, id];
  }

  function toggleSelectAllVisible() {
    if (allVisibleSelected) {
      const visibleSet = new Set(visibleEntries.map((item) => item.id));
      selectedIds = selectedIds.filter((id) => !visibleSet.has(id));
      return;
    }
    selectedIds = [...new Set([...selectedIds, ...visibleEntries.map((item) => item.id)])];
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
    selectedIds = [];
    try {
      const res = await post<ShareInspectResponse>('/pikpak/shares/inspect', {
        url: cleanUrl,
        pass_code: options?.passCode ?? passCodeInput.trim(),
        parent_id: parentId,
        pass_code_token: options?.token ?? passCodeToken,
      });
      if (seq !== reqSeq) return;
      loadedUrl = res.url || cleanUrl;
      shareId = res.share_id;
      if (!parentId) {
        shareTitle = res.title || res.share_id;
        shareOwner = res.owner || '';
        shareFileCount = Number(res.file_count || 0);
      }
      if (res.pass_code_token) {
        passCodeToken = res.pass_code_token;
      }
      needsPassCode = Boolean(res.needs_pass_code);
      if (needsPassCode) {
        passCodeHint =
          res.status === 'PASS_CODE_ERROR'
            ? 'Kode ekstraksi salah. Periksa kembali lalu coba lagi.'
            : 'Link share ini dilindungi kode ekstraksi. Masukkan kode ekstraksi untuk membuka isinya.';
        entries = [];
        return;
      }
      passCodeHint = '';
      if (options?.resetBreadcrumbs) {
        breadcrumbs = [{ id: '', name: res.title || 'Root Share' }];
      }
      entries = res.items || [];
    } catch (cause) {
      if (seq !== reqSeq) return;
      shareError =
        cause instanceof Error ? cause.message : 'Isi link share PikPak tidak dapat dimuat.';
      if (options?.resetBreadcrumbs) {
        entries = [];
      }
    } finally {
      if (seq === reqSeq) loadingShare = false;
    }
  }

  async function submitShareInspect() {
    shareNotice = '';
    filterText = '';
    sizeFilter = 'all';
    passCodeToken = '';
    await fetchShareFolder(shareUrlInput, '', {
      resetBreadcrumbs: true,
      passCode: passCodeInput.trim(),
      token: '',
    });
  }

  async function openShareFolder(folder: DriveEntry) {
    if (!loadedUrl) return;
    breadcrumbs = [...breadcrumbs, { id: folder.id, name: folder.name }];
    filterText = '';
    await fetchShareFolder(loadedUrl, folder.id);
  }

  async function jumpBreadcrumb(index: number) {
    if (!loadedUrl) return;
    breadcrumbs = breadcrumbs.slice(0, index + 1);
    filterText = '';
    const target = breadcrumbs[breadcrumbs.length - 1];
    await fetchShareFolder(loadedUrl, target?.id ?? '');
  }

  function openImportDialog(items: DriveEntry[]) {
    if (!items.length || !hasWriteAccess) return;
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

  async function confirmImport(destination: Crumb) {
    if (!activeAccount || !shareId || !importTargets.length || importSubmitting) return;
    importSubmitting = true;
    importError = '';
    shareError = '';
    shareNotice = '';
    try {
      const res = await post<{
        status: string;
        task_id?: string;
        count: number;
        parent_id: string;
      }>(`/pikpak/accounts/${encodeURIComponent(activeAccount.id)}/shares/import`, {
        share_id: shareId,
        pass_code_token: passCodeToken,
        file_ids: importTargets.map((item) => item.id),
        parent_id: destination.id,
      });
      shareNotice =
        res.status === 'pending'
          ? `Import ${res.count} item ke "${destination.name}" diterima dan sedang diproses di server PikPak${res.task_id ? ` (ID tugas: ${res.task_id})` : ''}. Muat ulang Explorer setelah beberapa detik.`
          : `Berhasil mengimpor ${res.count} item ke folder "${destination.name}" pada akun ${activeAccount.label}.`;
      importDialogOpen = false;
      importTargets = [];
      selectedIds = [];
      if (res.status !== 'pending') {
        onimported?.(destination.id);
      }
    } catch (cause) {
      importError =
        cause instanceof Error ? cause.message : 'Gagal mengimpor item dari link share PikPak.';
    } finally {
      importSubmitting = false;
    }
  }
</script>

<section
  class="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-4 sm:p-5"
>
  <div>
    <h2 class="text-lg font-extrabold">Import dari Link Share PikPak</h2>
    <p class="muted mt-1 text-xs">
      Tempel tautan berbagi PikPak (<code>https://mypikpak.com/s/...</code>) untuk menjelajahi
      isi folder, menyaring/mengurutkan item, lalu mengimpor pilihan ke Akun PikPak aktif.
    </p>
  </div>

  <form
    class="grid gap-3 md:grid-cols-[1fr_11rem_auto]"
    onsubmit={(event) => {
      event.preventDefault();
      void submitShareInspect();
    }}
  >
    <div>
      <label class="block text-xs font-bold" for="pikpak-share-url">Link Share PikPak</label>
      <input
        id="pikpak-share-url"
        class="field mt-1 text-sm"
        type="url"
        placeholder="https://mypikpak.com/s/..."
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
        class="button primary w-full md:w-auto"
        disabled={loadingShare || !shareUrlInput.trim()}
      >
        <Link2 size={15} />
        {loadingShare ? 'Memuat…' : 'Buka Link Share'}
      </button>
    </div>
  </form>

  {#if importDisabledReason}
    <p class="rounded-xl bg-amber-50 p-3 text-xs text-amber-900 dark:bg-amber-950/60 dark:text-amber-200">
      {importDisabledReason} Anda tetap dapat menelusuri isi link share, namun tombol Import
      dinonaktifkan hingga akun memiliki izin yang sesuai.
    </p>
  {/if}

  {#if shareError}
    <p
      role="alert"
      class="rounded-xl bg-rose-50 p-3 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200"
    >
      {shareError}
    </p>
  {/if}

  {#if shareNotice}
    <p
      role="status"
      class="rounded-xl bg-emerald-50 p-3 text-sm text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"
    >
      {shareNotice}
    </p>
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

  {#if shareId && !needsPassCode}
    <div class="space-y-3 border-t border-[var(--line)] pt-4">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 class="text-base font-extrabold">{shareTitle || shareId}</h3>
          <p class="muted text-xs">
            ID: <code>{shareId}</code>
            {#if shareOwner}
              · oleh {shareOwner}
            {/if}
            {#if shareFileCount > 0}
              · {shareFileCount} item root
            {/if}
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <input
            class="field w-48 text-xs"
            aria-label="Cari nama di folder share"
            placeholder="Cari nama di folder share..."
            bind:value={filterText}
          />
          <select
            class="field w-40 text-xs"
            aria-label="Filter ukuran share"
            bind:value={sizeFilter}
          >
            <option value="all">Semua ukuran</option>
            <option value="small">&lt; 100 MiB</option>
            <option value="medium">100 MiB – 1 GiB</option>
            <option value="large">&gt; 1 GiB</option>
          </select>
          <select class="field w-44 text-xs" aria-label="Urutkan share" bind:value={sortMode}>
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
            disabled={loadingShare}
            onclick={() => void fetchShareFolder(loadedUrl, currentShareFolder.id)}
          >
            <RefreshCw size={14} /> Muat ulang
          </button>
        </div>
      </div>

      <nav aria-label="Breadcrumb Link Share PikPak" class="flex flex-wrap items-center gap-1 text-xs">
        {#each breadcrumbs as crumb, index (crumb.id || 'share-root')}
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

      {#if selectedEntries.length > 0}
        <div
          class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-300 bg-sky-50/60 px-3 py-2 text-xs dark:border-sky-800 dark:bg-sky-950/30"
        >
          <span class="font-bold">
            {selectedEntries.length} item share dipilih{selectedTotalSize > 0
              ? ` · ${formatPikpakBytes(selectedTotalSize)}`
              : ''}
          </span>
          <div class="flex flex-wrap items-center gap-2">
            <button
              type="button"
              class="button primary text-xs"
              disabled={!hasWriteAccess}
              title={importDisabledReason || 'Import item terpilih ke Akun PikPak aktif'}
              onclick={() => openImportDialog(selectedEntries)}
            >
              <Import size={14} /> Import terpilih ({selectedEntries.length})
            </button>
            <button
              type="button"
              class="button text-xs"
              onclick={() => {
                selectedIds = [];
              }}
            >
              Bersihkan pilihan
            </button>
          </div>
        </div>
      {/if}

      {#if loadingShare}
        <p class="muted text-sm">Memuat isi link share…</p>
      {:else if !visibleEntries.length}
        <p class="muted text-sm">
          {filterText.trim() || sizeFilter !== 'all'
            ? 'Tidak ada item share yang cocok dengan pencarian/filter.'
            : 'Folder share ini kosong.'}
        </p>
      {:else}
        <div class="overflow-x-auto">
          <table class="w-full text-left text-sm">
            <thead class="muted border-b border-[var(--line)] text-xs">
              <tr>
                <th class="w-8 py-2 pr-2">
                  <input
                    type="checkbox"
                    aria-label="Pilih semua item share"
                    checked={allVisibleSelected}
                    onchange={toggleSelectAllVisible}
                  />
                </th>
                <th class="py-2 pr-3">Nama</th>
                <th class="py-2 pr-3">Ukuran</th>
                <th class="py-2 pr-3">Diperbarui</th>
                <th class="py-2 text-right">Aksi</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[var(--line)]">
              {#each visibleEntries as entry (entry.id)}
                <tr>
                  <td class="py-2.5 pr-2">
                    <input
                      type="checkbox"
                      aria-label="Pilih share {entry.name}"
                      checked={selectedIds.includes(entry.id)}
                      onchange={() => toggleSelect(entry.id)}
                    />
                  </td>
                  <td class="py-2.5 pr-3">
                    {#if entry.kind === 'drive#folder'}
                      <button
                        type="button"
                        class="inline-flex items-center gap-2 font-semibold hover:underline"
                        aria-label="Buka folder share {entry.name}"
                        onclick={() => void openShareFolder(entry)}
                      >
                        <Folder size={16} class="text-amber-600 dark:text-amber-400" />
                        <span data-testid="pikpak-share-entry-name">{entry.name}</span>
                      </button>
                    {:else}
                      <span class="inline-flex items-center gap-2">
                        <FileText size={16} class="muted" />
                        <span data-testid="pikpak-share-entry-name">{entry.name}</span>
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
                    <button
                      type="button"
                      class="button text-xs"
                      aria-label="Import {entry.name}"
                      disabled={!hasWriteAccess}
                      title={importDisabledReason || `Import ${entry.name} ke Akun PikPak aktif`}
                      onclick={() => openImportDialog([entry])}
                    >
                      <Import size={14} /> Import
                    </button>
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {/if}
    </div>
  {/if}
</section>

{#if activeAccount}
  <PikpakFolderPickerModal
    open={importDialogOpen}
    accountId={activeAccount.id}
    title="Import ke Akun PikPak"
    subtitle={importTargets.length === 1
      ? `Item: ${importTargets[0].name}${importTargetsTotalSize > 0 ? ` (${formatPikpakBytes(importTargetsTotalSize)})` : ''} → akun ${activeAccount.label}`
      : `${importTargets.length} item dipilih${importTargetsTotalSize > 0 ? ` (${formatPikpakBytes(importTargetsTotalSize)})` : ''} → akun ${activeAccount.label}`}
    confirmLabel="Import ke sini"
    submitting={importSubmitting}
    externalError={importError}
    initialBreadcrumbs={defaultTargetBreadcrumbs}
    canCreateFolder={hasWriteAccess}
    onclose={closeImportDialog}
    onconfirm={confirmImport}
    onfoldercreated={onimported}
  />
{/if}
