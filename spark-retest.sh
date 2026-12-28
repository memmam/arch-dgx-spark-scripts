#!/usr/bin/env bash
# Run on this-host over SSH. Disconnect all sessions within 60 seconds.
# After 4 minutes, read: sudo journalctl -b -u this-host-retest.service -o cat --no-pager
sudo systemd-run --unit=this-host-retest --collect --expand-environment=no \
    --description="Local Spark idle module comparison" /usr/bin/bash -euc '
export LC_ALL=C
[[ $(</proc/sys/kernel/hostname) == this-host ]] || { echo "Expected this-host"; exit 1; }

# Each list is in removal order. Keep rc_core loaded until CEC is gone.
misc="rc_core arm_spe_pmu arm_smmuv3_pmu vsock"
display="drm_ttm_helper ttm drm_display_helper cec video"
audio="snd_hda_acpi snd_hda_codec_tegrahdmi snd_hda_codec_hdmi snd_sof_mt8901 "
audio+="snd_hda_codec snd_hda_core snd_hwdep snd_pcm snd_timer snd soundcore"
all="$audio $display $misc"

check() {
    local m present=""
    for m in $all; do
        if [[ -d /sys/module/$m ]]; then present+="$m "; fi
    done
    [[ ${present% } == "$1" ]] || { echo "Unexpected module state. Expected [$1], found [$present]"; exit 1; }
}

cleanup() {
    local m
    for m in $all; do
        if [[ -d /sys/module/$m ]]; then rmmod "$m" || echo "Still loaded: $m"; fi
    done
}

med=()
sample() {
    local label=$1 rows
    sleep 10
    check "$2"
    rows=$(free -k -s 2 -c 5)
    check "$2"
    set -- $(awk "/^Mem:/ {print \$3}" <<<"$rows" | sort -n)
    [[ $# == 5 ]] || { echo "Missing samples"; exit 1; }
    med+=("$3")
    echo "$label   median $3 KiB   sorted [$*]"
}

sleep 60
echo "Kernel $(uname -r)   page size $(getconf PAGESIZE) bytes"
sample "Baseline" ""
trap cleanup EXIT
modprobe -a $misc
sample "+ misc" "$misc"
modprobe -a $display
sample "+ display helpers" "$display $misc"
modprobe -a $audio
sample "+ audio" "$all"
rmmod $audio
sample "- audio" "$display $misc"
rmmod $display
sample "- display helpers" "$misc"
rmmod $misc
sample "- misc" ""
trap - EXIT

echo "Loaded minus unloaded, KiB (load / unload)"
echo "Misc     $((med[1]-med[0])) / $((med[5]-med[6]))"
echo "Display  $((med[2]-med[1])) / $((med[4]-med[5]))"
echo "Audio    $((med[3]-med[2])) / $((med[3]-med[4]))"
echo "Baseline drift $((med[6]-med[0])) KiB"
'
