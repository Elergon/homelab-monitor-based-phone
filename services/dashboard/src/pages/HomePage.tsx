import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import QRCode from 'qrcode';
import { useApp } from '../AppContext';
import { Icon } from '../components/Icon';
import { Badge, Button, EmptyState, ErrorNote, Modal } from '../components/Ui';
import { ApiError, apiGet, apiSend, fetchCameraSnapshot } from '../lib/api';
import { copyText } from '../lib/clipboard';
import { formatDuration, formatTimeOfDay } from '../lib/format';
import type {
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

const MONOGRAMS: Record<string, string> = {
  dashboard: 'D',
  'cctv-bridge': 'CV',
  'clock-service': 'CL',
  'net-monitor': 'NW',
  'sys-monitor': 'SY',
  'backup-sync': 'BK',
  'phoneshare-hub': 'PS',
  'media-laptop-immich': 'IM',
  'media-laptop-samba': 'SM',
  'main-pc-host': 'PC',
  'personal-agent': 'PA',
  paperclip: 'PP',
};

function monogramFor(service: RegisteredService): string {
  const known = MONOGRAMS[service.id];
  if (known) return known;
  const lowerId = service.id.toLowerCase();
  if (lowerId.includes('phoneshare')) return 'PS';
  if (lowerId.includes('immich')) return 'IM';
  if (lowerId.includes('samba')) return 'SM';
  if (lowerId.includes('main-pc')) return 'PC';
  const words = service.name.trim().split(/\s+/).filter(Boolean);
  if (words.length >= 2) {
    return `${words[0][0]}${words[1][0]}`.toUpperCase();
  }
  const cleaned = (words[0] || '?').replace(/[^A-Za-z0-9]/g, '');
  return cleaned.slice(0, 2).toUpperCase() || '?';
}

function categoryPalette(cluster: RegisteredService['cluster']): { fg: string; bg: string } {
  if (cluster === 'apps') return { fg: 'var(--cat-apps)', bg: 'var(--cat-apps-bg)' };
  if (cluster === 'info') return { fg: 'var(--cat-info)', bg: 'var(--cat-info-bg)' };
  return { fg: 'var(--cat-services)', bg: 'var(--cat-services-bg)' };
}

function serviceRingColor(service: RegisteredService): string {
  if (service.state === 'online' || service.online) return 'var(--status-ok)';
  if (service.state === 'offline_expected' || service.intermittent_expected_offline) return 'var(--border-strong)';
  if (service.state === 'offline') return 'var(--status-danger)';
  return 'var(--border-strong)';
}

function serviceSubtitle(service: RegisteredService): string {
  const external = Boolean(service.open_url) && service.id !== 'dashboard';
  if (service.state === 'online' || service.online) {
    if (external) return 'Open ↗';
    return service.latency_ms !== null && service.latency_ms !== undefined
      ? `${Math.round(service.latency_ms)}ms`
      : 'Online';
  }
  if (service.state === 'offline_expected' || service.intermittent_expected_offline) return 'Normal';
  if (service.state === 'offline') return 'Offline';
  return '…';
}

function hostDotColor(host: { state: string; expected_offline?: boolean } | undefined): string {
  if (!host) return 'var(--ink-muted)';
  if (host.state === 'online') return 'var(--status-ok)';
  if (host.expected_offline || host.state === 'offline_expected') return 'var(--ink-muted)';
  if (host.state === 'offline') return 'var(--status-danger)';
  return 'var(--ink-muted)';
}

function formatInDuration(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  const hours = Math.floor(safe / 3600);
  const minutes = Math.floor((safe % 3600) / 60);
  if (hours > 0) return `in ${hours}h ${minutes}m`;
  return `in ${minutes}m`;
}

export function HomePage() {
  const { navigate, notify } = useApp();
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
        }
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

  const activeTimer = useMemo(
    () => clockNow?.active_timers.find((item) => item.status === 'running' || item.status === 'ringing') || null,
    [clockNow]
  );

  const timerRemaining = useMemo(() => {
    if (!activeTimer) return 0;
    if (activeTimer.status === 'ringing') return 0;
    return Math.max(0, activeTimer.expires_at_utc - serverNowEpoch);
  }, [activeTimer, serverNowEpoch]);

  const nextAlarmRow = useMemo(() => {
    if (!clockNow?.next_alarm || clockNow.next_alarm_at_utc === null) return null;
    const alarm = clockNow.next_alarm;
    const remaining = Math.max(0, clockNow.next_alarm_at_utc - serverNowEpoch);
    return {
      time: formatTimeOfDay(alarm.hour, alarm.minute),
      label: alarm.label,
      detail: formatInDuration(remaining),
    };
  }, [clockNow, serverNowEpoch]);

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
        color: { dark: '#241b16', light: '#ffffff' },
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

  const filteredServices = useMemo(() => {
    if (filter === 'apps') return services.filter((item) => item.cluster === 'apps');
    if (filter === 'services') return services.filter((item) => item.cluster === 'services');
    if (filter === 'hosts') return services.filter((item) => item.host !== 'primary' || item.cluster === 'info');
    return services;
  }, [filter, services]);

  const onlineServices = services.filter((item) => item.state === 'online' || item.online).length;

  const handleMedallionClick = (service: RegisteredService) => {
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
  const guardActive = Boolean(
    batteryGuard &&
      (batteryGuard.current_tier !== 'normal' ||
        batteryGuard.manual_start_required ||
        batteryGuard.tier === 'tier2_stop_all' ||
        batteryGuard.tier === 'tier3_shutdown')
  );
  const guardPillText = batteryGuard
    ? `Guard ${Math.round(batteryGuard.tier1_shed_percent)}/${Math.round(batteryGuard.tier2_stop_all_percent)}/${Math.round(batteryGuard.tier3_shutdown_percent)} ${guardTierLabel}`
    : 'Guard 65/50/40 OK';

  const backupText = backupStatus
    ? backupStatus.enabled_count === 0
      ? 'Inactive — Setup'
      : backupStatus.stale
        ? `Stale · ${backupStatus.snapshot_count} snapshots`
        : `Fresh · ${backupStatus.snapshot_count} snapshots`
    : 'Loading…';

  const agendaCount = (activeTimer ? 1 : 0) + 2;
  const thermalState = telemetry?.thermal_guard.state || 'ok';
  const freeRamGb = telemetry ? telemetry.memory.available_mb / 1024 : null;
  const intermittentHost = probeStatus?.hosts.intermittent;
  const workerHost = probeStatus?.hosts.worker;
  const wanStatus = summary?.wan_status || 'unknown';
  const wanLatency =
    summary?.avg_latency_ms !== null && summary?.avg_latency_ms !== undefined
      ? `${Math.round(summary.avg_latency_ms)}ms`
      : wanStatus;
  const keepAwakeActive = Boolean(display?.keep_awake_active);

  return (
    <div className="burrow-home min-w-0">
      {errors.length > 0 && <ErrorNote message={errors[0]} onRetry={() => void load()} />}

      <div className="burrow-home-grid">
        {/* LEFT COLUMN: TODAY agenda + CONNECTIVITY & POWER */}
        <div className="burrow-col">
          <section className="burrow-card burrow-card-compact burrow-today-card flex min-w-0 flex-col p-2.5 sm:p-3">
            <div className="mb-2 flex min-w-0 items-center justify-between gap-2">
              <h2 className="text-[10px] font-semibold uppercase tracking-[0.18em] text-muted">TODAY</h2>
              <span className="font-mono text-[10px] tabular-nums text-faint">{agendaCount} items</span>
            </div>
            <div className="burrow-today-list min-w-0 flex-1 space-y-1.5">
              {activeTimer && (
                <button
                  type="button"
                  onClick={() => navigate('/clock')}
                  className="flex w-full min-w-0 items-start gap-2 rounded-lg border border-line bg-tile px-2 py-1.5 text-left hover:bg-surface2"
                >
                  <span className="w-12 shrink-0 pt-0.5 font-mono text-[10px] font-semibold tabular-nums text-amber">
                    NOW
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="mb-0.5 inline-block rounded bg-amber/15 px-1.5 py-0.5 text-[8px] font-bold uppercase tracking-wider text-amber">
                      HAPPENING NOW
                    </span>
                    <span className="font-editorial block truncate text-[13px] font-semibold text-ink">
                      {activeTimer.label}
                    </span>
                    <span className="block font-mono text-[10px] tabular-nums text-muted">
                      {activeTimer.status === 'ringing' ? 'Timer ringing' : formatDuration(timerRemaining)}
                    </span>
                  </span>
                </button>
              )}

              <button
                type="button"
                onClick={() => navigate('/clock')}
                className="flex w-full min-w-0 items-start gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-tile"
              >
                <span className="w-12 shrink-0 pt-0.5 font-mono text-[10px] font-semibold tabular-nums text-catClock">
                  {nextAlarmRow ? nextAlarmRow.time : '--:--'}
                </span>
                <span className="min-w-0 flex-1">
                  <span className="font-editorial block truncate text-[13px] font-semibold text-ink">
                    {nextAlarmRow ? nextAlarmRow.label : 'No alarms — tap Clock'}
                  </span>
                  {nextAlarmRow && (
                    <span className="block font-mono text-[10px] tabular-nums text-muted">{nextAlarmRow.detail}</span>
                  )}
                </span>
              </button>

              <button
                type="button"
                onClick={() => navigate('/settings')}
                className="flex w-full min-w-0 items-start gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-tile"
              >
                <span className="w-12 shrink-0 pt-0.5 font-mono text-[9px] font-semibold uppercase tracking-wide text-catServices">
                  BACKUP
                </span>
                <span className="min-w-0 flex-1">
                  <span className="font-editorial block truncate text-[13px] font-semibold text-ink">
                    {backupText}
                  </span>
                  <span className="block font-mono text-[10px] text-muted">Portable Snapshots</span>
                </span>
              </button>
            </div>
          </section>

          <section className="burrow-card burrow-card-compact burrow-connectivity-card flex min-w-0 flex-col gap-2 p-2.5 sm:p-3">
            <div className="flex min-w-0 flex-wrap items-center justify-between gap-1.5">
              <div className="flex min-w-0 items-center gap-1.5">
                <span
                  className="h-1.5 w-1.5 shrink-0 rounded-full"
                  style={{
                    background:
                      wanStatus === 'online'
                        ? 'var(--status-ok)'
                        : wanStatus === 'degraded'
                          ? 'var(--status-warn)'
                          : 'var(--status-danger)',
                  }}
                />
                <span className="whitespace-nowrap font-mono text-[11px] font-semibold tabular-nums text-ink">
                  WAN {wanLatency}
                </span>
                <span className="whitespace-nowrap font-mono text-[10px] tabular-nums text-muted">
                  {summary ? `${summary.lan_device_count} LAN devices` : '— LAN devices'}
                </span>
              </div>
              <button
                type="button"
                onClick={() => void openWifiQr()}
                className="inline-flex shrink-0 items-center gap-1 rounded-full border border-line bg-tile px-2 py-0.5 text-[10px] font-semibold text-ink hover:bg-surface2"
              >
                <Icon name="qr" size={11} className="text-catClock" />
                Wi-Fi QR
              </button>
            </div>

            <div className="flex min-w-0 flex-wrap items-center justify-between gap-1.5 border-t border-line pt-2">
              <div className="flex min-w-0 items-center gap-1.5">
                <span
                  className={`inline-flex min-w-0 items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold ${
                    guardActive ? 'border-amber/40 bg-amber/15 text-amber' : 'border-line bg-tile text-ink'
                  }`}
                >
                  <Icon name="shield" size={11} />
                  <span className="truncate">{guardPillText}</span>
                </span>
                {batteryGuard?.manual_start_required && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void resumeBatteryGuard()}
                    className="shrink-0 rounded-full border border-amber/40 bg-amber/15 px-2 py-0.5 text-[10px] font-semibold text-amber hover:bg-amber/25"
                  >
                    Resume
                  </button>
                )}
              </div>
              <div className="flex min-w-0 shrink-0 items-center gap-2 text-[9.5px] text-muted">
                <span className="inline-flex items-center gap-1 whitespace-nowrap">
                  <span
                    className="h-1.5 w-1.5 rounded-full"
                    style={{ background: hostDotColor(intermittentHost) }}
                  />
                  Media Laptop
                </span>
                <span className="inline-flex items-center gap-1 whitespace-nowrap">
                  <span
                    className="h-1.5 w-1.5 rounded-full"
                    style={{ background: hostDotColor(workerHost) }}
                  />
                  Main PC
                </span>
              </div>
            </div>
          </section>
        </div>

        {/* CENTER HERO: Burrow Circular Medallion Board */}
        <section className="burrow-card burrow-card-compact burrow-center-card min-w-0 p-2 sm:p-2.5">
          <div className="burrow-center-header mb-2 flex min-w-0 flex-wrap items-center justify-between gap-2">
            <h2 className="text-[10px] font-semibold uppercase tracking-[0.18em] text-muted">{'APPS & SERVICES'}</h2>
            <div className="flex min-w-0 items-center gap-1.5">
              <div className="inline-flex rounded-lg border border-line bg-tile p-0.5 text-[10px]">
                {(['all', 'apps', 'services', 'hosts'] as const).map((key) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => setFilter(key)}
                    className={`rounded-md px-1.5 py-0.5 font-semibold capitalize transition-colors ${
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

          <div className="burrow-medallion-scroll min-w-0">
            {filteredServices.length === 0 ? (
              <EmptyState icon="server" title="No Services match this filter" />
            ) : (
              <div className="burrow-medallion-grid">
                {filteredServices.map((service) => {
                  const palette = categoryPalette(service.cluster);
                  const ring = serviceRingColor(service);
                  const hasQr = Boolean(service.open_url) && service.id !== 'dashboard';
                  const statusDotGlow =
                    service.state === 'online' || service.online ? `0 0 6px ${ring}` : undefined;
                  return (
                    <div key={service.id} className="relative flex min-w-0 flex-col items-center">
                      <button
                        type="button"
                        onClick={() => handleMedallionClick(service)}
                        className="group flex w-full min-w-0 flex-col items-center gap-1 text-center"
                        title={`${service.name} · ${serviceSubtitle(service)}`}
                      >
                        <span
                          className="burrow-medallion"
                          style={{
                            background: palette.bg,
                            borderColor: ring,
                            color: palette.fg,
                          }}
                        >
                          <span>{monogramFor(service)}</span>
                          <span
                            className="burrow-medallion-dot"
                            style={{ background: ring, boxShadow: statusDotGlow }}
                          />
                          {hasQr && (
                            <span
                              role="button"
                              tabIndex={0}
                              aria-label={`QR code for ${service.name}`}
                              onClick={(event) => {
                                event.stopPropagation();
                                event.preventDefault();
                                void openTileQr(service);
                              }}
                              onKeyDown={(event) => {
                                if (event.key === 'Enter' || event.key === ' ') {
                                  event.stopPropagation();
                                  event.preventDefault();
                                  void openTileQr(service);
                                }
                              }}
                              className="burrow-medallion-qr"
                              title={`Show QR code for ${service.name}`}
                            >
                              <Icon name="qr" size={8} />
                            </span>
                          )}
                        </span>
                        <span className="burrow-medallion-name w-full truncate text-[10.5px] font-semibold leading-tight text-ink sm:text-xs">
                          {service.name}
                        </span>
                        <span className="burrow-medallion-sub w-full truncate text-[9px] leading-none text-muted">
                          {serviceSubtitle(service)}
                        </span>
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          <div className="burrow-center-footer mt-2 flex min-w-0 items-center justify-between gap-2 border-t border-line pt-1.5 text-[10px] text-muted">
            <span className="inline-flex min-w-0 items-center gap-1.5 truncate">
              <Icon name="calendar" size={11} className="shrink-0 text-catServices" />
              <span className="truncate">
                {onlineServices} of {services.length} online · Primary Host A51
              </span>
            </span>
            <span className="hidden shrink-0 text-faint sm:inline">Tap any app</span>
          </div>
        </section>

        {/* RIGHT COLUMN: Framed Mini CCTV + PRIMARY HOST & GUIDE */}
        <div className="burrow-col">
          <button
            type="button"
            onClick={() => navigate('/cctv')}
            className="burrow-card burrow-cctv-card flex h-[98px] w-full min-w-0 flex-col p-1.5 text-left sm:h-[140px]"
            title="Open CCTV"
          >
            <span className="relative min-h-0 flex-1 overflow-hidden rounded-[10px] border border-line bg-black">
              {primaryCamera && snapshotUrl ? (
                <img
                  src={snapshotUrl}
                  alt={`${primaryCamera.name} Camera Feed preview`}
                  className="h-full w-full object-cover"
                />
              ) : (
                <span className="flex h-full w-full items-center justify-center text-[10px] text-[var(--ink-on-canvas-muted)]">
                  {primaryCamera ? 'Loading Camera Feed…' : 'No Camera Feed configured'}
                </span>
              )}
              <span className="absolute left-1.5 top-1.5 inline-flex items-center gap-1 rounded-full bg-black/70 px-1.5 py-0.5 text-[9px] font-semibold text-[var(--ink-on-canvas)]">
                <span
                  className="h-1.5 w-1.5 rounded-full"
                  style={{
                    background:
                      primaryCamera?.adapter === 'mock'
                        ? 'var(--cat-apps)'
                        : snapshotState === 'online'
                          ? 'var(--status-ok)'
                          : snapshotState === 'reconnecting'
                            ? 'var(--status-warn)'
                            : 'var(--status-danger)',
                  }}
                />
                {primaryCamera?.adapter === 'mock'
                  ? 'MOCK'
                  : snapshotState === 'online'
                    ? 'LIVE'
                    : snapshotState === 'reconnecting'
                      ? `RECONNECTING ${snapshotLastSeen}s`
                      : 'OFFLINE'}
              </span>
              <span className="absolute bottom-1.5 left-1.5 rounded-full bg-black/75 px-2 py-0.5 text-[9.5px] font-semibold text-[var(--ink-on-canvas)]">
                Open
              </span>
            </span>
            <span className="mt-1 truncate font-editorial text-[11px] font-semibold text-ink">
              {primaryCamera?.name || 'Front Door'} · Sub-Stream
            </span>
          </button>

          <section className="burrow-card burrow-card-compact burrow-host-card flex min-w-0 flex-col justify-between p-2.5">
            <div className="flex min-w-0 items-center justify-between gap-2">
              <h2 className="text-[10px] font-semibold uppercase tracking-[0.18em] text-muted">PRIMARY HOST</h2>
              <span className="font-mono text-[9.5px] font-semibold uppercase text-faint">SM-A515F</span>
            </div>
            <div className="my-1.5 space-y-1">
              <div className="font-editorial truncate text-[13px] font-semibold text-ink">
                {telemetry
                  ? `Battery ${telemetry.battery.percentage.toFixed(0)}% · ${telemetry.battery.temperature_c.toFixed(1)}°C`
                  : 'Battery — · —°C'}
              </div>
              <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[10px] text-muted">
                <span className="whitespace-nowrap font-mono tabular-nums">
                  {freeRamGb !== null ? `${freeRamGb.toFixed(1)} GB free` : '— GB free'}
                </span>
                <span className="whitespace-nowrap">
                  Thermal Guard{' '}
                  <span
                    className="font-semibold uppercase"
                    style={{
                      color:
                        thermalState === 'critical'
                          ? 'var(--status-danger)'
                          : thermalState === 'warning'
                            ? 'var(--status-warn)'
                            : 'var(--status-ok)',
                    }}
                  >
                    {thermalState}
                  </span>
                </span>
              </div>
            </div>
            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
              <button
                type="button"
                onClick={() => navigate('/guide')}
                className="inline-flex min-w-0 items-center gap-1 rounded-full border border-line bg-tile px-2 py-1 text-[10px] font-semibold text-ink hover:bg-surface2"
              >
                <Icon name="book" size={11} className="text-[var(--gold)]" />
                Cold-Start Guide →
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => void extendKeepAwake()}
                className="inline-flex min-w-0 items-center gap-1 rounded-full border border-line bg-tile px-2 py-1 text-[10px] font-semibold text-ink hover:bg-surface2"
                title="Extend Keep Awake Window by +10 minutes"
              >
                <Icon name="zap" size={11} className="text-catClock" />
                +10m Awake{keepAwakeActive ? ` · ${formatDuration(Math.max(0, display!.keep_awake_remaining_seconds - (Date.now() - displayFetchedAt) / 1000))}` : ''}
              </button>
            </div>
          </section>
        </div>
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
