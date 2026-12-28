#!/usr/bin/env python3
"""Run on spark-head as your normal login. No files copied, no network settings changed."""
import json, os, re, shlex, subprocess as sp, sys, time
from contextlib import ExitStack
from ipaddress import IPv4Interface
from pathlib import Path

mode = sys.argv[1] if len(sys.argv) > 1 else "quick"
if len(sys.argv) > 2 or mode not in ("quick", "tcp", "rdma"):
    sys.exit("Usage: python3 spark-net-test.py [quick|tcp|rdma]")
ssh = ["ssh", "-nT", "-oBatchMode=yes", "-oConnectTimeout=6",
       "-oServerAliveInterval=5", "-oServerAliveCountMax=2", "192.0.2.2"]
devices = ["mgmt0", "rail0", "rail1"]

def read(*args):
    return sp.check_output(args, text=True, timeout=15).strip()

def host(remote, *args):
    return read(*ssh, shlex.join(args)) if remote else read(*args)

def address(remote, dev):
    rows = host(remote, "ip", "-o", "-4", "addr", "show", "dev", dev, "scope", "global")
    if len(rows.splitlines()) != 1:
        sys.exit(f"Expected one IPv4 address on {dev} ({'spark-worker' if remote else 'spark-head'})")
    return str(IPv4Interface(rows.split()[3]).ip)

def pair(dev, tool, flags, reverse=False):
    local, peer = links[dev]
    if tool == "rstream":
        return [tool, *flags, "-b", peer], [tool, *flags, "-s", peer]
    if tool == "iperf3":
        return ([tool, "-s", "-1", "-B", peer],
                [tool, "-c", peer, "-B", local, "-J", "-t", "10", *flags] + (["-R"] if reverse else []))
    # Pick each endpoint's own HCA. RDMA CM resolves the GID from the addresses.
    def verbs(remote):
        hca = host(remote, "ls", "-1", f"/sys/class/net/{dev}/device/infiniband")
        if not re.fullmatch(r"[\w.-]+", hca):
            sys.exit(f"Expected one RDMA device on {dev}, got {hca!r}")
        ip = peer if remote else local
        return [tool, "-R", "-F", "-d", hca, "-i", "1", "-p", str(12000 + devices.index(dev)),
                "--bind_source_ip=" + ip, *flags]
    return verbs(True), verbs(False) + [peer]

def run(pairs):
    # Bound all test processes, including remote listeners if SSH disconnects.
    with ExitStack() as stack:
        def start(args, output):
            p = sp.Popen(args, text=True, stdout=output)
            stack.enter_context(p)
            stack.callback(p.terminate)
            return p
        servers = [start(ssh + ["export PATH=\"$PATH:$HOME/perftest\"; exec timeout 120 " +
                          shlex.join(s)], sp.DEVNULL) for s, _ in pairs]
        time.sleep(1.5)
        if any(s.poll() is not None for s in servers):
            sys.exit("Worker listener failed to start. Check SSH and the test command on both hosts.")
        clients = [start(["timeout", "100", *c], sp.PIPE) for _, c in pairs]
        outputs = [p.communicate()[0].strip() for p in clients]
        if any(p.wait(timeout=10) for p in clients + servers) or any(not out for out in outputs):
            sys.exit("Test failed.\n" + "\n".join(outputs))
        return outputs

def main():
    if read("uname", "-n") != "spark-head" or host(True, "uname", "-n") != "spark-worker":
        sys.exit("Expected spark-head locally and spark-worker at 192.0.2.2.")
    for dev in devices:
        local, peer = address(False, dev), address(True, dev)
        if f" dev {dev} " not in " " + read("ip", "-4", "route", "get", peer) + " ":
            sys.exit(f"Unexpected route to {peer}. Expected {dev}.")
        links[dev] = (local, peer)
        print(f"{dev:16} {local} <-> {peer}")
    rails = devices[1:]
    if mode == "quick":
        for protocol, devs, flags in [("TCP", devices, ["-T", "s"]), ("RDMA sockets", rails, [])]:
            for dev in devs:
                print(f"\n{protocol}  {dev}", flush=True)
                print(run([pair(dev, "rstream", flags)])[0], flush=True)
    elif mode == "tcp":
        for dev in devices:
            for streams in ("1", "8"):
                for reverse in (False, True):
                    direction = "spark-worker -> spark-head" if reverse else "spark-head -> spark-worker"
                    print(f"{dev:16} {direction}  {streams} stream(s)", end="  ", flush=True)
                    data = json.loads(run([pair(dev, "iperf3", ["-P", streams], reverse)])[0])
                    print(f"{data['end']['sum_received']['bits_per_second']/1e9:.2f} Gb/s")
    else:
        for dev in rails:
            print(f"\nRDMA write latency  {dev}  (microseconds)", flush=True)
            print(run([pair(dev, "ib_write_lat", ["-s", "8", "-n", "10000"])])[0])
        print("\nConcurrent RDMA writes, spark-head -> spark-worker", flush=True)
        opts = ["-D", "15", "-s", "65536", "--report_gbits", "--output=bandwidth"]
        outputs = run([pair(dev, "ib_write_bw", opts) for dev in rails])
        rates = [float(out.splitlines()[-1]) for out in outputs]
        for dev, rate in zip(rails, rates):
            print(f"{dev:16} {rate:.2f} Gb/s")
        print(f"Combined         {sum(rates):.2f} Gb/s  ({sum(rates)/8:.2f} GB/s)")

if __name__ == "__main__":
    os.environ["PATH"] += os.pathsep + str(Path.home() / "perftest")
    links = {}
    try:
        main()
    except (OSError, sp.SubprocessError, ValueError, IndexError, KeyError) as exc:
        sys.exit(f"Stopped: {exc}")
