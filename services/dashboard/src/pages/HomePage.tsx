import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useApp } from '../AppContext';
import { Icon } from '../components/Icon';
import { Badge, Button, Card, EmptyState, ErrorNote, Modal, ProgressBar, Stat } from '../components/Ui';
import { ApiError, apiGet, apiSend, fetchCameraSnapshot } from '../lib/api';
import { copyText } from '../lib/clipboard';
import { formatDuration, formatShortTime, formatTimeOfDay, formatUptime } from '../lib/format';
import type {
  CameraListResponse,
  ClockNow,
  DisplayStatus,
  NetworkSummary,
  ProbeStatus,
  Telemetry,
  WifiQr,
} from '../lib/types';

function thermalTone(state: string | undefined): 'ok' | 'warn' | 'danger' {
  if (state === 'critical') return 'danger';
  if (state === 'warning') return 'warn';
  return 'ok';
}

function hostTone(host: { state: string; expected_offline?: boolean } | undefined): 'ok' | 'warn' | 'danger' | 'muted' {
  if (!host) return 'muted';
  if (host.state === 'online') return 'ok';
  if (host.expected_offline || host.state === 'offline_expected') return 'muted';
  if (host.state === 'offline') return 'danger';
  return 'muted';
}

function hostLabel(host: { state: string; expected_offline?: boolean } | undefined): string {
  if (!host) return 'Unknown';
  if (host.expected_offline || host.state === 'offline_expected') return 'Offline (Normal)';
  if (host.state === 'online') return 'Online';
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
  const [now, setNow] = useState(() => new Date());
  const [errors, setErrors] = useState<string[]>([]);
  const [wifiModalOpen, setWifiModalOpen] = useState(false);
  const [wifiQr, setWifiQr] = useState<WifiQr | null>(null);
  const [wifiLoading, setWifiLoading] = useState(false);
  const [wifiError, setWifiError] = useState('');
  const [busy, setBusy] = useState(false);

  const [snapshotUrl, setSnapshotUrl] = useState<string>('');
  const [snapshotState, setSnapshotState] = useState<string>('offline');
  const [snapshotLastSeen, setSnapshotLastSeen] = useState<string>('-1');
  const snapshotUrlRef = useRef<string>('');

  const load = useCallback(async () => {
    const calls = [
      ['network', apiGet<NetworkSummary>('/api/network/summary')],
      ['telemetry', apiGet<Telemetry>('/api/system/telemetry')],
      ['display', apiGet<DisplayStatus>('/api/display/timeout')],
      ['probes', apiGet<ProbeStatus>('/api/probes/status')],
      ['cameras', apiGet<CameraListResponse>('/api/cameras')],
      ['clock', apiGet<ClockNow>('/api/clock/now')],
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
    const timer = window.setInterval(() => void refresh(), 5000);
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
    if (!clockNow?.next_alarm || clockNow.next_alarm_at_utc === null) return 'No Clock Alarm scheduled';
    const alarm = clockNow.next_alarm;
    const remaining = Math.max(0, clockNow.next_alarm_at_utc - serverNowEpoch);
    return `${formatTimeOfDay(alarm.hour, alarm.minute)} · ${alarm.label} · in ${formatDuration(remaining)}`;
  }, [clockNow, serverNowEpoch]);

  const activeTimerText = useMemo(() => {
    const timer = clockNow?.active_timers.find((item) => item.status === 'running' || item.status === 'ringing');
    if (!timer) return null;
    if (timer.status === 'ringing') return `Timer ringing · ${timer.label}`;
    const remaining = Math.max(0, timer.expires_at_utc - serverNowEpoch);
    return `${timer.label} · ${formatDuration(remaining)}`;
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

  const cancelKeepAwake = async () => {
    setBusy(true);
    try {
      const updated = await apiSend<DisplayStatus>('POST', '/api/display/keep-awake/cancel');
      setDisplay(updated);
      setDisplayFetchedAt(Date.now());
      notify('Keep Awake Window cancelled; baseline Screen Timeout restored.', 'ok');
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusy(false);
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

  const copySsid = async () => {
    if (!wifiQr?.ssid) return;
    const ok = await copyText(wifiQr.ssid);
    notify(ok ? 'Wi-Fi SSID copied.' : 'Copy unavailable; select the SSID manually.', ok ? 'ok' : 'warn');
  };

  const guard = telemetry?.thermal_guard;
  const tone = thermalTone(guard?.state);
  const dateLine = now.toLocaleDateString([], {
    weekday: 'long',
    year: 'numeric',
    month: 'long',
    day: 'numeric',
  });
  const timeLine = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });

  return (
    <div className="min-w-0 space-y-4">
      {errors.length > 0 && <ErrorNote message={errors[0]} onRetry={() => void load()} />}

      <div className="grid min-w-0 grid-cols-1 gap-4 xl:grid-cols-3">
        <Card className="xl:col-span-2" title="Primary Host Clock" icon="clock">
          <div className="flex min-w-0 flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
            <div className="min-w-0">
              <div className="whitespace-nowrap font-mono text-5xl font-semibold tabular-nums tracking-tight text-ink sm:text-6xl">
                {timeLine}
              </div>
              <div className="mt-1 text-sm text-muted">{dateLine}</div>
              <div className="mt-2 flex min-w-0 flex-wrap items-center gap-2 text-xs text-muted">
                <span className="inline-flex min-w-0 items-center gap-1.5">
                  <Icon name="bell" size={14} className="text-accent" />
                  <span className="truncate">{nextAlarmText}</span>
                </span>
                {activeTimerText && (
                  <span className="inline-flex min-w-0 items-center gap-1.5">
                    <Icon name="timer" size={14} className="text-amber" />
                    <span className="truncate font-mono tabular-nums text-amber">{activeTimerText}</span>
                  </span>
                )}
              </div>
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-2">
              {telemetry && (
                <>
                  <Badge tone={tone}>
                    <Icon name="shield" size={12} />
                    Thermal Guard {guard?.state || 'ok'}
                  </Badge>
                  <Badge tone="muted">
                    <Icon name="battery" size={12} />
                    {telemetry.battery.percentage.toFixed(0)}% · {telemetry.battery.temperature_c.toFixed(1)}°C
                  </Badge>
                </>
              )}
            </div>
          </div>
        </Card>

        <div
          role="button"
          tabIndex={0}
          onClick={() => navigate('/cctv')}
          onKeyDown={(event) => {
            if (event.key === 'Enter' || event.key === ' ') navigate('/cctv');
          }}
          className="min-w-0 cursor-pointer"
        >
          <Card
            title="Camera Feed"
            icon="camera"
            right={
              <Badge tone={snapshotState === 'online' ? 'ok' : snapshotState === 'reconnecting' ? 'warn' : 'muted'}>
                {snapshotState === 'reconnecting'
                  ? `Reconnecting… ${snapshotLastSeen}s`
                  : snapshotState === 'online'
                    ? 'Live'
                    : snapshotState}
              </Badge>
            }
          >
            {primaryCamera ? (
              <div className="min-w-0">
                <div className="relative aspect-video w-full overflow-hidden rounded-xl border border-line bg-black">
                  {snapshotUrl ? (
                    <img src={snapshotUrl} alt={`${primaryCamera.name} Camera Feed`} className="h-full w-full object-cover" />
                  ) : (
                    <div className="flex h-full w-full items-center justify-center text-xs text-faint">
                      Loading Camera Feed snapshot…
                    </div>
                  )}
                  <div className="absolute left-2 top-2 flex items-center gap-1.5 rounded-full bg-black/65 px-2 py-0.5 text-[10px] font-semibold text-ink">
                    <span
                      className={`h-1.5 w-1.5 rounded-full ${
                        snapshotState === 'online' ? 'bg-emerald' : snapshotState === 'reconnecting' ? 'bg-amber' : 'bg-faint'
                      }`}
                    />
                    {primaryCamera.name} · Sub-Stream
                  </div>
                </div>
                <p className="mt-2 truncate text-xs text-muted">Tap to open CCTV & Recording Timeline</p>
              </div>
            ) : (
              <EmptyState icon="camera" title="No Camera Feed configured" detail="Configure CAMERA_* for cctv-bridge." />
            )}
          </Card>
        </div>
      </div>

      <div className="grid min-w-0 grid-cols-1 gap-4 xl:grid-cols-3">
        <Card
          className="xl:col-span-2"
          title="Big Service Health"
          subtitle="Service Clusters and Host power states"
          icon="server"
          right={
            probeStatus?.last_probe_at_utc ? (
              <span className="font-mono text-[11px] tabular-nums text-faint">
                Probed {formatShortTime(probeStatus.last_probe_at_utc)}
              </span>
            ) : undefined
          }
        >
          {probeStatus ? (
            <div className="space-y-4">
              <div className="grid min-w-0 grid-cols-3 gap-2">
                {(['services', 'apps', 'info'] as const).map((clusterKey) => {
                  const cluster = probeStatus.clusters[clusterKey];
                  const label = clusterKey === 'services' ? 'Services' : clusterKey === 'apps' ? 'Apps' : 'Info';
                  return (
                    <div key={clusterKey} className="min-w-0 rounded-xl border border-line bg-panel/70 p-3">
                      <div className="truncate text-[10px] font-semibold uppercase tracking-wider text-faint">{label}</div>
                      <div className="mt-1 flex min-w-0 items-baseline gap-1 whitespace-nowrap font-mono tabular-nums">
                        <span className="text-2xl font-semibold text-emerald">{cluster?.online ?? 0}</span>
                        <span className="text-sm text-muted">/ {cluster?.total ?? 0} online</span>
                      </div>
                    </div>
                  );
                })}
              </div>
              <div className="flex min-w-0 flex-wrap gap-2">
                {(['primary', 'intermittent', 'worker'] as const).map((hostKey) => {
                  const host = probeStatus.hosts[hostKey];
                  return (
                    <span
                      key={hostKey}
                      className="inline-flex min-w-0 items-center gap-2 rounded-full border border-line bg-panel px-3 py-1.5 text-xs"
                    >
                      <span className="truncate text-muted">{host?.label || hostKey}</span>
                      <Badge tone={hostTone(host)}>{hostLabel(host)}</Badge>
                    </span>
                  );
                })}
              </div>
            </div>
          ) : (
            <EmptyState icon="server" title="Loading Service Probe status…" />
          )}
        </Card>

        <Card title="Wi-Fi / ISP" icon="wifi">
          <div className="space-y-3">
            <div className="flex min-w-0 items-center justify-between gap-2">
              <div className="min-w-0">
                <div className="truncate text-sm font-medium text-ink">{summary?.wifi_ssid || 'Wi-Fi not configured'}</div>
                <div className="truncate font-mono text-xs tabular-nums text-muted">{summary?.lan_ip || 'LAN IP unavailable'}</div>
              </div>
              <Badge
                tone={
                  summary?.wan_status === 'online'
                    ? 'ok'
                    : summary?.wan_status === 'degraded'
                      ? 'warn'
                      : 'danger'
                }
              >
                WAN {summary?.wan_status || 'unknown'}
              </Badge>
            </div>
            <div className="grid min-w-0 grid-cols-3 gap-2">
              <Stat label="Uptime 24h" value={`${(summary?.uptime_24h_percent ?? 0).toFixed(1)}%`} tone="teal" />
              <Stat
                label="Latency"
                value={summary?.avg_latency_ms !== null && summary?.avg_latency_ms !== undefined ? summary.avg_latency_ms.toFixed(1) : '—'}
                unit="ms"
              />
              <Stat label="Loss" value={`${(summary?.packet_loss_percent ?? 0).toFixed(1)}%`} />
            </div>
            <Button tone="primary" size="sm" icon="qr" onClick={() => void openWifiQr()} className="w-full">
              Home Wi-Fi QR
            </Button>
          </div>
        </Card>
      </div>

      <Card
        title="Screen Timeout & Keep Awake Window"
        subtitle="Primary Host display control"
        icon="moon"
        right={
          display?.keep_awake_active ? (
            <Badge tone="teal">Keep Awake Active</Badge>
          ) : (
            <Badge tone="muted">Baseline</Badge>
          )
        }
      >
        <div className="grid min-w-0 grid-cols-1 gap-4 lg:grid-cols-3">
          <div className="min-w-0 lg:col-span-2">
            <div className="flex min-w-0 flex-wrap items-end gap-4">
              <div className="min-w-0">
                <div className="text-[10px] font-semibold uppercase tracking-wider text-faint">Screen Timeout</div>
                <div className="mt-1 whitespace-nowrap font-mono text-2xl font-semibold tabular-nums text-ink">
                  {display ? `${Math.round(display.timeout_ms / 1000)}s` : '—'}
                </div>
                <div className="text-xs text-faint">
                  Baseline {display ? `${Math.round(display.baseline_timeout_ms / 60000)} min` : '—'} ·{' '}
                  {display?.adb_permission_ready ? 'ADB ready' : 'ADB fallback'}
                </div>
              </div>
              {display?.keep_awake_active && (
                <div className="min-w-0">
                  <div className="text-[10px] font-semibold uppercase tracking-wider text-faint">Keep Awake Remaining</div>
                  <div className="mt-1 whitespace-nowrap font-mono text-2xl font-semibold tabular-nums text-accent">
                    {formatDuration(keepAwakeRemaining)}
                  </div>
                  <div className="text-xs text-faint">Auto-restores baseline on expiry</div>
                </div>
              )}
            </div>
            <div className="mt-4 flex flex-wrap gap-2">
              <Button tone="primary" icon="zap" disabled={busy} onClick={() => void extendKeepAwake()}>
                +10 min Keep Awake Window
              </Button>
              {display?.keep_awake_active && (
                <Button tone="ghost" onClick={() => void cancelKeepAwake()} disabled={busy}>
                  Cancel Keep Awake
                </Button>
              )}
              {!display?.adb_permission_ready && (
                <span className="self-center text-[11px] text-faint">
                  Android settings command fallback active
                </span>
              )}
            </div>
          </div>
          <div className="min-w-0 space-y-2 rounded-xl border border-line bg-panel/70 p-3">
            <div className="flex min-w-0 items-center justify-between gap-2">
              <span className="text-xs text-muted">Battery</span>
              <span className="whitespace-nowrap font-mono text-sm font-semibold tabular-nums text-ink">
                {telemetry ? `${telemetry.battery.percentage.toFixed(0)}%` : '—'}
              </span>
            </div>
            <ProgressBar percent={telemetry?.battery.percentage ?? 0} tone="ok" />
            <div className="flex min-w-0 items-center justify-between gap-2 text-xs text-muted">
              <span className="truncate">{telemetry?.battery.status || 'Unknown'}</span>
              <span className="whitespace-nowrap font-mono tabular-nums">
                {telemetry ? `${telemetry.battery.temperature_c.toFixed(1)}°C` : '—'}
              </span>
            </div>
            <div className="flex min-w-0 items-center justify-between gap-2 border-t border-line pt-2">
              <span className="truncate text-xs text-muted">Thermal Guard</span>
              <Badge tone={tone}>{guard?.state || 'ok'}</Badge>
            </div>
            {telemetry && (
              <div className="flex min-w-0 items-center justify-between gap-2 text-[11px] text-faint">
                <span className="truncate">{telemetry.host_model}</span>
                <span className="whitespace-nowrap font-mono tabular-nums">Up {formatUptime(telemetry.uptime_seconds)}</span>
              </div>
            )}
            {!display?.adb_permission_ready && (
              <button type="button" onClick={openAuthModal} className="text-[11px] text-amber underline underline-offset-2">
                Write actions need Bearer token
              </button>
            )}
          </div>
        </div>
      </Card>

      <Modal open={wifiModalOpen} onClose={() => setWifiModalOpen(false)} title="Home Wi-Fi QR">
        {wifiLoading && <p className="text-sm text-muted">Loading Home Wi-Fi QR…</p>}
        {wifiError && <ErrorNote message={wifiError} />}
        {!wifiLoading && wifiQr && (
          <div className="space-y-3">
            {wifiQr.configured ? (
              <>
                <div className="qr-card mx-auto max-w-[260px] rounded-2xl bg-white p-4 shadow-card">
                  <div dangerouslySetInnerHTML={{ __html: wifiQr.svg || '' }} />
                </div>
                <div className="flex min-w-0 items-center justify-between gap-2 rounded-xl border border-line bg-panel px-3 py-2">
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
    </div>
  );
}
