import { useCallback, useEffect, useMemo, useState, type CSSProperties, type ReactNode } from 'react';
import { useApp } from '../AppContext';
import { Icon, type IconName } from '../components/Icon';
import { Badge, Button, Card } from '../components/Ui';
import { apiGet } from '../lib/api';
import { copyText } from '../lib/clipboard';
import type {
  AggregatedHealth,
  AuthStatus,
  BatteryGuardStatus,
  CameraListResponse,
  CameraStatus,
  Telemetry,
} from '../lib/types';

const CHEAT_SHEET_COMMANDS = [
  { command: 'homelab start', detail: 'Clear Battery Guard lock & start all Services + go2rtc' },
  { command: 'homelab stop', detail: 'Cleanly stop all Services, go2rtc, and watchdog' },
  { command: 'homelab restart', detail: 'Full clean restart of every Service' },
  { command: 'homelab status', detail: 'Live health of all 7 Services, go2rtc, battery & RAM' },
  { command: 'homelab test-cctv', detail: 'Probe DVRIP / RTSP / ONVIF / HTTP & live stream' },
  { command: 'homelab token', detail: 'Show local API_BEARER_TOKEN for write unlock' },
  { command: 'homelab tutorial', detail: 'Relaunch this interactive Cold-Start Guide in Termux' },
];

function CopyCommand({
  command,
  multiline = false,
  label,
  onCopy,
}: {
  command: string;
  multiline?: boolean;
  label?: string;
  onCopy: (text: string, label: string) => void;
}) {
  return (
    <div className="flex min-w-0 items-center justify-between gap-2 rounded-lg border border-line bg-tile px-2.5 py-1.5">
      <code className={`min-w-0 font-mono text-[11px] text-ink ${multiline ? 'whitespace-pre-wrap break-all' : 'truncate'}`}>
        {command}
      </code>
      <button
        type="button"
        onClick={() => onCopy(command, label || command)}
        className="inline-flex shrink-0 items-center gap-1 rounded-md border border-line bg-panel px-2 py-1 text-[10px] font-semibold text-muted hover:text-ink"
        title={`Copy ${label || command}`}
      >
        <Icon name="copy" size={11} />
        Copy
      </button>
    </div>
  );
}

interface GuideStep {
  id: string;
  title: string;
  subtitle: string;
  stripe: string;
  icon: IconName;
  body: ReactNode;
}

