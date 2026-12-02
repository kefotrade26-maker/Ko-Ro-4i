#!/usr/bin/env bash
# restart.sh — graceful restart of KoveerBridge services.
set -u
cd "$(dirname "$0")"
./stop.sh
sleep 1
./start.sh
