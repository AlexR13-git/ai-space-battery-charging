"""
Mission Resource Management System — power logic engine.

Loads JSON bus/payload definitions, runs a 24-hour (1440×1 min) simulation with
priority-based load shedding, AI Mission Manager priority overrides, and reporting.
"""

from __future__ import annotations

import csv
import json
import random
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Any


class OrbitPhase(Enum):
    SUNLIGHT = auto()
    ECLIPSE = auto()


@dataclass
class BusConfig:
    capacity_wh: float
    solar_w: float
    cycle_min: int
    sunlight_min: int
    eclipse_min: int

    @property
    def floor_wh(self) -> float:
        return 0.20 * self.capacity_wh


@dataclass
class PayloadSpec:
    id: str
    label: str
    name: str
    power_w: float
    priority: int
    operational_constraint: str
    schedule_windows: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ShedEvent:
    minute: int
    payload_id: str
    payload_label: str
    reason: str


@dataclass
class MinuteRecord:
    minute: int
    soc_start_wh: float
    soc_end_wh: float
    solar_w: float
    load_w: float
    orbit_phase: str
    active_payload_ids: list[str]
    requested_payload_ids: list[str]
    ai_override_active: bool
    shed_payload_ids: list[str]


def load_bus(path: Path) -> BusConfig:
    data = json.loads(path.read_text(encoding="utf-8"))
    bat = data["battery"]
    solar = data["solar"]
    orbit = data["orbit"]
    sun = next(p for p in orbit["phases"] if p["id"] == "sunlight")
    ecl = next(p for p in orbit["phases"] if p["id"] == "eclipse")
    return BusConfig(
        capacity_wh=float(bat["capacity_wh"]),
        solar_w=float(solar["charging_rate_w"]),
        cycle_min=int(orbit["cycle_duration_min"]),
        sunlight_min=int(sun["duration_min"]),
        eclipse_min=int(ecl["duration_min"]),
    )


def load_payloads(path: Path) -> list[PayloadSpec]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[PayloadSpec] = []
    for p in data["payloads"]:
        out.append(
            PayloadSpec(
                id=p["id"],
                label=p["label"],
                name=p["name"],
                power_w=float(p["power_w"]),
                priority=int(p["priority"]),
                operational_constraint=p["operational_constraint"],
                schedule_windows=list(p.get("schedule_windows") or []),
            )
        )
    return out


def orbit_phase_at_minute(minute_of_day: int, bus: BusConfig) -> OrbitPhase:
    pos = minute_of_day % bus.cycle_min
    if pos < bus.sunlight_min:
        return OrbitPhase.SUNLIGHT
    return OrbitPhase.ECLIPSE


def solar_power(phase: OrbitPhase, bus: BusConfig) -> float:
    return bus.solar_w if phase is OrbitPhase.SUNLIGHT else 0.0


def _minute_in_window(mod: int, start: int, end: int) -> bool:
    """schedule_conventions from payloads.json (minute_of_day 0..1439)."""
    if start <= end:
        return start <= mod <= end
    return mod >= start or mod <= end


def payload_requested(
    spec: PayloadSpec,
    minute_of_day: int,
    phase: OrbitPhase,
) -> bool:
    oc = spec.operational_constraint
    if oc == "sunlight":
        return phase is OrbitPhase.SUNLIGHT
    if oc == "eclipse":
        return phase is OrbitPhase.ECLIPSE
    if oc == "always_on":
        return True
    if oc == "user_defined":
        mod = minute_of_day % 1440
        for w in spec.schedule_windows:
            if _minute_in_window(mod, int(w["start_minute"]), int(w["end_minute"])):
                return True
        return False
    raise ValueError(f"Unknown operational_constraint: {oc}")


def effective_priority(
    spec: PayloadSpec,
    ai_override_active: bool,
) -> int:
    """Lower number = higher mission importance (shed later)."""
    if ai_override_active and spec.id == "payload_a":
        return 0
    return spec.priority


