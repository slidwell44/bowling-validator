# Local Hosting (Laptop + Cloudflare Tunnel)

Run the subscriber on an always-on laptop instead of Cloud Run/FastAPI
Cloud, exposed to Google Pub/Sub through a Cloudflare Tunnel, with
SQLite state on local disk. This is the latency fix for losing
first-come-first-served sub spots: nothing in the accept path is cold
anymore.

Cloud setup remains documented in [google-cloud.md](google-cloud.md);
this runbook only changes where the process runs and where state lives.
The Gmail watch, Pub/Sub topic, and OIDC identities are reused as-is.

## Architecture

```text
Gmail mailbox
    │  watch notification (historyId)
    ▼
Pub/Sub topic: gmail-inbox
    │  authenticated push (OIDC, audience = tunnel URL)
    ▼
https://bowling.riftspansystems.com/gmail-subscriber/push
    │  Cloudflare edge ── outbound-only tunnel ── cloudflared (laptop)
    ▼
uvicorn 127.0.0.1:8000 (single worker, GMAIL_LOCAL_MODE=true)
    ├─ POST /push: verify OIDC → enqueue in SQLite push_queue → 204
    └─ background worker thread
         ├─ drain queue → Gmail history list → fetch message
         │    → parse invite → warm Chromium clicks Accept
         └─ renew Gmail watch daily (replaces Cloud Scheduler)
SQLite: gmail-history.sqlite3 (WAL) — cursor, dedupe, claims, queue
```

## Why this kills the cold starts

The cloud path paid several cold costs before the Accept click:
Cloud Run container start, Neon connection wake-up, Gmail client
construction + token refresh, and a fresh Chromium launch per invite.
Local mode removes or pre-pays all of them:

- **Always-on process.** No scale-to-zero; the tunnel connection is
  already established when Pub/Sub delivers.
- **Ack-fast push.** `POST /gmail-subscriber/push` verifies the OIDC
  token, writes one row to the durable SQLite `push_queue`, and returns
  204. Processing happens in the background worker, woken immediately
  by the enqueue. Because the row is durable before the ack,
  at-least-once delivery is preserved across restarts — Pub/Sub
  redelivery is no longer the retry mechanism, the queue is (busy →
  30s, quota → 60s, other errors → exponential backoff, never dropped).
- **Warm Gmail client.** Credentials are loaded/refreshed and the API
  client built at startup.
