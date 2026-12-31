import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { useApp } from '../AppContext';
import {
  ApiError,
  apiGet,
  apiSend,
  clearStoredToken,
  getStoredToken,
  storeToken,
} from '../lib/api';
import { formatDuration } from '../lib/format';
import type { AuthStatus, DisplayStatus, NetworkSummary, Telemetry } from '../lib/types';
import { Icon, type IconName } from './Icon';
import { Button, Field, Modal } from './Ui';

interface DockEntry {
  path: string;
  label: string;
  shortLabel: string;
  subtitle: string;
  icon: IconName;
  title: string;
  description: string;
}

const DOCK_ITEMS: DockEntry[] = [
  {
    path: '/',
    label: 'THE DAY',
    shortLabel: 'DAY',
    subtitle: 'apps · agenda',
    icon: 'calendar',
    title: 'The Day',
    description: 'Today · Apps & Services · CCTV Preview',
  },
  {
    path: '/cctv',
    label: 'CCTV',
    shortLabel: 'CCTV',
    subtitle: 'live · timeline',
    icon: 'camera',
    title: 'CCTV',
    description: 'Camera Feeds · Live Video · Diagnostics · Recording Timeline',
  },
  {
    path: '/clock',
    label: 'CLOCK',
    shortLabel: 'CLOCK',
    subtitle: 'alarms · timers',
    icon: 'clock',
    title: 'Clock',
    description: 'Clock Alarms · Timers',
  },
  {
    path: '/services',
    label: 'NETWORK',
    shortLabel: 'NET',
    subtitle: 'wifi · hosts',
    icon: 'network',
    title: 'Network',
    description: 'Service Clusters · Connectivity Blackbox · Home Wi-Fi QR',
  },
  {
    path: '/settings',
    label: 'THE PHONE',
    shortLabel: 'PHONE',
    subtitle: 'guard · setup',
    icon: 'settings',
    title: 'The Phone',
    description: 'Primary Host · Battery Guard · Cache Quota · Backups',
  },
];

const GUIDE_ENTRY: DockEntry = {
  path: '/guide',
  label: 'GUIDE',
  shortLabel: 'GUIDE',
  subtitle: 'cold-start · help',
  icon: 'book',
  title: 'Cold-Start Guide',
  description: 'Zero-PC Startup · CCTV · Battery Guard · Recovery',
};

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

