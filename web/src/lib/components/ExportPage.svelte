<script lang="ts">
  import { onMount } from 'svelte';
  import { api, post, remove } from '$lib/api';
  import { normalizeTdlChatRef } from '$lib/chatRef';
  import { exportNotices, isExportJob } from '$lib/export-notices.svelte';
  import type { LabelItem } from '$lib/presentation';
  import JobTable from './JobTable.svelte';
  import TargetPicker from './TargetPicker.svelte';
  import { CalendarRange, FileDown, ListFilter, Plus, Trash2 } from '@lucide/svelte';

  let {
    embedded = false,
    hideJobTable = false,
    onJobSubmitted,
  }: {
    embedded?: boolean;
    hideJobTable?: boolean;
    onJobSubmitted?: (info?: { message?: string }) => void;
  } = $props();

  let activeTab = $state<'standard' | 'advanced'>('standard');
  let advancedMode = $state<'channel_discussion' | 'by_date'>('channel_discussion');
  let advChatRef = $state('');
  let advLabel = $state('');
  let advDateFrom = $state('');
  let advDateTo = $state('');
  let advPostId = $state('');
  let advIncludeChannelMedia = $state(false);
  let advMessage = $state('');
  let advSubmitting = $state(false);

  let sources = $state<any[]>([]);
  let labels = $state<LabelItem[]>([]);
  let chatRef = $state('');
  let startId = $state('1');
  let overwriteStartId = $state(false);
  let quickMode = $state(false);
  let saveNumericSource = $state(false);
  let label = $state('');
  let selected = $state('');
  let message = $state('');
  let submitting = $state(false);
  let exportCooldown = $state(false);
  let exportCooldownTimer: ReturnType<typeof setTimeout> | undefined;
  let targetProfile = $state('');
  let targetWorker = $state('');
  let lastTargetProfile = '';

  const EXPORT_COOLDOWN_MS = 500;

  function clearExportCooldown() {
    if (exportCooldownTimer !== undefined) clearTimeout(exportCooldownTimer);
    exportCooldownTimer = undefined;
    exportCooldown = false;
  }

  function startExportCooldown() {
    if (exportCooldownTimer !== undefined) clearTimeout(exportCooldownTimer);
    exportCooldown = true;
    exportCooldownTimer = setTimeout(() => {
      exportCooldownTimer = undefined;
      exportCooldown = false;
    }, EXPORT_COOLDOWN_MS);
  }

  function isNumericChatRef(value: string) { return /^-?\d+$/.test(value.trim()); }

  async function load(profile = targetProfile) {
    const sourcePath = profile ? `/sources?profile=${encodeURIComponent(profile)}` : '/sources';
    const [sourceResult, labelResult] = await Promise.all([api<any>(sourcePath), api<any>('/labels')]);
    sources = sourceResult.items || [];
    labels = (labelResult.items || []).filter((item: unknown): item is LabelItem => Boolean(item && typeof item === 'object' && typeof (item as LabelItem).label === 'string'));
  }
  function choose(value: string) {
    selected = value;
    const found = sources.find((source) => source.chat_ref === value);
    overwriteStartId = false;
    if (found) {
      chatRef = found.chat_ref;
      startId = String(Number(found.last_id || 0) + 1);
      label = found.label || '';
      saveNumericSource = isNumericChatRef(found.chat_ref);
    } else {
      chatRef = '';
      startId = '1';
      label = '';
      saveNumericSource = false;
    }
  }
  function updateChatRef(value: string) {
    chatRef = value;
    if (selected && normalizeTdlChatRef(selected) !== normalizeTdlChatRef(value)) {
      selected = '';
      overwriteStartId = false;
      startId = '1';
      saveNumericSource = false;
    }
  }
  function updateQuickMode(value: boolean) {
    quickMode = value;
    message = '';
  }
  function resetForm() {
    chatRef = '';
    startId = '1';
    overwriteStartId = false;
    quickMode = false;
    saveNumericSource = false;
    label = '';
    selected = '';
    message = '';
    clearExportCooldown();
  }
  async function submit() {
    if (submitting || exportCooldown) return;
    try {
      const normalizedChatRef = normalizeTdlChatRef(chatRef);
      if (!normalizedChatRef) {
        message='Masukkan @username, username, ID numeric, link t.me publik, atau nomor telepon internasional.';
        return;
      }
      const manualStartId=Number(startId);
      if (overwriteStartId && (!Number.isInteger(manualStartId) || manualStartId < 1)) {
        message='Start ID manual harus berupa angka minimal 1.';
        return;
      }
      const payload:Record<string,unknown>={
        chat_ref:normalizedChatRef,
        label:label || undefined,
        use_url_message_id:overwriteStartId,
        profile: targetProfile,
        worker: targetWorker
      };
      if (isNumericChatRef(normalizedChatRef)) payload.save_source=saveNumericSource;
      if (overwriteStartId) payload.start_id=manualStartId;
      if (quickMode) payload.quick_mode=true;
      submitting = true;
      const response=await post<unknown>('/exports', payload);
      if (!isExportJob(response)) throw new Error('Respons export dari backend tidak valid.');
      const job=response;
      exportNotices.remember(job, { chatRef: normalizedChatRef, quickMode });
      message='';
      startExportCooldown();
      onJobSubmitted?.({ message: quickMode ? 'Quick Mode Export masuk antrean.' : 'Job Export masuk antrean.' });
      // Do not let the secondary source refresh consume the short visual
      // cooldown. The button should show that the enqueue request succeeded
      // immediately, even if this refresh is slow or temporarily unavailable.
      void load().catch(() => {});
    }
    catch (cause) {
      clearExportCooldown();
      message = cause instanceof Error ? cause.message : 'Export gagal dibuat.';
    }
    finally { submitting = false; }
  }
  async function submitAdvanced() {
    if (advSubmitting) return;
    try {
      const normalizedChatRef = normalizeTdlChatRef(advChatRef);
      if (!normalizedChatRef) {
        advMessage = 'Masukkan ID channel/chat atau @username untuk Export Lanjutan.';
        return;
      }
      const rawPostId = String(advPostId ?? '').trim();
      let parsedPostId: number | undefined;
      if (advancedMode === 'channel_discussion' && rawPostId) {
        const numericPostId = Number(rawPostId);
        if (!Number.isInteger(numericPostId) || numericPostId < 1) {
          advMessage = 'ID post channel harus berupa angka minimal 1.';
          return;
        }
        parsedPostId = numericPostId;
      }
      if (!parsedPostId && advDateFrom && advDateTo && advDateFrom > advDateTo) {
        advMessage = 'Tanggal mulai tidak boleh lebih besar dari tanggal akhir.';
        return;
      }
      const payload: Record<string, unknown> = {
        chat_ref: normalizedChatRef,
        label: advLabel.trim() || undefined,
        profile: targetProfile,
        worker: targetWorker,
        export_mode: advancedMode,
        date_from: parsedPostId ? undefined : advDateFrom || undefined,
        date_to: parsedPostId ? undefined : advDateTo || undefined,
        post_id: parsedPostId,
        include_channel_media: advancedMode === 'channel_discussion' ? advIncludeChannelMedia : false,
      };
      advSubmitting = true;
      const response = await post<unknown>('/exports', payload);
      if (!isExportJob(response)) throw new Error('Respons export dari backend tidak valid.');
      exportNotices.remember(response, { chatRef: normalizedChatRef, quickMode: false });
      advMessage = '';
      onJobSubmitted?.({ message: 'Job Export Lanjutan masuk antrean.' });
    } catch (cause) {
      advMessage = cause instanceof Error ? cause.message : 'Export Lanjutan gagal dibuat.';
    } finally {
      advSubmitting = false;
    }
  }
  function resetAdvancedForm() {
    advChatRef = '';
    advLabel = '';
    advDateFrom = '';
    advDateTo = '';
    advPostId = '';
    advIncludeChannelMedia = false;
    advMessage = '';
  }
  $effect(() => {
    if (targetProfile && targetProfile !== lastTargetProfile) {
      lastTargetProfile = targetProfile;
      sources = [];
      selected = '';
      chatRef = '';
      startId = '1';
      label = '';
      saveNumericSource = false;
      load(targetProfile);
    }
  });
  onMount(() => {
    const handleExportCompleted = () => {
      void load(targetProfile).catch(() => {});
    };
    window.addEventListener('tme3:export-completed', handleExportCompleted);
    void load(targetProfile);
    return () => {
      window.removeEventListener('tme3:export-completed', handleExportCompleted);
      clearExportCooldown();
    };
  });
