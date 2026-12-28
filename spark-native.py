#!/usr/bin/env python3
"""One transient TensorFold rank per Spark. Run as your regular login user.
Capture once on BOTH hosts before Mia's ./stop.sh removes the containers.
Each start sizes an enabled daemon carveout from the local spark-attic status.
Optional: run vision-setup on the head once with the Mia checkout present.
Start the worker first, then the head (optionally with start --vision).
To try a different shared KV pool for one launch, pass the same --pool-tokens N on both.
Stop with sudo systemctl stop tf-native on each host. Ctrl-C detaches logs only.
"""
import os
import sys
import time


def available():
    with open("/proc/meminfo") as f:
        return next(int(s.split()[1]) for s in f if s.startswith("MemAvailable:"))


def watch(fd):
    # Same thresholds as Mia's default memguard. Only signal our own rank.
    import signal
    import select

    poller = select.poll()
    poller.register(fd, select.POLLIN)
    low_since, hard = None, False
    while not poller.poll(250):
        kb = available()
        now = time.monotonic()
        if kb >= 2 * 1048576:
            low_since, hard = None, False
            continue
        if low_since is None:
            low_since = now
        if (hard and kb < 1048576) or now - low_since >= 4:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
            print(f"memguard stopped rank at {kb // 1024} MiB available", flush=True)
            return
        hard = kb < 1048576


# Keep the resident guard small and tied to the lifetime of the systemd unit.
if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "_guard":
    watch(int(sys.argv[2]))
    sys.exit()

import json
import socket
import subprocess as sp
from pathlib import Path

ROOT = Path.home() / "tensorfold-native"
STATE = ROOT / "trial"
PLAN = STATE / "launch.json"
SCRIPT = str(Path(__file__).resolve())
SOCK = Path("/run/spark-attic/attic.sock")
ATTIC_MAX_MIB = 2044  # Same ceiling as the recipe's default automatic sizing.
HOSTS = {"spark-head": ("0", "tensorfold-dsv41", "serve"),
         "spark-worker": ("1", "tf-dsv41", "follow")}
RECIPE = Path(__file__).resolve().parents[1]
if not (RECIPE / "tools/vision/vision_encoder.py").is_file():
    RECIPE = Path.home() / "DeepSeek-V4.1-Flash-1214-2x-DGX-Sparks"
ENCODER = RECIPE / "tools/vision/vision_encoder.py"
VENV = ROOT / "vision-venv"
VISION_PY = VENV / "bin/python"
VISION_PORT = 18950


def require(ok, msg):
    if not ok:
        sys.exit(msg)


