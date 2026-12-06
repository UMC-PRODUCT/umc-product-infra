#!/usr/bin/env python3
"""smartctl JSON을 node-exporter textfile collector 형식으로 바꿔 한 파일에 원자적으로 쓴다.

    smartmon-textfile.py /var/lib/node-exporter/textfile/smartmon.prom
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable

SMARTCTL = "/usr/sbin/smartctl"
# 종료 코드 bit 0~2는 명령 해석·장치 열기·SMART 명령 실패다. bit 3 이상은 읽은 디스크 상태가 나쁘다는 뜻이라 읽기는 성공이다.
READ_FAILURE_BITS = 0b111
ATA_RAW_ATTRIBUTES = {
    5: "smartmon_reallocated_sectors",
    197: "smartmon_pending_sectors",
    198: "smartmon_offline_uncorrectable_sectors",
}
# 177은 제조사마다 뜻이 달라 smartctl drivedb가 Samsung에 붙이는 이름일 때만 마모로 읽는다.
# 정규값은 100에서 시작해 남은 수명 비율로 줄어든다.
SAMSUNG_WEAR = (177, "Wear_Leveling_Count")
HELP = {
    "smartmon_run_timestamp_seconds": "Unix time when the SMART collection finished.",
    "smartmon_scan_devices": "Number of devices smartctl --scan found.",
    "smartmon_device_read_ok": "1 if smartctl read the device without command, open or SMART command failure.",
    "smartmon_device_smart_passed": "1 if the SMART overall health self-assessment passed.",
    "smartmon_reallocated_sectors": "Raw value of ATA attribute 5 Reallocated_Sector_Ct.",
    "smartmon_pending_sectors": "Raw value of ATA attribute 197 Current_Pending_Sector.",
    "smartmon_offline_uncorrectable_sectors": "Raw value of ATA attribute 198 Offline_Uncorrectable.",
    "smartmon_wear_used_percent": "Used SSD endurance: 100 minus Samsung Wear_Leveling_Count, or NVMe percentage_used.",
}

Sample = tuple[str, dict[str, str], float]
Runner = Callable[[list[str]], dict]


def run_smartctl(args: list[str]) -> dict:
    completed = subprocess.run(
        [SMARTCTL, "--json", *args], capture_output=True, text=True, timeout=120, check=False,
    )
    return json.loads(completed.stdout)


def device_samples(name: str, report: dict) -> list[Sample]:
    device = {"device": os.path.basename(name)}
    exit_status = report.get("smartctl", {}).get("exit_status", 1)
    passed = report.get("smart_status", {}).get("passed")
    read_ok = exit_status & READ_FAILURE_BITS == 0 and passed is not None
    samples: list[Sample] = [("smartmon_device_read_ok", device, float(read_ok))]
    if not read_ok:
        return samples

    labels = {
        **device,
        "model": report.get("model_name", ""),
        "serial": report.get("serial_number", ""),
    }
    samples.append(("smartmon_device_smart_passed", labels, float(passed)))
    for attribute in report.get("ata_smart_attributes", {}).get("table", []):
        metric = ATA_RAW_ATTRIBUTES.get(attribute["id"])
        if metric:
            samples.append((metric, labels, float(attribute["raw"]["value"])))
        if (attribute["id"], attribute["name"]) == SAMSUNG_WEAR:
            samples.append(("smartmon_wear_used_percent", labels, float(max(0, 100 - attribute["value"]))))
    nvme = report.get("nvme_smart_health_information_log")
    if nvme and "percentage_used" in nvme:
        samples.append(("smartmon_wear_used_percent", labels, float(nvme["percentage_used"])))
    return samples


def collect(smartctl: Runner, now: float) -> list[Sample]:
    devices = smartctl(["--scan"]).get("devices", [])
    samples: list[Sample] = [("smartmon_scan_devices", {}, float(len(devices)))]
    for entry in devices:
        try:
            report = smartctl(["--info", "--health", "--attributes", "--device", entry["type"], entry["name"]])
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(f"{entry['name']}: {error}", file=sys.stderr)
            report = {}
        samples += device_samples(entry["name"], report)
    samples.append(("smartmon_run_timestamp_seconds", {}, now))
    return samples


def escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def render(samples: list[Sample]) -> str:
    by_metric: dict[str, list[Sample]] = {}
    for sample in samples:
        by_metric.setdefault(sample[0], []).append(sample)
    lines = []
    for metric, rows in by_metric.items():
        lines += [f"# HELP {metric} {HELP[metric]}", f"# TYPE {metric} gauge"]
        for _, labels, value in rows:
            selector = ",".join(f'{key}="{escape(label)}"' for key, label in labels.items())
            text = str(int(value)) if value.is_integer() else repr(value)
            lines.append(f"{metric}{{{selector}}} {text}" if selector else f"{metric} {text}")
    return "\n".join(lines) + "\n"


def write_atomically(path: str, text: str) -> None:
    # node-exporter는 *.prom만 읽으므로 같은 폴더의 임시 파일은 반쯤 쓴 상태로 노출되지 않는다.
    descriptor, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".smartmon.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} OUTPUT.prom", file=sys.stderr)
        return 2
    write_atomically(sys.argv[1], render(collect(run_smartctl, time.time())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
