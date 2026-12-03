# /// script
# requires-python = ">=3.10"
# dependencies = ["pymavlink>=2.4"]
# ///
"""Synthetic MAVLink fleet over UDP, for exercising mavlink-gateway without an autopilot.

Each drone is its own MAVLink system (system id 1..N) flying a circle near Hyderabad.
It sends what an ArduPilot or PX4 vehicle sends to a ground station: HEARTBEAT,
SYS_STATUS and SYSTEM_TIME at 1 Hz, position and attitude at --rate-hz (10 by default).

Each drone has its own clock, so the gateway's source timestamps can be checked against
a known answer. Drone N booted N * 7 s before the simulator started, and its UTC
(sent in SYSTEM_TIME) runs N * --clock-skew-ms ahead of this host's clock.

    uv run tools/mavlink-sim/sim.py                      # 3 drones to 127.0.0.1:14550
    uv run tools/mavlink-sim/sim.py --drones 5 --seconds 30
    uv run tools/mavlink-sim/sim.py --rate-hz 50 --clock-skew-ms 250
    uv run tools/mavlink-sim/sim.py --no-system-time     # no GNSS time: the gateway estimates
    uv run tools/mavlink-sim/sim.py --land-after 40      # flying for 40 s, then lands and disarms
    uv run tools/mavlink-sim/sim.py --takeoff-after 10 --land-after 60 --seconds 90

A flight is observable end to end, as the flight closer needs: each drone starts on the
ground, disarmed, arms and climbs at CLIMB_MPS after --takeoff-after seconds (2 by
default), and after --land-after descends at the same rate, disarming on touchdown.

Without uv:  pip install pymavlink && python tools/mavlink-sim/sim.py
"""

from __future__ import annotations

import argparse
import math
import os
import time

os.environ.setdefault("MAVLINK20", "1")  # speak MAVLink 2, as current autopilots do

from pymavlink import mavutil

BASE_LAT, BASE_LON = 17.4401, 78.3489  # Hyderabad, same origin as S2's telemetry-sim
GROUND_AMSL_M = 540.0
CLIMB_MPS = 3.0  # climb and descent rate
MAV = mavutil.mavlink


