#!/usr/bin/env bash
# Idle Spark only (4 KiB or 64 KiB). Disconnect within a minute. Read after 3 minutes:
# sudo journalctl -b -u this-host-reserves.service --no-pager -o cat
sudo systemd-run --unit=this-host-reserves --collect --expand-environment=no \
    --description="Local Spark temporary allocator tests" /usr/bin/bash -euc "$(cat <<'PROBE'
export LC_ALL=C
set -o pipefail
page_bytes=$(getconf PAGESIZE)
echo "Kernel $(uname -r)   page size $page_bytes bytes"
case "$page_bytes" in
    4096|65536) pages_per_mib=$((1048576 / page_bytes)) ;;
    *) echo "Unsupported page size. Skipping."; exit 1 ;;
esac
cd /proc/sys/vm
sleep 60
scale=$(<watermark_scale_factor)
ratios=$(<lowmem_reserve_ratio)
read -ra ratio <<<"$ratios"
[[ $(</proc/sys/kernel/hostname) == this-host && $scale == 10 && ${ratio[0]} == 256 ]] ||
    { echo "Unexpected host or defaults. Skipping."; exit 1; }
ratio[0]=512

sample() {
    local rows used free avail reserve dma protected
    sleep 4
    rows=$(free -k -s 2 -c 5)
    read -r used free avail < <(awk '/^Mem:/ {print $3,$4,$7}' <<<"$rows" | sort -nk1,1 | sed -n '3p')
    read -r reserve dma protected < <(awk '
        /^Node / {zone=$4; managed=high=0}
        $1=="pages" && $2=="free" && zone=="DMA" {dma=$3}
        $1=="boost" && $2!=0 {boost=1}
        $1=="high" {high=$2}
        $1=="managed" {managed=$2}
        $1=="protection:" {
            gsub(/[(),]/," "); p=0
            for(i=2;i<=NF;i++) if($i+0>p) p=$i+0
            if(zone=="DMA") protect=p
            sum+=(high+p<managed ? high+p : managed)
        }
        END {if(sum && dma!="" && !boost) print sum,dma,protect}
    ' /proc/zoneinfo) || { echo "Unexpected zone data or active watermark boost. Aborting."; exit 1; }
    if [[ $1 == Start ]]; then base_res=$reserve; base_free=$free; base_avail=$avail; fi
    # zoneinfo counts base pages, whereas free -k already reports KiB.
    awk -v label="$1" -v ppm="$pages_per_mib" -v r="$reserve" -v d="$dma" -v p="$protected" -v u="$used" \
        -v dr="$((base_res-reserve))" -v df="$((free-base_free))" -v da="$((avail-base_avail))" \
        'BEGIN {printf "%-10s %8.2f %8.2f %9.2f %9.2f %9.2f %9.2f %9.2f\n",
                       label,r/ppm,dr/ppm,d/ppm,p/ppm,df/1024,da/1024,u/1024}'
}
echo "All values in MiB. Changes relative to Start."
echo "Phase       Reserve  Res-cut  DMA-free  DMA-prot    d-Free   d-Avail      Used"
sample Start
trap 'exit 1' HUP INT TERM
trap 'echo "$scale" > watermark_scale_factor' EXIT
echo 5 > watermark_scale_factor
[[ $(<watermark_scale_factor) == 5 ]]
sample Scale5
echo "$scale" > watermark_scale_factor
[[ $(<watermark_scale_factor) == "$scale" ]]
trap - EXIT
sample Reset

trap 'echo "$ratios" > lowmem_reserve_ratio' EXIT
echo "${ratio[*]}" > lowmem_reserve_ratio
read -ra applied <lowmem_reserve_ratio
[[ "${applied[*]}" == "${ratio[*]}" ]]
sample DMA512
echo "$ratios" > lowmem_reserve_ratio
[[ $(<lowmem_reserve_ratio) == "$ratios" ]]
trap - EXIT
sample Final
echo "Restored scale $(<watermark_scale_factor), ratios $(<lowmem_reserve_ratio)"
PROBE
)"
