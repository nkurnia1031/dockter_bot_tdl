import { describe, expect, it } from 'vitest';
import {
  cleanWorkerLogLines,
  extractErrorLogExcerpt,
  extractFailedItems,
  extractJobSummaryFacts,
  extractPublicLinks
} from './job-detail';

describe('job-detail helpers', () => {
  it('strips TME3_PROGRESS markers and blank lines and formats operator lane labels', () => {
    const cleaned = cleanWorkerLogLines([
      '',
      'TME3_PROGRESS {"phase":"extracting","percent":15}',
      '   TME3_PROGRESS {"phase":"converting","percent":80}',
      'TME3_PROGRESS',
      'ERROR: Wrong password on bad.7z',
      'tdl --storage type=bolt,path=/data/user1/.tdl/data -n default chat export'
    ]);

    expect(cleaned).toEqual([
      'ERROR: Wrong password on bad.7z',
      '[lane Export] tdl --storage type=bolt,path=/data/user1/.tdl/data -n default chat export'
    ]);
  });

  it('produces human-readable scalar summary facts without JSON blobs across job kinds', () => {
    const extractFacts = extractJobSummaryFacts({
      kind: 'utility',
      status: 'failed',
      payload: { utility: 'extract' },
      result: {
        value: {
          utility: 'extract',
          outcome: 'partial_failure',
          summary: {
            folders_processed: 1,
            folders_failed: 1,
            archives_processed: 5,
            archives_succeeded: 4,
            archives_partial: 1,
            archives_failed: 1,
            failed_archives: [{ name: 'bad.7z' }]
          },
          archive_results: [{ name: 'bad.7z' }],
          details: [{ folder: '/workspace/a', archive_results: [{ name: 'bad.7z' }] }]
        }
      }
    });
    expect(extractFacts.some((f) => f.label === 'Arsip berhasil' && f.value === '4')).toBe(true);
    expect(extractFacts.some((f) => f.label === 'Arsip gagal' && f.value === '1')).toBe(true);
    expect(extractFacts.some((f) => f.value.includes('{') || f.value.includes('[object'))).toBe(false);

    const flattenFacts = extractJobSummaryFacts({
      kind: 'utility',
      status: 'succeeded',
      payload: { utility: 'flatten', flatten_action: 'preview' },
      result: {
        value: {
          summary: { moves: 3, replaced: 1, suffixed: 2, deleted: 4, skipped: 5 }
        }
      }
    });
    expect(flattenFacts).toContainEqual({ label: 'Operasi pindah', value: '3' });
    expect(flattenFacts).toContainEqual({ label: 'Folder kosong dihapus', value: '4' });

    const mediaFacts = extractJobSummaryFacts({
      kind: 'utility',
      status: 'succeeded',
      payload: { utility: 'media_pipeline' },
      result: {
        value: {
          summary: {
            files_total: 10,
            files_succeeded: 7,
            files_skipped: 2,
            files_failed: 1
          }
        }
      }
    });
    expect(mediaFacts).toContainEqual({ label: 'Total file', value: '10' });
    expect(mediaFacts).toContainEqual({ label: 'Berhasil', value: '7' });
    expect(mediaFacts).toContainEqual({ label: 'Dilewati', value: '2' });
    expect(mediaFacts).toContainEqual({ label: 'Gagal', value: '1' });

    const safelinkFacts = extractJobSummaryFacts({
      kind: 'safelink_resolve',
      status: 'succeeded',
      result: { value: { destination_url: 'https://cdn.example.test/file.mkv' } }
    });
    expect(safelinkFacts).toContainEqual({
      label: 'URL tujuan',
      value: 'https://cdn.example.test/file.mkv',
      mono: true
    });

    const backupFacts = extractJobSummaryFacts({
      kind: 'backup_verify',
      status: 'succeeded',
      result: {
        value: {
          report: {
            status: 'verified',
            worker: 'remote-2',
            profile: 'default',
            run_id: 'run-99',
            integrity: 'ok',
            decryption: 'ok',
            part_count: 3
          }
        }
      }
    });
    expect(backupFacts).toContainEqual({ label: 'Status verifikasi', value: 'verified' });
    expect(backupFacts).toContainEqual({ label: 'Run ID', value: 'run-99', mono: true });

    const pikpakFacts = extractJobSummaryFacts({
      kind: 'pikpak_download',
      status: 'succeeded',
      payload: { directory: '/workspace/aria2', account_label: 'Akun A' },
      progress: {
        pikpak: {
          account_label: 'Akun A',
          target_dir: '/workspace/aria2/Movie',
          total_files: 2,
          total_folders: 1,
          completed_bytes: 1024,
          total_bytes: 2048
        }
      }
    });
    expect(pikpakFacts).toContainEqual({ label: 'Akun', value: 'Akun A' });
    expect(pikpakFacts).toContainEqual({ label: 'Folder tujuan', value: '/workspace/aria2/Movie', mono: true });

    const pikpakWithoutDir = extractJobSummaryFacts({
      kind: 'pikpak_download',
      status: 'failed',
      payload: { account_label: 'Akun B' },
      progress: { pikpak: { account_label: 'Akun B', total_files: 1 } }
    });
    expect(pikpakWithoutDir.some((f) => f.label === 'Folder tujuan')).toBe(false);

    const genericFacts = extractJobSummaryFacts(
      {
        kind: 'custom_sync',
        status: 'failed',
        result: {
          value: {
            status: 'partial',
            output_tail: ['should-be-hidden-in-lite'],
            nested_blob: { huge: [1, 2, 3] },
            processed_count: 12
          }
        }
      },
      { isLite: true }
    );
    expect(genericFacts).toContainEqual({ label: 'Processed count', value: '12' });
    expect(genericFacts.some((f) => /output/i.test(f.label))).toBe(false);
    expect(genericFacts.some((f) => f.value.includes('{'))).toBe(false);

    const rcloneFacts = extractJobSummaryFacts({
      kind: 'storage_rclone_manage',
      status: 'partial_failure',
      payload: { action: 'copy' },
      result: { value: { succeeded: 3, failed: 1, skipped: 2 } }
    });
    expect(rcloneFacts).toContainEqual({ label: 'Aksi', value: 'copy' });
    expect(rcloneFacts).toContainEqual({ label: 'Berhasil', value: '3' });
    expect(rcloneFacts).toContainEqual({ label: 'Gagal', value: '1' });
    expect(rcloneFacts).toContainEqual({ label: 'Dilewati', value: '2' });

    const storageCompactedFailedFacts = extractJobSummaryFacts({
      kind: 'storage_upload',
      status: 'failed',
      payload: { provider: 'telegram', transfer_mode: 'move' },
      result: { value: { total: 3, succeeded: 1, skipped: 0, failed_count: 2 } }
    });
    expect(storageCompactedFailedFacts).toContainEqual({ label: 'Gagal', value: '2' });
  });

  it('extracts and deduplicates only failed/problematic items while preserving storage_upload indexes', () => {
    const extractProblems = extractFailedItems({
      kind: 'utility',
      status: 'failed',
      payload: { utility: 'extract' },
      result: {
        value: {
          failed: {
            '/workspace/a': '1 arsip gagal',
            '/workspace/b': 'Folder permission error'
          },
          archive_results: [
            { name: 'ok.7z', path: '/workspace/a/ok.7z', status: 'succeeded' },
            { name: 'bad.7z', path: '/workspace/a/bad.7z', status: 'failed', error: 'Wrong password' }
          ],
          details: [
            {
              folder: '/workspace/a',
              archive_results: [
                { name: 'ok.7z', path: '/workspace/a/ok.7z', status: 'succeeded' },
                { name: 'bad.7z', path: '/workspace/a/bad.7z', status: 'failed', error: 'Wrong password' },
                { name: 'partial.7z', path: '/workspace/a/partial.7z', status: 'succeeded', partial: true }
              ]
            }
          ],
          summary: {
            failed_archives: [
              { name: 'bad.7z', path: '/workspace/a/bad.7z', status: 'failed', error: 'Wrong password' }
            ]
          }
        }
      }
    });
    expect(extractProblems.map((item) => item.name)).toEqual([
      'bad.7z',
      'partial.7z',
      '/workspace/b'
    ]);
    expect(extractProblems[0].folder).toBe('/workspace/a');

    const mediaProblems = extractFailedItems({
      kind: 'utility',
      status: 'partial_failure',
      payload: { utility: 'video_convert' },
      result: {
        value: {
          details: [
            { file: '/workspace/v/ok.mkv', status: 'succeeded' },
            { file: '/workspace/v/skip.mkv', status: 'skipped', reason: 'Perkiraan hemat 30%' },
            { file: '/workspace/v/fail.mkv', status: 'failed', error: 'ffmpeg exit 1' }
          ]
        }
      }
    });
    expect(mediaProblems.map((item) => item.name)).toEqual(['fail.mkv']);
    expect(mediaProblems[0].error).toBe('ffmpeg exit 1');

    const storageProblems = extractFailedItems({
      kind: 'storage_upload',
      status: 'failed',
      result: {
        value: {
          items: [
            { name: 'ok.zip', status: 'succeeded', cleanup_status: 'deleted', retryable: false },
            { name: 'skip.zip', status: 'skipped', cleanup_status: 'retained_existing_target', retryable: false },
            { name: 'changed.zip', status: 'succeeded', cleanup_status: 'skipped_source_changed', retryable: false },
            { name: 'ambig.zip', status: 'needs_reconciliation', retryable: false },
            { name: 'err.zip', status: 'failed', retryable: true, error: 'Upload stalled' }
          ]
        }
      }
    });
    expect(storageProblems.map((item) => [item.name, item.originalIndex])).toEqual([
      ['changed.zip', 2],
      ['ambig.zip', 3],
      ['err.zip', 4]
    ]);

    const downloadJob = {
      kind: 'storage_download',
      status: 'partial_failure',
      result: {
        value: {
          items: [
            { name: 'ok-with-link.bin', relative_path: 'dir/ok-with-link.bin', download_status: 'succeeded', link_status: 'succeeded', public_url: 'https://files.example.test/p/1' },
            { name: 'ok-plain.bin', relative_path: 'dir/ok-plain.bin', download_status: 'succeeded', link_status: 'not_requested' },
            { name: 'link-err.bin', relative_path: 'dir/link-err.bin', download_status: 'succeeded', link_status: 'failed', error: 'Token gagal' },
            { name: 'dl-err.bin', relative_path: 'dir/dl-err.bin', download_status: 'failed', link_status: 'not_created', error: 'File hilang' }
          ]
        }
      }
    };
    expect(extractFailedItems(downloadJob).map((i) => i.name)).toEqual(['link-err.bin', 'dl-err.bin']);
    expect(extractPublicLinks(downloadJob).map((i) => i.name)).toEqual(['ok-with-link.bin']);

    const batchDownloadProblems = extractFailedItems({
      kind: 'download',
      status: 'failed',
      result: {
        value: {
          results: [
            { json_path: 'one.json', status: 'success' },
            { json_path: 'two.json', status: 'success_deleted' },
            { json_path: 'three.json', status: 'failed', error: 'Flood wait' }
          ]
        }
      }
    });
    expect(batchDownloadProblems.map((i) => i.name)).toEqual(['three.json']);

    const chatProblems = extractFailedItems({
      kind: 'chat_send',
      status: 'failed',
      result: {
        value: {
          items: [
            { name: 'ok.mp4', status: 'succeeded' },
            { name: 'fail.mp4', status: 'failed', error_code: 'TELEGRAM_FLOOD_WAIT' }
          ]
        }
      }
    });
    expect(chatProblems.map((i) => i.name)).toEqual(['fail.mp4']);

    const verifyProblems = extractFailedItems({
      kind: 'tdl_access_verify',
      status: 'failed',
      result: {
        value: {
          profiles: [
            { profile: 'default', ready: true },
            { profile: 'alt', ready: false, reason_code: 'SESSION_EXPIRED' }
          ]
        }
      }
    });
    expect(verifyProblems.map((i) => i.name)).toEqual(['alt']);
  });

  it('extracts bounded cleaned error log excerpts and omits logs on succeeded jobs', () => {
    expect(
      extractErrorLogExcerpt(
        { kind: 'utility', status: 'succeeded' },
        [{ sequence: 2, event_type: 'command.completed', result: { returncode: 0, output_tail: ['done'] } }],
        ['should not show']
      )
    ).toEqual({ source: 'none', title: '', lines: [], truncated: false });

    const commandExcerpt = extractErrorLogExcerpt(
      { kind: 'utility', status: 'failed' },
      [
        {
          sequence: 1,
          event_type: 'command.completed',
          result: { returncode: 0, output_tail: ['ok command'] }
        },
        {
          sequence: 2,
          event_type: 'command.completed',
          result: {
            command: ['7z', 'x', 'bad.7z'],
            returncode: 2,
            duration_seconds: 1.4,
            output_tail: [
              'TME3_PROGRESS {"phase":"extracting"}',
              'ERROR: Wrong password',
              'Sub items Errors: 1'
            ]
          }
        },
        {
          sequence: 3,
          event_type: 'log.snapshot',
          result: { log: { order: 'newest_first', lines: ['generic snapshot'] } }
        }
      ],
      ['live fallback line']
    );
    expect(commandExcerpt.source).toBe('command');
    expect(commandExcerpt.returncode).toBe(2);
    expect(commandExcerpt.lines).toEqual(['ERROR: Wrong password', 'Sub items Errors: 1']);

    const manySnapshotLines = Array.from({ length: 20 }, (_, i) => `log-${19 - i}`);
    const snapshotExcerpt = extractErrorLogExcerpt(
      { kind: 'export', status: 'failed' },
      [
        {
          sequence: 1,
          event_type: 'log.snapshot',
          result: { log: { order: 'newest_first', lines: ['TME3_PROGRESS {"x":1}', ...manySnapshotLines] } }
        }
      ],
      null,
      { maxLines: 15 }
    );
    expect(snapshotExcerpt.source).toBe('log_snapshot');
    expect(snapshotExcerpt.lines).toHaveLength(15);
    expect(snapshotExcerpt.lines[0]).toBe('log-19');
    expect(snapshotExcerpt.truncated).toBe(true);

    const eventExcerpt = extractErrorLogExcerpt(
      { kind: 'export', status: 'failed', error: { message: 'Sesi TDL mati' } },
      [{ sequence: 1, event_type: 'export.failed', error: { message: 'Token ditolak' } }],
      null
    );
    expect(eventExcerpt.source).toBe('event');
    expect(eventExcerpt.lines).toEqual(['Token ditolak']);
  });
});
