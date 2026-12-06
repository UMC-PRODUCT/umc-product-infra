from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "ansible" / "roles" / "smartmon"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "smartctl"
PROMETHEUS_APP = ROOT / "argocd" / "applications" / "platform" / "observability" / "prometheus.yaml"

spec = importlib.util.spec_from_file_location("smartmon_textfile", ROLE / "files" / "smartmon-textfile.py")
assert spec and spec.loader
smartmon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smartmon)


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def fake_smartctl(reports: dict[str, dict]):
    def run(args: list[str]) -> dict:
        if args == ["--scan"]:
            return fixture("scan.json")
        return reports[args[-1]]
    return run


def rendered(reports: dict[str, dict]) -> str:
    return smartmon.render(smartmon.collect(fake_smartctl(reports), 1765000000.25))


SDA = 'device="sda",model="Samsung SSD 870 EVO 500GB",serial="S6PXNM0T000000A"'
SDB = 'device="sdb",model="ST2000DM008-2FR102",serial="ZFL00000"'


# 운영 서버의 Samsung 870 EVO(sda)와 Seagate ST2000DM008(sdb)을 smartctl 7.2 JSON 그대로 읽는다.
class SmartmonTextfileTests(unittest.TestCase):
    def test_samsung_ssd_and_seagate_hdd_become_textfile_samples(self) -> None:
        lines = rendered({
            "/dev/sda": fixture("samsung-870-evo.json"),
            "/dev/sdb": fixture("seagate-st2000dm008.json"),
        }).splitlines()
        for expected in [
            "smartmon_scan_devices 2",
            'smartmon_device_read_ok{device="sda"} 1',
            'smartmon_device_read_ok{device="sdb"} 1',
            f"smartmon_device_smart_passed{{{SDA}}} 1",
            f"smartmon_device_smart_passed{{{SDB}}} 1",
            f"smartmon_reallocated_sectors{{{SDA}}} 0",
            f"smartmon_wear_used_percent{{{SDA}}} 7",
            f"smartmon_reallocated_sectors{{{SDB}}} 8",
            f"smartmon_pending_sectors{{{SDB}}} 2",
            f"smartmon_offline_uncorrectable_sectors{{{SDB}}} 2",
            "smartmon_run_timestamp_seconds 1765000000.25",
        ]:
            self.assertIn(expected, lines)
        # Samsung SSD에는 197/198이 없고, Seagate의 177 이외 속성은 마모로 읽지 않는다.
        self.assertFalse([line for line in lines if line.startswith("smartmon_pending_sectors{device=\"sda\"")])
        self.assertFalse([line for line in lines if line.startswith("smartmon_wear_used_percent{device=\"sdb\"")])

    def test_failing_disk_is_read_but_not_passed(self) -> None:
        failing = fixture("seagate-st2000dm008.json")
        failing["smartctl"]["exit_status"] = 8
        failing["smart_status"]["passed"] = False
        text = rendered({"/dev/sda": fixture("samsung-870-evo.json"), "/dev/sdb": failing})
        self.assertIn('smartmon_device_read_ok{device="sdb"} 1', text)
        self.assertIn(f"smartmon_device_smart_passed{{{SDB}}} 0", text)

    def test_unreadable_disk_reports_only_the_read_failure(self) -> None:
        text = rendered({"/dev/sda": fixture("samsung-870-evo.json"), "/dev/sdb": fixture("open-failed.json")})
        self.assertIn('smartmon_device_read_ok{device="sdb"} 0', text)
        self.assertNotIn('device="sdb",', text)

    def test_smartctl_crash_on_one_disk_keeps_the_other(self) -> None:
        def run(args: list[str]) -> dict:
            if args == ["--scan"]:
                return fixture("scan.json")
            if args[-1] == "/dev/sdb":
                raise json.JSONDecodeError("Expecting value", "", 0)
            return fixture("samsung-870-evo.json")
        text = smartmon.render(smartmon.collect(run, 1.0))
        self.assertIn('smartmon_device_read_ok{device="sdb"} 0', text)
        self.assertIn(f"smartmon_device_smart_passed{{{SDA}}} 1", text)

    def test_nvme_percentage_used_is_wear(self) -> None:
        samples = smartmon.device_samples("/dev/nvme0", fixture("nvme.json"))
        wear = [value for metric, _, value in samples if metric == "smartmon_wear_used_percent"]
        self.assertEqual(wear, [4.0])

    def test_output_is_valid_exposition_format(self) -> None:
        promtool = shutil.which("promtool")
        if promtool is None:
            self.skipTest("promtool not installed")
        text = rendered({
            "/dev/sda": fixture("samsung-870-evo.json"),
            "/dev/sdb": fixture("seagate-st2000dm008.json"),
        })
        result = subprocess.run(
            [promtool, "check", "metrics"], input=text, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_write_replaces_the_file_and_leaves_no_temporary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "smartmon.prom")
            smartmon.write_atomically(path, "old\n")
            smartmon.write_atomically(path, "new\n")
            self.assertEqual(os.listdir(directory), ["smartmon.prom"])
            self.assertEqual(Path(path).read_text(encoding="utf-8"), "new\n")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)


def node_exporter_values() -> dict:
    application = yaml.safe_load(PROMETHEUS_APP.read_text(encoding="utf-8"))
    return application["spec"]["source"]["helm"]["valuesObject"]["prometheus-node-exporter"]


# Ansible이 쓰는 경로와 DaemonSet이 읽는 경로가 어긋나면 지표가 조용히 사라진다.
class SmartmonWiringContractTests(unittest.TestCase):
    def test_node_exporter_reads_the_directory_the_role_writes(self) -> None:
        defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text(encoding="utf-8"))
        args = node_exporter_values()["extraArgs"]
        self.assertIn(f"--collector.textfile.directory=/host/root{defaults['smartmon_textfile_dir']}", args)
        service = (ROLE / "templates" / "umc-smartmon.service.j2").read_text(encoding="utf-8")
        self.assertIn("{{ smartmon_textfile_dir }}/smartmon.prom", service)
        self.assertIn("ReadWritePaths={{ smartmon_textfile_dir }}", service)

    def test_systemd_collector_reaches_the_host_bus_without_new_privileges(self) -> None:
        values = node_exporter_values()
        self.assertIn("--collector.systemd", values["extraArgs"])
        self.assertEqual(
            values["env"]["DBUS_SYSTEM_BUS_ADDRESS"], "unix:path=/host/root/run/dbus/system_bus_socket"
        )
        self.assertEqual(values["containerSecurityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertIs(values["containerSecurityContext"]["readOnlyRootFilesystem"], True)
        self.assertNotIn("extraHostVolumeMounts", values)

    def test_overriding_extra_args_keeps_the_filesystem_excludes(self) -> None:
        args = node_exporter_values()["extraArgs"]
        prefixes = [arg.split("=", 1)[0] for arg in args]
        self.assertIn("--collector.filesystem.mount-points-exclude", prefixes)
        self.assertIn("--collector.filesystem.fs-types-exclude", prefixes)

    def test_smartctl_install_skips_mail_recommends(self) -> None:
        tasks = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text(encoding="utf-8"))
        apt = next(task["ansible.builtin.apt"] for task in tasks if "ansible.builtin.apt" in task)
        self.assertEqual(apt["name"], "smartmontools")
        self.assertIs(apt["install_recommends"], False)


if __name__ == "__main__":
    unittest.main()