- **Warm Chromium.** One headless browser lives on a dedicated thread
  (Playwright's sync API is thread-affine) and is pre-launched at
  startup; each invite gets a fresh browser context in the warm
  browser. If Chromium dies, the next invite relaunches it.
- **Local SQLite.** Cursor/lease/claim reads and writes are local disk
  with WAL + `busy_timeout`, not a network round trip to Neon.

What remains in the critical path: Pub/Sub delivery latency, Gmail
history/message API calls, and the DAC site round trips. See
[Further latency wins](#further-latency-wins).

## Prerequisites

- The laptop is on, awake, and online during league hours (see
  [Always-on settings](#always-on-laptop-settings)).
- `riftspansystems.com` is on Cloudflare DNS (the tunnel hostname must
  be in a Cloudflare zone). If the domain's DNS is elsewhere, move the
  zone to Cloudflare first, or use a domain that already is.
- Existing Google Cloud setup from
  [google-cloud.md](google-cloud.md): topic, push service account, and
  a local `gmail-token.json` from `uv run python -m scripts.oauth`.
- Playwright Chromium installed: `uv run playwright install chromium`.

## 1. Configure the app for local mode

Copy `.env.example` to `.env` and set at minimum:

```dotenv
GMAIL_LOCAL_MODE=true
GMAIL_PUSH_AUDIENCE=https://bowling.riftspansystems.com/gmail-subscriber/push
GMAIL_PUSH_SERVICE_ACCOUNT=gmail-push@bowling-subscriber.iam.gserviceaccount.com
# Optional: keep state outside the repo checkout
# GMAIL_SQLITE_PATH=/home/you/bowling/gmail-history.sqlite3
```

Notes:

- In local mode SQLite is the durable store, so `DATABASE_URL` is not
  required (and is ignored) even when `GMAIL_TOKEN_JSON` is set. You
  can keep using the local `gmail-token.json` file instead.
- `GMAIL_PUSH_AUDIENCE` must exactly match the audience configured on
  the Pub/Sub subscription (step 3) or every delivery 401s.

Run it (single worker, localhost only — the tunnel is the only way in):

```bash
./scripts/run-local.sh
curl http://127.0.0.1:8000/healthz   # {"status":"ok"}
```

On startup the app creates the schema, warms Gmail + Chromium, renews
the Gmail watch, and starts the worker. Watch renewal then repeats
every `GMAIL_WATCH_RENEW_INTERVAL_HOURS` (default 24h; the watch itself
lasts 7 days). The in-process timer is deliberate: it needs no
Cloud Scheduler, no extra credentials, and the startup renewal covers
a laptop that was off past the watch's expiry. The `/watch` endpoint
still exists if you ever want to trigger renewal externally.

## 2. Create the Cloudflare Tunnel

Install `cloudflared` (package manager or
<https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/>),
then:

```bash
cloudflared tunnel login
cloudflared tunnel create bowling-subscriber
cloudflared tunnel route dns bowling-subscriber bowling.riftspansystems.com
```

Copy `cloudflared/config.example.yml` to `~/.cloudflared/config.yml`,
fill in the tunnel UUID and credentials-file path printed by
`tunnel create`, then run it:

```bash
cloudflared tunnel run bowling-subscriber
curl https://bowling.riftspansystems.com/healthz   # {"status":"ok"}
```

Use a **named** tunnel (above), not a quick tunnel
(`cloudflared tunnel --url ...`): quick-tunnel hostnames change on
every restart, which would break the Pub/Sub endpoint and OIDC
audience each time.

For unattended operation, install cloudflared as a service so it
starts on boot and restarts on failure:

```bash
sudo cloudflared service install   # Linux (systemd) / macOS (launchd)
# Windows: run from an elevated prompt; installs a Windows service.
```

## 3. Point Pub/Sub at the tunnel

Update the existing subscription's push endpoint **and** token
audience to the tunnel URL:

```bash
gcloud config set project bowling-subscriber
gcloud pubsub subscriptions update gmail-inbox-push \
  --push-endpoint="https://bowling.riftspansystems.com/gmail-subscriber/push" \
  --push-auth-service-account=gmail-push@bowling-subscriber.iam.gserviceaccount.com \
  --push-auth-token-audience="https://bowling.riftspansystems.com/gmail-subscriber/push"
```

Keep `--ack-deadline` as is; with ack-fast enqueueing the ack returns
in milliseconds. Send yourself a test email with subject `Test` and
confirm the delivery is logged as queued, then processed.

## Always-on laptop settings

The whole design assumes the machine doesn't sleep through an invite.
Pick your OS:

- **Windows:** Settings → System → Power: sleep = Never (plugged in),
  hibernate off (`powercfg /hibernate off`), lid close = Do nothing
  (plugged in). Disable USB selective suspend if the NIC drops.
  Auto-start: Task Scheduler task "at log on" running
  `scripts/run-local.sh` equivalent (or a `.bat` calling uvicorn), plus
  the cloudflared service. Enable auto-login only if you're comfortable
  with the physical-access tradeoff; otherwise the app waits for you
  to log in after a reboot.
- **macOS:** `sudo pmset -c sleep 0 disksleep 0` (or System Settings →
  Battery → prevent sleep on power adapter). Lid-closed operation
  needs clamshell mode (external display/keyboard or `pmset disablesleep`
  hacks — prefer keeping the lid open). Auto-start: a LaunchAgent for
  the app; cloudflared installs a launchd service itself.
- **Linux:** mask sleep targets (`sudo systemctl mask sleep.target
  suspend.target hibernate.target hybrid-sleep.target`), set
  `HandleLidSwitch=ignore` in `/etc/systemd/logind.conf`. Run the app
  as a systemd user service with `Restart=always`; cloudflared as its
  system service.

All platforms: wired ethernet beats Wi-Fi if available; keep the
charger plugged in; disable automatic OS updates that reboot without
asking (or schedule them outside league hours); make sure the app and
cloudflared both restart after a crash/reboot, then test by rebooting
and sending a `Test` email.

## Security notes

- **OIDC verification is the auth.** Every push delivery must carry a
  Google-signed identity token for the configured audience and service
  account; that check is unchanged from cloud mode and is what makes a
  public tunnel hostname safe.
- **Cloudflare Access cannot front the push endpoint.** Pub/Sub is a
  machine caller and cannot complete Access's browser/OTP/service-token
  flow in a way Google supports for push subscriptions — putting
  Access in front would break deliveries. Don't.
- `/healthz` is unauthenticated by design and returns only
  `{"status":"ok"}`. Diagnostics (`/gmail-subscriber/health/db`,
  `/labels`) stay behind `GMAIL_ADMIN_TOKEN`.
- Optional extra obscurity: a secret path segment
  (`/gmail-subscriber/<random>/push`) would require a code change and
  buys little over OIDC verification; skip unless log noise from
  scanners bothers you. Cloudflare rate-limiting/WAF rules on the
  hostname are a better lever if that happens.
- The app binds `127.0.0.1` only. Nothing on your LAN can reach it
  directly; the tunnel is the sole ingress.
- `gmail-token.json` and `.env` stay local and uncommitted, same as
  before.

## SQLite backup

State is one file (plus `-wal`/`-shm` sidecars). Back it up with the
SQLite online backup so a copy is consistent while the app runs:

```bash
sqlite3 gmail-history.sqlite3 ".backup 'backup-$(date +%F).sqlite3'"
```

Cron/Task Scheduler that daily, keep a week. Losing the file isn't
catastrophic — re-running `scripts.watch` re-registers the watch and
resumes from now — but you'd lose the accepted-invite/date-claim
history that prevents double-accepts, so the backup is worth it.

## Cutover and rollback

Keep the cloud deployment as fallback until local has proven out over
a few real invites.

1. Deploy local mode, tunnel up, `/healthz` green through the tunnel.
2. Seed state: either start fresh (watch renewal at startup registers
   the cursor; invites already accepted in cloud are not known
   locally) or copy history by exporting `accepted_invites` /
   `invite_date_claims` from Neon into the SQLite file. Fresh is fine
   if no future-dated invite was already accepted via cloud — check
   first, because the date claim is what prevents a double-accept.
3. Update the Pub/Sub subscription to the tunnel URL (step 3 above).
   From this moment the laptop is the only consumer.
4. Verify with a `Test` email, then watch the first real invite end
   to end in the logs.
5. After a week of clean operation, scale Cloud Run to zero / delete
   the Cloud Scheduler watch job. Keep the Neon database until you're
   sure you don't want the history.

Rollback is the reverse: point the subscription endpoint + audience
back at the Cloud Run URL (and `GMAIL_PUSH_AUDIENCE` there already
matches). Do **not** run both consumers against the same subscription
long-term: the processing lease and message dedupe live in each
deployment's own database, so dual-running is only safe-ish — both
could see the same invite, and only the date claim in whichever
database records first prevents a double click. One active consumer.

If the laptop dies mid-season: Pub/Sub retries deliveries with
backoff for up to the subscription's retention (default 7 days), so
invites aren't lost immediately — but they also aren't accepted.
Rollback to cloud if the laptop will be down through league hours.

## Further latency wins

In rough order of impact:

1. **Direct HTTP accept instead of Playwright.** The biggest remaining
   cost is loading the DAC page in Chromium and clicking. Reverse-
   engineer what the Accept button actually submits (form POST /
   fetch) and replay it with a plain HTTP client, keeping Playwright
   as fallback when the direct call's response is unclear. Likely
   saves 1–3s per invite. Do this carefully: preserve the
   confirmed/unavailable/unclear outcome semantics and never follow
   the `/o/` tracking pixel.
2. **Gmail history polling during league hours.** Push delivery is
   usually seconds but occasionally lags. A 5–10s `history.list` poll
   in the worker during known invite windows (e.g. Tue/Thu afternoons)
   races the push; cursor + dedupe make the loser a no-op. Mind Gmail
   quota (the existing cooldown logic helps).
3. **Connection keep-alive.** Reuse one HTTP session for Gmail API
   calls (the googleapiclient transport already pools per client;
   make sure the warm client is the one used everywhere — it is, via
   `get_gmail_service`) and, if direct HTTP accept lands, a pooled
   client with HTTP/2 for the DAC host.
4. **Pre-warming on a schedule.** Chromium and the Gmail token are
   warmed at startup; also re-warm before league windows (e.g. a
   no-op page load + `getProfile` call at 4pm on league days) so
   nothing has idled out — token refresh, DNS, TLS sessions.
5. **Trim the message fetch.** `format=full` downloads the whole
   message; `format=metadata` + a targeted body fetch, or checking
   subject from history metadata before fetching bodies, cuts bytes
   for non-invite mail. Only matters when several messages land at
   once.
