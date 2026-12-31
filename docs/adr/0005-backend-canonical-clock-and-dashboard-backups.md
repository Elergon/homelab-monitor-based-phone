# Backend-Canonical Clock Service and Dashboard-Configured Backup Sync

We make dedicated backend services on the **Primary Host** the single source of truth for **Clock Alarm**s/**Timer**s and **Backup Schedule**s, synchronizing both 2-way with the **Dashboard** and **Home Agent**, rather than relying on Android's native Clock intents alone or hardcoding fixed cron times. Android's `SET_ALARM` intent is write-only (the web UI and agent cannot read back or sync edits made in Samsung Clock), and the user's intermittent PCs have asymmetric power windows (`Main PC` typically `12:00–20:30` requiring `-1h` lead time; `Linux Mint Media Laptop` roughly `17:00–00:00` requiring `+1h` offset plus hourly dashboard snapshots).

## Consequences

- **Clock Alarm**s and **Timer**s ring reliably when the screen is off via native Android/Termux audio and high-priority notifications, with an optional one-way "Mirror to Samsung Clock" failsafe for critical alarms.
- **Backup Schedule**s start inactive by default until configured in the **Dashboard**, then persist to disk and sync exact trigger times directly to the **Home Agent** so both surfaces always report identical schedules.
