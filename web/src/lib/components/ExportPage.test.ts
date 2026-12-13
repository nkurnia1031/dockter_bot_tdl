import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import ExportPage from './ExportPage.svelte';
import ExportNoticeViewport from './ExportNoticeViewport.svelte';
import { exportNotices } from '$lib/export-notices.svelte';
import { setGatewayMode } from '$lib/gateway-mode.svelte';
import { session } from '$lib/session.svelte';

async function restoreFullSessionForPage() {
  const pageFetch = window.fetch.bind(window);
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
      authenticated: true,
      actor: { telegram_user_id: 42, profile: 'default', worker_route: 'local' },
      profiles: ['default']
    }), { status: 200 });
    if (url.endsWith('/runtime/mode')) return new Response(JSON.stringify({ mode: 'full' }), { status: 200 });
    if (url.endsWith('/workers')) return new Response(JSON.stringify({ items: [
      { name: 'local', url: 'http://worker-local', enabled: true }
    ] }), { status: 200 });
    return pageFetch(input, init);
  }));
  await session.restore();
}

const localProfileCatalogResponse = () => new Response(JSON.stringify({ profiles: [
  { name: 'default', workers: ['local'], exclusive_worker: 'local' }
], runtime_readiness: {
  checked_at: '2026-10-23T10:00:00Z',
  workers: [{ name: 'local', status: 'success', checked_at: '2026-10-23T10:00:00Z', reason_code: '' }],
  cells: [
    { worker: 'local', profile: 'default', runtime: 'export', status: 'ready', checked_at: '2026-10-23T10:00:00Z', reason_code: '' },
    { worker: 'local', profile: 'default', runtime: 'quick_mode', status: 'ready', checked_at: '2026-10-23T10:00:00Z', reason_code: '' }
  ]
} }), { status: 200 });

