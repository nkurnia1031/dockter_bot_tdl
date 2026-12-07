<script lang="ts">
  import { onMount } from 'svelte';
  import { Modal } from 'flowbite-svelte';
  import { modalMotion } from '$lib/motion';
  import { api, post, remove } from '$lib/api';
  import { normalizeTdlChatRef } from '$lib/chatRef';
  import { formatBytes, formatDate } from '$lib/presentation';
  import { session } from '$lib/session.svelte';
  import { profileOptionLabel, runtimeReadinessFor } from '$lib/profile-catalog';
  import JobTable from './JobTable.svelte';
  import { Archive, Boxes, CheckSquare, Download, FastForward, History, Play, RefreshCw, RotateCcw, Trash2 } from '@lucide/svelte';

  type Artifact = {
    id:string; filename:string; profile?:string; worker?:string; status:string; chat_ref?:string; label?:string;
    message_count?:number; media_count?:number; photo_count?:number; video_count?:number;
    json_bytes?:number; expected_media_bytes?:number; actual_downloaded_bytes?:number;
    error?:string; created_at?:string; completed_at?:string; archived_at?:string;
    available?:boolean|number; missing_at?:string;
  };
  type Tab = 'pending'|'failed'|'processing'|'history'|'archived';
  type ArtifactListQuery = { archived:boolean; status?:string; available?:boolean };
  const tabs: Array<{key:Tab;label:string}> = [{key:'pending',label:'Pending'}, {key:'failed',label:'Failed'}, {key:'processing',label:'Sedang diproses'}, {key:'history',label:'History'}, {key:'archived',label:'Archived'}];
  const terminal = ['downloaded','failed','deleted'];
  const wait = (milliseconds:number) => new Promise(resolve => setTimeout(resolve, milliseconds));

  let activeTab = $state<Tab>('pending');
  let artifacts = $state<Artifact[]>([]);
  let selected = $state<string[]>([]);
  let pending = $state(false);
  let syncing = $state(false);
  let catalogRefreshing = $state(false);
  let message = $state('');
  let profileFilter = $state('');
  let workerFilter = $state('');
  let labelFilter = $state('');
  let chatRefFilter = $state('');
  let confirm = $state<'delete'|'purge'|null>(null);
  let generation = 0;
  let profileOptions = $derived(session.profileCatalog);
  let workerOptions = $derived([...new Set([...session.workers.map(item => item.name), ...artifacts.map(item => item.worker || 'local')])].sort());
  let filtered = $derived(artifacts.filter(item => {
    const label = (item.label || '').toLocaleLowerCase();
    const normalizedChatRef = normalizeTdlChatRef(item.chat_ref || '');
    const chatRef = (normalizedChatRef || (item.chat_ref || '').replace(/^@+/, '')).toLocaleLowerCase();
    const normalizedFilter = normalizeTdlChatRef(chatRefFilter) || chatRefFilter.trim().replace(/^@+/, '').toLocaleLowerCase();
    return (!profileFilter || item.profile === profileFilter)
      && (!workerFilter || (item.worker || 'local') === workerFilter)
      && (!labelFilter.trim() || label.includes(labelFilter.trim().toLocaleLowerCase()))
      && (!chatRefFilter.trim() || chatRef.includes(normalizedFilter));
  }));
  let visible = $derived(filtered.filter(item => activeTab === 'pending'
    ? Boolean(item.available ?? true) && ['pending','failed'].includes(item.status)
    : activeTab === 'failed'
      ? Boolean(item.available ?? true) && item.status === 'failed'
      : activeTab === 'processing'
        ? Boolean(item.available ?? true) && item.status === 'processing'
        : activeTab === 'history'
          ? !item.archived_at && (terminal.includes(item.status) || item.available === false || item.available === 0)
          : Boolean(item.archived_at) || item.status === 'archived'));
  function downloadReadiness(item:Artifact) {
    return runtimeReadinessFor(
      session.runtimeReadiness,
      item.profile || null,
      item.worker || 'local',
      'download'
    );
  }
  let selectable = $derived(visible.filter(item =>
    Boolean(item.available ?? true)
    && ['pending','failed'].includes(item.status)
  ));
  let selectedItems = $derived(artifacts.filter(item => selected.includes(item.id)));
  let selectedEstimatedBytes = $derived(
    selectedItems.reduce((sum, item) => {
      const value = Number(item.actual_downloaded_bytes ?? item.expected_media_bytes ?? 0);
      return Number.isFinite(value) && value > 0 ? sum + value : sum;
    }, 0)
  );
  let allVisibleSelected = $derived(selectable.length > 0 && selectable.every(item => selected.includes(item.id)));

  function queriesForTab(tab:Tab):ArtifactListQuery[] {
    if (tab === 'pending') return [
      {archived:false, status:'pending'},
      {archived:false, status:'failed'}
    ];
    if (tab === 'failed') return [{archived:false, status:'failed'}];
    if (tab === 'processing') return [{archived:false, status:'processing'}];
    if (tab === 'history') return [
      {archived:false, status:'downloaded'},
      {archived:false, status:'failed'},
      {archived:false, status:'deleted'},
      {archived:false, available:false}
    ];
    return [{archived:true}];
  }
  async function loadArtifacts(query:ArtifactListQuery, request:number):Promise<Artifact[]> {
    const params = new URLSearchParams({scope:'global', limit:'200', offset:'0', archived:String(query.archived)});
    if (query.status) params.set('status', query.status);
    if (query.available !== undefined) params.set('available', String(query.available));
    if (profileFilter) params.set('profile', profileFilter);
    if (workerFilter) params.set('worker', workerFilter);
    if (labelFilter.trim()) params.set('label', labelFilter.trim());
    if (chatRefFilter.trim()) params.set('chat_ref', chatRefFilter.trim());
    const page = await api<{items:Artifact[]; total?:number}>(`/downloads/artifacts?${params}`);
    if (request !== generation) return [];
    return page.items || [];
  }
  async function load(request = generation) {
    const pages = await Promise.all(queriesForTab(activeTab).map(query => loadArtifacts(query, request)));
    if (request !== generation) return;
    const byId = new Map<string,Artifact>();
    for (const item of pages.flat()) byId.set(item.id, item);
    artifacts = [...byId.values()].sort((left, right) => {
      const leftCreated = Date.parse(left.created_at || '') || 0;
      const rightCreated = Date.parse(right.created_at || '') || 0;
      return rightCreated - leftCreated || right.id.localeCompare(left.id);
    });
    selected = selected.filter(id => artifacts.some(item => item.id === id));
  }
  async function refreshCatalog() {
    if (catalogRefreshing) return;
    catalogRefreshing = true;
    message = '';
    const request = ++generation;
    try {
      await Promise.all([load(request), session.refreshProfileCatalog()]);
      if (request === generation) message = 'Katalog unduhan dan status profil diperbarui.';
    } catch (cause) {
      if (request === generation) message = cause instanceof Error ? cause.message : 'Katalog unduhan gagal diperbarui.';
    } finally {
      catalogRefreshing = false;
    }
  }
  function selectAll() {
    selected = allVisibleSelected ? selected.filter(id => !selectable.some(item => item.id === id)) : [...new Set([...selected, ...selectable.map(item => item.id)])];
  }
  function toggle(item:Artifact) {
    if (!(item.available ?? true) || !['pending','failed'].includes(item.status)) return;
    selected = selected.includes(item.id) ? selected.filter(id => id !== item.id) : [...selected, item.id];
  }
  async function start(ids:string[], priority:'normal'|'next' = 'normal') {
    if (!ids.length) return;
    pending = true;
    try {
      const result = await post<{groups?:Array<{profile:string;worker:string;job_id:string}>}>('/downloads/batch', {artifact_ids:ids, priority});
      selected = [];
      message = `${ids.length} artifact dikelompokkan otomatis berdasarkan profile-worker dan masuk antrean.${result.groups?.length ? ` ${result.groups.length} job dibuat.` : ''}`;
      await load();
    } catch (cause) { message = cause instanceof Error ? cause.message : 'Download gagal dibuat.'; }
    finally { pending = false; }
  }
  async function startAll() { await start(selectable.map(item => item.id)); }
  async function deleteSelected() {
    if (!selected.length) return;
    pending = true;
    try { await post('/downloads/artifacts/actions/delete', {artifact_ids:selected}); message = `Permintaan hapus dikirim untuk ${selected.length} artifact.`; selected=[]; await load(); }
    catch (cause) { message = cause instanceof Error ? cause.message : 'Artifact gagal dihapus.'; }
    finally { pending=false; }
  }
  async function clearFailed() {
    pending=true;
    try { const result = await post<{jobs?: unknown[]}>('/downloads/clear-failed?scope=global'); message=`Artifact failed dibersihkan pada ${result.jobs?.length || 0} origin.`; await load(); }
    catch (cause) { message = cause instanceof Error ? cause.message : 'Clear failed gagal.'; }
    finally { pending=false; }
  }
  async function reconcile() {
    const request = ++generation;
    syncing=true; pending=true; selected=[]; message='Menyinkronkan inventory seluruh profile-worker...';
    try {
      const params = new URLSearchParams({scope:'global'});
      if (profileFilter) params.set('profile', profileFilter);
      if (workerFilter) params.set('worker', workerFilter);
      const result = await post<{jobs?:Array<{id:string}>; id?:string}>(`/downloads/artifacts/reconcile?${params}`);
      const jobs = result.jobs || (result.id ? [{id:result.id}] : []);
      while (jobs.length && request === generation) {
        const states = await Promise.all(jobs.map(item => api<{status:string;error?:{message?:string}}>(`/jobs/${item.id}`)));
        const finished = states.filter(item => ['succeeded','failed','cancelled'].includes(item.status));
        if (finished.length === states.length) {
          const failed = finished.find(item => item.status !== 'succeeded');
          if (failed) throw new Error(failed.error?.message || 'Inventory worker gagal.');
          break;
        }
        await wait(800);
      }
      await load(request); if (request === generation) message='';
    } catch (cause) { if (request === generation) message = cause instanceof Error ? cause.message : 'Inventory gagal disinkronkan.'; }
    finally { if (request === generation) { syncing=false; pending=false; } }
  }
  async function archive(item:Artifact) { await post(`/downloads/artifacts/${item.id}/archive`); await load(); }
  async function restore(item:Artifact) { await post(`/downloads/artifacts/${item.id}/restore`); await load(); }
  async function destructive() {
    if (confirm === 'delete') await deleteSelected();
    if (confirm === 'purge') for (const item of selectedItems) await remove(`/downloads/artifacts/${item.id}`);
    confirm=null; selected=[]; await load();
  }
  async function changeFilter() {
    // Filtering is a catalog read, not a reason to rescan every worker. The
    // inventory is refreshed on page entry or manual reconcile, so filters
    // remain responsive even when the workers contain many JSON files.
    const request = ++generation;
    selected=[];
    syncing=false;
    pending=true;
    try { await load(request); }
    catch (cause) {
      if (request === generation) message = cause instanceof Error ? cause.message : 'Artifact gagal dimuat.';
    }
    finally { if (request === generation) pending=false; }
  }
  onMount(() => {
    let disposed=false;
    void session.refreshProfileCatalog();
    const onJobFinished = () => { void session.refreshProfileCatalog(); };
    window.addEventListener('tme3:job-finished', onJobFinished);
    void (async () => {
      try {
        // Opening the manager is a catalog read only.  A worker inventory
        // scan is deliberately not started here; the worker performs a
        // preflight when a download is submitted and reports missing files
        // without failing the rest of the batch.  Reconcile remains an
        // explicit operator action for repairing an out-of-date catalog.
        await load();
      } catch (cause) {
        if (!disposed) message = cause instanceof Error ? cause.message : 'Artifact gagal dimuat.';
      }
    })();
    return () => {
      disposed=true;
      generation += 1;
      window.removeEventListener('tme3:job-finished', onJobFinished);
    };
  });
