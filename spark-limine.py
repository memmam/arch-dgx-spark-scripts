#!/usr/bin/env python3
"""Match the regular 4K Spark entry to this host's regular 64K memory test."""
import argparse
import difflib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

GENERATOR = Path("/usr/local/bin/limine-mkconfig")
MENU = Path("/boot/limine.conf")
BACKUPS = Path("/var/backups")
SMALL = "linux-dgx-spark"
LARGE = "linux-dgx-spark-64k"
THP = "transparent_hugepage=never"
WIRELESS = ("modprobe.blacklist=mt7925e,btusb", "module_blacklist=mt7925e,btusb,cfg80211,bluetooth")


def entry(lines, name):
    # Match a single normal entry, including its kernel and initramfs.
    starts = [i for i, line in enumerate(lines) if line.strip() == "/" + name]
    if len(starts) != 1:
        raise ValueError(f"Expected one regular /{name} entry")
    start = starts[0] + 1
    stop = next((i for i in range(start, len(lines)) if lines[i].lstrip().startswith("/")), len(lines))
    block = [line.strip() for line in lines[start:stop]]
    if (f"kernel_path: boot():/vmlinuz-{name}" not in block or
            f"module_path: boot():/initramfs-{name}.img" not in block):
        raise ValueError(f"Unexpected kernel or initramfs for /{name}")
    indices = [i for i in range(start, stop) if lines[i].lstrip().startswith("kernel_cmdline:")]
    if len(indices) != 1:
        raise ValueError(f"Expected one kernel command line for /{name}")
    return indices[0]


def plan(generator, menu):
    lines = menu.splitlines(keepends=True)
    small, large = (entry(lines, name) for name in (SMALL, LARGE))
    # Only fixed, known options can enter the shell generator. Never copy root
    # arguments, other kernel options or arbitrary text from the boot partition.
    def options(index):
        args = lines[index].split()
        if "--" in args:
            raise ValueError("Unexpected init arguments on a regular entry.")
        return [arg for arg in args if arg.startswith(("transparent_hugepage=", "modprobe.blacklist=",
                                                       "module_blacklist="))]

    source = options(large)
    wireless = [arg for arg in WIRELESS if arg in source]
    wanted = [THP, *wireless]
    current = options(small)
    if sorted(source) != sorted(wanted) or len(set(current)) != len(current) or not set(current) <= set(wanted):
        raise ValueError("Unexpected or conflicting THP or module settings. Check both regular entries.")
    for arg in wanted:
        if arg not in current:
            lines[small] = lines[small].rstrip("\n") + " " + arg + "\n"

    # Preserve the existing per-kernel cmdline for both fallback stanzas.
    marker = '  cat >> "$CONF" << EOF\n\n/${kname}\n'
    original = '    kernel_cmdline: root=UUID=${ROOT_UUID} rw ${ROOTFLAGS}${cmdline}\n'
    updated = original.replace('${cmdline}', '${spark_normal}')
    extra = '  spark_normal="$cmdline"\n  case "$kname" in\n'
    extra += f'    {SMALL}) spark_normal+=" {" ".join(wanted)}" ;;\n'
    if wireless:
        extra += f'    {LARGE}) spark_normal+=" {" ".join(wireless)}" ;;\n'
    extra += '  esac\n'
    if generator.count(marker) != 1:
        raise ValueError("Unrecognized Limine generator. Check the normal entry template.")
    before, rest = generator.split(marker)
    normal, end, tail = rest.partition("\nEOF\n")
    rule = ('  cmdline="$CMDLINE_EXTRA"\n'
            f'  if [[ "$kname" == "{LARGE}" ]]; then\n'
            f'    cmdline+=" {THP}"\n  fi\n')
    base = before.removesuffix(extra)
    if (not end or not base.rstrip().endswith(rule.rstrip()) or base.count("transparent_hugepage=") != 1
            or "modprobe.blacklist=" in base or "module_blacklist=" in base):
        raise ValueError("Expected the Spark generator with the original 64K THP rule.")
    if "spark_normal" in generator:
        if base == before or normal.count(updated) != 1:
            raise ValueError("The installed comparison rule differs from this host's settings.")
    else:
        if normal.count(original) != 1:
            raise ValueError("Custom generator options found. Review them before changing boot settings.")
        generator = before + extra + marker + normal.replace(original, updated) + end + tail
    return generator, "".join(lines)


def replace(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            staged.chmod(path.stat().st_mode & 0o777)
            os.fsync(out.fileno())
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply", action="store_true", help="Back up and update the installed files")
    args = parser.parse_args()
    paths = (GENERATOR, MENU)
    if any(p.is_symlink() or not p.is_file() for p in paths):
        sys.exit("Expected regular files at the installed generator and Limine menu paths.")
    old = [p.read_bytes() for p in paths]
    new = plan(*(data.decode() for data in old))
    changes = []
    for path, data, result in zip(paths, old, new):
        if data != result.encode():
            changes.append((path, data, result.encode()))
            print("".join(difflib.unified_diff(data.decode().splitlines(True), result.splitlines(True),
                                               str(path), str(path) + " (proposed)")), end="")
    if not changes:
        print("Regular entries already match.")
        return
    subprocess.run(["/usr/bin/bash", "-n"], input=new[0], text=True, check=True)
    if not args.apply:
        print("Preview only. Use --apply to install.")
        return
    if os.geteuid() != 0:
        sys.exit("Use sudo for --apply.")
    BACKUPS.mkdir(mode=0o755, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="spark-limine-", dir=BACKUPS))
    print("Backups:", backup, flush=True)
    for path, data in zip(paths, old):
        shutil.copy2(path, backup / path.name)
        if (backup / path.name).read_bytes() != data:
            sys.exit(f"{path} changed during preview. Stopping.")
    installed = []
    try:
        for path, data, result in changes:
            if path.read_bytes() != data:
                raise ValueError(f"{path} changed. Check the backups before retrying.")
            replace(path, result)
            installed.append((path, data))
    except (OSError, ValueError, KeyboardInterrupt):
        for path, data in reversed(installed):
            replace(path, data)
        raise


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as err:
        sys.exit(f"Limine update stopped: {err}")
