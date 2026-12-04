# Google Cloud Setup

This runbook configures Gmail push notifications for the deployed FastAPI
application. It assumes the Google Cloud project is `bowling-subscriber` and
the application URL is:

```text
https://bowling-email-subscriber-49701902932.us-central1.run.app
```

## Local Gmail authorization

Enable the Gmail API and configure the OAuth consent screen. Set these values
in the local `.env` file:

```dotenv
GOOGLE_OAUTH_CLIENT_ID=your-client-id
GOOGLE_OAUTH_CLIENT_SECRET=your-client-secret
```

Run the OAuth helper from `bowling-email-subscriber`:

```bash
uv run python -m scripts.oauth
```

Open the printed URL and approve Gmail read access. The callback is
`http://localhost:8080/`. In a remote development container, forward port 8080
to the machine running the browser. The command saves `gmail-token.json` only
when Google returns a refresh token.

Verify the mailbox locally with:

```bash
uv run python -m scripts.labels
```

## Deployment settings

Connect the Neon PostgreSQL resource to the app using the `DATABASE_URL` secret.
The application requires PostgreSQL whenever `GMAIL_TOKEN_JSON` is configured.

Configure these application secrets and variables:

| Name | Value |
| --- | --- |
| `DATABASE_URL` | Neon PostgreSQL connection string |
| `GMAIL_TOKEN_JSON` | Complete contents of the local `gmail-token.json` |
| `GMAIL_PUBSUB_TOPIC` | `projects/bowling-subscriber/topics/gmail-inbox` |
| `GMAIL_PUSH_AUDIENCE` | `https://bowling-email-subscriber-49701902932.us-central1.run.app/gmail-subscriber/push` |
| `GMAIL_PUSH_SERVICE_ACCOUNT` | `gmail-push@bowling-subscriber.iam.gserviceaccount.com` |
| `GMAIL_WATCH_AUDIENCE` | The configured Cloud Scheduler watch endpoint audience |
| `GMAIL_WATCH_SERVICE_ACCOUNT` | `gmail-watch@bowling-subscriber.iam.gserviceaccount.com` |
| `LOGFIRE_TOKEN` | Logfire write token (enables tracing/metrics in production) |

Optionally configure `GMAIL_ADMIN_TOKEN` to protect the HTTP labels endpoint.
Do not commit or paste OAuth tokens or database URLs.

For Cloud Run, build and deploy a new image from the application directory,
preserving the service's existing environment and secrets. See
`deploy-cloud-run.sh` for the initial service setup. For FastAPI Cloud, deploy
from the application directory:

```bash
uv run fastapi login
uv run fastapi deploy
```

## Google Cloud resources

Run these commands in Google Cloud Shell:

```bash
gcloud config set project bowling-subscriber
gcloud services enable gmail.googleapis.com pubsub.googleapis.com cloudscheduler.googleapis.com

gcloud pubsub topics create gmail-inbox
gcloud pubsub topics add-iam-policy-binding gmail-inbox \
  --member=serviceAccount:gmail-api-push@system.gserviceaccount.com \
  --role=roles/pubsub.publisher

gcloud iam service-accounts create gmail-push --display-name="Gmail Pub/Sub delivery"
gcloud iam service-accounts create gmail-watch --display-name="Gmail watch renewal"

gcloud beta services identity create --service=pubsub.googleapis.com --project=bowling-subscriber
PROJECT_NUMBER=$(gcloud projects describe bowling-subscriber --format='value(projectNumber)')
gcloud iam service-accounts add-iam-policy-binding \
  gmail-push@bowling-subscriber.iam.gserviceaccount.com \
  --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-pubsub.iam.gserviceaccount.com" \
  --role=roles/iam.serviceAccountTokenCreator
```

The deploying account needs permission to create resources and
`iam.serviceAccounts.actAs` on both service accounts. No service-account key
file is required.

Create the authenticated Pub/Sub push subscription:

```bash
APP_URL=https://bowling-email-subscriber-49701902932.us-central1.run.app

gcloud pubsub subscriptions create gmail-inbox-push \
  --topic=gmail-inbox \
  --push-endpoint="${APP_URL}/gmail-subscriber/push" \
  --push-auth-service-account=gmail-push@bowling-subscriber.iam.gserviceaccount.com \
  --push-auth-token-audience="${APP_URL}/gmail-subscriber/push" \
  --ack-deadline=120
```

Keep Pub/Sub's default wrapped JSON payload. The API validates the signed
identity token, audience, and service account before reading Gmail.

Create and run the daily watch-renewal job:

