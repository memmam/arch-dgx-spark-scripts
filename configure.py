#!/usr/bin/env python3
"""Create standalone, private copies of the tools. No sudo or hardware access."""
import json
import re
import sys
from ipaddress import IPv4Network
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILES = ("spark-headless.service", "spark-boot-test.sh", "spark-reserves.sh",
         "spark-retest.sh", "spark-link.sh", "spark-net-test.py",
         "spark-network-setup.py", "spark-native.py")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def pair(value, name):
    require(isinstance(value, list) and len(value) == 2 and value[0] != value[1],
            f"Expected two distinct values for {name}")
    return value


def render(cfg, role):
    require(role in ("head", "worker"), "Choose head or worker")
    require(isinstance(cfg, dict) and set(cfg) == {
        "head", "worker", "management", "rails", "networks", "host_ids", "unbind"
    }, "Check the fields against settings.example.json")
    names = pair([cfg["head"], cfg["worker"]], "hostnames")
    require(all(isinstance(n, str) and re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", n)
                for n in names), "Use short hostnames")
    devices = [cfg["management"], *pair(cfg["rails"], "rails")]
    require(all(isinstance(n, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,14}", n)
                and n != "lo" for n in devices) and len(set(devices)) == 3,
            "Enter three distinct interface names")
    ids = pair(cfg["host_ids"], "host_ids")
    require(all(type(n) is int and 1 <= n <= 254 for n in ids), "Use host IDs from 1 to 254")
    networks = pair(cfg["networks"], "networks")
    require(all(isinstance(n, str) for n in networks), "Use CIDR strings")
    nets = [IPv4Network(n) for n in networks]
    require(all(net.prefixlen == 24 for net in nets) and nets[0] != nets[1],
            "Use two distinct IPv4 /24 subnets")
    pci = cfg["unbind"]
    require(isinstance(pci, list) and len(pci) <= 2 and all(
        isinstance(n, str) and re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]", n)
        for n in pci) and len(set(pci)) == len(pci), "Check unused PCI function addresses")
    replacements = dict(zip(("spark-head", "spark-worker", "mgmt0", "rail0", "rail1"),
                            names + devices))
    replacements["this-host"] = cfg[role]
    for example, net in zip(("192.0.2", "198.51.100"), nets):
        replacements[example + ".0/24"] = str(net)
        for i, suffix in enumerate(ids, 1):
            replacements[f"{example}.{i}"] = str(net[suffix])
    # Apply substitutions once. A local value may itself contain an example name.
    match = re.compile("|".join(map(re.escape, replacements)))
    result = {}
    for filename in FILES:
        template = (ROOT / filename).read_text(encoding="utf-8")
        code = match.sub(lambda m: replacements[m[0]], template)
        if filename == "spark-headless.service":
            code = code.replace('pci_list=""', 'pci_list="' + " ".join(pci) + '"')
        if filename.endswith(".py"):
            compile(code, filename, "exec")
        result[filename] = code
    return result


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("head", "worker"):
        sys.exit("Usage: python3 configure.py head|worker")
    role = sys.argv[1]
    dest = ROOT / (role + ".local")
    try:
        cfg = json.loads((ROOT / "settings.local").read_text(encoding="utf-8"))
        files = render(cfg, role)
        dest.mkdir(mode=0o700, exist_ok=False)
        for name, content in files.items():
            with (dest / name).open("x", encoding="utf-8", newline="\n") as out:
                out.write(content)
        print("Review the files in", dest)
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
