# Local LAN Protocol Bridge Over Camera App Modification

We integrate IP cameras through a pluggable local LAN bridge speaking open/documented LAN protocols (`DVRIP` TCP `34567`, `RTSP` `554`, `ONVIF` `8899`) with on-demand SD-card timeline playback instead of modifying or repackaging the proprietary iCSee Android app or recording 24/7 video onto the phone. A modded mobile APK cannot expose `0.0.0.0` web streams, agent APIs, or future VLM frame hooks, would break cleanly publishing the repository, and would risk breaking the user's stock mobile camera app.

## Considered Options

- **Proprietary APK modification / ad stripping**: Rejected—cannot serve cross-device web streams or HTTP APIs, brittle across updates, and unsuitable for an open GitHub repository.
- **24/7 continuous NVR recording on the A51**: Rejected—exhausts 128 GB UFS flash write endurance and generates sustained heat inside the hard case.

## Consequences

- Live camera access renders in `<5s` on any browser via pre-warmed low-bitrate **Sub-Stream** relaying (zero transcoding), while the camera's own SD card keeps handling continuous recording and the stock iCSee app remains untouched alongside it.
- Public GitHub users with non-Xiongmai cameras swap only the camera adapter module using the included setup prompt guide.