def resolve_active_payloads(
    requested: list[PayloadSpec],
    soc_wh: float,
    solar_w: float,
    bus: BusConfig,
    ai_override_active: bool,
) -> tuple[set[str], list[ShedEvent]]:
    """
    Greedily shed lowest mission priority until end-of-minute SoC >= safety floor.
    """
    floor = bus.floor_wh
    by_id = {p.id: p for p in requested}
    # Sort ascending effective priority — we keep from front, shed from back
    ordered = sorted(
        requested,
        key=lambda p: effective_priority(p, ai_override_active),
    )
    active_ids: set[str] = {p.id for p in ordered}
    shed_log: list[ShedEvent] = []

    def projected_soc(ids: set[str]) -> float:
        load = sum(by_id[i].power_w for i in ids)
        net_wh = (solar_w - load) / 60.0
        return soc_wh + net_wh

    while active_ids and projected_soc(active_ids) < floor - 1e-9:
        # Shed the payload with worst (largest) effective priority among active
        victim = max(
            active_ids,
            key=lambda pid: effective_priority(by_id[pid], ai_override_active),
        )
        active_ids.remove(victim)
        shed_log.append(
            ShedEvent(
                minute=-1,
                payload_id=victim,
                payload_label=by_id[victim].label,
                reason="power_floor_load_shed",
            )
        )
    return active_ids, shed_log


def run_simulation(
    bus: BusConfig,
    payloads: list[PayloadSpec],
    *,
    seed: int = 42,
    total_minutes: int = 1440,
    hvt_probability_per_minute: float = 0.002,
    ai_override_duration_min: int = 15,
) -> tuple[list[MinuteRecord], list[ShedEvent], dict[str, Any]]:
    """
    High-Value Target (HVT): when Payload C is running *and* roll succeeds, elevate
    Payload A priority for ai_override_duration_min minutes (AI Mission Manager).
    """
    random.seed(seed)
    by_id = {p.id: p for p in payloads}

    soc = bus.capacity_wh
    min_soc = soc
    uptime_minutes: dict[str, int] = {p.id: 0 for p in payloads}
    forced_shutdowns: list[dict[str, Any]] = []

    minute_rows: list[MinuteRecord] = []
    all_shed_events: list[ShedEvent] = []

    override_remaining = 0

    for m in range(total_minutes):
        phase = orbit_phase_at_minute(m, bus)
        phase_s = "sunlight" if phase is OrbitPhase.SUNLIGHT else "eclipse"
        solar_w = solar_power(phase, bus)

        requested = [p for p in payloads if payload_requested(p, m, phase)]
        requested_ids = {p.id for p in requested}

        # AI Mission Manager: HVT detection while Payload C is requested (simulates Edge AI contact)
        if "payload_c" in requested_ids and random.random() < hvt_probability_per_minute:
            override_remaining = ai_override_duration_min

        ai_active = override_remaining > 0
        active_ids, shed_events = resolve_active_payloads(
            requested, soc, solar_w, bus, ai_active
        )

        load_w = sum(by_id[i].power_w for i in active_ids)
        net_wh = (solar_w - load_w) / 60.0
        soc_end = soc + net_wh
        min_soc = min(min_soc, soc_end)

        shed_this = [e.payload_id for e in shed_events]
        for e in shed_events:
            e.minute = m
            all_shed_events.append(e)

        for pid in active_ids:
            uptime_minutes[pid] += 1

        for p in requested:
            if p.id not in active_ids:
                forced_shutdowns.append(
                    {
                        "minute": m,
                        "payload_id": p.id,
                        "payload_label": p.label,
                        "orbit_phase": phase_s,
                        "soc_start_wh": round(soc, 4),
                        "reason": "load_shed_power_floor",
                    }
                )

        minute_rows.append(
            MinuteRecord(
                minute=m,
                soc_start_wh=soc,
                soc_end_wh=soc_end,
                solar_w=solar_w,
                load_w=load_w,
                orbit_phase=phase_s,
                active_payload_ids=sorted(active_ids),
                requested_payload_ids=sorted(requested_ids),
                ai_override_active=ai_active,
                shed_payload_ids=shed_this,
            )
        )

        soc = soc_end
        if override_remaining > 0:
            override_remaining -= 1

    summary = {
        "total_minutes_simulated": total_minutes,
        "battery_capacity_wh": bus.capacity_wh,
        "safety_floor_wh": bus.floor_wh,
        "minimum_soc_wh_reached": min_soc,
        "minimum_soc_percent": (min_soc / bus.capacity_wh) * 100.0,
        "uptime_minutes_by_payload": uptime_minutes,
        "forced_shutdown_events": forced_shutdowns,
        "forced_shutdown_count": len(forced_shutdowns),
    }
    return minute_rows, all_shed_events, summary


