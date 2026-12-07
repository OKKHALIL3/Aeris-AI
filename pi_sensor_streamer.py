#!/usr/bin/env python3
"""
Stream live MQ-131 (ozone) and MQ-135 (CO2-equivalent) readings from a
Raspberry Pi + MCP3008 directly to the Aeris backend API.

Wiring (matching mq135_test.py and mq131_test.py):
  - MCP3008 on SPI0 CE0 (/dev/spidev0.0), VREF = 3.3V
  - 10k / 20k voltage divider on AO -> DIVIDER_RATIO = 1.5
  - CH0: MQ-135 (CO2-equivalent / air quality)
  - CH1: MQ-131 (Ozone)

Usage:
  python3 pi_sensor_streamer.py
  python3 pi_sensor_streamer.py --calibrate 15
  python3 pi_sensor_streamer.py --api-url https://aeris-api-production-86d28d1f.up.railway.app --room "Upper HS Room"
"""

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

import requests
import spidev

DEFAULT_API_URL = os.environ.get(
    "AERIS_API_URL", "https://aeris-api-production-86d28d1f.up.railway.app"
).rstrip("/")
DEFAULT_ROOM = os.environ.get("AERIS_ROOM", "Upper HS Room")
INGEST_API_KEY = os.environ.get("AERIS_INGEST_KEY", "")

VREF = 3.3
DIVIDER_RATIO = 1.5
VC = 5.0
RL_KOHM = 10.0

CH_MQ135 = 0
CH_MQ131 = 1

ATMO_CO2 = 400.0
PARA = 116.6020682
PARB = 2.769034857


class MCP3008Reader:
    def __init__(self, bus=0, device=0, max_speed_hz=1_000_000):
        self.spi = spidev.SpiDev()
        self.spi.open(bus, device)
        self.spi.max_speed_hz = max_speed_hz

    def read_raw(self, channel):
        if not 0 <= channel <= 7:
            raise ValueError(f"Invalid MCP3008 channel: {channel}")
        reply = self.spi.xfer2([1, (8 + channel) << 4, 0])
        return ((reply[1] & 3) << 8) | reply[2]

    def read_averaged(self, channel, samples=15, delay=0.01):
        vals = []
        for _ in range(samples):
            vals.append(self.read_raw(channel))
            time.sleep(delay)
        return statistics.mean(vals)

    def close(self):
        self.spi.close()


def raw_to_sensor_volts(raw):
    return raw * VREF / 1023.0 * DIVIDER_RATIO


def volts_to_rs_kohm(volts):
    v = max(0.005, min(volts, VC - 0.005))
    return (VC - v) / v * RL_KOHM


def calibrate_clean_air(reader, r0_path, duration_s=10):
    print(f"Calibrating clean-air R0 for {duration_s}s...", flush=True)
    rs131_samples = []
    rs135_samples = []
    end = time.time() + duration_s
    while time.time() < end or not rs131_samples:
        raw135 = reader.read_averaged(CH_MQ135)
        raw131 = reader.read_averaged(CH_MQ131)
        rs135_samples.append(volts_to_rs_kohm(raw_to_sensor_volts(raw135)))
        rs131_samples.append(volts_to_rs_kohm(raw_to_sensor_volts(raw131)))

    rs131_clean = statistics.mean(rs131_samples)
    rs135_clean = statistics.mean(rs135_samples)
    r0 = {
        "mq131": rs131_clean,
        "mq135": rs135_clean * (ATMO_CO2 / PARA) ** (1.0 / PARB),
        "calibrated_at": int(time.time()),
        "ch_mq131": CH_MQ131,
        "ch_mq135": CH_MQ135,
    }
    r0_path.write_text(json.dumps(r0, indent=2), encoding="utf-8")
    print(
        f"Saved clean-air R0 to {r0_path}: mq131={r0['mq131']:.2f} kOhm, mq135={r0['mq135']:.2f} kOhm",
        flush=True,
    )
    return r0


