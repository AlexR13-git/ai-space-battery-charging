#!/usr/bin/env python3
"""Run MRMS 24-hour power simulation and write reports under ./output/."""

import argparse
import sys
from pathlib import Path

# Allow running without installing package
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.mrms_engine import (
    load_bus,
    load_payloads,
    run_simulation,
    write_minute_csv,
    write_forced_shutdown_csv,
    write_summary_csv,
    write_summary_log,
)


def cli() -> None:
    p = argparse.ArgumentParser(description="MRMS satellite power simulation (24h)")
    p.add_argument(
        "--data-dir",
        type=Path,
        default=_ROOT / "data",
        help="Directory containing satellite_bus_constraints.json and payloads.json",
    )
    p.add_argument(
        "--output-dir",
        type=Path,
        default=_ROOT / "output",
        help="Directory for CSV/text reports",
    )
    p.add_argument("--seed", type=int, default=42)
    p.add_argument(
        "--hvt-prob",
        type=float,
        default=0.002,
        help="Per-minute P(HVT | Payload C requested), triggers AI priority override",
    )
    args = p.parse_args()

    bus = load_bus(args.data_dir / "satellite_bus_constraints.json")
    payloads = load_payloads(args.data_dir / "payloads.json")
    rows, shed_events, summary = run_simulation(
        bus,
        payloads,
        seed=args.seed,
        hvt_probability_per_minute=args.hvt_prob,
    )

    out = args.output_dir
    write_minute_csv(out / "simulation_minute_log.csv", rows)
    write_summary_csv(out / "simulation_summary.csv", summary)
    write_forced_shutdown_csv(out / "forced_shutdowns.csv", summary)
    write_summary_log(out / "simulation_summary.txt", summary, shed_events)
    print(f"Reports written to {out}")


if __name__ == "__main__":
    cli()
