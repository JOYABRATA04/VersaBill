# Minty production release operations

## Release and verification

1. Use a clean Git checkout. Run `python deploy/package_source.py --output /private/scratch/minty-source.zip`. This exports tracked source, omits known data and credential paths, and screens text for common credential formats. Scan history and the final archive with your approved scanner. Treat matches as confidential. The built-in scanner is a preflight and cannot identify arbitrary secrets or PII embedded in a source asset.
2. For the GitHub-to-Railway workflow, build the same reviewed Git revision for the web and worker services with Railpack. Keep the Railway source root free of a root-level Dockerfile when using Railpack. In web service settings, set start to `sh deploy/web.sh`, pre-deploy to `sh deploy/release.sh`, and the health check to `/readyz/`. The worker start remains `python manage.py run_platform_email_worker`. Run schema migrations through web pre-deploy only. For this revision, start the updated worker after the web release has applied migration 0045. Save the Git revision and previous successful deployment. For a container deployment, use a common image artifact for web and worker, with the same commands and a separate single release step. [Railway deployment configuration](https://docs.railway.com/deployments/reference) · [Railway pre-deploy command](https://docs.railway.com/deployments/pre-deploy-command)
3. Configure Railway web deployment healthcheck `/readyz/` and allow its documented probe host in `DJANGO_ALLOWED_HOSTS`. Check `/healthz/` for process liveness and `/authz/` for OTP storage. Monitor all three externally after deploy. Deep health endpoints reveal only a boolean and never show a dependency target or credential. [Railway healthcheck documentation](https://docs.railway.com/deployments/healthchecks)
4. Bind HTTPS and trusted forwarding headers at the edge. Share the same Django signing key and database-backed sessions across replicas. Give all replicas access to the same Redis namespace and private media bucket. Keep the platform admin on the already approved hostname and proxy path and keep that proxy token out of logs. Confirm an untrusted inbound forwarded header cannot override the edge's client, scheme or admin trust boundary.
5. Restore a sanitized backup to isolated staging, take a fresh snapshot, and apply pending migrations through 0045. Migration 0045 adds three indexes for mail deadlines, organisation welcome jobs and subscription end dates. Measure index build time, lock waits and available disk space before rollout. Verify existing orders, refund records, invoice numbers, roles and printer settings. Use `python manage.py migrate --plan` and capture the schema before and after. Record the deployed dependency versions and the target MySQL engine, grants, TLS and timeouts.
6. Run `python manage.py test main public` with staging-equivalent MySQL and a dedicated test DB user permitted to create a test schema. Point `MINTY_TEST_REDIS_URL` only at a disposable, private Redis instance to enable Redis integration cases. Use sanitized provider test credentials if live delivery is part of the staging test. Run the local Chromium smoke separately using the bootstrap command below.
7. On two web replicas, open a staff session and complete a synthetic sale while replacing or stopping one replica. Confirm the same session survives, the receipt and media remain retrievable, queues recover, and exactly one sale and invoice are recorded. Repeat with cache unavailability and a temporary database dependency outage. Use health, queue, database lock, web process CPU/RAM, provider and metric logs to locate delays. Separate load-balancer, app/SQL, provider, inbox and printer timing.
8. Keep `MINTY_CSP_REPORT_ONLY=True` in staging initially and review console violations in Auth, POS, Admin, invoices and receipts. Enable enforcing directives only after compatibility changes and browser verification. Use the pinned local chart, Bootstrap, font and icon assets to validate dependency failures.

DigitalOcean App Platform can use the same Dockerfile, separate web and worker components, an isolated migration job and HTTP health check. For Droplets, use the same commands in supervisor/systemd behind a trusted HTTPS load balancer. Use DigitalOcean Spaces with a private S3-compatible endpoint. Verify presigned reads, driver TLS, rolling shutdown and network policies on the target provider. [App Platform health checks](https://docs.digitalocean.com/products/app-platform/how-to/manage-health-checks/) · [Spaces S3 compatibility](https://docs.digitalocean.com/products/spaces/reference/s3-compatibility/)

## Environment changes

| Setting | Purpose |
|---|---|
| `MINTY_DB_CONNECT_TIMEOUT`, `MINTY_DB_READ_TIMEOUT`, `MINTY_DB_WRITE_TIMEOUT` | Default 5, 20 and 20 seconds. Align with tested route, DB, proxy and Gunicorn budgets. |
| `MINTY_DB_SSL_CA` | Mounted CA path for MySQL hostname verification when using supported client/server settings. Test with the actual connector and database before deploy. |
| `VB_DB_LOCK_WAIT_SECONDS`, `DJANGO_DB_CONN_MAX_AGE` | Existing lock and persistence settings. Test the chosen session budget and DB capacity at steady state and during rollout overlap. |
| `SECURITY_REDIS_URL` | Optional dedicated Redis endpoint for OTP, authenticator and contact limits. It falls back to `REDIS_URL` when omitted. Security keys use a dedicated namespace. In-flight legacy codes expire after the cutover. Monitor `/authz/`. |
| `MINTY_CACHE_NAMESPACE` | Give each environment a distinct namespace, with the same value across replicas of that environment. Prefer a distinct security Redis instance if independent eviction and capacity are required. |
| `MINTY_EXPORT_SLOTS` | Default two concurrent CSV exports across the environment and one per organisation. Set below shared web-thread capacity and validate with mixed load. |
| `MINTY_PLATFORM_BREVO_API_KEY`, `MINTY_PLATFORM_FROM_EMAIL`, `MINTY_PLATFORM_MAIL_TIMEOUT` | Optional separate provider account and sender for background mail. Separate credentials associated with the same provider quota still share that quota. Verify actual OTP and worker traffic separation in staging. |
| `MINTY_FINGERPRINT_STATIC` | Defaults on for production and off for debug. Production builds require `collectstatic` with the release settings. |
| `MINTY_WEB_WORKERS`, `MINTY_WEB_THREADS`, `MINTY_WEB_TIMEOUT`, `MINTY_GRACEFUL_TIMEOUT` | Defaults 1, 4, 30 and 25. The first two settings control ASGI processes and simultaneous Django HTTP requests per process. A request waiting over two seconds for a slot receives HTTP 503. Checkout retries must keep their original order ID and payload. |
| `MINTY_CSP_REPORT_ONLY` | Optional browser-console reporting without blocking content. |
| Existing database, secret, hosts, HTTPS, media, provider and session settings | Preserve current values through the platform secret store, subject to credential containment. Verify production media points to the shared bucket. |

## Small Railway test deployment

Use one web replica with one ASGI worker and one separate mail process. Remove any earlier two-worker start override when switching to `sh deploy/web.sh`. The ASGI entry point disables persistent Django connections. Live event streams bypass the four Django request slots and require no MySQL connection. Each session can open up to six streams per worker. Disable proxy buffering for `/main/live/` and allow the 25-second keepalive.

Use the same `REDIS_URL` and `MINTY_CACHE_NAMESPACE` on both services. If you set `MINTY_LIVE_REDIS_URL`, match it on both. The worker closes MySQL connections before waiting on Redis. A five-minute rescan recovers missed signals. A pending retry, activation or local noon can wake it earlier. Without blocking Redis support it falls back to checks at most 60 seconds apart. Check the worker log for timed recovery. OTP sign-in stays synchronous.

Budget four active web connections per replica plus the mail connection, rollout overlap, migrations and admin headroom. Verify the actual peak against `Threads_connected`, `Threads_running` and `Max_used_connections` before changing concurrency. Compare peak RSS, InnoDB physical reads, query plans and lock waits under the same data volume. Tune server buffer sizes separately using measured headroom. This patch does not alter MySQL server parameters.

To roll back, restore the previous revision and its service commands. The added indexes are compatible with the previous app. To remove only these indexes, run `python manage.py migrate main 0044` with the new code still installed after checking the rollback plan and confirming 0045 is the latest applied migration.

## Local verification and staging measurement

```sh
python -m pip install -r requirements.txt
python manage.py test main public --settings=deploy.local_settings
python manage.py makemigrations --check --dry-run --settings=deploy.local_settings
export MINTY_SYNTHETIC_ROOT="$(mktemp -d)"
minty_fixture_key="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export DJANGO_SECRET_KEY=$minty_fixture_key
PYTHONPATH="$PWD" python deploy/benchmark.py --samples 30 --browser-session-file "$MINTY_SYNTHETIC_ROOT/session"
python manage.py runserver 127.0.0.1:8765 --settings=deploy.local_settings --noreload
```

Run Chromium in another shell with the synthetic session filepath set as `MINTY_SMOKE_SESSION_FILE` and Playwright available to Node. Run `node deploy/browser_smoke.cjs`. Use the same benchmark script and two fresh fixture roots for before/after comparisons. To run the baseline, put the extracted audited source before the candidate checkout in `PYTHONPATH`. Staging must use MySQL lock waits, representative data volume and authorised load fixtures. Use 30 minutes steady state, a concentrated same-outlet burst, a two-hour soak, and a mixed reports/export workload. Compare percentiles, connection peak, resource use, read plans, errors, replays and correctness after each run. Keep electronic payments, real emails and hardware out of load fixtures. Measure actual browser Web Vitals on real device/connection profiles.

### Isolated staging load verification

Install k6 on the load generator. Seed test-only accounts in the intended outlet mix and create a mode-0600 JSON fixture file outside the checkout. Each array entry contains a synthetic `sessionid`, `outlet_id`, `item_id`, `cash_method_id`, and `cash_name`. Use one independently authenticated synthetic session per VU for a realistic run. The workload rotates through the list if fewer sessions are supplied. Use Cash with a synthetic catalogue and isolated database for write runs. Save the initial completed-order and invoice counts before each run.

```sh
export MINTY_LOAD_ORIGIN='https://your-authorized-staging.example'
export MINTY_LOAD_FIXTURES='/absolute/path/to/private/synthetic-sessions.json'
export MINTY_LOAD_ISOLATED=yes
for vus in 50 100 250 500 1000; do
  MINTY_LOAD_VUS="$vus" MINTY_LOAD_DURATION=3m \
    k6 run --summary-export="minty-staging-read-$vus.json" deploy/staging/minty_load.js || break
done
```

Once the read run meets capacity and error budgets, run the same steps with `MINTY_LOAD_WRITES=yes` in the dedicated write fixture. The write workload records completed Cash sales and exact replays. Compare successful first checkouts with the increase in modern completed orders and invoices, and then run `python manage.py verify_minty_restore --expect-database STAGING_SCHEMA` to check payment totals and invoice ownership. Record host CPU, RSS, worker slots, DB connections, Redis latency and MySQL lock waits from the staging services while the test runs. Repeat with concentrated single-outlet traffic and distributed outlet traffic in separate runs. Use the same levels and phases to compare releases. [Grafana k6 constant VU workload](https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-vus/)

To estimate connection headroom and cost, pass measured resource usage to `python deploy/resource_budget.py --help`. Use web replicas × workers × DB-using threads plus deployment overlap, workers and reserved capacity. Check p50/p95/p99, DB locks, resource usage, active/blocked export slots, OTP provider timing, media failures, and `EmailDelivery` state. Confirm plan allowances and external-service charges separately. [Railway resource pricing](https://docs.railway.com/pricing/plans) · [Railway bucket pricing](https://docs.railway.com/storage-buckets/billing)

## Backup, restore and rollback

- Store credentials in private client option files and a scoped AWS CLI profile. Point `deploy/backup_restore.sh backup` at a new protected directory. The script requires MySQL client tools and GNU utilities. It hashes the dump and downloaded media. Store the directory in encrypted access-controlled storage and record the snapshot time. Coordinate mutating media operations or take a separately versioned media snapshot when a consistent DB/media point is required.
- Rehearse `deploy/backup_restore.sh restore-drill` only against a different MySQL server and an empty schema and media bucket. The script checks server identity, empty targets, and archive integrity. Use `python manage.py verify_minty_restore --expect-database RESTORE_SCHEMA` against the restored environment. Compare expected order totals, object counts, and sample receipts with the backup baseline. This command inspects modern checkout payment totals, invoices, tenant links, and logo references. Record start and completion times and measured RPO/RTO.
- Rollback uses the prior image and matching process configuration. Drain the affected release before repointing traffic. Migrations 0038 and 0039 are additive. Leave their tables in place during an application rollback so print and email history remains available. Pause background delivery while switching between pre-ledger and new worker code and reconcile queued work before restarting. Reverse schema only as a separately planned migration in staging after retaining the audit data. Recheck invoices, sessions, Redis probes and media after rollback.
- `EmailDelivery` records terminal failures and uncertain acceptance in the super-admin interface. Verify provider acceptance before manually requeueing a failed or uncertain job. `ReceiptDispatch` tracks authorization and client-reported dispatch, which does not confirm paper output. Follow the outlet reprint rule and verify uncertain attempts at the counter before retrying.
