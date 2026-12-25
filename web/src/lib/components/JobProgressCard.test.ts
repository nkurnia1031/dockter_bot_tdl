import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import JobProgressCard from './JobProgressCard.svelte';

describe('JobProgressCard', () => {
  afterEach(cleanup);

  it('shows current file, progress, speed, ETA and counters', () => {
    render(JobProgressCard, {
      job: {
        kind: 'download',
        status: 'running',
        profile: 'default',
        worker: 'local',
        created_at: new Date().toISOString(),
        progress: {
          phase: 'uploading',
          message: 'batch.json',
          batch: { name: 'batch.json', index: 1, total: 2, unit: 'json' },
          overall: { current: 3, total: 10, percent: 32, unit: 'files' },
          item: { name: 'archive.7z.001', index: 4, total: 10, size_bytes: 10485760, percent: 64 },
          transfer: { speed_bps: 1048576, eta_seconds: 12 },
          counters: { succeeded: 3, failed: 1, skipped: 0 },
          elapsed_seconds: 45
        }
      },
      onReport: vi.fn(),
      onLog: vi.fn(),
      onTerminate: vi.fn()
    });
    expect(screen.getByText('batch.json')).toBeTruthy();
    expect(screen.getByText('JSON 1/2')).toBeTruthy();
    expect(screen.getByText('File 4/10')).toBeTruthy();
    expect(screen.getByText('1.0 MB/dtk')).toBeTruthy();
    expect(screen.getByText('12 dtk')).toBeTruthy();
    expect(screen.getByText('3')).toBeTruthy();
    expect(screen.getByText('1')).toBeTruthy();
  });

  it('shows per-type media totals and distinct skip reasons without file lists', () => {
    render(JobProgressCard, {
      job: {
        id: 'media-summary-job',
        kind: 'utility',
        status: 'running',
        profile: 'default',
        worker: 'local',
        created_at: new Date().toISOString(),
        payload: { utility: 'media_pipeline' },
        progress: {
          phase: 'item_progress',
          message: 'Processing media',
          overall: { current: 2, total: 8, percent: 25, unit: 'files' },
          item: { name: 'private/clip.mkv', index: 2, total: 8, percent: 50 },
          counters: {
            succeeded: 2,
            failed: 0,
            skipped: 4,
            media: {
              scan_complete: true,
              video: { total: 5, running: 1, succeeded: 2, failed: 0, skipped: 2 },
              image: { total: 3, running: 0, succeeded: 0, failed: 0, skipped: 3 },
              skipped: {
                estimated_savings_below_threshold: 2,
                recode_output_exists: 3,
              },
            },
          },
        },
      },
      onReport: vi.fn(),
      onLog: vi.fn(),
      onTerminate: vi.fn(),
    });

    const summary = screen.getByRole('region', { name: 'Ringkasan konversi media' });
    expect(summary).toBeTruthy();
    expect(screen.getByText('Video: 5 total · 1 berjalan · 2 berhasil · 0 gagal')).toBeTruthy();
    expect(screen.getByText('Gambar: 3 total · 0 berjalan · 0 berhasil · 0 gagal')).toBeTruthy();
    expect(screen.getByText('Estimasi hemat ≤40%: 2')).toBeTruthy();
    expect(screen.getByText('Output _recode sudah ada: 3')).toBeTruthy();
    expect(summary.querySelector('ul, li')).toBeNull();
  });

  it('shows the relative Workspace path during direct chat delivery', () => {
    render(JobProgressCard, {
      job: {
        kind: 'chat_send', status: 'running', profile: 'default', worker: 'local',
        created_at: new Date().toISOString(),
        progress: {
          phase: 'uploading', message: 'Mengirim chapter.txt',
          overall: { current: 0, total: 1, percent: 0, unit: 'files' },
          item: { name: 'chapter.txt', path: 'Books/Volume 1/chapter.txt', index: 1, total: 1, profile: 'default', percent: 12 },
          transfer: {}, counters: { succeeded: 0, failed: 0, ambiguous: 0 },
        },
      },
      onReport: vi.fn(), onLog: vi.fn(), onTerminate: vi.fn(),
    });

    expect(screen.getByText('Books/Volume 1/chapter.txt')).toBeTruthy();
  });

  it('shows rclone transfer bytes and per-file plus batch progress', () => {
    render(JobProgressCard, {
      job: {
        kind:'storage_upload', status:'running', profile:'default', worker:'remote-1',
        created_at:new Date().toISOString(),
        progress:{
          phase:'uploading', message:'Mengupload archive.zip ke rclone',
          overall:{current:1,total:3,percent:42,files_current:1,files_total:3,bytes_current:1048576,bytes_total:4194304},
          item:{name:'archive.zip',index:2,total:3,percent:50,size_bytes:2097152},
          transfer:{bytes_current:1048576,bytes_total:2097152,speed_bps:524288,eta_seconds:2},
          counters:{succeeded:1,failed:0,skipped:0},
        },
      },
      onReport:vi.fn(), onLog:vi.fn(), onTerminate:vi.fn(),
    });

    expect(screen.getByText('File 2/3')).toBeTruthy();
    expect(screen.getByText('Batch 1/3 file')).toBeTruthy();
    expect(screen.getByText('1.0 MB / 4.0 MB batch')).toBeTruthy();
    expect(screen.getAllByText('archive.zip').length).toBeGreaterThan(0);
    expect(screen.getByText('1.0 MB / 2.0 MB')).toBeTruthy();
    expect(screen.getByText('512.0 KB/dtk')).toBeTruthy();
    expect(screen.getByText('2 dtk')).toBeTruthy();
  });

  it('shows every active Storage upload with its profile and file', () => {
    render(JobProgressCard, {
      job: {
        kind: 'storage_upload',
        status: 'running',
        profile: 'default',
        worker: 'local',
        created_at: new Date().toISOString(),
        progress: {
          phase: 'uploading',
          message: 'Mengupload archive.zip',
          active_items: [
            { profile: 'default', name: 'camera.zip', phase: 'uploading', percent: 35, size_bytes: 1000, bytes_current: 350 },
            { profile: 'archive', name: 'archive.zip', phase: 'uploading', percent: 72, size_bytes: 2000, bytes_current: 1440 }
          ]
        }
      },
      onReport: vi.fn(),
      onLog: vi.fn(),
      onTerminate: vi.fn()
    });

    expect(screen.getByText('Profil default')).toBeTruthy();
    expect(screen.getByText('camera.zip')).toBeTruthy();
    expect(screen.getByText('35%')).toBeTruthy();
    expect(screen.getByText('Profil archive')).toBeTruthy();
    expect(screen.getByText('archive.zip')).toBeTruthy();
    expect(screen.getByText('72%')).toBeTruthy();
  });

  it('shows indeterminate progress while a TDL upload has no byte telemetry', () => {
    render(JobProgressCard, {
      job: {
        kind: 'storage_upload',
        status: 'running',
        profile: 'default',
        worker: 'remote-1',
        created_at: new Date().toISOString(),
        progress: {
          phase: 'uploading',
          message: 'Mengupload large.bin melalui lane Upload default',
          overall: { current: 0, total: 1, percent: 0, bytes_current: 0, bytes_total: 500000000 },
          item: { name: 'large.bin', index: 1, total: 1, size_bytes: 500000000 },
          active_items: [
            { profile: 'default', name: 'large.bin', phase: 'uploading', size_bytes: 500000000, bytes_current: 0, indeterminate: true },
          ],
          indeterminate: true,
        },
      },
      onReport: vi.fn(),
      onLog: vi.fn(),
      onTerminate: vi.fn(),
    });

    expect(screen.getByText('Progres byte TDL belum tersedia; upload masih berjalan.')).toBeTruthy();
  });

  it('shows each Storage download result and its public link status', async () => {
    render(JobProgressCard, {
      job: {
        id: 'storage-download-job',
        kind: 'storage_download',
        status: 'failed',
        profile: 'default',
        worker: 'remote-1',
        created_at: new Date().toISOString(),
        payload: { provider: 'telegram' },
        result: { value: {
          succeeded: 1,
          failed: 1,
          cancelled_items: 0,
          items: [
            {
              name: 'report.pdf',
              relative_path: 'Reports/2026/report.pdf',
              download_status: 'succeeded',
              link_status: 'succeeded',
              public_url: 'https://files.example.test/public/download/' + 'a'.repeat(43),
            },
            {
              name: 'existing.zip',
              relative_path: 'Reports/existing.zip',
              download_status: 'failed',
              link_status: 'not_created',
              error: 'File tujuan sudah ada; file tidak ditimpa.',
            },
          ],
        } },
        progress: { phase: 'partial_failure', overall: { current: 2, total: 2, percent: 100 } },
      },
      onReport: vi.fn(),
      onLog: vi.fn(),
      onTerminate: vi.fn()
    });

    await fireEvent.click(screen.getByRole('button', { name: /toggle detail progress/i }));
    expect(screen.getByRole('region', { name: 'Hasil download per file' })).toBeTruthy();
    expect(screen.getByText('Reports/2026/report.pdf')).toBeTruthy();
    expect(screen.getByText('Download berhasil')).toBeTruthy();
    expect(screen.getByText('Link siap')).toBeTruthy();
    expect(screen.getByRole('link', { name: /files\.example\.test\/public\/download/ })).toBeTruthy();
    expect(screen.getByText('existing.zip')).toBeTruthy();
    expect(screen.getByText('Download gagal')).toBeTruthy();
    expect(screen.getByText('Link tidak dibuat')).toBeTruthy();
    expect(screen.getByText('File tujuan sudah ada; file tidak ditimpa.')).toBeTruthy();
  });

  it('toggles detail drawer when clicking Detail button', async () => {
    render(JobProgressCard, {
      job: {
        kind: 'download',
        status: 'running',
        profile: 'default',
        worker: 'local',
        created_at: new Date().toISOString(),
        progress: {
          phase: 'uploading',
          message: 'batch.json',
          overall: { current: 3, total: 10, percent: 32, unit: 'files' },
          counters: { succeeded: 3, failed: 1, skipped: 0 }
        }
      },
      onReport: vi.fn(),
      onLog: vi.fn(),
      onTerminate: vi.fn()
    });
    expect(screen.queryByText('Detail Progress Job')).toBeNull();
    const toggleBtn = screen.getByRole('button', { name: /toggle detail progress/i });
    await fireEvent.click(toggleBtn);
    expect(screen.getByText('Detail Progress Job')).toBeTruthy();
    await fireEvent.click(toggleBtn);
    expect(screen.queryByText('Detail Progress Job')).toBeNull();
  });

  it('shows queue wait, phase age, event latency and accumulated phase time', async () => {
    render(JobProgressCard, {
      job: {
        id: 'quick-observe-1',
        kind: 'export',
        status: 'running',
        profile: 'default',
        worker: 'local',
        created_at: new Date().toISOString(),
        payload: { quick_mode: true },
        progress: {
          phase: 'compressing',
          timing: { queue_wait_seconds: 4 },
          observability: {
            phase: 'compressing',
            phase_started_at: new Date(Date.now() - 6000).toISOString(),
            phase_elapsed_seconds: 6,
            event_latency: { count: 3, average_ms: 28.4 },
            phase_durations_seconds: { downloading: 12 }
          }
        }
      },
      onReport: vi.fn(),
      onLog: vi.fn(),
      onTerminate: vi.fn()
    });

    expect(screen.getByText('Antre 4 dtk')).toBeTruthy();
    expect(screen.getByText('Latensi event 28 ms')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: /toggle detail progress/i }));
    expect(screen.getByText('Durasi per fase')).toBeTruthy();
    expect(screen.getByText('Mendownload media · 12 dtk')).toBeTruthy();
  });

  it('distinguishes an accepted stop request from a stopped process', () => {
    render(JobProgressCard, {
      job: {
        id: 'cancel-pending',
        kind: 'storage_upload',
        status: 'running',
        profile: 'default',
        worker: 'local',
        created_at: new Date().toISOString(),
        progress: {
          phase: 'uploading',
          cancel_request: { status: 'accepted' },
        },
      },
      onReport: vi.fn(),
      onLog: vi.fn(),
      onTerminate: vi.fn(),
    });

    expect(screen.getByRole('status').textContent).toContain(
      'menunggu konfirmasi worker',
    );
  });
  it('renders parallel storage_transfer active_items cards, Telegram indeterminate card, and live errors while running', () => {
    render(JobProgressCard, {
      job: {
        id: 'xfer-par-1',
        kind: 'storage_transfer',
        status: 'running',
        profile: 'default',
        worker: 'bot.utama.naufix.space',
        created_at: new Date().toISOString(),
        progress: {
          phase: 'transferring',
          message: '[COPY] 1/4 · movie.mkv → terabox:/blackmail',
          overall: { current: 1, total: 4, percent: 40, unit: 'file' },
          counters: { succeeded: 1, failed: 1, skipped: 0, ambiguous: 0 },
          item: {
            name: 'movie.mkv → terabox:/blackmail',
            index: 2,
            total: 4,
            bytes_current: 400000,
            bytes_total: 1000000,
            percent: 40,
          },
          transfer: {
            bytes_current: 1400000,
            bytes_total: 4000000,
            speed_bps: 3000000,
            eta_seconds: 1,
          },
          active_items: [
            {
              leg_key: 'f1::d-tb',
              destination_id: 'd-tb',
              destination_label: 'terabox:/blackmail',
              name: 'movie.mkv',
              status: 'done',
              bytes_current: 1000000,
              bytes_total: 1000000,
              percent: 100,
              speed_bps: null,
              indeterminate: false,
            },
            {
              leg_key: 'f1::d-tg',
              destination_id: 'd-tg',
              destination_label: 'Telegram:/blackmail',
              name: 'movie.mkv',
              status: 'uploading',
              bytes_current: 0,
              bytes_total: 1000000,
              percent: null,
              speed_bps: null,
              indeterminate: true,
              profile: 'default',
            },
          ],
          storage_transfer: {
            total_files: 2,
            total_destinations: 2,
            total_legs: 4,
            completed_legs: 1,
            failed_legs: 1,
            ambiguous_legs: 0,
            recent_errors: [
              {
                leg_key: 'f0::d-tb',
                name: 'broken.7z',
                destination_label: 'terabox:/blackmail',
                status: 'failed',
                error: '403 Quota exceeded on terabox',
              },
            ],
          },
        },
      },
      onReport: vi.fn(),
      onLog: vi.fn(),
      onTerminate: vi.fn(),
    });

    // Header badge counts in-flight legs (1 uploading)
    expect(screen.getByText('1 aktif')).toBeTruthy();
    // Both parallel leg cards rendered in the grid
    const grid = screen.getByLabelText('Status transfer aktif per tujuan');
    expect(grid.textContent).toContain('terabox:/blackmail');
    expect(grid.textContent).toContain('Selesai');
    expect(grid.textContent).toContain('Telegram:/blackmail');
    expect(grid.textContent).toContain('Mengunggah');
    expect(grid.textContent).toContain('Profil default');
    // Single-line progress.item duplicate is hidden when grid is visible
    expect(screen.queryByText('movie.mkv → terabox:/blackmail')).toBeNull();
    // Live error from batch is shown immediately while running
    const errBox = screen.getByLabelText('Error berjalan');
    expect(errBox.textContent).toContain('broken.7z');
    expect(errBox.textContent).toContain('403 Quota exceeded on terabox');
  });

  it('shows live batch recent_errors on non-storage jobs while still running', () => {
    render(JobProgressCard, {
      job: {
        id: 'extract-err-1',
        kind: 'utility',
        status: 'running',
        profile: 'default',
        worker: 'local',
        created_at: new Date().toISOString(),
        payload: { utility: 'extract' },
        progress: {
          phase: 'extracting',
          message: 'Mengekstrak b.zip',
          overall: { current: 1, total: 3, percent: 33, unit: 'file' },
          counters: { succeeded: 0, failed: 1, skipped: 0, ambiguous: 0 },
          recent_errors: [
            {
              name: 'a.zip',
              status: 'failed',
              code: 'BAD_PASSWORD',
              error: 'Wrong password',
            },
          ],
        },
      },
      onReport: vi.fn(),
      onLog: vi.fn(),
      onTerminate: vi.fn(),
    });

    const errBox = screen.getByLabelText('Error berjalan');
    expect(errBox.textContent).toContain('a.zip');
    expect(errBox.textContent).toContain('Wrong password');
  });

});
