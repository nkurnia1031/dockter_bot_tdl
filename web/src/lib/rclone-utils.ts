const EXACT_SECRET_KEYS = new Set([
  'cookie',
  'ndus',
  'token',
  'client_secret',
  'pass',
  'password',
  'secret',
  'secret_access_key',
  'access_key_id',
  'sas_url',
  'service_account_credentials',
  'key',
  'refresh_token',
  'private_key',
  'oauth_token',
  'auth_token',
  'session_id',
  'pass2',
  'salt',
  'salt2',
]);

export function isRcloneSecretKey(key: string): boolean {
  const normalized = String(key || '').trim().toLowerCase();
  if (!normalized) return false;
  if (EXACT_SECRET_KEYS.has(normalized)) return true;
  if (
    normalized.includes('secret') ||
    normalized.includes('token') ||
    normalized.includes('password') ||
    normalized.includes('cookie') ||
    normalized.includes('credential') ||
    normalized.includes('private_key')
  ) {
    return true;
  }
  return normalized.endsWith('_key');
}

export function rcloneTypeLabel(type: string): string {
  const normalized = String(type || '').trim().toLowerCase();
  const labels: Record<string, string> = {
    drive: 'Google Drive',
    terabox: 'TeraBox',
    pikpak: 'PikPak',
    webdav: 'WebDAV',
    'google photos': 'Google Photos',
    ftp: 'FTP',
    sftp: 'SFTP',
    s3: 'S3',
    onedrive: 'OneDrive',
    dropbox: 'Dropbox',
    mega: 'MEGA',
    local: 'Local',
  };
  return labels[normalized] || (normalized ? normalized.toUpperCase() : 'Remote');
}
