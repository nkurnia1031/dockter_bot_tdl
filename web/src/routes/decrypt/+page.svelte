<script lang="ts">
  import CryptoJS from 'crypto-js';
  import { onMount } from 'svelte';
  import { Check, ChevronLeft, ChevronRight, Clipboard, KeyRound, RotateCcw, ShieldCheck, Trash2, Link, RefreshCw, XCircle } from '@lucide/svelte';
  import { api, csrf } from '$lib/api';

  const PASSPHRASE = 'root';
  const EXAMPLE = 'a77894319ebfd94509a5db3c280d9aee30d8f20e48773993e3a07eda5632fcf4050a8da670fb4831a28b1f68f6cef20af063b32024485302';
  const DECRYPT_HISTORY_PAGE_SIZE = 5;
  type DecryptHistoryPageToken = number | `ellipsis-${number}-${number}`;
  interface DecryptHistoryItem {
    id: string;
    result: string;
    created_at: string;
  }
  interface SafelinkFormatter {
    stringify(params: CryptoJS.lib.CipherParams): string;
    parse(value: string): CryptoJS.lib.CipherParams;
  }

  const formatter: SafelinkFormatter = {
    stringify(params) {
      return `${params.salt?.toString() ?? ''}${params.ciphertext.toString()}`;
    },
    parse(value) {
      return CryptoJS.lib.CipherParams.create({
        salt: CryptoJS.enc.Hex.parse(value.substring(0, 16)),
        ciphertext: CryptoJS.enc.Hex.parse(value.substring(16))
      });
    }
  };

  let encrypted = $state('');
  let plaintext = $state('');
  let decryptHistory = $state<DecryptHistoryItem[]>([]);
  let decryptHistoryError = $state('');
  let decryptHistoryLoading = $state(false);
  let decryptHistoryTotal = $state(0);
  let decryptHistoryPage = $state(1);
  let selectedDecryptHistoryId = $state('');
  let decryptSaving = $state(false);
  let error = $state('');
  let notice = $state('');
  let copied = $state(false);
  let getlinkUrl = $state('');
  let getlinkLog = $state('');
  let getlinkError = $state('');
  let getlinkNotice = $state('');
  let getlinkBusy = $state(false);
  let getlinkCopied = $state(false);
  let getlinkController: AbortController | null = null;

  const getlinkFinalUrl = $derived.by(() => {
    const matches = getlinkLog.match(/https?:\/\/[^\s<>"'`)\]]+/gi) || [];
    for (let i = matches.length - 1; i >= 0; i -= 1) {
      const candidate = httpLink(matches[i].replace(/[.,;:!?]+$/, ''));
      if (candidate) return candidate;
    }
    return '';
  });
  const plaintextLink = $derived(httpLink(plaintext));
  const decryptHistoryPageCount = $derived(
    Math.max(1, Math.ceil(decryptHistoryTotal / DECRYPT_HISTORY_PAGE_SIZE))
  );
  const decryptHistoryPageTokens = $derived(
    getDecryptHistoryPageTokens(decryptHistoryPage, decryptHistoryPageCount)
  );

  function httpLink(value: string): string {
    const candidate = value.trim();
    if (!candidate) return '';
    try {
      const url = new URL(candidate);
      if (!['http:', 'https:'].includes(url.protocol) || !url.hostname || url.username || url.password) return '';
      return url.href;
    } catch {
      return '';
    }
  }

  function readEncryptedValue(input: string): { value: string; fromParameter: boolean } {
    const raw = input.trim();
    const links = raw.match(/https?:\/\/[^\s)\]]+/gi) || [];

    for (const link of links) {
      try {
        const url = new URL(link);
        const fragment = url.hash.replace(/^#/, '');
        const fragmentQuery = fragment.includes('?') ? fragment.slice(fragment.indexOf('?') + 1) : fragment;
        const value = url.searchParams.get('o') || new URLSearchParams(fragmentQuery).get('o');
        if (value !== null && value !== undefined) return { value, fromParameter: true };
      } catch {
        // A pasted Markdown link may contain punctuation around the URL; try the next match.
      }
    }

    const parameter = raw.match(/(?:[?&#]|^)o=([^&#\s\])]+)/i);
    if (parameter) {
      let value = parameter[1];
      try { value = decodeURIComponent(value.replace(/\+/g, ' ')); } catch { /* keep the copied value */ }
      return { value, fromParameter: true };
    }
    if (links.length) throw new Error('URL tidak memiliki parameter o.');
    return { value: raw.replace(/\s+/g, ''), fromParameter: false };
  }

  async function decrypt() {
    if (decryptSaving) return;
    error = '';
    notice = '';
    plaintext = '';
    copied = false;
    selectedDecryptHistoryId = '';

    let input: { value: string; fromParameter: boolean };
    try {
      input = readEncryptedValue(encrypted);
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Tidak dapat membaca input.';
      return;
    }
    const value = input.value.replace(/\s+/g, '');
    if (!value) {
      error = input.fromParameter ? 'Parameter o pada URL kosong.' : 'Masukkan teks terenkripsi atau URL Safelink terlebih dahulu.';
      return;
    }
    if (!/^[\da-f]+$/i.test(value) || value.length < 48 || (value.length - 16) % 32 !== 0) {
      error = input.fromParameter
        ? 'Nilai parameter o bukan hex Safelink yang valid.'
        : 'Format tidak valid. Masukkan hex: 16 karakter salt, diikuti ciphertext AES dalam blok 32 karakter.';
      return;
    }

    let decoded = '';
    try {
      const result = CryptoJS.AES.decrypt(value, PASSPHRASE, { format: formatter });
      decoded = result.toString(CryptoJS.enc.Utf8);
    } catch {
      error = 'Dekripsi gagal. Periksa teks terenkripsi dan kecocokan kunci.';
      return;
    }
    if (!decoded) {
      error = 'Hasil dekripsi kosong. Periksa kembali teks dan kunci yang digunakan.';
      return;
    }

    plaintext = decoded;
    decryptSaving = true;
    try {
      const saved = await api<{ item: DecryptHistoryItem }>('/decrypt/history', {
        method: 'POST',
        body: JSON.stringify({ result: decoded })
      });
      if (saved.item) {
        selectedDecryptHistoryId = saved.item.id;
        await loadDecryptHistory(1);
      }
      notice = input.fromParameter ? 'Parameter o berhasil didekripsi dan hasilnya disimpan di riwayat.' : 'Dekripsi selesai dan hasilnya disimpan di riwayat.';
    } catch (cause) {
      error = cause instanceof Error
        ? `Dekripsi berhasil, tetapi hasil gagal disimpan di riwayat: ${cause.message}`
        : 'Dekripsi berhasil, tetapi hasil gagal disimpan di riwayat.';
    } finally {
      decryptSaving = false;
    }
  }

  async function loadDecryptHistory(page = decryptHistoryPage) {
    if (decryptHistoryLoading) return;
    const targetPage = Math.max(1, Math.floor(page));
    const offset = (targetPage - 1) * DECRYPT_HISTORY_PAGE_SIZE;
    const knownIds = new Set(decryptHistory.map((item) => item.id));
    decryptHistoryLoading = true;
    try {
      const result = await api<{
        items: DecryptHistoryItem[];
        total: number;
      }>(`/decrypt/history?limit=${DECRYPT_HISTORY_PAGE_SIZE}&offset=${offset}`);
      const received = result.items || [];
      const receivedIds = new Set(received.map((item) => item.id));
      const addedWhileLoading = targetPage === 1
        ? decryptHistory.filter((item) => !knownIds.has(item.id) && !receivedIds.has(item.id))
        : [];
      decryptHistory = [...addedWhileLoading, ...received].slice(0, DECRYPT_HISTORY_PAGE_SIZE);
      decryptHistoryTotal = Number(result.total || 0) + addedWhileLoading.length;
      decryptHistoryPage = Math.min(
        targetPage,
        Math.max(1, Math.ceil(decryptHistoryTotal / DECRYPT_HISTORY_PAGE_SIZE))
      );
      decryptHistoryError = '';
    } catch (cause) {
      decryptHistoryError = cause instanceof Error ? cause.message : 'Riwayat hasil dekripsi tidak dapat dimuat.';
    } finally {
      decryptHistoryLoading = false;
    }
  }

  function getDecryptHistoryPageTokens(currentPage: number, pageCount: number): DecryptHistoryPageToken[] {
    const pages = new Set<number>([1, pageCount]);
    for (let page = currentPage - 1; page <= currentPage + 1; page += 1) {
      if (page >= 1 && page <= pageCount) pages.add(page);
    }
    const sortedPages = [...pages].sort((left, right) => left - right);
    const tokens: DecryptHistoryPageToken[] = [];
    sortedPages.forEach((page, index) => {
      if (index > 0) {
        const previous = sortedPages[index - 1];
        if (page - previous > 1) tokens.push(`ellipsis-${previous}-${page}`);
      }
      tokens.push(page);
    });
    return tokens;
  }

  function formatHistoryDate(value: string): string {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
  }

  async function copyOutput() {
    if (!plaintext) return;
    try {
      await navigator.clipboard.writeText(plaintext);
      copied = true;
      notice = 'Hasil disalin ke clipboard.';
      window.setTimeout(() => copied = false, 1800);
    } catch {
      error = 'Clipboard tidak dapat diakses. Pilih dan salin hasil secara manual.';
    }
  }

  function fillExample() {
    encrypted = EXAMPLE;
    plaintext = '';
    selectedDecryptHistoryId = '';
    error = '';
    notice = 'Contoh siap. Tekan Dekripsi untuk memprosesnya.';
  }

  function requestKey() {
    return typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  async function runGetlink() {
    if (getlinkBusy) return;
    getlinkError = '';
    getlinkNotice = '';
    getlinkCopied = false;
    const target = getlinkUrl.trim();
    if (!target) {
      getlinkError = 'Tempel URL terlebih dahulu.';
      return;
    }
    getlinkLog = '';
    getlinkBusy = true;
    const controller = new AbortController();
    getlinkController = controller;
    try {
      const response = await fetch('/api/v1/decrypt/getlink', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-Requested-With': 'tme3bot-web',
          'x-csrf-token': csrf()
        },
        body: JSON.stringify({ url: target }),
        signal: controller.signal
      });
      if (!response.ok) {
        let message = `Permintaan Getlink gagal (${response.status}).`;
        try {
          const payload = await response.json();
          if (payload?.error?.message) message = String(payload.error.message);
        } catch {
          // keep default status message
        }
        throw new Error(message);
      }
      if (response.body && typeof response.body.getReader === 'function') {
        const reader = response.body.getReader();
        const decoder = new TextDecoder('utf-8');
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          if (value) {
            getlinkLog += decoder.decode(value, { stream: true });
          }
        }
        getlinkLog += decoder.decode();
      } else {
        getlinkLog = await response.text();
      }
      getlinkNotice = 'Proses Getlink selesai.';
    } catch (cause) {
      if (cause instanceof Error && cause.name === 'AbortError') {
        getlinkNotice = 'Proses Getlink dibatalkan.';
      } else {
        getlinkError = cause instanceof Error ? cause.message : 'Gagal menjalankan Getlink.';
      }
    } finally {
      if (getlinkController === controller) {
        getlinkController = null;
      }
      getlinkBusy = false;
    }
  }

  function cancelGetlink() {
    getlinkController?.abort();
  }

  async function copyGetlinkOutput() {
    if (!getlinkFinalUrl) return;
    try {
      await navigator.clipboard.writeText(getlinkFinalUrl);
      getlinkCopied = true;
      getlinkNotice = 'URL tujuan disalin ke clipboard.';
      window.setTimeout(() => getlinkCopied = false, 1800);
    } catch {
      getlinkError = 'Clipboard tidak dapat diakses. Pilih dan salin hasil secara manual.';
    }
  }

  onMount(() => {
    const refresh = () => { void loadDecryptHistory(); };
    window.addEventListener('tme3:data-mutated', refresh);
    void loadDecryptHistory();
    return () => {
      getlinkController?.abort();
      window.removeEventListener('tme3:data-mutated', refresh);
    };
  });

  function clearAll() {
    encrypted = '';
    plaintext = '';
    selectedDecryptHistoryId = '';
    error = '';
    notice = '';
    copied = false;
  }
</script>

<svelte:head>
  <title>Dekripsi teks dan Getlink · tme3</title>
  <meta name="description" content="Dekripsi parameter Safelink di browser dan jalankan Getlink melalui proxy Gateway." />
</svelte:head>

<header class="flex flex-wrap items-end justify-between gap-4">
  <div>
    <p class="eyebrow">ALAT BROWSER</p>
    <h1 class="mt-2 text-3xl font-black tracking-tight sm:text-4xl">Dekripsi teks</h1>
    <p class="muted mt-2 max-w-2xl">Dekripsi teks Safelink dengan format yang kompatibel dengan script CryptoJS.</p>
  </div>
  <div class="page-icon"><KeyRound size={22}/></div>
</header>

<section class="card mt-7 p-4 sm:p-6" aria-labelledby="decrypt-title">
  <div class="flex flex-wrap items-start justify-between gap-3">
    <div>
      <h2 id="decrypt-title" class="font-extrabold">Teks terenkripsi</h2>
      <p class="muted mt-1 text-sm">Tempel nilai hex langsung atau URL Safelink; jika berupa URL, yang diproses hanya parameter <code>o</code>.</p>
    </div>
    <button class="button secondary" type="button" onclick={fillExample}><RotateCcw size={15}/>Isi contoh</button>
  </div>

  <label class="sr-only" for="encrypted-text">Teks terenkripsi</label>
  <textarea
    id="encrypted-text"
    class="field mt-4 min-h-40 resize-y font-mono text-sm leading-6"
    bind:value={encrypted}
    placeholder="Tempel teks terenkripsi di sini…"
    spellcheck="false"
    autocomplete="off"
    autocapitalize="off"
  ></textarea>

  <div class="mt-4 flex flex-wrap items-center gap-2">
    <button class="button" type="button" onclick={decrypt} disabled={decryptSaving}><KeyRound size={16}/>{decryptSaving ? 'Menyimpan…' : 'Dekripsi'}</button>
    <button class="button secondary" type="button" onclick={clearAll}><Trash2 size={15}/>Bersihkan</button>
  </div>

  {#if error}<p class="mt-4 rounded-xl border border-rose-300 bg-rose-50 p-3 text-sm text-rose-800 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200" role="alert">{error}</p>{/if}
  {#if notice}<p class="mt-4 flex items-center gap-2 text-sm text-emerald-700 dark:text-emerald-300" role="status"><Check size={16}/>{notice}</p>{/if}
</section>

<section class="card mt-5 p-4 sm:p-6" aria-labelledby="plaintext-title">
  <div class="flex flex-wrap items-start justify-between gap-3">
    <div>
      <h2 id="plaintext-title" class="font-extrabold">Hasil dekripsi</h2>
      <p class="muted mt-1 text-sm">Setiap hasil yang berhasil didekripsi akan disimpan terenkripsi dan dapat dibuka kembali dari riwayat.</p>
    </div>
    <button class="button secondary" type="button" onclick={copyOutput} disabled={!plaintext}><Clipboard size={15}/>{copied ? 'Tersalin' : 'Salin hasil'}</button>
  </div>

  {#if plaintextLink}
    <a
      class="mt-4 block break-all rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-4 font-mono text-sm leading-6 text-sky-700 underline decoration-sky-500/50 underline-offset-4 hover:text-sky-900 dark:text-sky-300 dark:hover:text-sky-100"
      href={plaintextLink}
      target="_blank"
      rel="noopener noreferrer"
    >{plaintext.trim()}</a>
  {:else}
    <label class="sr-only" for="decrypted-text">Hasil dekripsi</label>
    <textarea
      id="decrypted-text"
      class="field mt-4 min-h-48 resize-y font-mono text-sm leading-6"
      bind:value={plaintext}
      placeholder="Hasil dekripsi akan muncul di sini…"
      readonly
      spellcheck="false"
    ></textarea>
  {/if}
</section>

<section class="card mt-5 p-4 sm:p-6" aria-labelledby="decrypt-history-title">
  <div class="flex flex-wrap items-center justify-between gap-3">
    <div>
      <h2 id="decrypt-history-title" class="font-extrabold">Riwayat hasil dekripsi</h2>
      <p class="muted mt-1 text-sm">{decryptHistory.length} dari {decryptHistoryTotal} hasil tersimpan</p>
    </div>
    <button class="button secondary" type="button" onclick={() => loadDecryptHistory()} disabled={decryptHistoryLoading}>
      <RefreshCw size={15} class={decryptHistoryLoading ? 'animate-spin' : ''}/>Muat ulang
    </button>
  </div>
  {#if decryptHistoryError}<p class="mt-3 text-sm text-rose-700 dark:text-rose-300" role="alert">{decryptHistoryError}</p>{/if}
  {#if decryptHistory.length}
    <div class="mt-4 space-y-2">
      {#each decryptHistory as item (item.id)}
        <button
          class={`block w-full rounded-xl border p-3 text-left ${selectedDecryptHistoryId === item.id ? 'border-violet-400 bg-[var(--brand-soft)]/30' : 'border-[var(--line)] bg-[var(--surface-soft)]'}`}
          type="button"
          onclick={() => { plaintext = item.result; selectedDecryptHistoryId = item.id; error = ''; notice = 'Hasil dekripsi dimuat dari riwayat.'; copied = false; }}
          aria-label={`Tampilkan hasil dekripsi ${formatHistoryDate(item.created_at)}`}
        >
          <span class="muted block text-xs">{formatHistoryDate(item.created_at)}</span>
          <span class="mt-1 block truncate font-mono text-sm">{item.result}</span>
        </button>
      {/each}
    </div>
  {:else if decryptHistoryLoading}
    <p class="muted mt-4 text-sm" role="status">Memuat riwayat dekripsi…</p>
  {:else}
    <p class="muted mt-4 rounded-xl border border-dashed border-[var(--line)] p-4 text-center text-sm">Belum ada hasil dekripsi tersimpan.</p>
  {/if}
  {#if decryptHistoryPageCount > 1}
    <nav class="mt-4 flex flex-wrap items-center justify-center gap-2" aria-label="Navigasi halaman riwayat dekripsi">
      <button class="button secondary" type="button" onclick={() => loadDecryptHistory(decryptHistoryPage - 1)} disabled={decryptHistoryLoading || decryptHistoryPage <= 1} aria-label="Sebelumnya">
        <ChevronLeft size={15}/>Sebelumnya
      </button>
      {#each decryptHistoryPageTokens as token (`${token}`)}
        {#if typeof token === 'number'}
          <button
            class={token === decryptHistoryPage ? 'button' : 'button secondary'}
            type="button"
            onclick={() => loadDecryptHistory(token)}
            disabled={decryptHistoryLoading || token === decryptHistoryPage}
            aria-label={`Halaman ${token}`}
            aria-current={token === decryptHistoryPage ? 'page' : undefined}
          >{token}</button>
        {:else}
          <span class="muted px-1" aria-hidden="true">…</span>
        {/if}
      {/each}
      <button class="button secondary" type="button" onclick={() => loadDecryptHistory(decryptHistoryPage + 1)} disabled={decryptHistoryLoading || decryptHistoryPage >= decryptHistoryPageCount} aria-label="Berikutnya">
        Berikutnya<ChevronRight size={15}/>
      </button>
    </nav>
  {/if}
</section>

<p class="muted mt-4 flex items-start gap-2 text-xs leading-5"><ShieldCheck size={15} class="mt-0.5 shrink-0"/>Dekripsi dilakukan di browser. Saat berhasil, hasil teks dikirim melalui sesi login dan disimpan terenkripsi di database agar tersedia di riwayat; input terenkripsi tidak dikirim. Kunci mengikuti script contoh.</p>

<section class="card mt-7 p-4 sm:p-6" aria-labelledby="getlink-title">
  <div class="flex flex-wrap items-start justify-between gap-3">
    <div>
      <p class="eyebrow">GETLINK</p>
      <h2 id="getlink-title" class="mt-1 font-extrabold">Getlink</h2>
      <p class="muted mt-1 max-w-2xl text-sm">Teruskan URL ke layanan Getlink melalui Gateway dan tampilkan log prosesnya secara langsung.</p>
    </div>
  </div>

  <label class="mt-4 block text-sm font-bold" for="getlink-input">URL target</label>
  <textarea
    id="getlink-input"
    class="field mt-2 min-h-24 resize-y font-mono text-sm leading-6"
    bind:value={getlinkUrl}
    maxlength="4096"
    placeholder="https://..."
    spellcheck="false"
    autocomplete="off"
    autocapitalize="off"
  ></textarea>

  <div class="mt-3 flex flex-wrap items-center gap-2">
    <button class="button" type="button" onclick={runGetlink} disabled={getlinkBusy}>
      <Link size={16} class={getlinkBusy ? 'animate-pulse' : ''}/>{getlinkBusy ? 'Memproses…' : 'Jalankan Getlink'}
    </button>
    {#if getlinkBusy}
      <button class="button danger" type="button" onclick={cancelGetlink}><XCircle size={15}/>Batalkan</button>
    {/if}
    {#if plaintextLink}
      <button class="button secondary" type="button" onclick={() => { getlinkUrl = plaintextLink; }}>Pakai hasil dekripsi</button>
    {/if}
  </div>

  {#if getlinkError}<p class="mt-4 rounded-xl border border-rose-300 bg-rose-50 p-3 text-sm text-rose-800 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200" role="alert">{getlinkError}</p>{/if}
  {#if getlinkNotice}<p class="mt-4 flex items-center gap-2 text-sm text-emerald-700 dark:text-emerald-300" role="status"><Check size={16}/>{getlinkNotice}</p>{/if}

  <div class="mt-6 border-t border-[var(--line)] pt-5">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div><h3 class="font-extrabold">Hasil URL tujuan</h3><p class="muted mt-1 text-xs">Tautan terakhir yang terdeteksi dari log Getlink.</p></div>
      <button class="button secondary" type="button" onclick={copyGetlinkOutput} disabled={!getlinkFinalUrl}><Clipboard size={15}/>{getlinkCopied ? 'Tersalin' : 'Salin URL'}</button>
    </div>
    {#if getlinkFinalUrl}
      <a
        class="mt-3 block break-all rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-4 font-mono text-sm leading-6 text-sky-700 underline decoration-sky-500/50 underline-offset-4 hover:text-sky-900 dark:text-sky-300 dark:hover:text-sky-100"
        href={getlinkFinalUrl}
        target="_blank"
        rel="noopener noreferrer"
      >{getlinkFinalUrl}</a>
    {:else}
      <p class="muted mt-3 rounded-xl border border-dashed border-[var(--line)] p-4 text-sm">URL tujuan muncul jika terdeteksi di log Getlink.</p>
    {/if}
  </div>

  <div class="mt-6 border-t border-[var(--line)] pt-5">
    <h3 class="font-extrabold">Log Getlink</h3>
    {#if getlinkLog}
      <pre class="mt-3 max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-4 font-mono text-xs leading-6">{getlinkLog}</pre>
    {:else}
      <p class="muted mt-3 rounded-xl border border-dashed border-[var(--line)] p-4 text-sm">Log proses Getlink akan tampil di sini secara langsung.</p>
    {/if}
  </div>
</section>