```bash
gcloud scheduler jobs create http gmail-watch-renew \
  --location=us-central1 \
  --schedule="0 6 * * *" \
  --time-zone=Etc/UTC \
  --uri="${APP_URL}/gmail-subscriber/watch" \
  --http-method=POST \
  --oidc-service-account-email=gmail-watch@bowling-subscriber.iam.gserviceaccount.com \
  --oidc-token-audience="${APP_URL}/gmail-subscriber/watch" \
  --attempt-deadline=180s

gcloud scheduler jobs run gmail-watch-renew --location=us-central1
```

The watch endpoint should return HTTP 200 with a `historyId` and expiration.
Register the watch on the deployed endpoint so its cursor is stored in Neon.

The application creates these tables automatically in the configured database:

- `mailbox` stores the Gmail history cursor for the watched mailbox.
- `history_sync_checkpoints` stores the current history start ID and next-page
  token so a quota retry resumes at the page that failed instead of rereading
  earlier pages.
- `mailbox_processing_leases` coordinates push processing across app replicas.
  It also holds a short cooldown after Gmail quota exhaustion, so retries do not
  immediately issue another Gmail request from a different replica.
- `accepted_invites` records confirmed acceptances by message ID. Existing
  duplicate dates and pending records from older deployments remain intact.
- `invite_date_claims` atomically reserves each new date before a browser
  attempt; a claim without a confirmed acceptance requires manual review.
- `processed_messages` stores each relevant substitute-bowler
  request, including its Gmail message ID, mailbox, subject, body, history ID,
  and processing timestamp. The message ID is unique, so Pub/Sub retries do
  not create duplicate history rows or duplicate body output. Messages whose
  subject does not match a substitute-bowler request are never written to the
  database, which keeps Neon compute and storage usage minimal.

You can inspect the history from Neon SQL Editor:

```sql
SELECT message_id, mailbox_email, subject, body, processed_at
FROM processed_messages
ORDER BY processed_at DESC;
```

Review recorded acceptances and older pending records:

```sql
SELECT event_date, message_id, status, accepted_at
FROM accepted_invites
ORDER BY event_date DESC;
```

Review current date claims and their confirmation status:

```sql
SELECT c.event_date, c.message_id, a.status
FROM invite_date_claims c
LEFT JOIN accepted_invites a ON a.message_id = c.message_id
ORDER BY c.event_date DESC;
```

## Behavior and recovery

The watch observes new `INBOX` messages. The application logs the body when the
`Subject` header is exactly `Test` or contains `Substitute bowler request`,
case-insensitively. It prefers plain text and falls back to HTML source.
Pub/Sub notifications contain mailbox history, not the email subject, so
Pub/Sub filters cannot filter by subject or body.

HTTP 204 acknowledges a notification. Gmail quota exhaustion returns HTTP 503
with `Retry-After: 60`, allowing Pub/Sub to back off and retry. Only one replica
processes a mailbox at a time; quota errors place that mailbox in a 60-second
database-backed cooldown. Already-processed requests are skipped during retries
(their message ID already exists in `processed_messages`), unrelated mail leaves
no database rows, and PostgreSQL cursor updates cannot move backward. PostgreSQL
preserves the cursor across deployments.

DAC invite automation requires Playwright Chromium in the deployed runtime. The
notification handler only clicks Accept; it never follows the open-tracking
pixel or clicks Decline. A separate `decline_invite` helper is available for an
explicit test and is not used during normal notification processing.
The application does not consult Google Calendar. A date already present in
`accepted_invites` (including an older pending row) is skipped. Otherwise, a
database-backed date claim and the processed message are saved atomically before
the browser attempt, preventing concurrent clicks for the same date. An
unconfirmed attempt retains its claim and is not automatically clicked again;
review the DAC portal before taking any manual recovery action.
Messages recorded by earlier versions remain recorded and are not automatically
replayed by this change; check any missed or unconfirmed invite directly in DAC.

If Gmail history expires, reset the cursor intentionally with matching cloud
credentials:

```bash
uv run python -m scripts.watch --reset-history
```

Reauthorize locally and replace `GMAIL_TOKEN_JSON` if the OAuth refresh token
expires. Existing tokens that also grant Calendar access remain usable.

## References

- [Gmail push notifications](https://developers.google.com/workspace/gmail/api/guides/push)
- [Pub/Sub authenticated push](https://docs.cloud.google.com/pubsub/docs/authenticate-push-subscriptions)
- [Cloud Scheduler authentication](https://docs.cloud.google.com/scheduler/docs/http-target-auth)
- [FastAPI Cloud integrations](https://fastapicloud.com/docs/integrations/third-party-integrations/)