def attic_mib():
    path = SOCK.with_name("status.json")
    try:
        status = json.loads(path.read_text())
    except (OSError, ValueError) as err:
        sys.exit(f"Cannot read {path}: {err}. Check attic.service and retry.")
    require(isinstance(status, dict) and status.get("state") == "ready"
            and status.get("validated") is True, f"Attic is not ready or validated. Check {path}.")
    updated, interval = status.get("updated"), status.get("every_s", 10)
    require(type(updated) is int and type(interval) is int and interval > 0
            and abs(time.time() - updated) <= max(60, 4 * interval),
            f"Stale or invalid timestamp in {path}. Check attic.service and retry.")
    largest, free, size = (status.get(k) for k in ("largest_mib", "free_mib", "size_mib"))
    require(all(type(x) is int for x in (largest, free, size)) and 0 <= largest <= free <= size,
            f"Invalid block sizes in {path}.")
    require(largest >= 2, "No contiguous 2 MiB attic block available. Check outstanding loans and retry.")
    return str(min(largest, ATTIC_MAX_MIB) // 2 * 2)


def capture(info):
    conf = info["Config"]
    mounts = {m["Destination"]: m["Source"] for m in info["Mounts"] if m["Type"] == "bind"}
    cmd = list(conf["Cmd"])
    env = dict(x.split("=", 1) for x in conf["Env"]
               if x.startswith(("TF_", "TENSORFOLD_", "NCCL_", "MALLOC_", "HF_HUB_OFFLINE="))
               and not x.startswith(("TF_DSV41_VISION_", "TF_DSV41_PREPARED_WRITE=",
                                     "TF_CUDA_CARVEOUT_KEY=")))
    require(info["State"]["Running"], "Capture while the Docker rank is running.")
    require(env.get("TF_TP_WORLD") == "2" and env.get("TF_COMM_BACKEND") == "roce",
            "Expected the two-Spark RoCE recipe.")
    for dest in ("/model", "/engram", "/assets", "/prepared", "/run/secrets/rank-secret"):
        require(dest in mounts, f"Missing bind mount for {dest}")
    if env.get("TF_CUDA_CARVEOUT") == "1":
        require(mounts.get("/etc/spark-attic/key") == "/etc/spark-attic/key" and
                env.get("TF_CUDA_CARVEOUT_SOCKET") == str(SOCK) and
                mounts.get("/run/spark-attic") == str(SOCK.parent), "Unexpected attic paths.")
    # Keep the prepared images readable and keep new writes out of Docker's state.
    paths = {key: mounts[key] for key in ("/model", "/engram", "/assets", "/prepared",
             "/run/secrets/rank-secret", "/run/secrets/tensorfold-api-key") if key in mounts}
    paths.update({"/opt/tensorfold": str(ROOT), "/cache": str(STATE / "cache"),
                  "/sessions": str(STATE / "sessions")})

    def host(value):
        for old, new in paths.items():
            if value == old or value.startswith(old + "/"):
                return new + value[len(old):]
        return value

    cmd[0] = str(ROOT / "bin" / Path(cmd[0]).name)
    if "--host" in cmd:
        cmd[cmd.index("--host") + 1] = "127.0.0.1"
    env.update(LD_LIBRARY_PATH=str(ROOT / "lib"), HOME=str(STATE),
               NCCL_DEBUG="INFO", NCCL_DEBUG_SUBSYS="INIT,NET")
    return [host(arg) for arg in cmd], {k: host(v) for k, v in env.items()}


def check(cmd, env, host):
    rank, binary, mode = HOSTS[host]
    require(env["TF_TP_RANK"] == rank and cmd[:2] == [str(ROOT / "bin" / binary), mode],
            f"Wrong rank or command for {host}.")
    if rank == "0":
        require("--host" in cmd and cmd[cmd.index("--host") + 1] == "127.0.0.1"
                and sum(v.startswith("--host=") or v == "--host" for v in cmd) == 1,
                "Expected a local API listener.")
    require(os.access(cmd[0], os.X_OK), f"Cannot execute {cmd[0]}")
    for d in [cmd[2], env["TF_DSV41_ASSETS"], env["TF_DSV41_ENGRAM_DIR"], env["TF_DSV41_PREPARED"]]:
        require(Path(d).is_dir() and os.access(d, os.R_OK | os.X_OK), f"Cannot read directory {d}")
    for file in [env["TF_TP_KERNEL_IMAGE"], env["TF_RANK_SECRET_FILE"]]:
        require(Path(file).is_file() and os.access(file, os.R_OK), f"Cannot read {file}")
    require(not (Path(env["TF_RANK_SECRET_FILE"]).stat().st_mode & 0o077),
            "Rank secret must be owner-only.")
    if "--api-key-file" in cmd:
        require(os.access(cmd[cmd.index("--api-key-file") + 1], os.R_OK), "Cannot read API key file.")


def unit_options(env, uid):
    props = ["LimitMEMLOCK=infinity", "LimitSTACK=67108864", "TimeoutStopSec=45",
             "NoNewPrivileges=yes", "PrivateTmp=yes", "ProtectSystem=strict",
             f"ReadWritePaths={STATE}", f"InaccessiblePaths=-/run/docker.sock -{Path.home()}/.ssh"]
    if env.get("TF_CUDA_CARVEOUT") == "1":
        require(SOCK.is_socket(), f"Missing {SOCK}")
        props.append("LoadCredential=attic-key:/etc/spark-attic/key")
        if not os.access(SOCK, os.W_OK):
            require(Path("/usr/bin/setfacl").exists(), "Install acl for temporary attic socket access.")
            require("system.posix_acl_access" not in os.listxattr(SOCK),
                    "Existing attic socket ACL needs manual review.")
            props += [f"ExecStartPre=+/usr/bin/setfacl -m u:{uid}:rw {SOCK}",
                      f"ExecStopPost=+/usr/bin/setfacl -x u:{uid},m {SOCK}"]
    return ["--property=" + p for p in props]


def vision_unit(cmd, env, uid, setup=False):
    # Run only Mia's encoder in this venv. Do not mix its CUDA libraries with the rank's.
    require(ENCODER.is_file(), f"Missing {ENCODER}")
    require((Path(cmd[2]) / "model.safetensors.index.json").is_file(),
            f"Missing original vision checkpoint index under {cmd[2]}")
    if setup:
        import shutil
        require(shutil.which("uv"), "Install uv first: sudo pacman -S --needed uv")
        if not VISION_PY.exists():
            sp.run(["uv", "venv", "--python", "3.13", str(VENV)], check=True)
        sp.run(["uv", "pip", "install", "--python", str(VISION_PY), "--torch-backend=cu130",
                "torch==2.14.1+cu130", "numpy", "pillow", "safetensors>=0.8", "av"], check=True)
    require(os.access(VISION_PY, os.X_OK), "Run vision-setup on rank 0 first.")
    hidden = ["/run/docker.sock", str(Path.home() / ".ssh"), str(STATE), env["TF_RANK_SECRET_FILE"]]
    if "--api-key-file" in cmd:
        hidden.append(cmd[cmd.index("--api-key-file") + 1])
    args = ["sudo", "systemd-run", "--collect", "--service-type=exec", f"--uid={uid}",
            "--working-directory=/tmp", "-p", "MemoryMax=6G", "-p", "NoNewPrivileges=yes",
            "-p", "ProtectSystem=strict", "-p", "PrivateTmp=yes", "--setenv=HOME=/tmp",
            "-p", "InaccessiblePaths=" + " ".join("-" + p for p in hidden),
            "--setenv=MALLOC_ARENA_MAX=2", "--setenv=MALLOC_MMAP_THRESHOLD_=131072",
            "--setenv=MALLOC_TRIM_THRESHOLD_=131072", "--setenv=VISION_PRELOAD=0"]
    py = [str(VISION_PY), "-IBu"]
    if setup:
        # Warm up once in a throwaway service, before disrupting a working text server.
        args += ["--unit=tf-vision-check", "--wait", "--pipe"]
        py += ["-c", "import av, runpy, sys\nsys.argv.pop(0)\n"
               "encoder = runpy.run_path(sys.argv[0])\n"
               "encoder['load']()\nprint('CUDA warmup rows:', encoder['warmup']())"]
    else:
        args += ["--unit=tf-vision", "-p", "BindsTo=tf-native.service", "-p", "After=tf-native.service"]
    return args + py + [str(ENCODER), "--model", cmd[2], "--host", "127.0.0.1",
                        "--port", str(VISION_PORT), "--idle-unload-s", "60", "--cache-mib", "0"]


def api_port(cmd):
    return int(cmd[cmd.index("--port") + 1]) if "--port" in cmd else 8888


def health(port):
    import http.client
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        client.request("GET", "/health")
        response = client.getresponse()
        if response.status == 200:
            return json.load(response)
    except (OSError, http.client.HTTPException, ValueError):
        pass  # The API may not yet be listening.
    finally:
        client.close()
    return {}


def invocation():
    return sp.check_output(["systemctl", "show", "tf-native.service", "-p", "InvocationID",
                            "--value"], text=True).strip()


def startup_logs(cmd, worker, vision):
    sp.run(["sudo", "-v"], check=True)
    current = invocation()
    require(current and current != "0" * 32, "tf-native stopped. Check sudo journalctl -b -u tf-native")
    port = api_port(cmd)
    deadline = time.monotonic() + 600
    print("Following this launch only. Ctrl-C detaches the monitor.", flush=True)
    tail = b""
    # journalctl watches for the reader closing its pipe, even if no more logs arrive.
    with sp.Popen(["sudo", "-n", "journalctl", "--no-pager", "-b", "-o", "cat", "-n", "all", "-f",
                   "_SYSTEMD_INVOCATION_ID=" + current], stdout=sp.PIPE) as log:
        os.set_blocking(log.stdout.fileno(), False)
        while time.monotonic() < deadline:
            time.sleep(1)
            chunk = log.stdout.read(1024 * 1024)
            if chunk:
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
                if worker and b"rank 1: loaded, following rank 0" in tail + chunk:
                    return
                tail = chunk[-64:]
            require(log.poll() is None, "Journal closed. Check sudo journalctl -b -u tf-native")
            require(invocation() == current, "tf-native exited or restarted. Check sudo journalctl -b -u tf-native")
            if worker:
                continue
            if vision:
                require(sp.run(["systemctl", "is-active", "--quiet", "tf-vision"]).returncode == 0,
                        "Encoder exited. Check sudo journalctl -b -u tf-vision")
            status = health(port)
            if status.get("status") == "ok" and (not vision or status.get("vision") == "ok"):
                print(f"TensorFold ready on 127.0.0.1:{port} (vision: {status.get('vision', 'off')})")
                return
            if vision and status.get("status") == "ok" and status.get("vision") in (None, "off"):
                sys.exit("TensorFold is serving text but did not enable its vision bridge.")
    sys.exit("Readiness timed out. Check sudo journalctl -b -u tf-native -u tf-vision")


def main(action, vision=False, pool_tokens=None):
    host = socket.gethostname().split(".")[0]
    uid = os.getuid()
    import pwd
    require(host in HOSTS and uid != 0 and Path.home() == Path(pwd.getpwuid(uid).pw_dir),
            "Use your normal login on a configured Spark, without sudo.")
    require(not any(c.isspace() or c == "%" for c in str(Path.home())),
            "The systemd paths require a home directory without whitespace or percent signs.")
    worker = HOSTS[host][0] == "1"
    require(not worker or not (vision or action.startswith("vision-")),
            "Vision runs on rank 0. Use plain start on rank 1.")
    os.umask(0o077)
    candidate = PLAN.with_suffix(".pending")
    if action == "capture":
        info, = json.loads(sp.check_output(["docker", "container", "inspect", "dsv41-1017-exl3-tf"]))
        cmd, env = capture(info)
        check(cmd, env, host)
        for name in ("cache", "sessions"):
            (STATE / name).mkdir(parents=True, exist_ok=True)
        candidate.write_text(json.dumps([cmd, env]))
    else:
        if action != "_check":
            require(PLAN.exists() and not candidate.exists(), "Complete capture on this Spark first.")
        cmd, env = json.loads((candidate if action == "_check" else PLAN).read_text())
        check(cmd, env, host)
    # Preflight before systemd-run, then refresh when the service reloads the plan.
    if (action in ("start", "_serve") and env.get("TF_CUDA_CARVEOUT") == "1"
            and env.get("TF_CUDA_CARVEOUT_SOURCE") == "daemon"):
        env["TF_CUDA_CARVEOUT_MIB"] = attic_mib()
    if pool_tokens is not None:
        # TP2 rounds to groups of two 256-token pages, even with replicated KV.
        require(action in ("start", "_serve") and 0 < pool_tokens < 2**64 and pool_tokens % 512 == 0,
                "Use a positive multiple of 512 for --pool-tokens on both ranks.")
        env["TF_DSV41_POOL_TOKENS"] = str(pool_tokens)
    if action == "vision-setup":
        sp.run(vision_unit(cmd, env, uid, setup=True), check=True)
        return
    if action == "vision-test":
        port = api_port(cmd)
        require(health(port).get("vision") == "ok", "Start the head with --vision and wait for readiness.")
        args = [sys.executable, "tools/vision_order.py", "--url", f"http://127.0.0.1:{port}"]
        for option, flag in (("--name", "--model"), ("--api-key-file", "--api-key-file")):
            if option in cmd:
                args += [flag, cmd[cmd.index(option) + 1]]
        os.environ.pop("API_KEY", None)  # Use only the captured server's key file, if any.
        sys.exit(sp.run(args, cwd=RECIPE).returncode)
    if action == "logs":
        settings = sp.check_output(["systemctl", "show", "tf-native.service", "-p", "Environment",
                                    "--value"], text=True)
        startup_logs(cmd, worker, "TF_DSV41_VISION_ADDR=" in settings)
        return
    if action in ("capture", "start"):
        test = action == "capture"
        opts = unit_options(env, uid)
        if test:
            opts += ["--wait", "--pipe"]
        else:
            require(available() >= 110 * 1048576, "Under 110 GiB available. Stop the running ranks first.")
        if vision:
            sidecar = vision_unit(cmd, env, uid)
            opts.append(f"--setenv=TF_DSV41_VISION_ADDR=127.0.0.1:{VISION_PORT}")
        # The transient service reads the saved plan again. Forward only this launch's override.
        service_args = ["_check" if test else "_serve"]
        if pool_tokens is not None:
            service_args += ["--pool-tokens", str(pool_tokens)]
        sp.run(["sudo", "systemd-run", "--unit=tf-native", "--collect", "--service-type=exec",
                f"--uid={uid}", f"--working-directory={STATE}", *opts,
                "/usr/bin/python3", "-IS", SCRIPT, *service_args], check=True)
        if test:
            candidate.replace(PLAN)
            print("PASS. Captured local rank. Docker is still running.")
        elif worker:
            print("Worker launched. Start rank 0 now. Use logs here to follow the worker.")
        else:
            if vision:
                sp.run(sidecar, check=True)
            startup_logs(cmd, False, vision)
        return

    require("INVOCATION_ID" in os.environ, "Use start to run the service.")
    print(f"{host} rank {env['TF_TP_RANK']}   master {env['TF_TP_MASTER']}:{env['TF_TP_PORT']}   "
          f"RoCE {env['TF_TP_ROCE_HCA']}   attic {env.get('TF_CUDA_CARVEOUT_MIB', '0')} MiB   "
          f"pool {env.get('TF_DSV41_POOL_TOKENS', 'default')}",
          flush=True)
    if env.get("TF_CUDA_CARVEOUT") == "1":
        env["TF_CUDA_CARVEOUT_KEY_FILE"] = os.environ["CREDENTIALS_DIRECTORY"] + "/attic-key"
        require(os.access(SOCK, os.W_OK), "Cannot connect to attic socket.")
        require(os.access(env["TF_CUDA_CARVEOUT_KEY_FILE"], os.R_OK), "Missing attic credential.")
    if action == "_check":
        for d in (cmd[2], env["TF_DSV41_ASSETS"], env["TF_DSV41_ENGRAM_DIR"], env["TF_DSV41_PREPARED"]):
            for path in Path(d).rglob("*"):
                mask = os.R_OK | (os.X_OK if path.is_dir() else 0)
                require(os.access(path, mask), f"Not readable by this user: {path}")
        require(hasattr(os, "pidfd_open"), "Python lacks pidfd support for the memory guard.")
        os.execve(ROOT / "bin/tensorfold-dsv41", ["tensorfold-dsv41", "--version"],
                  {**os.environ, **env})
    require(available() >= 110 * 1048576, "Under 110 GiB available.")
    # The engine replaces this launcher. A pidfd keeps the watchdog scoped to this PID.
    fd = os.pidfd_open(os.getpid())
    sp.Popen(["/usr/bin/python3", "-IS", SCRIPT, "_guard", str(fd)], pass_fds=(fd,))
    os.close(fd)
    os.execve(cmd[0], cmd, {**os.environ, **env})


def cli(argv):
    import argparse

    parser = argparse.ArgumentParser(allow_abbrev=False, usage=(
        "%(prog)s capture | vision-setup | start [--vision] [--pool-tokens N] | logs | vision-test"))
    parser.add_argument("action", choices=("capture", "vision-setup", "start", "logs", "vision-test",
                                           "_check", "_serve"), metavar="action")
    parser.add_argument("--vision", action="store_true", help="Start the vision sidecar on the head")
    parser.add_argument("--pool-tokens", type=int, metavar="N",
                        help="Override shared KV tokens for one launch. Use the same multiple of 512 on both ranks.")
    args = parser.parse_args(argv)
    if args.vision and args.action != "start":
        parser.error("--vision is only valid with start")
    if args.pool_tokens is not None and args.action not in ("start", "_serve"):
        parser.error("--pool-tokens is only valid with start")
    main(args.action, args.vision, args.pool_tokens)


if __name__ == "__main__":
    try:
        cli(sys.argv[1:])
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, KeyError, ValueError, sp.CalledProcessError) as err:
        sys.exit(f"Native launch failed: {err}")
