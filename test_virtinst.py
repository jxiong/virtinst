"""Offline provisioning checks. Never contact the host's libvirt daemon."""

import contextlib
import hashlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

loader = SourceFileLoader("wrapper", str(Path(__file__).with_name("virtinst")))
vm = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(vm)


class ProvisionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.args = vm.arguments(
            ["--name", "lab", "--image", "rocky10", "--disk", "ost,2", "--size", "1"]
        )
        self.img = vm.Image(
            "rocky10",
            "10.3",
            "https://example.org/base",
            "a" * 64,
            "rhel10-unknown",
            True,
        )

    def test_catalog_urls(self):
        for flags in ("-L", "-L -v", "-Lv", "-L rocky -v", "-L --verbose"):
            with self.subTest(flags=flags), patch.object(
                vm, "catalog", return_value=[self.img]
            ), contextlib.redirect_stdout(io.StringIO()) as log:
                vm.main(flags.split())
                self.assertIn("rocky10", log.getvalue())
                self.assertEqual(self.img.url in log.getvalue(), flags != "-L")

    def test_existing_disks(self):
        for name in ("lab.qcow2", "lab-ost.raw"):
            path = self.dir / name
            path.write_bytes(b"keep")
            with self.assertRaises(FileExistsError):
                vm.disk_plan(self.args, self.dir)
            self.assertEqual(path.read_bytes(), b"keep")
            path.unlink()
        (self.dir / "lab.qcow2").symlink_to(self.dir / "missing")
        with self.assertRaises(FileExistsError):
            vm.disk_plan(self.args, self.dir)

    def test_invalid_disk(self):
        for spec in ("ost,4", "bad,0", "../data,2"):
            self.args.disk = ["ost,2", spec]
            with self.assertRaises((ValueError, vm.argparse.ArgumentTypeError)):
                vm.disk_plan(self.args, self.dir)

    def test_checksum_before_publish(self):
        def download(cmd, check):
            self.assertEqual(cmd[0], "curl")
            Path(cmd[-2]).write_bytes(b"incomplete")

        with patch.object(vm.subprocess, "run", side_effect=download):
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                vm.prepare_disks(self.img, vm.disk_plan(self.args, self.dir))
        self.assertEqual(list(self.dir.iterdir()), [])
        with self.assertRaises(ValueError):
            vm.resolve(self.img.url, None)

    def test_flatten_relative_overlay(self):
        src = self.dir / "source"
        src.mkdir()
        (src / "base").write_bytes(b"X" * 4096)
        subprocess.run(
            [
                "qemu-img",
                "create",
                "-q",
                "-f",
                "qcow2",
                "-F",
                "raw",
                "-b",
                "base",
                "overlay",
            ],
            cwd=src,
            check=True,
        )
        overlay = src / "overlay"
        digest = hashlib.sha256(overlay.read_bytes()).hexdigest()
        vm.prepare_disks(
            vm.resolve(str(overlay), digest), vm.disk_plan(self.args, self.dir)
        )
        info = json.loads(
            vm.output("qemu-img", "info", "--output=json", self.dir / "lab.qcow2")
        )
        self.assertNotIn("backing-filename", info)
        self.assertEqual(info["virtual-size"], 1 << 30)
        self.assertEqual((self.dir / "lab-ost.raw").stat().st_size, 2 << 30)

    def test_existing_file_after_planning(self):
        disks = vm.disk_plan(self.args, self.dir)
        source = self.dir / "source.raw"
        source.write_bytes(b"x" * 4096)
        root, _ = disks[""]
        root.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            vm.prepare_disks(vm.resolve(str(source), None), disks)
        self.assertEqual(root.read_bytes(), b"keep")
        self.assertFalse((self.dir / "lab-ost.raw").exists())

    def test_rocky_vault(self):
        missing = HTTPError("test", 404, "missing", {}, None)
        sums = "SHA256 (Rocky-9-GenericCloud-Base.latest.x86_64.qcow2) = " + "b" * 64
        with patch.object(vm, "fetch", side_effect=[missing, sums]):
            img = vm.resolve("rocky9.4", None)
        self.assertIn("/vault/rocky/9.4/", img.url)
        self.assertEqual(img.digest, "b" * 64)
        self.assertFalse(img.uefi)

    @patch.object(vm, "output", return_value="rhel10-unknown")
    def test_devices(self, output):
        self.args.share = [f"{self.dir}:srcs"]
        disks = vm.disk_plan(self.args, self.dir)
        cmd = vm.install_command(self.args, self.img, disks, "meta")
        self.assertIn("serial=ost", " ".join(cmd))
        self.assertIn("driver.type=virtiofs", " ".join(cmd))
        self.assertIn("firmware=efi", " ".join(cmd))
        self.args.share *= 2
        with self.assertRaises(ValueError):
            vm.install_command(self.args, self.img, disks, "meta")

    @patch.object(vm, "output", return_value="rhel10-unknown")
    def test_memory_gib(self, output):
        for flags, mib in [
            ([], "16384"),
            (["-m", "8"], "8192"),
            (["--memory", "3"], "3072"),
        ]:
            with self.subTest(flags=flags):
                args = vm.arguments(["-n", "lab", "-i", "rocky10", *flags])
                disks = vm.disk_plan(args, self.dir)
                cmd = vm.install_command(args, self.img, disks, "meta")
                self.assertEqual(cmd[cmd.index("--memory") + 1], mib)

    def test_memory_and_mac(self):
        mac = "52:54:00:12:34:56"
        base = ["-n", "lab", "-i", "rocky10"]
        args = vm.arguments(base + ["-m", "8", "--mac", mac])
        self.assertEqual((args.memory, args.mac), (8, mac))
        for flags in (["-r", "8"], ["-m", mac], ["-m", "0"], ["--memory", "1.5"]):
            with self.subTest(flags=flags), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    vm.arguments(base + flags)
                self.assertEqual(error.exception.code, 2)

    def test_dry_run(self):
        def fake(*cmd):
            return {
                "pool-list": "default",
                "pool-dumpxml": f'<pool type="dir"><target><path>{self.dir}</path></target></pool>',
                "list": "",
                "net-list": "default",
            }[cmd[0]]

        with patch.object(vm, "virsh", side_effect=fake), patch.object(
            vm, "resolve", return_value=self.img
        ), patch.object(vm, "validate_cloud"), patch.object(
            vm.shutil, "which", return_value="tool"
        ), patch.object(
            vm, "output", return_value="rhel10-unknown"
        ), patch.object(
            vm.subprocess, "run"
        ) as run, patch.object(
            vm, "update_ssh_config"
        ) as ssh, contextlib.redirect_stdout(
            io.StringIO()
        ) as log:
            vm.main(["-n", "lab", "-i", "rocky10", "--dry-run"])
            self.assertIn(str(self.dir / "lab.qcow2"), log.getvalue())
            run.assert_not_called()
            ssh.assert_not_called()
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_ssh_mapping(self):
        with patch.object(vm.Path, "home", return_value=self.dir):
            vm.update_ssh_config("lab", "192.0.2.1")
            cfg = self.dir / ".ssh/config"
            guests = cfg.parent / "kvm.d"
            vm.update_ssh_config("other", "192.0.2.3")
            vm.update_ssh_config("lab", "192.0.2.2")
            self.assertEqual(cfg.read_text(), "Include ~/.ssh/kvm.d/*.conf\n")
            self.assertEqual(
                (guests / "lab.conf").read_text(),
                "Host lab\n    HostName 192.0.2.2\n    StrictHostKeyChecking accept-new\n",
            )
            self.assertIn("192.0.2.3", (guests / "other.conf").read_text())
            for file in (cfg, guests / "lab.conf"):
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(guests.stat().st_mode & 0o777, 0o700)

    def test_ssh_include_order(self):
        cfg = self.dir / ".ssh/config"
        cfg.parent.mkdir()
        original = (
            b"Host lab\n    User root\n    HostName 192.0.2.1\nhost *\n    Port 2222"
        )
        cfg.write_bytes(original)
        with patch.object(vm.Path, "home", return_value=self.dir):
            vm.update_ssh_config("lab", "192.0.2.2")
            self.assertEqual(
                cfg.read_bytes(), b"Include ~/.ssh/kvm.d/*.conf\n" + original
            )
            # ssh -F expands ~ using the actual account, not the test home.
            cfg.write_text(
                f'include "{cfg.parent}/kvm.d/*.conf" # guests\n' + original.decode()
            )
            before = cfg.read_bytes()
            vm.update_ssh_config("lab", "192.0.2.3")
            self.assertEqual(cfg.read_bytes(), before)
            options = vm.output("ssh", "-G", "-T", "-F", cfg, "lab").splitlines()
            for option in ("hostname 192.0.2.3", "user root", "port 2222"):
                self.assertIn(option, options)

    @patch.object(vm.time, "sleep")
    def test_timeout(self, sleep):
        with patch.object(vm, "virsh", return_value="running"):
            with self.assertRaises(TimeoutError):
                vm.wait_for_ip("lab")

    def test_wait_option(self):
        base = ["-n", "lab", "-i", "rocky10"]
        self.assertFalse(vm.arguments(base).wait)
        for flag in ("-w", "--wait"):
            self.assertTrue(vm.arguments(base + [flag]).wait)

    @patch.object(vm.time, "sleep")
    @patch.object(vm.subprocess, "run")
    def test_guest_wait(self, run, sleep):
        run.side_effect = [
            subprocess.CompletedProcess([], 255, "", "connection refused"),
            subprocess.CompletedProcess([], 0),
            subprocess.CompletedProcess([], 0, "...status: done\n"),
            subprocess.CompletedProcess([], 3, "inactive\n"),
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            vm.wait_for_guest("lab")
        sleep.assert_called_once_with(2)
        self.assertIn("BatchMode=yes", run.call_args_list[0].args[0])
        self.assertIn(
            "cloud-init status --wait --long", run.call_args_list[2].args[0][-1]
        )

    @patch.object(vm.subprocess, "run")
    def test_failed_cloud_init(self, run):
        for code, state in [(1, "error"), (2, "done"), (0, "disabled")]:
            run.side_effect = [
                subprocess.CompletedProcess([], 0),
                subprocess.CompletedProcess([], code, f"status: {state}\n"),
            ]
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(
                ValueError
            ):
                vm.wait_for_guest("lab")

    @patch.object(vm.subprocess, "run")
    def test_guest_timeouts(self, run):
        for stage in ([], [subprocess.CompletedProcess([], 0)]):
            run.side_effect = stage + [subprocess.TimeoutExpired("ssh", 1)]
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(
                TimeoutError
            ):
                vm.wait_for_guest("lab")