def write_minute_csv(path: Path, rows: list[MinuteRecord]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "minute",
                "minute_of_day",
                "soc_start_wh",
                "soc_end_wh",
                "solar_w",
                "load_w",
                "orbit_phase",
                "ai_override_active",
                "requested_payloads",
                "active_payloads",
                "shed_this_minute",
            ]
        )
        for r in rows:
            w.writerow(
                [
                    r.minute,
                    r.minute % 1440,
                    f"{r.soc_start_wh:.4f}",
                    f"{r.soc_end_wh:.4f}",
                    f"{r.solar_w:.2f}",
                    f"{r.load_w:.2f}",
                    r.orbit_phase,
                    int(r.ai_override_active),
                    ";".join(r.requested_payload_ids),
                    ";".join(r.active_payload_ids),
                    ";".join(r.shed_payload_ids),
                ]
            )


def write_summary_csv(path: Path, summary: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    upt = summary["uptime_minutes_by_payload"]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["metric", "value"])
        w.writerow(["total_minutes_simulated", summary["total_minutes_simulated"]])
        w.writerow(["battery_capacity_wh", summary["battery_capacity_wh"]])
        w.writerow(["safety_floor_wh", summary["safety_floor_wh"]])
        w.writerow(["minimum_soc_wh_reached", f"{summary['minimum_soc_wh_reached']:.6f}"])
        w.writerow(["minimum_soc_percent", f"{summary['minimum_soc_percent']:.4f}"])
        w.writerow(["forced_shutdown_event_count", summary["forced_shutdown_count"]])
        w.writerow([])
        w.writerow(["payload_id", "uptime_minutes"])
        for pid in sorted(upt.keys()):
            w.writerow([pid, upt[pid]])


def write_forced_shutdown_csv(path: Path, summary: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    events = summary["forced_shutdown_events"]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "minute",
                "payload_id",
                "payload_label",
                "orbit_phase",
                "soc_start_wh",
                "reason",
            ],
        )
        w.writeheader()
        for ev in events:
            w.writerow(ev)


def write_summary_log(path: Path, summary: dict[str, Any], shed_events: list[ShedEvent]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "MRMS Simulation Summary",
        "=======================",
        f"Minutes simulated: {summary['total_minutes_simulated']}",
        f"Battery capacity (Wh): {summary['battery_capacity_wh']}",
        f"Safety floor (Wh): {summary['safety_floor_wh']}",
        f"Minimum SoC reached (Wh): {summary['minimum_soc_wh_reached']:.6f}",
        f"Minimum SoC reached (%): {summary['minimum_soc_percent']:.4f}",
        "",
        "Uptime by payload (minutes on):",
    ]
    for pid, mins in sorted(summary["uptime_minutes_by_payload"].items()):
        lines.append(f"  {pid}: {mins}")
    lines.extend(
        [
            "",
            f"Forced shutdown events (requested but shed): {summary['forced_shutdown_count']}",
        ]
    )
    if summary["forced_shutdown_events"]:
        lines.append("Details:")
        for ev in summary["forced_shutdown_events"][:50]:
            lines.append(
                f"  m={ev['minute']:04d} {ev['payload_id']} ({ev['payload_label']}) "
                f"phase={ev['orbit_phase']} soc={ev['soc_start_wh']}"
            )
        if len(summary["forced_shutdown_events"]) > 50:
            lines.append(f"  ... ({len(summary['forced_shutdown_events']) - 50} more)")
    lines.extend(["", f"Load shed actions (count): {len(shed_events)}"])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


