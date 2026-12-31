import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import QRCode from 'qrcode';
import { useApp } from '../AppContext';
import { Icon } from '../components/Icon';
import { Badge, Button, EmptyState, ErrorNote, Modal } from '../components/Ui';
import { ApiError, apiGet, apiSend, fetchCameraSnapshot } from '../lib/api';
import { copyText } from '../lib/clipboard';
import { formatDuration, formatTimeOfDay } from '../lib/format';
import type {
  AuthStatus,
  BackupStatus,
  BatteryGuardStatus,
  CameraListResponse,
  ClockNow,
  DisplayStatus,
  NetworkSummary,
  ProbeStatus,
  RegisteredService,
  ServiceListResponse,
  Telemetry,
  WifiQr,
} from '../lib/types';

type LauncherFilter = 'all' | 'apps' | 'services' | 'hosts';

const CORE_ROUTES: Record<string, string> = {
  dashboard: '/',
  'cctv-bridge': '/cctv',
  'clock-service': '/clock',
  'net-monitor': '/services',
  'sys-monitor': '/settings',
  'backup-sync': '/settings',
};

function hostShortLabel(host: RegisteredService['host']): string {
  if (host === 'primary') return 'A51';
  if (host === 'intermittent') return 'Media Laptop';
  return 'Main PC';
}

function clusterAccent(cluster: RegisteredService['cluster']): string {
  if (cluster === 'apps') return 'var(--cat-apps)';
  if (cluster === 'info') return 'var(--cat-info)';
  return 'var(--cat-services)';
}

function serviceStateText(service: RegisteredService): string {
  if (service.state === 'online' || service.online) {
    return service.latency_ms !== null && service.latency_ms !== undefined
      ? `${Math.round(service.latency_ms)}ms`
      : 'Online';
  }
  if (service.state === 'offline_expected' || service.intermittent_expected_offline) return 'Normal';
  if (service.state === 'offline') return 'Offline';
  return '…';
}

function serviceStateDotColor(service: RegisteredService): string {
  if (service.state === 'online' || service.online) return 'var(--status-ok)';
  if (service.state === 'offline_expected' || service.intermittent_expected_offline) return 'var(--ink-muted)';
  if (service.state === 'offline') return 'var(--status-danger)';
  return 'var(--ink-muted)';
}

function hostSummaryText(host: { state: string; expected_offline?: boolean } | undefined): string {
  if (!host) return 'Unknown';
  if (host.state === 'online') return 'Online';
  if (host.expected_offline || host.state === 'offline_expected') return 'Normal Off';
  if (host.state === 'offline') return 'Offline';
  return 'Unknown';
}

