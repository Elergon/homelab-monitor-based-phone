import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { useApp } from '../AppContext';
import {
  ApiError,
  apiGet,
  clearStoredToken,
  getStoredToken,
  storeToken,
} from '../lib/api';
import type { AuthStatus, DisplayStatus } from '../lib/types';
import { Icon, type IconName } from './Icon';
import { Button, Field, Modal } from './Ui';

interface NavEntry {
  path: string;
  label: string;
  shortLabel: string;
  icon: IconName;
  title: string;
  subtitle: string;
}

const NAV_ITEMS: NavEntry[] = [
  {
    path: '/',
    label: 'Home',
    shortLabel: 'Home',
    icon: 'home',
    title: 'Home',
    subtitle: 'Skylight Command Overview',
  },
  {
    path: '/cctv',
    label: 'CCTV',
    shortLabel: 'CCTV',
    icon: 'camera',
    title: 'CCTV',
    subtitle: 'Camera Feeds · Live Video · Recording Timeline',
  },
  {
    path: '/clock',
    label: 'Clock',
    shortLabel: 'Clock',
    icon: 'clock',
    title: 'Clock',
    subtitle: 'Clock Alarms · Timers',
  },
  {
    path: '/services',
    label: 'Network',
    shortLabel: 'Network',
    icon: 'network',
    title: 'Network',
    subtitle: 'Service Clusters · Connectivity Blackbox · Home Wi-Fi QR',
  },
  {
    path: '/settings',
    label: 'Settings',
    shortLabel: 'Settings',
    icon: 'settings',
    title: 'Settings',
    subtitle: 'Primary Host · Battery Guard · Cache Quota · Backups',
  },
  {
    path: '/guide',
    label: 'Guide',
    shortLabel: 'Guide',
    icon: 'book',
    title: 'Guide',
    subtitle: 'Cold-Start · CCTV · Battery Guard · Recovery',
  },
];

interface WakeLockSentinelLike {
  released?: boolean;
  release: () => Promise<void>;
}

type WakeLockNavigator = Navigator & {
  wakeLock?: {
    request: (type: 'screen') => Promise<WakeLockSentinelLike>;
  };
};

function normalizePath(path: string): string {
  if (!path || path === '/') return '/';
  return path.replace(/\/+$/, '') || '/';
}

