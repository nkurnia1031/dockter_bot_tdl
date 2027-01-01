import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const mockApi = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({ api: mockApi }));

import WebRecorderPage from './WebRecorderPage.svelte';

describe('WebRecorderPage', () => {
  beforeEach(() => {
    mockApi.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('renders offline status and empty list when recorder service is unavailable', async () => {
    mockApi.mockResolvedValue({ available: false, tor_ready: false, active_jobs: 0, jobs: [] });
    render(WebRecorderPage);

    expect(await screen.findByText('Recorder Offline')).toBeTruthy();
    expect(screen.getByText('Belum ada job rekaman.')).toBeTruthy();
    expect(mockApi).toHaveBeenCalledWith('/web-recorder/status');
  });

  it('submits URL with optional cookies and renders active recording progress with cancel button', async () => {
    mockApi.mockImplementation(async (path: string) => {
      if (path === '/web-recorder/status') {
        return {
          available: true,
          tor_ready: true,
          active_jobs: 1,
          jobs: [
            {
              id: 'abc123',
              url: 'https://example.com/video-1',
              output_subdir: 'web-recordings',
              use_tor: true,
              has_cookies: true,
              state: 'recording',
              title: 'Episode 1',
              current_time: 65,
              duration: 394,
              percent: 16.5,
              width: 1280,
              height: 720,
              size_bytes: 5_242_880,
              output_file: '',
              filename: '',
              stopped_by: '',
              message: 'Merekam 1280x720...',
              error: '',
              created_at: '2027-01-01T13:00:00Z',
              updated_at: '2027-01-01T13:01:05Z'
            }
          ]
        };
      }
      if (path === '/web-recorder/jobs') {
        return { job: { id: 'def456', state: 'queued' } };
      }
      if (path === '/web-recorder/jobs/abc123/cancel') {
        return { job: { id: 'abc123', state: 'cancelled' } };
      }
      return {};
    });

    render(WebRecorderPage);
    expect(await screen.findByText('Episode 1')).toBeTruthy();
    expect(screen.getByText('Resolusi: 1280x720')).toBeTruthy();

    const urlsBox = screen.getByLabelText('URL Halaman Video (1 URL per baris)');
    await fireEvent.input(urlsBox, { target: { value: 'https://example.com/video-2' } });
    const cookieBox = screen.getByLabelText(/Cookie Sesi Opsional/i);
    await fireEvent.input(cookieBox, { target: { value: 'sid=xyz' } });

    await fireEvent.click(screen.getByRole('button', { name: 'Mulai Rekam' }));
    await waitFor(() => {
      expect(mockApi).toHaveBeenCalledWith(
        '/web-recorder/jobs',
        expect.objectContaining({ method: 'POST' })
      );
    });

    await fireEvent.click(screen.getByRole('button', { name: /Batal/i }));
    await waitFor(() => {
      expect(mockApi).toHaveBeenCalledWith('/web-recorder/jobs/abc123/cancel', {
        method: 'POST',
        body: '{}'
      });
    });
  });
});