</script>

<header class="flex flex-wrap items-end justify-between gap-4"><div><p class="eyebrow">DOWNLOAD</p><h1 class="mt-2 text-3xl font-black tracking-tight sm:text-4xl">Download manager</h1><p class="muted mt-2">Semua artifact lintas profile dan worker. Origin artifact menentukan runtime download secara otomatis.</p></div><div class="page-icon"><Boxes size={23}/></div></header>
<section class="card mt-7 overflow-hidden">
  <div class="border-b border-[var(--line)] p-4 sm:p-5">
    <div class="flex flex-wrap items-center justify-between gap-3"><div class="flex max-w-full gap-1 overflow-x-auto rounded-xl bg-[var(--brand-soft)] p-1">{#each tabs as tab}<button class={`rounded-lg px-3 py-2 text-sm font-bold ${activeTab===tab.key?'bg-[var(--panel-strong)] shadow-sm':'muted'}`} onclick={() => {if(activeTab!==tab.key){activeTab=tab.key;selected=[];void changeFilter();}}}>{tab.label}</button>{/each}</div><div class="flex flex-wrap gap-2"><button class="button secondary" onclick={refreshCatalog} disabled={catalogRefreshing||pending||syncing} aria-label="Refresh katalog unduhan"><RefreshCw class={catalogRefreshing?'animate-spin':''} size={15}/>Refresh katalog</button><button class="button secondary" onclick={reconcile} disabled={pending}><RefreshCw class={syncing?'animate-spin':''} size={15}/>Reconcile global</button>{#if activeTab==='pending'||activeTab==='failed'}<button class="button secondary" onclick={clearFailed} disabled={pending||syncing}><Trash2 size={15}/>Clear failed</button><button class="button secondary" onclick={startAll} disabled={pending||syncing||!selectable.length}><Play size={15}/>Mulai semua</button>{/if}</div></div>
    <div class="mt-4 grid gap-2 md:grid-cols-2 xl:grid-cols-[1fr_1fr_1fr_1fr_auto]"><label class="text-xs font-bold uppercase text-[var(--muted)]">Profile<select class="field mt-1" bind:value={profileFilter} onchange={changeFilter}><option value="">Semua profile</option>{#each profileOptions as item}<option value={item.name}>{profileOptionLabel(item)}</option>{/each}</select></label><label class="text-xs font-bold uppercase text-[var(--muted)]">Worker / VPS<select class="field mt-1" bind:value={workerFilter} onchange={changeFilter}><option value="">Semua worker</option>{#each workerOptions as value}<option value={value}>{value}</option>{/each}</select></label><label class="text-xs font-bold uppercase text-[var(--muted)]">Label<input class="field mt-1" bind:value={labelFilter} onchange={changeFilter} placeholder="Cari label"/></label><label class="text-xs font-bold uppercase text-[var(--muted)]">Referensi chat<input class="field mt-1" bind:value={chatRefFilter} onchange={changeFilter} placeholder="@username, link, ID, atau telepon"/></label><button class="button secondary self-end" onclick={selectAll} disabled={pending||syncing||!selectable.length}><CheckSquare size={15}/>{allVisibleSelected?'Clear selection':'Select all'}</button></div>
  </div>
  {#if selected.length}<div class="flex flex-wrap items-center gap-2 border-b border-[var(--line)] bg-violet-50 p-3 dark:bg-violet-950"><b class="mr-auto text-sm">{selected.length} artifact dipilih{#if selectedEstimatedBytes > 0}{' · '}Est. {formatBytes(selectedEstimatedBytes)}{/if}</b><button class="button" onclick={() => start(selected)} disabled={pending||syncing}><Download size={15}/>Mulai terpilih</button><button class="button secondary" onclick={() => start(selected,'next')} disabled={pending||syncing}><FastForward size={15}/>Berikutnya</button><button class="button danger" onclick={() => confirm='delete'} disabled={pending||syncing}><Trash2 size={15}/>Hapus terpilih</button></div>{/if}
  {#if message}<p class="m-4 rounded-xl bg-[var(--brand-soft)] p-3 text-sm">{message}</p>{/if}
  <div class="responsive-card-table"><table class="mobile-card-table w-full min-w-[980px] text-left text-sm"><thead class="border-b border-[var(--line)] text-xs uppercase text-[var(--muted)]"><tr><th class="p-4">Pilih</th><th>Artifact</th><th>Origin</th><th>Statistik</th><th>Ukuran</th><th>Status</th><th>Waktu</th><th class="pr-4 text-right">Aksi</th></tr></thead><tbody class="divide-y divide-[var(--line)]">
    {#each visible as item}<tr class="hover:bg-[var(--brand-soft)]/35"><td class="p-4" data-label="Pilih"><input type="checkbox" checked={selected.includes(item.id)} disabled={pending||syncing||!(item.available??true)||!['pending','failed'].includes(item.status)} onchange={() => toggle(item)}/></td><td data-label="Artifact"><b>{item.filename}</b><p class="muted mt-1">{item.label||item.chat_ref||'-'}</p>{#if item.error}<p class="mt-1 max-w-72 truncate text-xs text-rose-600">{item.error}</p>{/if}</td><td data-label="Origin"><span class="badge">{item.profile||'-'}</span><br/><span class="muted text-xs">{item.worker||'local'}</span></td><td data-label="Statistik">{item.message_count??'?'} pesan<br/><span class="muted">{item.photo_count??'?'} foto · {item.video_count??'?'} video · {item.media_count??'?'} media</span></td><td data-label="Ukuran">{formatBytes(item.actual_downloaded_bytes??item.expected_media_bytes??item.json_bytes)}</td><td data-label="Status"><span class={`badge ${item.status}`}>{item.status}</span>{#if !(item.available??true)}<span class="badge failed ml-1">File tidak tersedia</span>{/if}{#if ['pending','failed'].includes(item.status)&&downloadReadiness(item).status!=='ready'}<span class="badge ml-1" title={downloadReadiness(item).reason_code}>Scan terakhir: belum siap</span>{/if}</td><td data-label="Waktu">{formatDate(item.completed_at||item.created_at)}</td><td class="pr-4" data-label="Aksi"><div class="flex justify-end gap-1">{#if activeTab==='archived'}<button class="button secondary" onclick={() => restore(item)}><RotateCcw size={14}/>Restore</button><button class="button danger" onclick={() => {selected=[item.id];confirm='purge'}}><Trash2 size={14}/>Purge</button>{:else if activeTab==='history'&&item.status==='downloaded'}<button class="button secondary" onclick={() => archive(item)}><Archive size={14}/>Archive</button>{:else if ['pending','failed'].includes(item.status)&&Boolean(item.available??true)}<button class="button secondary" onclick={() => start([item.id])} disabled={pending||syncing}><Play size={14}/>Mulai</button>{:else}<span class="muted text-xs">Tidak ada aksi</span>{/if}</div></td></tr>{:else}<tr><td colspan="8" class="py-14 text-center empty-table-cell"><History class="mx-auto mb-2 text-violet-400"/><b>Tidak ada artifact pada tab ini.</b></td></tr>{/each}
  </tbody></table></div>
</section>
<JobTable kind="download" title="Progress & riwayat download" scope="global" />
<Modal class="themed-modal" transition={modalMotion} transitionParams={{ y: 10, duration: 220 }} open={Boolean(confirm)} onclose={() => confirm=null} title={confirm==='purge'?'Purge metadata?':'Hapus file artifact terpilih?'} size="sm"><p>{confirm==='purge'?'Metadata akan dihapus permanen.':'File JSON pending/failed pada worker asal akan dihapus, metadata history tetap dipertahankan.'}</p><div class="mt-5 flex justify-end gap-2"><button class="button secondary" onclick={() => confirm=null}>Batal</button><button class="button danger" onclick={destructive}>Lanjutkan</button></div></Modal>
