# MeshCore Station 0.9.1

## External-only firmware maintenance

- Removed the Firmware Manager UI, upload/job API, host flashing agent, installer setup and firmware spool mount.
- Removed firmware job requests from dashboard refresh, preserving all normal Station polling.
- Retained radio communication, channel management, database history and monitoring.
- Firmware updates should use the official [MeshCore Web Flasher](https://flasher.meshcore.io/) with the T114 connected directly to a computer. USB bootloader re-enumeration may disrupt ESXi passthrough.

## Upgrade from 0.9.0 or earlier

Confirm that no firmware flash is in progress before disabling the legacy service. Do not interrupt a flash. If the service exists:

```bash
sudo systemctl disable --now meshcore-firmware-agent.service
```

Then:

```bash
cd /opt/meshcore-station
git status --short
sudo bash scripts/backup.sh
git pull --ff-only origin main
bash scripts/check-release-version.sh 0.9.1
sudo docker compose config --quiet
sudo docker compose up -d --build --no-deps api
sudo rm -f /etc/systemd/system/meshcore-firmware-agent.service
sudo systemctl daemon-reload
sudo docker compose ps
```

If upgrading directly from 0.8.9, also rebuild the collector to include 0.9.0 channel modes:
`sudo docker compose up -d --build --no-deps collector`.

Existing firmware spool files and the former flasher virtual environment are deliberately retained on disk for diagnostics; they are no longer mounted or invoked. Do not delete .env, runtime or Docker volumes. An installed old unit must be explicitly disabled; repository changes alone do not stop systemd services.

This release does not flash, reset, or reconfigure the T114. Hardware recovery requires separate verification of USB passthrough, the serial device and the actual installed firmware.
