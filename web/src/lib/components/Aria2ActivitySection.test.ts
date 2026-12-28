import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/svelte';

const mockApi = vi.hoisted(() => vi.fn());

vi.mock('$lib/api', () => ({ api: mockApi }));

import Aria2ActivitySection from './Aria2ActivitySection.svelte';
import { setGatewayMode } from '$lib/gateway-mode.svelte';

describe('Aria2ActivitySection', () => {
  beforeEach(() => {
    mockApi.mockReset();
    setGatewayMode('full');
  });

  afterEach(() => {
    cleanup();
    setGatewayMode('full');
  });

  it('shows active, queued, completed, and failed Aria2 quick-download tasks across enabled workers and refreshes on event', async () => {
    let phase = 0;
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') {
        return {
          items: [
            { name: 'bot.utama.naufix.space', enabled: true },
            { name: 'bot.worker2.naufix.space', enabled: true },
            { name: 'bot.disabled.naufix.space', enabled: false },
          ],
        };
      }
      if (path === '/workers/bot.utama.naufix.space/aria2/links/tasks') {
        return {
          items: [
            {
              gid: '0000000000000001',
              kind: 'direct',
              file_name: 'tribun-clip.mp4',
              status: phase === 0 ? 'waiting' : 'complete',
              completed_bytes: phase === 0 ? 0 : 1024,
              total_bytes: 1024,
              speed_bytes_per_second: 0,
              route: 'non',
              path: '/workspace/tribun-clip.mp4',
              updated_at: 200,
            },
          ],
        };
      }
      if (path === '/workers/bot.worker2.naufix.space/aria2/links/tasks') {
        return {
          items: [
            {
              gid: '0000000000000002',
              kind: 'bunkr',
              file_name: 'broken.bin',
              status: 'error',
              completed_bytes: 0,
              total_bytes: 0,
              speed_bytes_per_second: 0,
              error_code: '24',
              reason_code: 'HTTP_403',
              route: 'tor',
              path: '/workspace/broken.bin',
              updated_at: 100,
            },
          ],
        };
      }
      return { items: [] };
    });

    render(Aria2ActivitySection);

    expect(await screen.findByText('tribun-clip.mp4')).toBeTruthy();
    expect(screen.getByText('broken.bin')).toBeTruthy();
    expect(screen.getByText('1 aktif')).toBeTruthy();
    expect(screen.getByText(/HTTP_403/)).toBeTruthy();

    phase = 1;
    window.dispatchEvent(new CustomEvent('tme3:aria2-tasks-changed'));
    await waitFor(() => expect(screen.queryByText('1 aktif')).toBeNull());
    expect(await screen.findByText('selesai')).toBeTruthy();
  });

  it('skips worker queries in lite mode and surfaces partial worker errors on initial load', async () => {
    setGatewayMode('lite');
    render(Aria2ActivitySection);
    expect(mockApi).not.toHaveBeenCalled();

    cleanup();
    setGatewayMode('full');
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/workers') {
        return { items: [{ name: 'bot.worker3.naufix.space', enabled: true }] };
      }
      throw new Error('worker offline');
    });
    render(Aria2ActivitySection);
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(screen.getByText(/bot\.worker3\.naufix\.space/)).toBeTruthy();
  });
});
