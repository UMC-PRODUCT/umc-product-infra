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


def fake_smartctl(reports: dict[str, dict], calls: list[list[str]] | None = None):
    scans = {"--scan": fixture("scan.json"), "--scan-open": fixture("scan-open.json")}

    def run(args: list[str]) -> dict:
        if calls is not None:
            calls.append(args)
        if args[0] in scans:
            return scans[args[0]]
        return reports[args[-1]]
    return run


def rendered(reports: dict[str, dict]) -> str:
    return smartmon.render(smartmon.collect(fake_smartctl(reports), 1765000000.25))


REAL_DISKS = {"/dev/sda": "samsung-870-evo.json", "/dev/sdb": "seagate-st2000dm008.json"}
SDA = 'device="sda",model="Samsung SSD 870 EVO 500GB",serial="TEST-SDA-SERIAL"'
SDB = 'device="sdb",model="ST2000DM008-2UB102",serial="TEST-SDB-SERIAL"'


def real_disks() -> dict[str, dict]:
    return {name: fixture(file) for name, file in REAL_DISKS.items()}


# 픽스처는 운영 서버의 smartctl 7.2 --json 출력에서 serial과 WWN id만 바꾼 것이다.
# 디스크 출력은 -a로 받았고, 스크립트가 쓰는 --info --health --attributes 결과를 모두 담는다.
class SmartmonTextfileTests(unittest.TestCase):
    def test_samsung_ssd_and_seagate_hdd_become_textfile_samples(self) -> None:
        lines = rendered(real_disks()).splitlines()
        for expected in [
            "smartmon_scan_devices 2",
            'smartmon_device_read_ok{device="sda"} 1',
            'smartmon_device_read_ok{device="sdb"} 1',
            f"smartmon_device_smart_passed{{{SDA}}} 1",
            f"smartmon_device_smart_passed{{{SDB}}} 1",
            f"smartmon_reallocated_sectors{{{SDA}}} 0",
            f"smartmon_wear_used_percent{{{SDA}}} 1",
            f"smartmon_reallocated_sectors{{{SDB}}} 0",
            f"smartmon_pending_sectors{{{SDB}}} 0",
            f"smartmon_offline_uncorrectable_sectors{{{SDB}}} 0",
            "smartmon_run_timestamp_seconds 1765000000.25",
        ]:
            self.assertIn(expected, lines)
        # Samsung SSD에는 197/198이 없고, Seagate HDD는 마모 지표가 없다.
        self.assertFalse([line for line in lines if line.startswith('smartmon_pending_sectors{device="sda"')])
        self.assertFalse([line for line in lines if line.startswith('smartmon_wear_used_percent{device="sdb"')])

    def test_sata_disks_are_read_with_the_type_scan_open_detected(self) -> None:
        calls: list[list[str]] = []
        smartmon.collect(fake_smartctl(real_disks(), calls), 1.0)
        reads = [args for args in calls if args[0] not in ("--scan", "--scan-open")]
        # 운영 서버의 --scan은 두 SATA 디스크를 scsi로 적는다. 그 type으로 읽으면 ATA 속성이 빠진다.
        self.assertEqual(fixture("scan.json")["devices"][0]["type"], "scsi")
        self.assertEqual(
            [args[-3:] for args in reads],
            [["--device", "sat", "/dev/sda"], ["--device", "sat", "/dev/sdb"]],
        )

    def test_failing_disk_reports_its_verdict_even_when_smart_commands_fail(self) -> None:
        failing = fixture("seagate-st2000dm008.json")
        failing["smartctl"]["exit_status"] = 0b1100
        failing["smart_status"]["passed"] = False
        text = rendered({**real_disks(), "/dev/sdb": failing})
        self.assertIn('smartmon_device_read_ok{device="sdb"} 0', text)
        self.assertIn(f"smartmon_device_smart_passed{{{SDB}}} 0", text)
        self.assertNotIn(f"smartmon_reallocated_sectors{{{SDB}}}", text)

    def test_disk_scan_open_could_not_open_is_unreadable_without_a_second_read(self) -> None:
        scan_open = fixture("scan-open.json")
        scan_open["devices"][1]["open_error"] = "No such device"
        calls: list[list[str]] = []
        run = fake_smartctl({"/dev/sda": fixture("samsung-870-evo.json")}, calls)
        text = smartmon.render(smartmon.collect(lambda args: scan_open if args == ["--scan-open"] else run(args), 1.0))
        self.assertIn("smartmon_scan_devices 2", text)
        self.assertIn('smartmon_device_read_ok{device="sdb"} 0', text)
        self.assertNotIn('device="sdb",', text)
        self.assertFalse([args for args in calls if args[-1] == "/dev/sdb"])

    def test_unreadable_disk_reports_only_the_read_failure(self) -> None:
        text = rendered({**real_disks(), "/dev/sdb": fixture("open-failed.json")})
        self.assertIn('smartmon_device_read_ok{device="sdb"} 0', text)
        self.assertNotIn('device="sdb",', text)

    def test_smartctl_crash_on_one_disk_keeps_the_other(self) -> None:
        def run(args: list[str]) -> dict:
            if args == ["--scan-open"]:
                return fixture("scan-open.json")
            if args[-1] == "/dev/sdb":
                raise json.JSONDecodeError("Expecting value", "", 0)
            return fixture("samsung-870-evo.json")
        text = smartmon.render(smartmon.collect(run, 1.0))
        self.assertIn('smartmon_device_read_ok{device="sdb"} 0', text)
        self.assertIn(f"smartmon_device_smart_passed{{{SDA}}} 1", text)

    def test_attribute_177_of_other_vendors_is_not_wear(self) -> None:
        other = fixture("samsung-870-evo.json")
        other["model_name"] = "Other SSD 500GB"
        samples = smartmon.device_samples("/dev/sda", other)
        self.assertFalse([metric for metric, _, _ in samples if metric == "smartmon_wear_used_percent"])

    def test_nvme_percentage_used_is_wear(self) -> None:
        samples = smartmon.device_samples("/dev/nvme0", fixture("nvme.json"))
        wear = [value for metric, _, value in samples if metric == "smartmon_wear_used_percent"]
        self.assertEqual(wear, [4.0])

    def test_output_is_valid_exposition_format(self) -> None:
        promtool = shutil.which("promtool")
        if promtool is None:
            self.skipTest("promtool not installed")
        text = rendered(real_disks())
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

    # containerd 기본 AppArmor 프로필이 dbus 호출을 막아 systemd collector는 켜지 않고 textfile로 받는다.
    def test_failed_units_come_from_the_textfile_not_the_systemd_collector(self) -> None:
        values = node_exporter_values()
        self.assertNotIn("--collector.systemd", values["extraArgs"])
        self.assertNotIn("env", values)
        self.assertEqual(values["containerSecurityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertIs(values["containerSecurityContext"]["readOnlyRootFilesystem"], True)
        self.assertNotIn("extraHostVolumeMounts", values)
        service = (ROLE / "templates" / "umc-smartmon.service.j2").read_text(encoding="utf-8")
        self.assertIn("{{ smartmon_systemd_script_path }} {{ smartmon_textfile_dir }}/systemd.prom", service)


systemd_spec = importlib.util.spec_from_file_location(
    "systemd_failed_textfile", ROLE / "files" / "systemd-failed-textfile.py"
)
assert systemd_spec and systemd_spec.loader
systemd_failed = importlib.util.module_from_spec(systemd_spec)
systemd_spec.loader.exec_module(systemd_failed)


class SystemdFailedTextfileTests(unittest.TestCase):
    def test_no_failed_units_still_reports_zero_and_timestamp(self) -> None:
        text = systemd_failed.render(systemd_failed.failed_units(""), 1796544209)
        self.assertIn("host_systemd_failed_units 0\n", text)
        self.assertIn("host_systemd_run_timestamp_seconds 1796544209\n", text)
        self.assertNotIn("host_systemd_unit_failed{", text)

    def test_failed_units_are_listed_once_by_name(self) -> None:
        listing = (
            "umc-smartmon.service loaded failed failed Write SMART disk metrics\n"
            "logrotate.service    loaded failed failed Rotate log files\n"
            "umc-smartmon.service loaded failed failed Write SMART disk metrics\n"
        )
        text = systemd_failed.render(systemd_failed.failed_units(listing), 1)
        self.assertIn('host_systemd_unit_failed{name="logrotate.service"} 1\n', text)
        self.assertIn('host_systemd_unit_failed{name="umc-smartmon.service"} 1\n', text)
        self.assertIn("host_systemd_failed_units 2\n", text)

    def test_leading_status_marker_is_not_taken_as_a_unit(self) -> None:
        self.assertEqual(
            systemd_failed.failed_units("● foo.service loaded failed failed Foo\n"), ["foo.service"]
        )

    def test_output_passes_promtool_check_metrics(self) -> None:
        promtool = shutil.which("promtool")
        if promtool is None:
            self.skipTest("promtool not installed")
        text = systemd_failed.render(["a.service"], 1)
        result = subprocess.run([promtool, "check", "metrics"], check=False, input=text, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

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
