/* Typed bindings matching the exact Pydantic JSON keys of the six backend Services + Gateway. */

export interface ServiceHealthItem {
  name: string;
  url: string;
  online: boolean;
  status: string;
  latency_ms: number | null;
  http_status: number | null;
  detail: string | null;
}

export interface AggregatedHealth {
  timestamp_utc: string;
  overall: 'ok' | 'degraded' | 'offline';
  online_count: number;
  total_count: number;
  services: ServiceHealthItem[];
}

export interface AuthStatus {
  auth_configured: boolean;
  authenticated: boolean;
}

export interface DashboardPrefs {
  oled_pixel_shift: boolean;
  auto_dim_enabled: boolean;
  auto_dim_level: number;
  sleep_layout_compact: boolean;
  theme: 'burrow' | 'oled-void' | 'burrow-parchment' | 'skylight-dusk' | 'obsidian' | 'black';
}

export interface ToolDefinition {
  operation_id: string;
  method: string;
  path: string;
  service: string;
  access: 'read' | 'write';
  description: string;
}

export interface ToolAllowlist {
  schema_version: string;
  gateway_base_url_template: string;
  auth: {
    read_methods: string[];
    write_methods: string[];
    header: string;
    scheme: string;
  };
  forbidden_capabilities: string[];
  tools: ToolDefinition[];
}

/* sys-monitor */
export interface BatteryInfo {
  percentage: number;
  temperature_c: number;
  plugged: string;
  status: string;
  health: string;
  source: string;
}

export interface ThermalGuardInfo {
  state: 'ok' | 'warning' | 'critical';
  temperature_c: number;
  warn_c: number;
  critical_c: number;
  shed_non_essential_load: boolean;
}

export interface MemoryInfo {
  total_mb: number;
  used_mb: number;
  available_mb: number;
  percent: number;
}

export interface StorageInfo {
  total_gb: number;
  used_gb: number;
  free_gb: number;
  percent: number;
}

export interface BatteryGuardSummary {
  enabled: boolean;
  tier?: string;
  current_tier: 'normal' | 'tier1_shed' | 'tier2_stop_all' | 'tier3_shutdown' | string;
  manual_start_required: boolean;
  action: string;
  last_battery_percent: number | null;
  last_plugged: string | null;
  last_transition_utc: string | null;
  last_notified_tier: string | null;
  poweroff_attempted: boolean;
  poweroff_result: string | null;
  recent_events: Record<string, unknown>[];
  checked_at_utc?: string | null;
}

export interface BatteryGuardChannelState {
  enabled: boolean;
  configured: boolean;
  masked_target: string;
}

export interface BatteryGuardStatus extends BatteryGuardSummary {
  only_when_discharging: boolean;
  tier1_shed_percent: number;
  tier2_stop_all_percent: number;
  tier3_shutdown_percent: number;
  non_essential_services: string[];
  attempt_device_poweroff: boolean;
  channels: Record<string, BatteryGuardChannelState>;
  config?: Record<string, unknown>;
}

export interface BatteryGuardChannelUpdate {
  enabled?: boolean;
  label?: string;
  bot_token?: string;
  chat_id?: string;
  webhook_url?: string;
  server_url?: string;
  topic?: string;
  token?: string;
  url?: string;
  auth_header?: string;
}

export interface BatteryGuardConfigUpdate {
  enabled?: boolean;
  only_when_discharging?: boolean;
  tier1_shed_percent?: number;
  tier2_stop_all_percent?: number;
  tier3_shutdown_percent?: number;
  non_essential_services?: string[];
  attempt_device_poweroff?: boolean;
  channels?: {
    telegram?: BatteryGuardChannelUpdate;
    discord?: BatteryGuardChannelUpdate;
    ntfy?: BatteryGuardChannelUpdate;
    webhook?: BatteryGuardChannelUpdate;
    termux_local?: BatteryGuardChannelUpdate;
  };
}

export interface BatteryGuardSimulateResponse {
  enabled?: boolean;
  tier: string;
  current_tier?: string;
  action: string;
  manual_start_required: boolean;
  dry_run: boolean;
  transitioned: boolean;
  would_notify: boolean;
  would_poweroff: boolean;
  poweroff_result: string | null;
  notified?: boolean;
}

