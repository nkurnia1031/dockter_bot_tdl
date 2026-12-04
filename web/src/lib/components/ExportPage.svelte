<script lang="ts">
  import { onMount } from 'svelte';
  import { api, post, remove } from '$lib/api';
  import { normalizeTdlChatRef } from '$lib/chatRef';
  import { exportNotices, isExportJob } from '$lib/export-notices.svelte';
  import type { LabelItem } from '$lib/presentation';
  import JobTable from './JobTable.svelte';
  import TargetPicker from './TargetPicker.svelte';
  import { FileDown, ListFilter, Plus, Trash2 } from '@lucide/svelte';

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

<header class="flex flex-wrap items-end justify-between gap-4"><div><p class="eyebrow">EXPORT</p><h1 class="mt-2 text-3xl font-black tracking-tight sm:text-4xl">Source & pembuatan export</h1><p class="muted mt-2">Pilih source tersimpan atau masukkan @username, ID, link publik t.me, atau nomor telepon.</p></div><div class="hidden rounded-2xl bg-violet-50 p-3 text-violet-700 sm:block dark:bg-violet-950 dark:text-violet-200"><FileDown size={24}/></div></header>

<div class="mt-6"><TargetPicker purpose="export" quickMode={quickMode} requiresVerification={false} readinessRuntime={quickMode ? 'quick_mode' : 'export'} bind:profile={targetProfile} bind:worker={targetWorker} /></div>

<div class="mt-7 grid gap-5 xl:grid-cols-[.84fr_1.16fr]">
  <section class="card p-5 sm:p-6"><div class="flex items-center gap-3"><div class="grid size-10 place-items-center rounded-xl bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-200"><Plus size={20}/></div><div><h2 class="font-extrabold">Export baru</h2><p class="muted text-sm">Start ID dapat dioverride saat diperlukan.</p></div></div>
    <label class="mt-6 block text-sm font-bold">Pilih source tersimpan<select class="field mt-2" value={selected} onchange={(event) => choose((event.currentTarget as HTMLSelectElement).value)}><option value="">Source baru...</option>{#each sources as source}<option value={source.chat_ref}>{source.label ? `${source.label} — ` : ''}{source.chat_ref} (berikutnya: {Number(source.last_id) + 1})</option>{/each}</select></label>
    <div class="mt-4 grid gap-4 sm:grid-cols-2"><label class="block text-sm font-bold sm:col-span-2">Referensi chat<input class="field mt-2" value={chatRef} oninput={(event) => updateChatRef((event.currentTarget as HTMLInputElement).value)} placeholder="@iyear · 123456789 · https://t.me/iyear · +1 123456789" /></label><label class="block text-sm font-bold">Start message ID<input class="field mt-2 disabled:cursor-not-allowed disabled:opacity-60" type="number" min="1" bind:value={startId} disabled={!overwriteStartId} /></label><label class="block text-sm font-bold">Label<input class="field mt-2" list="labels" bind:value={label} placeholder="Opsional" /><datalist id="labels">{#each labels as item}<option value={item.label}></option>{/each}</datalist></label></div>
    <label class="mt-4 flex cursor-pointer items-start gap-3 rounded-2xl border border-[var(--line)] bg-[var(--surface-soft)] p-4"><input class="mt-1 size-4 accent-violet-600" type="checkbox" role="switch" bind:checked={overwriteStartId} /><span><span class="block text-sm font-extrabold">Overwrite Start ID</span><span class="muted mt-1 block text-xs">Aktifkan hanya untuk export ini. Last ID backend tidak akan diturunkan.</span></span></label>
    <label class="mt-3 flex cursor-pointer items-start gap-3 rounded-2xl border border-violet-200 bg-violet-50 p-4 text-violet-950 dark:border-violet-900 dark:bg-violet-950/40 dark:text-violet-100"><input class="mt-1 size-4 accent-violet-600" type="checkbox" role="switch" checked={quickMode} onchange={(event) => updateQuickMode((event.currentTarget as HTMLInputElement).checked)} /><span><span class="block text-sm font-extrabold">Quick Mode Export</span><span class="muted mt-1 block text-xs">Download, thumbnail, compress, dan upload otomatis ke ModeCepat/tahun.</span></span></label>
    {#if isNumericChatRef(chatRef)}<label class="mt-3 flex cursor-pointer items-start gap-3 rounded-2xl border border-amber-200 bg-amber-50 p-4 text-amber-950 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-100"><input class="mt-1 size-4 accent-amber-600" type="checkbox" role="switch" bind:checked={saveNumericSource} /><span><span class="block text-sm font-extrabold">Simpan source numeric</span><span class="muted mt-1 block text-xs">Default mati agar ID sekali pakai tidak memenuhi daftar source. Aktifkan jika Last ID ingin disimpan.</span></span></label>{/if}
    {#if labels.length}<div class="mt-3 flex flex-wrap gap-2">{#each labels as item}<button class="rounded-full border border-violet-200 bg-violet-50 px-2.5 py-1 text-xs font-bold text-violet-700 transition hover:-translate-y-0.5 dark:border-violet-900 dark:bg-violet-950 dark:text-violet-200" onclick={() => label = item.label}>{item.label}</button>{/each}</div>{/if}
    <div class="mt-6 grid gap-3 sm:grid-cols-[1fr_auto]"><button class="button w-full" onclick={submit} disabled={submitting || exportCooldown}><FileDown size={16}/>{submitting ? 'Mengirim...' : exportCooldown ? 'Tunggu sebentar...' : 'Mulai export'}</button><button class="button secondary w-full sm:w-auto" onclick={resetForm} disabled={submitting}>Reset form</button></div>{#if message}<p class="mt-3 rounded-xl bg-rose-50 px-3 py-2 text-sm text-rose-700 dark:bg-rose-950 dark:text-rose-200">{message}</p>{/if}
  </section>

  <section class="card overflow-hidden"><div class="flex items-center justify-between border-b border-[var(--line)] px-5 py-4 sm:px-6"><div class="flex items-center gap-3"><div class="grid size-9 place-items-center rounded-xl bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300"><ListFilter size={18}/></div><div><h2 class="font-extrabold">Source tersimpan</h2><p class="muted text-sm">Klik source untuk memakai Last ID berikutnya.</p></div></div><span class="badge">{sources.length} source</span></div>
    <div class="divide-y divide-[var(--line)] px-5 sm:px-6">{#each sources as source}<article class="group flex items-center justify-between gap-3 py-4"><button class="min-w-0 text-left" onclick={() => choose(source.chat_ref)}><b class="block truncate text-sm group-hover:text-violet-700 dark:group-hover:text-violet-300">{source.chat_ref}</b><p class="muted mt-1 text-sm">{source.label || 'Tanpa label'} · Last ID {source.last_id}</p></button><button class="button ghost size-9 !rounded-lg !p-0 text-rose-600 hover:!bg-rose-50 dark:hover:!bg-rose-950" onclick={async () => { await remove(`/sources/${encodeURIComponent(source.chat_ref)}`); await load(); }} aria-label={`Hapus ${source.chat_ref}`}><Trash2 size={16}/></button></article>{:else}<div class="py-14 text-center"><ListFilter class="mx-auto mb-3 text-violet-500" size={28}/><p class="font-bold">Belum ada source.</p><p class="muted mt-1 text-sm">Export yang sukses akan menyimpan source ini.</p></div>{/each}</div>
  </section>
</div>
<JobTable kind="export" title="Riwayat export" retryable={true} />
