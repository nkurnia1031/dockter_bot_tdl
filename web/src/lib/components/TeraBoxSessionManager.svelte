<script lang="ts">
  import { onMount } from 'svelte';
  import { KeyRound, Save, Trash2 } from '@lucide/svelte';
  import { api, put, remove } from '$lib/api';

  type SessionStatus = {
    configured: boolean;
    needs_replacement: boolean;
  };

  let session = $state<SessionStatus>({ configured: false, needs_replacement: false });
  let cookieInput = $state('');
  let loading = $state(true);
  let saving = $state(false);
  let removing = $state(false);
  let error = $state('');
  let notice = $state('');

  onMount(() => {
    const markSessionInvalid = () => {
      session = { configured: true, needs_replacement: true };
    };
    window.addEventListener('tme3:terabox-session-invalid', markSessionInvalid);
    void loadStatus();
    return () => window.removeEventListener('tme3:terabox-session-invalid', markSessionInvalid);
  });

  async function loadStatus() {
    loading = true;
    error = '';
    try {
      session = await api<SessionStatus>('/pikpak/terabox/session');
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Status sesi TeraBox tidak dapat dimuat.';
    } finally {
      loading = false;
    }
  }

  async function saveSession(event: SubmitEvent) {
    event.preventDefault();
    if (!cookieInput.trim() || saving) return;
    saving = true;
    error = '';
    notice = '';
    try {
      session = await put<SessionStatus>('/pikpak/terabox/session', {
        cookie: cookieInput.trim(),
      });
      cookieInput = '';
      notice = 'Sesi TeraBox tersimpan. Cookie tidak ditampilkan kembali.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Cookie TeraBox tidak dapat disimpan.';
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
      session = await remove<SessionStatus>('/pikpak/terabox/session');
      cookieInput = '';
      notice = 'Sesi TeraBox dihapus.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Sesi TeraBox tidak dapat dihapus.';
    } finally {
      removing = false;
    }
  }
</script>

<section
  aria-labelledby="terabox-session-heading"
  class="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 p-3"
>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <h3 id="terabox-session-heading" class="flex items-center gap-1.5 text-sm font-bold">
        <KeyRound size={14} /> Sesi TeraBox
      </h3>
      <p class="muted mt-0.5 text-xs">
        Cookie akun disimpan terenkripsi di Gateway. Tempel nilai cookie <code>ndus</code> saja.
      </p>
    </div>
    {#if loading}
      <span class="muted text-xs">Memeriksa…</span>
    {:else if session.needs_replacement}
      <span role="status" class="rounded-full bg-amber-100 px-2 py-1 text-xs font-semibold text-amber-900 dark:bg-amber-950 dark:text-amber-200">
        Perlu diganti
      </span>
    {:else if session.configured}
      <span role="status" class="rounded-full bg-emerald-100 px-2 py-1 text-xs font-semibold text-emerald-900 dark:bg-emerald-950 dark:text-emerald-200">
        Tersimpan
      </span>
    {:else}
      <span role="status" class="muted rounded-full bg-[var(--panel-strong)] px-2 py-1 text-xs">
        Belum diatur
      </span>
    {/if}
  </div>

  <form class="flex flex-col gap-2 sm:flex-row" onsubmit={saveSession}>
    <label class="sr-only" for="terabox-session-cookie">Cookie NDUS TeraBox</label>
    <input
      id="terabox-session-cookie"
      class="field min-w-0 flex-1 text-sm"
      type="password"
      autocomplete="new-password"
      placeholder={session.configured ? 'Tempel cookie ndus pengganti' : 'Tempel nilai cookie ndus'}
      bind:value={cookieInput}
      disabled={saving || loading}
    />
    <button
      type="submit"
      class="button primary shrink-0"
      disabled={saving || loading || !cookieInput.trim()}
    >
      <Save size={14} /> {saving ? 'Menyimpan…' : session.configured ? 'Ganti sesi' : 'Simpan sesi'}
    </button>
    {#if session.configured}
      <button
        type="button"
        class="button shrink-0"
        disabled={removing || loading}
        onclick={() => void removeSession()}
      >
        <Trash2 size={14} /> {removing ? 'Menghapus…' : 'Hapus'}
      </button>
    {/if}
  </form>

  {#if error}
    <p role="alert" class="rounded-lg bg-rose-50 p-2 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200">
      {error}
    </p>
  {/if}
  {#if notice}
    <p role="status" class="text-xs text-emerald-800 dark:text-emerald-200">{notice}</p>
  {/if}
</section>
