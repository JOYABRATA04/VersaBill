# Minty

For the current build, staging verification, backup and rollback instructions, see [Production release operations](deploy/OPERATIONS.md).

## Security and billing rollout

1. Set explicit allowed hosts with `DJANGO_ALLOWED_HOSTS`, set `DJANGO_DEBUG=False`, and use HTTPS with secure session and CSRF cookies. Configure `DJANGO_TRUST_PROXY_HTTPS_HEADER` only if the trusted edge strips incoming forwarded headers and sets the HTTPS header itself. For per-client OTP limits behind a proxy, set `DJANGO_TRUSTED_CLIENT_IP_PROXIES` to the exact proxy addresses and have those proxies overwrite `X-Real-IP`. Set `SECURE_HSTS_SECONDS` after checking HTTPS. Enable `SECURE_HSTS_INCLUDE_SUBDOMAINS` and `SECURE_HSTS_PRELOAD` only after validating the domain-wide effects.
2. Provide a private shared `REDIS_URL`, MySQL, a dedicated Django secret, and the existing field-encryption key through the deployment secret store. Configure the platform admin on a separate host with `DJANGO_ADMIN_HOST` and `DJANGO_ADMIN_PROXY_TOKEN`. The gateway must require MFA and strip or overwrite the incoming `X-VersaBill-Admin-Proxy-Token` header before forwarding an authenticated request. Include the admin hostname in the allowed hosts. The public application host returns 404 for platform admin.
3. Back up the database and verify a restore in an isolated environment. Install `requirements.txt`, run `python manage.py check --deploy`, `python manage.py migrate --plan`, `python manage.py migrate`, and `python manage.py collectstatic --noinput`. Check UPI, receipt printing, CSRF, OTP, role assignment, outlet switching, and historic data in staging. Review outlet assignments for Managers before release. Managers now need an explicit active assignment at each outlet and finance access is independently permissioned.
4. Process staff invitations from the tenant’s Users page. Share the organisation ID with the invited staff member so they can verify their email in Staff sign-in within the invitation window. Sensitive changes require authenticator verification. Signed-in workspace session expiry is configurable.
5. Run the test suite against staging-equivalent MySQL and test real OTP concurrency against a private Redis instance. Use `VERSABILL_TIMING_LOG_ALL=True` during load tests for structured app and SQL timings. Sample MySQL lock waits separately. Measure the browser’s `versabill.cart_quote` and `versabill.checkout` entries under representative peak load. The initial targets are p95 under 500 ms for cart quotes and under 1 second from counter checkout submit to receipt-ready. Measure external payment settlement separately from the time spent recording a confirmed sale.

### Electronic tenders

Cash can be recorded immediately after the cashier confirms receipt. An electronic tender becomes selectable in POS only when its payment method is active and bound to a trusted payment adapter. The adapter must validate the chosen provider’s real merchant, event signature, final settlement status, order, amount, and currency before forwarding anything to Minty. The signing key belongs only to that adapter and the Minty backend.

Supply `VERSABILL_PAYMENT_MERCHANTS` as a JSON object keyed by a stable lowercase merchant identifier. Each entry has a numeric `organisation` database ID, a list of numeric `payment_types` IDs, and a unique high-entropy `secret` of at least 32 characters. Assign each payment method to one merchant binding. All three identifiers can be reconciled from the merchant configuration and the payment and outlet records in the administrative environment.

The adapter sends a JSON POST to `/main/payments/settlement/<merchant>/`. It includes the Unix time in seconds in `X-VersaBill-Timestamp` and the lowercase hexadecimal HMAC-SHA256 signature in `X-VersaBill-Signature`. Sign the merchant identifier, a period, the timestamp, a period, and the exact request bytes. Use a fresh timestamp and recompute the signature for a retry. The receiver accepts a five-minute timestamp window.

| Field | Meaning |
| --- | --- |
| `status` | `settled` for a final payment or `refunded` for a confirmed refund |
| `reference` | Stable provider reference for this payment or refund |
| `original_reference` | Provider reference of the original payment on a refund event |
| `order_id` | Minty checkout UUID, shown at the till |
| `outlet_id` and `payment_type_id` | Numeric Minty database identifiers |
| `amount` | Positive decimal string with exactly two decimal places |
| `currency` | Three uppercase letters |

