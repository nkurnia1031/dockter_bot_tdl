<script lang="ts">
  import { onMount } from 'svelte';
  import { Cloud, Save } from '@lucide/svelte';
  import { api, post } from '$lib/api';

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

  let accounts = $state<Account[]>([]);
  let token = $state('');
  let label = $state('');
  let loading = $state(false);
  let submitting = $state(false);
  let error = $state('');
  let notice = $state('');

  async function load() {
    loading = true;
    try {
      accounts = (await api<{ items: Account[] }>('/pikpak/accounts')).items;
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Daftar akun PikPak tidak dapat dimuat.';
    } finally {
      loading = false;
    }
  }

  async function submit() {
    if (submitting) return;
    error = '';
    notice = '';
    submitting = true;
    try {
      const { item } = await post<{ item: Account }>('/pikpak/accounts', { token, label });
      token = '';
      label = '';
      const link = item.link_check;
      notice = `Akun ${item.label} tersimpan. ` + (link?.ok === true
        ? 'Akses drive OK dan Link unduh berhasil dibuat.'
        : link?.ok === false ? 'Akses drive OK, tetapi pembuatan link unduh gagal.'
        : 'Akses drive OK; belum ada file untuk menguji link unduh.');
      await load();
    } catch (cause) {
      token = '';
      error = cause instanceof Error ? cause.message : 'Akun PikPak tidak dapat disimpan.';
    } finally {
      submitting = false;
    }
  }

  const statusLabel = (status: string) => status === 'valid' ? 'Valid' : 'Perlu token baru';
  const expiry = (value?: number | null) => value ? new Date(value * 1000).toLocaleString() : '-';

  onMount(load);
</script>

<div class="space-y-6">
  <header class="flex flex-wrap items-start gap-3">
    <div class="grid size-12 place-items-center rounded-2xl bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-200"><Cloud size={23}/></div>
    <div><h1 class="text-2xl font-black tracking-tight">PikPak</h1><p class="muted mt-1">Tempel Token pribadi PikPak. Token disimpan terenkripsi di Gateway dan tidak pernah ditampilkan lagi.</p></div>
  </header>

  <section class="grid gap-5 xl:grid-cols-[minmax(20rem,.85fr)_minmax(28rem,1.15fr)]">
    <form class="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-4 sm:p-5" onsubmit={(event) => { event.preventDefault(); void submit(); }}>
      <h2 class="text-lg font-extrabold">Tambah akun</h2>
      <label class="block text-sm font-bold" for="pikpak-token">Token pribadi PikPak</label>
      <textarea id="pikpak-token" class="field" rows="4" bind:value={token} autocomplete="off" spellcheck="false" disabled={submitting} placeholder="eyJ..."></textarea>
      <label class="block text-sm font-bold" for="pikpak-label">Label</label>
      <input id="pikpak-label" class="field" bind:value={label} maxlength="80" disabled={submitting}/>
      <p class="muted text-xs">Disarankan token read-only (<code>files:read</code>). Akun yang sama (ID pengguna PikPak) diperbarui, bukan diduplikasi.</p>
      {#if error}<p role="alert" class="rounded-xl bg-rose-50 p-3 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200">{error}</p>{/if}
      {#if notice}<p role="status" class="rounded-xl bg-emerald-50 p-3 text-sm text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">{notice}</p>{/if}
      <button class="button primary w-full" type="submit" disabled={submitting || !token.trim() || !label.trim()}><Save size={16}/> {submitting ? 'Memvalidasi…' : 'Simpan & validasi'}</button>
    </form>

    <div class="space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-4 sm:p-5">
      <h2 class="text-lg font-extrabold">Akun tersimpan</h2>
      {#if loading}<p class="muted text-sm">Memuat…</p>
      {:else if !accounts.length}<p class="muted text-sm">Belum ada akun PikPak.</p>
      {:else}
        <ul class="space-y-2">
          {#each accounts as account (account.id)}
            <li class="rounded-xl border border-[var(--line)] p-3 text-sm">
              <div class="flex flex-wrap items-center gap-2"><b>{account.label}</b>
                <span class="rounded px-1.5 py-0.5 text-xs font-bold {account.status === 'valid' ? 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200' : 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-200'}">{statusLabel(account.status)}</span></div>
              <div class="muted mt-1 text-xs"><span>{account.id}</span> · berlaku s/d {expiry(account.expires_at)}{#if account.scope?.length} · {account.scope.join(' ')}{/if}</div>
            </li>
          {/each}
        </ul>
      {/if}
    </div>
  </section>
</div>
