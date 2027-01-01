#!/bin/sh
# Update the running Cat Rave Radio container's filter + sandbox settings
# on the NAS, then restart it and show the health check.
#
#   ssh user@192.168.1.50
#   ./update-nas.sh        (or paste this whole file into the SSH session)
#
# It finds config.json from the container's own mount, so it works
# wherever you unzipped the package. Safe to re-run: an existing
# smapi_token is kept.
set -eu

SELECTOR_URL='https://thecatrave.com/selector?mode=popular&channel=Tomorrowland&channel=Boiler+Room&genre=pop&genre=experimental&genre=electronic&genre=progressive+house'
LAN_BASE_URL='http://192.168.1.50:8765'

DOCKER="docker"
docker info >/dev/null 2>&1 || DOCKER="sudo docker"

python3 - "$SELECTOR_URL" "$LAN_BASE_URL" "$DOCKER" <<'PY'
import json, secrets, subprocess, sys

selector_url, lan_base_url, docker = sys.argv[1], sys.argv[2], sys.argv[3].split()

# Where is config.json on the host? Ask the container's mounts.
out = subprocess.check_output(
    docker + ["inspect", "-f",
              "{{range .Mounts}}{{.Source}}|{{.Destination}}\n{{end}}",
              "catrave-sonos"], text=True)
config_path = None
for line in out.splitlines():
    src, _, dst = line.partition("|")
    if dst.strip() == "/app/config.json":
        config_path = src.strip()
if not config_path:
    sys.exit("Could not find the /app/config.json mount on catrave-sonos. "
             "Is the container running? Try: docker ps")

with open(config_path) as fh:
    cfg = json.load(fh)
cfg["selector_url"] = selector_url
cfg["start_video_id"] = ""
cfg["lan_base_url"] = lan_base_url
if not cfg.get("smapi_token"):
    cfg["smapi_token"] = secrets.token_hex(8)
with open(config_path, "w") as fh:
    json.dump(cfg, fh, indent=2)
    fh.write("\n")

print(f"Updated {config_path}")
print(f"  selector_url : {cfg['selector_url']}")
print(f"  lan_base_url : {cfg['lan_base_url']}")
print(f"  smapi_token  : {cfg['smapi_token']}")
print("  -> Sonos portal SMAPI Endpoint will be:")
print(f"     https://your-nas.your-tailnet.ts.net/smapi/{cfg['smapi_token']}")
print("     (replace <your-tailnet> with the name Funnel status shows)")
PY

echo "==> Restarting container"
# shellcheck disable=SC2086
$DOCKER restart catrave-sonos >/dev/null
sleep 5
curl -fs -X POST http://127.0.0.1:8765/refresh >/dev/null 2>&1 || true
echo "==> Waiting for catalogue + new filter..."
sleep 15
curl -fs http://127.0.0.1:8765/healthz || $DOCKER logs --tail=30 catrave-sonos
echo
echo "==> Status page: $LAN_BASE_URL/"
