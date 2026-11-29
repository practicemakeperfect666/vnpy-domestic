"""配置加载：secrets.yaml 的查找与读取（全项目唯一实现）。

**账户隔离**：当前目录存在 `.vntrader` 时，只读
`./.vntrader/secrets.yaml`，不再回退仓库/家目录，避免实盘与模拟盘互相读错配置。
只有当前目录没有 `.vntrader`（脚本/测试等场景），才依次回退：

1. `<仓库根>/.vntrader/secrets.yaml`
2. `~/.vntrader/secrets.yaml`

读失败（文件损坏/无 pyyaml）返回空 dict，不抛异常——通知/控制是可选功能，
不能因为一个配置文件把交易进程带崩。
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def default_db_dir() -> Path:
    """监控库（monitor / realtime / market）的默认目录：仓库根的**上一级**。

    也就是「项目外部的同级目录」：

        C:\\...\\Desktop\\vnpy\\vnpy-domestic   ← 仓库
        C:\\...\\Desktop\\vnpy\\               ← 默认落这里（实盘/模拟盘天然共享同一份）

    装进 site-packages 时没有「项目同级目录」这个概念，退回 ~/vnpy-data。
    三个进程（实盘 / 模拟盘 / web 后端）都用这个函数解析，保证默认值永远一致。
    """
    if "site-packages" in REPO_ROOT.parts:
        return Path.home() / "vnpy-data"
    return REPO_ROOT.parent


def default_monitor_db_path() -> Path:
    """MONITOR_DB_PATH 的默认值：`<仓库根>/../monitor.db`。"""
    return default_db_dir() / "monitor.db"


def candidate_paths() -> list[Path]:
    """账户目录存在 `.vntrader` 时只读它；否则回退仓库/家目录。"""
    account_dir = Path.cwd() / ".vntrader"
    if account_dir.is_dir():
        return [account_dir / "secrets.yaml"]
    return [
        REPO_ROOT / ".vntrader" / "secrets.yaml",
        Path.home() / ".vntrader" / "secrets.yaml",
    ]


def find_secrets() -> Path | None:
    """返回第一个存在的 secrets.yaml（不保证能解析）。"""
    for path in candidate_paths():
        if path.exists():
            return path
    return None


def load_secrets(config_path: Path | str | None = None) -> dict:
    """读取 secrets.yaml；找不到/解析失败一律返回 {}。"""
    path = Path(config_path) if config_path else find_secrets()
    if path is None or not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}
