#!/bin/sh
set -eu
if command -v nft >/dev/null 2>&1; then
  nft list table ip couchpotato >/dev/null 2>&1 || nft add table ip couchpotato
  nft list chain ip couchpotato prerouting >/dev/null 2>&1 || \
    nft 'add chain ip couchpotato prerouting { type nat hook prerouting priority -100 ; }'
  nft list chain ip couchpotato prerouting 2>/dev/null | grep -q 'tcp dport 80 redirect to :8000' || \
    nft add rule ip couchpotato prerouting tcp dport 80 redirect to :8000 || true
  nft list chain ip couchpotato prerouting 2>/dev/null | grep -q 'tcp dport 443 redirect to :8443' || \
    nft add rule ip couchpotato prerouting tcp dport 443 redirect to :8443 || true
elif command -v iptables >/dev/null 2>&1; then
  iptables -t nat -C PREROUTING -p tcp --dport 80 -j REDIRECT --to-ports 8000 2>/dev/null || \
    iptables -t nat -A PREROUTING -p tcp --dport 80 -j REDIRECT --to-ports 8000 || true
  iptables -t nat -C PREROUTING -p tcp --dport 443 -j REDIRECT --to-ports 8443 2>/dev/null || \
    iptables -t nat -A PREROUTING -p tcp --dport 443 -j REDIRECT --to-ports 8443 || true
  iptables -t nat -C OUTPUT -o lo -p tcp --dport 80 -j REDIRECT --to-ports 8000 2>/dev/null || \
    iptables -t nat -A OUTPUT -o lo -p tcp --dport 80 -j REDIRECT --to-ports 8000 || true
  iptables -t nat -C OUTPUT -o lo -p tcp --dport 443 -j REDIRECT --to-ports 8443 2>/dev/null || \
    iptables -t nat -A OUTPUT -o lo -p tcp --dport 443 -j REDIRECT --to-ports 8443 || true
fi
rfkill unblock wlan 2>/dev/null || true