export interface BatteryGuardTestNotifyResponse {
  sent: boolean;
  message: string;
  tier: string;
  results: Record<string, { enabled: boolean; sent: boolean; detail: string }>;
  channels: Record<string, BatteryGuardChannelState>;
}

export interface Telemetry {
  timestamp_utc: string;
  host_model: string;
  battery: BatteryInfo;
  thermal_guard: ThermalGuardInfo;
  memory: MemoryInfo;
  storage: StorageInfo;
  uptime_seconds: number;
  battery_guard?: BatteryGuardSummary | null;
}

export interface ThermalEventItem {
  id: number;
  timestamp_utc: string;
  state: string;
  temperature_c: number;
  warn_c: number;
  critical_c: number;
  message: string;
  battery_percentage: number | null;
  recorded_at_epoch: number;
}

export interface ThermalEventsResponse {
  events: ThermalEventItem[];
  count: number;
}

export interface CacheQuotaItem {
  name: string;
  used_bytes: number;
  used_mb: number;
  quota_bytes: number;
  quota_mb: number;
  percent: number;
  file_count: number;
  over_quota: boolean;
}

export interface CacheReport {
  timestamp_utc: string;
  categories: CacheQuotaItem[];
  total_used_bytes: number;
  total_quota_bytes: number;
  over_quota: boolean;
}

export interface PurgeCachesResponse {
  scope: string;
  freed_bytes: number;
  freed_files: number;
  pruned: { name: string; freed_bytes: number; freed_files: number }[];
  summary: CacheReport;
}

export interface DisplayStatus {
  timeout_ms: number;
  baseline_timeout_ms: number;
  keep_awake_active: boolean;
  keep_awake_expires_at_utc: string | null;
  keep_awake_remaining_seconds: number;
  adb_permission_ready: boolean;
}

/* service-registry */
export interface RegisteredService {
  id: string;
  name: string;
  host: 'primary' | 'intermittent' | 'worker';
  cluster: 'services' | 'apps' | 'info';
  position: number;
  probe_type: 'http' | 'tcp' | 'icmp';
  probe_target: string;
  open_url: string | null;
  display_mode: 'link_and_qr' | 'tap_to_open' | 'status_only';
  read_only: boolean;
  enabled: boolean;
  kind: 'service' | 'big_service' | 'external_service';
  online: boolean;
  state: 'online' | 'offline' | 'offline_expected' | 'unknown';
  latency_ms: number | null;
  checked_at_utc: string | null;
  status_note: string;
  intermittent_expected_offline: boolean;
}

export interface ServiceListResponse {
  services: RegisteredService[];
  count: number;
}

export interface ClusterSummary {
  name: string;
  total: number;
  online: number;
  offline: number;
  offline_expected: number;
  unknown: number;
  services: RegisteredService[];
}

export interface HostPowerState {
  host: string;
  label: string;
  state: 'online' | 'offline' | 'offline_expected' | 'unknown';
  expected_offline: boolean;
  online_services: number;
  total_services: number;
  service_ids: string[];
  note: string;
}

export interface ProbeStatus {
  generated_at_utc: string;
  last_probe_at_utc: string | null;
  clusters: Record<string, ClusterSummary>;
  hosts: Record<string, HostPowerState>;
}

export interface ServicePayload {
  id?: string;
  name: string;
  host: 'primary' | 'intermittent' | 'worker';
  cluster: 'services' | 'apps' | 'info';
  position?: number;
  probe_type: 'http' | 'tcp' | 'icmp';
  probe_target: string;
  open_url?: string | null;
  display_mode: 'link_and_qr' | 'tap_to_open' | 'status_only';
  read_only?: boolean;
  enabled?: boolean;
  kind: 'service' | 'big_service' | 'external_service';
}

/* clock-service */
export interface ClockAlarm {
  id: number;
  label: string;
  hour: number;
  minute: number;
  repeat_days: number[];
  enabled: boolean;
  mirror_samsung_clock: boolean;
  sound_uri: string | null;
  snoozed_until_utc: number | null;
  ringing: boolean;
  next_trigger_at_utc: number | null;
  samsung_mirror_status: string | null;
}

