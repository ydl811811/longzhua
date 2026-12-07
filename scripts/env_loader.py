#!/usr/bin/env python3
"""从 ``.env`` 文件读取凭据。

**为什么不用 ``os.environ``**：Hermes cron 通过 ``build_subprocess_env()``
启动 no_agent 脚本子进程，该函数会剥离 secret / provider 类环境变量，
``~/.hermes/.env`` 的键不会进入 ``os.environ``。
症状是手动跑正常、cron 里静默失效。

优先级：显式环境变量 > ``.env`` 文件 > 抛错（绝不返回空串）。
"""

from __future__ import annotations

import os
from pathlib import Path


def parse_env_file(path: Path) -> dict[str, str]:
    """解析 ``.env``（支持 ``export K=V`` / 单双引号 / 注释），不依赖外部包。"""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            result[key] = val
    return result


def _candidate_env_files() -> list[Path]:
    """按优先级列出候选 ``.env``：当前 profile → 主 profile。"""
    home = Path.home()
    candidates: list[Path] = []
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    if hermes_home:
        candidates.append(Path(hermes_home) / ".env")
    profile_root = Path(os.environ.get("HERMES_PROFILE_ROOT", "").strip() or (home / ".hermes"))
    candidates.append(profile_root / ".env")
    candidates.append(home / ".hermes" / ".env")
    seen: set[Path] = set()
    uniq: list[Path] = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def env_value(key: str, *, required: bool = True, default: str = "") -> str:
    """取一个配置值。找不到且 ``required=True`` 时抛 ``RuntimeError``。"""
    val = (os.environ.get(key) or "").strip()
    if val:
        return val
    for path in _candidate_env_files():
        val = parse_env_file(path).get(key, "").strip()
        if val:
            return val
    if required:
        raise RuntimeError(
            f"缺少配置 {key}：请在 {Path.home() / '.hermes' / '.env'} 中设置 "
            f"（cron 环境不注入 .env，本模块会直接解析文件）"
        )
    return default


def env_email_config() -> dict[str, str]:
    """返回 QQ 邮箱连接配置：address / password / imap_host / smap_host / home_address。"""
    address = env_value("EMAIL_ADDRESS")
    password = env_value("EMAIL_PASSWORD")
    return {
        "address": address,
        "password": password,
        "imap_host": env_value("EMAIL_IMAP_HOST", required=False, default="imap.qq.com"),
        "imap_port": env_value("EMAIL_IMAP_PORT", required=False, default="993"),
        "smtp_host": env_value("EMAIL_SMTP_HOST", required=False, default="smtp.qq.com"),
        "smtp_port": env_value("EMAIL_SMTP_PORT", required=False, default="587"),
        "home_address": env_value("EMAIL_HOME_ADDRESS", required=False, default=address),
    }


if __name__ == "__main__":
    cfg = env_email_config()
    print("address      :", cfg["address"])
    print("password     : [REDACTED] len=%d" % len(cfg["password"]))
    print("imap         : %s:%s" % (cfg["imap_host"], cfg["imap_port"]))
    print("smtp         : %s:%s" % (cfg["smtp_host"], cfg["smtp_port"]))
    print("home_address :", cfg["home_address"])
