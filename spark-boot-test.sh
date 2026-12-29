#!/usr/bin/env bash
# Baseline uses the user manager. Run as root for trim or full process PSS.
# Read with journalctl --user -b -u this-host-boot-test.service (omit --user for root).
mode=${1:-baseline}
if (( $# > 1 )) || [[ $mode != baseline && $mode != trim ]]; then
    echo "Usage: $0 [baseline|trim]" >&2
    exit 2
fi

scope=()
if (( EUID != 0 )); then
    if [[ $mode == trim ]]; then
        echo "Run trim explicitly as root to remove kernel modules." >&2
        exit 1
    fi
    scope=(--user)
    if [[ $(loginctl show-user "$UID" -p Linger --value) != yes ]]; then
        echo "Keep a session open. For disconnected tests, enable lingering first." >&2
    fi
fi

exec systemd-run "${scope[@]}" --no-ask-password --unit=this-host-boot-test --collect --expand-environment=no \
    --description="Local Spark disconnected memory test" /usr/bin/bash -euc '
export LC_ALL=C
[[ $(</proc/sys/kernel/hostname) == this-host ]] || { echo "Expected this-host"; exit 1; }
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
    if (( EUID != 0 )); then echo "PSS is limited to processes readable by this user."; fi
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
' this-host-boot-test "$mode"
