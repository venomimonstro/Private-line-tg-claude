#!/usr/bin/env bash
# Deprecated: this pre-direct-Xray gate cannot certify the paid provisioning path.
set -Eeuo pipefail

echo "PRODUCTION FAIL: this legacy gate probes Marzban and cannot certify paid-key delivery."
echo "New paid VPN keys require standalone direct Xray."
echo "Configure node SSH access, then run: cd /opt/private-line && bash update.sh"
exit 2