export function GuidePage() {
  const { navigate, openAuthModal, notify } = useApp();
  const [health, setHealth] = useState<AggregatedHealth | null>(null);
  const [telemetry, setTelemetry] = useState<Telemetry | null>(null);
  const [cameras, setCameras] = useState<CameraListResponse | null>(null);
  const [cameraStatus, setCameraStatus] = useState<CameraStatus | null>(null);
  const [batteryGuard, setBatteryGuard] = useState<BatteryGuardStatus | null>(null);
  const [authStatus, setAuthStatus] = useState<AuthStatus>({ auth_configured: false, authenticated: false });
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});

  const loadReadiness = useCallback(async () => {
    const calls = [
      ['health', apiGet<AggregatedHealth>('/api/health')],
      ['telemetry', apiGet<Telemetry>('/api/system/telemetry')],
      ['cameras', apiGet<CameraListResponse>('/api/cameras')],
      ['batteryGuard', apiGet<BatteryGuardStatus>('/api/system/battery-guard')],
      ['auth', apiGet<AuthStatus>('/api/auth/status')],
    ] as const;
    const results = await Promise.allSettled(calls.map(([, promise]) => promise));
    let firstCameraId = '';
    results.forEach((result, index) => {
      if (result.status !== 'fulfilled') return;
      const key = calls[index][0];
      if (key === 'health') setHealth(result.value as AggregatedHealth);
      else if (key === 'telemetry') setTelemetry(result.value as Telemetry);
      else if (key === 'cameras') {
        const cameraData = result.value as CameraListResponse;
        setCameras(cameraData);
        firstCameraId = cameraData.cameras[0]?.id || '';
      } else if (key === 'batteryGuard') setBatteryGuard(result.value as BatteryGuardStatus);
      else if (key === 'auth') setAuthStatus(result.value as AuthStatus);
    });
    if (firstCameraId) {
      try {
        const status = await apiGet<CameraStatus>(`/api/cameras/${encodeURIComponent(firstCameraId)}/status`);
        setCameraStatus(status);
      } catch {
        setCameraStatus(null);
      }
    } else {
      setCameraStatus(null);
    }
  }, []);

  useEffect(() => {
    void loadReadiness();
    const timer = window.setInterval(() => void loadReadiness(), 10000);
    return () => window.clearInterval(timer);
  }, [loadReadiness]);

  const handleCopy = async (text: string, label: string) => {
    const ok = await copyText(text);
    notify(ok ? `Copied: ${label}` : `Copy unavailable for ${label}.`, ok ? 'ok' : 'warn');
  };

  const firstCamera = cameras?.cameras[0];
  const go2rtcRunning = Boolean(cameraStatus?.go2rtc_running);
  const coreHealthy = Boolean(health && health.online_count === health.total_count);
  const guardTier = batteryGuard?.current_tier || 'normal';
  const guardLabel =
    guardTier === 'tier3_shutdown'
      ? 'Tier 3 — Shutdown Lock'
      : guardTier === 'tier2_stop_all'
        ? 'Tier 2 — Stop All'
        : guardTier === 'tier1_shed'
          ? 'Tier 1 — Shed Load'
          : 'Normal';
  const configuredChannels = batteryGuard
    ? Object.values(batteryGuard.channels).filter((channel) => channel.enabled && channel.configured).length
    : 0;

  const readinessItems = useMemo(
    () => [
      {
        title: 'Core Services',
        value: health ? `${health.online_count}/${health.total_count} online` : 'Checking…',
        detail: health ? `Overall ${health.overall}` : 'Fetching /api/health',
        ok: coreHealthy,
        tone: coreHealthy ? 'ok' : 'warn',
      },
      {
        title: 'go2rtc Live Video Engine',
        value: go2rtcRunning ? 'Running' : 'Not running',
        detail: `CAMERA_ADAPTER ${firstCamera?.adapter || 'not configured'}`,
        ok: go2rtcRunning && firstCamera?.adapter !== 'mock',
        tone: go2rtcRunning && firstCamera?.adapter !== 'mock' ? 'ok' : 'warn',
      },
      {
        title: 'Battery Guard',
        value: guardLabel,
        detail: `${configuredChannels} alert channel${configuredChannels === 1 ? '' : 's'} configured${telemetry ? ` · ${telemetry.battery.percentage.toFixed(0)}% battery` : ''}`,
        ok: guardTier === 'normal' && !batteryGuard?.manual_start_required,
        tone: guardTier === 'normal' && !batteryGuard?.manual_start_required ? 'ok' : 'warn',
      },
      {
        title: 'Write Auth',
        value: authStatus.authenticated ? 'Unlocked' : 'Read-only',
        detail: authStatus.auth_configured ? 'Bearer token protected' : 'API_BEARER_TOKEN not configured',
        ok: authStatus.authenticated,
        tone: authStatus.authenticated ? 'ok' : 'warn',
      },
    ],
    [
      authStatus.authenticated,
      authStatus.auth_configured,
      batteryGuard?.manual_start_required,
      configuredChannels,
      coreHealthy,
      firstCamera?.adapter,
      go2rtcRunning,
      guardLabel,
      guardTier,
      health,
      telemetry,
    ]
  );

  const steps: GuideStep[] = [
    {
      id: 'cold-start',
      title: '1. Cold Startup (No PC Needed)',
      subtitle: 'Launch the entire Pocket Homelab in 1 tap or 1 Termux command',
      stripe: 'var(--cat-services)',
      icon: 'power',
      body: (
        <div className="space-y-2 text-xs leading-relaxed text-muted">
          <p>
            Tap the <span className="font-semibold text-ink">Start Homelab</span> Termux:Widget shortcut on your
            Galaxy A51 Home Screen, or open Termux and run:
          </p>
          <CopyCommand command="homelab start" onCopy={handleCopy} />
          <p>
            <span className="font-semibold text-ink">Termux:Boot</span> also starts everything automatically after a
            reboot: wake-lock, optional sshd, all 7 isolated Services on :8000–:8006, and go2rtc on :1984.
          </p>
          <p className="text-faint">
            Prefer manual foreground run? <code className="font-mono text-ink">bash scripts/homelab.sh start</code> or{' '}
            <code className="font-mono text-ink">python scripts/dev-run.py --with-go2rtc</code> on a PC.
          </p>
        </div>
      ),
    },
    {
      id: 'fullscreen',
      title: '2. Install Fullscreen App (Remove Chrome Bars)',
      subtitle: 'Frameless Burrow Layout for your docked phone',
      stripe: 'var(--cat-clock)',
      icon: 'home',
      body: (
        <div className="space-y-2 text-xs leading-relaxed text-muted">
          <ol className="list-decimal space-y-1 pl-4">
            <li>Open <span className="font-mono text-ink">http://localhost:8000</span> in Chrome on the A51.</li>
            <li>
              Tap Chrome&apos;s <span className="font-semibold text-ink">⋮</span> menu →{' '}
              <span className="font-semibold text-ink">Add to Home screen</span> →{' '}
              <span className="font-semibold text-ink">Install app</span>.
            </li>
            <li>Launch the Pocket Homelab icon from your Home Screen — no Chrome address bar.</li>
            <li>Rotate the phone horizontally on its dock to open the landscape Burrow Dashboard.</li>
          </ol>
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge tone="teal">THE BURROW · OLED NIGHT</Badge>
            <Badge tone="muted">PURE OLED VOID</Badge>
            <Badge tone="muted">THE BURROW · PARCHMENT</Badge>
            <span className="text-[11px] text-faint">Switch themes in Settings → Theme &amp; OLED.</span>
          </div>
        </div>
      ),
    },
    {
      id: 'unlock',
      title: '3. Unlock Write Controls',
      subtitle: 'Enable Clock Alarms, Timers, Service Registry, and Backups modifications',
      stripe: 'var(--cat-apps)',
      icon: 'key',
      body: (
        <div className="space-y-2 text-xs leading-relaxed text-muted">
          <p>Read-only browsing works immediately on trusted LAN/Tailscale. To save settings or create Clock Alarms:</p>
          <CopyCommand command="homelab token" label="homelab token command" onCopy={handleCopy} />
          <ol className="list-decimal space-y-1 pl-4">
            <li>Copy the printed Bearer token from Termux.</li>
            <li>
              Tap the <span className="font-semibold text-ink">Lock</span> icon in the Dashboard ribbon or rail.
            </li>
            <li>
              Paste the token and tap <span className="font-semibold text-ink">Save &amp; Verify</span>.
            </li>
          </ol>
          <div className="flex flex-wrap items-center gap-2 pt-1">
            <Button size="sm" tone="primary" icon="unlock" onClick={openAuthModal}>
              Unlock Token
            </Button>
            <span className="text-[11px] text-faint">
              Status: {authStatus.authenticated ? 'Unlocked' : 'Read-only'} · never stored on the Server.
            </span>
          </div>
        </div>
      ),
    },
    {
      id: 'cctv',
      title: '4. Connect & Troubleshoot CCTV',
      subtitle: 'Real Xiongmai Sofia DVRIP + go2rtc low-latency live video',
      stripe: 'var(--cat-cctv)',
      icon: 'camera',
      body: (
        <div className="space-y-2 text-xs leading-relaxed text-muted">
          <p>
            Run the built-in CCTV troubleshooter to check DVRIP, RTSP, ONVIF, HTTP, and go2rtc Sub-Stream first:
          </p>
          <CopyCommand command="homelab test-cctv" label="CCTV troubleshooter" onCopy={handleCopy} />
          <p>If needed, edit your private .env on the Primary Host:</p>
          <CopyCommand
            command={'CAMERA_ADAPTER=xiongmai_dvrip\nCAMERA_HOST=<camera-lan-ip>\nCAMERA_USERNAME=admin\nCAMERA_PASSWORD=<device-password>'}
            multiline
            label="CCTV .env values"
            onCopy={handleCopy}
          />
          <p>Then restart the stack and open the CCTV tab:</p>
          <CopyCommand command="homelab restart" label="homelab restart" onCopy={handleCopy} />
          <p className="text-faint">
            On the CCTV page, run Live Diagnostics and use Auto (WebRTC) → Stream (fMP4) → MJPEG → Snapshot fallback.
          </p>
        </div>
      ),
    },
    {
      id: 'battery-guard',
      title: '5. Battery Guard Recovery (65% / 50% / 40%)',
      subtitle: 'Phone-only protection — never sends commands to the Media Laptop or Main PC',
      stripe: 'var(--cat-info)',
      icon: 'shield',
      body: (
        <div className="space-y-2 text-xs leading-relaxed text-muted">
          <div className="grid gap-1.5 sm:grid-cols-3">
            <div className="rounded-lg border border-line border-l-[3px] border-l-amber bg-tile px-2.5 py-1.5">
              <div className="font-semibold text-ink">Tier 1 · &lt; 65%</div>
              <div className="text-[11px] text-muted">Alert + shed non-essential Services (CCTV Bridge, go2rtc, net-monitor, backup-sync).</div>
            </div>
            <div className="rounded-lg border border-line border-l-[3px] border-l-rose bg-tile px-2.5 py-1.5">
              <div className="font-semibold text-ink">Tier 2 · &lt;= 50%</div>
              <div className="text-[11px] text-muted">Alert + stop ALL Services; manual restart required.</div>
            </div>
            <div className="rounded-lg border border-line border-l-[3px] border-l-rose bg-tile px-2.5 py-1.5">
              <div className="font-semibold text-ink">Tier 3 · &lt;= 40%</div>
              <div className="text-[11px] text-muted">Urgent SOS + lock all Services off + attempt phone power-off; stays idle if Android blocks it.</div>
            </div>
          </div>
          <p>
            <span className="font-semibold text-ink">After an automatic Battery Guard lockout:</span> 1. Plug the phone into a
            cool 5W–10W charger → 2. Tap <span className="font-semibold text-ink">Start Homelab</span> widget or run:
          </p>
          <CopyCommand command="homelab start" label="resume after Battery Guard" onCopy={handleCopy} />
          <p className="text-faint">
            This clears <code className="font-mono text-ink">manual_start_required</code> and resets the action file to normal.
          </p>
        </div>
      ),
    },
    {
      id: 'alerts',
      title: '6. Optional Alerts (Telegram / Discord / ntfy / Webhook)',
      subtitle: 'All external channels are disabled and unset by default',
      stripe: 'var(--cat-services)',
      icon: 'bell',
      body: (
        <div className="space-y-2 text-xs leading-relaxed text-muted">
          <p>
            Configure alerts whenever you are ready in{' '}
            <span className="font-semibold text-ink">Settings → Battery Guard &amp; Notification Channels</span>. Enter
            Telegram Bot Token / Chat ID, Discord Webhook URL, ntfy Server/Topic/Token, Generic Webhook URL/Auth Header,
            or keep Local Android Notification enabled.
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" tone="primary" icon="settings" onClick={() => navigate('/settings')}>
              Open Battery Guard &amp; Alerts
            </Button>
            <span className="text-[11px] text-faint">
              Secrets are stored in a chmod 600 file and never returned by the API.
            </span>
          </div>
        </div>
      ),
    },
  ];

  return (
    <div className="min-w-0 space-y-3">
      <Card
        title="Live Auto-Check System Readiness"
        subtitle="Fetched from /api/health, /api/system/telemetry, /api/cameras, /api/system/battery-guard, and /api/auth/status"
        icon="activity"
        right={
          <Button size="sm" icon="refresh" onClick={() => void loadReadiness()}>
            Refresh
          </Button>
        }
      >
        <div className="grid min-w-0 grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-4">
          {readinessItems.map((item) => (
            <div
              key={item.title}
              className="skylight-tile min-w-0 px-3 py-2"
              style={
                {
                  '--tile-accent': item.ok ? 'var(--status-ok)' : 'var(--status-warn)',
                } as CSSProperties
              }
            >
              <div className="flex min-w-0 items-center justify-between gap-2">
                <span className="truncate text-[11px] font-semibold text-ink">{item.title}</span>
                <span
                  className="inline-flex shrink-0 items-center gap-1 rounded-full px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-wider"
                  style={{
                    color: item.ok ? 'var(--status-ok)' : 'var(--status-warn)',
                    background: item.ok ? 'var(--cat-services-bg)' : 'var(--cat-apps-bg)',
                  }}
                >
                  <Icon name={item.ok ? 'check' : 'alert'} size={10} />
                  {item.ok ? 'OK' : 'Check'}
                </span>
              </div>
              <div className="mt-1 truncate text-[13px] font-semibold text-ink">{item.value}</div>
              <div className="truncate text-[10px] text-muted">{item.detail}</div>
              {item.title === 'Write Auth' && !authStatus.authenticated && (
                <button
                  type="button"
                  onClick={openAuthModal}
                  className="mt-1.5 inline-flex items-center gap-1 rounded-md border border-line bg-panel px-2 py-0.5 text-[10px] font-semibold text-accent"
                >
                  <Icon name="key" size={10} /> Unlock Token
                </button>
              )}
            </div>
          ))}
        </div>
      </Card>

      <div className="space-y-2">
        {steps.map((step) => {
          const isCollapsed = Boolean(collapsed[step.id]);
          return (
            <section
              key={step.id}
              className="skylight-panel min-w-0 border-l-[3px]"
              style={{ borderLeftColor: step.stripe, borderLeftWidth: 3 }}
            >
              <button
                type="button"
                onClick={() => setCollapsed((current) => ({ ...current, [step.id]: !current[step.id] }))}
                className="flex w-full min-w-0 items-center justify-between gap-2 px-3 py-2 text-left"
              >
                <div className="flex min-w-0 items-center gap-2">
                  <Icon name={step.icon} size={16} className="shrink-0 text-accent" />
                  <div className="min-w-0">
                    <div className="truncate text-[13px] font-semibold text-ink">{step.title}</div>
                    <div className="truncate text-[10.5px] text-muted">{step.subtitle}</div>
                  </div>
                </div>
                <Icon name={isCollapsed ? 'chevronDown' : 'chevronUp'} size={15} className="shrink-0 text-muted" />
              </button>
              {!isCollapsed && <div className="min-w-0 px-3 pb-3">{step.body}</div>}
            </section>
          );
        })}
      </div>

      <Card
        title="Quick Command Cheat Sheet"
        subtitle="Every command has a 1-tap HTTP-safe Copy button"
        icon="copy"
      >
        <div className="grid min-w-0 grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-3">
          {CHEAT_SHEET_COMMANDS.map((item) => (
            <div
              key={item.command}
              className="skylight-tile flex min-w-0 items-center justify-between gap-2 px-3 py-2"
              style={{ '--tile-accent': 'var(--cat-clock)' } as CSSProperties}
            >
              <div className="min-w-0">
                <code className="block truncate font-mono text-[11.5px] font-semibold text-ink">{item.command}</code>
                <div className="truncate text-[10px] text-muted">{item.detail}</div>
              </div>
              <button
                type="button"
                onClick={() => void handleCopy(item.command, item.command)}
                className="inline-flex shrink-0 items-center gap-1 rounded-md border border-line bg-panel px-2 py-1 text-[10px] font-semibold text-muted hover:text-ink"
              >
                <Icon name="copy" size={11} />
                Copy
              </button>
            </div>
          ))}
        </div>
      </Card>
    </div>
  );
}
