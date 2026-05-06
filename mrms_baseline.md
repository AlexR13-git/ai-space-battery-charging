# Mission Resource Management System (MRMS) - Baseline

This file establishes the technical constraints and logic for the satellite power simulation.

## 1. Physical Constraints
- **Battery Capacity:** 1000 Wh
- **Safety Floor (20%):** 200 Wh (Hard constraint: System failure if breached)
- **Solar Generation:** 150 W (Intermittent)
- **Orbit Profile:** 90-minute LEO (60m Sun / 30m Eclipse)
- **Simulation Duration:** 24 Hours (1440 minutes)

## 2. Load Priority & Demand
| Priority | Payload ID | Demand (W) | Function |
| :--- | :--- | :--- | :--- |
| 0 | P0_BUS | 20W | Flight Computer (Always On) |
| 1 | P1_AI_MGR | 80W | AI Mission Manager (Triggered Override) |
| 2 | P2_COMMS | 45W | Communication / Downlink |
| 3 | P3_SCI_A | 55W | Primary Science Instrument |
| 4 | P4_SCI_B | 35W | Secondary Science Instrument |

## 3. Autonomous Control Logic
The system uses **Priority-Based Load Shedding** based on the current State of Charge (SoC).

| State | SoC Range | Active Payloads |
| :--- | :--- | :--- |
| **Full Op** | > 70% | P0, P1, P2, P3, P4 |
| **Stage 1 Shed** | 50% - 70% | P0, P1, P2, P3 (Shed P4) |
| **Stage 2 Shed** | 30% - 50% | P0, P1, P2 (Shed P4, P3) |
| **Stage 3 Shed** | 22% - 30% | P0, P1 (Shed P4, P3, P2) |
| **Safe Mode** | < 22% | P0 Only (Shed All) |

### AI Override Handling
- When **P1_AI_MGR** is triggered, it must stay active for its full duration.
- If SoC is projected to drop below 200Wh during a P1 event, the controller must immediately jump to the next "Stage Shed" level regardless of current SoC to protect the floor.

## 4. Technical Implementation Notes (for Cursor)
- **Unit of Time:** 1 simulation tick = 1 minute.
- **State Management:** Use an Enum or State Machine to handle transitions.
- **Inputs:** A function to simulate the "AI Manager" trigger (e.g., 10% chance per tick).
- **Outputs:** Minute-by-minute log of `[SoC, NetPower, ActivePayloads]`.
