"""Exercise rendered memory probes without sudo, systemd or live sysctls."""
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
render = runpy.run_path(str(ROOT / "configure.py"))["render"]
SETTINGS = json.loads((ROOT / "settings.example.json").read_text())


class MemoryTest(unittest.TestCase):
    def test_no_implicit_boot_test_authentication(self):
        for role in ("head", "worker"):
            script = render(SETTINGS, role)["spark-boot-test.sh"]
            self.assertNotRegex(script, r"\bsudo\b")
            self.assertIn("--no-ask-password", script)
            self.assertIn("scope=(--user)", script)

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires Bash")
    def test_boot_test_launch(self):
        # Only the mock dispatcher is on PATH. Never start a unit or touch modules.
        with tempfile.TemporaryDirectory() as tmp:
            dispatch = Path(tmp) / "systemd-run"
            dispatch.write_text("#!/bin/bash\nprintf '%s\\0' \"$@\"\n")
            dispatch.chmod(0o700)
            for role in ("head", "worker"):
                script = render(SETTINGS, role)["spark-boot-test.sh"]
                script = 'loginctl() { echo "$linger"; }\n' + script.replace("EUID", "test_uid")
                unit = SETTINGS[role] + "-boot-test"
                for uid, mode, status in [(1000, [], 0), (1000, ["trim"], 1),
                                          (1000, ["invalid"], 2), (0, ["trim"], 0),
                                          (0, ["baseline"], 0), (0, ["trim", "extra"], 2)]:
                    with self.subTest(role=role, uid=uid, mode=mode):
                        got = subprocess.run(
                            ["/bin/bash", "-c", script, "probe", *mode],
                            env={"PATH": tmp, "test_uid": str(uid), "linger": "no"},
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
                        self.assertEqual(got.returncode, status, got.stderr)
                        if status:
                            self.assertEqual(got.stdout, "")
                            continue
                        args = got.stdout.rstrip("\0").split("\0")
                        self.assertEqual("--user" in args, uid != 0)
                        self.assertEqual("Keep a session open" in got.stderr, uid != 0)
                        self.assertIn("--no-ask-password", args)
                        self.assertIn("--unit=" + unit, args)
                        self.assertEqual(args[-2:], [unit, *(mode or ["baseline"])])
                        subprocess.run(["/bin/bash", "-nc", args[-3]], check=True)

    def test_rendered_probes_identify_running_kernel(self):
        for role in ("head", "worker"):
            files = render(SETTINGS, role)
            for name in ("spark-boot-test.sh", "spark-retest.sh", "spark-reserves.sh"):
                self.assertIn("uname -r", files[name])
                self.assertIn("getconf PAGESIZE", files[name])
                self.assertIn("== " + SETTINGS[role] + " ", files[name])

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux shell tools")
    def test_reserve_units_and_guards(self):
        # Run only the inner Bash program. Redirect every proc path to the fixture.
        script = render(SETTINGS, "head")["spark-reserves.sh"]
        body = script.split("<<'PROBE'\n", 1)[1].split("\nPROBE\n", 1)[0]
        body = body.replace("/proc/", '"$root"/')
        fixture = r"""
root=$PWD
getconf() { [[ $1 == PAGESIZE ]] && echo "$page"; }
sleep() { :; }
free() {
    local high=128 avail=4096 unused=1024
    if [[ $(<watermark_scale_factor) == 5 ]]; then high=64; avail=5120; unused=1536; fi
    printf 'Node 0, zone DMA\n pages free 1024\n high %s\n managed 2048\n protection: (0, 128)\n' "$high" > "$root/zoneinfo"
    for i in {1..5}; do echo "Mem: 8192 2048 $unused 0 0 $avail"; done
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vm = root / "sys/vm"
            vm.mkdir(parents=True)
            (root / "sys/kernel").mkdir()
            (root / "sys/kernel/hostname").write_text(SETTINGS["head"] + "\n")
            (vm / "watermark_scale_factor").write_text("10\n")
            (vm / "lowmem_reserve_ratio").write_text("256 256 32 0\n")
            for page, mib in [(4096, 1), (65536, 16), (16384, None)]:
                with self.subTest(page=page):
                    result = subprocess.run(["bash", "-euc", f"page={page}\n" + fixture + body],
                                            cwd=tmp, capture_output=True, text=True, timeout=10)
                    self.assertEqual((vm / "watermark_scale_factor").read_text(), "10\n")
                    self.assertEqual((vm / "lowmem_reserve_ratio").read_text(), "256 256 32 0\n")
                    if mib is None:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("Unsupported page size", result.stdout)
                        self.assertNotIn("Start ", result.stdout)
                        continue
                    self.assertEqual(result.returncode, 0, result.stderr)
                    rows = {line.split()[0]: list(map(float, line.split()[1:]))
                            for line in result.stdout.splitlines()
                            if line.startswith(("Start ", "Scale5 ", "Final "))}
                    self.assertEqual(rows["Start"], [mib, 0, 4 * mib, mib / 2, 0, 0, 2])
                    self.assertEqual(rows["Scale5"], [0.75 * mib, mib / 4, 4 * mib, mib / 2, 0.5, 1, 2])
                    self.assertEqual(rows["Final"], rows["Start"])