A successful new event returns 201 and an identical repeat returns 200. Conflicting data returns 409. If the original settlement for a refund has not arrived, retry after that settlement succeeds. The payment register shows recent unmatched settlements and refunds attached to verified payments. Refund execution stays with the provider. Invoice snapshots remain historical, and the finance register marks earlier electronic payments as legacy unverified.

Keep the application-facing adapter behind the trusted provider integration. Confirm signing key handling, replay behavior, late delivery, and reconciliation with a real sandbox merchant before switching on an electronic method. The structured `main.audit` logs cover completed sales, cash records, provider confirmations and refunds, role changes, invitations, and payment method changes. Send them to a retained log destination with restricted access during deployment.

## Historical Phase 1 POS foundation notes

Development build. Back up database and source; install all files together on a development branch.

Copy `main/models.py`, `main/admin.py`, `main/pos.py` and `main/test_pos_foundation.py` into existing `main/`. Merge the `main/services/` directory (do not delete unrelated existing files). Replace the existing POS template with `frontend/pos.html` and existing POS static script with `frontend/pos.js` at their current project paths. Your header/footer must already load pos.js as before. No URL or view changes required. Keep coupon_management.py, item_management.py, access_control.py, app.js and global.css unchanged.

From the directory containing manage.py in your activated virtualenv:

    python manage.py check
    python manage.py makemigrations main
    python manage.py migrate --plan
    python manage.py migrate
    python manage.py test main.test_pos_foundation
    python manage.py runserver

Inspect generated migration before applying: expect eight new models and their constraints/indexes, not deletes or renames. Resolve unexpected existing pending model changes separately. No migration number guessed.

Test in browser: reload POS after copying JS; select item, change quantity; verify quote. For restaurant, switch takeaway and confirm packaging charge; switch back to walk-in. Try valid ordinary coupon with customer reference. Switch outlet in another tab and request a quote from the old tab: should get 409. Verify outlet override and disabled items. GST mode requires an active regular GST registration assigned to the outlet; no GST settings defaults to non-GST preview. Composition and non-INR GST blocked pending dedicated support. Non-INR coupons blocked. If no POS settings exist, restaurant/cafe/food category substring enables restaurant modes; otherwise only Walk-in. Admin settings override these defaults. Packaging follows item's tax treatment and price mode, coupon excludes packaging; confirm with tax professional before live billing. Tax components GST vs cess are separated; CGST/SGST/IGST/place-of-supply, invoice issuance and tax compliance validation remain future work.

No sale is finalized in this release; payment modal preview only, payment recording disabled. Hold remains in-memory, not persistent. Customer and order schema are not exposed via writes. First-order coupon deliberately fails closed pending history/customer integration; existing coupon customer reference handling is unchanged. Fractional quantities supported by backend only; current UI +/- is integer based. SKU/barcode deferred. Item management's preview calculation is not yet migrated to the shared service. Model clean() checks are not automatic on ORM save; future write services must enforce them under transaction. Idempotency and invoice sequence schema do not themselves implement checkout or sequence allocation. Existing GST admin tax-rate closing workflow still needs work.

Verification here: Python AST syntax, Node syntax, isolated pure calculation assertions. Django not installed in this environment; no Django system checks, migration, MySQL or browser tests executed. Test file provided for local run.

### Platform emails

In Django admin, open **Platform settings** and edit the settings row. Both emails are enabled by default. You can turn either email off and edit its subject and body. The admin form lists the available placeholders for each email.

- The plan reminder uses the organisation contact email. The worker checks from noon in Django's configured time zone and sends reminders for current plans or trials expiring three local calendar days later.
- New organisations queue a welcome email when the feature is enabled. Signup uses the organisation contact email or falls back to the owner's verified sign-in email. Organisations created through Django admin use the organisation contact email. Existing organisations are unaffected by the migration.

Apply the migrations, then start the worker.

```bash
python manage.py migrate
python manage.py run_platform_email_worker
```

For local development, keep the worker running in a second terminal beside `runserver`. On a deployed host, run it as a long-lived process with automatic restart. The worker wakes on committed mail jobs and settings changes via Redis. It also manages the noon schedule, retries and periodic recovery checks. Without Redis it checks once a minute. Remove any earlier cron entry for the plan reminder once the worker is running.

For a one-cycle check, use `python manage.py run_platform_email_worker --once`. This can send eligible emails. To preview reminder candidates without sending, use `python manage.py send_plan_expiry_reminders --dry-run`.

Pending emails remain eligible for retry if SMTP fails. A process failure after SMTP accepts a message and before the database transaction commits may cause a duplicate on retry.
# Minty
