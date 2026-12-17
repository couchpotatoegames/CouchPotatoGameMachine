#!/bin/sh
set -eu
command -v rfkill >/dev/null 2>&1 && rfkill unblock wifi || true
command -v rfkill >/dev/null 2>&1 && rfkill unblock all || true
command -v iw >/dev/null 2>&1 && iw reg set DE || true
exit 0
