<script lang="ts">
  import { untrack } from 'svelte';
  import { Folder, FolderPlus, RefreshCw, X } from '@lucide/svelte';
  import { api, post } from '$lib/api';
  import { comparePikpakNames, type Crumb, type DriveEntry } from '$lib/pikpak-explorer-utils';

  let {
    open = false,
    accountId = '',
    title = 'Pilih Folder Tujuan PikPak',
    subtitle = '',
    confirmLabel = 'Pilih folder ini',
    submitting = false,
    externalError = '',
    excludedIds = [],
    initialBreadcrumbs = [{ id: '', name: 'Root' }],
    canCreateFolder = true,
    onclose,
    onconfirm,
    onfoldercreated,
  }: {
    open: boolean;
    accountId: string;
    title?: string;
    subtitle?: string;
    confirmLabel?: string;
    submitting?: boolean;
    externalError?: string;
    excludedIds?: string[];
    initialBreadcrumbs?: Crumb[];
    canCreateFolder?: boolean;
    onclose: () => void;
    onconfirm: (target: Crumb) => void | Promise<void>;
    onfoldercreated?: (parentId: string) => void;
  } = $props();

  let breadcrumbs = $state<Crumb[]>([{ id: '', name: 'Root' }]);
  let folders = $state<DriveEntry[]>([]);
  let loading = $state(false);
  let loadError = $state('');
  let creatingFolder = $state(false);
  let showCreateForm = $state(false);
  let newFolderName = $state('');
  let seq = 0;

  let currentFolder = $derived(breadcrumbs[breadcrumbs.length - 1] ?? { id: '', name: 'Root' });
  let excludedSet = $derived(new Set(excludedIds));
  let visibleFolders = $derived(
    folders
      .filter((item) => item.kind === 'drive#folder' && !excludedSet.has(item.id))
      .sort((a, b) => comparePikpakNames(a.name, b.name))
  );

  async function loadFolder(folderId: string) {
    if (!accountId) return;
    const mySeq = ++seq;
    loading = true;
    loadError = '';
    try {
      const data = await api<{ items: DriveEntry[] }>(
        `/pikpak/accounts/${encodeURIComponent(accountId)}/files?parent_id=${encodeURIComponent(folderId)}`
      );
      if (mySeq !== seq) return;
      folders = (data.items || []).filter((item) => item.kind === 'drive#folder');
    } catch (cause) {
      if (mySeq !== seq) return;
      folders = [];
      loadError = cause instanceof Error ? cause.message : 'Folder PikPak tidak dapat dimuat.';
    } finally {
      if (mySeq === seq) loading = false;
    }
  }

  $effect(() => {
    if (!open || !accountId) return;
    const initial =
      initialBreadcrumbs && initialBreadcrumbs.length > 0
        ? initialBreadcrumbs.map((c) => ({ ...c }))
        : [{ id: '', name: 'Root' }];
    untrack(() => {
      breadcrumbs = initial;
      showCreateForm = false;
      newFolderName = '';
      void loadFolder(initial[initial.length - 1]?.id ?? '');
    });
  });

  function openSubfolder(folder: DriveEntry) {
    if (submitting || creatingFolder) return;
    breadcrumbs = [...breadcrumbs, { id: folder.id, name: folder.name }];
    showCreateForm = false;
    void loadFolder(folder.id);
  }

  function jumpCrumb(index: number) {
    if (submitting || creatingFolder) return;
    breadcrumbs = breadcrumbs.slice(0, index + 1);
    showCreateForm = false;
    void loadFolder(breadcrumbs[breadcrumbs.length - 1]?.id ?? '');
  }

  async function handleCreateFolder() {
    const clean = newFolderName.trim();
    if (!clean || creatingFolder || !accountId) return;
    const parentId = currentFolder.id;
    creatingFolder = true;
    loadError = '';
    try {
      const res = await post<{ item: DriveEntry }>(
        `/pikpak/accounts/${encodeURIComponent(accountId)}/folders`,
        { parent_id: parentId, name: clean }
      );
      newFolderName = '';
      showCreateForm = false;
      onfoldercreated?.(parentId);
      if (res.item?.id) {
        breadcrumbs = [...breadcrumbs, { id: res.item.id, name: res.item.name || clean }];
        await loadFolder(res.item.id);
      } else {
        await loadFolder(parentId);
      }
    } catch (cause) {
      loadError = cause instanceof Error ? cause.message : 'Gagal membuat folder baru di PikPak.';
    } finally {
      creatingFolder = false;
    }
  }
</script>