export function HomePage() {
  const { navigate, notify, openAuthModal } = useApp();
  const [summary, setSummary] = useState<NetworkSummary | null>(null);
  const [telemetry, setTelemetry] = useState<Telemetry | null>(null);
  const [display, setDisplay] = useState<DisplayStatus | null>(null);
  const [displayFetchedAt, setDisplayFetchedAt] = useState(Date.now());
  const [probeStatus, setProbeStatus] = useState<ProbeStatus | null>(null);
  const [cameras, setCameras] = useState<CameraListResponse | null>(null);
  const [clockNow, setClockNow] = useState<ClockNow | null>(null);
  const [clockOffset, setClockOffset] = useState(0);
  const [batteryGuard, setBatteryGuard] = useState<BatteryGuardStatus | null>(null);
  const [backupStatus, setBackupStatus] = useState<BackupStatus | null>(null);
  const [services, setServices] = useState<RegisteredService[]>([]);
  const [authStatus, setAuthStatus] = useState<AuthStatus>({ auth_configured: false, authenticated: false });
  const [now, setNow] = useState(() => new Date());
  const [errors, setErrors] = useState<string[]>([]);
  const [filter, setFilter] = useState<LauncherFilter>('all');
  const [probeBusy, setProbeBusy] = useState(false);
  const [busy, setBusy] = useState(false);
  const [wifiModalOpen, setWifiModalOpen] = useState(false);
  const [wifiQr, setWifiQr] = useState<WifiQr | null>(null);
  const [wifiLoading, setWifiLoading] = useState(false);
  const [wifiError, setWifiError] = useState('');
  const [tileQrModal, setTileQrModal] = useState<{ name: string; url: string; svg: string } | null>(null);
  const [tileQrLoading, setTileQrLoading] = useState(false);
  const [snapshotUrl, setSnapshotUrl] = useState('');
  const [snapshotState, setSnapshotState] = useState('offline');
  const [snapshotLastSeen, setSnapshotLastSeen] = useState('-1');
  const snapshotUrlRef = useRef('');

  const load = useCallback(async () => {
    const calls = [
      ['network', apiGet<NetworkSummary>('/api/network/summary')],
      ['telemetry', apiGet<Telemetry>('/api/system/telemetry')],
      ['display', apiGet<DisplayStatus>('/api/display/timeout')],
      ['probes', apiGet<ProbeStatus>('/api/probes/status')],
      ['cameras', apiGet<CameraListResponse>('/api/cameras')],
      ['clock', apiGet<ClockNow>('/api/clock/now')],
      ['batteryGuard', apiGet<BatteryGuardStatus>('/api/system/battery-guard')],
      ['backups', apiGet<BackupStatus>('/api/backups/status')],
      ['services', apiGet<ServiceListResponse>('/api/registry/services')],
      ['auth', apiGet<AuthStatus>('/api/auth/status')],
    ] as const;
    const results = await Promise.allSettled(calls.map(([, promise]) => promise));
    const failed: string[] = [];
    results.forEach((result, index) => {
      const key = calls[index][0];
      if (result.status === 'fulfilled') {
        if (key === 'network') setSummary(result.value as NetworkSummary);
        else if (key === 'telemetry') setTelemetry(result.value as Telemetry);
        else if (key === 'display') {
          setDisplay(result.value as DisplayStatus);
          setDisplayFetchedAt(Date.now());
        } else if (key === 'probes') setProbeStatus(result.value as ProbeStatus);
        else if (key === 'cameras') setCameras(result.value as CameraListResponse);
        else if (key === 'clock') {
          const clockValue = result.value as ClockNow;
          setClockNow(clockValue);
          setClockOffset(clockValue.now_utc_epoch - Date.now() / 1000);
        } else if (key === 'batteryGuard') setBatteryGuard(result.value as BatteryGuardStatus);
        else if (key === 'backups') setBackupStatus(result.value as BackupStatus);
        else if (key === 'services') {
          const list = (result.value as ServiceListResponse).services
            .filter((item) => item.enabled)
            .sort((a, b) => a.position - b.position || a.id.localeCompare(b.id));
          setServices(list);
        } else if (key === 'auth') setAuthStatus(result.value as AuthStatus);
      } else {
        failed.push(key);
      }
    });
    setErrors(failed.length ? [`Some Gateway data is unavailable (${failed.join(', ')}).`] : []);
  }, []);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), 10000);
    return () => window.clearInterval(timer);
  }, [load]);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  const primaryCamera = cameras?.cameras[0];

  useEffect(() => {
    if (!primaryCamera) return;
    let cancelled = false;
    const refresh = async () => {
      try {
        const snap = await fetchCameraSnapshot(primaryCamera.id);
        if (cancelled) {
          URL.revokeObjectURL(snap.url);
          return;
        }
        if (snapshotUrlRef.current) URL.revokeObjectURL(snapshotUrlRef.current);
        snapshotUrlRef.current = snap.url;
        setSnapshotUrl(snap.url);
        setSnapshotState(snap.state);
        setSnapshotLastSeen(snap.lastSeenSeconds);
      } catch {
        if (!cancelled) setSnapshotState('offline');
      }
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), 6000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [primaryCamera]);

  useEffect(() => {
    return () => {
      if (snapshotUrlRef.current) URL.revokeObjectURL(snapshotUrlRef.current);
    };
  }, []);

  const serverNowEpoch = Date.now() / 1000 + clockOffset;

  const keepAwakeRemaining = useMemo(() => {
    if (!display?.keep_awake_active) return 0;
    const elapsed = (Date.now() - displayFetchedAt) / 1000;
    return Math.max(0, display.keep_awake_remaining_seconds - elapsed);
  }, [display, displayFetchedAt, now]);

  const nextAlarmText = useMemo(() => {
    if (!clockNow?.next_alarm || clockNow.next_alarm_at_utc === null) return null;
    const alarm = clockNow.next_alarm;
    const remaining = Math.max(0, clockNow.next_alarm_at_utc - serverNowEpoch);
    return {
      title: `${formatTimeOfDay(alarm.hour, alarm.minute)} ${alarm.label}`,
      detail: `in ${formatDuration(remaining)}`,
    };
  }, [clockNow, serverNowEpoch]);

  const activeTimerText = useMemo(() => {
    const timer = clockNow?.active_timers.find((item) => item.status === 'running' || item.status === 'ringing');
    if (!timer) return null;
    if (timer.status === 'ringing') return { title: `${timer.label} ringing`, detail: 'Timer' };
    const remaining = Math.max(0, timer.expires_at_utc - serverNowEpoch);
    return { title: `${timer.label} ${formatDuration(remaining)}`, detail: 'Active Timer' };
  }, [clockNow, serverNowEpoch]);

  const ribbonClockPill = activeTimerText || nextAlarmText || { title: 'No alarms', detail: '' };

  const extendKeepAwake = async () => {
    setBusy(true);
    try {
      const updated = await apiSend<DisplayStatus>('POST', '/api/display/keep-awake', { minutes: 10 });
      setDisplay(updated);
      setDisplayFetchedAt(Date.now());
      notify('Keep Awake Window extended by 10 minutes.', 'ok');
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusy(false);
    }
  };

  const resumeBatteryGuard = async () => {
    setBusy(true);
    try {
      const updated = await apiSend<BatteryGuardStatus>('POST', '/api/system/battery-guard/resume');
      setBatteryGuard(updated);
      notify('Battery Guard lockout cleared. Services may resume.', 'ok');
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusy(false);
    }
  };

  const runProbes = async () => {
    setProbeBusy(true);
    try {
      await apiSend('POST', '/api/probes/run');
      notify('Service Probes refreshed.', 'ok');
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setProbeBusy(false);
    }
  };

  const openWifiQr = async () => {
    setWifiModalOpen(true);
    setWifiLoading(true);
    setWifiError('');
    try {
      const qr = await apiGet<WifiQr>('/api/wifi/qr');
      setWifiQr(qr);
    } catch (error) {
      setWifiError(error instanceof ApiError ? error.message : 'Unable to load Home Wi-Fi QR.');
    } finally {
      setWifiLoading(false);
    }
  };

  const openTileQr = async (service: RegisteredService) => {
    if (!service.open_url) return;
    setTileQrModal({ name: service.name, url: service.open_url, svg: '' });
    setTileQrLoading(true);
    try {
      const svg = await QRCode.toString(service.open_url, {
        type: 'svg',
        margin: 1,
        width: 220,
        color: { dark: '#08090b', light: '#ffffff' },
      });
      setTileQrModal({ name: service.name, url: service.open_url, svg });
    } catch {
      setTileQrModal({ name: service.name, url: service.open_url, svg: '' });
      notify('Unable to generate QR code for this Service.', 'warn');
    } finally {
      setTileQrLoading(false);
    }
  };

  const copySsid = async () => {
    if (!wifiQr?.ssid) return;
    const ok = await copyText(wifiQr.ssid);
    notify(ok ? 'Wi-Fi SSID copied.' : 'Copy unavailable; select the SSID manually.', ok ? 'ok' : 'warn');
  };

  const thermal = telemetry?.thermal_guard;
  const thermalAlert = thermal?.state === 'warning' || thermal?.state === 'critical';
  const guardActive = Boolean(
    batteryGuard &&
      (batteryGuard.current_tier !== 'normal' || batteryGuard.manual_start_required || batteryGuard.tier !== 'normal')
  );
  const guardAlert = Boolean(
    batteryGuard && (guardActive || batteryGuard.current_tier === 'tier2_stop_all' || batteryGuard.current_tier === 'tier3_shutdown')
  );

  const weekdayShort = now.toLocaleDateString([], { weekday: 'short' }).toUpperCase();
  const dayMonth = `${now.getDate()} ${now.toLocaleDateString([], { month: 'short' }).toUpperCase()}`;
  const timeText = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
  const secondsText = String(now.getSeconds()).padStart(2, '0');
  const wanLatency =
    summary?.avg_latency_ms !== null && summary?.avg_latency_ms !== undefined
      ? `${Math.round(summary.avg_latency_ms)}ms`
      : summary?.wan_status || 'unknown';

  const filteredServices = useMemo(() => {
    if (filter === 'apps') return services.filter((item) => item.cluster === 'apps');
    if (filter === 'services') return services.filter((item) => item.cluster === 'services');
    if (filter === 'hosts') return services.filter((item) => item.host !== 'primary' || item.cluster === 'info');
    return services;
  }, [filter, services]);

  const onlineServices = services.filter((item) => item.state === 'online' || item.online).length;

  const handleTileClick = (service: RegisteredService) => {
    const coreRoute = CORE_ROUTES[service.id];
    if (coreRoute) {
      navigate(coreRoute);
      return;
    }
    if (service.open_url && service.id !== 'dashboard') {
      window.open(service.open_url, '_blank', 'noopener,noreferrer');
    }
  };

  const guardTierLabel =
    batteryGuard?.current_tier === 'tier3_shutdown'
      ? 'TIER 3'
      : batteryGuard?.current_tier === 'tier2_stop_all'
        ? 'TIER 2'
        : batteryGuard?.current_tier === 'tier1_shed'
          ? 'TIER 1'
          : 'OK';
  const guardPillText = batteryGuard
    ? `Guard: ${Math.round(batteryGuard.tier1_shed_percent)}/${Math.round(batteryGuard.tier2_stop_all_percent)}/${Math.round(batteryGuard.tier3_shutdown_percent)} ${guardTierLabel}`
    : 'Guard: 65/50/40 OK';

  const primaryHost = probeStatus?.hosts.intermittent;
  const workerHost = probeStatus?.hosts.worker;
  const backupText = backupStatus
    ? backupStatus.enabled_count === 0
      ? 'Inactive — Setup in Settings'
      : backupStatus.stale
        ? `Stale · ${backupStatus.snapshot_count} snapshots`
        : `Fresh · ${backupStatus.snapshot_count} snapshots`
    : 'Loading backups…';

  const authPillLabel = authStatus.authenticated ? 'Unlocked' : 'Read-only';

  return (
    <div className="home-shell min-w-0">
      {errors.length > 0 && <ErrorNote message={errors[0]} onRetry={() => void load()} />}

      {/* Ultra-slim 36px Skylight Command Ribbon */}
      <div className="home-command-ribbon min-w-0">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <div className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-line bg-tile px-2.5 py-1">
            <span className="rounded-md bg-amber/15 px-1.5 py-0.5 text-[10px] font-bold tracking-wider text-amber">
              {weekdayShort}
            </span>
            <span className="whitespace-nowrap font-mono text-[11px] font-semibold tabular-nums text-ink">
              {dayMonth}
            </span>
          </div>
          <div className="flex shrink-0 items-baseline whitespace-nowrap font-mono text-lg font-bold tabular-nums tracking-tight text-ink sm:text-xl">
            <span>{timeText}</span>
            <span className="ml-0.5 text-[10px] font-medium text-muted">:{secondsText}</span>
          </div>
          <button
            type="button"
            onClick={() => navigate('/clock')}
            className="inline-flex min-w-0 max-w-[210px] shrink items-center gap-1.5 rounded-full border border-line bg-tile px-2.5 py-1 text-[11px] font-semibold text-catClock hover:bg-surface2"
            title="Open Clock & Alarms"
          >
            <Icon name="bell" size={12} className="shrink-0" />
            <span className="truncate">{ribbonClockPill.title}</span>
            {ribbonClockPill.detail && (
              <span className="hidden shrink-0 font-mono text-[10px] font-normal tabular-nums text-muted xl:inline">
                {ribbonClockPill.detail}
              </span>
            )}
          </button>
        </div>

        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={() => void openWifiQr()}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-line bg-tile px-2.5 py-1 text-[11px] font-semibold text-ink hover:bg-surface2"
            title="Home Wi-Fi QR & ISP status"
          >
            <span
              className="h-1.5 w-1.5 rounded-full"
              style={{
                background:
                  summary?.wan_status === 'online'
                    ? 'var(--status-ok)'
                    : summary?.wan_status === 'degraded'
                      ? 'var(--status-warn)'
                      : 'var(--status-danger)',
              }}
            />
            <span className={`font-mono tabular-nums ${summary?.wan_status === 'online' ? 'text-emerald' : 'text-amber'}`}>
              WAN {wanLatency}
            </span>
            <Icon name="qr" size={12} className="text-muted" />
          </button>

          <button
            type="button"
            onClick={() => navigate('/settings')}
            className="inline-flex min-w-0 shrink-0 items-center gap-1.5 rounded-full border border-line bg-tile px-2.5 py-1 text-[11px] font-semibold text-ink hover:bg-surface2"
            title="Battery, Thermal Guard & Battery Guard"
          >
            <Icon name="battery" size={12} className="text-muted" />
            <span className="whitespace-nowrap font-mono tabular-nums">
              {telemetry
                ? `${telemetry.battery.percentage.toFixed(0)}% · ${telemetry.battery.temperature_c.toFixed(1)}°C`
                : '— · —'}
            </span>
            {guardAlert && (
              <span className="rounded-full bg-amber/15 px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-wide text-amber">
                {guardTierLabel}
              </span>
            )}
            {thermalAlert && (
              <span
                className={`rounded-full px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-wide ${
                  thermal?.state === 'critical' ? 'bg-rose/15 text-rose' : 'bg-amber/15 text-amber'
                }`}
              >
                {thermal?.state === 'critical' ? 'Thermal!' : 'Warm'}
              </span>
            )}
          </button>

          <button
            type="button"
            onClick={() => void extendKeepAwake()}
            disabled={busy}
            className="inline-flex shrink-0 items-center gap-1 rounded-full border border-line bg-tile px-2.5 py-1 text-[11px] font-semibold text-catClock hover:bg-surface2"
            title="Extend Keep Awake Window by +10 minutes"
          >
            <Icon name="zap" size={12} />
            <span className="whitespace-nowrap font-mono tabular-nums">
              +10m{display?.keep_awake_active ? ` · ${formatDuration(keepAwakeRemaining)}` : ''}
            </span>
          </button>

          <button
            type="button"
            onClick={() => openAuthModal()}
            className={`inline-flex shrink-0 items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-semibold ${
              authStatus.authenticated
                ? 'border-emerald/30 bg-emerald/10 text-emerald'
                : 'border-line2 bg-surface2 text-muted'
            }`}
            title="Bearer token status"
          >
            <Icon name={authStatus.authenticated ? 'unlock' : 'lock'} size={12} />
            <span>{authPillLabel}</span>
          </button>
        </div>
      </div>

      <div className="home-bento min-w-0">
        {/* LEFT HERO: All Apps & Services Skylight Launcher Board */}
        <section className="skylight-panel home-left-panel min-w-0 p-2">
          <div className="mb-2 flex min-w-0 flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-2">
              <h2 className="text-xs font-semibold uppercase tracking-wider text-ink">{'Apps & Services'}</h2>
              <span className="rounded-full border border-line bg-tile px-2 py-0.5 font-mono text-[10px] font-semibold tabular-nums text-muted">
                {onlineServices}/{services.length} online
              </span>
            </div>
            <div className="flex min-w-0 shrink-0 items-center gap-1.5">
              <div className="inline-flex rounded-lg border border-line bg-tile p-0.5 text-[10px]">
                {(['all', 'apps', 'services', 'hosts'] as const).map((key) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => setFilter(key)}
                    className={`rounded-md px-1.5 py-1 font-semibold capitalize transition-colors ${
                      filter === key ? 'bg-surface2 text-ink' : 'text-muted hover:text-ink'
                    }`}
                  >
                    {key === 'all' ? 'All' : key === 'apps' ? 'Apps' : key === 'services' ? 'Services' : 'Hosts'}
                  </button>
                ))}
              </div>
              <button
                type="button"
                onClick={() => void runProbes()}
                disabled={probeBusy}
                title="Run Service Probes"
                className="inline-flex h-6 w-6 items-center justify-center rounded-lg border border-line bg-tile text-muted hover:text-ink"
              >
                <Icon name="refresh" size={12} className={probeBusy ? 'animate-spin' : ''} />
              </button>
            </div>
          </div>

          <div className="home-launcher-scroll min-w-0">
            {filteredServices.length === 0 ? (
              <EmptyState icon="server" title="No Services match this filter" />
            ) : (
              <div className="skylight-launcher-grid">
                {filteredServices.map((service) => {
                  const coreRoute = CORE_ROUTES[service.id];
                  const hasOpen = Boolean(service.open_url) && service.id !== 'dashboard';
                  const showQr = hasOpen;
                  return (
                    <div
                      key={service.id}
                      role="button"
                      tabIndex={0}
                      onClick={() => handleTileClick(service)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter' || event.key === ' ') {
                          event.preventDefault();
                          handleTileClick(service);
                        }
                      }}
                      className="skylight-tile cursor-pointer px-[9px] py-[7px]"
                      style={{ '--tile-accent': clusterAccent(service.cluster) } as CSSProperties}
                    >
                      <div className="flex min-w-0 items-center justify-between gap-1.5">
                        <span className="min-w-0 truncate text-[12px] font-bold leading-tight tracking-[-0.01em] text-ink">
                          {service.name}
                        </span>
                        <span className="flex shrink-0 items-center gap-1 whitespace-nowrap font-mono text-[10px] tabular-nums text-muted">
                          <span
                            className="h-1.5 w-1.5 rounded-full"
                            style={{ background: serviceStateDotColor(service) }}
                          />
                          {serviceStateText(service)}
                        </span>
                      </div>
                      <div className="mt-1 flex min-w-0 items-center justify-between gap-1.5">
                        <span className="inline-flex min-w-0 items-center gap-1 truncate rounded-md bg-panel px-1.5 py-0.5 text-[9.5px] font-semibold text-muted">
                          {hostShortLabel(service.host)}
                        </span>
                        <div
                          className="flex shrink-0 items-center gap-1"
                          onClick={(event) => event.stopPropagation()}
                        >
                          {hasOpen && (
                            <a
                              href={service.open_url || '#'}
                              target="_blank"
                              rel="noreferrer"
                              className="inline-flex items-center gap-0.5 rounded-md border border-line bg-panel px-1.5 py-0.5 text-[9.5px] font-semibold text-catApps hover:text-ink"
                              title={`Open ${service.name}`}
                            >
                              Open
                              <Icon name="external" size={9} />
                            </a>
                          )}
                          {showQr && (
                            <button
                              type="button"
                              onClick={() => void openTileQr(service)}
                              className="inline-flex h-5 w-5 items-center justify-center rounded-md border border-line bg-panel text-muted hover:text-ink"
                              title={`Show QR code for ${service.name}`}
                              aria-label={`QR code for ${service.name}`}
                            >
                              <Icon name="qr" size={10} />
                            </button>
                          )}
                          {coreRoute && !hasOpen && (
                            <span className="text-[11px] font-semibold text-faint" aria-hidden="true">
                              →
                            </span>
                          )}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </section>

        {/* RIGHT RAIL: Compact CCTV Mini-Card + Skylight Agenda & Power Guard */}
        <aside className="home-right-rail flex min-w-0 flex-col gap-2.5">
          <button
            type="button"
            onClick={() => navigate('/cctv')}
            className="cctv-mini-card skylight-panel relative h-[116px] w-full overflow-hidden text-left sm:h-[126px] lg:h-[160px]"
            title="Open CCTV"
          >
            {primaryCamera && snapshotUrl ? (
              <img
                src={snapshotUrl}
                alt={`${primaryCamera.name} Camera Feed preview`}
                className="h-full w-full object-cover"
              />
            ) : (
              <div className="flex h-full w-full items-center justify-center bg-black text-[11px] text-faint">
                {primaryCamera ? 'Loading Camera Feed preview…' : 'No Camera Feed configured'}
              </div>
            )}
            <div className="absolute inset-0 bg-gradient-to-t from-black/70 via-transparent to-black/30" />
            <div className="absolute left-2 top-2 flex items-center gap-1.5 rounded-full bg-black/70 px-2 py-0.5 text-[10px] font-semibold text-ink">
              <span
                className="h-1.5 w-1.5 rounded-full"
                style={{
                  background: primaryCamera?.adapter === 'mock'
                    ? 'var(--cat-apps)'
                    : snapshotState === 'online'
                      ? 'var(--status-ok)'
                      : snapshotState === 'reconnecting'
                        ? 'var(--status-warn)'
                        : 'var(--status-danger)',
                }}
              />
              <span className="max-w-[120px] truncate">{primaryCamera?.name || 'Camera'}</span>
              <span className="rounded bg-white/10 px-1 py-0.5 text-[8.5px] font-bold uppercase tracking-wider text-muted">
                {primaryCamera?.adapter === 'mock'
                  ? 'MOCK'
                  : snapshotState === 'online'
                    ? 'LIVE'
                    : snapshotState === 'reconnecting'
                      ? 'RECONNECTING'
                      : 'OFFLINE'}
              </span>
              {snapshotState === 'reconnecting' && (
                <span className="font-mono text-[9px] tabular-nums text-amber">{snapshotLastSeen}s</span>
              )}
            </div>
            <div className="absolute bottom-2 right-2 rounded-full bg-black/65 px-2 py-0.5 text-[10px] font-semibold text-ink">
              Full CCTV →
            </div>
          </button>

          <section className="skylight-panel home-agenda-card min-w-0 p-2.5">
            <div className="space-y-1.5">
              <button
                type="button"
                onClick={() => navigate('/clock')}
                className="flex w-full min-w-0 items-center gap-2 rounded-[9px] border border-line bg-tile px-2 py-1.5 text-left hover:bg-surface2"
                style={{ borderLeft: '3px solid var(--cat-clock)' }}
              >
                <Icon name="clock" size={13} className="shrink-0 text-catClock" />
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[11px] font-semibold text-ink">
                    {activeTimerText
                      ? activeTimerText.title
                      : nextAlarmText
                        ? `${nextAlarmText.title}`
                        : 'No upcoming Clock Alarm or Timer'}
                  </div>
                  <div className="truncate text-[10px] text-muted">
                    {activeTimerText
                      ? activeTimerText.detail
                      : nextAlarmText
                        ? `Next Clock Alarm · ${nextAlarmText.detail}`
                        : 'Schedule an alarm in Clock'}
                  </div>
                </div>
              </button>

              <button
                type="button"
                onClick={() => navigate('/services')}
                className="flex w-full min-w-0 items-center gap-2 rounded-[9px] border border-line bg-tile px-2 py-1.5 text-left hover:bg-surface2"
                style={{ borderLeft: '3px solid var(--cat-info)' }}
              >
                <Icon name="server" size={13} className="shrink-0 text-catInfo" />
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[11px] font-semibold text-ink">Hosts</div>
                  <div className="truncate text-[10px] text-muted">
                    Media Laptop: {hostSummaryText(primaryHost)} · Main PC: {hostSummaryText(workerHost)}
                  </div>
                </div>
              </button>

              <button
                type="button"
                onClick={() => navigate('/settings')}
                className="flex w-full min-w-0 items-center gap-2 rounded-[9px] border border-line bg-tile px-2 py-1.5 text-left hover:bg-surface2"
                style={{ borderLeft: '3px solid var(--cat-services)' }}
              >
                <Icon name="harddrive" size={13} className="shrink-0 text-catServices" />
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[11px] font-semibold text-ink">Backups</div>
                  <div className="truncate text-[10px] text-muted">{backupText}</div>
                </div>
              </button>
            </div>

            <div className="mt-2 space-y-1.5 border-t border-line pt-2">
              <div className="flex min-w-0 items-center gap-2">
                <div className="min-w-0 flex-1">
                  <div className="mb-1 flex items-center justify-between gap-2 text-[10px] text-muted">
                    <span className="truncate">{guardPillText}</span>
                    <span className="whitespace-nowrap font-mono tabular-nums text-ink">
                      {telemetry ? `${telemetry.battery.percentage.toFixed(0)}%` : '—'}
                    </span>
                  </div>
                  <div className="h-1.5 w-full overflow-hidden rounded-full bg-tile">
                    <div
                      className="h-full rounded-full transition-all duration-500"
                      style={{
                        width: `${Math.max(0, Math.min(100, telemetry?.battery.percentage ?? 0))}%`,
                        background: guardActive
                          ? 'var(--status-danger)'
                          : thermalAlert
                            ? 'var(--status-warn)'
                            : 'var(--status-ok)',
                      }}
                    />
                  </div>
                </div>
                {batteryGuard?.manual_start_required && (
                  <button
                    type="button"
                    onClick={() => void resumeBatteryGuard()}
                    disabled={busy}
                    className="shrink-0 rounded-full border border-amber/40 bg-amber/15 px-2 py-0.5 text-[10px] font-semibold text-amber hover:bg-amber/25"
                  >
                    Resume
                  </button>
                )}
              </div>
              <div className="flex min-w-0 items-center justify-between gap-2">
                <span className="truncate text-[10px] text-faint">
                  {telemetry?.battery.plugged || 'UNKNOWN'} · {telemetry?.battery.status || 'UNKNOWN'}
                </span>
                <button
                  type="button"
                  onClick={() => navigate('/guide')}
                  className="shrink-0 text-[10px] font-semibold text-muted underline-offset-2 hover:text-ink hover:underline"
                >
                  Cold-Start Guide ?
                </button>
              </div>
            </div>
          </section>
        </aside>
      </div>

      <Modal open={wifiModalOpen} onClose={() => setWifiModalOpen(false)} title="Home Wi-Fi QR">
        {wifiLoading && <p className="text-sm text-muted">Loading Home Wi-Fi QR…</p>}
        {wifiError && <ErrorNote message={wifiError} />}
        {!wifiLoading && wifiQr && (
          <div className="space-y-3">
            {wifiQr.configured ? (
              <>
                <div className="qr-card mx-auto max-w-[260px] rounded-2xl bg-white p-4">
                  <div dangerouslySetInnerHTML={{ __html: wifiQr.svg || '' }} />
                </div>
                <div className="flex min-w-0 items-center justify-between gap-2 rounded-xl border border-line bg-tile px-3 py-2">
                  <div className="min-w-0">
                    <div className="truncate text-sm font-semibold text-ink">{wifiQr.ssid}</div>
                    <div className="truncate font-mono text-[11px] text-muted">{wifiQr.wifi_uri_redacted}</div>
                  </div>
                  <Button size="sm" icon="copy" onClick={() => void copySsid()}>
                    Copy SSID
                  </Button>
                </div>
                <p className="text-xs text-muted">{wifiQr.message}</p>
              </>
            ) : (
              <div className="space-y-2">
                <p className="text-sm text-muted">{wifiQr.message}</p>
                <p className="text-xs text-faint">Set HOME_WIFI_SSID and HOME_WIFI_PASSWORD in net-monitor .env.</p>
              </div>
            )}
          </div>
        )}
      </Modal>

      <Modal
        open={Boolean(tileQrModal)}
        onClose={() => setTileQrModal(null)}
        title={tileQrModal ? `${tileQrModal.name} QR` : 'QR'}
      >
        {tileQrModal && (
          <div className="space-y-3">
            {tileQrLoading ? (
              <p className="text-sm text-muted">Generating QR code…</p>
            ) : tileQrModal.svg ? (
              <div className="qr-card mx-auto max-w-[240px] rounded-2xl bg-white p-4">
                <div dangerouslySetInnerHTML={{ __html: tileQrModal.svg }} />
              </div>
            ) : (
              <p className="text-sm text-muted">QR code could not be generated.</p>
            )}
            <div className="truncate rounded-xl border border-line bg-tile px-3 py-2 font-mono text-[11px] text-muted">
              {tileQrModal.url}
            </div>
            <div className="flex justify-end">
              <Badge tone="muted">Offline-generated QR</Badge>
            </div>
          </div>
        )}
      </Modal>
    </div>
  );
}
