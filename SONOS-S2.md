# Cat Rave Radio on Sonos S2 — the three routes

## Why `customsd.htm` gives 403

The old way to register a custom service — opening
`http://<speaker-IP>:1400/customsd.htm` — was **disabled in current S2
firmware**. Sonos moved custom services to the cloud: the new app asks
Sonos's servers about services, and a LAN-only service can't be reached
from there. (S1 systems can still use `customsd.htm`.)

So on S2 there are three ways to get Cat Rave Radio playing, in order of
effort:

| Route | In the Sonos app as | Setup | Audio path |
|---|---|---|---|
| **1. TuneIn custom station** | TuneIn → Favorites | ~2 min, phone only | NAS → speaker, LAN only |
| **2. Direct play buttons** | Now Playing (no service entry) | 0 min — status page | NAS → speaker, LAN only |
| **3. Developer-portal sandbox** | **Your own service provider** | ~30 min + Funnel or own-domain proxy | NAS → speaker, LAN only; only SMAPI metadata goes public |

---

## Route 1 — TuneIn custom station (quickest, recommended first)

Sonos's own supported way to add a stream URL:

1. Make sure **TuneIn (New)** is added in the Sonos app and you're signed
   in with your TuneIn account.
2. In the **TuneIn phone app** (same account): **Library → Custom URL**.
3. Enter the stream URL: `http://<NAS-IP>:8765/stream.mp3`
4. Play it, tap the **heart**, choose **Favorite station**, name it
   **Cat Rave Radio**.
5. In the Sonos app: **Your services → TuneIn → Favorites → Cat Rave
   Radio**.

The speaker fetches the MP3 straight from your NAS — nothing leaves your
network. Give the NAS a reserved/fixed IP so the favorite never breaks.
Now-playing shows the current set via stream metadata.

## Route 2 — Direct play buttons (instant, no app entry)

Open the station status page `http://<NAS-IP>:8765/` — there's a
**Play on Sonos** section. Speakers are auto-discovered where possible;
inside Docker's bridge network discovery often can't see them, so either
type a speaker IP (Sonos app → Settings → About My Sonos System) or put
your speaker IPs in `config.json`:

```json
"sonos_speakers": ["192.168.1.60", "192.168.1.61"]
```

Then restart the container and room Play/Stop buttons appear. This uses
the speakers' local UPnP control — the same mechanism third-party
controllers use — and works on current S2 firmware. Grouping, volume and
pause then work as normal in the Sonos app; you just start it from the
status page instead of a service tile.

## Route 3 — Your own service provider (developer-portal sandbox)

This is the only route that puts **Cat Rave Radio** in the Sonos app as
its own service on S2. How it works:

- You register a **sandbox content integration** in Sonos's developer
  portal, tied to your **Sonos ID**, so only your household sees it.
- Sonos's **cloud** calls the SMAPI endpoint, so it must be a **public
  HTTPS URL on port 443** — a LAN address won't work. Two no-Cloudflare
  ways to provide it are in 3b: Tailscale Funnel (no port forwarding)
  or self-hosted Caddy on your own domain.
- Only the tiny SMAPI metadata calls go public. The audio
  URL the service hands the speaker is your **LAN** stream URL
  (`lan_base_url`), so the music itself never leaves your house.
- The endpoint is guarded by a secret token in the path
  (`/smapi/<token>`); the status page, stream and controls refuse
  non-LAN clients even through the public endpoint.

### 3a. Configure the station

In `config.json` set (then restart the container):

```json
"lan_base_url": "http://<NAS-IP>:8765",
"smapi_token": "<long-random-string>"
```

Generate a token on the NAS: `openssl rand -hex 24`

Shortcut: `./update-nas.sh` (in this package) does 3a for you over SSH —
it finds `config.json` from the container's mount, sets the filter,
`lan_base_url` and a token if none exists, restarts the container, and
prints the exact SMAPI endpoint to paste into the portal.

### 3b. Expose only the SMAPI endpoint (no Cloudflare)

Note: `https://ug.link/<your-id>` is your **UGREENlink** remote-access
address — it relays to the UGOS sign-in page for you, but Sonos's cloud
can't use it as a service endpoint (it isn't a hostname pointing at the
container, and it requires your NAS login). Use one of these instead:

**Option A — Tailscale Funnel (easiest; no port forwarding, no domain).**
Traffic relays through Tailscale's ingress, but nothing is hosted there
and only the `/smapi` path is published:

1. Tailscale admin console → Settings → Keys → **Generate auth key**.
   On the NAS: `echo 'TS_AUTHKEY=tskey-auth-…' > .env` in this folder,
   then `docker compose -f docker-compose.tailscale.yml up -d`
   (UGREEN's supported way to run Tailscale is a Docker container).
   The NAS appears in Machines as **your-nas** — use its … menu to
   **Disable key expiry**.
2. In the admin console, enable **MagicDNS** and **HTTPS
   certificates**, and allow Funnel for the NAS (Access controls →
   `nodeAttrs` → `funnel`).
3. On the NAS:
   `docker exec tailscale tailscale funnel --bg --https=443 --set-path=/smapi http://127.0.0.1:8765/smapi`
4. Your endpoint is
   `https://your-nas.your-tailnet.ts.net/smapi/<token>`
   (`docker exec tailscale tailscale funnel status` shows the exact
   hostname). Everything
   outside `/smapi` 404s at Tailscale, and the station itself treats
   Funnel traffic as public, so status/stream/controls stay LAN-only.

**Option B — Self-hosted Caddy on your own domain (fully yours).**
No third-party relay at all; needs a public home IP (not CGNAT) and
router port forwarding:

1. DNS: point a hostname you control for the NAS (a DDNS hostname is
   ideal) at your home public IP with an **A record**; put that exact
   hostname in the `Caddyfile` (replace the placeholder).
2. Router: forward TCP **80 and 443** to the NAS (192.168.1.50).
3. On the UGREEN NAS first free ports 80/443: Control Panel → Device
   Connection → Portal settings → uncheck both port redirects → Apply.
   Then in this folder:
   `docker compose -f docker-compose.yml -f docker-compose.caddy.yml up -d`
   The included `Caddyfile` gets a Let's Encrypt certificate itself and
   proxies **only** `/smapi/*`; everything else 404s.
4. Your endpoint is `https://<your-NAS-hostname>/smapi/<token>`.

Sonos only supports HTTPS on port 443 for the endpoint; other ports
fail silently.

### 3c. Register the sandbox integration

1. Find your **Sonos ID**: Sonos app → System Settings → Manage → About
   your system → **Sonos ID**.
2. Sign in at <https://developer.sonos.com> with your Sonos account →
   **Dashboard → + New Content Integration → Content Integration
   (Sandbox) → Create Integration**.
3. Fill in (Save after each section):
   - **Service Name:** `Cat Rave Radio`
   - **Availability:** Global (sandbox visibility is controlled by your
     Sonos ID, below)
   - **Sonos Content Integration Agreement:** accept
   - **Home Page:** any valid URL (e.g. your Selector link)
   - **Integration ID:** a unique reverse-domain-style ID, e.g.
     `net.ts.<your-tailnet>.catrave` with Funnel, or your NAS hostname
     reversed with Caddy. It's just an identifier — nothing resolves it.
   - **Configuration Label:** `1.0`
   - **SMAPI Endpoint:** `https://<your-public-hostname>/smapi/<your-token>` (ts.net name from Funnel, or your NAS hostname via Caddy)
   - **SMAPI Endpoint Version:** `1.1`
   - **Authentication Method:** `Anonymous`
   - **Polling Interval:** `30`
   - **Brand Assets:** upload from `sonos-assets/` in this package
     (`service-logo.png`, `full-logo.png`, `badge.png`)
   - **Localization:** Service Description `A private 24/7 station of
     DJ sets from my Cat Rave Selector filter.` and a similar promo line
   - **Integration Capabilities:** tick **Enable Extended Metadata**
     (and Extended Metadata for Playlists if offered); leave the rest off
   - **Service Deployment Settings → Sonos IDs:** add your Sonos ID;
     System Name: `Home`
4. Go to **Service Configuration → Refresh → Send**. Wait up to
   **10 minutes**, then restart the Sonos app.
5. In the Sonos app, search **Cat Rave Radio** under Add a Service, add
   it, and tap **Cat Rave Radio — Live**.

Notes:
- Sandbox = private to your Sonos ID. Don't convert to Production —
  that starts Sonos's public review process (weeks) and isn't needed.
- If the service doesn't appear: re-check the Sonos ID, that you clicked
  **Refresh then Send** (saving alone doesn't deploy), and that
  your public `https://<hostname>/smapi/<token>` answers from outside your
  network (a POST with no body returning a SOAP fault is fine — a 403
  means the token/path is wrong).
- Keep the token secret; anyone with the full endpoint URL could browse
  the station metadata (not the audio — that's LAN-only).

---

## Which should you pick?

Start with **Route 1** (playing in the app in two minutes) and use
**Route 2** whenever you're already on the status page. Do **Route 3**
when you want the real service-provider tile with artwork and
now-playing metadata in the app.
