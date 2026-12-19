"""控制面持久化状态库（hub_state.sqlite）：已批准配置快照与跨实例 reload_epochs。

本库与下游预算库 tier.sqlite 物理隔离，严禁向下游进程开放。
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlas_core import tier_store as core_tier_store

from .config import HubConfig, parse_hub_config_text
from .errors import HubError

GLOBAL_EPOCH_SCOPE = "__global__"
STATE_SCHEMA_VERSION = 1
META_TIER_INITIALIZED = "tier_store_initialized"
META_TIER_SCHEMA_VERSION = "tier_store_schema_version"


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
            try:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass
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
            try:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass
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


def is_tier_store_initialized(state_db: Path) -> bool:
    """检查控制面是否已登记过持久化预算库完成首次初始化（防止丢失后静默重建空库）。"""
    if not state_db.is_file():
        return False
    init_state_db(state_db)
    conn = _connect(state_db)
    try:
        row = conn.execute(
            "SELECT value FROM hub_state_meta WHERE key = ?",
            (META_TIER_INITIALIZED,),
        ).fetchone()
        return row is not None and str(row[0]) == "1"
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"查询预算库初始化标记失败: {type(exc).__name__}") from exc
    finally:
        conn.close()


def mark_tier_store_initialized(state_db: Path, *, schema_version: int = core_tier_store.SQLITE_SCHEMA_VERSION) -> None:
    init_state_db(state_db)
    conn = _connect(state_db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO hub_state_meta(key, value) VALUES (?, '1') "
                "ON CONFLICT(key) DO UPDATE SET value = '1'",
                (META_TIER_INITIALIZED,),
            )
            conn.execute(
                "INSERT INTO hub_state_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (META_TIER_SCHEMA_VERSION, str(int(schema_version))),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as exc:
        raise HubError("STATE_DB_ERROR", f"写入预算库初始化标记失败: {type(exc).__name__}") from exc
    finally:
        conn.close()


def verify_existing_tier_db(tier_db: Path) -> None:
    """严格以非创建模式校验已建立的持久化预算库（缺失、零字节、损坏或版本不兼容一律 fail-closed）。"""
    try:
        core_tier_store.SQLiteTierStore(
            tier_db,
            namespace="__hub_verify__",
            create_if_missing=False,
        )
    except core_tier_store.TierStoreError as exc:
        raise HubError(
            exc.error_code,
            f"持久化预算库校验失败（拒绝自动重建空库）: {exc.error_code}",
            retryable=exc.retryable,
        ) from exc


def ensure_tier_store_for_apply(
    state_db: Path,
    tier_db: Path,
    *,
    allow_reinit: bool = False,
) -> dict[str, Any]:
    """在本地 apply 时保障持久化预算库：仅首次启用允许初始化；已建立后缺失或损坏一律拒绝隐式重建。"""
    initialized = is_tier_store_initialized(state_db)
    prev_approved = load_approved_config(state_db)
    prev_had_persistent = prev_approved is not None and any(
        w.enabled and w.tier_store == "persistent"
        for w in prev_approved.config.worlds.values()
    )

    if not allow_reinit:
        if initialized or prev_had_persistent:
            verify_existing_tier_db(tier_db)
            if not initialized:
                mark_tier_store_initialized(state_db)
            return {"action": "verified"}
        if tier_db.exists():
            # 文件已存在但控制面尚未标记：先按非创建模式验证，防止覆盖损坏或零字节历史库
            verify_existing_tier_db(tier_db)
            mark_tier_store_initialized(state_db)
            return {"action": "verified_existing"}
        try:
            core_tier_store.init_sqlite_tier_db(tier_db)
        except core_tier_store.TierStoreError as exc:
            raise HubError(
                exc.error_code,
                f"初始化持久化预算库失败: {exc.error_code}",
                retryable=exc.retryable,
            ) from exc
        mark_tier_store_initialized(state_db)
        return {"action": "initialized"}

    # 显式管理员修复/重建路径（allow_reinit=True）：若损坏或零字节则移除损坏文件后重新初始化
    if tier_db.exists():
        try:
            verify_existing_tier_db(tier_db)
            mark_tier_store_initialized(state_db)
            return {"action": "healthy_no_change"}
        except HubError:
            for p in (tier_db, Path(f"{tier_db}-wal"), Path(f"{tier_db}-shm")):
                if p.exists():
                    p.unlink()
    try:
        core_tier_store.init_sqlite_tier_db(tier_db)
    except core_tier_store.TierStoreError as exc:
        raise HubError(
            exc.error_code,
            f"重建持久化预算库失败: {exc.error_code}",
            retryable=exc.retryable,
        ) from exc
    mark_tier_store_initialized(state_db)
    return {"action": "reinitialized"}
