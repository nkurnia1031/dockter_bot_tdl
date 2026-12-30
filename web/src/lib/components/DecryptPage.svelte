<script lang="ts">
  import CryptoJS from 'crypto-js';
  import { onMount, untrack } from 'svelte';
  import { page } from '$app/state';
  import { Check, ChevronLeft, ChevronRight, Clipboard, Download, KeyRound, RotateCcw, ShieldCheck, Trash2, Link, RefreshCw, XCircle } from '@lucide/svelte';
  import { api } from '$lib/api';
  import { gatewayMode } from '$lib/gateway-mode.svelte';
  import {
    buildBatchQuickDownloadOpenOptions,
    collectBatchQuickDownloadTargets,
    getlinkQuickDownloadTarget,
    type GetlinkQuickDownloadTarget,
  } from '$lib/job-actions';
  import { quickDownload, type QuickDownloadResult } from '$lib/quick-download.svelte';

  let {
    embedded = false,
    prefillText = '',
    prefillMode = 'safelink',
    prefillSeq = 0,
    onJobSubmitted,
  }: {
    embedded?: boolean;
    prefillText?: string;
    prefillMode?: 'safelink' | 'getlink';
    prefillSeq?: number;
    onJobSubmitted?: (info?: { message?: string }) => void;
  } = $props();

  const PASSPHRASE = 'root';
  const EXAMPLE = 'a77894319ebfd94509a5db3c280d9aee30d8f20e48773993e3a07eda5632fcf4050a8da670fb4831a28b1f68f6cef20af063b32024485302';
  const DECRYPT_HISTORY_PAGE_SIZE = 5;
  const GETLINK_HISTORY_PAGE_SIZE = 5;
  type HistoryPageToken = number | `ellipsis-${number}-${number}`;
  interface DecryptHistoryItem {
    id: string;
    result: string;
    created_at: string;
  }
  interface GetlinkJobItem {
    id: string;
    status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled';
    target_url: string;
    final_url?: string | null;
    last_log_line?: string | null;
    error_message?: string | null;
    error_log?: string | null;
    created_at: string;
    updated_at: string;
    finished_at?: string | null;
    terabox_download?: {
      downloaded: boolean;
      status?: 'processing' | 'failed' | 'cancelled' | 'succeeded';
      label?: string;
      job_id?: string;
      file_names: string[];
      total_files: number;
    } | null;
    yandex_download?: {
      downloaded: boolean;
      status?: 'processing' | 'failed' | 'cancelled' | 'succeeded';
      label?: string;
      job_id?: string;
      file_names: string[];
      total_files: number;
    } | null;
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
  let getlinkSubmitting = $state(false);
  let getlinkError = $state('');
  let getlinkNotice = $state('');
  let getlinkActiveJobs = $state<GetlinkJobItem[]>([]);
  let getlinkHistory = $state<GetlinkJobItem[]>([]);
  let getlinkHistoryTotal = $state(0);
  let getlinkHistoryPage = $state(1);
  let getlinkHistoryLoading = $state(false);
  let getlinkHistoryError = $state('');
  let getlinkBusyJobIds = $state<string[]>([]);
  let getlinkCopiedJobId = $state('');
  let getlinkPollTimer: ReturnType<typeof setTimeout> | null = null;
  let teraboxStatusTimer: ReturnType<typeof setTimeout> | null = null;
  let pendingHistoryRefresh = false;
  let lastPrefillParam = '';
  let lastExternalPrefillSeq = 0;
  let unmounted = false;
  let teraboxQueuedNotice = $state<QuickDownloadResult | null>(null);

  $effect(() => {
    const seq = prefillSeq;
    if (!seq || seq === lastExternalPrefillSeq) return;
    lastExternalPrefillSeq = seq;
    const raw = untrack(() => prefillText).trim();
    const mode = untrack(() => prefillMode);
    if (!raw) return;
    if (mode === 'getlink') {
      getlinkUrl = raw;
    } else {
      encrypted = raw;
    }
  });

  $effect(() => {
    if (embedded) return;
    const rawParam = page.url?.searchParams?.get('url')?.trim() || '';
    if (!rawParam || rawParam === lastPrefillParam) return;
    const clean = httpLink(rawParam);
    if (!clean) return;
    lastPrefillParam = rawParam;
    getlinkUrl = clean;
  });

  const plaintextLink = $derived(httpLink(plaintext));
  const decryptHistoryPageCount = $derived(
    Math.max(1, Math.ceil(decryptHistoryTotal / DECRYPT_HISTORY_PAGE_SIZE))
  );
  const decryptHistoryPageTokens = $derived(
    getHistoryPageTokens(decryptHistoryPage, decryptHistoryPageCount)
  );
  const getlinkHistoryPageCount = $derived(
    Math.max(1, Math.ceil(getlinkHistoryTotal / GETLINK_HISTORY_PAGE_SIZE))
  );
  const getlinkHistoryPageTokens = $derived(
    getHistoryPageTokens(getlinkHistoryPage, getlinkHistoryPageCount)
  );

  function httpLink(value: string): string {
    const candidate = value
      .trim()
      .replace(/[\u2026]+$/g, '')
      .replace(/(?:%e2%80%a6)+$/i, '');
    if (!candidate) return '';
    try {
      const url = new URL(candidate);
      if (!['http:', 'https:'].includes(url.protocol) || !url.hostname || url.username || url.password) return '';
      return url.href;
    } catch {
      return '';
    }
  }

  let selectedGetlinkTargetsById = $state<Record<string, GetlinkQuickDownloadTarget>>({});

  const pageDownloadableGetlinks = $derived(
    getlinkHistory.flatMap((item) => {
      if (item.status !== 'succeeded') return [];
      const target = getlinkQuickDownloadTarget(item.final_url);
      return target ? [{ id: item.id, target }] : [];
    })
  );

  const selectedGetlinkTargets = $derived(
    collectBatchQuickDownloadTargets(Object.values(selectedGetlinkTargetsById))
  );

  const allPageGetlinksSelected = $derived(
    pageDownloadableGetlinks.length > 0 &&
      pageDownloadableGetlinks.every((entry) => Boolean(selectedGetlinkTargetsById[entry.id]))
  );

  function toggleGetlinkSelection(id: string, target: GetlinkQuickDownloadTarget) {
    if (selectedGetlinkTargetsById[id]) {
      const next = { ...selectedGetlinkTargetsById };
      delete next[id];
      selectedGetlinkTargetsById = next;
    } else {
      selectedGetlinkTargetsById = { ...selectedGetlinkTargetsById, [id]: target };
    }
  }

  function togglePageGetlinkSelection() {
    if (!pageDownloadableGetlinks.length) return;
    if (allPageGetlinksSelected) {
      const next = { ...selectedGetlinkTargetsById };
      for (const entry of pageDownloadableGetlinks) {
        delete next[entry.id];
      }
      selectedGetlinkTargetsById = next;
      return;
    }
    const next = { ...selectedGetlinkTargetsById };
    for (const entry of pageDownloadableGetlinks) {
      next[entry.id] = entry.target;
    }
    selectedGetlinkTargetsById = next;
  }

  function clearGetlinkSelection() {
    selectedGetlinkTargetsById = {};
  }

  function openQuickDownloadTarget(target: GetlinkQuickDownloadTarget) {
    quickDownload.open({
      url: target.url,
      provider: target.provider,
      autoInspect: true,
      onQueued: (result) => {
        teraboxQueuedNotice = result;
        void loadGetlinkHistory(getlinkHistoryPage);
      },
    });
  }

  function openBatchQuickDownload() {
    const options = buildBatchQuickDownloadOpenOptions(selectedGetlinkTargets, (result) => {
      teraboxQueuedNotice = result;
      clearGetlinkSelection();
      void loadGetlinkHistory(getlinkHistoryPage);
    });
    if (!options) return;
    quickDownload.open(options);
  }

  function teraboxStatusInfo(info: GetlinkJobItem['terabox_download']): { label: string; className: string } | null {
    if (!info) return null;
    const st = info.status || (info.downloaded ? 'succeeded' : undefined);
    if (st === 'processing') {
      return {
        label: info.label || 'Memproses',
        className: 'rounded-full bg-sky-100 px-2 py-0.5 text-[11px] font-semibold text-sky-800 dark:bg-sky-950 dark:text-sky-200',
      };
    }
    if (st === 'failed') {
      return {
        label: info.label || 'Gagal',
        className: 'rounded-full bg-rose-100 px-2 py-0.5 text-[11px] font-semibold text-rose-800 dark:bg-rose-950 dark:text-rose-200',
      };
    }
    if (st === 'cancelled') {
      return {
        label: info.label || 'Dibatalkan',
        className: 'rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-semibold text-amber-800 dark:bg-amber-950 dark:text-amber-200',
      };
    }
    if (st === 'succeeded' || info.downloaded) {
      return {
        label: info.label || 'Sudah diunduh',
        className: 'rounded-full bg-emerald-100 px-2 py-0.5 text-[11px] font-semibold text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200',
      };
    }
    return null;
  }

  function clearTeraboxStatusPoll() {
    if (teraboxStatusTimer !== null) {
      clearTimeout(teraboxStatusTimer);
      teraboxStatusTimer = null;
    }
  }

  function scheduleTeraboxStatusPoll() {
    clearTeraboxStatusPoll();
    if (unmounted) return;
    const hasProcessing = getlinkHistory.some(
      (item) => item.terabox_download?.status === 'processing' || item.yandex_download?.status === 'processing'
    );
    if (!hasProcessing) return;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
    teraboxStatusTimer = setTimeout(() => {
      teraboxStatusTimer = null;
      void loadGetlinkHistory(getlinkHistoryPage);
    }, 3000);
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

  function getHistoryPageTokens(currentPage: number, pageCount: number): HistoryPageToken[] {
    const pages = new Set<number>([1, pageCount]);
    for (let page = currentPage - 1; page <= currentPage + 1; page += 1) {
      if (page >= 1 && page <= pageCount) pages.add(page);
    }
    const sortedPages = [...pages].sort((left, right) => left - right);
    const tokens: HistoryPageToken[] = [];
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

  function getlinkStatusLabel(status: GetlinkJobItem['status']): string {
    if (status === 'queued') return 'Antre';
    if (status === 'running') return 'Berjalan';
    if (status === 'succeeded') return 'Selesai';
    if (status === 'cancelled') return 'Dibatalkan';
    return 'Gagal';
  }

  function getlinkStatusBadgeClass(status: GetlinkJobItem['status']): string {
    if (status === 'running') return 'badge running';
    if (status === 'queued') return 'badge queued';
    if (status === 'succeeded') return 'badge done';
    return 'badge failed';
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

  function clearGetlinkPoll() {
    if (getlinkPollTimer !== null) {
      clearTimeout(getlinkPollTimer);
      getlinkPollTimer = null;
    }
  }

  function scheduleGetlinkPoll() {
    clearGetlinkPoll();
    if (unmounted || !getlinkActiveJobs.length) return;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
    getlinkPollTimer = setTimeout(() => {
      getlinkPollTimer = null;
      void pollGetlinkActiveJobs();
    }, 2000);
  }

  async function loadGetlinkActiveJobs(): Promise<void> {
    const previousIds = new Set(getlinkActiveJobs.map((item) => item.id));
    try {
      const result = await api<{
        items?: GetlinkJobItem[];
        total?: number;
        active_count?: number;
      }>('/decrypt/getlink/jobs?scope=active&limit=50&offset=0');
      const nextActive = result.items || [];
      const nextIds = new Set(nextActive.map((item) => item.id));
      const finishedCount = [...previousIds].filter((id) => !nextIds.has(id)).length;
      getlinkActiveJobs = nextActive;
      if (finishedCount > 0) {
        void loadGetlinkHistory(1);
      }
      scheduleGetlinkPoll();
    } catch {
      // Keep existing active list if transient poll fails
      scheduleGetlinkPoll();
    }
  }

  async function pollGetlinkActiveJobs(): Promise<void> {
    if (unmounted) return;
    await loadGetlinkActiveJobs();
  }

  async function loadGetlinkHistory(page = getlinkHistoryPage): Promise<void> {
    if (getlinkHistoryLoading) {
      pendingHistoryRefresh = true;
      return;
    }
    const targetPage = Math.max(1, Math.floor(page));
    const offset = (targetPage - 1) * GETLINK_HISTORY_PAGE_SIZE;
    getlinkHistoryLoading = true;
    pendingHistoryRefresh = false;
    try {
      const result = await api<{
        items?: GetlinkJobItem[];
        total?: number;
        active_count?: number;
      }>(`/decrypt/getlink/jobs?scope=history&limit=${GETLINK_HISTORY_PAGE_SIZE}&offset=${offset}`);
      if (unmounted) return;
      getlinkHistory = result.items || [];
      getlinkHistoryTotal = Number(result.total || 0);
      getlinkHistoryPage = Math.min(
        targetPage,
        Math.max(1, Math.ceil(getlinkHistoryTotal / GETLINK_HISTORY_PAGE_SIZE))
      );
      getlinkHistoryError = '';
      if (Number(result.active_count || 0) > 0 && getlinkActiveJobs.length === 0) {
        void loadGetlinkActiveJobs();
      }
    } catch (cause) {
      if (unmounted) return;
      getlinkHistoryError = cause instanceof Error ? cause.message : 'Riwayat Getlink tidak dapat dimuat.';
    } finally {
      getlinkHistoryLoading = false;
      if (!unmounted) {
        scheduleTeraboxStatusPoll();
        if (pendingHistoryRefresh) {
          pendingHistoryRefresh = false;
          void loadGetlinkHistory(getlinkHistoryPage);
        }
      }
    }
  }

  async function runGetlink() {
    if (getlinkSubmitting) return;
    getlinkError = '';
    getlinkNotice = '';
    const urls = getlinkUrl
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    if (!urls.length) {
      getlinkError = 'Tempel minimal satu URL terlebih dahulu.';
      return;
    }
    getlinkSubmitting = true;
    try {
      const result = await api<{ items?: GetlinkJobItem[] }>('/decrypt/getlink/jobs', {
        method: 'POST',
        body: JSON.stringify({ urls })
      });
      const created = result.items || [];
      getlinkUrl = '';
      getlinkNotice = created.length > 1
        ? `${created.length} job Getlink ditambahkan ke antrean latar belakang.`
        : 'Job Getlink ditambahkan ke antrean latar belakang.';
      if (created.length) {
        const existingIds = new Set(getlinkActiveJobs.map((item) => item.id));
        const fresh = created.filter((item) => !existingIds.has(item.id));
        getlinkActiveJobs = [...getlinkActiveJobs, ...fresh];
      }
      if (embedded && onJobSubmitted) {
        onJobSubmitted({ message: getlinkNotice });
        return;
      }
      await loadGetlinkActiveJobs();
      await loadGetlinkHistory(1);
    } catch (cause) {
      getlinkError = cause instanceof Error ? cause.message : 'Gagal menjalankan Getlink.';
    } finally {
      getlinkSubmitting = false;
    }
  }

  async function cancelGetlinkJob(jobId: string) {
    if (getlinkBusyJobIds.includes(jobId)) return;
    getlinkBusyJobIds = [...getlinkBusyJobIds, jobId];
    getlinkError = '';
    try {
      await api(`/decrypt/getlink/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' });
      getlinkNotice = 'Job Getlink dibatalkan.';
      await loadGetlinkActiveJobs();
      await loadGetlinkHistory(1);
    } catch (cause) {
      getlinkError = cause instanceof Error ? cause.message : 'Gagal membatalkan job Getlink.';
    } finally {
      getlinkBusyJobIds = getlinkBusyJobIds.filter((id) => id !== jobId);
    }
  }

  async function retryGetlinkJob(jobId: string) {
    if (getlinkBusyJobIds.includes(jobId)) return;
    getlinkBusyJobIds = [...getlinkBusyJobIds, jobId];
    getlinkError = '';
    try {
      await api(`/decrypt/getlink/jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST' });
      getlinkNotice = 'Job Getlink dimasukkan kembali ke antrean.';
      await loadGetlinkActiveJobs();
      await loadGetlinkHistory(1);
    } catch (cause) {
      getlinkError = cause instanceof Error ? cause.message : 'Gagal mencoba ulang job Getlink.';
    } finally {
      getlinkBusyJobIds = getlinkBusyJobIds.filter((id) => id !== jobId);
    }
  }

  async function retryShareDownloadJob(getlinkItemId: string, downloadJobId: string) {
    if (!downloadJobId || getlinkBusyJobIds.includes(getlinkItemId)) return;
    getlinkBusyJobIds = [...getlinkBusyJobIds, getlinkItemId];
    getlinkError = '';
    getlinkNotice = '';
    try {
      await api(`/pikpak/jobs/${encodeURIComponent(downloadJobId)}/retry`, { method: 'POST' });
      getlinkNotice = 'Job unduhan dimasukkan kembali ke antrean.';
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('tme3:jobs-changed'));
      }
      await loadGetlinkHistory(getlinkHistoryPage);
    } catch (cause) {
      getlinkError = cause instanceof Error ? cause.message : 'Gagal mencoba ulang job unduhan.';
    } finally {
      getlinkBusyJobIds = getlinkBusyJobIds.filter((id) => id !== getlinkItemId);
    }
  }

  async function copyGetlinkFinalUrl(jobId: string, url: string) {
    if (!url) return;
    try {
      await navigator.clipboard.writeText(url);
      getlinkCopiedJobId = jobId;
      getlinkNotice = 'URL tujuan disalin ke clipboard.';
      window.setTimeout(() => {
        if (getlinkCopiedJobId === jobId) getlinkCopiedJobId = '';
      }, 1800);
    } catch {
      getlinkError = 'Clipboard tidak dapat diakses. Pilih dan salin hasil secara manual.';
    }
  }

  function appendPlaintextLinkToGetlink() {
    if (!plaintextLink) return;
    const current = getlinkUrl.trim();
    getlinkUrl = current ? `${current}\n${plaintextLink}` : plaintextLink;
  }

  onMount(() => {
    unmounted = false;
    const refresh = () => {
      void loadDecryptHistory();
      if (!embedded) {
        void loadGetlinkActiveJobs();
        void loadGetlinkHistory();
      }
    };
    const refreshTeraboxHistory = () => {
      if (!embedded) void loadGetlinkHistory(getlinkHistoryPage);
    };
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        if (!embedded && getlinkActiveJobs.length > 0) void loadGetlinkActiveJobs();
        if (!embedded && getlinkHistory.some((item) => item.terabox_download?.status === 'processing')) {
          void loadGetlinkHistory(getlinkHistoryPage);
        }
      } else if (document.visibilityState === 'hidden') {
        clearGetlinkPoll();
        clearTeraboxStatusPoll();
      }
    };
    window.addEventListener('tme3:data-mutated', refresh);
    window.addEventListener('tme3:jobs-changed', refreshTeraboxHistory);
    window.addEventListener('tme3:job-finished', refreshTeraboxHistory);
    document.addEventListener('visibilitychange', onVisibilityChange);
    void loadDecryptHistory();
    if (!embedded) {
      void loadGetlinkActiveJobs();
      void loadGetlinkHistory();
    }
    return () => {
      unmounted = true;
      clearGetlinkPoll();
      clearTeraboxStatusPoll();
      window.removeEventListener('tme3:data-mutated', refresh);
      window.removeEventListener('tme3:jobs-changed', refreshTeraboxHistory);
      window.removeEventListener('tme3:job-finished', refreshTeraboxHistory);
      document.removeEventListener('visibilitychange', onVisibilityChange);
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
  {#if !embedded}
    <title>Dekripsi teks dan Getlink · tme3</title>
    <meta name="description" content="Dekripsi parameter Safelink di browser dan jalankan Getlink melalui proxy Gateway." />
  {/if}
</svelte:head>

{#if !embedded}
  <header class="flex flex-wrap items-end justify-between gap-4">
    <div>
      <p class="eyebrow">ALAT BROWSER</p>
      <h1 class="mt-2 text-3xl font-black tracking-tight sm:text-4xl">Dekripsi teks</h1>
      <p class="muted mt-2 max-w-2xl">Dekripsi teks Safelink dengan format yang kompatibel dengan script CryptoJS dan jalankan Getlink di latar belakang.</p>
    </div>
    <div class="page-icon"><KeyRound size={22}/></div>
  </header>
{/if}

<div class={`${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden lg:grid-rows-[minmax(0,1fr)]' : 'mt-5'} grid gap-3 md:grid-cols-[1.05fr_.95fr]`}>
  <section class="card flex min-h-0 flex-col gap-2 overflow-y-auto p-3" aria-labelledby="decrypt-title">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h2 id="decrypt-title" class="text-sm font-extrabold">Safelink Dekripsi</h2>
      <div class="flex flex-wrap items-center gap-1.5">
        <button class="button secondary !min-h-0 !px-2 !py-1 text-xs" type="button" onclick={fillExample}><RotateCcw size={13}/>Isi contoh</button>
        <button class="button secondary !min-h-0 !px-2 !py-1 text-xs" type="button" onclick={clearAll}><Trash2 size={13}/>Bersihkan</button>
        <button class="button !min-h-0 !px-2.5 !py-1 text-xs" type="button" onclick={decrypt} disabled={decryptSaving}><KeyRound size={13}/>{decryptSaving ? 'Menyimpan…' : 'Dekripsi'}</button>
      </div>
    </div>
    <p class="muted text-[11px]">Tempel nilai hex langsung atau URL Safelink; jika berupa URL, yang diproses hanya parameter <code>o</code>.</p>

    <label class="sr-only" for="encrypted-text">Teks terenkripsi</label>
    <textarea
      id="encrypted-text"
      class="field h-24 min-h-[84px] shrink-0 resize-none !px-2.5 !py-2 font-mono text-xs leading-5"
      bind:value={encrypted}
      placeholder="Tempel teks terenkripsi di sini…"
      spellcheck="false"
      autocomplete="off"
      autocapitalize="off"
    ></textarea>

    {#if error}<p class="rounded-lg border border-rose-300 bg-rose-50 px-2.5 py-1.5 text-xs text-rose-800 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200" role="alert">{error}</p>{/if}
    {#if notice}<p class="flex items-center gap-1.5 text-xs text-emerald-700 dark:text-emerald-300" role="status"><Check size={14}/>{notice}</p>{/if}

    <div class="flex min-h-0 flex-1 flex-col gap-1.5 border-t border-[var(--line)] pt-2" aria-labelledby="plaintext-title">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h3 id="plaintext-title" class="text-xs font-extrabold">Hasil dekripsi</h3>
        <button class="button secondary !min-h-0 !px-2 !py-1 text-xs" type="button" onclick={copyOutput} disabled={!plaintext}><Clipboard size={13}/>{copied ? 'Tersalin' : 'Salin hasil'}</button>
      </div>

      {#if plaintextLink}
        <a
          class="block min-h-[84px] flex-1 overflow-y-auto break-all rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] p-2.5 font-mono text-xs leading-5 text-sky-700 underline decoration-sky-500/50 underline-offset-4 hover:text-sky-900 dark:text-sky-300 dark:hover:text-sky-100"
          href={plaintextLink}
          target="_blank"
          rel="noopener noreferrer"
        >{plaintext.trim()}</a>
      {:else}
        <label class="sr-only" for="decrypted-text">Hasil dekripsi</label>
        <textarea
          id="decrypted-text"
          class="field h-24 min-h-[84px] flex-1 resize-none !px-2.5 !py-2 font-mono text-xs leading-5"
          bind:value={plaintext}
          placeholder="Hasil dekripsi akan muncul di sini…"
          readonly
          spellcheck="false"
        ></textarea>
      {/if}
    </div>

    <details class="shrink-0 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 px-2.5 py-2">
      <summary class="flex cursor-pointer items-center justify-between gap-2 text-xs font-bold select-none">
        <span id="decrypt-history-title">Riwayat hasil dekripsi <span class="muted font-normal">({decryptHistory.length}/{decryptHistoryTotal})</span></span>
      </summary>
      <div class="mt-2 space-y-2 border-t border-[var(--line)] pt-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <p class="muted text-[11px]">{decryptHistory.length} dari {decryptHistoryTotal} hasil tersimpan</p>
          <button class="button secondary !min-h-0 !px-2 !py-1 text-[11px]" type="button" onclick={() => loadDecryptHistory()} disabled={decryptHistoryLoading}>
            <RefreshCw size={12} class={decryptHistoryLoading ? 'animate-spin' : ''}/>Muat ulang
          </button>
        </div>
        {#if decryptHistoryError}<p class="text-xs text-rose-700 dark:text-rose-300" role="alert">{decryptHistoryError}</p>{/if}
        {#if decryptHistory.length}
          <div class="max-h-60 space-y-1.5 overflow-y-auto pr-0.5">
            {#each decryptHistory as item (item.id)}
              <button
                class={`block w-full rounded-lg border px-2.5 py-1.5 text-left ${selectedDecryptHistoryId === item.id ? 'border-violet-400 bg-[var(--brand-soft)]/30' : 'border-[var(--line)] bg-[var(--panel-strong)]'}`}
                type="button"
                onclick={() => { plaintext = item.result; selectedDecryptHistoryId = item.id; error = ''; notice = 'Hasil dekripsi dimuat dari riwayat.'; copied = false; }}
                aria-label={`Tampilkan hasil dekripsi ${formatHistoryDate(item.created_at)}`}
              >
                <span class="muted block text-[10px]">{formatHistoryDate(item.created_at)}</span>
                <span class="mt-0.5 block truncate font-mono text-xs">{item.result}</span>
              </button>
            {/each}
          </div>
        {:else if decryptHistoryLoading}
          <p class="muted text-xs" role="status">Memuat riwayat dekripsi…</p>
        {:else}
          <p class="muted rounded-lg border border-dashed border-[var(--line)] p-2.5 text-center text-xs">Belum ada hasil dekripsi tersimpan.</p>
        {/if}
        {#if decryptHistoryPageCount > 1}
          <nav class="flex flex-wrap items-center justify-center gap-1" aria-label="Navigasi halaman riwayat dekripsi">
            <button class="button secondary !min-h-0 !px-2 !py-1 text-[11px]" type="button" onclick={() => loadDecryptHistory(decryptHistoryPage - 1)} disabled={decryptHistoryLoading || decryptHistoryPage <= 1} aria-label="Sebelumnya">
              <ChevronLeft size={13}/>Sebelumnya
            </button>
            {#each decryptHistoryPageTokens as token (`${token}`)}
              {#if typeof token === 'number'}
                <button
                  class={`${token === decryptHistoryPage ? 'button' : 'button secondary'} !min-h-0 !px-2 !py-1 text-[11px]`}
                  type="button"
                  onclick={() => loadDecryptHistory(token)}
                  disabled={decryptHistoryLoading || token === decryptHistoryPage}
                  aria-label={`Halaman ${token}`}
                  aria-current={token === decryptHistoryPage ? 'page' : undefined}
                >{token}</button>
              {:else}
                <span class="muted px-1 text-xs" aria-hidden="true">…</span>
              {/if}
            {/each}
            <button class="button secondary !min-h-0 !px-2 !py-1 text-[11px]" type="button" onclick={() => loadDecryptHistory(decryptHistoryPage + 1)} disabled={decryptHistoryLoading || decryptHistoryPage >= decryptHistoryPageCount} aria-label="Berikutnya">
              Berikutnya<ChevronRight size={13}/>
            </button>
          </nav>
        {/if}
      </div>
    </details>

    <p class="muted flex items-start gap-1.5 text-[11px] leading-4"><ShieldCheck size={13} class="mt-0.5 shrink-0"/>Dekripsi di browser; hasil tersimpan terenkripsi di riwayat, input terenkripsi tidak dikirim.</p>
  </section>

  <section class="card flex min-h-0 flex-col gap-2 overflow-y-auto p-3" aria-labelledby="getlink-title">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 id="getlink-title" class="text-sm font-extrabold">Getlink</h2>
        <p class="muted text-[11px]">Jalankan satu atau banyak URL di latar belakang Gateway secara paralel.</p>
      </div>
      {#if !embedded}
        <button class="button secondary !min-h-0 !px-2 !py-1 text-xs" type="button" onclick={() => { void loadGetlinkActiveJobs(); void loadGetlinkHistory(); }} disabled={getlinkHistoryLoading}>
          <RefreshCw size={13} class={getlinkHistoryLoading ? 'animate-spin' : ''}/>Muat ulang Getlink
        </button>
      {/if}
    </div>

    <div class="flex min-h-0 flex-1 flex-col gap-1">
      <div class="flex items-baseline justify-between gap-2">
        <label class="text-xs font-bold" for="getlink-input">URL target</label>
        <span class="muted text-[11px]">Satu URL per baris</span>
      </div>
      <textarea
        id="getlink-input"
        class="field min-h-[110px] flex-1 resize-none !px-2.5 !py-2 font-mono text-xs leading-5"
        bind:value={getlinkUrl}
        placeholder="https://...&#10;https://..."
        spellcheck="false"
        autocomplete="off"
        autocapitalize="off"
      ></textarea>
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <button class="button !min-h-0 !px-3 !py-1.5 text-xs" type="button" onclick={runGetlink} disabled={getlinkSubmitting}>
        <Link size={14} class={getlinkSubmitting ? 'animate-pulse' : ''}/>{getlinkSubmitting ? 'Mengirim…' : 'Jalankan Getlink'}
      </button>
      {#if plaintextLink}
        <button class="button secondary !min-h-0 !px-2.5 !py-1.5 text-xs" type="button" onclick={appendPlaintextLinkToGetlink}>Pakai hasil dekripsi</button>
      {/if}
    </div>

    {#if getlinkError}<p class="rounded-lg border border-rose-300 bg-rose-50 px-2.5 py-1.5 text-xs text-rose-800 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200" role="alert">{getlinkError}</p>{/if}
    {#if getlinkNotice}<p class="flex items-center gap-1.5 text-xs text-emerald-700 dark:text-emerald-300" role="status"><Check size={14}/>{getlinkNotice}</p>{/if}
    {#if teraboxQueuedNotice}
      <div
        role="status"
        class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-emerald-300 bg-emerald-50 px-2.5 py-1.5 text-xs text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/70 dark:text-emerald-200"
      >
        <span>
          Antrean unduhan TeraBox <b>{teraboxQueuedNotice.count} item</b> dikirim ke worker
          <b>{teraboxQueuedNotice.worker}</b> → <code class="font-mono">{teraboxQueuedNotice.directory}</code>.
        </span>
        <a href="/pikpak/" class="button secondary shrink-0 !min-h-0 !px-2 !py-1 text-[11px]">Lihat Unduhan Worker</a>
      </div>
    {/if}
  </section>
</div>

{#if !embedded}
  <section class="card mt-5 p-4 sm:p-5">
    <div>
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h3 class="font-extrabold">Job Getlink aktif</h3>
        <span class="muted text-xs">{getlinkActiveJobs.length} aktif</span>
      </div>
      {#if getlinkActiveJobs.length}
        <div class="mt-3 space-y-2.5">
          {#each getlinkActiveJobs as job (job.id)}
            <article class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3" aria-label={`Job Getlink aktif ${job.target_url}`}>
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex min-w-0 flex-1 items-center gap-2">
                  <span class={getlinkStatusBadgeClass(job.status)}>{getlinkStatusLabel(job.status)}</span>
                  <span class="truncate font-mono text-xs" title={job.target_url}>{job.target_url}</span>
                </div>
                <button
                  class="button danger shrink-0 !px-2.5 !py-1 text-xs"
                  type="button"
                  onclick={() => void cancelGetlinkJob(job.id)}
                  disabled={getlinkBusyJobIds.includes(job.id)}
                >
                  <XCircle size={14}/>Batalkan
                </button>
              </div>
              <p class="muted mt-2 truncate rounded-lg border border-[var(--line)] bg-[var(--panel-strong)] px-2.5 py-1.5 font-mono text-xs" title={job.last_log_line || ''}>
                {job.last_log_line || 'Menunggu output…'}
              </p>
            </article>
          {/each}
        </div>
      {:else}
        <p class="muted mt-3 rounded-xl border border-dashed border-[var(--line)] p-4 text-center text-sm">Tidak ada job Getlink yang sedang berjalan.</p>
      {/if}
    </div>

    <div class="mt-6 border-t border-[var(--line)] pt-5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 class="font-extrabold">Riwayat Getlink</h3>
          <p class="muted mt-0.5 text-xs">{getlinkHistory.length} dari {getlinkHistoryTotal} riwayat tersimpan</p>
        </div>
        {#if pageDownloadableGetlinks.length > 0 || selectedGetlinkTargets.length > 0}
          <div class="flex flex-wrap items-center gap-1.5">
            {#if pageDownloadableGetlinks.length > 0}
              <label class="flex cursor-pointer items-center gap-1.5 rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] px-2.5 py-1 text-xs font-semibold">
                <input
                  type="checkbox"
                  aria-label="Pilih semua hasil Getlink halaman ini"
                  checked={allPageGetlinksSelected}
                  onchange={togglePageGetlinkSelection}
                />
                <span>Pilih halaman ({pageDownloadableGetlinks.length})</span>
              </label>
            {/if}
            {#if selectedGetlinkTargets.length > 0}
              <button
                type="button"
                class="button !min-h-0 !px-2.5 !py-1 text-xs"
                onclick={openBatchQuickDownload}
              >
                <Download size={13}/>Download Batch ({selectedGetlinkTargets.length})
              </button>
              <button
                type="button"
                class="button secondary !min-h-0 !px-2 !py-1 text-xs"
                onclick={clearGetlinkSelection}
              >
                Bersihkan
              </button>
            {/if}
          </div>
        {/if}
      </div>
      {#if getlinkHistoryError}<p class="mt-3 text-sm text-rose-700 dark:text-rose-300" role="alert">{getlinkHistoryError}</p>{/if}
      {#if getlinkHistory.length}
        <div class="mt-3 space-y-2.5">
          {#each getlinkHistory as item (item.id)}
            {@const shareDownload = item.terabox_download || item.yandex_download}
            {@const tbBadge = teraboxStatusInfo(shareDownload)}
            {@const downloadTarget = item.status === 'succeeded' ? getlinkQuickDownloadTarget(item.final_url) : null}
            <article class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex min-w-0 flex-1 flex-wrap items-center gap-2">
                  {#if downloadTarget}
                    <input
                      type="checkbox"
                      aria-label={`Pilih hasil Getlink ${downloadTarget.url}`}
                      checked={Boolean(selectedGetlinkTargetsById[item.id])}
                      onchange={() => toggleGetlinkSelection(item.id, downloadTarget)}
                    />
                  {/if}
                  <span class={getlinkStatusBadgeClass(item.status)}>{getlinkStatusLabel(item.status)}</span>
                  {#if tbBadge}
                    <span class={tbBadge.className}>{tbBadge.label}</span>
                  {/if}
                  <span class="muted text-xs">{formatHistoryDate(item.finished_at || item.updated_at)}</span>
                </div>
                <div class="flex flex-wrap items-center gap-1.5">
                  {#if downloadTarget}
                    <button
                      class="button !px-2.5 !py-1 text-xs"
                      type="button"
                      onclick={() => openQuickDownloadTarget(downloadTarget)}
                    >
                      <Download size={13}/>{(downloadTarget.provider === 'terabox' && item.terabox_download?.downloaded) || (downloadTarget.provider === 'yandex' && item.yandex_download?.downloaded) ? 'Download ulang' : 'Download'}
                    </button>
                  {/if}
                  {#if item.status === 'succeeded' && shareDownload?.status === 'failed' && shareDownload.job_id}
                    <button
                      class="button secondary !px-2.5 !py-1 text-xs"
                      type="button"
                      onclick={() => void retryShareDownloadJob(item.id, shareDownload.job_id || '')}
                      disabled={getlinkBusyJobIds.includes(item.id)}
                    >
                      <RotateCcw size={13}/>Retry
                    </button>
                  {/if}
                  {#if item.status === 'succeeded' && item.final_url}
                    <button
                      class="button secondary !px-2.5 !py-1 text-xs"
                      type="button"
                      onclick={() => void copyGetlinkFinalUrl(item.id, httpLink(item.final_url || '') || item.final_url || '')}
                    >
                      <Clipboard size={13}/>{getlinkCopiedJobId === item.id ? 'Tersalin' : 'Salin URL'}
                    </button>
                  {/if}
                  {#if item.status === 'failed' || item.status === 'cancelled'}
                    <button
                      class="button secondary !px-2.5 !py-1 text-xs"
                      type="button"
                      onclick={() => void retryGetlinkJob(item.id)}
                      disabled={getlinkBusyJobIds.includes(item.id)}
                    >
                      <RotateCcw size={13}/>Coba lagi
                    </button>
                  {/if}
                </div>
              </div>
              <p class="muted mt-1.5 truncate font-mono text-xs" title={item.target_url}>Sumber: {item.target_url}</p>
              {#if item.status === 'succeeded' && item.final_url && httpLink(item.final_url)}
                <a
                  class="mt-2 block break-all rounded-lg border border-[var(--line)] bg-[var(--panel-strong)] p-2.5 font-mono text-xs leading-5 text-sky-700 underline decoration-sky-500/50 underline-offset-4 hover:text-sky-900 dark:text-sky-300 dark:hover:text-sky-100"
                  href={httpLink(item.final_url)}
                  target="_blank"
                  rel="noopener noreferrer"
                >{httpLink(item.final_url)}</a>
                {#if shareDownload?.downloaded && shareDownload.file_names?.length}
                  {@const names = shareDownload.file_names}
                  {@const preview = names.slice(0, 2).join(', ')}
                  {@const remaining = Math.max(0, (shareDownload.total_files || names.length) - 2)}
                  <p
                    class="muted mt-1.5 truncate text-xs"
                    title={names.join('\n')}
                  >
                    File diunduh: {preview}{remaining > 0 ? ` (+${remaining} lainnya)` : ''}
                  </p>
                {/if}
              {:else if item.error_message}
                <p class="mt-2 rounded-lg border border-rose-300/80 bg-rose-50/70 p-2 text-xs text-rose-800 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-200">{item.error_message}</p>
              {/if}
              {#if (item.status === 'failed' || item.status === 'cancelled') && item.error_log && $gatewayMode !== 'lite'}
                <details class="mt-2 rounded-lg border border-[var(--line)] bg-[var(--panel-strong)] p-2">
                  <summary class="muted cursor-pointer text-xs font-bold">Cuplikan Log Error</summary>
                  <pre class="mt-2 max-h-48 overflow-auto whitespace-pre-wrap break-words font-mono text-xs leading-5">{item.error_log}</pre>
                </details>
              {/if}
            </article>
          {/each}
        </div>
      {:else if getlinkHistoryLoading}
        <p class="muted mt-3 text-sm" role="status">Memuat riwayat Getlink…</p>
      {:else}
        <p class="muted mt-3 rounded-xl border border-dashed border-[var(--line)] p-4 text-center text-sm">Belum ada riwayat Getlink tersimpan.</p>
      {/if}
      {#if getlinkHistoryPageCount > 1}
        <nav class="mt-4 flex flex-wrap items-center justify-center gap-2" aria-label="Navigasi halaman riwayat Getlink">
          <button class="button secondary" type="button" onclick={() => void loadGetlinkHistory(getlinkHistoryPage - 1)} disabled={getlinkHistoryLoading || getlinkHistoryPage <= 1} aria-label="Riwayat Getlink sebelumnya">
            <ChevronLeft size={15}/>Sebelumnya
          </button>
          {#each getlinkHistoryPageTokens as token (`getlink-${token}`)}
            {#if typeof token === 'number'}
              <button
                class={token === getlinkHistoryPage ? 'button' : 'button secondary'}
                type="button"
                onclick={() => void loadGetlinkHistory(token)}
                disabled={getlinkHistoryLoading || token === getlinkHistoryPage}
                aria-label={`Halaman Getlink ${token}`}
                aria-current={token === getlinkHistoryPage ? 'page' : undefined}
              >{token}</button>
            {:else}
              <span class="muted px-1" aria-hidden="true">…</span>
            {/if}
          {/each}
          <button class="button secondary" type="button" onclick={() => void loadGetlinkHistory(getlinkHistoryPage + 1)} disabled={getlinkHistoryLoading || getlinkHistoryPage >= getlinkHistoryPageCount} aria-label="Riwayat Getlink berikutnya">
            Berikutnya<ChevronRight size={15}/>
          </button>
        </nav>
      {/if}
    </div>
  </section>
{/if}
