<script lang="ts">
  import { onMount } from 'svelte';
  import { KeyRound, Pencil, Save, Trash2, X } from '@lucide/svelte';
  import { api, put, remove } from '$lib/api';

  export type VirtuaVixenSessionStatus = {
    configured: boolean;
    needs_replacement: boolean;
  };

  type Props = {
    compact?: boolean;
    onchange?: (status: VirtuaVixenSessionStatus) => void;
  };

  let { compact = false, onchange }: Props = $props();

  let session = $state<VirtuaVixenSessionStatus>({
    configured: false,
    needs_replacement: false,
  });
  let cookieInput = $state('');
  let loading = $state(true);
  let saving = $state(false);
  let removing = $state(false);
  let editing = $state(false);
  let error = $state('');
  let notice = $state('');

  const showForm = $derived(!session.configured || session.needs_replacement || editing);

  function normalizeStatus(raw: Partial<VirtuaVixenSessionStatus> | null | undefined): VirtuaVixenSessionStatus {
    return {
      configured: Boolean(raw?.configured),
      needs_replacement: Boolean(raw?.needs_replacement),
    };
  }

  function applyStatus(next: VirtuaVixenSessionStatus) {
    session = next;
    onchange?.(next);
  }

  const uid = $props.id();
  const headingId = `${uid}-heading`;

  onMount(() => {
    const markSessionInvalid = () => {
      if (!session.configured) return;
      applyStatus({ configured: true, needs_replacement: true });
      editing = false;
    };
    window.addEventListener('tme3:virtuavixen-session-invalid', markSessionInvalid);
    void loadStatus();
    return () => window.removeEventListener('tme3:virtuavixen-session-invalid', markSessionInvalid);
  });

  async function loadStatus() {
    loading = true;
    error = '';
    try {
      const res = await api<Partial<VirtuaVixenSessionStatus>>('/aria2/links/virtuavixen/session', {
        quiet: true,
      });
      applyStatus(normalizeStatus(res));
    } catch {
      // Gracefully keep the form usable if status endpoint is temporarily unavailable.
      session = { configured: false, needs_replacement: false };
    } finally {
      loading = false;
    }
  }

  async function saveSession(event: SubmitEvent) {
    event.preventDefault();
    const trimmed = cookieInput.trim();
    if (!trimmed || saving) return;
    saving = true;
    error = '';
    notice = '';
    try {
      const res = await put<Partial<VirtuaVixenSessionStatus>>('/aria2/links/virtuavixen/session', {
        cookie: trimmed,
      });
      applyStatus(normalizeStatus(res));
      cookieInput = '';
      editing = false;
      notice = 'Cookie VirtuaVixen tersimpan. Cookie tidak ditampilkan kembali.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Cookie VirtuaVixen tidak dapat disimpan.';
    } finally {
      saving = false;
    }
  }

  async function removeSession() {
    if (!session.configured || removing) return;
    removing = true;
    error = '';
    notice = '';
    try {
      const res = await remove<Partial<VirtuaVixenSessionStatus>>('/aria2/links/virtuavixen/session');
      applyStatus(normalizeStatus(res));
      cookieInput = '';
      editing = false;
      notice = 'Cookie VirtuaVixen dihapus.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Cookie VirtuaVixen tidak dapat dihapus.';
    } finally {
      removing = false;
    }
  }
</script>

<section
  aria-labelledby={headingId}
  class={`rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 ${compact ? 'space-y-1.5 p-2.5' : 'space-y-2 p-3'}`}