const WEEKDAYS_SHORT = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const WEEKDAYS_LONG = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const MONTHS_SHORT = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const MONTHS_LONG = [
  'January',
  'February',
  'March',
  'April',
  'May',
  'June',
  'July',
  'August',
  'September',
  'October',
  'November',
  'December',
];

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
  const current = DOCK_ITEMS.find((item) => item.path === currentPath) || (currentPath === '/guide' ? GUIDE_ENTRY : DOCK_ITEMS[0]);
  const [authStatus, setAuthStatus] = useState<AuthStatus>({
    auth_configured: false,
    authenticated: false,
  });
  const [tokenInput, setTokenInput] = useState('');
  const [authBusy, setAuthBusy] = useState(false);
  const [authMessage, setAuthMessage] = useState('');
  const [drift, setDrift] = useState(false);
  const [now, setNow] = useState(() => new Date());
  const [telemetry, setTelemetry] = useState<Telemetry | null>(null);
  const [network, setNetwork] = useState<NetworkSummary | null>(null);
  const [display, setDisplay] = useState<DisplayStatus | null>(null);
  const [displayFetchedAt, setDisplayFetchedAt] = useState(Date.now());
  const [isFullscreen, setIsFullscreen] = useState(false);
  const lastActivity = useRef(Date.now());

  const refreshAuth = useCallback(async () => {
    try {
      const status = await apiGet<AuthStatus>('/api/auth/status');
      setAuthStatus(status);
    } catch {
      setAuthStatus({ auth_configured: false, authenticated: false });
    }
  }, []);

  const loadHeaderTelemetry = useCallback(async () => {
    const calls = [
      ['telemetry', apiGet<Telemetry>('/api/system/telemetry')],
      ['network', apiGet<NetworkSummary>('/api/network/summary')],
      ['display', apiGet<DisplayStatus>('/api/display/timeout')],
    ] as const;
    const results = await Promise.allSettled(calls.map(([, promise]) => promise));
    results.forEach((result, index) => {
      if (result.status !== 'fulfilled') return;
      const key = calls[index][0];
      if (key === 'telemetry') setTelemetry(result.value as Telemetry);
      else if (key === 'network') setNetwork(result.value as NetworkSummary);
      else if (key === 'display') {
        setDisplay(result.value as DisplayStatus);
        setDisplayFetchedAt(Date.now());
      }
    });
  }, []);

  useEffect(() => {
    void refreshAuth();
  }, [refreshAuth, path]);

  useEffect(() => {
    void loadHeaderTelemetry();
    const timer = window.setInterval(() => void loadHeaderTelemetry(), 10000);
    return () => window.clearInterval(timer);
  }, [loadHeaderTelemetry]);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    const onFullscreen = () => setIsFullscreen(Boolean(document.fullscreenElement));
    document.addEventListener('fullscreenchange', onFullscreen);
    return () => document.removeEventListener('fullscreenchange', onFullscreen);
  }, []);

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
    if (!display?.keep_awake_active) return;
    let sentinel: WakeLockSentinelLike | null = null;
    let cancelled = false;
    const syncWakeLock = async () => {
      try {
        const secure =
          Boolean(window.isSecureContext) ||
          ['localhost', '127.0.0.1', '::1'].includes(window.location.hostname);
        const wakeLock = (navigator as WakeLockNavigator).wakeLock;
        if (secure && wakeLock && !sentinel) {
          const acquired = await wakeLock.request('screen');
          if (cancelled) {
            await acquired.release();
            return;
          }
          sentinel = acquired;
        }
      } catch {
        /* Screen Wake Lock is optional and may be denied by browser policy. */
      }
    };
    void syncWakeLock();
    return () => {
      cancelled = true;
      if (sentinel) {
        const previous = sentinel;
        sentinel = null;
        void previous.release().catch(() => undefined);
      }
    };
  }, [display?.keep_awake_active]);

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

  const extendKeepAwake = async () => {
    try {
      const updated = await apiSend<DisplayStatus>('POST', '/api/display/keep-awake', { minutes: 10 });
      setDisplay(updated);
      setDisplayFetchedAt(Date.now());
      notify('Keep Awake Window extended by +10 min.', 'ok');
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    }
  };

  const toggleFullscreen = async () => {
    try {
      if (document.fullscreenElement) {
        await document.exitFullscreen();
      } else {
        await document.documentElement.requestFullscreen();
      }
    } catch {
      notify('Fullscreen is not available in this browser.', 'warn');
    }
  };

  const hasStoredToken = Boolean(getStoredToken());
  const authTitle = !authStatus.auth_configured
    ? 'Auth not configured'
    : authStatus.authenticated
      ? 'Unlocked'
      : hasStoredToken
        ? 'Token set'
        : 'Read-only';
  const batteryGuard = telemetry?.battery_guard;
  const guardActive = Boolean(
    batteryGuard &&
      (batteryGuard.current_tier !== 'normal' || batteryGuard.manual_start_required || batteryGuard.tier === 'tier2_stop_all' || batteryGuard.tier === 'tier3_shutdown')
  );
  const thermalAlert = telemetry?.thermal_guard.state === 'warning' || telemetry?.thermal_guard.state === 'critical';
  const guardTierShort =
    batteryGuard?.current_tier === 'tier3_shutdown'
      ? 'T3'
      : batteryGuard?.current_tier === 'tier2_stop_all'
        ? 'T2'
        : batteryGuard?.current_tier === 'tier1_shed'
          ? 'T1'
          : '';
  const wanLatency =
    network?.avg_latency_ms !== null && network?.avg_latency_ms !== undefined
      ? `${Math.round(network.avg_latency_ms)}ms`
      : network?.wan_status || '—';
  const keepAwakeRemaining = display?.keep_awake_active
    ? Math.max(0, display.keep_awake_remaining_seconds - (Date.now() - displayFetchedAt) / 1000)
    : 0;
  const dateShort = `${WEEKDAYS_SHORT[now.getDay()]} ${now.getDate()} ${MONTHS_SHORT[now.getMonth()]}`;
  const dateLong = `${WEEKDAYS_LONG[now.getDay()]} ${now.getDate()} ${MONTHS_LONG[now.getMonth()]}`;
  const timeText = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });

  const autoDimOpacity = prefs.auto_dim_enabled
    ? Math.max(0.05, Math.min(0.6, 1 - prefs.auto_dim_level))
    : 0;

  return (
    <div className="app-shell min-w-0">
      {/* Fixed / sticky editorial Burrow header with gold hairline */}
      <header className="burrow-header">
        <div className="burrow-header-left min-w-0">
          <span className="burrow-header-title font-editorial text-sm sm:text-base font-semibold uppercase tracking-[0.22em] text-[var(--ink-on-canvas)]">
            THE BURROW
          </span>
          <span className="burrow-header-sub hidden md:block">POCKET HOMELAB</span>
        </div>

        <div className="hidden min-w-0 items-center gap-2 sm:flex">
          <button
            type="button"
            onClick={() => navigate('/settings')}
            className="burrow-header-pill"
            title="Primary Host battery, Thermal Guard & Battery Guard"
          >
            <Icon name="battery" size={11} className="text-[var(--gold)]" />
            <span className="font-mono tabular-nums">
              {telemetry
                ? `${telemetry.battery.percentage.toFixed(0)}% · ${telemetry.battery.temperature_c.toFixed(0)}°C`
                : '— · —'}
            </span>
            {(guardActive || thermalAlert) && (
              <span
                className="rounded-full px-1.5 py-0.5 text-[8px] font-bold uppercase tracking-wider"
                style={{
                  color: 'var(--gold)',
                  background: 'var(--gold-faint)',
                }}
              >
                {guardActive ? guardTierShort || 'GUARD' : 'WARM'}
              </span>
            )}
          </button>

          <button
            type="button"
            onClick={() => navigate('/services')}
            className="burrow-header-pill"
            title="WAN connectivity & latency"
          >
            <span
              className="h-1.5 w-1.5 rounded-full"
              style={{
                background:
                  network?.wan_status === 'online'
                    ? 'var(--status-ok)'
                    : network?.wan_status === 'degraded'
                      ? 'var(--status-warn)'
                      : 'var(--status-danger)',
              }}
            />
            <span className="font-mono tabular-nums">WAN {wanLatency}</span>
          </button>

          <button
            type="button"
            onClick={() => void extendKeepAwake()}
            className="burrow-header-pill"
            title="Extend Keep Awake Window by +10 minutes"
          >
            <Icon name="zap" size={11} className="text-[var(--gold)]" />
            <span className="font-mono tabular-nums">
              +10m{display?.keep_awake_active ? ` · ${formatDuration(keepAwakeRemaining)}` : ''}
            </span>
          </button>
        </div>

        <div className="flex min-w-0 shrink-0 items-center gap-1.5 sm:gap-2">
          <div className="text-right leading-none">
            <span className="burrow-date-long text-[11px] text-[var(--ink-on-canvas-muted)] sm:text-xs">
              {dateLong}
            </span>
            <span className="burrow-date-short text-[11px] text-[var(--ink-on-canvas-muted)]">{dateShort}</span>
          </div>
          <span className="font-editorial text-lg font-semibold leading-none tabular-nums text-[var(--ink-on-canvas)] sm:text-2xl">
            {timeText}
          </span>
          <button
            type="button"
            onClick={() => void toggleFullscreen()}
            className={isFullscreen ? 'burrow-icon-btn active' : 'burrow-icon-btn'}
            title="Fullscreen Dock Mode"
            aria-label="Toggle Fullscreen"
          >
            <Icon name={isFullscreen ? 'minimize' : 'maximize'} size={14} />
          </button>
          <button
            type="button"
            onClick={() => navigate('/guide')}
            className={`burrow-icon-btn ${currentPath === '/guide' ? 'active' : ''}`}
            title="Cold-Start Guide"
            aria-label="Cold-Start Guide"
          >
            <Icon name="helpCircle" size={14} />
          </button>
          <button
            type="button"
            onClick={openAuthModal}
            className="burrow-icon-btn"
            title={`Bearer token: ${authTitle}`}
            aria-label={`Bearer token: ${authTitle}`}
          >
            <Icon name={authStatus.authenticated ? 'unlock' : 'lock'} size={14} />
            <span className="hidden text-[9px] lg:inline">{authStatus.authenticated ? 'Unlocked' : 'Read-only'}</span>
          </button>
        </div>
      </header>

      <div className="burrow-stage min-w-0">
        <div className={`burrow-stage-inner min-w-0 ${isHome ? 'burrow-stage-home' : ''}`}>
          <div className={drift ? 'oled-drift min-w-0' : 'min-w-0'}>
            {!isHome && (
              <div className="burrow-breadcrumb">
                <div className="flex min-w-0 items-baseline gap-2">
                  <span className="text-[9px] font-semibold uppercase tracking-[0.18em] text-[var(--ink-on-canvas-muted)]">
                    THE BURROW /
                  </span>
                  <span className="font-editorial truncate text-sm font-semibold text-[var(--ink-on-canvas)]">
                    {current.title}
                  </span>
                </div>
                <span className="hidden truncate text-[10.5px] text-[var(--ink-on-canvas-muted)] sm:inline">
                  {current.description}
                </span>
              </div>
            )}
            <main className="min-w-0">{children}</main>
          </div>
        </div>
      </div>

      {/* Fixed bottom 5-button double-gold-bordered command dock */}
      <nav className="burrow-dock" aria-label="The Burrow command dock">
        {DOCK_ITEMS.map((item) => {
          const active = currentPath === item.path;
          return (
            <button
              key={item.path}
              type="button"
              onClick={() => navigate(item.path)}
              title={`${item.label} — ${item.subtitle}`}
              className={`burrow-dock-btn ${active ? 'active' : ''}`}
              aria-current={active ? 'page' : undefined}
            >
              <Icon name={item.icon} size={17} />
              <span className="burrow-dock-text">
                <span className="burrow-dock-title burrow-dock-title-long">{item.label}</span>
                <span className="burrow-dock-title burrow-dock-title-short">{item.shortLabel}</span>
                <span className="burrow-dock-sub">{item.subtitle}</span>
              </span>
            </button>
          );
        })}
      </nav>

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