class Drone:
    def __init__(self, sysid: int, target: str, skew_ms: float, system_time: bool) -> None:
        self.sysid = sysid
        self.boot_offset_ms = 7000 * sysid  # how long before the simulator this drone booted
        self.skew_s = sysid * skew_ms / 1000
        self.system_time = system_time
        self.link = mavutil.mavlink_connection(f"udpout:{target}", source_system=sysid, source_component=1)
        self.radius_m = 150.0 + 60.0 * sysid
        self.cruise_mps = 8.0 + sysid
        self.cruise_m = 40.0 + 15.0 * sysid
        self.speed_mps = 0.0
        self.height_m = 0.0
        self.battery_v = 25.2 - 0.1 * sysid
        self.angle = sysid * 1.3
        self.armed = False
        self.landing = False

    def take_off(self) -> None:
        self.armed = True

    def land(self) -> None:
        self.landing = True

    def fly(self, dt: float) -> None:
        """Climb to cruise height after arming; descend when landing, and disarm on the ground."""
        if not self.armed:
            return
        if self.landing:
            self.height_m = max(0.0, self.height_m - CLIMB_MPS * dt)
            if self.height_m == 0.0:
                self.armed = False
                self.speed_mps = 0.0
                return
        else:
            self.height_m = min(self.cruise_m, self.height_m + CLIMB_MPS * dt)
        self.speed_mps = self.cruise_mps

    def step(self, dt: float, elapsed_ms: int, slow: bool) -> None:
        mav = self.link.mav
        boot_ms = elapsed_ms + self.boot_offset_ms
        self.fly(dt)
        self.angle += self.speed_mps / self.radius_m * dt
        north, east = self.radius_m * math.cos(self.angle), self.radius_m * math.sin(self.angle)
        lat = BASE_LAT + north / 111_320
        lon = BASE_LON + east / (111_320 * math.cos(math.radians(BASE_LAT)))
        heading = (math.degrees(self.angle) + 90) % 360  # tangent to the circle
        vn = self.speed_mps * math.cos(math.radians(heading))
        ve = self.speed_mps * math.sin(math.radians(heading))

        mav.global_position_int_send(
            boot_ms,
            int(lat * 1e7),
            int(lon * 1e7),
            int((GROUND_AMSL_M + self.height_m) * 1000),
            int(self.height_m * 1000),
            int(vn * 100),
            int(ve * 100),
            0,
            int(heading * 100),
        )
        mav.attitude_send(boot_ms, math.radians(12), math.radians(-2), math.radians(heading), 0, 0, 0.05)
        mav.vfr_hud_send(self.speed_mps + 1.5, self.speed_mps, int(heading), 55, GROUND_AMSL_M + self.height_m, 0)

        if slow:
            self.battery_v = max(21.0, self.battery_v - 0.002)
            remaining = int((self.battery_v - 21.0) / 4.2 * 100)
            mav.heartbeat_send(
                MAV.MAV_TYPE_QUADROTOR,
                MAV.MAV_AUTOPILOT_ARDUPILOTMEGA,
                MAV.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED
                | (MAV.MAV_MODE_FLAG_SAFETY_ARMED if self.armed else 0),
                9 if self.landing else 3,  # ArduCopter LAND, else AUTO
                MAV.MAV_STATE_ACTIVE if self.armed else MAV.MAV_STATE_STANDBY,
            )
            if self.system_time:
                mav.system_time_send(int((time.time() + self.skew_s) * 1e6), boot_ms)
            mav.sys_status_send(0, 0, 0, 230, int(self.battery_v * 1000), 1250, remaining, 0, 0, 0, 0, 0, 0)
            mav.gps_raw_int_send(boot_ms * 1000, 3, int(lat * 1e7), int(lon * 1e7), 0, 80, 120, 0, 0, 14)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--target", default="127.0.0.1:14550", help="host:port the gateway listens on")
    parser.add_argument("--drones", type=int, default=3)
    parser.add_argument("--seconds", type=float, default=0, help="stop after this long (0 = until Ctrl-C)")
    parser.add_argument("--rate-hz", type=float, default=10, help="position and attitude rate per drone")
    parser.add_argument("--clock-skew-ms", type=float, default=0, help="drone N's UTC runs N times this far ahead")
    parser.add_argument("--no-system-time", action="store_true", help="send no SYSTEM_TIME, as without GNSS time")
    parser.add_argument("--takeoff-after", type=float, default=2,
                        help="every drone waits on the ground, disarmed, this many seconds, then arms and climbs")
    parser.add_argument("--land-after", type=float, default=0,
                        help="after this many seconds every drone descends, disarms on touchdown and holds still"
                        " (0 = never)")
    args = parser.parse_args()
    if not 1 <= args.drones <= 250:
        parser.error("--drones must be 1-250")
    if not 1 <= args.rate_hz <= 100:
        parser.error("--rate-hz must be 1-100")
    if args.land_after and args.land_after <= args.takeoff_after:
        parser.error("--land-after must come after --takeoff-after")

    drones = [
        Drone(sysid, args.target, args.clock_skew_ms, not args.no_system_time) for sysid in range(1, args.drones + 1)
    ]
    print(f"{len(drones)} simulated drone(s) at {args.rate_hz:g} Hz -> udp {args.target}  (Ctrl-C to stop)")
    dt = 1 / args.rate_hz
    every = max(1, round(args.rate_hz))  # ticks per second, for the 1 Hz messages
    start, tick = time.monotonic(), 0
    try:
        while not args.seconds or time.monotonic() - start < args.seconds:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            if elapsed_ms >= args.takeoff_after * 1000 and not drones[0].armed and not drones[0].landing:
                print(f"armed and climbing after {args.takeoff_after:g} s", flush=True)
                for drone in drones:
                    drone.take_off()
            if args.land_after and elapsed_ms >= args.land_after * 1000 and not drones[0].landing:
                print(f"descending to land after {args.land_after:g} s", flush=True)
                for drone in drones:
                    drone.land()
            for drone in drones:
                drone.step(dt, elapsed_ms, slow=tick % every == 0)
            tick += 1
            time.sleep(max(0.0, start + tick * dt - time.monotonic()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
