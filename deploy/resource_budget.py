"""Estimate connection headroom and metered Railway cost from measured usage."""
import argparse
import json
from decimal import Decimal


def positive(value):
    number = Decimal(value)
    if not number.is_finite() or number < 0:
        raise argparse.ArgumentTypeError("Use a finite, nonnegative number.")
    return number


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--replicas", type=int, required=True)
parser.add_argument("--workers", type=int, required=True)
parser.add_argument("--threads", type=int, required=True)
parser.add_argument("--overlap-replicas", type=int, default=0)
parser.add_argument("--background-connections", type=int, default=0)
parser.add_argument("--reserved-connections", type=int, default=5)
parser.add_argument("--db-max-connections", type=int, required=True)
parser.add_argument("--avg-ram-gb", type=positive, default=Decimal(0))
parser.add_argument("--avg-vcpu", type=positive, default=Decimal(0))
parser.add_argument("--egress-gb", type=positive, default=Decimal(0))
parser.add_argument("--bucket-gb-month", type=positive, default=Decimal(0))
parser.add_argument("--ram-rate", type=positive, default=Decimal("10"))
parser.add_argument("--cpu-rate", type=positive, default=Decimal("20"))
parser.add_argument("--egress-rate", type=positive, default=Decimal("0.05"))
parser.add_argument("--bucket-rate", type=positive, default=Decimal("0.015"))
args = parser.parse_args()
if min(args.replicas, args.workers, args.threads, args.db_max_connections) < 1:
    parser.error("Replica, worker, thread and connection limits must be positive.")
if min(args.overlap_replicas, args.background_connections, args.reserved_connections) < 0:
    parser.error("Overlap, background and reserved connection counts cannot be negative.")
web = (args.replicas + args.overlap_replicas) * args.workers * args.threads
total = web + args.background_connections + args.reserved_connections
cost = (args.avg_ram_gb * args.ram_rate + args.avg_vcpu * args.cpu_rate
        + args.egress_gb * args.egress_rate + args.bucket_gb_month * args.bucket_rate)
print(json.dumps({"upper_bound_connections": total, "headroom_connections": args.db_max_connections - total,
                  "illustrative_monthly_resource_usd": str(cost.quantize(Decimal("0.01")))}))
raise SystemExit(0 if total < args.db_max_connections else 1)
