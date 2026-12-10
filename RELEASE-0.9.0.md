# MeshCore Station 0.9.0

## Channel management

- Select Default Public, Hashtag, Private/custom, or Keep existing key explicitly.
- Default Public uses the official fixed key; hashtag mode derives the case-sensitive SHA-256 key.
- Preserve mode keeps the existing key; no channels are changed automatically on upgrade.
- Channel listings report key classification when firmware readback permits, without disclosing secrets.
- Existing API clients without key_mode retain their previous behavior.

## Reliability

- Collector cleanup and failure reporting tolerate temporary database outages.
- Maintenance scripts have executable permissions.

## Upgrade

Back up the database and radio settings separately. Preserve .env and all volumes.
After this release is merged, fast-forward main and rebuild both API and collector:

```bash
cd /opt/meshcore-station
git status --short
sudo bash scripts/backup.sh
git pull --ff-only origin main
bash scripts/check-release-version.sh
sudo docker compose config --quiet
sudo docker compose up -d --build --no-deps api
sudo docker compose up -d --build --no-deps collector
sudo docker compose ps
```

In Channels, read channels from the radio. To correct a misconfigured default Public slot, explicitly choose Default Public and save. Leave intentionally empty slots empty. Test with another companion using the same RF settings and channel. Firmware is not flashed by this upgrade.

## Limitations

Hardware interoperability and actual reception require live testing. No full watchdog, firmware notification, or historical message schema migration in this release. See the README AI development disclosure.
