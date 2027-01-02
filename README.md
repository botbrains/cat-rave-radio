# 🐈‍⬛ Cat Rave Radio for Sonos

A private **24/7 live radio station** built from your exact
[The Cat Rave Selector](https://thecatrave.com/selector) filter, presented
in the Sonos app as its own **service provider** ("Cat Rave Radio").

Your filter, as saved in `config.json` (updated Dec 19, 2026):

- **Mode:** Popular — verified against the live site Dec 19: the
  channel/genre filter matches **2,330 sets**, and Popular keeps the
  **top 10%** (**233 sets**)
- **Channels (only these):** Tomorrowland, Boiler Room
- **Genres (any of):** pop, experimental, electronic, progressive house
- Sets play back-to-back in a shuffle of all 233, repeating forever
  with no repeats until the whole pool has played.

Everyone who tunes in hears the same set at the same point, like real
radio. The Sonos app shows the current set title, channel and artwork,
and updates as sets change.

## How it works

```
The Cat Rave catalogue ──► filter (your URL) ──► shuffle queue (top-decile pool)
                                                        │
YouTube set audio ──yt-dlp──► ffmpeg ──► one live 192 kbps MP3 stream
                                                        │
        Sonos app ◄── SMAPI service (this app) ◄────────┘
        (service provider: "Cat Rave Radio" → "Cat Rave Radio — Live")
```

**Sonos S2 note (important):** the old hidden `customsd.htm` page for
registering a custom LAN service now returns **403** on current S2
firmware — Sonos moved custom services to their cloud. So there are
three routes to get this playing, detailed in **`SONOS-S2.md`**:

1. **TuneIn custom station** (~2 min): add the stream URL as a TuneIn
   favorite; it appears in the Sonos app under TuneIn → Favorites.
2. **Direct play buttons** (instant): Play/Stop per room on the status
   page, via the speakers' local UPnP control.
3. **Developer-portal sandbox** (~30 min): your own **Cat Rave Radio**
   service provider in the app, via a public HTTPS endpoint for the SMAPI
   metadata only — the audio still streams straight from your NAS on
   the LAN.

The station runs on a machine on **your home network** (NAS, Mac, Pi)
and is LAN-only by default: this is a personal station for your house,
not a public rebroadcast. **Don't port-forward it** (the optional
public endpoint in route 3 exposes only the token-guarded SMAPI path).

## Install — option A: Docker on your NAS  ← your pick

1. Unzip this folder onto the NAS (e.g. into a `docker/catrave-sonos-radio`
   shared folder). Keep `Dockerfile`, `docker-compose.yml`,
   `catrave_sonos.py` and `config.json` together (the logo is served from `sonos-assets/service-logo.svg`; a `logo.png` beside the script takes precedence if present).
2. Start it, whichever way your NAS works:
   - **SSH / terminal (easiest):** `cd` into the folder, then
     `./install-nas.sh` — it builds, starts, health-checks the set
     count, and prints the Sonos routes with the NAS IP filled in. (Manual equivalent: `docker compose up -d --build`)
   - **Synology:** Container Manager → Project → Create → point it at the
     folder / upload the `docker-compose.yml` → Build & start.
   - **QNAP:** Container Station → Applications → Create → paste the
     contents of `docker-compose.yml` (the build files must be in the
     same folder the application uses).
3. Check it's alive: open `http://<NAS-IP>:8765/` — you should see the
   status page and the matching-set count (expect **233** with the
   current filter). First build takes a few minutes (it installs
   ffmpeg + yt-dlp in the image); first catalogue fetch may take a
   minute after that.
4. Reserve a fixed IP for the NAS in your router if it doesn't have one,
   so the Sonos endpoint never changes. The container restarts itself
   after NAS reboots (`restart: unless-stopped`).

Useful commands: `docker logs -f catrave-sonos`,
`docker compose restart`, and to update yt-dlp (do this if sets start
failing, or every month or two): `docker compose build --pull && docker compose up -d`.

## Install — option B: Mac (e.g. Mac Studio)

1. Unzip this folder somewhere permanent, e.g. `~/catrave-sonos-radio`.
2. In Terminal:
   ```bash
   cd ~/catrave-sonos-radio
   ./install-macos.sh
   ```
   This installs `ffmpeg` + `yt-dlp` via Homebrew, fetches the catalogue,
   and registers a LaunchAgent so the station runs at login and restarts
   on crash. If macOS asks to allow incoming connections for Python,
   click **Allow**.
3. Stop the Mac sleeping: **System Settings → Energy →** turn on
   *"Prevent automatic sleeping when the display is off"*.
4. Reserve a fixed IP for the Mac in your router (DHCP reservation) so
   the Sonos endpoint never changes.