describe('ExportPage labels', () => {
  beforeEach(() => {
    exportNotices.reset();
    sessionStorage.clear();
    setGatewayMode('full');
  });
  afterEach(() => { cleanup(); exportNotices.reset(); vi.useRealTimers(); vi.unstubAllGlobals(); sessionStorage.clear(); setGatewayMode(null); });

  it('renders label DTO text instead of object coercion', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      if (input.includes('/profiles/local')) return localProfileCatalogResponse();
      if (input.includes('/sources')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (input.includes('/labels')) return new Response(JSON.stringify({ items: [{ label: '1cans', updated_at: '2026-07-25T00:00:00Z' }] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));
    await restoreFullSessionForPage();
    render(ExportPage);
    expect(await screen.findByRole('button', { name: '1cans' })).toBeTruthy();
    expect(screen.queryByText('[object Object]')).toBeNull();
  });

  it('ignores malformed persisted export notices', async () => {
    sessionStorage.setItem('tme3-export-notices', JSON.stringify(['stale-job']));
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      if (input.includes('/profiles/local')) return localProfileCatalogResponse();
      if (input.includes('ids=stale-job')) return new Response(JSON.stringify({ items: [{ bad: true }] }), { status: 200 });
      if (input.includes('/sources') || input.includes('/labels')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));
    await restoreFullSessionForPage();
    render(ExportNoticeViewport);
    render(ExportPage);
    await screen.findByText('Export baru');
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('submits normal Export from persisted Profile readiness without manual verification', async () => {
    const requests: { url: string; method: string }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method });
      if (url.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'], exclusive_worker: 'local' }],
        runtime_readiness: {
          checked_at: '2026-10-23T10:00:00Z',
          workers: [{ name: 'local', status: 'success', checked_at: '2026-10-23T10:00:00Z', reason_code: '' }],
          cells: [{ worker: 'local', profile: 'default', runtime: 'export', status: 'not_ready', checked_at: '2026-10-23T10:00:00Z', reason_code: 'PROFILE_CANARY_EXPORT_FAILED' }]
        }
      }), { status: 200 });
      if (url.includes('/sources') || url.includes('/labels')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.endsWith('/exports') && method === 'POST') return new Response(JSON.stringify({ id: 'export-ready', status: 'dispatched' }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSessionForPage();
    render(ExportPage);
    expect(await screen.findByText('Scan terakhir: Export belum siap')).toBeTruthy();
    await fireEvent.input(screen.getByLabelText('Referensi chat'), { target: { value: 'example' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai export' }));

    expect(requests.some((item) => item.url.includes('/context/verify'))).toBe(false);
    expect(requests.some((item) => item.url.endsWith('/exports') && item.method === 'POST')).toBe(true);
    await waitFor(() => expect(exportNotices.items.some((item) => item.job.id === 'export-ready')).toBe(true));
  });

  it('keeps queue and completion alerts visible with media totals', async () => {
    let status = 'queued';
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/profiles/local')) return localProfileCatalogResponse();
      if (url.includes('/context/verify')) {
        return new Response(JSON.stringify({ verified: true, purpose: 'export', profile: 'default', worker: 'local', worker_health: 'healthy' }), { status: 200 });
      }
      if (url.includes('/sources') || url.includes('/labels')) {
        return new Response(JSON.stringify({items:[]}), {status:200});
      }
      if (url.includes('ids=export-1')) {
        const job = status === 'succeeded'
          ? {id:'export-1',status,result:{value:{chat_ref:'@example',exported_count:12,message_count:12,media_count:7,photo_count:4,video_count:3}}}
          : {id:'export-1',status,progress:{message:'Menunggu worker'}};
        return new Response(JSON.stringify({ items: [job] }), {status:200});
      }
      if (url.endsWith('/exports') && init?.method === 'POST') {
        return new Response(JSON.stringify({id:'export-1',status:'queued',progress:{message:'Menunggu worker'}}), {status:200});
      }
      return new Response(JSON.stringify({items:[]}), {status:200});
    }));
    await restoreFullSessionForPage();
    render(ExportNoticeViewport);
    render(ExportPage);
    await screen.findByText('Export baru');
    await screen.findByText(/Export siap/);
    const input=screen.getByLabelText('Referensi chat');
    await fireEvent.input(input, {target:{value:'example'}});
    await fireEvent.click(screen.getByRole('button', {name:'Mulai export'}));
    expect(await screen.findByText('Export masuk antrean')).toBeTruthy();
    status='succeeded';
    expect(await screen.findByText('12 pesan · 7 media · 4 foto · 3 video', {}, {timeout:3500})).toBeTruthy();
    expect(screen.getByRole('link', { name: /Buka Download/ })).toBeTruthy();
  });

  it('only sends a manual start ID when overwrite is enabled', async () => {
    const requests:Record<string,unknown>[]=[];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url=String(input);
      if (url.includes('/profiles/local')) return localProfileCatalogResponse();
      if (url.includes('/context/verify')) {
        return new Response(JSON.stringify({ verified: true, purpose: 'export', profile: 'default', worker: 'local', worker_health: 'healthy' }), { status: 200 });
      }
      if (url.includes('/sources')) return new Response(JSON.stringify({items:[{chat_ref:'example',last_id:40,label:'arsip'}]}), {status:200});
      if (url.includes('/labels')) return new Response(JSON.stringify({items:[]}), {status:200});
      if (url.endsWith('/exports') && init?.method === 'POST') {
        requests.push(JSON.parse(String(init.body)));
        return new Response(JSON.stringify({id:`export-${requests.length}`,status:'succeeded'}), {status:200});
      }
      return new Response(JSON.stringify({items:[]}), {status:200});
    }));
    await restoreFullSessionForPage();
    render(ExportPage);
    await screen.findByText(/Export siap/);
    const source=await screen.findByLabelText('Pilih source tersimpan');
    await screen.findByRole('option', {name:/example/});
    await fireEvent.change(source, {target:{value:'example'}});
    const start=screen.getByLabelText('Start message ID') as HTMLInputElement;
    expect(start.disabled).toBe(true);

    await fireEvent.click(screen.getByRole('button', {name:'Mulai export'}));
    expect(requests[0]).toMatchObject({chat_ref:'example',use_url_message_id:false});
    expect(requests[0]).not.toHaveProperty('start_id');

    await fireEvent.click(screen.getByRole('switch', {name:/Overwrite Start ID/}));
    expect(start.disabled).toBe(false);
    await fireEvent.input(start, {target:{value:'12'}});
    await waitFor(() => expect((screen.getByRole('button', {name:'Mulai export'}) as HTMLButtonElement).disabled).toBe(false), {timeout:1500});
    await fireEvent.click(screen.getByRole('button', {name:'Mulai export'}));
    expect(requests[1]).toMatchObject({chat_ref:'example',start_id:12,use_url_message_id:true});
    await waitFor(() => expect(exportNotices.items.some((item) => item.job.id === 'export-2')).toBe(true));
  });

  it('releases export after 500ms without waiting for JSON milestone and prevents duplicate clicks', async () => {
    let exportRequests=0;
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url=String(input);
      if (url.includes('/profiles/local')) return localProfileCatalogResponse();
      if (url.includes('/context/verify')) {
        return new Response(JSON.stringify({ verified: true, purpose: 'export', profile: 'default', worker: 'local', worker_health: 'healthy' }), { status: 200 });
      }
      if (url.includes('/sources') || url.includes('/labels')) return new Response(JSON.stringify({items:[]}), {status:200});
      if (url.endsWith('/exports') && init?.method === 'POST') {
        exportRequests+=1;
        return new Response(JSON.stringify({id:`locked-${exportRequests}`,status:'queued',progress:{message:'Menunggu worker'}}), {status:200});
      }
      return new Response(JSON.stringify({items:[]}), {status:200});
    }));
    await restoreFullSessionForPage();
    render(ExportNoticeViewport);
    const { container } = render(ExportPage);
    await screen.findByText(/Export siap/);
    await fireEvent.input(screen.getByLabelText('Referensi chat'), {target:{value:'example'}});
    await fireEvent.click(screen.getByRole('button', {name:'Mulai export'}));

    const lockedButton=await screen.findByRole('button', {name:'Tunggu sebentar...'});
    expect((lockedButton as HTMLButtonElement).disabled).toBe(true);
    expect(container.querySelector('.export-notice-viewport')).toBeNull();
    expect(screen.getByRole('alert').parentElement?.className).toContain('export-notice-viewport');

    await fireEvent.click(lockedButton);
    expect(exportRequests).toBe(1);
    await new Promise((resolve) => setTimeout(resolve, 250));
    expect((screen.getByRole('button', {name:'Tunggu sebentar...'}) as HTMLButtonElement).disabled).toBe(true);
    await waitFor(() => expect((screen.getByRole('button', {name:'Mulai export'}) as HTMLButtonElement).disabled).toBe(false), {timeout:1000});

    await fireEvent.click(screen.getByRole('button', {name:'Mulai export'}));
    expect(exportRequests).toBe(2);
    await screen.findByRole('button', {name:'Tunggu sebentar...'});
    await fireEvent.click(screen.getByRole('button', {name:'Reset form'}));
    expect(screen.getByRole('button', {name:'Mulai export'})).toBeTruthy();
  });

  it('uses the Profile Quick Mode snapshot without manual verification', async () => {
    const requests: {url:string; body:Record<string,unknown>}[]=[];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url=String(input);
      if (url.includes('/profiles/local')) return localProfileCatalogResponse();
      if (url.includes('/sources') || url.includes('/labels')) return new Response(JSON.stringify({items:[]}), {status:200});
      if (url.endsWith('/exports') && init?.method === 'POST') {
        requests.push({url, body:JSON.parse(String(init.body))});
        return new Response(JSON.stringify({id:'quick-1',status:'succeeded',result:{value:{quick_mode:true,storage_folder:'ModeCepat/2026',thumbnail_name:'example.png',thumbnail_uploaded_as_photo:true,archive_names:['example.7z.001']}}}), {status:200});
      }
      return new Response(JSON.stringify({items:[]}), {status:200});
    }));
    await restoreFullSessionForPage();
    render(ExportNoticeViewport);
    render(ExportPage);
    await screen.findByText(/Export siap/);
    await fireEvent.input(screen.getByLabelText('Referensi chat'), {target:{value:'example'}});
    await fireEvent.click(screen.getByRole('switch', {name:/Quick Mode Export/}));
    expect(await screen.findByText(/Quick Mode siap/)).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', {name:'Mulai export'}));
    expect(requests).toHaveLength(1);
    expect(requests[0].body).toMatchObject({chat_ref:'example',quick_mode:true});
    expect(await screen.findByText(/ModeCepat\/2026/)).toBeTruthy();
    expect(await screen.findByText(/thumbnail sebagai foto/)).toBeTruthy();
    expect(screen.getByRole('link', { name: /Buka Quick Mode/ })).toBeTruthy();
  });

  it('applies the same 500ms cooldown to Quick Mode without waiting for JSON milestone', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url=String(input);
      if (url.includes('/profiles/local')) return localProfileCatalogResponse();
      if (url.includes('/sources') || url.includes('/labels')) return new Response(JSON.stringify({items:[]}), {status:200});
      if (url.endsWith('/exports') && init?.method === 'POST') {
        return new Response(JSON.stringify({id:'quick-queued',status:'queued',progress:{message:'Menunggu worker'}}), {status:200});
      }
      return new Response(JSON.stringify({items:[]}), {status:200});
    }));
    await restoreFullSessionForPage();
    render(ExportPage);
    await screen.findByText('Export baru');
    await screen.findByText(/Export siap/);
    await fireEvent.input(screen.getByLabelText('Referensi chat'), {target:{value:'example'}});
    await fireEvent.click(screen.getByRole('switch', {name:/Quick Mode Export/}));
    await fireEvent.click(screen.getByRole('button', {name:'Mulai export'}));

    const lockedButton=await screen.findByRole('button', {name:'Tunggu sebentar...'});
    expect((lockedButton as HTMLButtonElement).disabled).toBe(true);
    await new Promise((resolve) => setTimeout(resolve, 250));
    expect((screen.getByRole('button', {name:'Tunggu sebentar...'}) as HTMLButtonElement).disabled).toBe(true);
    await waitFor(() => expect((screen.getByRole('button', {name:'Mulai export'}) as HTMLButtonElement).disabled).toBe(false), {timeout:1000});
  });

  it('keeps standard Export tab default and submits channel_discussion export from Export Lanjutan tab', async () => {
    const requests: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/profiles/local')) return localProfileCatalogResponse();
      if (url.includes('/sources') || url.includes('/labels')) return new Response(JSON.stringify({items:[]}), {status:200});
      if (url.endsWith('/exports') && init?.method === 'POST') {
        requests.push(JSON.parse(String(init.body || '{}')));
        return new Response(JSON.stringify({id:'adv-1',status:'queued',progress:{message:'Menunggu worker'}}), {status:200});
      }
      return new Response(JSON.stringify({items:[]}), {status:200});
    }));
    await restoreFullSessionForPage();
    render(ExportPage);
    await screen.findByText('Export baru');

    await fireEvent.click(screen.getByRole('tab', { name: /Export Lanjutan/ }));
    expect(screen.queryByText('Export baru')).toBeNull();
    expect(screen.getByText(/Per Post Channel \(Discussion\)/)).toBeTruthy();

    await fireEvent.input(screen.getByLabelText('Referensi channel / chat'), { target: { value: '3286739983' } });
    await fireEvent.input(screen.getByLabelText('Label prefix file JSON (opsional)'), { target: { value: 'Premium' } });
    await fireEvent.input(screen.getByLabelText('Dari tanggal (opsional)'), { target: { value: '2026-12-01' } });
    await fireEvent.input(screen.getByLabelText('Sampai tanggal (opsional)'), { target: { value: '2026-12-08' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai Export Lanjutan' }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0]).toMatchObject({
      chat_ref: '3286739983',
      label: 'Premium',
      export_mode: 'channel_discussion',
      date_from: '2026-12-01',
      date_to: '2026-12-08',
      include_channel_media: false,
    });

    await fireEvent.input(screen.getByLabelText('Label prefix file JSON (opsional)'), { target: { value: '' } });
    await fireEvent.input(screen.getByLabelText('ID post channel (opsional)'), { target: { value: '3552' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai Export Lanjutan' }));

    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1]).toMatchObject({
      chat_ref: '3286739983',
      export_mode: 'channel_discussion',
      post_id: 3552,
      include_channel_media: false,
    });
    expect(requests[1].label).toBeUndefined();
    expect(requests[1].date_from).toBeUndefined();
    expect(requests[1].date_to).toBeUndefined();
  });
});
