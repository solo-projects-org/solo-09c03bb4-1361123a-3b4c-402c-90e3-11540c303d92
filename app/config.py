"""路径与运行配置。"""

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = APP_DIR / "templates"
STATIC_DIR = APP_DIR / "static"
SAMPLES_DIR = PROJECT_ROOT / "samples"


def default_db_path() -> str:
    """SQLite 数据库路径：优先环境变量 DB_PATH，否则放在项目 data/ 下。"""
    return os.environ.get("DB_PATH", str(PROJECT_ROOT / "data" / "archive.db"))


def default_reports_dir() -> str:
    """制表成品 CSV 的落盘目录。

    优先环境变量 REPORTS_DIR；否则放在数据库所在目录的 reports/ 下，
    与数据库同处挂载卷（容器内即 /data/reports），服务重启后成品仍在。
    """
    env_dir = os.environ.get("REPORTS_DIR")
    if env_dir:
        return env_dir
    return str(Path(default_db_path()).resolve().parent / "reports")
