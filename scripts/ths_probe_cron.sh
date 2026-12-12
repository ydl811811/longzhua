#!/bin/bash
# 同花顺 Financial-API 盘中取数测试（一次性，2026-12-08）
# 日期守卫：非 20261208 直接退出，防止遗留（THS_PROBE_FORCE=1 可绕过，仅供自测）
if [ "$THS_PROBE_FORCE" != "1" ] && [ "$(date +%Y%m%d)" != "20261208" ]; then
  exit 0
fi
cd /home/yu/.hermes/cache/scratch || exit 1
exec /usr/bin/python3 -u ths_intraday_probe.py "$(date +%H:%M)" \
  >> /home/yu/.hermes/logs/ths_probe.log 2>&1