{#if open}
  <div
    class="fixed inset-0 z-[110] flex items-center justify-center overflow-y-auto bg-black/55 p-3 sm:p-5"
    role="dialog"
    aria-modal="true"
    aria-labelledby="pikpak-folder-picker-title"
  >
    <section
      class="max-h-[90vh] w-full max-w-lg space-y-4 overflow-y-auto rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-4 shadow-2xl sm:p-5"
    >
      <header class="flex items-start justify-between gap-3">
        <div>
          <h2 id="pikpak-folder-picker-title" class="text-lg font-extrabold">{title}</h2>
          {#if subtitle}
            <p class="muted mt-1 text-xs">{subtitle}</p>
          {/if}
        </div>
        <button
          type="button"
          class="button secondary !p-2"
          aria-label="Tutup pemilih folder PikPak"
          disabled={submitting}
          onclick={onclose}
        >
          <X size={16} />
        </button>
      </header>

      <div class="flex flex-wrap items-center justify-between gap-2">
        <nav aria-label="Breadcrumb pemilih folder PikPak" class="flex flex-wrap items-center gap-1 text-xs">
          {#each breadcrumbs as crumb, index (crumb.id || 'root')}
            {#if index > 0}<span class="muted">/</span>{/if}
            <button
              type="button"
              class="rounded px-2 py-1 font-semibold hover:bg-[var(--panel-strong)] {index ===
              breadcrumbs.length - 1
                ? 'text-[var(--ink)]'
                : 'muted'}"
              onclick={() => jumpCrumb(index)}
            >
              {crumb.name}
            </button>
          {/each}
        </nav>
        <div class="flex items-center gap-1.5">
          {#if canCreateFolder}
            <button
              type="button"
              class="button text-xs"
              disabled={submitting || creatingFolder}
              onclick={() => {
                showCreateForm = !showCreateForm;
                newFolderName = '';
              }}
            >
              <FolderPlus size={14} /> Folder baru
            </button>
          {/if}
          <button
            type="button"
            class="button text-xs"
            aria-label="Muat ulang daftar folder tujuan"
            disabled={loading || submitting}
            onclick={() => void loadFolder(currentFolder.id)}
          >
            <RefreshCw size={14} />
          </button>
        </div>
      </div>

      {#if showCreateForm}
        <form
          class="flex flex-wrap items-center gap-2 rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-2.5"
          onsubmit={(event) => {
            event.preventDefault();
            void handleCreateFolder();
          }}
        >
          <input
            class="field flex-1 text-xs"
            aria-label="Nama folder baru di pemilih folder"
            placeholder="Nama folder baru..."
            bind:value={newFolderName}
            maxlength="255"
            disabled={creatingFolder}
          />
          <button
            type="submit"
            class="button primary text-xs"
            disabled={creatingFolder || !newFolderName.trim()}
          >
            {creatingFolder ? 'Membuat…' : 'Buat'}
          </button>
          <button
            type="button"
            class="button text-xs"
            disabled={creatingFolder}
            onclick={() => {
              showCreateForm = false;
              newFolderName = '';
            }}
          >
            Batal
          </button>
        </form>
      {/if}

      <div class="max-h-64 overflow-y-auto rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-2">
        {#if loading}
          <p class="muted p-2 text-xs">Memuat daftar folder…</p>
        {:else if !visibleFolders.length}
          <p class="muted p-2 text-xs">Tidak ada subfolder di dalam {currentFolder.name}.</p>
        {:else}
          <ul class="divide-y divide-[var(--line)]">
            {#each visibleFolders as folder (folder.id)}
              <li>
                <button
                  type="button"
                  class="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-sm font-semibold hover:bg-[var(--panel)]"
                  onclick={() => openSubfolder(folder)}
                >
                  <Folder size={15} class="shrink-0 text-amber-600 dark:text-amber-400" />
                  <span class="truncate">{folder.name}</span>
                </button>
              </li>
            {/each}
          </ul>
        {/if}
      </div>

      <p class="muted text-xs">
        Tujuan dipilih: <b class="text-[var(--ink)]">{breadcrumbs.map((c) => c.name).join(' / ')}</b>
      </p>

      {#if loadError || externalError}
        <p
          role="alert"
          class="rounded-xl bg-rose-50 p-3 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200"
        >
          {externalError || loadError}
        </p>
      {/if}

      <footer class="flex justify-end gap-2">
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
          class="button primary"
          disabled={submitting || creatingFolder || !accountId}
          onclick={() => void onconfirm(currentFolder)}
        >
          {submitting ? 'Memproses…' : confirmLabel}
        </button>
      </footer>
    </section>
  </div>
{/if}
