/* Fetch helpers with Bearer token localStorage persistence and structured error handling. */

export const TOKEN_STORAGE_KEY = 'homelab_bearer_token';
export const AUTH_REQUIRED_EVENT = 'homelab:auth-required';

export class ApiError extends Error {
  status: number;
  code: string;
  body: unknown;
  retryAfterSeconds: number | null;

  constructor(status: number, code: string, message: string, body: unknown, retryAfterSeconds: number | null = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.body = body;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

export function getStoredToken(): string {
  try {
    return window.localStorage.getItem(TOKEN_STORAGE_KEY) || '';
  } catch {
    return '';
  }
}

export function storeToken(token: string): void {
  try {
    if (token) window.localStorage.setItem(TOKEN_STORAGE_KEY, token);
    else window.localStorage.removeItem(TOKEN_STORAGE_KEY);
  } catch {
    /* storage may be unavailable in private mode; writes will simply fail cleanly */
  }
}

export function clearStoredToken(): void {
  storeToken('');
}

export function notifyAuthRequired(): void {
  window.dispatchEvent(new CustomEvent(AUTH_REQUIRED_EVENT));
}

interface ApiOptions {
  method?: string;
  body?: unknown;
  headers?: Record<string, string>;
  signal?: AbortSignal;
}

export async function apiFetch<T>(path: string, options: ApiOptions = {}): Promise<T> {
  const method = (options.method || 'GET').toUpperCase();
  const token = getStoredToken();
  const headers: Record<string, string> = { Accept: 'application/json', ...(options.headers || {}) };
  if (token) headers.Authorization = `Bearer ${token}`;
  let body: BodyInit | undefined;
  if (options.body !== undefined) {
    if (typeof options.body === 'string' || options.body instanceof FormData || options.body instanceof Blob) {
      body = options.body;
    } else {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(options.body);
    }
  }
  let response: Response;
  try {
    response = await fetch(path, { method, headers, body, signal: options.signal, cache: 'no-store' });
  } catch (error) {
    if ((error as Error).name === 'AbortError') throw error;
    throw new ApiError(0, 'network_error', 'Unable to reach the Dashboard Gateway.', null);
  }
  const contentType = response.headers.get('content-type') || '';
  let payload: unknown = null;
  if (contentType.includes('application/json')) {
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
  } else {
    const text = await response.text();
    payload = text;
  }
  if (!response.ok) {
    const record = (payload && typeof payload === 'object' ? payload : {}) as Record<string, unknown>;
    const errorRecord = (record.error && typeof record.error === 'object'
      ? record.error
      : {}) as Record<string, unknown>;
    const code = typeof errorRecord.code === 'string' ? errorRecord.code : `http_${response.status}`;
    const message =
      typeof errorRecord.message === 'string'
        ? errorRecord.message
        : `Request failed with HTTP ${response.status}.`;
    const retryRaw = record.retry_after_seconds ?? errorRecord.retry_after_seconds;
    const retryAfter =
      typeof retryRaw === 'number' ? retryRaw : response.headers.get('retry-after')
        ? Number(response.headers.get('retry-after'))
        : null;
    if (response.status === 401 || (response.status === 503 && code === 'auth_not_configured')) {
      if (method !== 'GET' && method !== 'HEAD') notifyAuthRequired();
    }
    throw new ApiError(response.status, code, message, payload, Number.isFinite(retryAfter) ? retryAfter : null);
  }
  return payload as T;
}

export function apiGet<T>(path: string): Promise<T> {
  return apiFetch<T>(path, { method: 'GET' });
}

export function apiSend<T>(method: string, path: string, body?: unknown): Promise<T> {
  return apiFetch<T>(path, { method, body });
}

export interface SnapshotFetchResult {
  url: string;
  state: string;
  lastSeenSeconds: string;
  source: string;
}

export async function fetchCameraSnapshot(cameraId: string): Promise<SnapshotFetchResult> {
  const response = await fetch(`/api/cameras/${encodeURIComponent(cameraId)}/snapshot?ts=${Date.now()}`, {
    cache: 'no-store',
  });
  if (!response.ok) {
    throw new ApiError(response.status, 'snapshot_failed', 'Camera snapshot unavailable.', null);
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  return {
    url,
    state: response.headers.get('x-camera-state') || 'unknown',
    lastSeenSeconds: response.headers.get('x-last-seen-seconds') || '-1',
    source: response.headers.get('x-snapshot-source') || 'unknown',
  };
}
