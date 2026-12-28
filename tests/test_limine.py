"""Test the installed Limine update on temporary files only."""
import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("limine", Path(__file__).resolve().parents[1] / "spark-limine.py")
boot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boot)

TEMPLATE = '''  cmdline="$CMDLINE_EXTRA"
  if [[ "$kname" == "linux-dgx-spark-64k" ]]; then
    cmdline+=" transparent_hugepage=never"
  fi

  cat >> "$CONF" << EOF

/${kname}
    kernel_cmdline: root=UUID=${ROOT_UUID} rw ${ROOTFLAGS}${cmdline}
    module_path: boot():/${initramfs##*/}
EOF
/${kname} (fallback)
    kernel_cmdline: root=UUID=${ROOT_UUID} rw ${ROOTFLAGS}${cmdline}
'''


def menu(extra=""):
    result = "timeout: 5\ndefault_entry: linux-dgx-spark-64k\n"
    for name in (boot.LARGE, boot.SMALL, "linux-other"):
        for suffix in ("", "-fallback"):
            args = " transparent_hugepage=never" if name == boot.LARGE else ""
            if name == boot.LARGE and not suffix:
                args += extra
            result += (f"/{name}" + (" (fallback)" if suffix else "") + "\n"
                       f"    kernel_path: boot():/vmlinuz-{name}\n"
                       f"    kernel_cmdline: root=UUID=abc rw rootflags=subvol=@ quiet{args}\n"
                       f"    module_path: boot():/initramfs-{name}{suffix}.img\n")
    return result


class LimineTest(unittest.TestCase):
    def test_per_host_options_and_fallbacks(self):
        for extra in ("", " " + " ".join(boot.WIRELESS)):
            with self.subTest(extra=extra):
                before = menu(extra)
                generator, after = boot.plan(TEMPLATE, before)
                anchor = "quiet\n    module_path: boot():/initramfs-linux-dgx-spark.img"
                self.assertEqual(after, before.replace(anchor, anchor.replace("quiet", "quiet " + boot.THP + extra)))
                self.assertIn(f'linux-dgx-spark) spark_normal+=" {boot.THP}{extra}"', generator)
                self.assertEqual(generator.count("module_blacklist="), 2 if extra else 0)
                self.assertEqual(generator.split("(fallback)")[1], TEMPLATE.split("(fallback)")[1])
                self.assertEqual(boot.plan(generator, after), (generator, after))

    def test_refuse_unknown_settings_and_missing_entries(self):
        for before in (menu().replace("transparent_hugepage=never", "transparent_hugepage=always"),
                       menu(" module_blacklist=another"), menu(" -- initarg"), menu() * 2,
                       menu().replace("/linux-dgx-spark\n", "/other\n")):
            with self.assertRaises(ValueError):
                boot.plan(TEMPLATE, before)
        with self.assertRaises(ValueError):
            boot.plan(TEMPLATE.replace("cmdline+=", "custom+="), menu())

    def test_preview_install_and_rollback(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        gen, conf, backups = root / "limine-mkconfig", root / "limine.conf", root / "backups"
        gen.write_bytes(TEMPLATE.encode())
        conf.write_bytes(menu().encode())
        self.enterContext(patch.multiple(boot, GENERATOR=gen, MENU=conf, BACKUPS=backups))
        self.enterContext(patch.object(boot.os, "geteuid", return_value=0, create=True))
        self.enterContext(patch.object(boot.subprocess, "run"))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(sys, "argv", ["spark-limine.py"]))
        boot.main()
        self.assertFalse(backups.exists())
        self.assertEqual(gen.read_text(), TEMPLATE)
        self.assertEqual(conf.read_text(), menu())
        sys.argv.append("--apply")
        replace = boot.replace

        def fail_menu(path, data):
            if path == conf:
                raise OSError("write failed")
            replace(path, data)

        with patch.object(boot, "replace", fail_menu), self.assertRaises(OSError):
            boot.main()
        self.assertEqual(gen.read_text(), TEMPLATE)
        boot.main()
        self.assertEqual((gen.read_text(), conf.read_text()), boot.plan(TEMPLATE, menu()))
        for folder in backups.iterdir():
            self.assertEqual((folder / gen.name).read_text(), TEMPLATE)
            self.assertEqual((folder / conf.name).read_text(), menu())
