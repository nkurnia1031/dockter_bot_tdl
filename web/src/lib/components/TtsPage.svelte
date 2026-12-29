<script lang="ts">
  import { onMount } from 'svelte';
  import { RefreshCw, Volume2 } from '@lucide/svelte';
  import JobTable from '$lib/components/JobTable.svelte';
  import { api, post, put } from '$lib/api';
  import { normalizeTdlChatRef } from '$lib/chatRef';

  let {
    embedded = false,
    onJobSubmitted,
  }: {
    embedded?: boolean;
    onJobSubmitted?: (info?: { message?: string }) => void;
  } = $props();

  type TtsProfile = { profile: string; status: string; reason_code: string };
  type TtsWorker = {
    name: string;
    enabled: boolean;
    ready: boolean;
    queued_jobs: number;
    reason_code: string;
    profiles?: TtsProfile[];
    verified_profiles?: string[];
    profile_session_ready?: boolean;
  };

  let title = $state('');
  let text = $state('');
  let workers = $state<TtsWorker[]>([]);
  let workerSelectionRequired = $state(false);
  let workersRefreshing = $state(false);
  let worker = $state('');
  let workersLoading = $state(true);
  let chatConfigured = $state(false);
  let chatDraft = $state('');
  let chatSaving = $state(false);
  let chatMessage = $state('');
  let chatError = $state('');
  let submitting = $state(false);
  let error = $state('');
  let notice = $state('');
  const maxChars = 100_000;
  const activeWorkers = $derived(workers.filter((item) => item.enabled));
  const workerReason = (code: string) => ({
    ready: 'Siap menerima job',
    runtime_not_scanned: 'Belum ada hasil scan',
    tts_destination_changed: 'Tujuan berubah; command aktual akan mengujinya',
    tts_chat_unavailable: 'Chat tujuan belum dikonfigurasi',
    tts_helper_unavailable: 'Helper TTS tidak siap',
    tts_runtime_unavailable: 'Runtime TTS tidak siap',
    tdl_access_not_verified: 'Belum ada hasil command terbaru; job tetap dapat dicoba',
    tdl_session_unauthorized: 'Sesi TDL perlu diperiksa',
    profile_session_changed: 'Snapshot lama; command aktual menentukan hasil',
    profile_session_unavailable: 'Sesi profil tidak siap',
    worker_disabled: 'Dinonaktifkan untuk job baru',
    worker_unavailable: 'Worker tidak dapat dihubungi',
    worker_update_required: 'Perlu update worker',
    helpers_not_ready: 'Helper gTTS atau Tor belum siap',
    tdl_access_unverified: 'Belum ada hasil command terbaru; job tetap dapat dicoba',
    tts_capability_missing: 'Capability TTS belum dilaporkan',
    capability_unavailable: 'Capability worker belum dapat diperiksa',
  } as Record<string, string>)[code] || code;

  function formatWorkerScan(option: TtsWorker): string {
    return option.profiles?.length
      ? option.profiles.map((profile) => `${profile.profile}: ${profile.status === 'ready' ? 'siap' : workerReason(profile.reason_code)}`).join(' · ')
      : 'belum dipindai';
  }

  async function loadWorkers() {
    workersLoading = true;
    try {
      const result = await api<{
        items: TtsWorker[];
        worker_selection_required?: boolean;
      }>('/tts/workers');
      workers = result.items || [];
      workerSelectionRequired = result.worker_selection_required === true;
      if (worker && !workers.some((item) => item.name === worker && item.enabled)) worker = '';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Daftar worker TTS gagal dimuat.';
    } finally {
      workersLoading = false;
      workersRefreshing = false;
    }
  }

  async function refreshWorkers() {
    if (workersRefreshing) return;
    workersRefreshing = true;
    await Promise.all([loadWorkers(), loadChatStatus()]);
  }

  async function loadChatStatus() {
    try {
      const result = await api<{ telegram_tts_chat_configured: boolean }>('/runtime/secrets');
      chatConfigured = result.telegram_tts_chat_configured;
    } catch (cause) {
      chatError = cause instanceof Error ? cause.message : 'Status chat tujuan gagal dimuat.';
    }
  }

  async function saveChatId(clear = false) {
    chatMessage = '';
    chatError = '';
    const chatId = normalizeTdlChatRef(chatDraft);
    if (!clear && !chatId) {
      chatError = 'Masukkan ID numeric, @username, username, link publik t.me, atau nomor telepon internasional.';
      return;
    }
    chatSaving = true;
    try {
      const result = await put<{ telegram_tts_chat_configured: boolean }>(
        '/runtime/secrets',
        { telegram_tts_chat_id: clear ? '' : (chatId || '') }
      );
      chatConfigured = result.telegram_tts_chat_configured;
      chatDraft = '';
      chatMessage = clear
        ? 'ID chat dihapus. Job TTS berikutnya tidak akan dikirim sampai tujuan baru diatur.'
        : 'ID chat tersimpan. Status scan dapat diperbarui dari halaman Profil.';
      void loadWorkers();
    } catch (cause) {
      chatError = cause instanceof Error ? cause.message : 'ID chat gagal disimpan.';
    } finally {
      chatSaving = false;
    }
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    error = '';
    notice = '';
    if (!title.trim() || !text.trim()) {
      error = 'Judul dan teks wajib diisi.';
      return;
    }
    if (workerSelectionRequired && !worker) {
      error = 'Pilih worker untuk job TTS di Gateway Lite.';
      return;
    }
    submitting = true;
    try {
      const payload: { title: string; text: string; worker?: string } = {
        title: title.trim(),
        text: text.trim(),
      };
      if (worker) payload.worker = worker;
      await post('/tts/jobs', payload);
      notice = 'Job TTS masuk antrean.';
      text = '';
      onJobSubmitted?.({ message: 'Job TTS masuk antrean.' });
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Job TTS gagal dibuat.';
    } finally {
      submitting = false;
    }
  }

  onMount(() => {
    void Promise.all([loadWorkers(), loadChatStatus()]);
    const onJobFinished = () => { void loadWorkers(); };
    window.addEventListener('tme3:job-finished', onJobFinished);
    return () => {
      window.removeEventListener('tme3:job-finished', onJobFinished);
    };
  });