export interface AlarmListResponse {
  alarms: ClockAlarm[];
  count: number;
}

export interface TimerItem {
  id: number;
  label: string;
  duration_seconds: number;
  expires_at_utc: number;
  remaining_seconds: number;
  status: 'running' | 'paused' | 'ringing' | 'completed' | 'cancelled';
  paused_remaining_seconds: number | null;
}

export interface TimerListResponse {
  timers: TimerItem[];
  count: number;
  timestamp_utc: string;
}

export interface ClockNow {
  now_utc: string;
  now_utc_epoch: number;
  local_time: string;
  timezone: string;
  next_alarm: ClockAlarm | null;
  next_alarm_at_utc: number | null;
  active_timers: TimerItem[];
  ringing_alarm_ids: number[];
  ringing_timer_ids: number[];
}

export interface AlarmPayload {
  label?: string;
  hour?: number;
  minute?: number;
  repeat_days?: number[];
  enabled?: boolean;
  mirror_samsung_clock?: boolean;
  sound_uri?: string | null;
}

/* net-monitor */
export interface SpeedtestResult {
  id: number | null;
  tested_at_utc: string;
  download_mbps: number | null;
  latency_ms: number | null;
  source: string | null;
}

export interface LanSweep {
  available: boolean;
  timestamp_utc: string | null;
  subnet: string | null;
  method: string | null;
  device_count: number;
  active_ips: string[];
  duration_ms: number | null;
}

export interface NetworkSummary {
  timestamp_utc: string;
  lan_ip: string | null;
  wifi_ssid: string | null;
  wan_status: 'online' | 'degraded' | 'offline';
  uptime_24h_percent: number;
  avg_latency_ms: number | null;
  packet_loss_percent: number;
  lan_device_count: number;
  latest_lan_sweep: LanSweep | null;
  latest_speedtest: SpeedtestResult | null;
}

export interface BlackboxStats {
  sample_count: number;
  successful_samples: number;
  failed_samples: number;
  average_latency_ms: number | null;
  uptime_percent: number;
  packet_loss_percent: number;
}

export interface WanSample {
  timestamp_utc: string;
  target: string;
  online: boolean;
  latency_ms: number | null;
}

export interface OutageItem {
  target: string;
  started_at_utc: string;
  ended_at_utc: string | null;
  duration_seconds: number;
  ongoing: boolean;
}

export interface BlackboxResponse {
  window_hours: number;
  generated_at_utc: string;
  wan_status: 'online' | 'degraded' | 'offline';
  stats: BlackboxStats;
  samples: WanSample[];
  outages: OutageItem[];
  total_outages: number;
}

export interface WifiQr {
  configured: boolean;
  ssid: string | null;
  security: string | null;
  svg: string | null;
  wifi_uri_redacted: string | null;
  message: string;
}

export interface WakeOnLanResponse {
  sent: boolean;
  mac: string;
  broadcast: string;
  port: number;
  packet_bytes: number;
  message: string;
}

/* cctv-bridge */
export interface CameraStreams {
  sub_webrtc_url: string;
  sub_mse_url: string;
  sub_mjpeg_url: string;
  sub_mp4_url: string;
  main_webrtc_url: string;
  main_mse_url: string;
  main_mp4_url: string;
  snapshot_url: string;
}

export interface CameraSummary {
  id: string;
  name: string;
  adapter: string;
  state: 'online' | 'reconnecting' | 'offline';
  last_seen_utc: string | null;
  last_seen_ago_seconds: number | null;
  reconnect_attempts: number;
  active_profile: 'sub' | 'main';
  streams: CameraStreams;
  phase2_alerts_enabled: boolean;
}

export interface CameraListResponse {
  cameras: CameraSummary[];
  count: number;
}

