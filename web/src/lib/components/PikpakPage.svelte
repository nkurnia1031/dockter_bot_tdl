<script lang="ts">
  import { onMount } from 'svelte';
  import {
    Check,
    Cloud,
    FileText,
    Folder,
    KeyRound,
    Pencil,
    RefreshCw,
    Save,
    Trash2,
  } from '@lucide/svelte';
  import { api, patch, post, put, remove } from '$lib/api';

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

  type DriveEntry = {
    id: string;
    kind: 'drive#folder' | 'drive#file';
    name: string;
    parent_id?: string;
    size: number;
    mime_type?: string;
    file_extension?: string;
    modified_time?: string;
    phase?: string;
  };

  type Crumb = { id: string; name: string };
  type SortMode = 'name_asc' | 'name_desc' | 'size_desc' | 'size_asc';

  const COOKIE_GUIDANCE =
    'File cookie Netscape tidak didukung oleh PikPak karena web PikPak menyimpan sesi di localStorage, bukan HTTP Cookie. Buat Token pribadi PikPak di pengaturan akun web mypikpak.com lalu tempel di sini.';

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
  let breadcrumbs = $state<Crumb[]>([{ id: '', name: 'Root' }]);
  let entries = $state<DriveEntry[]>([]);
  let loadingFiles = $state(false);
  let filesError = $state('');
  let filterText = $state('');
  let sortMode = $state<SortMode>('name_asc');
  let explorerSeq = 0;

  let activeAccount = $derived(accounts.find((a) => a.id === activeAccountId) ?? null);
  let currentFolder = $derived(breadcrumbs[breadcrumbs.length - 1] ?? { id: '', name: 'Root' });

  let visibleEntries = $derived.by(() => {
    const query = filterText.trim().toLowerCase();
    const filtered = query
      ? entries.filter((item) => item.name.toLowerCase().includes(query))
      : entries;
    return [...filtered].sort((a, b) => {
      const aFolder = a.kind === 'drive#folder' ? 0 : 1;
      const bFolder = b.kind === 'drive#folder' ? 0 : 1;
      if (aFolder !== bFolder) return aFolder - bFolder;
      if (sortMode === 'name_desc') return b.name.localeCompare(a.name);
      if (sortMode === 'size_desc') return (b.size || 0) - (a.size || 0) || a.name.localeCompare(b.name);
      if (sortMode === 'size_asc') return (a.size || 0) - (b.size || 0) || a.name.localeCompare(b.name);
      return a.name.localeCompare(b.name);
    });
  });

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

  function formatBytes(raw?: string | number | null): string {
    const value = Number(raw ?? 0);
    if (!Number.isFinite(value) || value <= 0) return '0 B';
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let size = value;
    let unit = 0;
    while (size >= 1024 && unit < units.length - 1) {
      size /= 1024;
      unit += 1;
    }
    return `${size >= 10 || unit === 0 ? size.toFixed(0) : size.toFixed(1)} ${units[unit]}`;
  }

  async function loadFolder(accountId: string | null, folderId: string) {
    const seq = ++explorerSeq;
    filesError = '';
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
      if (accountChanged) {
        breadcrumbs = [{ id: '', name: 'Root' }];
        filterText = '';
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
    filterText = '';
    await loadFolder(activeAccountId, folder.id);
  }

  async function jumpBreadcrumb(index: number) {
    if (!activeAccountId) return;
    breadcrumbs = breadcrumbs.slice(0, index + 1);
    filterText = '';
    await loadFolder(activeAccountId, breadcrumbs[breadcrumbs.length - 1]?.id ?? '');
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
      filterText = '';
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
  const expiry = (value?: number | null) => (value ? new Date(value * 1000).toLocaleString() : '-');

  onMount(() => {
    void load(true);
  });
</script>

<div class="space-y-6">
  <header class="flex flex-wrap items-start gap-3">
    <div
      class="grid size-12 place-items-center rounded-2xl bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-200"
    >
      <Cloud size={23} />
    </div>
    <div>
      <h1 class="text-2xl font-black tracking-tight">PikPak</h1>
      <p class="muted mt-1">
        Tempel Token pribadi PikPak. Token disimpan terenkripsi di Gateway dan tidak pernah
        ditampilkan lagi.
      </p>
    </div>
  </header>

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
        Disarankan token read-only (<code>files:read</code>). Akun yang sama (ID pengguna PikPak)
        diperbarui, bukan diduplikasi.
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
          Unggah file cookie (.txt)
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
            Tambahkan dan pilih Akun PikPak untuk menelusuri folder.
          {/if}
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <input
          class="field w-48 text-xs"
          aria-label="Filter nama"
          placeholder="Filter nama di folder ini..."
          bind:value={filterText}
          disabled={!activeAccountId}
        />
        <select
          class="field w-44 text-xs"
          aria-label="Urutkan"
          bind:value={sortMode}
          disabled={!activeAccountId}
        >
          <option value="name_asc">Nama A–Z</option>
          <option value="name_desc">Nama Z–A</option>
          <option value="size_desc">Ukuran terbesar</option>
          <option value="size_asc">Ukuran terkecil</option>
        </select>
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
    {:else if !visibleEntries.length}
      <p class="muted text-sm">
        {filterText.trim() ? 'Tidak ada item yang cocok dengan filter.' : 'Folder ini kosong.'}
      </p>
    {:else}
      <div class="overflow-x-auto">
        <table class="w-full text-left text-sm">
          <thead class="muted border-b border-[var(--line)] text-xs">
            <tr>
              <th class="py-2 pr-3">Nama</th>
              <th class="py-2 pr-3">Ukuran</th>
              <th class="py-2">Diperbarui</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[var(--line)]">
            {#each visibleEntries as entry (entry.id)}
              <tr>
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
                  {entry.kind === 'drive#folder' ? 'Folder' : formatBytes(entry.size)}
                </td>
                <td class="muted py-2.5 text-xs">
                  {entry.modified_time ? new Date(entry.modified_time).toLocaleString() : '-'}
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {/if}
  </section>
</div>
