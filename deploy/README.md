# AP Queue Worker — Deployment

A single Python process that polls Gmail for the `ap-queue` label and runs each
message through the AP_Emails pipeline. Runs under `supervisord` so it auto-
restarts on crash and boots with the server.

## One-time Gmail setup

Done in the Gmail UI by an admin of `ap@primedumpster.com`:

1. **Create three labels** (Settings -> Labels -> Create new):
   - `ap-queue`     (incoming work)
   - `ap-processed` (we wrote an AP_Emails record)
   - `ap-failed`    (the pipeline errored; human review needed)

   The worker will auto-create any missing labels on first boot, but it's
   cleaner to create them in the UI first so you can confirm color/visibility.

2. **Create a filter** that routes new mail into the queue:
   - Settings -> Filters and Blocked Addresses -> Create a new filter
   - To: `ap@primedumpster.com`
   - "Create filter" -> check "Apply label: ap-queue"
   - Don't tick "Also apply to matching conversations" (skip the legacy backlog).

The Gmail query inside the worker already filters with `after:2026/06/01`, so
nothing older than the cutover gets pulled in even if you do apply the filter
retroactively.

## Server install (Cloudways / generic Linux)

Assumes the project is at `/home/master/applications/<app>/public_html` —
substitute your actual path as `APP_ROOT`.

```bash
# 1. Upload the project zip + extract
cd /home/master/applications/<app>/public_html
unzip primedumpsters_email.zip

# 2. Build the venv (once)
python3.12 -m venv primedump-env
primedump-env/bin/pip install -r requirements.txt

# 3. Drop credentials
mkdir -p credentials
# Upload credentials/google_token.json (Gmail refresh token, scope gmail.modify+send)
# Upload .env with: ZOHO_*, OPENAI_PARSE_MODEL=gpt-5.5, OPENAI_PARSE_TIMEOUT=180
# (OPENAI_API_KEY can be left as sk-... -- src/secrets.py pulls the real key
#  from the Zoho Function on first call.)

# 4. Build the vendor index (so the matcher works from the start)
primedump-env/bin/python scripts/build_vendor_index.py
# Schedule this nightly via cron -- see "Cron jobs" below.

# 5. Smoke-test the worker (single cycle, no supervisord yet)
primedump-env/bin/python scripts/queue_worker.py --once

# 6. Install supervisord process
APP_ROOT="$(pwd)"
sudo sed "s|APP_ROOT|$APP_ROOT|g" deploy/supervisord.conf \
  | sudo tee /etc/supervisor/conf.d/ap-worker.conf
sudo supervisorctl reread
sudo supervisorctl update
sudo supervisorctl start ap-worker

# 7. Verify
sudo supervisorctl status ap-worker
sudo tail -f /var/log/ap-worker.log
```

## Cron jobs

The only background task outside the worker is the nightly vendor index
rebuild. Add to `crontab -e`:

```
# rebuild Zoho Vendor index every night at 03:15
15 3 * * * /home/master/applications/<app>/public_html/primedump-env/bin/python \
  /home/master/applications/<app>/public_html/scripts/build_vendor_index.py \
  >> /var/log/vendor-index.log 2>&1
```

## Operational notes

- **Single worker**: don't bump `numprocs` -- two workers would race on the
  same labeled messages. The worker is fast enough for AP volume.
- **Re-process a message**: open it in Gmail, remove `ap-processed` / `ap-failed`,
  re-add `ap-queue`. The hash-fingerprint check on the next cycle will detect
  that the AP_Emails record already exists and skip duplicate creation while
  still relabeling.
- **Dead-letter**: messages in `ap-failed` need human review. Once fixed,
  re-label as `ap-queue` to retry.
- **Logs**: `/var/log/ap-worker.log` (worker) and `/var/log/vendor-index.log`
  (cron). Both rotate at 10MB x 5.
- **Start-date floor**: hard-coded to `2026/06/01` in `scripts/queue_worker.py`;
  bump it after a couple of clean weeks if you want.

## Files that ship

```
scripts/queue_worker.py       # the worker
scripts/build_vendor_index.py # nightly cron task
src/*.py                      # the pipeline (unchanged)
deploy/supervisord.conf       # systemd-style process definition
deploy/README.md              # this file
requirements.txt              # pip deps
.env                          # secrets (NOT checked into git)
credentials/google_token.json # Gmail refresh token (NOT checked into git)
```
