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
        for spec in (
            "ost,4",
            "ost,4,lustre",
            "bad,0",
            "../data,2",
            "missing_size",
            "ost2,2,",
            "ost2,2,lustre,extra",
            "ost2,2,../bad",
            "ost2,2,-bad",
        ):
            self.args.disk = ["ost,2", spec]
            with self.assertRaises((ValueError, vm.argparse.ArgumentTypeError)):
                vm.disk_plan(self.args, {"default": self.dir, "lustre": self.dir})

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
            subprocess.CompletedProcess([], 0),
            subprocess.CompletedProcess([], 0, "...status: done\n"),
            subprocess.CompletedProcess([], 3, "inactive\n"),
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(vm.wait_for_guest("lab"))
        sleep.assert_called_once_with(2)
        self.assertIn("BatchMode=yes", run.call_args_list[0].args[0])
        self.assertEqual(run.call_args_list[2].args[0][-1], "sudo -n true")
        self.assertEqual(
            run.call_args_list[3].args[0][-1], "sudo -n cloud-init status --wait --long"
        )

    @patch.object(vm.subprocess, "run")
    def test_guest_wait_no_sudo(self, run):
        run.side_effect = [
            subprocess.CompletedProcess([], 0),
            subprocess.CompletedProcess([], 1, "", "sudo: a password is required\n"),
        ]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            io.StringIO()
        ) as err:
            self.assertFalse(vm.wait_for_guest("lab"))
        self.assertIn("passwordless sudo is unavailable", err.getvalue())
        self.assertEqual(run.call_count, 2)

    @patch.object(vm.subprocess, "run")
    def test_failed_cloud_init(self, run):
        for code, state in [(1, "error"), (2, "done"), (0, "disabled")]:
            run.side_effect = [
                subprocess.CompletedProcess([], 0),
                subprocess.CompletedProcess([], 0),
                subprocess.CompletedProcess([], code, f"status: {state}\n"),
            ]
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(
                ValueError
            ):
                vm.wait_for_guest("lab")

    @patch.object(vm.subprocess, "run")
    def test_guest_timeouts(self, run):
        for stage in (
            [],
            [subprocess.CompletedProcess([], 0)],
            [subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 0)],
        ):
            run.side_effect = stage + [subprocess.TimeoutExpired("ssh", 1)]
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(
                TimeoutError
            ):
                vm.wait_for_guest("lab")

    def _make_numa_sysfs(self, nodes, name="node"):
        root = self.dir / name
        root.mkdir()
        (root / "online").write_text(",".join(map(str, sorted(nodes))) + "\n")
        for node, (cpulist, free_gib, file_gib, total_gib) in nodes.items():
            ndir = root / f"node{node}"
            ndir.mkdir()
            (ndir / "cpulist").write_text(cpulist + "\n")
            (ndir / "meminfo").write_text(
                f"Node {node} MemTotal: {total_gib << 20} kB\n"
                f"Node {node} MemFree: {free_gib << 20} kB\n"
                f"Node {node} Active(file): 0 kB\n"
                f"Node {node} Inactive(file): {file_gib << 20} kB\n"
            )
        return root

    def test_numa_resolution(self):
        root = self._make_numa_sysfs(
            {
                0: ("0-15,32-47", 20, 10, 64),
                1: ("16-31,48-63", 40, 15, 64),
                2: ("64-71", 50, 0, 0),
            }
        )
        args = vm.arguments(["-n", "lab", "-i", "rocky10", "-c", "8", "-m", "16"])
        self.assertEqual(vm.resolve_numa(args, root), (1, "16-31,48-63"))

        args_explicit = vm.arguments(["-n", "lab", "-i", "rocky10", "--numa", "0"])
        self.assertEqual(vm.resolve_numa(args_explicit, root), (0, "0-15,32-47"))

        args_none = vm.arguments(["-n", "lab", "-i", "rocky10", "--numa", "none"])
        self.assertIsNone(vm.resolve_numa(args_none, root))

        args_big = vm.arguments(["-n", "lab", "-i", "rocky10", "-c", "64", "-m", "16"])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIsNone(vm.resolve_numa(args_big, root))
        self.assertIn("no single NUMA node fits", err.getvalue())

        args_missing = vm.arguments(["-n", "lab", "-i", "rocky10", "--numa", "9"])
        with self.assertRaisesRegex(ValueError, "not available"):
            vm.resolve_numa(args_missing, root)

        args_memless = vm.arguments(["-n", "lab", "-i", "rocky10", "--numa", "2"])
        with self.assertRaisesRegex(ValueError, "no local memory"):
            vm.resolve_numa(args_memless, root)

        single = self._make_numa_sysfs({0: ("0-15", 40, 0, 64)}, name="single")
        self.assertIsNone(vm.resolve_numa(args, single))
        self.assertEqual(vm.resolve_numa(args_explicit, single), (0, "0-15"))

    @patch.object(vm, "output", return_value="rhel10-unknown")
    def test_numa_and_multiqueue_command(self, output):
        args = vm.arguments(["-n", "lab", "-i", "rocky10", "-c", "8"])
        disks = vm.disk_plan(args, self.dir)
        cmd = vm.install_command(args, self.img, disks, "meta", numa=(0, "0-23,144-167"))
        self.assertEqual(cmd[cmd.index("--vcpus") + 1], "8,cpuset=0-23,,144-167")
        self.assertEqual(
            cmd[cmd.index("--cputune") + 1], "emulatorpin.cpuset=0-23,,144-167"
        )
        self.assertEqual(
            cmd[cmd.index("--numatune") + 1], "memory.mode=strict,memory.nodeset=0"
        )
        self.assertEqual(
            cmd[cmd.index("--network") + 1],
            "network=default,model=virtio,driver.name=vhost,driver.queues=8,"
            "xpath0.set=./driver/@rx_queue_size,xpath0.value=1024",
        )
        self.assertNotIn("--iothreads", cmd)

        args_disks = vm.arguments(
            [
                "-n",
                "oss1",
                "-i",
                "rocky10",
                "-c",
                "8",
                "--disk",
                "ost0,32",
                "--disk",
                "ost1,32",
            ]
        )
        oss_disks = vm.disk_plan(args_disks, self.dir)
        cmd_oss = vm.install_command(
            args_disks, self.img, oss_disks, "meta", numa=(0, "0-23,144-167")
        )
        self.assertEqual(cmd_oss[cmd_oss.index("--iothreads") + 1], "2")
        self.assertEqual(
            cmd_oss[cmd_oss.index("--cputune") + 1],
            "emulatorpin.cpuset=0-23,,144-167,"
            "iothreadpin0.iothread=1,iothreadpin0.cpuset=0-23,,144-167,"
            "iothreadpin1.iothread=2,iothreadpin1.cpuset=0-23,,144-167",
        )
        disk_args = [
            cmd_oss[i + 1] for i, tok in enumerate(cmd_oss) if tok == "--disk"
        ]
        self.assertEqual(len(disk_args), 3)
        self.assertNotIn("cache=none", disk_args[0])
        self.assertNotIn("driver.iothread=", disk_args[0])
        self.assertIn("serial=ost0,discard=unmap,cache=none,io=native,driver.iothread=1", disk_args[1])
        self.assertIn("serial=ost1,discard=unmap,cache=none,io=native,driver.iothread=2", disk_args[2])

        args_q1 = vm.arguments(["-n", "lab", "-i", "rocky10", "-c", "4", "--queues", "1"])
        cmd_q1 = vm.install_command(args_q1, self.img, disks, "meta", numa=None)
        self.assertEqual(cmd_q1[cmd_q1.index("--vcpus") + 1], "4")
        self.assertNotIn("--cputune", cmd_q1)
        self.assertNotIn("--numatune", cmd_q1)
        self.assertNotIn("driver.queues=", cmd_q1[cmd_q1.index("--network") + 1])

    def test_numa_and_queues_validation(self):
        base = ["-n", "lab", "-i", "rocky10"]
        for flags in (["--numa", "-1"], ["--numa", "foo"], ["--queues", "0"], ["--queues", "257"]):
            with self.subTest(flags=flags), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    vm.arguments(base + flags)
                self.assertEqual(error.exception.code, 2)

    @patch.object(vm, "output", return_value="rhel10-unknown")
    def test_disk_non_default_pool(self, output):
        default_dir = self.dir / "default"
        lustre_dir = self.dir / "lustre"
        default_dir.mkdir()
        lustre_dir.mkdir()
        args = vm.arguments(
            [
                "-n",
                "oss1",
                "-i",
                "rocky10",
                "--disk",
                "mgt,4",
                "--disk",
                "ost0,2,lustre",
                "--disk",
                "ost1,3,lustre",
            ]
        )
        pools = {"default": default_dir, "lustre": lustre_dir}
        disks = vm.disk_plan(args, pools)
        self.assertEqual(disks[""], (default_dir / "oss1.qcow2", 128))
        self.assertEqual(disks["mgt"], (default_dir / "oss1-mgt.raw", 4))
        self.assertEqual(disks["ost0"], (lustre_dir / "oss1-ost0.raw", 2))
        self.assertEqual(disks["ost1"], (lustre_dir / "oss1-ost1.raw", 3))

        cmd = vm.install_command(args, self.img, disks, "meta")
        disk_args = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--disk"]
        self.assertIn(f"path={default_dir / 'oss1.qcow2'},", disk_args[0])
        self.assertIn(f"path={default_dir / 'oss1-mgt.raw'},", disk_args[1])
        self.assertIn(f"path={lustre_dir / 'oss1-ost0.raw'},", disk_args[2])
        self.assertIn(f"path={lustre_dir / 'oss1-ost1.raw'},", disk_args[3])

        # Existing file in non-default pool is rejected.
        (lustre_dir / "oss1-ost0.raw").write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            vm.disk_plan(args, pools)
        (lustre_dir / "oss1-ost0.raw").unlink()

        # Comma in a non-default pool path is rejected before calling virt-install.
        comma_dir = self.dir / "bad,pool"
        comma_dir.mkdir()
        comma_disks = vm.disk_plan(args, {"default": default_dir, "lustre": comma_dir})
        with self.assertRaisesRegex(ValueError, "must not contain commas"):
            vm.install_command(args, self.img, comma_disks, "meta")

    def test_pool_paths_validation(self):
        default_dir = self.dir / "default"
        lustre_dir = self.dir / "lustre"
        default_dir.mkdir()
        lustre_dir.mkdir()
        calls = []

        def fake(*cmd):
            calls.append(cmd)
            if cmd[0] == "pool-list":
                return "default\nlustre\nblockpool"
            if cmd == ("pool-dumpxml", "default"):
                return f'<pool type="dir"><target><path>{default_dir}</path></target></pool>'
            if cmd == ("pool-dumpxml", "lustre"):
                return f'<pool type="dir"><target><path>{lustre_dir}</path></target></pool>'
            if cmd == ("pool-dumpxml", "blockpool"):
                return '<pool type="logical"><target><path>/dev/vg0</path></target></pool>'
            raise AssertionError(cmd)

        with patch.object(vm, "virsh", side_effect=fake):
            resolved = vm.pool_paths(["default", "lustre", "lustre"])
            self.assertEqual(resolved, {"default": default_dir, "lustre": lustre_dir})
            self.assertEqual(
                calls,
                [
                    ("pool-list", "--name"),
                    ("pool-dumpxml", "default"),
                    ("pool-dumpxml", "lustre"),
                ],
            )
            with self.assertRaisesRegex(ValueError, "not active"):
                vm.pool_paths(["default", "missing"])
            with self.assertRaisesRegex(ValueError, "local directory"):
                vm.pool_paths(["default", "blockpool"])

    def test_prepare_disks_multi_pool_and_rollback(self):
        default_dir = self.dir / "default"
        lustre_dir = self.dir / "lustre"
        default_dir.mkdir()
        lustre_dir.mkdir()
        source = self.dir / "source.raw"
        source.write_bytes(b"x" * 4096)

        args = vm.arguments(
            ["-n", "oss1", "-i", str(source), "-s", "1", "--disk", "ost0,2,lustre"]
        )
        disks = vm.disk_plan(args, {"default": default_dir, "lustre": lustre_dir})

        # Verify each os.link stays within the same parent directory (same filesystem).
        orig_link = vm.os.link
        linked_parents = []

        def checked_link(src, dst):
            linked_parents.append((Path(src).parent.parent, Path(dst).parent))
            return orig_link(src, dst)

        with patch.object(vm.os, "link", side_effect=checked_link):
            vm.prepare_disks(vm.resolve(str(source), None), disks)
        for src_parent, dst_parent in linked_parents:
            self.assertEqual(src_parent.resolve(), dst_parent.resolve())
        self.assertEqual([p.name for p in default_dir.iterdir()], ["oss1.qcow2"])
        self.assertEqual([p.name for p in lustre_dir.iterdir()], ["oss1-ost0.raw"])
        self.assertEqual((lustre_dir / "oss1-ost0.raw").stat().st_size, 2 << 30)

        # If a non-default pool disk appears before publish, roll back the root disk.
        args2 = vm.arguments(
            ["-n", "oss2", "-i", str(source), "-s", "1", "--disk", "ost2,2,lustre"]
        )
        disks2 = vm.disk_plan(args2, {"default": default_dir, "lustre": lustre_dir})
        (lustre_dir / "oss2-ost2.raw").write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            vm.prepare_disks(vm.resolve(str(source), None), disks2)
        self.assertFalse((default_dir / "oss2.qcow2").exists())
        self.assertEqual((lustre_dir / "oss2-ost2.raw").read_bytes(), b"keep")

    def test_multi_pool_dry_run_and_refresh(self):
        default_dir = self.dir / "default"
        lustre_dir = self.dir / "lustre"
        default_dir.mkdir()
        lustre_dir.mkdir()

        def fake(*cmd):
            if cmd[0] == "pool-list":
                return "default\nlustre"
            if cmd == ("pool-dumpxml", "default"):
                return f'<pool type="dir"><target><path>{default_dir}</path></target></pool>'
            if cmd == ("pool-dumpxml", "lustre"):
                return f'<pool type="dir"><target><path>{lustre_dir}</path></target></pool>'
            return {"list": "", "net-list": "default"}[cmd[0]]

        base = [
            "-n",
            "oss1",
            "-i",
            "rocky10",
            "--disk",
            "ost0,32,lustre",
            "--disk",
            "ost1,32,lustre",
        ]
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
        ), contextlib.redirect_stdout(
            io.StringIO()
        ) as log:
            vm.main([*base, "--dry-run"])
            out = log.getvalue()
            self.assertIn(str(default_dir / "oss1.qcow2"), out)
            self.assertIn(str(lustre_dir / "oss1-ost0.raw"), out)
            self.assertIn(str(lustre_dir / "oss1-ost1.raw"), out)
            run.assert_not_called()

        with patch.object(vm, "virsh", side_effect=fake), patch.object(
            vm, "resolve", return_value=self.img
        ), patch.object(vm, "validate_cloud"), patch.object(
            vm.shutil, "which", return_value="tool"
        ), patch.object(
            vm, "output", return_value="rhel10-unknown"
        ), patch.object(
            vm, "prepare_disks"
        ), patch.object(
            vm, "wait_for_ip", return_value="192.0.2.10"
        ), patch.object(
            vm, "update_ssh_config"
        ), patch.object(
            vm.subprocess, "run"
        ) as run, contextlib.redirect_stdout(
            io.StringIO()
        ):
            vm.main(base)
            refresh_calls = [
                call.args[0]
                for call in run.call_args_list
                if call.args[0][0] == "virsh" and "pool-refresh" in call.args[0]
            ]
            self.assertEqual(
                refresh_calls,
                [
                    ["virsh", "-c", vm.URI, "pool-refresh", "default"],
                    ["virsh", "-c", vm.URI, "pool-refresh", "lustre"],
                ],
            )

    def test_validate_cloud_header(self):
        cfg = self.dir / "user-data.yaml"
        body = "chpasswd:\n  list: |\n    admin:secret\n"
        for good in ("#cloud-config\n", "#cloud-config  \r\n"):
            cfg.write_text(good + body)
            vm.validate_cloud(cfg)
        for bad in (
            body,
            "\n#cloud-config\n" + body,
            " #cloud-config\n" + body,
            "#cloud-config-archive\n" + body,
            "",
        ):
            cfg.write_text(bad)
            with self.assertRaisesRegex(ValueError, "#cloud-config"):
                vm.validate_cloud(cfg)
        cfg.write_text("#cloud-config\nusers:\n  - name: admin\n")
        with self.assertRaisesRegex(ValueError, "SSH public key or password"):
            vm.validate_cloud(cfg)
