#!/usr/bin/env python3
"""Stage the selected QSFP port for the next boot. Run on each Spark with install or remove."""
import os
import subprocess
import sys
from pathlib import Path


PORTS = ("rail0", "rail1")


def settings(host, etc):
    addresses = {"spark-head": ("192.0.2.1", "198.51.100.1"),
                 "spark-worker": ("192.0.2.2", "198.51.100.2")}.get(host)
    if addresses is None:
        raise SystemExit(f"Unexpected hostname {host!r}. Expected spark-head or spark-worker.")
    files, arp = {}, []
    for i, nic in enumerate(PORTS):
        # udev applies the first matching .link before renaming the interface.
        # Match its path-based name and keep the default naming policies.
        files[etc / f"systemd/network/10-spark-cx7-{i}.link"] = f"""[Match]
Driver=mlx5_core
Property=ID_NET_NAME_PATH={nic}

[Link]
NamePolicy=keep kernel database onboard slot path
AlternativeNamesPolicy=database onboard slot path mac
MACAddressPolicy=persistent
CombinedChannels=1
"""
        files[etc / f"systemd/network/10-spark-cx7-{i}.network"] = f"""[Match]
Name={nic}

[Link]
MTUBytes=9000
RequiredForOnline=no

[Network]
Address={addresses[i]}/24
DHCP=no
IPv6AcceptRA=no
ConfigureWithoutCarrier=yes
"""
        arp += [f"net.ipv4.conf.{nic}.arp_ignore = 1", f"net.ipv4.conf.{nic}.arp_announce = 2"]
    files[etc / "sysctl.d/90-spark-cx7.conf"] = "\n".join(arp) + "\n"
    return files


def stage(files, action):
    for path, content in files.items():
        if path.is_symlink() or (path.exists() and path.read_bytes() != content.encode()):
            raise SystemExit(f"Existing configuration differs at {path}. No changes made.")
    for path, content in files.items():
        if action == "install" and not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="ascii", newline="\n") as out:
                out.write(content)
            print("Created", path)
        elif action == "remove" and path.exists():
            path.unlink()
            print("Removed", path)
    print("Done. No live network changes. Takes effect on the next boot.")


if __name__ == "__main__":
    if sys.argv[1:] not in (["install"], ["remove"]) or os.geteuid() != 0:
        sys.exit("Usage: sudo python3 spark-network-setup.py {install|remove}")
    files = settings(os.uname().nodename, Path("/etc"))
    if sys.argv[1] == "install":
        if subprocess.call(["systemctl", "is-active", "--quiet", "systemd-networkd.service"]):
            sys.exit("systemd-networkd is not running. No changes made.")
        for nic in PORTS:
            if not Path("/sys/class/net", nic).exists():
                sys.exit(f"Missing {nic}. No changes made.")
    os.umask(0o022)
    stage(files, sys.argv[1])
