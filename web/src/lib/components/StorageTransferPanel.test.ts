import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import StorageTransferPanel from './StorageTransferPanel.svelte';

describe('StorageTransferPanel', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('browses dual explorers, adds multiple destinations, previews mixed routes, and submits transfer job', async () => {
    const requests: { url: string; method: string; body?: string }[] = [];

    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      requests.push({ url, method, body: typeof init?.body === 'string' ? init.body : undefined });

      if (url === '/api/v1/storage/transfer/endpoints') {
        return new Response(JSON.stringify({
          remotes: [
            { name: 'gdrive1', type: 'drive' },
            { name: 'gdrive2', type: 'drive' },
            { name: 'terabox', type: 'terabox' },
          ],
          workers: ['bot.utama.naufix.space', 'bot.worker1.naufix.space'],
          default_worker: 'bot.utama.naufix.space',
          telegram: { configured: true, label: 'Telegram Storage' },
        }), { status: 200 });
      }
      if (url.startsWith('/api/v1/storage/rclone/browser?')) {
        if (url.includes('remote=gdrive1')) {
          return new Response(JSON.stringify({
            items: [
              { name: 'Movie.mp4', path: 'Movie.mp4', is_dir: false, size: 1024 },
              { name: 'Extras', path: 'Extras', is_dir: true, size: 0 },
            ],
          }), { status: 200 });
        }
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      if (url === '/api/v1/storage/transfer/preview' && method === 'POST') {
        const parsed = JSON.parse(String(init?.body || '{}'));
        return new Response(JSON.stringify({
          mode: parsed.mode,
          worker: parsed.worker || 'bot.utama.naufix.space',
          worker_pinned: false,
          routes: [
            {
              destination_id: 'dest-1',
              destination: parsed.destinations[0],
              method: 'provider_side',
              relay_worker: 'bot.utama.naufix.space',
              label: 'Langsung di provider (drive)',
              note: 'Salin langsung antar-konfigurasi drive.',
            },
            ...(parsed.destinations[1] ? [{
              destination_id: 'dest-2',
              destination: parsed.destinations[1],
              method: 'worker_relay',
              relay_worker: 'bot.utama.naufix.space',
              label: 'Relay via bot.utama.naufix.space',
              note: 'Provider berbeda; data mengalir lewat bot.utama.naufix.space.',
            }] : []),
          ],
        }), { status: 200 });
      }
      if (url === '/api/v1/storage/transfer/jobs' && method === 'POST') {
        return new Response(JSON.stringify({
          id: 'xfer-12345678',
          kind: 'storage_transfer',
          status: 'queued',
          worker: 'bot.utama.naufix.space',
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }));

    render(StorageTransferPanel);

    // Wait for source file to load
    const checkbox = await screen.findByLabelText('Pilih sumber Movie.mp4');
    await fireEvent.click(checkbox);

    // Add first destination (gdrive2:/)
    await fireEvent.click(screen.getByRole('button', { name: 'Tambah tujuan ini' }));

    // Switch destination remote to terabox and add second destination
    const dstSelect = screen.getByLabelText('Remote tujuan') as HTMLSelectElement;
    await fireEvent.change(dstSelect, { target: { value: 'terabox' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Tambah tujuan ini' }));

    // Route preview shows both provider-side and relay badges
    await waitFor(() => {
      const previewBox = screen.getByTestId('transfer-route-preview');
      expect(previewBox.textContent).toContain('Langsung di provider');
      expect(previewBox.textContent).toContain('Relay: bot.utama.naufix.space');
    });

    // Submit transfer job
    await fireEvent.click(screen.getByRole('button', { name: 'Mulai Copy' }));

    expect(await screen.findByText(/Job transfer #xfer-123/)).toBeTruthy();
    const submitReq = requests.find((r) => r.url === '/api/v1/storage/transfer/jobs' && r.method === 'POST');
    expect(submitReq).toBeTruthy();
    const payload = JSON.parse(submitReq?.body || '{}');
    expect(payload.mode).toBe('copy');
    expect(payload.destinations).toHaveLength(2);
    expect(payload.items).toHaveLength(1);
  });
});
