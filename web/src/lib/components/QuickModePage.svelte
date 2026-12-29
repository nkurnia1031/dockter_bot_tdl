<script lang="ts">
  import { onMount } from 'svelte';
  import { api, post, put, remove } from '$lib/api';
  import { normalizeTdlChatRef } from '$lib/chatRef';
  import { session } from '$lib/session.svelte';
  import { profileOptionLabel, runtimeReadinessFor } from '$lib/profile-catalog';
  import type { LabelItem } from '$lib/presentation';
  import TargetPicker from './TargetPicker.svelte';
  import JobTable from './JobTable.svelte';
  import { CheckCircle2, ChevronRight, Clock3, Download, FileDown, Folder, FolderOpen, Gauge, Image, Plus, RefreshCw, ShieldCheck, Trash2, Upload, XCircle, Zap } from '@lucide/svelte';

  let {
    embedded = false,
    onJobSubmitted,
  }: {
    embedded?: boolean;
    onJobSubmitted?: (info?: { message?: string }) => void;
  } = $props();

  type Job = Record<string, any>;
  type Stage = Record<string, any>;
  type RcloneEntry = {name:string; path:string; is_dir:boolean; size:number; updated_at:string};
  type RcloneBrowserResponse = {path:string; breadcrumbs:string[]; items:RcloneEntry[]; total:number; limit:number; offset:number};
  let sources = $state<any[]>([]);
  let labels = $state<LabelItem[]>([]);
  let chatRef = $state('');
  let url = $state('');
  let startId = $state('1');
  let overwriteStartId = $state(false);
  let saveNumericSource = $state(false);
  let label = $state('');
  let selected = $state('');
  let targetProfile = $state('');
  let targetWorker = $state('');
  let message = $state('');
  let submitting = $state(false);
  let cooldown = $state(false);
  let cooldownTimer: ReturnType<typeof setTimeout> | undefined;
  const quickModeReadiness = $derived(
    runtimeReadinessFor(session.runtimeReadiness, targetProfile, targetWorker, 'quick_mode')
  );
  const quickModeRcloneReadiness = $derived(
    runtimeReadinessFor(session.runtimeReadiness, null, targetWorker, 'rclone_storage')
  );
  let quickRclonePath = $state('');
  let quickRcloneCreate = $state(false);
  let quickRcloneBrowserPath = $state('');
  let quickRcloneBrowser = $state<RcloneBrowserResponse>({path:'',breadcrumbs:[],items:[],total:0,limit:100,offset:0});
  let quickRclonePickerOpen = $state(false);
  let quickRcloneLoading = $state(false);
  let quickRcloneError = $state('');
  let quickRcloneNewFolder = $state('');
  let quickRcloneGeneration = 0;
  let sourceLoading = $state(false);
  let statsLoading = $state(false);
  let allJobs = $state<Job[]>([]);
  let quickLimits = $state<{worker: string; max_concurrent: number; active: number; queued: number}[]>([]);
  let quickLimitDrafts = $state<Record<string, string>>({});
  let quickLimitSaving = $state<Record<string, boolean>>({});
  let staging = $state<Stage[]>([]);
  let stagingErrors = $state<{worker: string; error: string}[]>([]);
  let stagingLoading = $state(false);
  let stagingRequested = $state(false);
  let stageAction = $state<string | null>(null);
  let filterProfile = $state('');
  let filterWorker = $state('');
  let filterStatus = $state('');
  let lastStatsRefreshed = $state<Date | null>(null);
  let lastStagingRefreshed = $state<Date | null>(null);
  let lastProfile = '';
  let quickLimitsLoading = $state(false);
  let lastQuickLimitsRefreshed = $state<Date | null>(null);

  const activeStatuses = ['queued', 'dispatched', 'running', 'paused'];
  const statuses = ['failed', 'cancelled', 'succeeded'];
  const isNumeric = (value: string) => /^-?\d+$/.test(value.trim());
  const activeJobs = $derived(allJobs.filter((job) => activeStatuses.includes(job.status)));
  const stats = $derived({
    queued: allJobs.filter((job) => job.status === 'queued' || job.status === 'dispatched').length,
    running: allJobs.filter((job) => job.status === 'running').length,
    paused: allJobs.filter((job) => job.status === 'paused').length,
    failed: allJobs.filter((job) => job.status === 'failed').length,
    cancelled: allJobs.filter((job) => job.status === 'cancelled').length,
    succeeded: allJobs.filter((job) => job.status === 'succeeded').length
  });
  const filteredStaging = $derived(staging.filter((item) =>
    !item.scan_missing &&
    (!filterProfile || item.profile === filterProfile || item.backend_job?.profile === filterProfile) &&
    (!filterWorker || item.worker === filterWorker) &&
    (!filterStatus || item.backend_job?.status === filterStatus)
  ));

  function formatClock(d: Date | null): string {
    if (!d) return '-';
    return d.toLocaleTimeString('id-ID', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function getStageResumePhase(item: Stage): { phase: string; label: string; icon: any } {
    if (item.orphan && !item.json_present && !item.actual_media_count && !item.archive_parts) {
      return { phase: 'exporting', label: 'Import orphan', icon: ShieldCheck };
    }
    if (item.archive_parts && item.thumbnail_present) {
      return { phase: 'uploading', label: 'Upload', icon: Upload };
    }
    if (item.json_present && item.expected_media_count && item.actual_media_count < item.expected_media_count) {
      return { phase: 'downloading', label: 'Resume Download', icon: Download };
    }
    if (item.actual_media_count > 0 && !item.thumbnail_present) {
      return { phase: 'thumbnailing', label: 'Thumbnail', icon: Image };
    }
    if (item.thumbnail_present && !item.archive_parts) {
      return { phase: 'compressing', label: 'Compress', icon: ShieldCheck };
    }
    return { phase: 'exporting', label: 'Re-Export', icon: ShieldCheck };
  }

  function findActiveJobForStage(item: Stage): Job | null {
    const matching = activeJobs.find(
      (j) =>
        j.worker === item.worker &&
        (String(j.payload?.quick_retry?.stage_job_id || j.result?.stage_job_id || j.id) === item.stage_job_id ||
         (item.backend_job_id && j.id === item.backend_job_id))
    );
    if (matching) return matching;
    if (item.backend_job && activeStatuses.includes(item.backend_job.status)) {
      return item.backend_job;
    }
    return null;
  }

  async function loadSources(profile = targetProfile) {
    sourceLoading = true;
    try {
      const [sourceResponse, labelResponse] = await Promise.all([
        api<any>(profile ? `/sources?profile=${encodeURIComponent(profile)}` : '/sources'),
        api<any>('/labels')
      ]);
      sources = sourceResponse.items || [];
      labels = (labelResponse.items || []).filter((item: unknown): item is LabelItem => Boolean(item && typeof item === 'object' && typeof (item as LabelItem).label === 'string'));
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Source tidak dapat dimuat.';
    } finally {
      sourceLoading = false;
    }
  }

  async function loadStats() {
    statsLoading = true;
    try {
      const response = await api<{items: Job[]}>(`/jobs?limit=200&scope=global&kind=export&quick_mode=true&archived=false`);
      allJobs = response.items || [];
      lastStatsRefreshed = new Date();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Statistik Quick Mode tidak dapat dimuat.';
    } finally { statsLoading = false; }
  }

  async function loadQuickLimits() {
    quickLimitsLoading = true;
    try {
      const response = await api<{items: {worker: string; max_concurrent: number; active: number; queued: number}[]}>('/quick-mode/limits');
      quickLimits = response.items || [];
      lastQuickLimitsRefreshed = new Date();
      const drafts = { ...quickLimitDrafts };
      for (const item of quickLimits) {
        if (drafts[item.worker] === undefined || !quickLimitSaving[item.worker]) {
          drafts[item.worker] = String(item.max_concurrent);
        }
      }
      quickLimitDrafts = drafts;
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Batas Quick Mode tidak dapat dimuat.';
    } finally {
      quickLimitsLoading = false;
    }
  }

  async function saveQuickLimit(worker: string) {
    const value = Number(quickLimitDrafts[worker]);
    if (!Number.isInteger(value) || value < 1 || value > 32) {
      message = 'Batas job per worker harus berupa angka 1 sampai 32.';
      return;
    }
    quickLimitSaving = { ...quickLimitSaving, [worker]: true };
    try {
      await put(`/quick-mode/limits/${encodeURIComponent(worker)}`, { max_concurrent: value });
      message = `Batas worker ${worker} disimpan.`;
      await Promise.all([loadQuickLimits(), loadStats()]);
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Batas Quick Mode gagal disimpan.';
    } finally {
      const next = { ...quickLimitSaving };
      delete next[worker];
      quickLimitSaving = next;
    }
  }

  async function loadStaging() {
    stagingRequested = true;
    stagingLoading = true;
    try {
      const response = await api<{items: Stage[]; errors?: {worker: string; error: string}[]}>(`/quick-mode/staging`);
      staging = response.items || [];
      stagingErrors = response.errors || [];
      lastStagingRefreshed = new Date();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Scan staging Quick Mode gagal.';
    } finally {
      stagingLoading = false;
    }
  }

  function stageProfile(item: Stage) {
    return String(item.profile || item.backend_job?.profile || targetProfile || '');
  }

  function stageSourcePayload(): Record<string, unknown> {
    const normalizedChatRef = url.trim() ? null : normalizeTdlChatRef(chatRef);
    return {
      ...(url.trim() ? { url: url.trim() } : normalizedChatRef ? { chat_ref: normalizedChatRef } : {}),
      ...(label.trim() ? { label: label.trim() } : {}),
      ...(overwriteStartId ? { start_id: Number(startId), use_url_message_id: true } : {})
    };
  }

  async function recoverStage(item: Stage, resumePhase?: string) {
    const profile = stageProfile(item);
    if (!profile) {
      message = 'Pilih profile pada form Quick Mode sebelum mengimport folder ini.';
      return;
    }
    const source = stageSourcePayload();
    if (!item.json_present && !item.actual_media_count && !item.archive_parts && !source.url && !source.chat_ref) {
      message = 'Folder ini tidak memiliki JSON. Isi URL atau chat ID untuk export ulang.';
      return;
    }
    const key = `${item.worker}:${item.stage_job_id}`;
    stageAction = key;
    try {
      await post('/quick-mode/recover', {
        worker: item.worker,
        stage_job_id: item.stage_job_id,
        profile,
        resume_phase: resumePhase,
        single_phase: Boolean(resumePhase && !['auto', 'exporting'].includes(resumePhase)),
        ...source
      });
      message = 'Folder Quick Mode dimasukkan kembali ke antrean.';
      await Promise.all([loadStaging(), loadStats()]);
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Recovery Quick Mode gagal.';
    } finally {
      stageAction = null;
    }
  }

  async function cancelStage(item: Stage) {
    const jobId = item.backend_job_id || item.backend_job?.id;
    if (!jobId) return;
    const actionKey = `${item.worker}:${item.stage_job_id}`;
    stageAction = actionKey;
    try {
      await post(`/jobs/${encodeURIComponent(jobId)}/cancel`);
      message = 'Permintaan cancel dikirim ke worker.';
      await Promise.all([loadStats(), loadStaging()]);
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Cancel Quick Mode gagal.';
    } finally {
      stageAction = null;
    }
  }

  async function deleteStage(item: Stage) {
    if (findActiveJobForStage(item)) {
      message = 'Folder staging tidak bisa dihapus selama job masih aktif atau mengantre.';
      return;
    }
    const folderName = String(item.folder_name || item.stage_job_id);
    if (!window.confirm(
      `Hapus folder staging Quick Mode "${folderName}" di worker ${item.worker}?\n\nSemua isinya, termasuk quickmode.json, worker.log, media, archive, dan sesi .tdl, akan dihapus permanen. Riwayat job tetap disimpan.`
    )) return;

    const actionKey = `${item.worker}:${item.stage_job_id}`;
    stageAction = actionKey;
    try {
      const result = await remove<{ deleted?: boolean }>(
        `/quick-mode/staging/${encodeURIComponent(item.worker)}/${encodeURIComponent(item.stage_job_id)}`
      );
      message = result.deleted
        ? `Folder staging "${folderName}" berhasil dihapus.`
        : `Folder staging "${folderName}" sudah tidak ada.`;
      await loadStaging();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Folder staging Quick Mode gagal dihapus.';
    } finally {
      stageAction = null;
    }
  }

  function choose(value: string) {
    selected = value;
    const found = sources.find((source) => source.chat_ref === value);
    overwriteStartId = false;
    url = '';
    if (found) {
      chatRef = found.chat_ref;
      startId = String(Number(found.last_id || 0) + 1);
      label = found.label || '';
      saveNumericSource = isNumeric(found.chat_ref);
    } else {
      chatRef = '';
      startId = '1';
      label = '';
      saveNumericSource = false;
    }
  }

  function updateChatRef(value: string) {
    chatRef = value;
    url = '';
    if (selected && normalizeTdlChatRef(selected) !== normalizeTdlChatRef(value)) {
      selected = '';
      overwriteStartId = false;
      startId = '1';
      saveNumericSource = false;
    }
  }

  function updateUrl(value: string) {
    url = value;
    if (value.trim()) chatRef = '';
  }

  function resetForm() {
    chatRef = '';
    url = '';
    startId = '1';
    overwriteStartId = false;
    saveNumericSource = false;
    label = '';
    selected = '';
    message = '';
    if (cooldownTimer) clearTimeout(cooldownTimer);
    cooldownTimer = undefined;
    cooldown = false;
  }

  function beginCooldown() {
    if (cooldownTimer) clearTimeout(cooldownTimer);
    cooldown = true;
    cooldownTimer = setTimeout(() => {
      cooldownTimer = undefined;
      cooldown = false;
    }, 500);
  }

  async function loadQuickRcloneFolder(path:string) {
    if (!targetWorker) {
      quickRcloneError = 'Pilih worker untuk membaca folder rclone.';
      return;
    }
    const request=++quickRcloneGeneration;
    quickRcloneBrowserPath=path;
    quickRcloneLoading=true;
    quickRcloneError='';
    try {
      const params=new URLSearchParams({worker:targetWorker,path,limit:'100',offset:'0',sort:'name',order:'asc'});
      const result=await api<RcloneBrowserResponse>(`/storage/rclone/browser?${params}`);
      if (request!==quickRcloneGeneration || targetWorker!==params.get('worker')) return;
      quickRcloneBrowser=result;
    } catch (cause) {
      if (request===quickRcloneGeneration) quickRcloneError=cause instanceof Error?cause.message:'Folder rclone tidak dapat dimuat.';
    } finally {
      if (request===quickRcloneGeneration) quickRcloneLoading=false;
    }
  }

  function onQuickModeWorkerChange() {
    quickRcloneGeneration++;
    quickRclonePath='';
    quickRcloneCreate=false;
    quickRcloneBrowserPath='';
    quickRcloneBrowser={path:'',breadcrumbs:[],items:[],total:0,limit:100,offset:0};
    quickRcloneError='';
    if (quickRclonePickerOpen) void loadQuickRcloneFolder('');
  }

  function toggleQuickRclonePicker() {
    quickRclonePickerOpen=!quickRclonePickerOpen;
    if (quickRclonePickerOpen) void loadQuickRcloneFolder(quickRcloneBrowserPath);
  }

  function chooseQuickRcloneFolder(path:string) {
    quickRclonePath=path;
    quickRcloneCreate=false;
    quickRclonePickerOpen=false;
    quickRcloneNewFolder='';
  }

  function chooseQuickRcloneNewFolder() {
    const name=quickRcloneNewFolder.trim();
    if (!name || name==='.' || name==='..' || /[\\/:\u0000-\u001f]/.test(name)) {
      quickRcloneError='Nama subfolder tidak valid.';
      return;
    }
    quickRclonePath=[quickRcloneBrowserPath,name].filter(Boolean).join('/');
    quickRcloneCreate=true;
    quickRclonePickerOpen=false;
    quickRcloneError='';
  }

  async function submit() {
    if (submitting || cooldown) return;
    const normalizedChatRef = url.trim() ? null : normalizeTdlChatRef(chatRef);
    if (!url.trim() && !normalizedChatRef) {
      message = 'Masukkan @username, username, ID numeric, link t.me publik, nomor telepon internasional, atau URL export.';
      return;
    }
    const manualStartId = Number(startId);
    if (overwriteStartId && (!Number.isInteger(manualStartId) || manualStartId < 1)) {
      message = 'Start ID manual harus berupa angka minimal 1.';
      return;
    }
    submitting = true;
    message = '';
    try {
      const payload: Record<string, unknown> = {
        ...(url.trim() ? { url: url.trim() } : { chat_ref: normalizedChatRef }),
        label: label || undefined,
        use_url_message_id: overwriteStartId,
        profile: targetProfile,
        worker: targetWorker,
        quick_mode: true,
        quick_rclone_path: quickRclonePath,
        quick_rclone_create: quickRcloneCreate
      };
      if (normalizedChatRef && isNumeric(normalizedChatRef)) payload.save_source = saveNumericSource;
      if (overwriteStartId) payload.start_id = manualStartId;
      await post('/exports', payload);
      beginCooldown();
      message = 'Quick Mode berhasil masuk antrean.';
      onJobSubmitted?.({ message: 'Quick Mode berhasil masuk antrean.' });
      await Promise.all([loadStats(), loadQuickLimits()]);
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Quick Mode gagal dibuat.';
      if (cooldownTimer) clearTimeout(cooldownTimer);
      cooldownTimer = undefined;
      cooldown = false;
    } finally {
      submitting = false;
    }
  }

  function clearMessage() { message = ''; }

  $effect(() => {
    if (targetProfile && targetProfile !== lastProfile) {
      lastProfile = targetProfile;
      sources = [];
      loadSources(targetProfile);
    }
  });

  onMount(() => {
    loadSources(targetProfile);
    loadStats();
    loadQuickLimits();
    const jobFinished = () => { void Promise.all([loadStats(), loadQuickLimits(), loadStaging()]); };
    window.addEventListener('tme3:job-finished', jobFinished);
    return () => {
      if (cooldownTimer) clearTimeout(cooldownTimer);
      window.removeEventListener('tme3:job-finished', jobFinished);
    };
  });
</script>

{#if !embedded}
<header class="flex flex-wrap items-end justify-between gap-4">
  <div><p class="eyebrow">QUICK MODE MANAGER</p><h1 class="mt-2 text-3xl font-black tracking-tight sm:text-4xl">Pantau dan ulangi Quick Mode</h1><p class="muted mt-2">Satu antrean global untuk seluruh profile-worker yang dapat Anda akses.</p></div>
  <div class="hidden rounded-2xl bg-violet-50 p-3 text-violet-700 sm:block dark:bg-violet-950 dark:text-violet-200"><Zap size={25}/></div>
</header>

<section class="card mt-6 p-4 sm:p-5">
  <div class="mb-4 flex flex-wrap items-end justify-between gap-3"><div><p class="eyebrow">WORKER CONCURRENCY</p><h2 class="mt-1 text-lg font-extrabold">Batas job Quick Mode bersamaan</h2><p class="muted mt-1 text-sm">Batas berlaku untuk semua profile pada worker yang sama. Job yang di-resume masuk antrean FIFO.</p>{#if lastQuickLimitsRefreshed}<p class="muted mt-1 text-xs">Terakhir diperbarui: {formatClock(lastQuickLimitsRefreshed)}</p>{/if}</div><button class="button secondary" onclick={() => { void loadQuickLimits(); }} disabled={quickLimitsLoading} aria-label="Refresh batas Quick Mode"><RefreshCw size={15} class={quickLimitsLoading ? 'animate-spin' : ''}/>Refresh batas</button></div>
  {#if quickLimits.length}
    <div class="grid gap-3 lg:grid-cols-2">
      {#each quickLimits as item (item.worker)}
        <div class="flex flex-wrap items-end justify-between gap-3 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3.5">
          <div><b>{item.worker}</b><p class="muted mt-1 text-xs">{item.active} aktif dari batas {item.max_concurrent} · {item.queued} menunggu</p></div>
          <div class="flex items-end gap-2">
            <label class="text-xs font-bold">Maksimum aktif<input class="field mt-1 w-24" type="number" min="1" max="32" step="1" value={quickLimitDrafts[item.worker] ?? String(item.max_concurrent)} oninput={(event) => quickLimitDrafts = { ...quickLimitDrafts, [item.worker]: (event.currentTarget as HTMLInputElement).value }}/></label>
            <button class="button secondary !py-2" onclick={() => saveQuickLimit(item.worker)} disabled={quickLimitSaving[item.worker]}>{quickLimitSaving[item.worker] ? 'Menyimpan...' : 'Simpan'}</button>
          </div>
        </div>
      {/each}
    </div>
  {:else}
    <p class="muted rounded-xl border border-dashed border-[var(--line)] p-4 text-sm">Belum ada worker yang terdaftar.</p>
  {/if}
</section>

<div class="mt-6 grid gap-3 sm:grid-cols-2 xl:grid-cols-6">
  {#each [{label:'Queued', key:'queued', icon:Clock3}, {label:'Running', key:'running', icon:Gauge}, {label:'Paused', key:'paused', icon:Clock3}, {label:'Failed', key:'failed', icon:RefreshCw}, {label:'Cancelled', key:'cancelled', icon:RefreshCw}, {label:'Succeeded', key:'succeeded', icon:CheckCircle2}] as item}
    {@const Icon = item.icon}
    <div class="card flex items-center gap-3 p-4"><div class="grid size-10 place-items-center rounded-xl bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-200"><Icon size={18}/></div><div><p class="muted text-xs font-bold uppercase">{item.label}</p><b class="mt-1 block text-2xl">{stats[item.key as keyof typeof stats]}</b></div></div>
  {/each}
</div>
{/if}

<section class={`card flex flex-col gap-2 p-3 ${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'mt-5'}`}>
  <div class="flex shrink-0 flex-wrap items-center justify-between gap-2">
    <div class="flex items-center gap-2">
      <div class="grid size-7 shrink-0 place-items-center rounded-lg bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-200"><Plus size={16}/></div>
      <div class="flex flex-wrap items-baseline gap-x-2">
        <h2 class="text-sm font-extrabold leading-tight">Tambah Quick Mode</h2>
        {#if !embedded}
          <p class="muted text-[11px]">Form ini selalu mengirim job dengan Quick Mode aktif.</p>
        {/if}
      </div>
    </div>
    <span class="badge running shrink-0">Quick Mode aktif</span>
  </div>

  <div class="shrink-0">
    <TargetPicker purpose="export" quickMode={true} requiresVerification={false} readinessRuntime="quick_mode" bind:profile={targetProfile} bind:worker={targetWorker} onWorkerChange={onQuickModeWorkerChange}/>
  </div>

  <div class="grid gap-3 md:grid-cols-[1.2fr_.8fr] lg:min-h-0 lg:flex-1 lg:grid-rows-[minmax(0,1fr)]">
    <div class="flex min-h-0 flex-col gap-2 overflow-y-auto pr-0.5">
      <div class="grid gap-2 sm:grid-cols-2">
        <label class="block text-xs font-bold">
          Pilih source tersimpan
          <select class="field mt-1 !py-1.5 text-xs" value={selected} onchange={(event) => choose((event.currentTarget as HTMLSelectElement).value)} disabled={sourceLoading}>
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
        <label class="block text-xs font-bold sm:col-span-2">
          URL Telegram manual <span class="muted font-normal">(opsional, mengesampingkan referensi chat)</span>
          <input class="field mt-1 !py-1.5 text-xs" value={url} oninput={(event) => updateUrl((event.currentTarget as HTMLInputElement).value)} placeholder="https://t.me/c/..." />
        </label>
        <label class="block text-xs font-bold">
          Start message ID
          <input class="field mt-1 !py-1.5 text-xs disabled:cursor-not-allowed disabled:opacity-60" type="number" min="1" bind:value={startId} disabled={!overwriteStartId}/>
        </label>
        <label class="block text-xs font-bold">
          Label
          <input class="field mt-1 !py-1.5 text-xs" list="quick-mode-labels" bind:value={label} placeholder="Opsional"/>
          <datalist id="quick-mode-labels">{#each labels as item}<option value={item.label}></option>{/each}</datalist>
        </label>
      </div>

      <div class="flex flex-wrap gap-1.5">
        <label
          class="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] px-2.5 py-1.5 text-xs font-bold"
          title="Gunakan Start ID manual untuk job ini."
        >
          <input class="size-3.5 accent-violet-600" type="checkbox" role="switch" bind:checked={overwriteStartId}/>
          <span>Overwrite Start ID</span>
        </label>
        {#if isNumeric(chatRef)}
          <label
            class="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-xs font-bold text-amber-950 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-100"
            title="Simpan Last ID numeric source untuk penggunaan berikutnya."
          >
            <input class="size-3.5 accent-amber-600" type="checkbox" role="switch" bind:checked={saveNumericSource}/>
            <span>Simpan source numeric</span>
          </label>
        {/if}
      </div>

      {#if labels.length}
        <div class="flex max-h-14 flex-wrap gap-1.5 overflow-y-auto">
          {#each labels as item}
            <button type="button" class="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-[11px] font-bold text-violet-700 dark:border-violet-900 dark:bg-violet-950 dark:text-violet-200" onclick={() => { label = item.label; clearMessage(); }}>{item.label}</button>
          {/each}
        </div>
      {/if}

      {#if message}
        <p class={`rounded-lg px-2.5 py-1.5 text-xs ${message.includes('berhasil') ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-200' : 'bg-rose-50 text-rose-700 dark:bg-rose-950 dark:text-rose-200'}`}>{message}</p>
      {/if}

      <div class="mt-auto flex shrink-0 flex-wrap justify-end gap-2 pt-1">
        <button type="button" class="button secondary !min-h-0 !py-1.5 text-xs" onclick={resetForm} disabled={submitting}>Reset form</button>
        <button type="button" class="button !min-h-0 !py-1.5 text-xs" onclick={submit} disabled={submitting || cooldown}>{submitting ? 'Mengirim...' : cooldown ? 'Tunggu sebentar...' : 'Tambah Quick Mode'}<FileDown size={15}/></button>
      </div>
    </div>

    <section class="flex min-h-0 flex-col overflow-y-auto rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5" aria-label="Tujuan rclone Quick Mode">
      <div class="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <div class="min-w-0 flex-1">
          <b class="block text-xs">Folder tujuan rclone</b>
          <p class="muted mt-0.5 break-all text-[11px]">{quickRcloneCreate?'Subfolder baru: ':quickRclonePath?'Folder terpilih: ':'Root terkonfigurasi: '}{quickRclonePath||'root rclone_destination'}</p>
        </div>
        <button type="button" class="button secondary !min-h-0 shrink-0 !px-2.5 !py-1 text-xs" onclick={toggleQuickRclonePicker} disabled={!targetWorker}><FolderOpen size={13}/>{quickRclonePickerOpen?'Tutup pemilih':'Pilih folder'}</button>
      </div>
      {#if quickModeRcloneReadiness.status !== 'ready'}
        <p class="muted mt-1.5 shrink-0 text-[11px]">Status scan rclone terakhir: {quickModeRcloneReadiness.reason_code || quickModeRcloneReadiness.status}. Browser akan menguji akses worker saat dimuat.</p>
      {/if}
      {#if quickRclonePickerOpen}
        <div class="mt-2 flex min-h-0 flex-1 flex-col gap-1.5 rounded-lg border border-[var(--line)] bg-[var(--panel)] p-2">
          <div class="flex shrink-0 flex-wrap items-center gap-0.5 text-xs">
            <button type="button" class="button ghost !min-h-0 !px-1.5 !py-0.5 text-xs" onclick={()=>loadQuickRcloneFolder('')}>Root</button>
            {#each quickRcloneBrowserPath.split('/').filter(Boolean) as crumb,index}
              <ChevronRight size={12}/>
              <button type="button" class="rounded px-1.5 py-0.5 text-xs font-semibold hover:bg-[var(--brand-soft)]" onclick={()=>loadQuickRcloneFolder(quickRcloneBrowserPath.split('/').filter(Boolean).slice(0,index+1).join('/'))}>{crumb}</button>
            {/each}
          </div>
          <div class="flex shrink-0 flex-col gap-1.5">
            <button type="button" class="button !min-h-0 w-full !py-1 text-xs" onclick={()=>chooseQuickRcloneFolder(quickRcloneBrowserPath)}>Gunakan folder ini</button>
            <label class="flex gap-1.5">
              <input class="field !py-1 text-xs" bind:value={quickRcloneNewFolder} placeholder="Nama subfolder baru"/>
              <button type="button" class="button secondary !min-h-0 shrink-0 !px-2 !py-1 text-xs" onclick={chooseQuickRcloneNewFolder}>Buat tujuan baru</button>
            </label>
          </div>
          {#if quickRcloneError}<p class="shrink-0 text-xs text-rose-700">{quickRcloneError}</p>{/if}
          <div class="min-h-[140px] flex-1 divide-y divide-[var(--line)] overflow-y-auto rounded-lg border border-[var(--line)]">
            {#each quickRcloneBrowser.items.filter((entry)=>entry.is_dir) as entry (entry.path)}
              <div class="flex items-center gap-1.5 px-2 py-1.5 text-xs">
                <Folder size={14} class="shrink-0 text-amber-500"/>
                <button type="button" class="min-w-0 flex-1 truncate text-left font-semibold" onclick={()=>loadQuickRcloneFolder(entry.path)}>{entry.name}</button>
                <button type="button" class="button secondary !min-h-0 !px-2 !py-0.5 text-[11px]" onclick={()=>chooseQuickRcloneFolder(entry.path)}>Pilih</button>
              </div>
            {/each}
            {#if !quickRcloneBrowser.items.some((entry)=>entry.is_dir)}
              <p class="muted p-3 text-center text-xs">{quickRcloneLoading?'Memuat folder…':'Tidak ada subfolder di lokasi ini.'}</p>
            {/if}
          </div>
        </div>
      {/if}
      <p class="muted mt-auto shrink-0 pt-2 text-[11px]">Subfolder baru dibuat saat job mulai. Jika nama tujuan sudah ada, job berhenti sebelum upload.</p>
    </section>
  </div>
</section>

{#if !embedded}
<JobTable kind="export" title="Quick Mode berjalan dan antri" scope="global" profile={filterProfile} worker={filterWorker} quickMode={true} view="active"/>

<section class="card mt-6 p-4 sm:p-5">
  <div class="flex flex-wrap items-center justify-between gap-3">
    <div><p class="eyebrow">HISTORY FILTER</p><h2 class="mt-1 text-lg font-extrabold">Filter history Quick Mode</h2></div>
    <div class="flex items-center gap-2">
      {#if lastStatsRefreshed}<span class="muted text-xs">Terakhir diperbarui: {formatClock(lastStatsRefreshed)}</span>{/if}
      <button class="button secondary !py-1.5 !px-3 text-xs" onclick={loadStats} disabled={statsLoading} aria-label="Refresh statistik Quick Mode">
        <RefreshCw size={14} class={statsLoading ? 'animate-spin' : ''}/>Refresh statistik
      </button>
    </div>
  </div>
  <div class="mt-4 grid gap-3 sm:grid-cols-3">
    <label class="text-sm font-bold">Profile<select class="field mt-2" bind:value={filterProfile}><option value="">Semua profile</option>{#each session.profileCatalog as item}<option value={item.name}>{profileOptionLabel(item)}</option>{/each}</select></label>
    <label class="text-sm font-bold">Worker<select class="field mt-2" bind:value={filterWorker}><option value="">Semua worker</option>{#each session.workers as item}<option value={item.name}>{item.name}</option>{/each}</select></label>
    <label class="text-sm font-bold">Status<select class="field mt-2" bind:value={filterStatus}><option value="">Semua status</option>{#each statuses as item}<option value={item}>{item}</option>{/each}</select></label>
  </div>
</section>

<section class="card mt-6 p-4 sm:p-5">
  <div class="flex flex-wrap items-center justify-between gap-3">
    <div class="flex items-center gap-3"><div class="grid size-10 place-items-center rounded-xl bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-200"><FolderOpen size={19}/></div><div><p class="eyebrow">PHYSICAL STAGING</p><h2 class="mt-1 text-lg font-extrabold">Folder Quick Mode di worker</h2><p class="muted text-sm">Scan langsung dari workspace, termasuk folder orphan setelah restart worker.</p></div></div>
    <div class="flex items-center gap-3">
      {#if lastStagingRefreshed}<span class="muted text-xs">Terakhir discan: {formatClock(lastStagingRefreshed)}</span>{/if}
      <button class="button secondary" onclick={loadStaging} disabled={stagingLoading}><RefreshCw size={15} class={stagingLoading ? 'animate-spin' : ''}/>Refresh scan</button>
    </div>
  </div>
  {#if stagingErrors.length}<div class="mt-4 space-y-2">{#each stagingErrors as item}<p class="rounded-xl bg-amber-50 px-3 py-2 text-sm text-amber-800 dark:bg-amber-950/40 dark:text-amber-200">Worker {item.worker} tidak dapat discan: {item.error}</p>{/each}</div>{/if}
  {#if !stagingRequested && !stagingLoading}<p class="muted mt-5 rounded-xl border border-dashed border-[var(--line)] p-5 text-center text-sm">Tekan <b>Refresh scan</b> untuk memuat folder staging Quick Mode.</p>{:else if !filteredStaging.length && !stagingLoading}<p class="muted mt-5 rounded-xl border border-dashed border-[var(--line)] p-5 text-center text-sm">Belum ada folder staging Quick Mode.</p>{/if}
  <div class="mt-4 space-y-3">
    {#each filteredStaging as item}
      {@const linked = item.backend_job}
      {@const activeJob = findActiveJobForStage(item)}
      {@const targetAction = getStageResumePhase(item)}
      {@const ActionIcon = targetAction.icon}
      {@const actionKey = `${item.worker}:${item.stage_job_id}`}
      {@const backendId = item.backend_job_id || item.backend_job?.id || (activeJob ? activeJob.id : null)}
      <article class="rounded-2xl border border-[var(--line)] bg-[var(--surface-soft)] p-4">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              {#if backendId}
                <span class="font-mono text-xs font-semibold text-slate-500" title="Job backend: {backendId}">#{backendId.slice(0, 8)}</span>
              {/if}
              <b class="truncate">{item.folder_name || item.stage_job_id}</b>
              {#if item.orphan}<span class="badge failed">Orphan</span>{/if}
              <span class="badge running">{item.phase}</span>
              {#if item.backend_job}<span class={`badge ${item.backend_job.status}`}>{item.backend_job.status}</span>{/if}
            </div>
            <p class="muted mt-1 break-all text-xs">{item.worker} · {stageProfile(item) || 'profile belum dipilih'} · {item.staging_path}</p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            {#if activeJob}
              <span class="badge running">Sedang processing (#{activeJob.id.slice(0, 8)})</span>
              <button class="button danger !py-1.5 !px-3 text-xs" onclick={() => cancelStage(item)} disabled={stageAction === actionKey}>
                <XCircle size={15}/>Cancel
              </button>
            {:else}
              <button class="button secondary !py-1.5 !px-3 text-xs" onclick={() => recoverStage(item, targetAction.phase)} disabled={stageAction === actionKey}>
                <ActionIcon size={15}/>{targetAction.label}
              </button>
              <button class="button danger !py-1.5 !px-3 text-xs" onclick={() => deleteStage(item)} disabled={stageAction === actionKey} aria-label="Hapus staging">
                <Trash2 size={15}/>Hapus
              </button>
            {/if}
          </div>
        </div>
        <div class="mt-3 flex flex-wrap gap-2 text-xs font-bold"><span class={`rounded-full px-2.5 py-1 ${item.json_present ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-200' : 'bg-slate-100 text-slate-500 dark:bg-slate-800'}`}>JSON {item.json_present ? 'ada' : 'tidak ada'}</span><span class={`rounded-full px-2.5 py-1 ${item.actual_media_count ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-200' : 'bg-slate-100 text-slate-500 dark:bg-slate-800'}`}>Media {item.actual_media_count}/{item.expected_media_count || '?'}</span><span class={`rounded-full px-2.5 py-1 ${item.thumbnail_present ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-200' : 'bg-slate-100 text-slate-500 dark:bg-slate-800'}`}>PNG {item.thumbnail_present ? 'ada' : 'belum'}</span><span class={`rounded-full px-2.5 py-1 ${item.archive_parts ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-200' : 'bg-slate-100 text-slate-500 dark:bg-slate-800'}`}>Archive {item.archive_parts}</span><span class={`rounded-full px-2.5 py-1 ${item.tdl_export_present && item.tdl_download_present ? 'bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-200' : 'bg-slate-100 text-slate-500 dark:bg-slate-800'}`}>.tdl {item.tdl_export_present ? 'E' : '-'} / {item.tdl_download_present ? 'D' : '-'}</span><span class={`rounded-full px-2.5 py-1 ${item.worker_log_present ? 'bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-200' : 'bg-slate-100 text-slate-500 dark:bg-slate-800'}`}>Log {item.worker_log_present ? `${Math.ceil((item.worker_log_bytes || 0) / 1024)} KB` : 'belum'}</span></div>
        {#if item.cleanup_verification}
          {@const verification = item.cleanup_verification}
          <div class={`mt-3 rounded-xl px-3 py-2 text-xs ${verification.status === 'verified' ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-200' : 'bg-amber-50 text-amber-800 dark:bg-amber-950/40 dark:text-amber-200'}`}>
            <b>Crosscheck upload: {verification.status}</b>
            <span class="ml-2">Telegram {verification.channel_found ?? 0}/{verification.channel_expected ?? 0} · Google Drive {verification.drive_found ?? 0}/{verification.drive_expected ?? 0}</span>
            {#if verification.reason}<p class="mt-1">{verification.reason}</p>{/if}
          </div>
        {/if}
        {#if item.staging_cleaned}<p class="mt-3 rounded-xl bg-emerald-50 px-3 py-2 text-xs text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-200">Staging dibersihkan setelah archive dan thumbnail terverifikasi.</p>{/if}
        {#if item.last_error}<p class="mt-3 rounded-xl bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:bg-rose-950/40 dark:text-rose-200">{item.last_error}</p>{/if}
        {#if backendId}<p class="muted mt-2 text-xs">Job backend: {backendId} · storage: {item.storage_folder || '-'}</p>{/if}
      </article>
    {/each}
  </div>
</section>

<JobTable kind="export" title="History Quick Mode lintas worker" scope="global" profile={filterProfile} worker={filterWorker} status={filterStatus} quickMode={true} retryable={true} view="history"/>
{/if}