export interface CameraStatus {
  id: string;
  name: string;
  adapter: string;
  state: 'online' | 'reconnecting' | 'offline';
  last_seen_utc: string | null;
  last_seen_ago_seconds: number | null;
  reconnect_attempts: number;
  signal_drop_count: number;
  active_profile: 'sub' | 'main';
  sub_stream_warm: boolean;
  backoff_seconds: number;
  backoff_steps_seconds: number[];
  last_checked_utc: string | null;
  last_good_snapshot_utc: string | null;
  last_good_snapshot_ago_seconds: number | null;
  last_timeline_status: string | null;
  go2rtc_running: boolean;
  streams: CameraStreams;
  phase2_alerts_enabled: boolean;
}

export interface CameraDiagnostics {
  camera_id: string;
  adapter: string;
  go2rtc_running: boolean;
  go2rtc_streams: string[];
  ports: {
    dvrip: boolean;
    rtsp: boolean;
    onvif: boolean;
    http: boolean;
  };
  auth_status: string;
  auth_ret: number | null;
  hint: string;
  checked_at_utc: string;
}

export interface RecordingSegment {
  clip_id: string;
  start_utc: string;
  end_utc: string;
  duration_seconds: number;
  event_type: string;
  size_bytes: number;
}

export interface RecordingTimeline {
  camera_id: string;
  date: string;
  segments: RecordingSegment[];
  count: number;
  status_detail: string | null;
}

export interface CameraAlertItem {
  id: number;
  camera_id: string;
  alert_type: string;
  verdict: string | null;
  created_at_utc: string;
  snapshot_path: string | null;
  payload: Record<string, unknown> | null;
}

export interface CameraAlertsResponse {
  enabled: boolean;
  phase: number;
  alerts: CameraAlertItem[];
  message: string;
}

/* backup-sync */
export interface BackupSchedule {
  id: string;
  name: string;
  host_role: string;
  scope: string;
  times: string[];
  interval_minutes: number | null;
  retention_count: number;
  transport: 'local_copy' | 'rsync_ssh' | 'smb';
  target_host: string | null;
  target_path: string | null;
  include_encrypted_env: boolean;
  enabled: boolean;
  next_trigger_utc: string | null;
  updated_at_utc: string | null;
}

export interface BackupScheduleListResponse {
  schedules: BackupSchedule[];
  count: number;
  agent_sync_revision: number;
}

export interface ScheduleUpdatePayload {
  enabled?: boolean;
  times?: string[];
  interval_minutes?: number | null;
  target_host?: string | null;
  target_path?: string | null;
  transport?: 'local_copy' | 'rsync_ssh' | 'smb';
  retention_count?: number;
  include_encrypted_env?: boolean;
}

export interface BackupRun {
  id: number;
  schedule_id: string;
  started_at_utc: string;
  finished_at_utc: string | null;
  status: string;
  dry_run: boolean;
  scope: string;
  snapshot_filename: string | null;
  size_bytes: number | null;
  sha256: string | null;
  synced: boolean;
  target_host: string | null;
  target_path: string | null;
  transport: string | null;
  message: string | null;
  manifest_sections: string[];
}

export interface SnapshotItem {
  filename: string;
  size_bytes: number;
  sha256: string;
  created_at_utc: string | null;
  scope: string | null;
  schedule_id: string | null;
  manifest_sections: string[];
  file_count: number;
  total_bytes: number;
}

export interface BackupSnapshotsResponse {
  snapshots: SnapshotItem[];
  count: number;
}

export interface BackupTargetStatus {
  schedule_id: string;
  name: string;
  host_role: string;
  transport: string;
  target_host: string | null;
  target_path: string | null;
  enabled: boolean;
  last_success_utc: string | null;
  last_run_status: string | null;
}

export interface BackupStatus {
  enabled_count: number;
  stale: boolean;
  stale_schedule_ids: string[];
  last_success_utc: string | null;
  snapshot_count: number;
  storage_bytes: number;
  targets: BackupTargetStatus[];
  recent_runs: BackupRun[];
  agent_sync_revision: number;
}

export interface AgentSyncState {
  revision: number;
  updated_by: string;
  updated_at_utc: string;
  enabled_count: number;
  schedules: BackupSchedule[];
  active_schedules: BackupSchedule[];
}
