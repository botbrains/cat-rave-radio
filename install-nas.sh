#!/bin/sh
# Cat Rave Radio — install on a NAS / Linux box with Docker, over SSH.
#
#   1. Copy catrave-sonos-radio.zip to the NAS (scp, SMB, NAS file manager)
#   2. ssh into the NAS, then:
#        unzip catrave-sonos-radio.zip
#        cd catrave-sonos-radio
#        ./install-nas.sh
#
# It builds + starts the container, waits for the station to answer,
# checks the filtered set count, and prints your Sonos registration
# values with this machine's LAN IP filled in.
set -eu
cd "$(dirname "$0")"

echo "==> Cat Rave Radio NAS install ($(pwd))"

# --- docker + compose, with sudo fallback ---------------------------------
if ! command -v docker >/dev/null 2>&1; then
  echo "Docker not found. Install Docker / enable the Docker app on your NAS first."
  exit 1
fi
DOCKER="docker"
if ! docker info >/dev/null 2>&1; then
  if command -v sudo >/dev/null 2>&1 && sudo docker info >/dev/null 2>&1; then
    DOCKER="sudo docker"
    echo "==> Using sudo for Docker"
  else
    echo "Docker is installed but not reachable (daemon down, or no permission)."
    echo "Try: sudo systemctl start docker   (or start the Docker app on the NAS)"
    exit 1
  fi
fi
if $DOCKER compose version >/dev/null 2>&1; then
  COMPOSE="$DOCKER compose"
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE="docker-compose"
  [ "$DOCKER" = "sudo docker" ] && COMPOSE="sudo docker-compose"
else
  echo "Docker Compose not found (neither 'docker compose' nor 'docker-compose')."
  exit 1
fi
echo "==> Docker OK, compose: $COMPOSE"

# --- port check -------------------------------------------------------------
if command -v ss >/dev/null 2>&1; then
  if ss -tln 2>/dev/null | grep -q ':8765 '; then
    echo "!! Port 8765 is already in use on this NAS."
    echo "   If that's an older Cat Rave Radio, this will just rebuild it."
    echo "   Otherwise change \"port\" in config.json AND the port mapping"
    echo "   in docker-compose.yml, then re-run."
  fi
fi

# --- build + start ----------------------------------------------------------
echo "==> Building and starting (first build takes a few minutes)"
# shellcheck disable=SC2086
$COMPOSE up -d --build

# --- wait for the station ---------------------------------------------------
echo "==> Waiting for the station to answer on port 8765..."
HEALTH=""
i=0
while [ $i -lt 60 ]; do
  if command -v curl >/dev/null 2>&1; then
    HEALTH="$(curl -fs --max-time 3 http://127.0.0.1:8765/healthz 2>/dev/null || true)"
  elif command -v wget >/dev/null 2>&1; then
    HEALTH="$(wget -qO- -T 3 http://127.0.0.1:8765/healthz 2>/dev/null || true)"
  else
    echo "Neither curl nor wget found; skipping the health check."
    break
  fi
  [ -n "$HEALTH" ] && break
  i=$((i + 1))
  sleep 3
done

if [ -n "$HEALTH" ]; then
  echo "==> Station is up: $HEALTH"
  case "$HEALTH" in
    *'"matching_sets": 233'*)
      echo "==> Filter check PASSED: 233 sets in rotation, as expected." ;;
    *'"matching_sets": 0'*)
      echo "!! Catalogue hasn't loaded yet (0 sets). Give it a minute, then:"
      echo "     curl http://127.0.0.1:8765/healthz"
      echo "   Still 0? Check logs:  $COMPOSE logs --tail=50" ;;
    *)
      echo "!! Matching-set count differs from the expected 233."
      echo "   The station still works, but send Muse this output +"
      echo "   '$COMPOSE logs --tail=50' so the catalogue loader can be fixed." ;;
  esac
else
  echo "!! Station did not answer within ~3 minutes. Recent logs:"
  # shellcheck disable=SC2086
  $COMPOSE logs --tail=50 || true
  exit 1
fi

# --- Sonos values -------------------------------------------------------------
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
[ -z "$IP" ] && IP="$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')"
[ -z "$IP" ] && IP="<NAS-IP>"

cat <<EOF

==> Done. Status page:  http://$IP:8765/

Get it playing on Sonos (note: customsd.htm now returns 403 on S2):
  1. Quickest - TuneIn custom station:
     TuneIn phone app -> Library -> Custom URL -> http://$IP:8765/stream.mp3
     Play it, tap the heart, name it "Cat Rave Radio".
     Then Sonos app -> Your services -> TuneIn -> Favorites.
  2. Instant - open http://$IP:8765/ and press Play for a room
     (type a speaker IP, or add IPs to "sonos_speakers" in config.json).
  3. Your own service provider in the app: see SONOS-S2.md
     (developer-portal sandbox + HTTPS tunnel; audio stays on your LAN).

Handy later:
  Logs:    $COMPOSE logs -f
  Restart: $COMPOSE restart
  Update yt-dlp: $COMPOSE build --pull && $COMPOSE up -d
  Stop:    $COMPOSE down
EOF
