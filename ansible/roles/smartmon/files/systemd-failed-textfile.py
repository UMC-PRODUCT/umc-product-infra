#!/usr/bin/env python3
"""failed 상태인 systemd unit을 node-exporter textfile collector 형식으로 한 파일에 원자적으로 쓴다.

    systemd-failed-textfile.py /var/lib/node-exporter/textfile/systemd.prom

node-exporter의 systemd collector는 containerd 기본 AppArmor 프로필이 dbus 호출을 막아 쓰지 않는다.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time

SYSTEMCTL = "/usr/bin/systemctl"


# --plain이면 앞에 상태 표시(●)가 붙지 않지만, 다른 버전에서 붙어도 unit 이름만 고른다.
def failed_units(listing: str) -> list[str]:
    units = set()
    for line in listing.splitlines():
        for token in line.split():
            if token in ("●", "*"):
                continue
            if "." in token:
                units.add(token)
            break
    return sorted(units)


def render(units: list[str], now: float) -> str:
    lines = [
        "# HELP host_systemd_unit_failed 1 for each systemd unit in the failed state.",
        "# TYPE host_systemd_unit_failed gauge",
    ]
    for unit in units:
        escaped = unit.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'host_systemd_unit_failed{{name="{escaped}"}} 1')
    lines += [
        "# HELP host_systemd_failed_units Number of systemd units in the failed state.",
        "# TYPE host_systemd_failed_units gauge",
        f"host_systemd_failed_units {len(units)}",
        "# HELP host_systemd_run_timestamp_seconds Unix time when the failed unit collection finished.",
        "# TYPE host_systemd_run_timestamp_seconds gauge",
        f"host_systemd_run_timestamp_seconds {now:.0f}",
    ]
    return "\n".join(lines) + "\n"


def write_atomic(path: str, content: str) -> None:
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".systemd-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {argv[0]} OUTPUT.prom", file=sys.stderr)
        return 2
    listing = subprocess.run(
        [SYSTEMCTL, "list-units", "--all", "--state=failed", "--plain", "--full", "--no-legend", "--no-pager"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    write_atomic(argv[1], render(failed_units(listing), time.time()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