def load_or_calibrate(reader, r0_path, force_calibrate_s=None):
    if force_calibrate_s is not None:
        return calibrate_clean_air(reader, r0_path, force_calibrate_s)
    if r0_path.exists():
        try:
            data = json.loads(r0_path.read_text(encoding="utf-8"))
            if data.get("mq131", 0) > 0 and data.get("mq135", 0) > 0:
                return data
        except (OSError, ValueError, KeyError):
            pass
    return calibrate_clean_air(reader, r0_path, duration_s=10)


def read_metrics(reader, r0):
    raw135 = reader.read_averaged(CH_MQ135)
    raw131 = reader.read_averaged(CH_MQ131)
    v135 = raw_to_sensor_volts(raw135)
    v131 = raw_to_sensor_volts(raw131)
    rs135 = volts_to_rs_kohm(v135)
    rs131 = volts_to_rs_kohm(v131)

    ozone_ratio = round(max(0.0, rs131 / r0["mq131"]), 3)
    co2_ratio = max(0.01, rs135 / r0["mq135"])
    co2_ppm = round(max(350.0, min(10000.0, PARA * (co2_ratio ** (-PARB)))), 1)

    return {
        "ozone": ozone_ratio,
        "co2": co2_ppm,
        "raw_mq131": round(raw131, 1),
        "raw_mq135": round(raw135, 1),
        "v_mq131": round(v131, 3),
        "v_mq135": round(v135, 3),
    }


def main():
    parser = argparse.ArgumentParser(description="Stream live MQ-131/MQ-135 readings to Aeris.")
    parser.add_argument("--api-url", default=DEFAULT_API_URL, help="Base URL of Aeris API.")
    parser.add_argument("--room", default=DEFAULT_ROOM, help="Room name to report under.")
    parser.add_argument("--interval", type=float, default=1.0, help="Seconds between uploads.")
    parser.add_argument(
        "--r0-file",
        type=Path,
        default=Path(__file__).resolve().parent / "r0_calibrated.json",
        help="Path to clean-air calibration JSON.",
    )
    parser.add_argument(
        "--calibrate",
        type=int,
        default=None,
        help="Force recalibration for N seconds before streaming.",
    )
    args = parser.parse_args()

    ingest_url = f"{args.api_url.rstrip('/')}/api/live/ingest"
    headers = {"Content-Type": "application/json"}
    if INGEST_API_KEY:
        headers["X-API-Key"] = INGEST_API_KEY

    reader = MCP3008Reader()
    session = requests.Session()
    session.headers.update(headers)

    try:
        r0 = load_or_calibrate(reader, args.r0_file, args.calibrate)
        print(f"Streaming '{args.room}' -> {ingest_url} every {args.interval:g}s", flush=True)
        while True:
            t0 = time.monotonic()
            m = read_metrics(reader, r0)
            payload = {
                "room": args.room,
                "ts_ms": int(time.time() * 1000),
                "ozone": m["ozone"],
                "co2": m["co2"],
                "raw_mq131": m["raw_mq131"],
                "raw_mq135": m["raw_mq135"],
            }
            try:
                resp = session.post(ingest_url, json=payload, timeout=10)
                resp.raise_for_status()
                print(
                    f"OK | O3={m['ozone']:.3f} (CH1 raw={m['raw_mq131']:.1f}, {m['v_mq131']:.2f}V) "
                    f"| CO2={m['co2']:.1f} ppm (CH0 raw={m['raw_mq135']:.1f}, {m['v_mq135']:.2f}V)",
                    flush=True,
                )
            except requests.RequestException as exc:
                print(f"POST failed ({exc}); retrying...", file=sys.stderr, flush=True)

            elapsed = time.monotonic() - t0
            sleep_for = max(0.05, args.interval - elapsed)
            time.sleep(sleep_for)
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)
    finally:
        session.close()
        reader.close()


if __name__ == "__main__":
    main()
