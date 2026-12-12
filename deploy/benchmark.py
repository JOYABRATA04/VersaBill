"""Seed a fresh isolated SQLite database and profile normal Minty routes."""
import argparse
import json
import os
import resource
import sys
from pathlib import Path
from statistics import median
from time import perf_counter, process_time
from uuid import uuid4

import django


def run(samples, browser_session):
    from datetime import timedelta
    from io import StringIO
    from types import SimpleNamespace
    from decimal import Decimal

    from django.conf import settings
    from django.core.management import call_command
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext, override_settings
    from django.urls import reverse
    from django.utils import timezone

    from main import models

    if connection.vendor != "sqlite" or settings.SETTINGS_MODULE != "deploy.local_settings":
        raise SystemExit("The synthetic benchmark requires deploy.local_settings and SQLite.")
    if Path(connection.settings_dict["NAME"]).exists():
        raise SystemExit("Use a fresh, isolated MINTY_SYNTHETIC_ROOT directory.")
    call_command("migrate", interactive=False, verbosity=0)
    org = models.OrganisationMaster.objects.create(name="Synthetic restaurant", business_category="Restaurant")
    outlet = models.OutletMaster.objects.create(organisation=org, name="Counter")
    role = models.RoleMaster.objects.create(organisation=org, name="Owner", code="owner")
    for code in ("dashboard.view", "inventory.view", "products.view", "pos.use", "orders.view",
                 "kitchen.update", "customers.view", "reports.view", "finance.view"):
        perm, _ = models.PermissionMaster.objects.get_or_create(
            code=code, defaults={"name": code, "module": "Synthetic"},
        )
        role.permissions.add(perm)
    user = models.UserMaster.objects.create_user(username="synthetic", login_email="counter@example.test")
    member = models.OrganisationMembershipMaster.objects.create(organisation=org, user=user, role=role)
    models.SubscriptionMaster.objects.create(organisation=org, ends_at=timezone.now() + timedelta(days=14))
    category = models.MenuCategoryMaster.objects.create(organisation=org, name="Menu")
    products = [
        models.MenuItemMaster.objects.create(organisation=org, category=category, name=f"Menu item {i:02}",
                                            selling_price=Decimal("125.00"))
        for i in range(48)
    ]
    method = models.OrganisationPaymentTypeMaster.objects.create(organisation=org, name="Cash", category="cash")
    for index in range(26):
        order = models.OrderMaster.objects.create(
            organisation=org, outlet=outlet, created_by=user, mode="takeaway", status="held",
            note="Example kitchen note", total=125, business_date=timezone.localdate(), order_number=100 + index,
        )
        ticket = models.KitchenTicketMaster.objects.create(
            order=order, number=1, note=order.note, status="new" if index < 21 else "preparing",
        )
        models.KitchenTicketItemMaster.objects.bulk_create([
            models.KitchenTicketItemMaster(ticket=ticket, item=item, item_name=item.name, quantity=1)
            for item in products[:3]
        ])

    models.OrderSequenceMaster.objects.create(
        outlet=outlet, business_date=timezone.localdate(), last_number=125,
    )
    client = Client()
    client.force_login(user)
    session = client.session
    session.update({"active_membership_id": member.pk, "active_outlet_id": outlet.pk})
    session.save()
    if browser_session:
        with open(browser_session, "x", opener=lambda file, flags: os.open(file, flags, 0o600)) as output:
            output.write(session.session_key)

    def get(name, query=None):
        return client.get(reverse(f"main:{name}"), query or {})

    def post(name, data):
        return client.post(reverse(f"main:{name}"), data, content_type="application/json")

    def sale_cart():
        return {
            "outlet_id": str(outlet.pk), "id": str(uuid4()), "mode": "walk_in", "status": "draft",
            "items": [{"id": item.pk, "quantity": 1} for item in products[:3]],
        }

    def payload_for_checkout(cart):
        quote = post("pos_quote", cart).json()
        return {
            **cart, "confirmed": True, "quote_fingerprint": quote["quote_fingerprint"],
            "payments": [{"method_id": str(method.pk), "name": "Cash", "category": "cash",
                          "amount": quote["total"], "received": quote["total"]}],
        }

    def profile(label, operation, *, prepare=lambda: None, status=200):
        counts = []
        durations = []
        sizes = []
        sql_durations = []
        txn_durations = []
        cpu_durations = []

        def measure_sql(execute, sql, params, many, context):
            started = perf_counter()
            try:
                return execute(sql, params, many, context)
            finally:
                db_elapsed.append((perf_counter() - started) * 1000)
        for index in range(samples + 3):
            state = prepare()
            db_elapsed = []
            with CaptureQueriesContext(connection) as captured, connection.execute_wrapper(measure_sql):
                started = perf_counter()
                cpu_started = process_time()
                response = operation(state)
                elapsed = (perf_counter() - started) * 1000
                cpu_elapsed = (process_time() - cpu_started) * 1000
            if response.status_code != status:
                raise RuntimeError(f"{label}: expected {status}, observed {response.status_code}")
            if index >= 3:
                counts.append(len(captured))
                sizes.append(len(response.content))
                durations.append(elapsed)
                sql_durations.append(sum(db_elapsed))
                cpu_durations.append(cpu_elapsed)
                timing = getattr(response.wsgi_request, "billing_timing", None)
                if timing and timing.transaction_count:
                    txn_durations.append(timing.transaction_seconds * 1000)
        durations.sort()
        def percentile(percent):
            return durations[(percent * len(durations) + 99) // 100 - 1]
        print(json.dumps({
            "route": label, "n": samples, "sql_median": median(counts), "bytes_median": median(sizes),
            "p50_ms": round(median(durations), 2), "p95_ms": round(percentile(95), 2),
            "p99_ms": round(percentile(99), 2),
            "sql_p50_ms": round(median(sql_durations), 2),
            "cpu_p50_ms": round(median(cpu_durations), 2),
            "transaction_p50_ms": round(median(txn_durations), 2) if txn_durations else None,
        }))

    profile("Auth", lambda _: Client().get(reverse("main:auth")))
    otp_counter = iter(range(1, samples + 4))

    def request_test_otp(_):
        index = next(otp_counter)
        return Client().post(reverse("main:request_otp"), {
            "email": f"bench-{index}@example.test", "consent": True,
        }, content_type="application/json", REMOTE_ADDR=f"192.0.2.{index}")

    with override_settings(EMAIL_OTP_HOURLY_LIMIT=samples + 3):
        profile("OTP request (locmem)", request_test_otp)
    profile("POS shell", lambda _: get("pos"))
    profile("Catalogue", lambda _: get("pos_products", {"outlet_id": outlet.pk}))
    profile("Orders", lambda _: get("orders"))
    profile("Kitchen", lambda _: get("kitchen"))
    query = {"fragment": "queue", "outlet": outlet.pk, "stage": "new"}
    profile("Kitchen fragment", lambda _: get("kitchen", query))
    tag = get("kitchen", query).headers.get("ETag")
    if tag:
        profile("Kitchen unchanged", lambda _: client.get(reverse("main:kitchen"), query,
                                                          headers={"If-None-Match": tag}), status=304)
    profile("Dashboard", lambda _: get("dashboard"))
    profile("Reports", lambda _: get("reports"))
    profile("Quote", lambda _: post("pos_quote", sale_cart()))
    profile("Save draft", lambda _: post("pos_save_draft", sale_cart()))

    def prepared_draft():
        cart = sale_cart()
        draft = post("pos_save_draft", cart).json()
        return {**cart, "version": draft["version"]}

    profile("Unchanged draft", lambda cart: post("pos_save_draft", cart), prepare=prepared_draft)
    profile("Cash checkout", lambda cash: post("pos_checkout", cash),
            prepare=lambda: payload_for_checkout(prepared_draft()))

    def completed_payload():
        payload = payload_for_checkout(prepared_draft())
        assert post("pos_checkout", payload).status_code == 200
        return payload

    profile("Checkout replay", lambda cash: post("pos_checkout", cash), prepare=completed_payload)
    profile("Invoices", lambda _: get("invoices"))
    profile("Payments", lambda _: get("payments"))
    profile("Recover draft", lambda draft: get("pos_recover", {
        "id": draft["id"], "outlet_id": outlet.pk,
    }), prepare=prepared_draft)


    platform = models.PlatformSettingMaster.get_settings()
    platform.welcome_email_enabled = True
    platform.expiry_reminder_enabled = False
    platform.save(update_fields=["welcome_email_enabled", "expiry_reminder_enabled"])

    def worker_cycle(_):
        call_command("run_platform_email_worker", once=True, stdout=StringIO(), stderr=StringIO())
        return SimpleNamespace(status_code=200, content=b"", wsgi_request=None)

    def enqueue_welcome():
        models.OrganisationMaster.objects.create(
            name="Synthetic mail recipient", pending_welcome_email="welcome@example.test",
        )

    profile("Worker idle", worker_cycle)
    profile("Worker welcome (locmem)", worker_cycle, prepare=enqueue_welcome)
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(json.dumps({"peak_process_rss_bytes": rss * (1 if sys.platform == "darwin" else 1024)}),
          file=sys.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--browser-session-file", type=Path)
    options = parser.parse_args()
    if not 5 <= options.samples <= 100:
        parser.error("Use between 5 and 100 samples per route.")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "deploy.local_settings")
    django.setup()
    run(options.samples, options.browser_session_file)
