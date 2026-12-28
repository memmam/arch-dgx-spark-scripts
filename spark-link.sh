#!/usr/bin/env bash
# Direct cable, selected QSFP on both Sparks. Runtime settings only.
set -euo pipefail
head=(192.0.2.1 198.51.100.1)
worker=(192.0.2.2 198.51.100.2)
nets=(192.0.2.0/24 198.51.100.0/24)
case $(uname -n) in
    spark-head) me=("${head[@]}") peer=("${worker[@]}") server=1 ;;
    spark-worker) me=("${worker[@]}") peer=("${head[@]}") server=0 ;;
    *) echo "Expected spark-head or spark-worker" >&2; exit 1 ;;
esac
nic=(rail0 rail1)

case ${1:-} in
up)
    # Check both paths before changing either one. Leave existing networks alone.
    for i in 0 1; do
        net="${nets[i]}"
        addr=$(ip -o -4 address show dev "${nic[i]}")
        routes=$(ip -4 route show table all root "$net"
                 ip -4 route show table all match "$net" | awk '$1 != "default"')
        if [[ -n $addr || -n $routes ]]; then
            echo "Check existing addresses or routes for ${nic[i]} and $net" >&2
            exit 1
        fi
    done
    for i in 0 1; do
        dev=${nic[i]}
        sudo sysctl -qw "net.ipv4.conf.$dev.arp_ignore=1" "net.ipv4.conf.$dev.arp_announce=2"
        sudo ip link set dev "$dev" mtu 9000 up
        sudo ip -4 address add "${me[i]}/24" dev "$dev"
        ip -br -4 address show dev "$dev"
    done ;;
check)
    for i in 0 1; do
        ip -4 route get "${peer[i]}"
        ping -n -4 -I "${nic[i]}" -M do -s 8972 -c 3 -W 3 "${peer[i]}"
    done ;;
rdma)
    # For each path start spark-head first, then spark-worker. Requires rdma-core.
    case ${2:-} in 0|1) i=$2 ;; *) echo "Choose rdma 0 or rdma 1" >&2; exit 1 ;; esac
    if [[ $server == 1 ]]; then
        rping -s -a "${me[i]}"
    else
        rping -c -I "${me[i]}" -a "${peer[i]}" -C 5 -V -v
    fi ;;
*) echo "Usage: bash spark-link.sh {up|check|rdma 0|rdma 1}" >&2; exit 1 ;;
esac
