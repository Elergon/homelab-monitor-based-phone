# Monorepo of Isolated Microservices With Atomic Persistence and Non-Netlink Networking

We structure `homelab-monitor-based-phone` as one monorepo containing strictly separated per-service folders running natively in Termux (no Docker daemon), with atomic on-disk persistence for all mutable state and active-probe LAN networking. Unrooted Android blocks Docker namespaces/cgroups, Android 11–13+ SELinux blocks netlink sockets (`ip addr`, `ip neigh`, `/proc/net/arp` fail with `Permission denied` in Termux), and lessons from prior Android projects showed in-memory state is lost across power cycles.

## Consequences

- Every service under `services/<name>/` owns its own runtime dependencies, `.env.example`, `/health` probe, and **Cache Quota** so services can be restarted or swapped independently.
- Local IP detection must use UDP socket route queries, `termux-wifi-connectioninfo`, or `ifconfig`—never `ip addr`. Connected LAN device counts must use active subnet sweeps (`nmap -sn` or async ping)—never `ip neigh` or `/proc/net/arp`.
- All settings, **Service Registry** entries, **Clock Alarm**s, **Timer** UTC deadlines, and **Backup Schedule**s write atomically to `$DATA_DIR` so reboots never wipe configuration or active timers.
