# Arch Linux tools for two DGX Sparks

A small collection of the scripts used to run two NVIDIA GB10 machines as a headless inference pair. Each tool can be run separately. The host settings are independent of the model.

For installation media and kernel builds see [arch-dgx-spark-iso](https://github.com/memmam/arch-dgx-spark-iso) and [linux-dgx-spark](https://github.com/memmam/linux-dgx-spark). This repo starts with Arch already installed.

## Check the hardware first

**Use the scripts rendered for your own machines.** The names, interface labels and IPv4 addresses in the repository are examples. The tested setup used two rails over a single direct QSFP cable, a separate management NIC and the same interface names on both Sparks. Keep SSH on the management path and have a recovery console before enabling headless boot.

Check each host's short name, interface names, PCI functions and the route back to your SSH client.

```bash
uname -n
uname -r
getconf PAGESIZE
ip -br addr
ip -4 route
if [[ -n ${SSH_CONNECTION:-} ]]; then ip route get "${SSH_CONNECTION%% *}"; fi
for entry in /sys/class/net/*; do
    [[ -e $entry/device ]] || continue
    echo "${entry##*/}"
    readlink -f "$entry/device"
    udevadm info -q property "$entry" | grep ID_NET_NAME_PATH
done
```

The tested hosts used systemd-networkd, a 64 KiB kernel, NVIDIA's open modules and rdma-core. Tools used here include Bash, Python 3, sudo, iproute2, iputils, procps-ng, kmod, ethtool, OpenSSH, awk and systemd. Install the test tools only for the measurements you want.

## Configure private copies

From the checkout on each machine, copy [settings.example.json](settings.example.json) to `settings.local` and fill in your own values. Keep `settings.local` and the generated directories private. Git ignores them.

| Field | Meaning |
| --- | --- |
| `head`, `worker` | Two distinct short hostnames as printed by `uname -n` |
| `management` | Name of the independent management interface for the TCP comparison |
| `rails` | Both selected ConnectX interface names, in matching order. For persistent setup check that each equals its `ID_NET_NAME_PATH`. |
| `networks` | Two unused IPv4 /24 networks, one per rail. Replace the documentation ranges. |
| `host_ids` | Final address octet for the head, then the worker. Reused on both networks. |
| `unbind` | Optional list of up to two unused mlx5 PCI function addresses in lowercase `domain:bus:slot.function` form, specific to this host. The empty default detaches nothing. |

Keep the two configurations identical except for `unbind` if the PCI layouts differ. **Never list the management or selected link functions in `unbind`.** Review PCI assignments against the output above. The generator checks syntax only. It has no hardware access.

```bash
# Run this once on each host, before editing the copy.
cp -n settings.example.json settings.local
# After editing settings.local, choose ONE of the following.
python3 configure.py head && cd head.local
# On the other machine use instead
# python3 configure.py worker && cd worker.local
```

[configure.py](configure.py) writes seven standalone files without sudo. It refuses to overwrite a previous output directory. Move the old directory aside before regenerating. Review the results and run the following commands from the appropriate `.local` directory. Running the generator alone changes no host settings.

## Bring up the direct link

Use a cable between the selected QSFP ports. Check that neither of the configured subnets overlaps an existing network. Leave the management interface alone. Pick one of the following approaches.

**Temporary.** On both machines run `bash spark-link.sh up` on an unconfigured link. [spark-link.sh](spark-link.sh) checks for existing addresses and conflicting routes, sets MTU 9000 and applies per-interface ARP settings. The addresses and sysctls last until reboot or network reconfiguration. The temporary command leaves the Ethernet channel count alone.

**Persistent.** On each machine with systemd-networkd running, use

```bash
sudo python3 spark-network-setup.py install
```

[spark-network-setup.py](spark-network-setup.py) stages two early `.link` files, two `.network` files and a sysctl file. Each configured rail gets one combined Ethernet channel. No live interfaces are reconfigured. The installer checks all five destinations before writing. It refuses symlinks and differing contents. Reboot each host when ready. Inspect pre-existing networkd rules if an earlier match takes precedence. To undo, run `sudo python3 spark-network-setup.py remove` on both hosts and reboot. Removal also requires matching file contents.

After both ends are up, check jumbo frames and the actual channel count on **both**.

```bash
bash spark-link.sh check
for dev in $(python3 -c 'import json; print(*json.load(open("../settings.local"))["rails"])'); do
    ethtool -l "$dev" | tail -1
done
```

For a short RDMA check, run `bash spark-link.sh rdma 0` on the head first, then on the worker. Repeat with `rdma 1`. The server waits for the client. This uses `rping`.

## Measure the link

[spark-net-test.py](spark-net-test.py) runs on the head. It needs a working noninteractive SSH connection to the worker's first rail and one global IPv4 address on each of the three interfaces per host. Configure the remote login in SSH config if the usernames differ. Verify the worker host key before batch mode.

```bash
# Substitute the worker's first-rail address here.
ssh -o BatchMode=yes WORKER_RAIL_ADDRESS uname -n
python3 spark-net-test.py quick
python3 spark-net-test.py tcp
python3 spark-net-test.py rdma
```

- `quick` uses `rstream` for TCP and RDMA sockets.
- `tcp` needs `iperf3` on both nodes. It tests each interface separately with one and eight streams in each direction.
- `rdma` needs `ib_write_lat` and `ib_write_bw` from perftest on both nodes, in PATH or `~/perftest`. It measures 8-byte latency on each rail and simultaneous writes from head to worker. The printed combined rate sums the simultaneous tests.

On this pair, changing both configured interfaces on the head from 20 channels to one increased the disconnected median MemAvailable by **757.75 MiB** in one same-boot comparison. Concurrent RDMA writes measured **195.53 and 195.54 Gb/s** respectively. Eight-stream TCP on each interface fell from roughly 111 to 107 Gb/s. Those TCP tests ran separately. An encrypted file copy also includes SSH and storage costs. Repeat with your workload before adopting the setting.

## Optional headless boot

Read [spark-headless.service](spark-headless.service) first. It runs before NVIDIA persistence and spark-attic when those units are in the boot transaction. After detaching any explicitly listed functions and unloading Wi-Fi and Bluetooth drivers it checks the framebuffer and DRM connectors. When no display is detected it attempts to unload display, audio, remote-control, PMU and vsock modules. The NVIDIA compute driver and UVM remain available. A connected display only guards the display and optional module section.

On each host, inspect the rendered service before installing. It can disable Wi-Fi and Bluetooth even with a display connected. This Bash example checks the hostname and refuses an existing local unit.

```bash
(
    set -eu
    host=$(uname -n)
    grep -Fxq "ConditionHost=$host" spark-headless.service || { echo "Wrong host"; exit 1; }
    unit="$host-headless.service"
    dest="/etc/systemd/system/$unit"
    test ! -e "$dest" && test ! -L "$dest" || { echo "Inspect existing $dest"; exit 1; }
    cat spark-headless.service
    systemd-analyze verify ./spark-headless.service
    read -r -p "Enable on next boot? [y/N] " answer
    [[ $answer == y ]] || exit 0
    sudo install -m 0644 spark-headless.service "$dest"
    sudo systemctl daemon-reload
    sudo systemctl enable "$unit"
)
```

After reboot, look at the actual module list as well as service status.

```bash
unit="$(uname -n)-headless.service"
systemctl show "$unit" -p ActiveState -p Result -p ExecMainStatus
sudo journalctl -b -o short-monotonic -u "$unit" -u nvidia-persistenced -u attic --no-pager
ip -br link
cat /proc/fb
lsmod | grep -E '^(nvidia|mlx5|mt7|btusb|bluetooth|snd|video|drm)'
nvidia-smi -L
```

Disable the unit with `sudo systemctl disable "$(uname -n)-headless.service"` and reboot to restore the normal hardware probing sequence. Stopping a completed oneshot cannot rebind the PCI functions. Undo any separate firmware settings, kernel arguments and masks you changed.

### Optional 2200 MHz GPU cap

[spark-gpu-clock.service](spark-gpu-clock.service) applies `nvidia-smi -lgc 0,2200` at boot. The GPU can clock down when idle. The unit runs as a system service and exits after applying the range. It leaves persistence mode, CPU clocks and memory clocks alone.

To stage the cap for the **next boot**, run the following in an interactive terminal from the repository root on each Spark. Both kernels use the same unit. Enabling it without `--now` leaves a running benchmark at its current settings.

```bash
sudo install -m 0644 spark-gpu-clock.service /etc/systemd/system/ &&
sudo systemctl enable spark-gpu-clock.service
```

After reboot, check the result on both hosts. The journal shows whether the driver accepted the command. Sample the graphics clock during a prefill to check the effective frequency under load.

```bash
journalctl -b -u spark-gpu-clock.service --no-pager
nvidia-smi --query-gpu=clocks.current.graphics --format=csv
```

If the driver or GPU is reinitialized after boot, recheck the clock under load. To reapply the cap between runs, use `sudo systemctl restart spark-gpu-clock.service`. Before frequency ramp tests, run `sudo systemctl disable --now spark-gpu-clock.service` on each host. Stopping the active service restores the driver defaults with `nvidia-smi -rgc`.

### Settings kept separate

- On the test pair, `nvidia-persistenced` reopened `/dev/nvidia-modeset` after the service finished. On the head, running `sudo systemctl mask nvidia-persistenced.service` and rebooting left only `nvidia` and `nvidia_uvm` from the NVIDIA stack. Verify your inference workload and the state of `attic.service` if trying this. Use `sudo systemctl unmask nvidia-persistenced.service` and reboot to reverse that mask.
- The optional [spark-attic](https://github.com/bertholomus/spark-attic) lender makes part of the firmware display reservation available to cooperating engines. On one boot it offered 512 MiB in one block. Check `/run/spark-attic/status.json` before and during a workload. This capacity is separate from the RAM Linux reports.
- We also tested `sudo systemctl mask serial-getty@ttyS0.service` on the head. This removes the serial login prompt after reboot. Keep it available if you use it for recovery. `sudo systemctl unmask serial-getty@ttyS0.service` followed by a reboot reverses the change.
- The trial kernel command line included `transparent_hugepage=never`. On one node it also included `modprobe.blacklist=mt7925e,btusb` and `module_blacklist=mt7925e,btusb,cfg80211,bluetooth`. Neither the headless unit nor the memory probes change boot arguments.

## Compare the installed 4 KiB and 64 KiB kernels

The [Spark ISO's Limine generator](https://github.com/memmam/arch-dgx-spark-iso/blob/6fa68d2c4c9efb787d21ebf38f1e8f43cca4e2fd/airootfs/root/limine-hooks/limine-mkconfig) sets `transparent_hugepage=never` on the 64 KiB kernel. To run the regular 4 KiB entry with the same settings, use [spark-limine.py](spark-limine.py) **from the repository root on each host**. This optional tool reads the installed menu, so it needs no hostname configuration. Keep a recovery console and a wired management path available.

```bash
sudo python3 spark-limine.py          # preview the diff only
sudo python3 spark-limine.py --apply  # after reviewing the diff
```

The tool matches the regular 64 KiB entry's THP policy and any of the two wireless blacklists above on that machine. Those blacklists disable the listed drivers on both regular entries. The tool checks Bash syntax, backs up both files under `/var/backups/spark-limine-*`, updates `/usr/local/bin/limine-mkconfig` for future kernel updates and changes only the regular 4 KiB entry in `/boot/limine.conf`. It preserves the default selection, fallbacks and other kernels. A custom generator or conflicting options can cause the check to stop without writing.

No reboot is automatic. Select **linux-dgx-spark** once in Limine and check `getconf PAGESIZE` (4096), `cat /proc/cmdline` and `cat /sys/kernel/mm/transparent_hugepage/enabled`. Use the same checks for **linux-dgx-spark-64k** (65536). To undo the change before any intervening kernel update, restore both files from the backup directory printed at installation. After a kernel update, compare the backups with the current files before restoring so the menu still points to installed kernels.

## Measure OS memory without a logged-in client

The three probes below launch transient services. Each checks the configured hostname and logs the kernel release and base page size. You can use the same rendered files on both kernels.

| Probe | What it changes | Wait before reconnecting |
| --- | --- | --- |
| [spark-boot-test.sh](spark-boot-test.sh) | Default `baseline` only samples. `trim` also removes three optional module groups until reloaded or rebooted. | 90 seconds for baseline, 3 minutes for trim |
| [spark-retest.sh](spark-retest.sh) | Requires those groups absent. Temporarily reloads and removes them to measure drift. | 4 minutes |
| [spark-reserves.sh](spark-reserves.sh) | Tests two VM sysctls on an idle 4 KiB or 64 KiB system with the expected defaults, restoring each in turn. | 3 minutes |

Run one probe at a time. The boot test never calls sudo. By default it measures memory through your user service manager. For a disconnected baseline, check `loginctl show-user "$UID" -p Linger --value` on that host. If it says `no`, keep a session open or run `loginctl enable-linger` once to keep your user services alive after logout.

Run `bash spark-boot-test.sh baseline`. With lingering enabled, close all SSH and SFTP sessions within 60 seconds and reconnect after 90 seconds. Read the results with

```bash
journalctl --user -b -u "$(uname -n)-boot-test.service" -o cat --no-pager
```

System memory totals are available to regular users. Per-process PSS may be unavailable for processes owned by others. For full process visibility or module removal, explicitly run the reviewed script as root from an interactive shell, e.g. `sudo bash spark-boot-test.sh trim`. A regular user's `trim` request exits before starting a unit. The separate retest and reserve probes still use sudo. Read system-level results with

```bash
sudo journalctl -b -u "$(uname -n)-boot-test.service" -o cat --no-pager
```

Use the corresponding `-retest` or `-reserves` unit for the other probes. Repeated runs in one boot append to the same journal. Check `Mode` and uptime. Redact the kernel command line and host details before publishing logs.

For a kernel comparison, run `baseline` on each boot with the engine stopped. Keep uptime, link settings, services and transparent huge page policy comparable. Compare both MemTotal and MemAvailable. Measure usable inference capacity separately.

The optional reserve experiment reads `getconf PAGESIZE` at runtime. It converts `/proc/zoneinfo` counts using 256 pages per MiB on 4 KiB kernels and 16 on 64 KiB kernels. The `free -k` columns already use KiB. Other page sizes, a watermark scale factor other than 10 or an initial DMA reserve ratio other than 256 stop the test before any writes.

Run the reserve experiment only on an idle node. It writes no persistent sysctl file. Verify `sysctl vm.watermark_scale_factor vm.lowmem_reserve_ratio` afterward, especially if interrupted. Changing reserves changes MemAvailable accounting and reclaim behavior.

## Offline checks

From the repository root, run `python3 -m unittest discover -s tests` to check rendering, network installation and RDMA command construction without changing the machine. On Linux the tests also run the reserve probe against temporary files with simulated page sizes. Run `bash -n` on each shell script and `systemd-analyze verify` on the rendered service before installation.
