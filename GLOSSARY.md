# Pocket Homelab (`homelab-monitor-based-phone`)

A local-first, single-phone homelab command center built to monitor services, stream local cameras, manage clocks and backups, and expose safe APIs to an isolated AI agent.

## Language

### Topology & Services

**Host**:
A physical machine in the homelab that runs one or more **Service**s or serves as a backup target.
_Avoid_: Server box, node, hardware machine, device

**Primary Host**:
The dedicated always-on phone running the **Dashboard** and all 24/7 **Service**s continuously on Wi-Fi and wall power.
_Avoid_: Main server, master phone, control node

**Intermittent Host**:
A secondary machine (such as the media laptop) that powers on and off on a partial daily schedule and is monitored without treating offline periods as faults.
_Avoid_: Backup server, media box, secondary PC

**Worker Host**:
A high-compute desktop machine normally kept powered off at the wall, available for periodic backups when awake and optional wake triggers.
_Avoid_: Heavy PC, AI rig, desktop node

**Service**:
An independently built and run process belonging to a **Host** that exposes a health endpoint and, when local, an agent-callable API.
_Avoid_: Daemon, worker process, app backend

**Big Service**:
A user-selected major **Service** explicitly allowlisted to appear on the **Dashboard**, hiding noisy helper or sidecar containers.
_Avoid_: Main container, primary app, featured service

**External Service**:
A standalone application running on a **Host** outside this repository (such as a separate file-sharing app) that is probed, linked, and surfaced by the **Dashboard**.
_Avoid_: Third-party tool, side app, linked utility

**Service Cluster**:
A visual grouping of **Service**s and **External Service**s on the **Dashboard** (such as `Services`, `Apps`, or `Info`).
_Avoid_: Widget group, card list, category section

**Service Probe**:
A periodic reachability check against a **Service**'s configured address or port that determines its live online or offline state.
_Avoid_: Heartbeat ping, uptime check, liveness poll

**Service Registry**:
The persistent, user-editable catalog of **Big Service**s and **External Service**s storing each entry's **Host**, **Service Cluster**, **Service Probe** target, access link, display order, and presentation mode.
_Avoid_: Service config file, app list, monitor table

**Client**:
Any browser or screen (including the **Primary Host**'s own display, phones, tablets, or PCs) viewing the **Dashboard**.
_Avoid_: Viewer, frontend device, remote screen

**Dashboard**:
The multi-page web interface served by the **Primary Host** that displays **Service** states, **Camera Feed**s, **Clock Alarm**s, network health, and system controls.
_Avoid_: Control panel, portal UI, web reader

### Camera & Monitoring

**Camera Feed**:
A live video stream bridged from a local IP camera over the home network into the **Dashboard** without relying on vendor cloud apps.
_Avoid_: CCTV stream, webcam channel, video source

**Sub-Stream**:
The low-bitrate video profile of a **Camera Feed** kept continuously warm for sub-5-second playback over weak Wi-Fi with minimal heat and bandwidth.
_Avoid_: Preview stream, low-res feed, SD stream

**Main Stream**:
The full-resolution video profile of a **Camera Feed**, opened only on demand when viewing in detail.
_Avoid_: HD feed, high-res stream, primary channel

**Recording Timeline**:
A date-and-time navigable view of historical video clips stored on a camera's local SD card and fetched on demand.
_Avoid_: Playback history, SD archive, NVR scrub

**Camera Alert**:
A motion, person, or security trigger emitted by a camera or its **Camera Feed** pipeline.
_Avoid_: CCTV alarm, motion ping, security trigger

**Alert Verdict**:
A Phase 2 semantic classification attached to a **Camera Alert** distinguishing benign activity (such as a person passing outside) from harmful or suspicious behavior.
_Avoid_: AI warning, VLM tag, threat flag

### Time & Display

**Clock Alarm**:
A scheduled time-of-day wake-up or reminder owned by the **Primary Host**'s clock **Service** and synchronized across the **Dashboard** and **Home Agent**.
_Avoid_: Alarm, wake alarm, reminder event

**Timer**:
A countdown stored by absolute completion timestamp so it survives process restarts and rings reliably even when the screen is off.
_Avoid_: Countdown alarm, egg timer, sleep timer

**Sleep Layout**:
The primary horizontal (landscape) presentation of the **Dashboard** designed for a docked phone resting sideways, with automatic reflow to portrait when rotated.
_Avoid_: Landscape mode, dock screen, wide UI

**Keep Awake Window**:
A temporary user-triggered extension (such as `+10 min`) that holds the **Primary Host** display on beyond its normal **Screen Timeout** before automatically releasing.
_Avoid_: Wake override, stay-on toggle, screen lock hold

**Screen Timeout**:
The **Primary Host**'s system idle duration before the display turns off while all background **Service**s stay running 24/7.
_Avoid_: Display sleep, auto-off timer, screen dim time

### Network, Health & Resilience

**Connectivity Blackbox**:
The continuous log of internet reachability, latency spikes, outage durations, and on-demand speed measurements collected to track ISP reliability.
_Avoid_: Speed monitor, ping log, WAN checker

**LAN Sweep**:
An active subnet scan used to count reachable devices on the home network without relying on OS-restricted kernel neighbor tables.
_Avoid_: ARP scan, router scrape, device poll

**Cache Quota**:
The maximum disk budget enforced per **Service** for logs, buffers, and temporary media before automated pruning frees space.
_Avoid_: Storage cap, disk limit, cleanup threshold

**Thermal Guard**:
The temperature monitoring rule on the **Primary Host** that warns or sheds non-essential load when battery heat rises inside a closed case.
_Avoid_: Heat check, overheat protection, temp monitor

**Backup Schedule**:
A user-configured recurring sync plan set in the **Dashboard** and mirrored with the **Home Agent** defining when **Portable Snapshot**s copy to an online **Intermittent Host** or **Worker Host**.
_Avoid_: Cron job, sync timer, backup rule

**Portable Snapshot**:
A complete, OS-independent backup archive of **Home Agent**, **Personal Agent**, Paperclip, and **Dashboard** state sufficient to restore the entire homelab identically on another device.
_Avoid_: Data dump, state copy, backup bundle

### Agents

**Home Agent**:
A dedicated, sandboxed AI assistant running on the **Primary Host** restricted solely to homelab **Service** APIs with no shell or personal-account privileges.
_Avoid_: Phone Hermes, local bot, dashboard AI

**Personal Agent**:
The user's separate full-access AI assistant environment, surfaced strictly as read-only health metadata on the **Dashboard**.
_Avoid_: Main Hermes, private bot, full agent
