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
