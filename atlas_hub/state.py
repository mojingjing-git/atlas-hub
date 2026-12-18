"""控制面持久化状态库（hub_state.sqlite）：已批准配置快照与跨实例 reload_epochs。

本库与下游预算库 tier.sqlite 物理隔离，严禁向下游进程开放。
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .config import HubConfig, parse_hub_config_text
from .errors import HubError

GLOBAL_EPOCH_SCOPE = "__global__"
STATE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class ApprovedRegistryState:
    revision: int
    config_hash: str
    config: HubConfig
    approved_ms: int


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 3000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"无法打开控制面状态库: {type(exc).__name__}") from exc


def init_state_db(db_path: Path) -> None:
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS hub_state_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS approved_registry (
                    id            INTEGER PRIMARY KEY CHECK (id = 1),
                    revision      INTEGER NOT NULL,
                    config_hash   TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    approved_ms   INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reload_epochs (
                    scope       TEXT PRIMARY KEY,
                    epoch       INTEGER NOT NULL,
                    updated_ms  INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO hub_state_meta(key, value) VALUES ('state_schema_version', ?)",
                (str(STATE_SCHEMA_VERSION),),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"初始化控制面状态库失败: {type(exc).__name__}") from exc
    finally:
        conn.close()


def apply_approved_config(
    db_path: Path,
    cfg: HubConfig,
    *,
    bump_scopes: tuple[str, ...] = (GLOBAL_EPOCH_SCOPE,),
) -> tuple[ApprovedRegistryState, dict[str, int]]:
    """将本地 CLI 批准的规范化配置快照原子固化至 hub_state.sqlite，并同步递增 reload_epochs。"""
    init_state_db(db_path)
    snap_json = cfg.canonical_json()
    cfg_hash = cfg.config_hash()
    now_ms = int(time.time() * 1000)

    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT revision FROM approved_registry WHERE id = 1").fetchone()
            new_rev = (int(row[0]) if row else 0) + 1
            conn.execute(
                """
                INSERT INTO approved_registry(id, revision, config_hash, snapshot_json, approved_ms)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    revision = excluded.revision,
                    config_hash = excluded.config_hash,
                    snapshot_json = excluded.snapshot_json,
                    approved_ms = excluded.approved_ms
                """,
                (new_rev, cfg_hash, snap_json, now_ms),
            )
            for scope in bump_scopes:
                erow = conn.execute("SELECT epoch FROM reload_epochs WHERE scope = ?", (scope,)).fetchone()
                new_ep = (int(erow[0]) if erow else 0) + 1
                conn.execute(
                    """
                    INSERT INTO reload_epochs(scope, epoch, updated_ms)
                    VALUES (?, ?, ?)
                    ON CONFLICT(scope) DO UPDATE SET
                        epoch = excluded.epoch,
                        updated_ms = excluded.updated_ms
                    """,
                    (scope, new_ep, now_ms),
                )
            epochs = {
                str(r[0]): int(r[1])
                for r in conn.execute("SELECT scope, epoch FROM reload_epochs").fetchall()
            }
            conn.execute("COMMIT")
            return (
                ApprovedRegistryState(
                    revision=new_rev,
                    config_hash=cfg_hash,
                    config=cfg,
                    approved_ms=now_ms,
                ),
                epochs,
            )
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"写入已批准配置快照失败: {type(exc).__name__}") from exc
    finally:
        conn.close()


def load_approved_config(db_path: Path) -> ApprovedRegistryState | None:
    """从控制面状态库读取已批准的规范化配置快照（消除哈希校验与二次读盘间的 TOCTOU 竞态）。"""
    if not db_path.is_file():
        return None
    init_state_db(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT revision, config_hash, snapshot_json, approved_ms FROM approved_registry WHERE id = 1"
        ).fetchone()
        if row is None:
            return None
        cfg = parse_hub_config_text(str(row[2]))
        if cfg.config_hash() != str(row[1]):
            raise HubError("STATE_DB_CORRUPT", "已批准配置快照摘要校验不通过")
        return ApprovedRegistryState(
            revision=int(row[0]),
            config_hash=str(row[1]),
            config=cfg,
            approved_ms=int(row[3]),
        )
    except HubError:
        raise
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"读取已批准配置快照失败: {type(exc).__name__}") from exc
    finally:
        conn.close()


def bump_reload_epoch(db_path: Path, scope: str = GLOBAL_EPOCH_SCOPE) -> int:
    """原子递增指定作用域的 reload_epoch（__global__ 或具体 world_id）。"""
    init_state_db(db_path)
    now_ms = int(time.time() * 1000)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT epoch FROM reload_epochs WHERE scope = ?", (scope,)).fetchone()
            new_ep = (int(row[0]) if row else 0) + 1
            conn.execute(
                """
                INSERT INTO reload_epochs(scope, epoch, updated_ms)
                VALUES (?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                    epoch = excluded.epoch,
                    updated_ms = excluded.updated_ms
                """,
                (scope, new_ep, now_ms),
            )
            conn.execute("COMMIT")
            return new_ep
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"递增重载纪元失败: {type(exc).__name__}") from exc
    finally:
        conn.close()


def read_revision_and_epochs(conn: sqlite3.Connection) -> tuple[int, dict[str, int]]:
    """使用常驻读连接在单次极速往返中读取当前已批准版本号与全部 reload_epochs（热路径零 DDL/零重建连接）。"""
    try:
        row = conn.execute("SELECT revision FROM approved_registry WHERE id = 1").fetchone()
        rev = int(row[0]) if row is not None else 0
        epochs = {
            str(r[0]): int(r[1])
            for r in conn.execute("SELECT scope, epoch FROM reload_epochs").fetchall()
        }
        return rev, epochs
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"读取控制面状态失败: {type(exc).__name__}") from exc


def open_reader_connection(db_path: Path) -> sqlite3.Connection:
    """打开仅用于热路径只读轮询的轻量连接（不执行 WAL DDL）。"""
    init_state_db(db_path)
    try:
        conn = sqlite3.connect(str(db_path), timeout=3.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 3000")
        return conn
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"无法打开控制面只读连接: {type(exc).__name__}") from exc


def load_approved_config_from_conn(conn: sqlite3.Connection) -> ApprovedRegistryState | None:
    try:
        row = conn.execute(
            "SELECT revision, config_hash, snapshot_json, approved_ms FROM approved_registry WHERE id = 1"
        ).fetchone()
        if row is None:
            return None
        cfg = parse_hub_config_text(str(row[2]))
        if cfg.config_hash() != str(row[1]):
            raise HubError("STATE_DB_CORRUPT", "已批准配置快照摘要校验不通过")
        return ApprovedRegistryState(
            revision=int(row[0]),
            config_hash=str(row[1]),
            config=cfg,
            approved_ms=int(row[3]),
        )
    except HubError:
        raise
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"读取已批准配置快照失败: {type(exc).__name__}") from exc


def read_reload_epochs(db_path: Path) -> dict[str, int]:
    if not db_path.is_file():
        return {}
    init_state_db(db_path)
    conn = _connect(db_path)
    try:
        rows = conn.execute("SELECT scope, epoch FROM reload_epochs").fetchall()
        return {str(r[0]): int(r[1]) for r in rows}
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"读取重载纪元失败: {type(exc).__name__}") from exc
    finally:
        conn.close()