## Get it playing on Sonos

**Quickest — TuneIn custom station:**

1. Add **TuneIn (New)** in the Sonos app, signed in with your TuneIn
   account.
2. TuneIn phone app (same account) → **Library → Custom URL** → enter
   `http://<host-IP>:8765/stream.mp3`.
3. Play it, tap the **heart** → **Favorite station** → name it
   **Cat Rave Radio**.
4. Sonos app → **Your services → TuneIn → Favorites → Cat Rave Radio**. 🎧

**Instant — direct play:** open `http://<host-IP>:8765/` and press
**Play** for a room (type a speaker IP, or list speaker IPs in
`sonos_speakers` in `config.json` so buttons appear automatically).

**Your own service provider:** see **Route 3 in `SONOS-S2.md`** —
register a sandbox integration in Sonos's developer portal with a
a public HTTPS endpoint for `/smapi/<token>` only — Tailscale Funnel
or self-hosted Caddy on your own domain, no Cloudflare — brand assets
included in `sonos-assets/`.
Only your household sees it, and the audio stays on your LAN.

(S1 systems can still use the old `customsd.htm` page with endpoint
`http://<host-IP>:8765/smapi`, Anonymous, Extended Metadata only.)

## Day-to-day

- **Status / now playing / skip:** `http://<host-IP>:8765/`
  (also `/now.json`, `/healthz`, `/playlist.m3u` for VLC etc.)
- **Skip a set:** the Skip button on the status page.
- **Change the filter:** paste a new Selector URL into `selector_url`
  in `config.json` and restart. Nothing else to change — mode, genres,
  skipped channels and the opening set all come from the URL.
- **Catalogue:** refreshed automatically every 24 hours (new sets join
  the rotation; the cache in the Docker volume makes restarts instant).

## Configuration (`config.json`)

| Key | Default | Meaning |
|---|---|---|
| `selector_url` | your link | The whole filter lives here |
| `idle_mode` | `"always"` | `"always"` = station clock runs 24/7 even with nobody listening (true radio; uses bandwidth continuously). `"on_demand"` = only plays while a Sonos/client is tuned in, starting when you press play (saves bandwidth; still appears as a live station) |
| `bitrate_kbps` | `192` | Stream bitrate |
| `port` | `8765` | HTTP port |
| `lan_only` | `true` | Refuse non-private client IPs. Keep this on |
| `stream_token` | `""` | Optional shared secret for the stream URL |
| `sonos_speakers` | `[]` | Speaker IPs for direct-play room buttons |
| `lan_base_url` | `""` | LAN stream base speakers use (needed for the sandbox route) |
| `smapi_token` | `""` | Secret path segment for a public SMAPI endpoint (sandbox route) |
| `youtube_cookies_file` | `""` | Only if YouTube bot-checks your home IP: path to a cookies.txt exported from your own browser |
| `catalogue_url` / `catalogue_file` | `""` | Override catalogue discovery if the site changes |

Bandwidth, roughly: the station pulls one YouTube audio stream
(~50–150 kbps) and serves 192 kbps to each room/group tuned in.
In `"always"` mode that's ~1–2 GB/day of download even when nobody's
listening — switch to `"on_demand"` if that matters.

## Troubleshooting

- **`customsd.htm` gives 403:** expected on current S2 firmware — use
  one of the three routes in `SONOS-S2.md`.
- **Sandbox service doesn't appear:** check your Sonos ID in the portal,
  click **Refresh → Send** in Service Configuration (saving alone
  doesn't deploy), wait up to 10 minutes, restart the Sonos app.
- **Station shows but won't play / drops:** open the status page —
  it shows the current set, listener count and last error. Check
  `~/Library/Logs/catrave-sonos.log` (Mac) or `docker logs catrave-sonos`.
- **Sets start failing:** YouTube changes things often; update yt-dlp:
  `brew upgrade yt-dlp` (Mac) or rebuild the container. A single failed
  set is skipped automatically and never retried that cycle.
- **"Sign in to confirm you're not a bot":** export cookies from your
  own browser (e.g. the "Get cookies.txt LOCALLY" extension) to a file
  on the host and set `youtube_cookies_file` to its path.
- **Wrong sets playing:** check the match count and channel list on the
  status page against the Selector site with the same URL.

## Tests

```bash
python3 -m unittest discover -s tests -v   # offline, no network/YouTube
python3 catrave_sonos.py --check           # config + tools
python3 catrave_sonos.py --refresh-catalogue
```

## Please keep it personal

The sets are other people's recordings on YouTube, and The Cat Rave
catalogue is their work. This is built for listening in your own home
on your own speakers — keep it on your LAN, don't share the stream
publicly, and consider chipping in to The Cat Rave if you enjoy it.