</script>

<svelte:head>
  {#if !embedded}
    <title>TTS Novel · tme3</title>
  {/if}
</svelte:head>

{#if !embedded}
  <header class="flex flex-wrap items-end justify-between gap-4">
    <div>
      <p class="eyebrow">TEXT TO SPEECH</p>
      <h1 class="mt-2 text-3xl font-black tracking-tight sm:text-4xl">TTS Novel</h1>
      <p class="muted mt-2 max-w-2xl">Ubah teks menjadi audio. {workerSelectionRequired ? 'Pilih worker TTS aktif untuk job ini.' : 'Pilih worker TTS tertentu atau biarkan sistem memilih antrean terpendek.'}</p>
    </div>
    <div class="grid size-12 place-items-center rounded-2xl bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-200"><Volume2 size={23}/></div>
  </header>
{/if}

<div class={`${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden lg:grid-rows-[minmax(0,1fr)]' : 'mt-5'} grid gap-3 md:grid-cols-[1.25fr_.75fr]`}>
  <section class="card flex min-h-0 flex-col gap-2 overflow-y-auto p-3" aria-labelledby="tts-create-title">
    <div class="flex flex-wrap items-baseline justify-between gap-2">
      <h2 id="tts-create-title" class="text-sm font-extrabold">Buat audio</h2>
      <span class="muted text-[11px]">Maks. 100.000 karakter · monitor hanya judul, progres &amp; status</span>
    </div>

    <form class="flex min-h-0 flex-1 flex-col gap-2" onsubmit={submit}>
      <div class={`grid gap-2 ${activeWorkers.length > 0 && !workersLoading ? 'sm:grid-cols-2' : ''}`}>
        {#if activeWorkers.length > 0 && !workersLoading}
          <label class="grid gap-1 text-xs font-semibold">Worker untuk job ini
            <select class="field !px-2.5 !py-1.5 text-sm" bind:value={worker}>
              <option value="">{workerSelectionRequired ? 'Pilih worker untuk job ini' : 'Otomatis — antrean terpendek'}</option>
              {#each activeWorkers as option}<option value={option.name}>{option.name} · {option.queued_jobs} job dalam antrean</option>{/each}
            </select>
          </label>
        {/if}
        <label class="grid gap-1 text-xs font-semibold">
          Judul audio
          <input class="field !px-2.5 !py-1.5 text-sm" bind:value={title} maxlength="200" autocomplete="off" placeholder="Contoh: Bab 1 — Awal Perjalanan" required />
        </label>
      </div>

      <div class="flex min-h-0 flex-1 flex-col gap-1">
        <div class="flex items-baseline justify-between gap-2">
          <label for="tts-text" class="text-xs font-semibold">Teks</label>
          <span class="muted text-[11px]">{text.length.toLocaleString('id-ID')} / {maxChars.toLocaleString('id-ID')} karakter</span>
        </div>
        <textarea
          id="tts-text"
          class="field min-h-[140px] flex-1 resize-none !px-2.5 !py-2 text-sm leading-5"
          bind:value={text}
          maxlength={maxChars}
          placeholder="Tempel teks novel di sini..."
          required
        ></textarea>
      </div>

      {#if error}<p role="alert" class="rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1.5 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950 dark:text-rose-200">{error}</p>{/if}
      {#if notice}<p role="status" class="rounded-lg border border-emerald-200 bg-emerald-50 px-2.5 py-1.5 text-xs text-emerald-700 dark:border-emerald-900 dark:bg-emerald-950 dark:text-emerald-200">{notice}</p>{/if}

      <div class="mt-auto flex flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2">
        <p class="muted text-[11px]">Pause berlaku setelah batch aktif selesai. Resume melanjutkan dari checkpoint.</p>
        <button class="button primary !min-h-0 !px-3 !py-1.5 text-xs" type="submit" disabled={submitting || workersLoading || activeWorkers.length === 0 || (workerSelectionRequired && !worker) || !title.trim() || !text.trim() || text.length > maxChars}>
          <Volume2 size={14}/>{submitting ? 'Mengirim...' : 'Buat job TTS'}
        </button>
      </div>
    </form>
  </section>

  <section class="card flex min-h-0 flex-col gap-2.5 overflow-y-auto p-3" aria-label="Pengaturan & Worker TTS">
    {#if embedded}
      <details class="shrink-0 rounded-lg border border-[var(--line)] bg-[var(--surface-soft)]/50 px-2.5 py-2" open={!chatConfigured}>
        <summary class="flex cursor-pointer list-none flex-wrap items-center justify-between gap-1.5 text-xs font-extrabold select-none">
          <span>Chat tujuan MP3</span>
          <span class={`badge ${chatConfigured ? 'succeeded' : ''}`}>{chatConfigured ? 'ID tersimpan' : 'Belum diatur'}</span>
        </summary>
        <div class="mt-2 border-t border-[var(--line)] pt-2">
          <div class="flex flex-wrap items-end gap-1.5">
            <label class="min-w-0 flex-1 text-xs font-semibold">ID chat Telegram
              <input class="field !min-h-0 mt-1 !px-2 !py-1 text-xs" bind:value={chatDraft} autocomplete="off" placeholder="-100123456789 · @iyear · https://t.me/iyear" />
            </label>
            <div class="flex shrink-0 gap-1.5">
              <button type="button" class="button !min-h-0 !px-2 !py-1 text-xs" onclick={() => saveChatId()} disabled={chatSaving || !chatDraft.trim()}>{chatSaving ? 'Menyimpan...' : 'Simpan ID chat'}</button>
              {#if chatConfigured}<button type="button" class="button secondary !min-h-0 !px-2 !py-1 text-xs" onclick={() => saveChatId(true)} disabled={chatSaving}>Hapus</button>{/if}
            </div>
          </div>
          {#if chatError}<p role="alert" class="mt-1.5 text-xs text-rose-600">{chatError}</p>{/if}
          {#if chatMessage}<p role="status" class="mt-1.5 text-xs text-emerald-700 dark:text-emerald-300">{chatMessage}</p>{/if}
        </div>
      </details>
    {:else}
      <div class="shrink-0 border-b border-[var(--line)] pb-2.5">
        <div class="flex flex-wrap items-center justify-between gap-1.5">
          <h2 class="text-sm font-extrabold">Chat tujuan MP3</h2>
          <span class={`badge ${chatConfigured ? 'succeeded' : ''}`}>{chatConfigured ? 'ID tersimpan' : 'Belum diatur'}</span>
        </div>
        <p class="muted mt-0.5 text-[11px]">Khusus pengiriman TTS. Nilai tersimpan tidak ditampilkan kembali.</p>
        <div class="mt-2 flex flex-wrap items-end gap-1.5">
          <label class="min-w-0 flex-1 text-xs font-semibold">ID chat Telegram
            <input class="field mt-1 !px-2.5 !py-1.5 text-xs" bind:value={chatDraft} autocomplete="off" placeholder="-100123456789 · @iyear · https://t.me/iyear" />
          </label>
          <div class="flex shrink-0 gap-1.5">
            <button type="button" class="button !min-h-0 !px-2.5 !py-1.5 text-xs" onclick={() => saveChatId()} disabled={chatSaving || !chatDraft.trim()}>{chatSaving ? 'Menyimpan...' : 'Simpan ID chat'}</button>
            {#if chatConfigured}<button type="button" class="button secondary !min-h-0 !px-2.5 !py-1.5 text-xs" onclick={() => saveChatId(true)} disabled={chatSaving}>Hapus</button>{/if}
          </div>
        </div>
        {#if chatError}<p role="alert" class="mt-1.5 text-xs text-rose-600">{chatError}</p>{/if}
        {#if chatMessage}<p role="status" class="mt-1.5 text-xs text-emerald-700 dark:text-emerald-300">{chatMessage}</p>{/if}
        <p class="muted mt-1 text-[11px]">ID numeric, username, link publik t.me, atau nomor telepon internasional.</p>
      </div>
    {/if}

    <div class="flex min-h-0 flex-1 flex-col">
      <div class="flex shrink-0 items-center justify-between gap-2">
        <h2 class="text-sm font-extrabold">Worker TTS</h2>
        <button class="button secondary !min-h-0 !px-2.5 !py-1 text-xs" onclick={refreshWorkers} disabled={workersLoading || workersRefreshing}>
          <RefreshCw size={13} class={workersRefreshing ? 'animate-spin' : ''}/>{workersRefreshing ? 'Memuat...' : 'Muat ulang status'}
        </button>
      </div>
      <p class="muted mt-0.5 shrink-0 text-[11px]">Hasil scan hanya informasi; hasil command TDL &amp; TTS memperbarui status.</p>
      {#if workersLoading}
        <p class="muted mt-2 text-xs">Memeriksa worker...</p>
      {:else}
        {#if workers.length === 0}<p class="muted mt-2 text-xs">Belum ada worker terdaftar.</p>{/if}
        {#if workers.length > 0 && activeWorkers.length === 0}<p class="mt-2 rounded-lg border border-amber-300 bg-amber-50 px-2.5 py-1.5 text-xs text-amber-900 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-100">Belum ada worker aktif untuk menerima job TTS.</p>{/if}
        {#if workers.length > 0}
          <div class="mt-2 min-h-[120px] flex-1 space-y-1.5 overflow-y-auto pr-0.5">
            {#each workers as option (option.name)}
              <div class="rounded-lg border border-[var(--line)] bg-[var(--panel)] px-2.5 py-1.5 text-xs">
                <div class="flex items-center justify-between gap-2">
                  <span class="truncate font-bold">{option.name}</span>
                  <span class={`shrink-0 text-[11px] font-medium ${option.ready ? 'text-emerald-600 dark:text-emerald-400' : 'text-amber-600 dark:text-amber-400'}`}>{workerReason(option.reason_code)}</span>
                </div>
                <p class="muted mt-0.5 truncate text-[11px]" title={`Hasil scan terakhir (informasi): ${formatWorkerScan(option)}`}>Hasil scan terakhir (informasi): {formatWorkerScan(option)}</p>
              </div>
            {/each}
          </div>
        {/if}
        <a class="muted mt-2 inline-block shrink-0 text-[11px] underline" href="/api/v1/diagnostics/tts/logs?limit=100" target="_blank" rel="noreferrer">Buka log diagnosis JSON</a>
      {/if}
    </div>
  </section>
</div>

{#if !embedded}
  <JobTable kind="tts" title="Antrean dan riwayat TTS" retryable={true} />
{/if}