export function Layout({
  path,
  authModalOpen,
  setAuthModalOpen,
  children,
}: {
  path: string;
  authModalOpen: boolean;
  setAuthModalOpen: (open: boolean) => void;
  children: ReactNode;
}) {
  const { prefs, notify, navigate } = useApp();
  const currentPath = normalizePath(path);
  const isHome = currentPath === '/';
  const current = NAV_ITEMS.find((item) => item.path === currentPath) || NAV_ITEMS[0];
  const [authStatus, setAuthStatus] = useState<AuthStatus>({
    auth_configured: false,
    authenticated: false,
  });
  const [tokenInput, setTokenInput] = useState('');
  const [authBusy, setAuthBusy] = useState(false);
  const [authMessage, setAuthMessage] = useState('');
  const [drift, setDrift] = useState(false);
  const lastActivity = useRef(Date.now());

  const refreshAuth = useCallback(async () => {
    try {
      const status = await apiGet<AuthStatus>('/api/auth/status');
      setAuthStatus(status);
    } catch {
      setAuthStatus({ auth_configured: false, authenticated: false });
    }
  }, []);

  useEffect(() => {
    void refreshAuth();
  }, [refreshAuth, path]);

  useEffect(() => {
    const touch = () => {
      lastActivity.current = Date.now();
      setDrift(false);
    };
    window.addEventListener('pointerdown', touch);
    window.addEventListener('keydown', touch);
    window.addEventListener('mousemove', touch, { passive: true });
    window.addEventListener('touchstart', touch, { passive: true });
    const timer = window.setInterval(() => {
      if (prefs.oled_pixel_shift && Date.now() - lastActivity.current > 5 * 60 * 1000) {
        setDrift(true);
      } else if (!prefs.oled_pixel_shift) {
        setDrift(false);
      }
    }, 15000);
    return () => {
      window.removeEventListener('pointerdown', touch);
      window.removeEventListener('keydown', touch);
      window.removeEventListener('mousemove', touch);
      window.removeEventListener('touchstart', touch);
      window.clearInterval(timer);
    };
  }, [prefs.oled_pixel_shift]);

  // Request a Screen Wake Lock while a Keep Awake Window is active on localhost/HTTPS.
  useEffect(() => {
    let sentinel: WakeLockSentinelLike | null = null;
    let cancelled = false;
    const syncWakeLock = async () => {
      try {
        const display = await apiGet<DisplayStatus>('/api/display/timeout');
        const secure = Boolean(window.isSecureContext) ||
          ['localhost', '127.0.0.1', '::1'].includes(window.location.hostname);
        const wakeLock = (navigator as WakeLockNavigator).wakeLock;
        if (display.keep_awake_active && secure && wakeLock && !sentinel) {
          const acquired = await wakeLock.request('screen');
          if (cancelled) {
            await acquired.release();
            return;
          }
          sentinel = acquired;
        } else if ((!display.keep_awake_active || !secure) && sentinel) {
          const previous = sentinel;
          sentinel = null;
          await previous.release();
        }
      } catch {
        /* Screen Wake Lock is optional and may be denied by browser policy. */
      }
    };
    void syncWakeLock();
    const timer = window.setInterval(() => void syncWakeLock(), 10000);
    const onVisibility = () => {
      if (document.visibilityState === 'visible') void syncWakeLock();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
      if (sentinel) {
        const previous = sentinel;
        sentinel = null;
        void previous.release().catch(() => undefined);
      }
    };
  }, []);

  const openAuthModal = () => {
    setTokenInput(getStoredToken());
    setAuthMessage('');
    setAuthModalOpen(true);
  };

  const verifyToken = async () => {
    setAuthBusy(true);
    setAuthMessage('');
    try {
      storeToken(tokenInput.trim());
      const status = await apiGet<AuthStatus>('/api/auth/status');
      setAuthStatus(status);
      if (!status.auth_configured) {
        setAuthMessage('API_BEARER_TOKEN is not configured on the Dashboard Gateway yet.');
        notify('Bearer token not configured on the Gateway.', 'warn');
      } else if (status.authenticated) {
        setAuthMessage('');
        notify('Bearer token verified. Write actions unlocked.', 'ok');
        setAuthModalOpen(false);
      } else {
        setAuthMessage('Token saved locally, but it does not match API_BEARER_TOKEN.');
        notify('Bearer token did not match. Check the token and try again.', 'warn');
      }
    } catch (error) {
      const message = error instanceof ApiError ? error.message : 'Unable to verify token.';
      setAuthMessage(message);
    } finally {
      setAuthBusy(false);
    }
  };

  const clearToken = async () => {
    clearStoredToken();
    setTokenInput('');
    setAuthMessage('Local Bearer token cleared.');
    await refreshAuth();
    notify('Local Bearer token cleared. Read-only browsing still works.', 'info');
  };

  const hasStoredToken = Boolean(getStoredToken());
  const authLabel = !authStatus.auth_configured
    ? 'Auth not configured'
    : authStatus.authenticated
      ? 'Unlocked'
      : hasStoredToken
        ? 'Token set'
        : 'Read-only';
  const authTone = !authStatus.auth_configured
    ? 'border-amber/30 bg-amber/10 text-amber'
    : authStatus.authenticated
      ? 'border-emerald/30 bg-emerald/10 text-emerald'
      : 'border-line2 bg-surface2 text-muted';

  const autoDimOpacity = prefs.auto_dim_enabled
    ? Math.max(0.05, Math.min(0.6, 1 - prefs.auto_dim_level))
    : 0;

  return (
    <div className="app-shell min-w-0">
      <nav className="nav-rail" aria-label="Dashboard navigation">
        <div className="nav-brand hidden w-full shrink-0 flex-col items-center gap-1 pb-1 pt-1">
          <div className="flex h-9 w-9 items-center justify-center rounded-xl border border-line bg-tile text-accent">
            <Icon name="home" size={18} />
          </div>
          <span className="font-mono text-[8px] font-semibold uppercase tracking-widest text-faint">Homelab</span>
        </div>
        {NAV_ITEMS.map((item) => {
          const active = currentPath === item.path;
          return (
            <button
              key={item.path}
              type="button"
              onClick={() => navigate(item.path)}
              title={item.label}
              className={`nav-item ${active ? 'active' : ''}`}
              aria-current={active ? 'page' : undefined}
            >
              <Icon name={item.icon} size={18} />
              <span className="max-w-full truncate font-medium">{item.shortLabel}</span>
            </button>
          );
        })}
        <div className="hidden flex-1 md:block landscape:block" />
        <button
          type="button"
          onClick={openAuthModal}
          title="Bearer token status"
          className={`nav-auth flex shrink-0 items-center justify-center border ${authTone}`}
        >
          <Icon name={authStatus.authenticated ? 'unlock' : 'lock'} size={15} />
          <span className="max-w-full truncate">{authStatus.authenticated ? 'Unlocked' : 'Lock'}</span>
        </button>
      </nav>

      <div className="main-area min-w-0">
        <div className={drift ? 'oled-drift min-w-0' : 'min-w-0'}>
          {!isHome && (
            <header className="mb-2 flex min-h-[36px] min-w-0 items-center justify-between gap-2 border-b border-line pb-1.5">
              <div className="flex min-w-0 items-baseline gap-2">
                <h1 className="truncate text-base font-semibold tracking-tight text-ink">{current.title}</h1>
                <p className="hidden truncate text-[11px] text-muted sm:inline">{current.subtitle}</p>
              </div>
              <div className="flex min-w-0 shrink-0 items-center gap-1.5">
                {currentPath !== '/guide' && (
                  <button
                    type="button"
                    onClick={() => navigate('/guide')}
                    className="inline-flex shrink-0 items-center gap-1 rounded-full border border-line bg-tile px-2 py-1 text-[10px] font-semibold text-muted hover:text-ink"
                    title="Open Cold-Start Guide"
                  >
                    <Icon name="book" size={12} />
                    <span>Guide</span>
                  </button>
                )}
                <button
                  type="button"
                  onClick={openAuthModal}
                  className={`inline-flex shrink-0 items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-semibold ${authTone}`}
                >
                  <Icon name={authStatus.authenticated ? 'unlock' : 'lock'} size={13} />
                  <span className="whitespace-nowrap">{authLabel}</span>
                </button>
              </div>
            </header>
          )}

          <main className="min-w-0">{children}</main>
        </div>
      </div>

      {prefs.auto_dim_enabled && (
        <div
          className="pointer-events-none fixed inset-0 z-[60] bg-black transition-opacity duration-500"
          style={{ opacity: autoDimOpacity }}
          aria-hidden="true"
        />
      )}

      <Modal
        open={authModalOpen}
        onClose={() => setAuthModalOpen(false)}
        title="Bearer Token for Write Actions"
      >
        <div className="space-y-3 text-sm text-muted">
          <p className="text-xs leading-relaxed">
            Read-only browsing works without a token. Mutating actions require{' '}
            <span className="font-mono text-ink">Authorization: Bearer &lt;API_BEARER_TOKEN&gt;</span>. The token is
            stored only in this browser&apos;s <span className="font-mono text-ink">localStorage</span> under{' '}
            <span className="font-mono text-ink">homelab_bearer_token</span>.
          </p>
          <Field label="API_BEARER_TOKEN">
            <input
              type="password"
              autoComplete="off"
              value={tokenInput}
              onChange={(event) => setTokenInput(event.target.value)}
              placeholder="Paste your local Bearer token"
              className="w-full font-mono text-xs"
            />
          </Field>
          {authMessage && <p className="text-xs text-amber">{authMessage}</p>}
          <div className="flex flex-wrap justify-end gap-2">
            <Button tone="ghost" onClick={() => void clearToken()} icon="trash">
              Clear Local Token
            </Button>
            <Button tone="primary" onClick={() => void verifyToken()} disabled={authBusy} icon="key">
              {authBusy ? 'Verifying…' : 'Save & Verify'}
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
}
