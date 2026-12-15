import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiMock = vi.fn();
const postMock = vi.fn();
const putMock = vi.fn();
const removeMock = vi.fn();

vi.mock('$lib/api', () => ({
  api: (...args: unknown[]) => apiMock(...args),
  post: (...args: unknown[]) => postMock(...args),
  put: (...args: unknown[]) => putMock(...args),
  remove: (...args: unknown[]) => removeMock(...args),
}));

import RcloneConfigManager from './RcloneConfigManager.svelte';

type TestDialogPrototype = { showModal?: () => void; close?: () => void };

function enableDialogMethods() {
  const prototype = HTMLDialogElement.prototype as unknown as TestDialogPrototype;
  prototype.showModal = function (this: HTMLDialogElement) { this.setAttribute('open', ''); };
  prototype.close = function (this: HTMLDialogElement) { this.removeAttribute('open'); };
}

describe('RcloneConfigManager', () => {
  afterEach(() => {
    cleanup();
    const prototype = HTMLDialogElement.prototype as unknown as TestDialogPrototype;
    delete prototype.showModal;
    delete prototype.close;
    vi.clearAllMocks();
  });

  const baseConfig = {
    remotes: [
      {
        name: 'terabox',
        type: 'terabox',
        options: { cookie: '***TERSUSUN***' },
        secret_keys: ['cookie'],
        managed: true,
      },
      {
        name: 'googledrive',
        type: 'drive',
        options: { client_id: 'cid-123', client_secret: '***TERSUSUN***', token: '***TERSUSUN***' },
        secret_keys: ['client_secret', 'token'],
        managed: false,
      },
    ],
    masked_ini:
      '[terabox]\ntype = terabox\ncookie = ***TERSUSUN***\n\n[googledrive]\ntype = drive\nclient_id = cid-123\nclient_secret = ***TERSUSUN***\ntoken = ***TERSUSUN***\n',
    sha256: 'abc123',
    managed_terabox_remote: 'terabox',
    secret_sentinel: '***TERSUSUN***',
    terabox_session: { configured: true, needs_replacement: false },
  };

  beforeEach(() => {
    enableDialogMethods();
    apiMock.mockImplementation((path: string) => {
      if (path === '/storage/rclone/config') return Promise.resolve(baseConfig);
      if (path === '/workers') {
        return Promise.resolve({
          items: [
            { name: 'bot.worker1.naufix.space', enabled: true },
            { name: 'bot.worker2.naufix.space', enabled: false },
          ],
        });
      }
      return Promise.resolve({});
    });
  });

  it('displays masked remotes, protects managed [terabox], and probes connection on selected worker', async () => {
    postMock.mockResolvedValueOnce({
      ok: true,
      worker: 'bot.worker1.naufix.space',
      remote: 'googledrive',
      backend_type: 'drive',
      items_count: 4,
    });

    render(RcloneConfigManager, { props: { worker: 'bot.worker1.naufix.space' } });

    expect(await screen.findByText('googledrive')).toBeTruthy();
    expect(screen.getByText('Dikelola otomatis dari Sesi TeraBox')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Hapus remote terabox' })).toBeNull();

    const probeBtn = screen.getByRole('button', { name: 'Tes Koneksi googledrive' });
    await fireEvent.click(probeBtn);

    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith('/storage/rclone/config/probe', {
        remote: 'googledrive',
        worker: 'bot.worker1.naufix.space',
      })
    );
    expect(await screen.findByText(/Terhubung · 4 item di root/)).toBeTruthy();
  });

  it('adds a manual remote via form, saves masked INI, and shows per-worker sync status', async () => {
    const updatedConfig = {
      ...baseConfig,
      remotes: [
        ...baseConfig.remotes,
        {
          name: 'terabox-cadangan',
          type: 'terabox',
          options: { cookie: '***TERSUSUN***', upload_threads: '2' },
          secret_keys: ['cookie'],
          managed: false,
        },
      ],
    };
    putMock.mockResolvedValue({
      config: updatedConfig,
      sync: {
        results: [
          { worker: 'bot.worker1.naufix.space', reachable: true, rclone_action: 'synced', errors: [] },
        ],
      },
    });

    render(RcloneConfigManager, { props: { worker: 'bot.worker1.naufix.space' } });
    await screen.findByText('googledrive');

    await fireEvent.click(screen.getByRole('button', { name: 'Tambah Remote' }));
    await fireEvent.input(screen.getByLabelText('Nama remote'), {
      target: { value: 'terabox-cadangan' },
    });
    await fireEvent.change(screen.getByLabelText('Tipe backend'), {
      target: { value: 'terabox' },
    });
    await fireEvent.input(screen.getByLabelText('Opsi cookie'), {
      target: { value: 'ndus-cadangan-abc' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan & Sinkronkan' }));

    await waitFor(() =>
      expect(putMock).toHaveBeenCalledWith('/storage/rclone/config/remotes/terabox-cadangan', {
        type: 'terabox',
        options: { cookie: 'ndus-cadangan-abc', upload_threads: '5' },
      })
    );
    expect(await screen.findByText(/bot\.worker1\.naufix\.space: tersinkron/)).toBeTruthy();

    // Save edited INI directly
    const iniBox = screen.getByLabelText('Editor INI rclone.conf') as HTMLTextAreaElement;
    expect(iniBox.value).toContain('***TERSUSUN***');
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan INI & Sinkronkan' }));
    await waitFor(() =>
      expect(putMock).toHaveBeenCalledWith('/storage/rclone/config/ini', {
        ini: expect.stringContaining('[googledrive]'),
      })
    );
  });

  it('allows updating Sesi TeraBox inline and triggers config reload', async () => {
    putMock.mockResolvedValue({
      configured: true,
      needs_replacement: false,
      rclone_sync: {
        results: [{ worker: 'bot.worker1.naufix.space', reachable: true, rclone_action: 'synced', errors: [] }],
      },
    });

    render(RcloneConfigManager, { props: { worker: 'bot.worker1.naufix.space' } });
    await screen.findByText(/Sesi TeraBox & Remote/);

    await fireEvent.input(screen.getByLabelText('Cookie NDUS TeraBox (Sinkron [terabox])'), {
      target: { value: 'ndus-baru-123' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan & Sinkron [terabox]' }));

    await waitFor(() =>
      expect(putMock).toHaveBeenCalledWith('/pikpak/terabox/session', { cookie: 'ndus-baru-123' })
    );
    expect(await screen.findByText(/bot\.worker1\.naufix\.space: tersinkron/)).toBeTruthy();
  });
});
