import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import StoragePage from './StoragePage.svelte';
import { session } from '../session.svelte';
import { setGatewayMode } from '$lib/gateway-mode.svelte';

type TestDialogPrototype = { showModal?: () => void; close?: () => void };

function enableDialogMethods() {
  const prototype = HTMLDialogElement.prototype as unknown as TestDialogPrototype;
  prototype.showModal = function (this: HTMLDialogElement) { this.setAttribute('open', ''); };
  prototype.close = function (this: HTMLDialogElement) { this.removeAttribute('open'); };
}

function stubStorageFile() {
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const url = new URL(String(input), 'https://ui.test');
    if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({
      current_folder: null, breadcrumbs: [], folders: [],
      items: [{id:9,display_name:'report.pdf',original_name:'report.pdf',file_size:10,status:'active'}],
      total_folders: 0, total_items: 1,
    }), {status:200});
    if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({items:[]}), {status:200});
    return new Response(JSON.stringify({items:[]}), {status:200});
  }));
}

async function restoreFullSession() {
  await session.restore();
  setGatewayMode('full');
}

describe('Storage file manager', () => {
  afterEach(() => {
    cleanup();
    const prototype = HTMLDialogElement.prototype as unknown as TestDialogPrototype;
    delete prototype.showModal;
    delete prototype.close;
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('hides the shared folder tree but keeps navigation and recursive list summaries', async () => {
    const fetcher = vi.fn(async (input: string) => {
      const url = new URL(String(input), 'https://ui.test');
      if (url.pathname.endsWith('/storage/folders/tree')) {
        return new Response(JSON.stringify({items:[
          {id:1,parent_id:null,name:'Projects',path:'Projects',status:'active',updated_at:'2026-07-26T00:00:00Z'},
          {id:2,parent_id:1,name:'2026',path:'Projects/2026',status:'active',updated_at:'2026-07-26T00:00:00Z'}
        ]}), {status:200});
      }
      if (url.pathname.endsWith('/storage/browser')) {
        const nested=url.searchParams.get('folder_id')==='1';
        return new Response(JSON.stringify({
          current_folder:nested?{id:1,name:'Projects'}:null,
          breadcrumbs:nested?[{id:1,name:'Projects'}]:[],
          folders:nested?[]:[{id:1,parent_id:null,name:'Projects',path:'Projects',status:'active',file_count:2,folder_count:1,size_bytes:30,size_complete:true}],
          items:nested?[{id:9,display_name:'report.pdf',original_name:'report.pdf',file_size:10,status:'active'}]:[],
          total_folders:nested?0:1,total_items:nested?1:0
        }), {status:200});
      }
      return new Response(JSON.stringify({items:[]}), {status:200});
    });
    vi.stubGlobal('fetch', fetcher);
    render(StoragePage);

    expect(await screen.findByRole('button', {name:/Projects/})).toBeTruthy();
    expect(screen.getByRole('button', {name:'Recycle Bin'})).toBeTruthy();
    expect(screen.getByRole('button', {name:'All Files'})).toBeTruthy();
    expect(screen.queryByText('Folder bersama')).toBeNull();
    await fireEvent.click(screen.getByRole('button', {name:'Tampilan daftar'}));
    expect(await screen.findByText('2 file · 1 folder · 30 B')).toBeTruthy();
    await fireEvent.click(screen.getAllByRole('button', {name:/^Projects/})[0]);
    expect((await screen.findAllByText('report.pdf')).length).toBeGreaterThan(0);
    expect(fetcher.mock.calls.some(([url]) => String(url).includes('folder_id=1'))).toBe(true);
  }, 15000);

  it('loads one recursive rclone summary per opened folder and refreshes it manually', async () => {
    const summaryCalls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input:string) => {
      const url = new URL(String(input), 'https://ui.test');
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated:true, profiles:['default'], actor:{telegram_user_id:1,profile:'default',worker_route:'local'},
      }),{status:200});
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({items:[{name:'local',url:'http://worker',enabled:true}]}),{status:200});
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles:[{name:'default',workers:['local']}], runtime_readiness:{checked_at:'2026-11-01T00:00:00Z',
          workers:[{name:'local',status:'success',checked_at:'now',reason_code:''}],
          cells:[{worker:'local',profile:null,runtime:'rclone_storage',status:'ready',checked_at:'now',reason_code:''}]},
      }),{status:200});
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({current_folder:null,breadcrumbs:[],folders:[],items:[],total_folders:0,total_items:0}),{status:200});
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({path:'/workspace',items:[]}),{status:200});
      if (url.pathname.endsWith('/storage/rclone/browser')) {
        const path=url.searchParams.get('path')||'';
        return new Response(JSON.stringify({
          path,breadcrumbs:[],items:path==='Archive'?
            [{name:'Nested',path:'Archive/Nested',is_dir:true,size:0,updated_at:'now'}]:[
              {name:'Archive',path:'Archive',is_dir:true,size:0,updated_at:'now'},
              {name:'Media',path:'Media',is_dir:true,size:0,updated_at:'now'},
            ],total:path==='Archive'?1:2,limit:100,offset:0,
        }),{status:200});
      }
      if (url.pathname.endsWith('/storage/rclone/folder-summaries')) {
        const path=url.searchParams.get('path')||'';
        summaryCalls.push(path);
        return new Response(JSON.stringify({path,summaries:path==='Archive'?
          [{path:'Archive/Nested',file_count:4,folder_count:2,size_bytes:0,size_complete:true}]:[
            {path:'Archive',file_count:2,folder_count:1,size_bytes:3145728,size_complete:false},
            {path:'Media',file_count:1,folder_count:0,size_bytes:2097152,size_complete:true},
          ]}),{status:200});
      }
      return new Response(JSON.stringify({items:[]}),{status:200});
    }));
    await restoreFullSession();
    render(StoragePage);
    await fireEvent.click(await screen.findByRole('tab',{name:'Rclone'}));

    expect(await screen.findByText('2 file · 1 folder · Ukuran tidak lengkap')).toBeTruthy();
    expect(screen.getByText('1 file · 0 folder · 2.0 MB')).toBeTruthy();
    expect(summaryCalls).toEqual(['']);
    await fireEvent.click(screen.getByRole('button',{name:/^Archive/}));
    expect(await screen.findByText('4 file · 2 folder · 0 B')).toBeTruthy();
    expect(summaryCalls).toEqual(['','Archive']);
    await fireEvent.change(screen.getByDisplayValue('Nama'),{target:{value:'size'}});
    await waitFor(()=>expect(screen.getByText('4 file · 2 folder · 0 B')).toBeTruthy());
    expect(summaryCalls).toEqual(['','Archive']);
    await fireEvent.click(screen.getByRole('button',{name:'Refresh rclone'}));
    await waitFor(()=>expect(summaryCalls).toEqual(['','Archive','Archive']));
  },15000);

  it('creates an rclone folder and renames a listed remote entry through the selected worker', async () => {
    enableDialogMethods();
    const mutations: {method:string;body:Record<string,unknown>}[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input:string, init?:RequestInit) => {
      const url=new URL(String(input),'https://ui.test');
      const method=(init?.method||'GET').toUpperCase();
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated:true,profiles:['default'],actor:{telegram_user_id:1,profile:'default',worker_route:'local'},
      }),{status:200});
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({items:[{name:'local',url:'http://worker',enabled:true}]}),{status:200});
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles:[{name:'default',workers:['local']}],
        runtime_readiness:{checked_at:'now',workers:[{name:'local',status:'success',checked_at:'now',reason_code:''}],
          cells:[{worker:'local',profile:null,runtime:'rclone_storage',status:'ready',checked_at:'now',reason_code:''}]},
      }),{status:200});
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({current_folder:null,breadcrumbs:[],folders:[],items:[],total_folders:0,total_items:0}),{status:200});
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({path:'/workspace',items:[]}),{status:200});
      if (url.pathname.endsWith('/storage/rclone/browser')) return new Response(JSON.stringify({
        path:'',breadcrumbs:[],items:[{name:'Archive',path:'Archive',is_dir:true,size:0,updated_at:'now'}],total:1,limit:100,offset:0,
      }),{status:200});
      if (url.pathname.endsWith('/storage/rclone/folder-summaries')) return new Response(JSON.stringify({path:'',summaries:[]}),{status:200});
      if (url.pathname.endsWith('/storage/rclone/actions') && method==='POST') {
        const body=JSON.parse(String(init?.body||'{}'));
        mutations.push({method,body});
        return new Response(JSON.stringify({action:body.action,path:(body.path?body.path+'/':'')+body.name}),{status:200});
      }
      return new Response(JSON.stringify({items:[]}),{status:200});
    }));
    await restoreFullSession();
    render(StoragePage);
    await fireEvent.click(await screen.findByRole('tab',{name:'Rclone'}));

    await fireEvent.click(await screen.findByRole('button',{name:'Folder baru'}));
    await fireEvent.input(screen.getByLabelText('Nama folder'),{target:{value:'2026'}});
    await fireEvent.click(screen.getByRole('button',{name:'Buat folder'}));
    await waitFor(()=>expect(mutations).toHaveLength(1));
    expect(mutations[0].body).toMatchObject({worker:'local',action:'create_folder',path:'',name:'2026'});

    await waitFor(()=>expect((screen.getByRole('button',{name:'Rename Archive'}) as HTMLButtonElement).disabled).toBe(false));
    await fireEvent.click(screen.getByRole('button',{name:'Rename Archive'}));
    await fireEvent.input(screen.getByLabelText('Nama file atau folder'),{target:{value:'Archive-old'}});
    await fireEvent.click(screen.getByRole('button',{name:'Simpan rename'}));
    await waitFor(()=>expect(mutations).toHaveLength(2));
    expect(mutations[1].body).toMatchObject({worker:'local',action:'rename',path:'Archive',name:'Archive-old'});
  },15000);

  it('submits a bounded rclone copy job and restores an item from its Trash view', async () => {
    enableDialogMethods();
    const jobs: Record<string, unknown>[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input:string, init?:RequestInit) => {
      const url=new URL(String(input),'https://ui.test');
      const method=(init?.method||'GET').toUpperCase();
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated:true,profiles:['default'],actor:{telegram_user_id:1,profile:'default',worker_route:'local'},
      }),{status:200});
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({items:[{name:'local',url:'http://worker',enabled:true}]}),{status:200});
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles:[{name:'default',workers:['local']}],runtime_readiness:{checked_at:'now',
          workers:[{name:'local',status:'success',checked_at:'now',reason_code:''}],
          cells:[{worker:'local',profile:null,runtime:'rclone_storage',status:'ready',checked_at:'now',reason_code:''}]},
      }),{status:200});
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({current_folder:null,breadcrumbs:[],folders:[],items:[],total_folders:0,total_items:0}),{status:200});
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({path:'/workspace',items:[]}),{status:200});
      if (url.pathname.endsWith('/storage/rclone/browser')) return new Response(JSON.stringify({
        path:'',breadcrumbs:[],items:[{name:'report.zip',path:'report.zip',is_dir:false,size:42,updated_at:'now'}],total:1,limit:100,offset:0,trash_supported:true,
      }),{status:200});
      if (url.pathname.endsWith('/storage/rclone/trash')) return new Response(JSON.stringify({
        supported:true,items:[{id:'file-1',ambiguous:false,name:'old.zip',path:'Archive/old.zip',is_dir:false,size:15,updated_at:'now'}],total:1,limit:100,offset:0,
      }),{status:200});
      if (url.pathname.endsWith('/storage/rclone/jobs') && method==='POST') {
        const body=JSON.parse(String(init?.body||'{}')) as Record<string,unknown>;
        jobs.push(body);
        return new Response(JSON.stringify({id:`rclone-job-${jobs.length}`}),{status:200});
      }
      return new Response(JSON.stringify({items:[]}),{status:200});
    }));
    await restoreFullSession();
    render(StoragePage);
    await fireEvent.click(await screen.findByRole('tab',{name:'Rclone'}));
    await fireEvent.click(await screen.findByLabelText('Pilih file report.zip'));
    await fireEvent.click(screen.getByRole('button',{name:'Copy ke sini'}));
    await fireEvent.click(screen.getByRole('button',{name:'Copy'}));
    await waitFor(()=>expect(jobs).toHaveLength(1));
    expect(jobs[0]).toMatchObject({worker:'local',action:'copy',sources:[{path:'report.zip',is_dir:false}],destination_path:'',trashed:false});

    await fireEvent.click(screen.getByRole('tab',{name:'Trash'}));
    expect(await screen.findByText('Archive/old.zip')).toBeTruthy();
    await fireEvent.click(screen.getByLabelText('Pilih file old.zip'));
    await fireEvent.click(screen.getByRole('button',{name:'Pulihkan'}));
    expect(screen.getByText(/Google Drive hanya menyediakan restore seluruh item Trash di folder induk secara rekursif/)).toBeTruthy();
    expect(screen.getByText(/Jika satu item pilihan berbenturan dengan item aktif, seluruh grup folder induk itu dibatalkan/)).toBeTruthy();
    await fireEvent.click(screen.getAllByRole('button',{name:'Pulihkan'}).at(-1)!);
    await waitFor(()=>expect(jobs).toHaveLength(2));
    expect(jobs[1]).toMatchObject({worker:'local',action:'restore',sources:[{path:'Archive/old.zip',is_dir:false,id:'file-1'}],destination_path:'',trashed:true,confirmed:false});
  },15000);

  it('uses the saved Storage readiness snapshot and does not start a verification message/job', async () => {
    enableDialogMethods();
    const requests: { url: string; method: string; body?: string }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = new URL(String(input), 'https://ui.test');
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url: url.pathname, method, body: typeof init?.body==='string'?init.body:undefined });
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true, profiles: ['default'], actor: { telegram_user_id: 1, profile: 'default', worker_route: 'local' },
      }), { status: 200 });
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({ items: [{ name: 'local', url: 'http://worker', enabled: true }] }), { status: 200 });
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'] }],
        runtime_readiness: {
          checked_at: '2026-10-23T05:00:00Z',
          workers: [{ name: 'local', status: 'success', checked_at: '2026-10-23T05:00:00Z', reason_code: '' }],
          cells: [{ worker: 'local', profile: 'default', runtime: 'storage', status: 'ready', checked_at: '2026-10-23T05:00:00Z', reason_code: '' }],
        },
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({
        current_folder: null, breadcrumbs: [], folders: [], items: [], total_folders: 0, total_items: 0,
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));
    await restoreFullSession();
    render(StoragePage);

    expect(await screen.findByText(/Storage siap/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /verifikasi akses tdl/i })).toBeNull();
    expect(requests.some(({ url, method }) => url.endsWith('/tdl-access/verification') && method === 'POST')).toBe(false);
    expect(requests.some(({ url, method }) => url.endsWith('/context/verify') && method === 'POST')).toBe(false);

    await fireEvent.click(screen.getByRole('button', { name: 'Upload' }));
    expect(await screen.findByRole('heading', { name: 'Upload folder workspace' })).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih' }));
    const submit = screen.getByRole('button', { name: 'Mulai upload' });
    expect((submit as HTMLButtonElement).disabled).toBe(false);
    await fireEvent.click(submit);
    expect(requests.some(({ url, method }) => url.endsWith('/storage/uploads') && method === 'POST')).toBe(true);
    const uploadRequest=requests.find(({url,method})=>url.endsWith('/storage/uploads')&&method==='POST');
    const uploadBody=JSON.parse(uploadRequest?.body||'{}');
    expect(uploadBody.provider).toBe('telegram');
    expect(uploadBody.transfer_mode).toBe('copy');
    expect(uploadBody.rclone_upload).toBeUndefined();
    expect(requests.some(({ url, method }) => url.endsWith('/tdl-access/verification') && method === 'POST')).toBe(false);
  }, 15000);

  it('submits Storage upload when the saved readiness snapshot is not ready', async () => {
    enableDialogMethods();
    const requests: { url: string; method: string }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = new URL(String(input), 'https://ui.test');
      requests.push({ url: url.pathname, method: (init?.method || 'GET').toUpperCase() });
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true, profiles: ['default'], actor: { telegram_user_id: 1, profile: 'default', worker_route: 'local' },
      }), { status: 200 });
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({ items: [{ name: 'local', url: 'http://worker', enabled: true }] }), { status: 200 });
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'] }],
        runtime_readiness: {
          checked_at: '2026-10-23T05:00:00Z',
          workers: [{ name: 'local', status: 'success', checked_at: '2026-10-23T05:00:00Z', reason_code: '' }],
          cells: [{ worker: 'local', profile: 'default', runtime: 'storage', status: 'not_ready', checked_at: '2026-10-23T05:00:00Z', reason_code: 'TDL_ACCESS_NOT_VERIFIED' }],
        },
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({
        current_folder: null, breadcrumbs: [], folders: [], items: [], total_folders: 0, total_items: 0,
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [] }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));
    await restoreFullSession();
    render(StoragePage);

    expect(await screen.findByText('Scan: tidak siap')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Upload' }));
    expect(await screen.findByRole('heading', { name: 'Upload folder workspace' })).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih' }));
    const submit = screen.getByRole('button', { name: 'Mulai upload' }) as HTMLButtonElement;
    expect(submit.disabled).toBe(false);
    await fireEvent.click(submit);
    await waitFor(() => expect(requests.some(({ url, method }) => url.endsWith('/storage/uploads') && method === 'POST')).toBe(true));
  }, 15000);

  it('submits a Telegram download when the saved Download scan is not ready', async () => {
    enableDialogMethods();
    const requests: {url:string;method:string;body?:string}[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input:string, init?:RequestInit) => {
      const url = new URL(String(input), 'https://ui.test');
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({url:url.pathname,method,body:typeof init?.body==='string'?init.body:undefined});
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated:true,profiles:['default'],actor:{telegram_user_id:1,profile:'default',worker_route:'local'},
      }),{status:200});
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({items:[{
        name:'local',url:'http://worker',public_url:'https://files.worker.test',enabled:true,
      }]}),{status:200});
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles:[{name:'default',workers:['local']}],runtime_readiness:{checked_at:'2026-11-01T00:00:00Z',workers:[
          {name:'local',status:'success',checked_at:'2026-11-01T00:00:00Z',reason_code:''},
        ],cells:[
          {worker:'local',profile:null,runtime:'storage',status:'ready',checked_at:'now',reason_code:''},
          {worker:'local',profile:'default',runtime:'download',status:'not_ready',checked_at:'now',reason_code:'PROFILE_CANARY_DOWNLOAD_FAILED'},
        ]},
      }),{status:200});
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({
        current_folder:null,breadcrumbs:[],folders:[],
        items:[{id:9,display_name:'report.pdf',original_name:'report.pdf',file_size:10,status:'active'}],
        total_folders:0,total_items:1,
      }),{status:200});
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({path:'/workspace',items:[
        {name:'downloads',path:'/workspace/downloads',kind:'directory',files:0,directories:0},
      ]}),{status:200});
      if (url.pathname.endsWith('/storage/download-links')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/jobs/metrics')) return new Response(JSON.stringify({}),{status:200});
      if (url.pathname.endsWith('/jobs')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/storage/downloads') && method==='POST') return new Response(JSON.stringify({id:'telegram-download-job'}),{status:200});
      return new Response(JSON.stringify({items:[]}),{status:200});
    }));
    await restoreFullSession();
    render(StoragePage);

    await screen.findByText('report.pdf');
    await fireEvent.click(screen.getByRole('button',{name:'Pilih semua hasil (1)'}));
    await fireEvent.click(screen.getByRole('button',{name:/Download/}));
    expect(await screen.findByRole('heading',{name:'Download ke worker'})).toBeTruthy();
    expect(screen.getByLabelText('Profil yang akan dicoba oleh TDL')).toBeTruthy();
    expect((screen.getByRole('button',{name:'Mulai download'}) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/Scan terakhir: belum siap \(PROFILE_CANARY_DOWNLOAD_FAILED\)/)).toBeTruthy();
    await fireEvent.click(await screen.findByRole('radio',{name:'Pilih downloads'}));
    expect((screen.getByRole('button',{name:'Mulai download'}) as HTMLButtonElement).disabled).toBe(false);
    await fireEvent.click(screen.getByRole('checkbox',{name:/Buat link publik tanpa kedaluwarsa/}));
    await fireEvent.click(screen.getByRole('button',{name:'Mulai download'}));

    await waitFor(() => expect(requests.some((request)=>request.url.endsWith('/storage/downloads')&&request.method==='POST')).toBe(true));
    const submitted=requests.find((request)=>request.url.endsWith('/storage/downloads')&&request.method==='POST');
    expect(JSON.parse(submitted?.body||'{}')).toEqual({
      provider:'telegram',worker:'local',profile:'default',item_ids:[9],folder_ids:[],
      destination_path:'/workspace/downloads',publish_public_links:true,
    });
  },15000);

  it('supports rclone folder downloads and confirmed revoke from the public link list', async () => {
    enableDialogMethods();
    const requests: {url:string;method:string;body?:string}[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input:string, init?:RequestInit) => {
      const url = new URL(String(input), 'https://ui.test');
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({url:url.pathname,method,body:typeof init?.body==='string'?init.body:undefined});
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated:true,profiles:['default'],actor:{telegram_user_id:1,profile:'default',worker_route:'local'},
      }),{status:200});
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({items:[{
        name:'local',url:'http://worker',public_url:'https://files.worker.test',enabled:true,
      }]}),{status:200});
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles:[{name:'default',workers:['local']}],runtime_readiness:{checked_at:'2026-11-01T00:00:00Z',workers:[
          {name:'local',status:'success',checked_at:'2026-11-01T00:00:00Z',reason_code:''},
        ],cells:[
          {worker:'local',profile:null,runtime:'storage',status:'ready',checked_at:'now',reason_code:''},
          {worker:'local',profile:null,runtime:'rclone_storage',status:'ready',checked_at:'now',reason_code:''},
        ]},
      }),{status:200});
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({current_folder:null,breadcrumbs:[],folders:[],items:[],total_folders:0,total_items:0}),{status:200});
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({path:'/workspace',items:[
        {name:'downloads',path:'/workspace/downloads',kind:'directory',files:0,directories:0},
      ]}),{status:200});
      if (url.pathname.endsWith('/storage/rclone/browser')) return new Response(JSON.stringify({
        path:'',breadcrumbs:[],items:[{name:'archive',path:'archive',is_dir:true,size:0,updated_at:'now'}],total:1,limit:100,offset:0,
      }),{status:200});
      if (url.pathname.endsWith('/storage/download-links')) return new Response(JSON.stringify({items:[{
        id:'7d844860-0de4-4ef2-9f20-503b43cd9942',worker:'local',relative_path:'archive/old.zip',file_name:'old.zip',provider:'rclone',job_id:'old-job',created_at:'2026-11-01T00:00:00Z',url:'https://files.worker.test/public/download/'+ 'a'.repeat(43),
      }]}),{status:200});
      if (url.pathname.endsWith('/jobs/metrics')) return new Response(JSON.stringify({}),{status:200});
      if (url.pathname.endsWith('/jobs')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/storage/downloads') && method==='POST') return new Response(JSON.stringify({id:'rclone-download-job'}),{status:200});
      if (url.pathname.includes('/storage/download-links/') && method==='POST') return new Response(JSON.stringify({cleanup_status:'deleted'}),{status:200});
      return new Response(JSON.stringify({items:[]}),{status:200});
    }));
    await restoreFullSession();
    render(StoragePage);

    expect(await screen.findByText('old.zip')).toBeTruthy();
    expect(await screen.findByText('archive/old.zip')).toBeTruthy();
    await fireEvent.click(screen.getByRole('tab',{name:'Rclone'}));
    await screen.findByRole('checkbox',{name:'Pilih folder archive'});
    await fireEvent.click(screen.getByRole('checkbox',{name:'Pilih folder archive'}));
    await fireEvent.click(screen.getByRole('button',{name:'Download 1 dipilih'}));
    expect(await screen.findByRole('heading',{name:'Download ke worker'})).toBeTruthy();
    expect(screen.queryByLabelText('Profil dengan lane Download siap')).toBeNull();
    await fireEvent.click(await screen.findByRole('radio',{name:'Pilih downloads'}));
    await fireEvent.click(screen.getByRole('checkbox',{name:/Buat link publik tanpa kedaluwarsa/}));
    await fireEvent.click(screen.getByRole('button',{name:'Mulai download'}));

    await waitFor(() => expect(requests.some((request)=>request.url.endsWith('/storage/downloads')&&request.method==='POST')).toBe(true));
    const submitted=requests.find((request)=>request.url.endsWith('/storage/downloads')&&request.method==='POST');
    expect(JSON.parse(submitted?.body||'{}')).toEqual({
      provider:'rclone',worker:'local',rclone_sources:[{path:'archive',is_dir:true,size:0}],
      destination_path:'/workspace/downloads',publish_public_links:true,
    });

    await fireEvent.click(screen.getAllByRole('button',{name:'Cabut & hapus file'})[0]);
    expect(await screen.findByRole('heading',{name:'Cabut link dan hapus file worker?'})).toBeTruthy();
    await fireEvent.click(screen.getAllByRole('button',{name:'Cabut & hapus file'})[1]);
    await waitFor(() => expect(requests.some((request)=>request.url.includes('/storage/download-links/')&&request.method==='POST')).toBe(true));
    const revoke=requests.find((request)=>request.url.includes('/storage/download-links/')&&request.method==='POST');
    expect(JSON.parse(revoke?.body||'{}')).toEqual({confirmed:true});
  },15000);

  it('keeps public link management available for a disabled worker without enabling downloads', async () => {
    enableDialogMethods();
    const requests: {url:string;method:string;body?:string}[] = [];
    let revoked = false;
    vi.stubGlobal('fetch', vi.fn(async (input:string, init?:RequestInit) => {
      const url = new URL(String(input), 'https://ui.test');
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({url:url.pathname + url.search,method,body:typeof init?.body==='string'?init.body:undefined});
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated:true,profiles:['default'],actor:{telegram_user_id:1,profile:'default',worker_route:'local'},
      }),{status:200});
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({items:[
        {name:'local',url:'http://worker-local',public_url:'https://local.files.test',enabled:true},
        {name:'remote-1',url:'http://worker-remote',public_url:'https://remote.files.test',enabled:false},
      ]}),{status:200});
      if (url.pathname.endsWith('/profiles/local') || url.pathname.endsWith('/profiles/remote-1')) return new Response(JSON.stringify({
        profiles:[{name:'default',workers:['local','remote-1']}],
        runtime_readiness:{checked_at:'2026-11-01T00:00:00Z',workers:[
          {name:'local',status:'success',checked_at:'now',reason_code:''},
          {name:'remote-1',status:'success',checked_at:'now',reason_code:''},
        ],cells:[
          {worker:'local',profile:null,runtime:'storage',status:'ready',checked_at:'now',reason_code:''},
          {worker:'remote-1',profile:null,runtime:'storage',status:'ready',checked_at:'now',reason_code:''},
          {worker:'remote-1',profile:null,runtime:'rclone_storage',status:'ready',checked_at:'now',reason_code:''},
          {worker:'remote-1',profile:'default',runtime:'download',status:'ready',checked_at:'now',reason_code:''},
        ]},
      }),{status:200});
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({current_folder:null,breadcrumbs:[],folders:[],items:[],total_folders:0,total_items:0}),{status:200});
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({path:'/workspace',items:[]}),{status:200});
      if (url.pathname.endsWith('/storage/download-links')) return new Response(JSON.stringify({items:
        url.searchParams.get('worker')==='remote-1' && !revoked ? [{
          id:'disabled-worker-link',worker:'remote-1',relative_path:'archive/retained.zip',file_name:'retained.zip',provider:'telegram',job_id:'old-job',created_at:'2026-11-01T00:00:00Z',url:'https://remote.files.test/public/download/token',
        }] : []
      }),{status:200});
      if (url.pathname.includes('/storage/download-links/') && method==='POST') {
        revoked = true;
        return new Response(JSON.stringify({cleanup_status:'deleted'}),{status:200});
      }
      if (url.pathname.endsWith('/jobs/metrics')) return new Response(JSON.stringify({}),{status:200});
      if (url.pathname.endsWith('/jobs')) return new Response(JSON.stringify({items:[]}),{status:200});
      return new Response(JSON.stringify({items:[]}),{status:200});
    }));
    await restoreFullSession();
    render(StoragePage);

    const workerPicker = await screen.findByLabelText('Worker target') as HTMLSelectElement;
    await fireEvent.change(workerPicker, {target:{value:'remote-1'}});
    expect(await screen.findByText('retained.zip')).toBeTruthy();
    expect(await screen.findByText(/Worker nonaktif untuk job baru/)).toBeTruthy();
    expect(requests.some((request)=>request.url==='/api/v1/storage/download-links?worker=remote-1')).toBe(true);
    await fireEvent.click(screen.getByRole('tab',{name:'Rclone'}));
    expect((await screen.findByRole('button',{name:'Upload ke folder ini'}) as HTMLButtonElement).disabled).toBe(true);
    expect(requests.some((request)=>request.url.startsWith('/api/v1/storage/downloads')&&request.method==='POST')).toBe(false);

    await fireEvent.click(screen.getByRole('button',{name:'Cabut & hapus file'}));
    expect(await screen.findByRole('heading',{name:'Cabut link dan hapus file worker?'})).toBeTruthy();
    await fireEvent.click(screen.getAllByRole('button',{name:'Cabut & hapus file'})[1]);
    await waitFor(() => expect(requests.some((request)=>request.url.includes('/storage/download-links/disabled-worker-link/revoke?worker=remote-1')&&request.method==='POST')).toBe(true));
  },15000);

  it('syncs the selected worker using only a profile with ready Storage and Upload evidence', async () => {
    enableDialogMethods();
    const requests: {url:string;method:string;body?:string}[] = [];
    let submitted = false;
    const syncJob = {
      id:'sync-job-1', kind:'storage_sync', profile:'default', worker:'local',
      actor_user_id:1, status:'running', created_at:'2026-11-01T00:00:00Z',
      payload:{channel_id:123}, progress:{phase:'exporting',message:'Mengekspor seluruh riwayat channel Storage',indeterminate:true},
    };
    vi.stubGlobal('fetch', vi.fn(async (input:string, init?:RequestInit) => {
      const url = new URL(String(input), 'https://ui.test');
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({url:url.pathname,method,body:typeof init?.body==='string'?init.body:undefined});
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated:true,profiles:['default'],actor:{telegram_user_id:1,profile:'default',worker_route:'local'},
      }),{status:200});
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({items:[{name:'local',url:'http://worker',enabled:true}]}),{status:200});
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles:[{name:'default',workers:['local']},{name:'archive',workers:['local']}],
        runtime_readiness:{checked_at:'2026-11-01T00:00:00Z',workers:[{name:'local',status:'success',checked_at:'2026-11-01T00:00:00Z',reason_code:''}],cells:[
          {worker:'local',profile:'default',runtime:'storage',status:'ready',checked_at:'now',reason_code:''},
          {worker:'local',profile:'default',runtime:'upload',status:'ready',checked_at:'now',reason_code:''},
          {worker:'local',profile:'archive',runtime:'storage',status:'ready',checked_at:'now',reason_code:''},
          {worker:'local',profile:'archive',runtime:'upload',status:'not_ready',checked_at:'now',reason_code:'TDL_ACCESS_NOT_VERIFIED'},
        ]},
      }),{status:200});
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({current_folder:null,breadcrumbs:[],folders:[],items:[],total_folders:0,total_items:0}),{status:200});
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({path:'/workspace',items:[]}),{status:200});
      if (url.pathname.endsWith('/storage/sync') && method==='POST') {
        submitted = true;
        return new Response(JSON.stringify({id:syncJob.id}),{status:200});
      }
      if (url.pathname.endsWith('/jobs/metrics')) return new Response(JSON.stringify({}),{status:200});
      if (url.pathname.endsWith('/jobs') && (url.searchParams.get('kind')||'').split(',').includes('storage_sync')) {
        return new Response(JSON.stringify({items:submitted?[syncJob]:[]}),{status:200});
      }
      if (url.pathname.endsWith('/jobs/sync-job-1/events')) return new Response(JSON.stringify({items:[{sequence:3,event_type:'completed',status:'succeeded',result:{value:{catalog:{recovered:1,updated:2,restored:3,deleted:0,deletion_held:4}}}}]}),{status:200});
      if (url.pathname.endsWith('/jobs/sync-job-1/log-snapshot')) return new Response(JSON.stringify({log:{lines:[]}}),{status:200});
      if (url.pathname.endsWith('/jobs/sync-job-1')) return new Response(JSON.stringify({
        ...syncJob,status:'succeeded',result:{value:{messages_scanned:5,history_complete:false,catalog:{recovered:1,updated:2,restored:3,deleted:0,deletion_held:4}}},
      }),{status:200});
      return new Response(JSON.stringify({items:[]}),{status:200});
    }));
    await restoreFullSession();
    render(StoragePage);

    const profileSelect = await screen.findByLabelText('Profil sumber') as HTMLSelectElement;
    expect([...profileSelect.options].map((option)=>option.value)).toEqual(['default']);
    await fireEvent.click(screen.getByRole('button',{name:'Sinkronkan sekarang'}));
    expect(await screen.findByText('Mengekspor seluruh riwayat channel Storage')).toBeTruthy();

    const syncRequest = requests.find((request)=>request.url.endsWith('/storage/sync')&&request.method==='POST');
    expect(JSON.parse(syncRequest?.body||'{}')).toEqual({worker:'local',profile:'default'});
    window.dispatchEvent(new CustomEvent('tme3:job-finished',{detail:{jobIds:['sync-job-1']}}));
    expect(await screen.findByText(/1 dipulihkan, 2 diperbarui, 3 dari Trash dipulihkan, 0 dihapus, 4 penghapusan ditahan/)).toBeTruthy();
    await fireEvent.click(screen.getByRole('button',{name:'Toggle detail progress'}));
    await fireEvent.click(screen.getByRole('button',{name:'Buka Report Lengkap'}));
    expect(await screen.findByText('Detail storage sync')).toBeTruthy();
    await fireEvent.click(screen.getByText('Raw JSON (Debug)'));
    expect(await screen.findByText(/"recovered": 1/)).toBeTruthy();
  }, 15000);

  it('closes file details from the close button, backdrop, and Escape', async () => {
    stubStorageFile();
    render(StoragePage);

    const fileButton = await screen.findByRole('button', {name:/^report\.pdf/});
    await fireEvent.click(fileButton);
    let dialog = await screen.findByRole('dialog', {name:'Detail file'});
    const closeButton = screen.getByRole('button', {name:'Tutup detail file'});
    expect(closeButton.parentElement?.className).toContain('sticky');
    expect(closeButton.parentElement?.className).toContain('top-0');
    expect(document.activeElement).toBe(closeButton);

    await fireEvent.click(dialog);
    expect(screen.getByRole('dialog', {name:'Detail file'})).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', {name:'Kirim Telegram'}));
    expect(await screen.findByText('report.pdf dikirim ke Telegram.')).toBeTruthy();
    expect(screen.getByRole('dialog', {name:'Detail file'})).toBeTruthy();
    await fireEvent.click(closeButton);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.activeElement).toBe(fileButton);

    await fireEvent.click(fileButton);
    dialog = await screen.findByRole('dialog', {name:'Detail file'});
    const backdrop = screen.getByRole('button', {name:'Tutup detail file melalui latar'});
    await fireEvent.click(backdrop);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.activeElement).toBe(fileButton);

    await fireEvent.click(fileButton);
    dialog = await screen.findByRole('dialog', {name:'Detail file'});
    await fireEvent.keyDown(dialog, {key:'Escape'});
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.activeElement).toBe(fileButton);
  }, 15000);

  it('keeps keyboard focus inside the Storage detail dialog', async () => {
    stubStorageFile();
    render(StoragePage);

    await fireEvent.click(await screen.findByRole('button', {name:/^report\.pdf/}));
    const dialog = await screen.findByRole('dialog', {name:'Detail file'});
    const closeButton = screen.getByRole('button', {name:'Tutup detail file'});
    await fireEvent.keyDown(closeButton, {key:'Tab', shiftKey:true});

    expect(dialog.contains(document.activeElement)).toBe(true);
    expect(document.activeElement).toBe(screen.getByRole('button', {name:'Pindahkan ke Trash'}));

    await fireEvent.keyDown(document.activeElement!, {key:'Tab'});
    expect(document.activeElement).toBe(closeButton);
  }, 15000);

  it('browses rclone read-only under the selected worker and configured readiness snapshot', async () => {
    enableDialogMethods();
    const requests: { path:string; method:string; url:URL }[] = [];
    const fetcher = vi.fn(async (input:string, init?:RequestInit) => {
      const url = new URL(String(input), 'https://ui.test');
      const method=(init?.method||'GET').toUpperCase();
      requests.push({path:url.pathname,method,url});
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated:true,profiles:['default'],actor:{telegram_user_id:1,profile:'default',worker_route:'local'},
      }),{status:200});
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({items:[{name:'local',url:'http://worker',enabled:true}]}),{status:200});
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles:[{name:'default',workers:['local']}],runtime_readiness:{checked_at:'now',
          workers:[{name:'local',status:'success',checked_at:'now',reason_code:''}],
          cells:[{worker:'local',profile:null,runtime:'rclone_storage',status:'ready',checked_at:'now',reason_code:''}]},
      }),{status:200});
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({current_folder:null,breadcrumbs:[],folders:[],items:[],total_folders:0,total_items:0}),{status:200});
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({items:[]}),{status:200});
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({path:'/workspace',items:[]}),{status:200});
      if (url.pathname.endsWith('/storage/rclone/browser')) {
        const nested=url.searchParams.get('path')==='docs';
        return new Response(JSON.stringify({path:nested?'docs':'',breadcrumbs:nested?['docs']:[],limit:100,offset:0,total:nested?1:1,
          trash_supported:false,permanent_delete_supported:false,
          items:nested?[{name:'report.txt',path:'docs/report.txt',is_dir:false,size:12,updated_at:''}]:[{name:'docs',path:'docs',is_dir:true,size:0,updated_at:''}]}),{status:200});
      }
      return new Response(JSON.stringify({items:[]}),{status:200});
    });
    vi.stubGlobal('fetch',fetcher);
    await restoreFullSession();
    render(StoragePage);
    await fireEvent.click(await screen.findByRole('tab',{name:'Rclone'}));
    expect(await screen.findByText('Remote rclone')).toBeTruthy();
    await screen.findByRole('button',{name:/^docs/});
    await fireEvent.click(screen.getByRole('checkbox',{name:'Pilih folder docs'}));
    expect((screen.getByRole('button',{name:'Hapus tidak didukung'}) as HTMLButtonElement).disabled).toBe(true);
    await fireEvent.click(screen.getByRole('checkbox',{name:'Pilih folder docs'}));
    await fireEvent.click(await screen.findByRole('button',{name:/^docs/}));
    expect(await screen.findByText('report.txt')).toBeTruthy();
    expect(requests.some(item=>item.path.endsWith('/storage/rclone/browser')&&item.url.searchParams.get('worker')==='local')).toBe(true);
    expect(requests.some(item=>item.path.endsWith('/storage/rclone/browser')&&item.url.searchParams.get('path')==='docs')).toBe(true);
    await fireEvent.click(screen.getByRole('button',{name:'Root'}));
    await fireEvent.click(await screen.findByRole('button',{name:'Pilih tujuan'}));
    await fireEvent.click(screen.getByRole('button',{name:'Upload ke folder ini'}));
    expect(screen.getByText('Tujuan rclone').parentElement?.textContent).toContain('docs');
    const transfer=screen.getByLabelText('Transfer') as HTMLSelectElement;
    expect(transfer.value).toBe('copy');
    await fireEvent.change(transfer,{target:{value:'move'}});
    const moveConfirmation=screen.getByLabelText(/Saya memahami file Workspace akan dihapus/);
    expect((moveConfirmation as HTMLInputElement).checked).toBe(false);
    await fireEvent.click(moveConfirmation);
    expect((moveConfirmation as HTMLInputElement).checked).toBe(true);
    expect(requests.every(item=>item.method==='GET'||item.path.endsWith('/auth/browser/session')||item.path.endsWith('/profiles/local'))).toBe(true);
  },15000);

  it('lists rclone remotes with type badges, switches remote at root, and syncs remote with upload modal', async () => {
    enableDialogMethods();
    const browserCalls: { remote: string | null; path: string | null }[] = [];
    const uploadBodies: Record<string, unknown>[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = new URL(String(input), 'https://ui.test');
      const method = (init?.method || 'GET').toUpperCase();
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true, profiles: ['default'], actor: { telegram_user_id: 1, profile: 'default', worker_route: 'local' },
      }), { status: 200 });
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({ items: [{ name: 'local', url: 'http://worker', enabled: true }] }), { status: 200 });
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'] }],
        runtime_readiness: {
          checked_at: 'now',
          workers: [{ name: 'local', status: 'success', checked_at: 'now', reason_code: '' }],
          cells: [{ worker: 'local', profile: null, runtime: 'rclone_storage', status: 'ready', checked_at: 'now', reason_code: '' }],
        },
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({ current_folder: null, breadcrumbs: [], folders: [], items: [], total_folders: 0, total_items: 0 }), { status: 200 });
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({
        path: '/workspace',
        items: [{ name: 'clip', path: '/workspace/clip', kind: 'directory', files: 1, directories: 0 }],
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/remotes')) return new Response(JSON.stringify({
        worker: 'local',
        default_remote: 'googledrive',
        items: [
          { name: 'googledrive', type: 'drive' },
          { name: 'pikpak', type: 'webdav' },
          { name: 'worker1', type: 'ftp' },
        ],
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/browser')) {
        const remote = url.searchParams.get('remote');
        const path = url.searchParams.get('path');
        browserCalls.push({ remote, path });
        return new Response(JSON.stringify({
          path: path || '',
          breadcrumbs: [],
          items: remote === 'pikpak'
            ? [{ name: 'Movies', path: 'Movies', is_dir: true, size: 0, updated_at: 'now' }]
            : [{ name: 'DriveRoot', path: 'DriveRoot', is_dir: true, size: 0, updated_at: 'now' }],
          total: 1, limit: 100, offset: 0,
        }), { status: 200 });
      }
      if (url.pathname.endsWith('/storage/rclone/folder-summaries')) return new Response(JSON.stringify({ path: '', summaries: [] }), { status: 200 });
      if (url.pathname.endsWith('/storage/uploads') && method === 'POST') {
        uploadBodies.push(JSON.parse(String(init?.body || '{}')));
        return new Response(JSON.stringify({ id: 'upload-1' }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSession();
    render(StoragePage);
    await fireEvent.click(await screen.findByRole('tab', { name: 'Rclone' }));

    const remoteSelect = await screen.findByLabelText('Pilih cloud Rclone') as HTMLSelectElement;
    await waitFor(() => expect(remoteSelect.value).toBe('googledrive'));
    expect(remoteSelect.textContent).toContain('Google Drive');
    expect(remoteSelect.textContent).toContain('WebDAV');
    expect(remoteSelect.textContent).toContain('FTP');
    expect(await screen.findByText('DriveRoot')).toBeTruthy();

    await fireEvent.change(remoteSelect, { target: { value: 'pikpak' } });
    expect(await screen.findByText('Movies')).toBeTruthy();
    expect(browserCalls.some((call) => call.remote === 'pikpak' && call.path === '')).toBe(true);

    await fireEvent.click(screen.getByRole('button', { name: 'Upload ke folder ini' }));
    const uploadRemoteSelect = await screen.findByLabelText('Cloud tujuan Rclone') as HTMLSelectElement;
    expect(uploadRemoteSelect.value).toBe('pikpak');
    await fireEvent.change(uploadRemoteSelect, { target: { value: 'worker1' } });
    expect(remoteSelect.value).toBe('worker1');

    await fireEvent.click(await screen.findByRole('radio', { name: 'Pilih clip' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai upload' }));
    await waitFor(() => expect(uploadBodies).toHaveLength(1));
    expect(uploadBodies[0]).toMatchObject({
      provider: 'rclone',
      rclone_remote: 'worker1',
      rclone_path: '',
      worker: 'local',
    });
  }, 15000);

  it('shows Konfigurasi Rclone tab, direct Hapus permanen on active items, and TeraBox Recycle Bin warning on purge', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = new URL(String(input), 'https://ui.test');
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true, profiles: ['default'], actor: { telegram_user_id: 1, profile: 'default', worker_route: 'local' },
      }), { status: 200 });
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({ items: [{ name: 'local', url: 'http://worker', enabled: true }] }), { status: 200 });
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'] }],
        runtime_readiness: {
          checked_at: '2026-11-01T00:00:00Z',
          workers: [{ name: 'local', status: 'success', checked_at: 'now', reason_code: '' }],
          cells: [{ worker: 'local', profile: null, runtime: 'rclone_storage', status: 'ready', checked_at: 'now', reason_code: '' }],
        },
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({ current_folder: null, breadcrumbs: [], folders: [], items: [], total_folders: 0, total_items: 0 }), { status: 200 });
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/remotes')) return new Response(JSON.stringify({
        worker: 'local',
        default_remote: 'terabox',
        items: [{ name: 'terabox', type: 'terabox' }],
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/browser')) return new Response(JSON.stringify({
        path: '',
        breadcrumbs: [],
        backend_type: 'terabox',
        trash_supported: false,
        permanent_delete_supported: true,
        items: [{ name: 'video.mp4', path: 'video.mp4', is_dir: false, size: 1234, updated_at: 'now' }],
        total: 1,
        limit: 100,
        offset: 0,
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/folder-summaries')) return new Response(JSON.stringify({ path: '', summaries: [] }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/config')) return new Response(JSON.stringify({
        remotes: [{ name: 'terabox', type: 'terabox', options: { cookie: '***TERSUSUN***' }, secret_keys: ['cookie'], managed: true }],
        masked_ini: '[terabox]\ntype = terabox\ncookie = ***TERSUSUN***\n',
        sha256: 'abc',
        managed_terabox_remote: 'terabox',
        secret_sentinel: '***TERSUSUN***',
        terabox_session: { configured: true, needs_replacement: false },
      }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    enableDialogMethods();
    await restoreFullSession();
    render(StoragePage);

    expect(await screen.findByRole('tab', { name: 'Konfigurasi Rclone' })).toBeTruthy();

    await fireEvent.click(screen.getByRole('tab', { name: 'Rclone' }));
    expect(await screen.findByText('video.mp4')).toBeTruthy();

    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih file video.mp4' }));
    const purgeBtn = await screen.findByRole('button', { name: 'Hapus permanen' });
    await fireEvent.click(purgeBtn);

    expect(await screen.findByText(/PERINGATAN TERABOX/i)).toBeTruthy();
    expect(screen.getByText(/SELURUH Recycle Bin/i)).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: 'Batal' }));
    await fireEvent.click(screen.getByRole('tab', { name: 'Konfigurasi Rclone' }));
    expect(await screen.findByText('Manajer Konfigurasi Rclone')).toBeTruthy();
    expect(screen.queryByText('Aktivitas Storage Telegram')).toBeNull();
    expect(screen.queryByText('Aktivitas Storage Rclone')).toBeNull();
    expect(screen.queryByText('Transfer antar endpoint Storage')).toBeNull();
  }, 15000);

  it('shows a single Job Monitor per active Storage tab and omits it on Konfigurasi Rclone', async () => {
    const jobKindRequests: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = new URL(String(input), 'https://ui.test');
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true,
        profiles: ['default'],
        actor: { telegram_user_id: 1, profile: 'default', worker_route: 'local' },
      }), { status: 200 });
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({ items: [{ name: 'local', url: 'http://worker', enabled: true }] }), { status: 200 });
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'] }],
        runtime_readiness: { checked_at: 'now', workers: [], cells: [] },
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({ current_folder: null, breadcrumbs: [], folders: [], items: [], total_folders: 0, total_items: 0 }), { status: 200 });
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({ path: '/workspace', items: [] }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/remotes')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.pathname.endsWith('/storage/transfer/endpoints')) return new Response(JSON.stringify({ remotes: [], workers: ['local'], default_worker: 'local', telegram: { configured: false, label: 'Telegram Storage' } }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/config')) return new Response(JSON.stringify({ remotes: [], masked_ini: '', sha256: 'abc', managed_terabox_remote: 'terabox', secret_sentinel: '***', terabox_session: { configured: false, needs_replacement: false } }), { status: 200 });
      if (url.pathname.endsWith('/jobs/metrics')) return new Response(JSON.stringify({}), { status: 200 });
      if (url.pathname.endsWith('/jobs')) {
        const k = url.searchParams.get('kind') || '';
        if (k) jobKindRequests.push(k);
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSession();
    render(StoragePage);

    expect(await screen.findByText('Aktivitas Storage Telegram')).toBeTruthy();
    expect(screen.queryByText('Aktivitas Storage Rclone')).toBeNull();
    expect(screen.queryByText('Transfer antar endpoint Storage')).toBeNull();
    await waitFor(() => expect(jobKindRequests).toContain('storage_download,storage_upload,storage_sync'));

    await fireEvent.click(screen.getByRole('tab', { name: 'Rclone' }));
    expect(await screen.findByText('Aktivitas Storage Rclone')).toBeTruthy();
    expect(screen.queryByText('Aktivitas Storage Telegram')).toBeNull();
    await waitFor(() => expect(jobKindRequests).toContain('storage_download,storage_upload,storage_rclone_manage'));

    await fireEvent.click(screen.getByRole('tab', { name: 'Transfer' }));
    expect(await screen.findByText('Transfer antar endpoint Storage')).toBeTruthy();
    expect(screen.queryByText('Aktivitas Storage Rclone')).toBeNull();
    await waitFor(() => expect(jobKindRequests).toContain('storage_transfer'));

    await fireEvent.click(screen.getByRole('tab', { name: 'Konfigurasi Rclone' }));
    expect(await screen.findByText('Manajer Konfigurasi Rclone')).toBeTruthy();
    expect(screen.queryByText('Aktivitas Storage Telegram')).toBeNull();
    expect(screen.queryByText('Aktivitas Storage Rclone')).toBeNull();
    expect(screen.queryByText('Transfer antar endpoint Storage')).toBeNull();
  }, 15000);

  it('standardizes Telegram Storage multi-select with pagination, block select, preserved selections, recursive size summaries, and scoped actions', async () => {
    window.history.replaceState({}, '', '/');
    enableDialogMethods();
    const moveRequests: Record<string, unknown>[] = [];
    const trashRequests: Record<string, unknown>[] = [];
    const restoreRequests: Record<string, unknown>[] = [];

    const activeFolders = [
      {
        id: 101, parent_id: null, name: 'Alpha', path: 'Alpha', status: 'active',
        updated_at: '2026-11-01T00:00:00Z', file_count: 2, folder_count: 0,
        size_bytes: 1024, size_complete: true,
      },
      {
        id: 102, parent_id: null, name: 'Beta', path: 'Beta', status: 'active',
        updated_at: '2026-11-02T00:00:00Z', file_count: 3, folder_count: 1,
        size_bytes: 2048, size_complete: false,
      },
    ];
    const activeItems = Array.from({ length: 10 }, (_, idx) => ({
      id: 200 + idx,
      display_name: `doc-${String(idx + 1).padStart(2, '0')}.pdf`,
      original_name: `doc-${String(idx + 1).padStart(2, '0')}.pdf`,
      file_size: idx === 9 ? 2 * 1024 * 1024 * 1024 : 512,
      mime_type: 'application/pdf',
      uploaded_at: `2026-11-${String(idx + 1).padStart(2, '0')}T00:00:00Z`,
      updated_at: `2026-11-${String(idx + 1).padStart(2, '0')}T00:00:00Z`,
      status: 'active',
    }));
    const trashItems = [
      {
        id: 301, display_name: 'deleted-a.txt', original_name: 'deleted-a.txt',
        file_size: 256, mime_type: 'text/plain', uploaded_at: '2026-11-01T00:00:00Z', status: 'trashed',
      },
      {
        id: 302, display_name: 'deleted-b.txt', original_name: 'deleted-b.txt',
        file_size: 512, mime_type: 'text/plain', uploaded_at: '2026-11-02T00:00:00Z', status: 'trashed',
      },
    ];

    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = new URL(String(input), 'https://ui.test');
      const method = (init?.method || 'GET').toUpperCase();
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true, profiles: ['default'], actor: { telegram_user_id: 1, profile: 'default', worker_route: 'local' },
      }), { status: 200 });
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({ items: [{ name: 'local', url: 'http://worker', enabled: true }] }), { status: 200 });
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'] }],
        runtime_readiness: { checked_at: 'now', workers: [], cells: [] },
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/browser')) {
        const currentScope = url.searchParams.get('scope') || 'current';
        if (currentScope === 'trash') {
          return new Response(JSON.stringify({
            current_folder: null, breadcrumbs: [], folders: [], items: trashItems,
            total_folders: 0, total_items: trashItems.length,
          }), { status: 200 });
        }
        return new Response(JSON.stringify({
          current_folder: null, breadcrumbs: [], folders: activeFolders, items: activeItems,
          total_folders: activeFolders.length, total_items: activeItems.length,
        }), { status: 200 });
      }
      if (url.pathname.endsWith('/storage/folders/tree')) {
        return new Response(JSON.stringify({ items: activeFolders }), { status: 200 });
      }
      if (url.pathname.endsWith('/storage/actions/move') && method === 'POST') {
        moveRequests.push(JSON.parse(String(init?.body || '{}')));
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      if (url.pathname.endsWith('/storage/actions/trash') && method === 'POST') {
        trashRequests.push(JSON.parse(String(init?.body || '{}')));
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      if (url.pathname.endsWith('/storage/actions/restore') && method === 'POST') {
        restoreRequests.push(JSON.parse(String(init?.body || '{}')));
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSession();
    render(StoragePage);

    expect(await screen.findByText('Alpha')).toBeTruthy();
    // Pagination defaults to 10 per page -> 12 total items = 2 pages
    expect(screen.getByTestId('telegram-pagination').textContent).toContain('Menampilkan 1–10 dari 12');

    // Select current page (10 items) and verify partial size marker from incomplete Beta folder
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih halaman ini (10)' }));
    const bar = screen.getByTestId('telegram-selection-bar');
    expect(bar.textContent).toContain('10 item dipilih');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(bar.textContent).toContain('(parsial)');

    // Select all matching (12 items across both pages)
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih semua hasil (12)' }));
    expect(screen.getByTestId('telegram-selection-bar').textContent).toContain('12 item dipilih');

    // Clear and test Shift+Click block select on complete folder Alpha + doc-01..doc-02
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    expect(screen.queryByTestId('telegram-selection-bar')).toBeNull();

    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih folder Alpha' }));
    // Complete folder only -> 1024 B = 1.0 KB, not partial
    expect(screen.getByTestId('telegram-selection-bar').getAttribute('data-partial')).toBe('false');
    expect(screen.getByTestId('telegram-selection-bar').textContent).toContain('1 item dipilih');
    expect(screen.getByTestId('telegram-selection-bar').textContent).toContain('1.0 KB');

    // Shift+Click doc-02.pdf -> selects Alpha, Beta, doc-01.pdf, doc-02.pdf (4 items, now partial due to Beta)
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih file doc-02.pdf' }), { shiftKey: true });
    expect(screen.getByTestId('telegram-selection-bar').textContent).toContain('4 item dipilih');
    expect(screen.getByTestId('telegram-selection-bar').getAttribute('data-partial')).toBe('true');

    // Preserve selection across pagination, search, size filter, and sort order
    await fireEvent.click(screen.getByRole('button', { name: /Berikutnya/ }));
    expect(await screen.findByText('doc-10.pdf')).toBeTruthy();
    expect(screen.getByTestId('telegram-selection-bar').textContent).toContain('4 item dipilih');

    // Also select doc-10.pdf via pointer-drag on page 2
    const rowsPage2 = screen.getAllByTestId('telegram-storage-row');
    await fireEvent.pointerDown(rowsPage2[0], { button: 0, pointerType: 'mouse', isPrimary: true });
    await fireEvent.pointerEnter(rowsPage2[1]);
    await fireEvent.pointerUp(window);
    expect(screen.getByTestId('telegram-selection-bar').textContent).toContain('6 item dipilih');

    // Search narrows visible entries, selection remains 6
    await fireEvent.input(screen.getByPlaceholderText('Cari file atau folder...'), { target: { value: 'doc-10' } });
    expect(screen.getByTestId('telegram-selection-bar').textContent).toContain('6 item dipilih');

    // Clear search and apply size filter (> 1 GiB) and sort order change, selection remains 6
    await fireEvent.input(screen.getByPlaceholderText('Cari file atau folder...'), { target: { value: '' } });
    await fireEvent.change(screen.getByLabelText('Filter ukuran Telegram'), { target: { value: 'large' } });
    expect(screen.getByTestId('telegram-selection-bar').textContent).toContain('6 item dipilih');
    await fireEvent.change(screen.getByDisplayValue('Nama'), { target: { value: 'size' } });
    expect(screen.getByTestId('telegram-selection-bar').textContent).toContain('6 item dipilih');

    // Move action submits all preserved selected items & folders
    await fireEvent.click(screen.getByRole('button', { name: 'Move' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Pindahkan' }));
    await waitFor(() => expect(moveRequests).toHaveLength(1));
    expect(moveRequests[0]).toEqual({
      item_ids: [200, 201, 208, 209],
      folder_ids: [101, 102],
      destination_folder_id: null,
    });

    // Switch to Recycle Bin and verify Restore scoped to selected items
    await fireEvent.click(screen.getByRole('button', { name: 'Recycle Bin' }));
    expect(await screen.findByText('deleted-a.txt')).toBeTruthy();
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih file deleted-a.txt' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Restore' }));
    await waitFor(() => expect(restoreRequests).toHaveLength(1));
    expect(restoreRequests[0]).toEqual({ item_ids: [301], folder_ids: [] });
  }, 15000);

  it('standardizes Rclone multi-select with ambiguous restrictions, recursive summaries, block select, preservation, and capability checks', async () => {
    window.history.replaceState({}, '', '/');
    enableDialogMethods();
    const downloadBodies: Record<string, unknown>[] = [];

    const rcloneItems = [
      { name: 'CompleteDir', path: 'CompleteDir', is_dir: true, size: 0, updated_at: '2026-11-01T00:00:00Z' },
      { name: 'PartialDir', path: 'PartialDir', is_dir: true, size: 0, updated_at: '2026-11-02T00:00:00Z' },
      { name: 'ambiguous.bin', path: 'ambiguous.bin', is_dir: false, size: 1024, updated_at: '2026-11-03T00:00:00Z', ambiguous: true },
      ...Array.from({ length: 9 }, (_, idx) => ({
        name: `clip-${String(idx + 1).padStart(2, '0')}.mp4`,
        path: `clip-${String(idx + 1).padStart(2, '0')}.mp4`,
        is_dir: false,
        size: idx === 8 ? 2 * 1024 * 1024 * 1024 : 1024 * 1024,
        updated_at: `2026-11-${String(idx + 4).padStart(2, '0')}T00:00:00Z`,
      })),
    ];

    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = new URL(String(input), 'https://ui.test');
      const method = (init?.method || 'GET').toUpperCase();
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true, profiles: ['default'], actor: { telegram_user_id: 1, profile: 'default', worker_route: 'local' },
      }), { status: 200 });
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({
        items: [{ name: 'local', url: 'http://worker', enabled: true }],
      }), { status: 200 });
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'] }],
        runtime_readiness: {
          checked_at: 'now',
          workers: [{ name: 'local', status: 'success', checked_at: 'now', reason_code: '' }],
          cells: [{ worker: 'local', profile: null, runtime: 'rclone_storage', status: 'ready', checked_at: 'now', reason_code: '' }],
        },
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({
        current_folder: null, breadcrumbs: [], folders: [], items: [], total_folders: 0, total_items: 0,
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.pathname.endsWith('/utility/tree')) return new Response(JSON.stringify({
        path: '/workspace',
        items: [{ name: 'downloads', path: '/workspace/downloads', kind: 'directory', files: 0, directories: 0 }],
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/remotes')) return new Response(JSON.stringify({
        worker: 'local', default_remote: 'gdrive', items: [{ name: 'gdrive', type: 'drive' }],
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/browser')) return new Response(JSON.stringify({
        path: '', breadcrumbs: [], items: rcloneItems, total: rcloneItems.length, limit: 100, offset: 0,
        trash_supported: true, permanent_delete_supported: false,
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/rclone/folder-summaries')) return new Response(JSON.stringify({
        path: '',
        summaries: [
          { path: 'CompleteDir', file_count: 1, folder_count: 0, size_bytes: 2 * 1024 * 1024, size_complete: true },
          { path: 'PartialDir', file_count: 2, folder_count: 1, size_bytes: 3 * 1024 * 1024, size_complete: false },
        ],
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/downloads') && method === 'POST') {
        downloadBodies.push(JSON.parse(String(init?.body || '{}')));
        return new Response(JSON.stringify({ id: 'dl-rclone-1' }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSession();
    render(StoragePage);
    await fireEvent.click(await screen.findByRole('tab', { name: 'Rclone' }));

    expect(await screen.findByText('CompleteDir')).toBeTruthy();
    expect(await screen.findByText('1 file · 0 folder · 2.0 MB')).toBeTruthy();

    // Ambiguous item is disabled and excluded from selectable counts (12 total, 1 ambiguous -> 11 selectable; page 1 has 9 selectable)
    const dupCheckbox = screen.getByRole('checkbox', { name: 'Pilih file ambiguous.bin' }) as HTMLInputElement;
    expect(dupCheckbox.disabled).toBe(true);
    expect(screen.getByTestId('rclone-pagination').textContent).toContain('Menampilkan 1–10 dari 12');
    expect(screen.getByRole('button', { name: 'Pilih halaman ini (9)' })).toBeTruthy();

    // Select all matching excludes ambiguous item -> 11 selected, partial due to PartialDir
    await fireEvent.click(screen.getByRole('button', { name: 'Pilih semua hasil (11)' }));
    const bar = screen.getByTestId('rclone-selection-bar');
    expect(bar.textContent).toContain('11 item dipilih');
    expect(bar.getAttribute('data-partial')).toBe('true');
    expect(dupCheckbox.checked).toBe(false);

    // Capability check preserved: trash_supported=true, permanent_delete_supported=false
    expect(screen.getByRole('button', { name: 'Pindahkan ke Trash' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Hapus permanen' })).toBeNull();

    // Clear, select CompleteDir (2.0 MB complete) -> not partial
    await fireEvent.click(screen.getByRole('button', { name: 'Bersihkan' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih folder CompleteDir' }));
    expect(screen.getByTestId('rclone-selection-bar').getAttribute('data-partial')).toBe('false');
    expect(screen.getByTestId('rclone-selection-bar').textContent).toContain('2.0 MB');

    // Shift+Click clip-02.mp4 -> selects CompleteDir, PartialDir, clip-01.mp4, clip-02.mp4 (skips ambiguous.bin in range)
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Pilih file clip-02.mp4' }), { shiftKey: true });
    expect(screen.getByTestId('rclone-selection-bar').textContent).toContain('4 item dipilih');
    expect(screen.getByTestId('rclone-selection-bar').getAttribute('data-partial')).toBe('true');
    expect(dupCheckbox.checked).toBe(false);

    // Preserve selection across pagination, search, size filter, and sort order
    await fireEvent.click(screen.getByRole('button', { name: /Berikutnya/ }));
    expect(await screen.findByText('clip-09.mp4')).toBeTruthy();
    expect(screen.getByTestId('rclone-selection-bar').textContent).toContain('4 item dipilih');

    // Pointer-drag on page 2 adds clip-08.mp4 and clip-09.mp4 -> 6 items
    const rowsPage2 = screen.getAllByTestId('rclone-storage-row');
    await fireEvent.pointerDown(rowsPage2[0], { button: 0, pointerType: 'mouse', isPrimary: true });
    await fireEvent.pointerEnter(rowsPage2[1]);
    await fireEvent.pointerUp(window);
    expect(screen.getByTestId('rclone-selection-bar').textContent).toContain('6 item dipilih');

    await fireEvent.input(screen.getByPlaceholderText('Cari di folder ini'), { target: { value: 'clip-09' } });
    expect(screen.getByTestId('rclone-selection-bar').textContent).toContain('6 item dipilih');
    await fireEvent.input(screen.getByPlaceholderText('Cari di folder ini'), { target: { value: '' } });
    await fireEvent.change(screen.getByLabelText('Filter ukuran Rclone'), { target: { value: 'large' } });
    expect(screen.getByTestId('rclone-selection-bar').textContent).toContain('6 item dipilih');

    // Download action submits only selected non-ambiguous entries
    await fireEvent.click(screen.getByRole('button', { name: 'Download 6 dipilih' }));
    await fireEvent.click(await screen.findByRole('radio', { name: 'Pilih downloads' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai download' }));
    await waitFor(() => expect(downloadBodies).toHaveLength(1));
    const sources = downloadBodies[0].rclone_sources as { path: string }[];
    expect(sources.map((s) => s.path)).toEqual([
      'CompleteDir', 'PartialDir', 'clip-01.mp4', 'clip-02.mp4', 'clip-08.mp4', 'clip-09.mp4',
    ]);
    expect(sources.some((s) => s.path === 'ambiguous.bin')).toBe(false);
  }, 15000);

  it('hides Konfigurasi Rclone tab, public links, readiness scan grid, and JobTable when embedded', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = new URL(String(input), 'https://ui.test');
      if (url.pathname.endsWith('/auth/browser/session')) return new Response(JSON.stringify({
        authenticated: true, profiles: ['default'], actor: { telegram_user_id: 1, profile: 'default', worker_route: 'local' },
      }), { status: 200 });
      if (url.pathname.endsWith('/workers')) return new Response(JSON.stringify({
        items: [{ name: 'local', url: 'http://worker', enabled: true }],
      }), { status: 200 });
      if (url.pathname.endsWith('/profiles/local')) return new Response(JSON.stringify({
        profiles: [{ name: 'default', workers: ['local'] }],
        runtime_readiness: { checked_at: 'now', workers: [], cells: [] },
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/browser')) return new Response(JSON.stringify({
        current_folder: null, breadcrumbs: [], folders: [], items: [], total_folders: 0, total_items: 0,
      }), { status: 200 });
      if (url.pathname.endsWith('/storage/folders/tree')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (url.pathname.endsWith('/storage/transfer/endpoints')) return new Response(JSON.stringify({
        remotes: [{ name: 'gdrive1', type: 'drive' }],
        workers: ['local'],
        default_worker: 'local',
        telegram: { configured: true, label: 'Telegram Storage' },
      }), { status: 200 });
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    await restoreFullSession();
    render(StoragePage, { embedded: true });

    expect(screen.getByRole('tab', { name: 'Telegram' })).toBeTruthy();
    expect(screen.getByRole('tab', { name: 'Rclone' })).toBeTruthy();
    expect(screen.getByRole('tab', { name: 'Transfer' })).toBeTruthy();
    expect(screen.queryByRole('tab', { name: 'Konfigurasi Rclone' })).toBeNull();
    expect(screen.queryByRole('heading', { name: 'Link unduhan publik' })).toBeNull();
    expect(screen.queryByRole('heading', { name: 'Kesiapan Storage' })).toBeNull();
    expect(screen.queryByText('Aktivitas Storage Telegram')).toBeNull();

    // Switching to Transfer tab in embedded mode renders the 2-step transfer wizard
    await fireEvent.click(screen.getByRole('tab', { name: 'Transfer' }));
    expect(await screen.findByTestId('transfer-wizard-steps')).toBeTruthy();
  }, 15000);
});