</script>

<div class={hideJobTable ? 'flex flex-col gap-2 lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'flex flex-col gap-2.5'}>
{#if !embedded}
<header class="flex shrink-0 flex-wrap items-center justify-between gap-3">
  <div class="flex items-center gap-2.5">
    <div class="grid size-9 shrink-0 place-items-center rounded-xl bg-violet-50 text-violet-700 dark:bg-violet-950 dark:text-violet-200"><FileDown size={20}/></div>
    <div>
      <p class="eyebrow text-[10px]">EXPORT</p>
      <h1 class="text-xl font-black tracking-tight sm:text-2xl">Source &amp; pembuatan export</h1>
    </div>
  </div>
  <p class="muted hidden text-xs lg:block">Pilih source tersimpan atau masukkan @username, ID, link publik t.me, atau nomor telepon.</p>
</header>
{/if}

<div class="flex shrink-0 flex-wrap items-center gap-2">
  <div class="min-w-0 flex-1">
    <TargetPicker purpose="export" quickMode={activeTab === 'standard' && quickMode} requiresVerification={false} readinessRuntime={activeTab === 'standard' && quickMode ? 'quick_mode' : 'export'} bind:profile={targetProfile} bind:worker={targetWorker} />
  </div>
  <div class="inline-flex shrink-0 rounded-xl border border-[var(--line)] bg-[var(--panel)] p-0.5" role="tablist" aria-label="Mode halaman Export">
    <button type="button" role="tab" aria-selected={activeTab === 'standard'} class={`rounded-lg px-3 py-1.5 text-xs font-bold transition-colors ${activeTab === 'standard' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted hover:text-[var(--ink)]'}`} onclick={() => activeTab = 'standard'}>Export Standar</button>
    <button type="button" role="tab" aria-selected={activeTab === 'advanced'} class={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-bold transition-colors ${activeTab === 'advanced' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted hover:text-[var(--ink)]'}`} onclick={() => activeTab = 'advanced'}><CalendarRange size={14}/>Export Lanjutan</button>
  </div>
</div>

{#if activeTab === 'standard'}
<div class="grid gap-3 md:grid-cols-[1.15fr_.85fr] lg:min-h-0 lg:flex-1 lg:grid-rows-[minmax(0,1fr)]">
  <section class="card flex min-h-0 flex-col gap-2 overflow-y-auto p-3">
    {#if !embedded}
      <div class="flex shrink-0 items-center gap-2">
        <div class="grid size-7 shrink-0 place-items-center rounded-lg bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-200"><Plus size={16}/></div>
        <div>
          <h2 class="text-sm font-extrabold leading-tight">Export baru</h2>
          <p class="muted text-[11px]">Start ID dapat dioverride saat diperlukan.</p>
        </div>
      </div>
    {/if}

    <div class="grid gap-2 sm:grid-cols-2">
      <label class="block text-xs font-bold">
        Pilih source tersimpan
        <select class="field mt-1 !py-1.5 text-xs" value={selected} onchange={(event) => choose((event.currentTarget as HTMLSelectElement).value)}>
          <option value="">Source baru...</option>
          {#each sources as source}
            <option value={source.chat_ref}>{source.label ? `${source.label} — ` : ''}{source.chat_ref} (berikutnya: {Number(source.last_id) + 1})</option>
          {/each}
        </select>
      </label>
      <label class="block text-xs font-bold">
        Referensi chat
        <input class="field mt-1 !py-1.5 text-xs" value={chatRef} oninput={(event) => updateChatRef((event.currentTarget as HTMLInputElement).value)} placeholder="@iyear · 123456789 · https://t.me/iyear · +1 123456789" />
      </label>
      <label class="block text-xs font-bold">
        Start message ID
        <input class="field mt-1 !py-1.5 text-xs disabled:cursor-not-allowed disabled:opacity-60" type="number" min="1" bind:value={startId} disabled={!overwriteStartId} />
      </label>
      <label class="block text-xs font-bold">
        Label
        <input class="field mt-1 !py-1.5 text-xs" list="labels" bind:value={label} placeholder="Opsional" />
        <datalist id="labels">{#each labels as item}<option value={item.label}></option>{/each}</datalist>
      </label>
    </div>

    <div class="flex flex-wrap gap-1.5">
      <label
        class="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] px-2.5 py-1.5 text-xs font-bold"
        title="Aktifkan hanya untuk export ini. Last ID backend tidak akan diturunkan."
      >
        <input class="size-3.5 accent-violet-600" type="checkbox" role="switch" bind:checked={overwriteStartId} />
        <span>Overwrite Start ID</span>
      </label>
      <label
        class="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-violet-200 bg-violet-50 px-2.5 py-1.5 text-xs font-bold text-violet-950 dark:border-violet-900 dark:bg-violet-950/40 dark:text-violet-100"
        title="Download, thumbnail, compress, dan upload otomatis ke ModeCepat/tahun."
      >
        <input class="size-3.5 accent-violet-600" type="checkbox" role="switch" checked={quickMode} onchange={(event) => updateQuickMode((event.currentTarget as HTMLInputElement).checked)} />
        <span>Quick Mode Export</span>
      </label>
      {#if isNumericChatRef(chatRef)}
        <label
          class="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-xs font-bold text-amber-950 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-100"
          title="Default mati agar ID sekali pakai tidak memenuhi daftar source. Aktifkan jika Last ID ingin disimpan."
        >
          <input class="size-3.5 accent-amber-600" type="checkbox" role="switch" bind:checked={saveNumericSource} />
          <span>Simpan source numeric</span>
        </label>
      {/if}
    </div>

    {#if labels.length}
      <div class="flex max-h-14 flex-wrap gap-1.5 overflow-y-auto">
        {#each labels as item}
          <button type="button" class="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-[11px] font-bold text-violet-700 transition hover:-translate-y-0.5 dark:border-violet-900 dark:bg-violet-950 dark:text-violet-200" onclick={() => label = item.label}>{item.label}</button>
        {/each}
      </div>
    {/if}

    {#if message}
      <p class="rounded-lg bg-rose-50 px-2.5 py-1.5 text-xs text-rose-700 dark:bg-rose-950 dark:text-rose-200">{message}</p>
    {/if}

    <div class="mt-auto grid shrink-0 gap-2 pt-1 sm:grid-cols-[1fr_auto]">
      <button type="button" class="button !min-h-0 !py-1.5 w-full text-xs" onclick={submit} disabled={submitting || exportCooldown}><FileDown size={15}/>{submitting ? 'Mengirim...' : exportCooldown ? 'Tunggu sebentar...' : 'Mulai export'}</button>
      <button type="button" class="button secondary !min-h-0 !py-1.5 w-full text-xs sm:w-auto" onclick={resetForm} disabled={submitting}>Reset form</button>
    </div>
  </section>

  <section class="card flex min-h-0 flex-col overflow-hidden">
    <div class="flex shrink-0 items-center justify-between border-b border-[var(--line)] px-3 py-2">
      <div class="flex min-w-0 items-center gap-2">
        <div class="grid size-7 shrink-0 place-items-center rounded-lg bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300"><ListFilter size={15}/></div>
        <div class="min-w-0">
          <h2 class="text-sm font-extrabold leading-tight">Source tersimpan</h2>
          <p class="muted truncate text-[11px]">Klik source untuk memakai Last ID berikutnya.</p>
        </div>
      </div>
      <span class="badge shrink-0">{sources.length} source</span>
    </div>
    <div class={`min-h-[200px] flex-1 divide-y divide-[var(--line)] overflow-y-auto lg:min-h-0 ${hideJobTable ? '' : 'max-h-[340px]'}`}>
      {#each sources as source}
        <article class="group flex items-center justify-between gap-2 px-2.5 py-1.5 transition-colors hover:bg-[var(--brand-soft)]/30">
          <button type="button" class="min-w-0 flex-1 text-left" onclick={() => choose(source.chat_ref)}>
            <b class="block truncate text-xs group-hover:text-violet-700 dark:group-hover:text-violet-300">{source.chat_ref}</b>
            <p class="muted truncate text-[11px]">{source.label || 'Tanpa label'} · Last ID {source.last_id}</p>
          </button>
          <button type="button" class="button ghost !min-h-0 size-7 shrink-0 !rounded-lg !p-0 text-rose-600 hover:!bg-rose-50 dark:hover:!bg-rose-950" onclick={async () => { await remove(`/sources/${encodeURIComponent(source.chat_ref)}`); await load(); }} aria-label={`Hapus ${source.chat_ref}`}><Trash2 size={14}/></button>
        </article>
      {:else}
        <div class="px-3 py-8 text-center">
          <ListFilter class="mx-auto mb-2 text-violet-500" size={22}/>
          <p class="text-xs font-bold">Belum ada source.</p>
          <p class="muted mt-0.5 text-[11px]">Export yang sukses akan menyimpan source ini.</p>
        </div>
      {/each}
    </div>
  </section>
</div>
{:else}
<section class="card flex min-h-0 flex-1 flex-col gap-2.5 overflow-y-auto p-3" aria-label="Export Lanjutan">
  <div class="flex shrink-0 flex-wrap items-center justify-between gap-2">
    <div class="flex items-center gap-2">
      <div class="grid size-7 shrink-0 place-items-center rounded-lg bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-200"><CalendarRange size={16}/></div>
      <h2 class="text-sm font-extrabold leading-tight">Export Lanjutan (Rentang Tanggal &amp; Discussion)</h2>
    </div>
    <div class="inline-flex flex-wrap gap-1 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-0.5">
      <button
        type="button"
        class={`rounded-lg px-2.5 py-1 text-xs font-bold transition ${advancedMode === 'channel_discussion' ? 'bg-[var(--brand-soft)] text-[var(--brand)] shadow-xs' : 'muted hover:text-[var(--ink)]'}`}
        title="Ambil daftar post channel pada rentang tanggal, lalu export media dari thread komentar/discussion tiap post (--reply) walaupun bukan anggota grup diskusi."
        onclick={() => advancedMode = 'channel_discussion'}
      >
        Per Post Channel (Discussion)
      </button>
      <button
        type="button"
        class={`rounded-lg px-2.5 py-1 text-xs font-bold transition ${advancedMode === 'by_date' ? 'bg-[var(--brand-soft)] text-[var(--brand)] shadow-xs' : 'muted hover:text-[var(--ink)]'}`}
        title="Export chat dalam rentang tanggal tertentu lalu pecah otomatis menjadi 1 file JSON per tanggal (tanggal tanpa media dilewati)."
        onclick={() => advancedMode = 'by_date'}
      >
        Per Tanggal (Split Harian)
      </button>
    </div>
  </div>

  <p class="muted shrink-0 text-[11px]">
    {#if advancedMode === 'channel_discussion'}
      Export media dari thread komentar/discussion tiap post channel (<code>--reply</code>) ke file JSON terpisah di halaman Downloads.
    {:else}
      Export chat dalam rentang tanggal tertentu lalu pecah otomatis menjadi 1 file JSON per tanggal (tanggal tanpa media dilewati).
    {/if}
  </p>

  <div class="grid gap-2 sm:grid-cols-2">
    <label class="block text-xs font-bold">
      Referensi channel / chat
      <input class="field mt-1 !py-1.5 text-xs" bind:value={advChatRef} placeholder="3286739983 · @channel · https://t.me/c/3286739983/3552" />
    </label>
    <label class="block text-xs font-bold">
      Label prefix file JSON (opsional)
      <input class="field mt-1 !py-1.5 text-xs" list="labels" bind:value={advLabel} placeholder={advancedMode === 'channel_discussion' ? 'Kosong = ambil dari caption post' : 'Media_mantan'} />
    </label>
    {#if advancedMode === 'channel_discussion'}
      <label class="block text-xs font-bold sm:col-span-2">
        ID post channel (opsional)
        <input class="field mt-1 !py-1.5 text-xs" type="number" min="1" bind:value={advPostId} placeholder="Contoh: 3552 — kosongkan untuk semua post dalam rentang tanggal" />
      </label>
    {/if}
    <label class="block text-xs font-bold">
      Dari tanggal (opsional)
      <input class="field mt-1 !py-1.5 text-xs disabled:cursor-not-allowed disabled:opacity-60" type="date" bind:value={advDateFrom} disabled={advancedMode === 'channel_discussion' && Boolean(String(advPostId ?? '').trim())} />
    </label>
    <label class="block text-xs font-bold">
      Sampai tanggal (opsional)
      <input class="field mt-1 !py-1.5 text-xs disabled:cursor-not-allowed disabled:opacity-60" type="date" bind:value={advDateTo} disabled={advancedMode === 'channel_discussion' && Boolean(String(advPostId ?? '').trim())} />
    </label>
  </div>

  {#if advancedMode === 'channel_discussion'}
    <label
      class="inline-flex w-fit cursor-pointer items-center gap-2 rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] px-2.5 py-1.5 text-xs font-bold"
      title="Default mati (hanya media dari discussion). Jika aktif, foto/media pada post channel utama ikut dibuatkan JSON _post.json terpisah agar tetap aman untuk tdl dl."
    >
      <input class="size-3.5 accent-violet-600" type="checkbox" bind:checked={advIncludeChannelMedia} />
      <span>Ikutkan foto/media post channel utama</span>
    </label>
  {/if}

  <p class="muted truncate rounded-lg border border-dashed border-[var(--line)] px-2.5 py-1.5 text-[11px]">
    Contoh nama file JSON di Downloads:
    <b class="font-mono text-[var(--ink)]">
      {#if advancedMode === 'channel_discussion'}
        {#if advLabel.trim()}
          {advLabel.trim()}_{String(advPostId ?? '').trim() || '3552'}_Judul_Caption.json
        {:else}
          Judul_Caption_{String(advPostId ?? '').trim() || '3552'}.json
        {/if}
      {:else}
        {(advLabel.trim() || 'Media_mantan')}_{advDateFrom || '2026-12-08'}.json
      {/if}
    </b>
  </p>

  {#if advMessage}
    <p class="rounded-lg bg-rose-50 px-2.5 py-1.5 text-xs text-rose-700 dark:bg-rose-950 dark:text-rose-200">{advMessage}</p>
  {/if}

  <div class="mt-auto grid shrink-0 gap-2 pt-1 sm:grid-cols-[1fr_auto]">
    <button type="button" class="button !min-h-0 !py-1.5 w-full text-xs" onclick={submitAdvanced} disabled={advSubmitting || !targetWorker || !targetProfile}><FileDown size={15}/>{advSubmitting ? 'Mengirim...' : 'Mulai Export Lanjutan'}</button>
    <button type="button" class="button secondary !min-h-0 !py-1.5 w-full text-xs sm:w-auto" onclick={resetAdvancedForm} disabled={advSubmitting}>Reset</button>
  </div>
</section>
{/if}
{#if !hideJobTable}
<JobTable kind="export" title="Riwayat export" retryable={true} />
{/if}
</div>
