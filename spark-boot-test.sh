#!/usr/bin/env bash
# Run with no argument to measure only. "trim" additionally runs the one-way tests.
# Disconnect SSH and SFTP within 60 seconds. Allow 90 seconds or 3 minutes with trim.
# Read with: sudo journalctl -b -u this-host-boot-test.service -o cat --no-pager
sudo systemd-run --unit=this-host-boot-test --collect --expand-environment=no \
    --description="Local Spark disconnected memory test" /usr/bin/bash -euc '
export LC_ALL=C
[[ $(</proc/sys/kernel/hostname) == this-host ]] || { echo "Expected this-host"; exit 1; }
case "$1" in baseline|trim) ;; *) echo "Use baseline or trim"; exit 1 ;; esac
previous=

sample() {
    local label=$1 rows
    rows=$(free -k -s 2 -c 5)
    if [[ $label == "Starting state" ]]; then echo "$rows"; fi
    set -- $(awk "/^Mem:/ {print \$3}" <<<"$rows" | sort -n)
    [[ $# == 5 ]] || { echo "Incomplete sample"; exit 1; }
    echo "$label   median $3 KiB   sorted [$*]"
    if [[ -n ${previous:-} ]]; then echo "Reduction $((previous - $3)) KiB"; fi
    previous=$3
}

sleep 60
echo "Kernel $(uname -r)   page size $(getconf PAGESIZE) bytes"
echo "Mode $1   uptime $(</proc/uptime)"
sample "Starting state"
if [[ $1 == baseline ]]; then
    cat /proc/cmdline /proc/fb
    grep -E "^(MemTotal|MemFree|MemAvailable|Buffers|Cached|KReclaimable|SReclaimable|PageTables):" /proc/meminfo
    lsmod | grep -E "^(snd|soundcore|nvidia|drm|cec|video|ttm|rc_core|arm_.*pmu|vsock|mt7|btusb|bluetooth|mlx5)" || true
    ps -eo pid,ppid,pss,comm --sort=-pss | head -25
    exit 0
fi

if [[ ! -r /proc/fb || -d /sys/module/nvidia_drm || -d /sys/module/nvidia_modeset ]] || grep -q . /proc/fb; then
    echo "Display stack active or unknown. Leaving modules alone."
    exit 1
fi

remove_group() {
    local label=$1 m
    shift
    local -a loaded=()
    for m; do
        if [[ -d /sys/module/$m ]]; then loaded+=("$m"); fi
    done
    if (( ${#loaded[@]} == 0 )); then echo "$label already absent, skipped"; return 0; fi
    echo "Removing ${loaded[*]}"
    for m in "${loaded[@]}"; do
        if [[ -d /sys/module/$m ]]; then rmmod "$m"; fi
    done
    sleep 10
    sample "$label off"
    for m; do
        [[ ! -d /sys/module/$m ]] || { echo "Discard sample, $m reloaded"; exit 1; }
    done
}

remove_group Audio snd_hda_acpi snd_hda_codec_tegrahdmi snd_hda_codec_hdmi snd_sof_mt8901 \
    snd_hda_codec snd_hda_core snd_hwdep snd_pcm snd_timer snd soundcore
remove_group Display drm_ttm_helper ttm drm_display_helper cec video
remove_group Misc rc_core arm_spe_pmu arm_smmuv3_pmu vsock
' this-host-boot-test "${1:-baseline}"
