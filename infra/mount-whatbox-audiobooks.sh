#!/usr/bin/env bash
set -euo pipefail

MOUNT_POINT="/home/ubuntu/family-meal-planner/chaptarr/media/audiobooks"
mkdir -p "$MOUNT_POINT"

if ! mountpoint -q "$MOUNT_POINT"; then
  /usr/bin/sshfs -o ro,allow_other,uid=1000,gid=1000,reconnect,ServerAliveInterval=15 \
    luckycap33@ranger.whatbox.ca:/home/luckycap33/media/Audiobooks \
    "$MOUNT_POINT"
fi
