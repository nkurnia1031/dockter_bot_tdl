#!/usr/bin/env bash
set -euo pipefail

mkdir -p /tmp/tor-data
tor --SocksPort 127.0.0.1:9050 --DataDirectory /tmp/tor-data --Log "notice file /tmp/tor.log" &

exec python3 -m tme3bot.web_recorder.server
