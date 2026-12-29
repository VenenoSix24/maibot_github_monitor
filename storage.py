"""监控基线状态与动态上传规则的原子持久化。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

STATE_FILENAME = "github_monitor_state.json"
DYNAMIC_RULES_FILENAME = "auto_upload_rules.json"
DYNAMIC_REPOS_FILENAME = "dynamic_repos.json"


def _atomic_write_json(path: Path, data: Any) -> None:
    """通过临时文件 + os.replace 原子写入 JSON，避免中途崩溃损坏文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def load_state(data_dir: Path, logger: Any) -> dict[str, dict[str, str]]:
    """读取仓库监控基线状态文件。"""
    path = Path(data_dir) / STATE_FILENAME
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            result: dict[str, dict[str, str]] = {}
            for key, val in raw.items():
                if isinstance(val, dict):
                    result[str(key)] = {str(k): str(v) for k, v in val.items() if v is not None}
            return result
    except Exception as exc:
        logger.warning("读取状态文件失败，将重新初始化: %s", exc)
    return {}


def save_state(data_dir: Path, state: dict[str, dict[str, str]]) -> None:
    """持久化仓库监控基线状态。"""
    _atomic_write_json(Path(data_dir) / STATE_FILENAME, state)


def load_dynamic_rules(data_dir: Path, logger: Any) -> dict[str, str]:
    """读取通过 /gh rule 绑定的快捷自动上传规则。"""
    path = Path(data_dir) / DYNAMIC_RULES_FILENAME
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items() if str(k).strip() and str(v).strip()}
    except Exception as exc:
        logger.warning("读取快捷规则文件失败: %s", exc)
    return {}


def save_dynamic_rules(data_dir: Path, rules: dict[str, str]) -> None:
    """持久化通过 /gh rule 绑定的快捷自动上传规则。"""
    _atomic_write_json(Path(data_dir) / DYNAMIC_RULES_FILENAME, rules)


def load_dynamic_repos(data_dir: Path, logger: Any) -> tuple[list[str], list[str]]:
    """读取通过 /gh add 与 /gh del 管理的动态监控仓库列表 (added, removed)。"""
    path = Path(data_dir) / DYNAMIC_REPOS_FILENAME
    if not path.exists():
        return [], []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            added = [str(x).strip() for x in (raw.get("added") or []) if str(x).strip()]
            removed = [str(x).strip() for x in (raw.get("removed") or []) if str(x).strip()]
            return added, removed
    except Exception as exc:
        logger.warning("读取动态仓库列表失败: %s", exc)
    return [], []


def save_dynamic_repos(data_dir: Path, added: list[str], removed: list[str]) -> None:
    """持久化通过 /gh add 与 /gh del 管理的动态监控仓库列表。"""
    _atomic_write_json(
        Path(data_dir) / DYNAMIC_REPOS_FILENAME,
        {"added": added, "removed": removed},
    )