>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div class="min-w-0">
      <div class="flex flex-wrap items-center gap-1.5">
        <h3
          id={headingId}
          class={`flex items-center gap-1.5 font-bold ${compact ? 'text-xs' : 'text-sm'}`}
        >
          <KeyRound size={compact ? 13 : 14} /> Sesi VirtuaVixen
        </h3>
        {#if loading}
          <span class="muted text-[11px]">Memeriksa…</span>
        {:else if session.configured && session.needs_replacement}
          <span
            role="status"
            class="rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-semibold text-amber-900 dark:bg-amber-950 dark:text-amber-200"
          >
            Perlu diperbarui
          </span>
        {:else if session.configured}
          <span
            role="status"
            class="rounded-full bg-emerald-100 px-2 py-0.5 text-[11px] font-semibold text-emerald-900 dark:bg-emerald-950 dark:text-emerald-200"
          >
            Tersimpan
          </span>
        {:else}
          <span
            role="status"
            class="muted rounded-full bg-[var(--panel-strong)] px-2 py-0.5 text-[11px]"
          >
            Belum diset
          </span>
        {/if}
      </div>
      {#if !loading && session.configured && !session.needs_replacement}
        <p class={`muted mt-0.5 ${compact ? 'text-[10px]' : 'text-xs'}`}>
          Otomatis dipakai saat preview, unduh, dan retry di semua worker.
        </p>
      {:else if !loading && session.configured && session.needs_replacement}
        <p class={`mt-0.5 text-amber-800 dark:text-amber-200 ${compact ? 'text-[10px]' : 'text-xs'}`}>
          Sesi perlu diperbarui. Tempel cookie baru untuk mengganti sesi di Gateway.
        </p>
      {:else if !loading}
        <p class={`muted mt-0.5 ${compact ? 'text-[10px]' : 'text-xs'}`}>
          Opsional: simpan cookie terenkripsi di Gateway agar otomatis dipakai semua worker.
        </p>
      {/if}
    </div>

    {#if !loading && session.configured && !session.needs_replacement && !editing}
      <div class="flex shrink-0 items-center gap-1.5">
        <button
          type="button"
          class={`button secondary shrink-0 ${compact ? '!min-h-0 !px-2 !py-1 text-[11px]' : ''}`}
          disabled={removing}
          onclick={() => {
            editing = true;
            error = '';
            notice = '';
          }}
        >
          <Pencil size={12} /> Ganti
        </button>
        <button
          type="button"
          class={`button shrink-0 ${compact ? '!min-h-0 !px-2 !py-1 text-[11px]' : ''}`}
          disabled={removing}
          onclick={() => void removeSession()}
        >
          <Trash2 size={12} /> {removing ? 'Menghapus…' : 'Hapus'}
        </button>
      </div>
    {/if}
  </div>

  {#if !loading && showForm}
    <form class="flex flex-col gap-1.5 sm:flex-row sm:items-center" onsubmit={saveSession}>
      <input
        class={`field min-w-0 flex-1 font-mono ${compact ? '!min-h-0 !py-1 text-xs' : 'text-sm'}`}
        type="password"
        autocomplete="off"
        aria-label="Cookie VirtuaVixen"
        placeholder={session.configured
          ? 'Tempel cookie VirtuaVixen baru…'
          : 'wordpress_logged_in_...=...; ...'}
        bind:value={cookieInput}
        disabled={saving}
      />
      <div class="flex shrink-0 items-center gap-1.5">
        <button
          type="submit"
          class={`button primary shrink-0 ${compact ? '!min-h-0 !px-2.5 !py-1 text-xs' : ''}`}
          disabled={saving || !cookieInput.trim()}
        >
          <Save size={compact ? 12 : 14} /> {saving ? 'Menyimpan…' : 'Simpan'}
        </button>
        {#if editing && session.configured && !session.needs_replacement}
          <button
            type="button"
            class={`button secondary shrink-0 ${compact ? '!min-h-0 !px-2 !py-1 text-xs' : ''}`}
            disabled={saving}
            onclick={() => {
              editing = false;
              cookieInput = '';
              error = '';
            }}
          >
            <X size={compact ? 12 : 14} /> Batal
          </button>
        {/if}
        {#if session.configured}
          <button
            type="button"
            class={`button shrink-0 ${compact ? '!min-h-0 !px-2 !py-1 text-xs' : ''}`}
            disabled={removing || saving}
            onclick={() => void removeSession()}
          >
            <Trash2 size={compact ? 12 : 14} /> {removing ? 'Menghapus…' : 'Hapus'}
          </button>
        {/if}
      </div>
    </form>
  {/if}

  {#if error}
    <p role="alert" class="rounded-lg bg-rose-50 p-2 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200">
      {error}
    </p>
  {/if}
  {#if notice}
    <p role="status" class="text-[11px] text-emerald-800 dark:text-emerald-200">{notice}</p>
  {/if}
</section>
