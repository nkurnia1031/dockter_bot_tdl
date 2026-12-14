export type ApiError = Error & { code?: string; status?: number };
export type ApiRequestInit = RequestInit & { quiet?: boolean };
export type ConditionalApiResult<T> =
  | { notModified: true; etag: string | null }
  | { notModified: false; data: T; etag: string | null };

export const csrf = () => document.cookie.split('; ').find((part) => part.startsWith('tme3_csrf='))?.split('=').slice(1).join('') || '';

let pendingRequests = 0;
let requestSequence = 0;

function emitRequestEvent(name: string, detail: Record<string, unknown>) {
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent(name, { detail }));
}

function beginRequest(method: string, path: string) {
  const requestId = ++requestSequence;
  pendingRequests += 1;
  emitRequestEvent('tme3:request-start', {
    requestId,
    method,
    path,
    mutation: !['GET', 'HEAD', 'OPTIONS'].includes(method),
    pending: pendingRequests
  });
  return requestId;
}

function endRequest(requestId: number, method: string, path: string) {
  pendingRequests = Math.max(0, pendingRequests - 1);
  emitRequestEvent('tme3:request-end', { requestId, method, path, pending: pendingRequests });
}

async function performFetch(
  path: string,
  init: ApiRequestInit,
  retried: boolean,
  acceptNotModified: boolean
): Promise<Response> {
  const { quiet = false, ...fetchInit } = init;
  const method = (fetchInit.method || 'GET').toUpperCase();
  const requestId = quiet ? 0 : beginRequest(method, path);
  const headers = new Headers(fetchInit.headers);
  if (fetchInit.body && !headers.has('content-type')) headers.set('content-type', 'application/json');
  if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) headers.set('x-csrf-token', csrf());
  try {
    const response = await fetch(`/api/v1${path}`, {
      ...fetchInit,
      method,
      headers,
      credentials: 'same-origin',
      cache: 'no-store'
    });
    if (response.status === 401 && !retried && !path.startsWith('/auth/browser/')) {
      const refreshId = quiet ? 0 : beginRequest('POST', '/auth/browser/refresh');
      let refresh: Response;
      try {
        refresh = await fetch('/api/v1/auth/browser/refresh', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'x-csrf-token': csrf() }
        });
      } finally {
        if (!quiet) endRequest(refreshId, 'POST', '/auth/browser/refresh');
      }
      if (refresh.ok) return performFetch(path, init, true, acceptNotModified);
    }
    if (acceptNotModified && response.status === 304) {
      if (!quiet) {
        emitRequestEvent('tme3:request-success', {
          requestId,
          method,
          path,
          mutation: !['GET', 'HEAD', 'OPTIONS'].includes(method),
          pending: pendingRequests
        });
      }
      return response;
    }
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      const error = new Error(body?.error?.message || `HTTP ${response.status}`) as ApiError;
      error.code = body?.error?.code;
      error.status = response.status;
      throw error;
    }
    if (!quiet) {
      emitRequestEvent('tme3:request-success', {
        requestId,
        method,
        path,
        mutation: !['GET', 'HEAD', 'OPTIONS'].includes(method),
        pending: pendingRequests
      });
    }
    return response;
  } catch (cause) {
    if (!quiet) {
      emitRequestEvent('tme3:request-error', {
        requestId,
        method,
        path,
        mutation: !['GET', 'HEAD', 'OPTIONS'].includes(method),
        pending: pendingRequests,
        message: cause instanceof Error ? cause.message : 'Request gagal.'
      });
    }
    throw cause;
  } finally {
    if (!quiet) endRequest(requestId, method, path);
  }
}

export async function api<T>(path: string, init: ApiRequestInit = {}, retried = false): Promise<T> {
  const response = await performFetch(path, init, retried, false);
  return response.json() as Promise<T>;
}

export async function apiConditional<T>(
  path: string,
  etag?: string | null,
  init: ApiRequestInit = {},
  retried = false
): Promise<ConditionalApiResult<T>> {
  const headers = new Headers(init.headers);
  if (etag) headers.set('if-none-match', etag);
  const response = await performFetch(path, { ...init, headers }, retried, true);
  const nextEtag = response.headers.get('etag') || etag || null;
  if (response.status === 304) {
    return { notModified: true, etag: nextEtag };
  }
  return { notModified: false, data: (await response.json()) as T, etag: response.headers.get('etag') };
}

export async function post<T>(path: string, value?: unknown): Promise<T> {
  const result = await api<T>(path, { method: 'POST', body: value === undefined ? undefined : JSON.stringify(value) });
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('tme3:data-mutated', { detail: { path } }));
  return result;
}
export const put = <T>(path: string, value: unknown) => api<T>(path, { method: 'PUT', body: JSON.stringify(value) });
export const patch = <T>(path: string, value: unknown) => api<T>(path, { method: 'PATCH', body: JSON.stringify(value) });
export const remove = <T>(path: string) => api<T>(path, { method: 'DELETE' });
