#!/usr/bin/env bash
# Telepites: a vezerlo root tulajdonu helyre kerul (rootkent fut, ne a home-bol).
set -euo pipefail
cd "$(dirname "$0")"
sudo install -D -m 0644 -o root -g root fan_curve.py /usr/local/lib/rpi5-fan-curve/fan_curve.py
sudo install -m 0644 -o root -g root rpi5-fan-curve.service /etc/systemd/system/rpi5-fan-curve.service
sudo systemctl daemon-reload
sudo systemctl enable rpi5-fan-curve.service
sudo systemctl restart rpi5-fan-curve.service
systemctl is-active rpi5-fan-curve.service
