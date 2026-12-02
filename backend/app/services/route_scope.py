"""受限路线分区与协作范围凭据领域服务。

业务背景（本次共同复核）：
- 迁徙路线原本没有可供协作队列继续核对的路线范围文件；本服务新增
  “导出受限路线分区 / 发放路线范围凭据”能力。
- 位置记录的北段改为只可按分区分享；本次共同复核另留一份确切的细范围
  （逐点）资格，完整细范围在同一复核轮次内只允许一份有效发放。
- 甲组（已预约）与乙组（刚完成独立现场核验）均持有可接收细范围的有效
  核对凭据并同时申请；领取冲突按“首轮串行领取 + 预约优先序”仲裁，
  负方只取得北段分区资料，南段仍按各组原有许可。
- 签收以“终端实际持有的文件 + 文件校验和/令牌”为准：文件生成不等于
  实际到手，工作台未收到签收也不能据此把细范围重发给另一组。
- 领取/重试按申请号与幂等键去重：首笔响应丢失后的重试只返回同一份
  发放，不会产生第二份有效细范围。
- 早前合法取得的精细文件不可变：保留真实发放时间与精度，新文件不得
  冒用旧件编号或回填时间。

持久化：复用 app.store 的 sqlite 数据库文件，新增 rs_* 表，保证与
通用模块数据同库、随 WORKBENCH_DB 重定向。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.seed import SEED_ROWS
from app.store import store

DEFAULT_ROUND_KEY = "JR2026-CO-REVIEW"
ROUTE_MODULE = "migration_track"
ROUTE_ENTRY_ID = 1

FINE = "fine"
PARTITION = "partition"

PRECISION_LABEL = {
    FINE: "细范围（逐点精度）",
    PARTITION: "分区（分区核对精度）",
}

# ── 称谓归一化：测试脚本/终端可能使用中文组名、代号或英文名 ──────────────
GROUP_ALIASES: dict[str, str] = {
    "甲": "GA", "甲组": "GA", "甲协作组": "GA", "协作组甲": "GA",
    "group_a": "GA", "group-a": "GA", "ga": "GA", "a": "GA",
    "jia": "GA",
    "乙": "GB", "乙组": "GB", "乙协作组": "GB", "协作组乙": "GB",
    "group_b": "GB", "group-b": "GB", "gb": "GB", "b": "GB",
    "yi": "GB",
    "丙": "GC", "丙组": "GC", "丙协作组": "GC", "协作组丙": "GC",
    "group_c": "GC", "group-c": "GC", "gc": "GC", "c": "GC",
    "bing": "GC",
}

PRECISION_ALIASES: dict[str, str] = {
    "fine": FINE, "fine_scope": FINE, "point": FINE,
    "细": FINE, "细范围": FINE, "精细": FINE, "精细文件": FINE,
    "细件": FINE, "细件编号": FINE, "逐点": FINE, "逐点精度": FINE,
    "partition": PARTITION, "partition_only": PARTITION, "zone": PARTITION,
    "分区": PARTITION, "分区资料": PARTITION, "分区件": PARTITION,
    "分区精度": PARTITION,
}

CHECK_TYPE_ALIASES: dict[str, str] = {
    "逐点核对": FINE, "逐点复核": FINE, "逐点": FINE,
    "point_check": FINE, "point": FINE, "pointwise": FINE,
    "分区核对": PARTITION, "分区复核": PARTITION,
    "partition_check": PARTITION, "partition": PARTITION,
}

# 有效发放状态（占用本轮唯一细范围名额）
ACTIVE_GRANT_STATUSES = ("issued", "downloaded", "received", "signed")


class ScopeRuleError(Exception):
    """业务规则拒绝；code 供调用方/测试稳定断言。"""

    def __init__(self, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def normalize_group(code: str | None) -> str | None:
    if code is None:
        return None
    text = str(code).strip()
    if not text:
        return None
    return GROUP_ALIASES.get(text.casefold(), GROUP_ALIASES.get(text, text))


def normalize_precision(value: str | None, default: str = FINE) -> str:
    if value is None or not str(value).strip():
        return default
    key = str(value).strip()
    return PRECISION_ALIASES.get(key.casefold(), PRECISION_ALIASES.get(key, default))


def normalize_check_type(value: str | None) -> str:
    key = str(value or "").strip()
    mapped = CHECK_TYPE_ALIASES.get(key) or CHECK_TYPE_ALIASES.get(key.casefold())
    if not mapped:
        raise ScopeRuleError(
            "CHECK_TYPE_INVALID",
            f"核对类型「{value}」不属于可提交范围（仅支持：逐点核对 / 分区核对）",
        )
    return mapped


# ── 本轮共同复核的范围目录（北段受限、南段原许可） ────────────────────────
def build_round_catalog(round_key: str = DEFAULT_ROUND_KEY) -> dict[str, Any]:
    return {
        "round_key": round_key,
        "title": "2026年藏羚羊迁徙路线共同复核（北段受限路线分区）",
        "route_module": ROUTE_MODULE,
        "route_entry_id": ROUTE_ENTRY_ID,
        "route_name": "藏羚羊#A034 迁徙路线（羌塘草原→可可西里→卓乃湖→唐古拉山）",
        "joint_review": True,
        "fine_slot_limit": 1,
        "location_sharing_policy": {
            "north": {
                "segment": "north",
                "name": "北段",
                "mode": "partition_only",
                "rule": "位置记录北段只可按分区分享； exact 逐点坐标仅在持有已签收的细范围文件时可核对",
            },
            "south": {
                "segment": "south",
                "name": "南段",
                "mode": "original_permission",
                "rule": "南段照常按各协作组原有许可提供，不受本轮细范围名额冲突影响",
            },
        },
        "segments": [
            {
                "segment": "north",
                "name": "北段",
                "sharing_policy": "partition_only",
                "partition_items": [
                    {
                        "code": "N-P1",
                        "name": "可可西里—卓乃湖北段分区",
                        "bbox": "34.40°N-34.70°N, 92.30°E-92.60°E",
                        "precision": PARTITION,
                        "summary": "卓乃湖产仔地周边北段活动分区，含 GPS-CLA-001 三条位置的分区聚合",
                    },
                    {
                        "code": "N-P2",
                        "name": "唐古拉山北麓北段分区",
                        "bbox": "33.80°N-34.40°N, 91.80°E-92.40°E",
                        "precision": PARTITION,
                        "summary": "唐古拉山北麓迁徙通道分区，本轮暂无逐点位置回传",
                    },
                ],
                "fine_points": [
                    {
                        "code": "FP-N-01",
                        "name": "北段逐点 FP-N-01",
                        "precision": FINE,
                        "partition_code": "N-P1",
                        "location_record_id": 1,
                        "device_code": "GPS-CLA-001",
                        "coord": "34.52°N,92.38°E",
                        "record_time": "2026-04-01 08:30:00",
                        "detail": "藏羚羊个体A034位置，位于卓乃湖东南5km",
                    },
                    {
                        "code": "FP-N-02",
                        "name": "北段逐点 FP-N-02",
                        "precision": FINE,
                        "partition_code": "N-P1",
                        "location_record_id": 2,
                        "device_code": "GPS-CLA-001",
                        "coord": "34.58°N,92.45°E",
                        "record_time": "2026-04-01 12:15:00",
                        "detail": "继续向卓乃湖方向移动，距产仔地约12km",
                    },
                    {
                        "code": "FP-N-03",
                        "name": "北段逐点 FP-N-03",
                        "precision": FINE,
                        "partition_code": "N-P1",
                        "location_record_id": 3,
                        "device_code": "GPS-CLA-001",
                        "coord": "34.61°N,92.52°E",
                        "record_time": "2026-04-01 18:00:00",
                        "detail": "到达卓乃湖产仔地，停止移动，开始产仔行为",
                    },
                ],
            },
            {
                "segment": "south",
                "name": "南段",
                "sharing_policy": "original_permission",
                "partition_items": [
                    {
                        "code": "S-P1",
                        "name": "卓乃湖产仔地南段分区",
                        "bbox": "34.90°N-35.20°N, 91.80°E-92.20°E",
                        "precision": PARTITION,
                        "summary": "产仔后南返活动分区，按各组原许可开放",
                    },
                    {
                        "code": "S-P2",
                        "name": "羌塘草原南缘分区",
                        "bbox": "33.20°N-33.80°N, 90.50°E-91.50°E",
                        "precision": PARTITION,
                        "summary": "羌塘草原至冬季牧场南段通道分区",
                    },
                ],
                "fine_points": [],
            },
        ],
    }


def _scope_snapshot(precision: str, catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    """按精度裁剪范围内容：fine 含北段确切逐点；partition 只含分区项。"""
    catalog = catalog or build_round_catalog()
    segments: list[dict[str, Any]] = []
    for seg in catalog["segments"]:
        item: dict[str, Any] = {
            "segment": seg["segment"],
            "name": seg["name"],
            "sharing_policy": seg["sharing_policy"],
            "partition_items": copy.deepcopy(seg["partition_items"]),
        }
        if precision == FINE:
            item["fine_points"] = copy.deepcopy(seg.get("fine_points", []))
        else:
            item["fine_points"] = []
        segments.append(item)
    return {"precision": precision, "segments": segments}


# ── 规范夹具：甲/乙/丙组、有效凭据、同时申请、早前合法旧细件 ──────────────
def _seed_fixture() -> dict[str, Any]:
    catalog = build_round_catalog()
    groups = [
        {
            "group_code": "GA",
            "group_name": "甲组",
            "aliases": ["甲", "甲协作组"],
            "terminal": "甲终端",
            "status": "active",
            "reservation_no": "RSV-JIA-20261125-01",
            "reserved_at": "2026-11-25T10:00:00+08:00",
            "reservation_note": "甲组已预约本次共同复核的细范围名额",
            "south_permission": "original",
            "south_permission_note": "南段沿用甲组原有数据许可",
            "created_at": "2026-11-20T09:00:00+08:00",
        },
        {
            "group_code": "GB",
            "group_name": "乙组",
            "aliases": ["乙", "乙协作组"],
            "terminal": "乙终端",
            "status": "active",
            "field_verification_no": "FV-YI-20261201-07",
            "field_verified_at": "2026-12-01T17:30:00+08:00",
            "field_verification_note": "乙组刚完成独立现场核验（卓乃湖样线）",
            "south_permission": "original",
            "south_permission_note": "南段沿用乙组原有数据许可",
            "created_at": "2026-11-22T09:00:00+08:00",
        },
        {
            "group_code": "GC",
            "group_name": "丙组",
            "aliases": ["丙", "丙协作组"],
            "terminal": "丙终端",
            "status": "active",
            "south_permission": "original",
            "south_permission_note": "南段沿用丙组原有数据许可",
            "created_at": "2026-11-28T09:00:00+08:00",
        },
    ]

    credentials = [
        {
            "credential_no": "CRED-JIA-FINE-2026",
            "group_code": "GA",
            "round_key": DEFAULT_ROUND_KEY,
            "entitlement": "fine_scope",
            "status": "有效",
            "issued_at": "2026-11-25T10:05:00+08:00",
            "valid_from": "2026-11-25T00:00:00+08:00",
            "valid_until": "2026-12-31T23:59:59+08:00",
            "note": "本次共同复核允许接收完整细范围的有效核对凭据（甲组预约）",
        },
        {
            "credential_no": "CRED-YI-FINE-2026",
            "group_code": "GB",
            "round_key": DEFAULT_ROUND_KEY,
            "entitlement": "fine_scope",
            "status": "有效",
            "issued_at": "2026-12-01T17:35:00+08:00",
            "valid_from": "2026-12-01T00:00:00+08:00",
            "valid_until": "2026-12-31T23:59:59+08:00",
            "note": "乙组独立现场核验通过后取得，允许接收本次细范围",
        },
        {
            "credential_no": "CRED-BING-PART-2026",
            "group_code": "GC",
            "round_key": DEFAULT_ROUND_KEY,
            "entitlement": "partition_only",
            "status": "有效",
            "issued_at": "2026-11-28T10:00:00+08:00",
            "valid_from": "2026-11-28T00:00:00+08:00",
            "valid_until": "2026-12-31T23:59:59+08:00",
            "note": "仅允许北段分区资料，不含细范围（逐点）接收资格",
        },
        {
            "credential_no": "CRED-JIA-FINE-2026Q1",
            "group_code": "GA",
            "round_key": "JR2026-Q1-SPRING",
            "entitlement": "fine_scope",
            "status": "有效(历史轮次)",
            "issued_at": "2026-06-15T09:00:00+08:00",
            "valid_from": "2026-06-01T00:00:00+08:00",
            "valid_until": "2026-06-30T23:59:59+08:00",
            "note": "2026年春季复核轮次凭据，对应早前合法取得的精细旧件",
        },
    ]

    applications = [
        {
            "application_no": "APP-JIA-CO-20261202-01",
            "group_code": "GA",
            "round_key": DEFAULT_ROUND_KEY,
            "credential_no": "CRED-JIA-FINE-2026",
            "requested_precision": FINE,
            "status": "submitted",
            "created_at": "2026-12-02T07:55:00+00:00",
            "reservation_no": "RSV-JIA-20261125-01",
            "note": "甲组凭预约与有效核对凭据申请本次细范围",
            "claim_outcome": None,
        },
        {
            "application_no": "APP-YI-CO-20261202-02",
            "group_code": "GB",
            "round_key": DEFAULT_ROUND_KEY,
            "credential_no": "CRED-YI-FINE-2026",
            "requested_precision": FINE,
            "status": "submitted",
            "created_at": "2026-12-02T07:55:05+00:00",
            "field_verification_no": "FV-YI-20261201-07",
            "note": "乙组完成独立现场核验后，与甲组同时申请细范围",
            "claim_outcome": None,
        },
        {
            "application_no": "APP-BING-CO-20261202-03",
            "group_code": "GC",
            "round_key": DEFAULT_ROUND_KEY,
            "credential_no": "CRED-BING-PART-2026",
            "requested_precision": FINE,
            "status": "submitted",
            "created_at": "2026-12-02T07:56:00+00:00",
            "note": "丙组申请细范围但现用凭据仅含分区资格",
            "claim_outcome": None,
        },
    ]

    # 早前合法取得的精细旧件：真实发放时间 2026-06-18，精度 fine，已签收。
    old_snapshot = _scope_snapshot(FINE)
    old_grant = {
        "grant_no": "SCOPE-FINE-20260618-JIA-01",
        "application_no": "APP-JIA-Q1-20260618-01",
        "group_code": "GA",
        "round_key": "JR2026-Q1-SPRING",
        "credential_no": "CRED-JIA-FINE-2026Q1",
        "precision": FINE,
        "source": "claim",
        "result_code": "fine_allocated",
        "status": "signed",
        "idempotency_key": None,
        "scope_snapshot": old_snapshot,
        "issued_at": "2026-06-18T10:05:00+08:00",
        "generated_at": "2026-06-18T10:05:00+08:00",
        "downloaded_at": "2026-06-18T11:20:00+08:00",
        "download_count": 1,
        "received_at": "2026-06-18T15:42:00+08:00",
        "signed_at": "2026-06-18T15:42:00+08:00",
        "receipt_no": "RCV-20260618-0001",
        "checksum": "",
        "note": "早前合法取得的精细文件，保留真实发放时间与精度；后来生成的文件不得冒充此旧件",
        "seeded": True,
    }
    old_grant["checksum"] = canonical_hash(
        {
            "grant_no": old_grant["grant_no"],
            "application_no": old_grant["application_no"],
            "group_code": old_grant["group_code"],
            "round_key": old_grant["round_key"],
            "precision": FINE,
            "credential_no": old_grant["credential_no"],
            "issued_at": old_grant["issued_at"],
            "scope_snapshot": old_snapshot,
        }
    )

    old_receipt = {
        "receipt_no": "RCV-20260618-0001",
        "grant_no": old_grant["grant_no"],
        "group_code": "GA",
        "application_no": old_grant["application_no"],
        "checksum": old_grant["checksum"],
        "receipt_token": f"RSCP-{old_grant['grant_no']}-{old_grant['checksum'][:16]}",
        "confirmed_by": "甲终端",
        "channel": "terminal",
        "confirmed_at": "2026-06-18T15:42:00+08:00",
        "note": "旧件终端签收核对（历史真实记录）",
    }

    audit = [
        {"ts": "2026-06-18T10:05:00+08:00", "action": "issue_fine", "actor": "路线工作台",
         "detail": {"grant_no": old_grant["grant_no"], "group": "GA", "round": "JR2026-Q1-SPRING"}},
        {"ts": "2026-06-18T15:42:00+08:00", "action": "receipt_confirm", "actor": "甲终端",
         "detail": {"receipt_no": old_receipt["receipt_no"], "grant_no": old_grant["grant_no"]}},
        {"ts": "2026-11-25T10:00:00+08:00", "action": "reservation", "actor": "甲组",
         "detail": {"reservation_no": "RSV-JIA-20261125-01", "round": DEFAULT_ROUND_KEY}},
        {"ts": "2026-12-01T17:30:00+08:00", "action": "field_verification", "actor": "乙组",
         "detail": {"verification_no": "FV-YI-20261201-07"}},
        {"ts": "2026-12-02T07:55:00+00:00", "action": "application_submit", "actor": "甲组",
         "detail": {"application_no": "APP-JIA-CO-20261202-01", "requested": FINE}},
        {"ts": "2026-12-02T07:55:05+00:00", "action": "application_submit", "actor": "乙组",
         "detail": {"application_no": "APP-YI-CO-20261202-02", "requested": FINE}},
        {"ts": "2026-12-02T07:56:00+00:00", "action": "application_submit", "actor": "丙组",
         "detail": {"application_no": "APP-BING-CO-20261202-03", "requested": FINE}},
    ]

    return {
        "catalog": catalog,
        "groups": groups,
        "credentials": credentials,
        "applications": applications,
        "grants": [old_grant],
        "receipts": [old_receipt],
        "checks": [],
        "audit": audit,
    }


class RouteScopeService:
    """路线范围协作：申请、领取冲突仲裁、幂等重试、文件签收、核对提交。"""

    normalize_group = staticmethod(normalize_group)
    normalize_precision = staticmethod(normalize_precision)

    def __init__(self, db_path: str | Path | None = None):
        default_path = Path(os.environ.get("ROUTE_SCOPE_DB", str(store.path.parent / "route_scope.sqlite3")))
        self.db_path = Path(db_path) if db_path else default_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._bootstrap()

    # ── 存储基础设施 ──────────────────────────────────────────────────────
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _bootstrap(self) -> None:
        with self._tx() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rs_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rs_groups (
                    group_code TEXT PRIMARY KEY,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rs_credentials (
                    credential_no TEXT PRIMARY KEY,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rs_applications (
                    application_no TEXT PRIMARY KEY,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rs_grants (
                    grant_no TEXT PRIMARY KEY,
                    application_no TEXT,
                    group_code TEXT NOT NULL,
                    round_key TEXT NOT NULL,
                    precision TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'claim',
                    status TEXT NOT NULL,
                    idempotency_key TEXT,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS ux_rs_fine_slot
                    ON rs_grants(round_key)
                    WHERE precision='fine' AND status IN ('issued','downloaded','received','signed');
                CREATE UNIQUE INDEX IF NOT EXISTS ux_rs_claim_app
                    ON rs_grants(application_no) WHERE source='claim';
                CREATE UNIQUE INDEX IF NOT EXISTS ux_rs_claim_idem
                    ON rs_grants(idempotency_key) WHERE idempotency_key IS NOT NULL;
                CREATE TABLE IF NOT EXISTS rs_receipts (
                    receipt_no TEXT PRIMARY KEY,
                    grant_no TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rs_checks (
                    check_no TEXT PRIMARY KEY,
                    application_no TEXT,
                    grant_no TEXT,
                    group_code TEXT,
                    round_key TEXT,
                    check_type TEXT NOT NULL,
                    precision TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rs_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    action TEXT NOT NULL,
                    actor TEXT,
                    detail TEXT
                );
                """
            )
            flag = conn.execute("SELECT value FROM rs_meta WHERE key='seed_version'").fetchone()
            if flag is None:
                self._seed_conn(conn, _seed_fixture())
                conn.execute(
                    "INSERT INTO rs_meta(key, value) VALUES('seed_version', '1')"
                )

    def _seed_conn(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        for g in fixture["groups"]:
            conn.execute(
                "INSERT INTO rs_groups(group_code, payload) VALUES(?,?)",
                (g["group_code"], json.dumps(g, ensure_ascii=False)),
            )
        for c in fixture["credentials"]:
            conn.execute(
                "INSERT INTO rs_credentials(credential_no, payload) VALUES(?,?)",
                (c["credential_no"], json.dumps(c, ensure_ascii=False)),
            )
        for a in fixture["applications"]:
            conn.execute(
                "INSERT INTO rs_applications(application_no, payload) VALUES(?,?)",
                (a["application_no"], json.dumps(a, ensure_ascii=False)),
            )
        for gr in fixture["grants"]:
            conn.execute(
                "INSERT INTO rs_grants(grant_no, application_no, group_code, round_key, precision, "
                "source, status, idempotency_key, payload, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (gr["grant_no"], gr.get("application_no"), gr["group_code"], gr["round_key"],
                 gr["precision"], gr.get("source", "claim"), gr["status"],
                 gr.get("idempotency_key"), json.dumps(gr, ensure_ascii=False), gr["issued_at"]),
            )
        for r in fixture["receipts"]:
            conn.execute(
                "INSERT INTO rs_receipts(receipt_no, grant_no, payload, created_at) VALUES(?,?,?,?)",
                (r["receipt_no"], r["grant_no"], json.dumps(r, ensure_ascii=False), r["confirmed_at"]),
            )
        for ev in fixture["audit"]:
            conn.execute(
                "INSERT INTO rs_audit(ts, action, actor, detail) VALUES(?,?,?,?)",
                (ev["ts"], ev["action"], ev.get("actor"), json.dumps(ev.get("detail", {}), ensure_ascii=False)),
            )

    # ── 读取辅助 ──────────────────────────────────────────────────────────
    @staticmethod
    def _row_payload(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return json.loads(row["payload"]) if row else None

    def _get_group_conn(self, conn: sqlite3.Connection, code: str) -> dict[str, Any] | None:
        return self._row_payload(
            conn.execute("SELECT payload FROM rs_groups WHERE group_code=?", (code,)).fetchone()
        )

    def _get_cred_conn(self, conn: sqlite3.Connection, no: str) -> dict[str, Any] | None:
        return self._row_payload(
            conn.execute("SELECT payload FROM rs_credentials WHERE credential_no=?", (no,)).fetchone()
        )

    def _get_app_conn(self, conn: sqlite3.Connection, no: str) -> dict[str, Any] | None:
        return self._row_payload(
            conn.execute("SELECT payload FROM rs_applications WHERE application_no=?", (no,)).fetchone()
        )

    def _get_grant_conn(self, conn: sqlite3.Connection, no: str) -> dict[str, Any] | None:
        return self._row_payload(
            conn.execute("SELECT payload FROM rs_grants WHERE grant_no=?", (no,)).fetchone()
        )

    def _audit_conn(self, conn: sqlite3.Connection, action: str, actor: str | None, detail: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO rs_audit(ts, action, actor, detail) VALUES(?,?,?,?)",
            (now_iso(), action, actor, json.dumps(detail, ensure_ascii=False)),
        )

    # ── 对外查询 ──────────────────────────────────────────────────────────
    def catalog(self, round_key: str = DEFAULT_ROUND_KEY) -> dict[str, Any]:
        return build_round_catalog(round_key)

    def policy(self) -> dict[str, Any]:
        catalog = build_round_catalog()
        active_fine = self.active_fine_grant(DEFAULT_ROUND_KEY)
        return {
            "round_key": DEFAULT_ROUND_KEY,
            "location_record": catalog["location_sharing_policy"],
            "fine_slot_limit": catalog["fine_slot_limit"],
            "current_fine_holder": (
                {"grant_no": active_fine["grant_no"], "group_code": active_fine["group_code"],
                 "application_no": active_fine.get("application_no"), "status": active_fine["status"],
                 "issued_at": active_fine["issued_at"]}
                if active_fine else None
            ),
            "rule": "北段位置记录仅可按分区分享；完整细范围每轮仅一份有效发放，"
                    "逐点核对必须凭终端已签收的同申请细件编号；南段按各组原许可。",
        }

    def active_fine_grant(self, round_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload FROM rs_grants WHERE round_key=? AND precision='fine' "
                "AND status IN ('issued','downloaded','received','signed') ORDER BY rowid LIMIT 1",
                (round_key,),
            ).fetchone()
        return self._row_payload(row)

    def list_groups(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT payload FROM rs_groups ORDER BY rowid").fetchall()
        return [json.loads(r["payload"]) for r in rows]

    def list_credentials(self, group_code: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT payload FROM rs_credentials ORDER BY rowid").fetchall()
        creds = [json.loads(r["payload"]) for r in rows]
        if group_code:
            creds = [c for c in creds if c.get("group_code") == group_code]
        return creds

    def list_applications(self, group_code: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT payload FROM rs_applications ORDER BY rowid").fetchall()
        apps = [json.loads(r["payload"]) for r in rows]
        if group_code:
            apps = [a for a in apps if a.get("group_code") == group_code]
        return apps

    def list_grants(self, group_code: str | None = None, round_key: str | None = None,
                    precision: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT payload FROM rs_grants WHERE 1=1"
        args: list[Any] = []
        if group_code:
            sql += " AND group_code=?"
            args.append(group_code)
        if round_key:
            sql += " AND round_key=?"
            args.append(round_key)
        if precision:
            sql += " AND precision=?"
            args.append(normalize_precision(precision))
        sql += " ORDER BY rowid"
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [json.loads(r["payload"]) for r in rows]

    def list_receipts(self, grant_no: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if grant_no:
                rows = conn.execute(
                    "SELECT payload FROM rs_receipts WHERE grant_no=? ORDER BY rowid", (grant_no,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT payload FROM rs_receipts ORDER BY rowid").fetchall()
        return [json.loads(r["payload"]) for r in rows]

    def list_checks(self, group_code: str | None = None, application_no: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT payload FROM rs_checks WHERE 1=1"
        args: list[Any] = []
        if group_code:
            sql += " AND group_code=?"
            args.append(group_code)
        if application_no:
            sql += " AND application_no=?"
            args.append(application_no)
        sql += " ORDER BY rowid"
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [json.loads(r["payload"]) for r in rows]

    def audit_trail(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, action, actor, detail FROM rs_audit ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {"ts": r["ts"], "action": r["action"], "actor": r["actor"],
             "detail": json.loads(r["detail"] or "{}")}
            for r in rows
        ]

    def state(self) -> dict[str, Any]:
        grants = self.list_grants()
        return {
            "ok": True,
            "round": self.catalog(),
            "policy": self.policy(),
            "groups": self.list_groups(),
            "credentials": self.list_credentials(),
            "applications": self.list_applications(),
            "grants": [self.grant_summary(g) for g in grants],
            "receipts": self.list_receipts(),
            "checks": self.list_checks(),
            "audit": list(reversed(self.audit_trail(200))),
            "counts": {
                "groups": len(self.list_groups()),
                "credentials": len(self.list_credentials()),
                "applications": len(self.list_applications()),
                "grants": len(grants),
                "fine_grants": sum(1 for g in grants if g["precision"] == FINE),
                "active_fine_grants": sum(
                    1 for g in grants if g["precision"] == FINE and g["status"] in ACTIVE_GRANT_STATUSES
                ),
                "current_round_active_fine": sum(
                    1 for g in grants
                    if g["precision"] == FINE and g["round_key"] == DEFAULT_ROUND_KEY
                    and g["status"] in ACTIVE_GRANT_STATUSES
                ),
                "current_round_fine_issuances": sum(
                    1 for g in grants
                    if g["precision"] == FINE and g["round_key"] == DEFAULT_ROUND_KEY
                    and g.get("source") == "claim" and g["status"] in ACTIVE_GRANT_STATUSES
                ),
                "valid_fine_issuances": sum(
                    1 for g in grants
                    if g["precision"] == FINE and g["status"] in ACTIVE_GRANT_STATUSES
                ),
                "receipts": len(self.list_receipts()),
                "checks": len(self.list_checks()),
            },
        }

    @staticmethod
    def grant_summary(g: dict[str, Any]) -> dict[str, Any]:
        """列表/状态视图使用的发放摘要（不含完整范围快照）。"""
        return {
            "grant_no": g["grant_no"],
            "file_no": g["grant_no"],
            "application_no": g.get("application_no"),
            "group_code": g["group_code"],
            "round_key": g["round_key"],
            "precision": g["precision"],
            "precision_label": PRECISION_LABEL[g["precision"]],
            "source": g.get("source", "claim"),
            "result_code": g.get("result_code"),
            "status": g["status"],
            "credential_no": g.get("credential_no"),
            "issued_at": g["issued_at"],
            "generated_at": g.get("generated_at", g["issued_at"]),
            "downloaded_at": g.get("downloaded_at"),
            "download_count": g.get("download_count", 0),
            "received_at": g.get("received_at"),
            "signed_at": g.get("signed_at"),
            "receipt_no": g.get("receipt_no"),
            "checksum": g.get("checksum"),
            "note": g.get("note"),
            "seeded": bool(g.get("seeded")),
        }

    # ── 组 / 凭据 / 申请登记 ──────────────────────────────────────────────
    def register_group(self, *, group_code: str | None = None, group_name: str | None = None,
                       aliases: list[str] | None = None, terminal: str | None = None,
                       south_permission: str = "original", **extra: Any) -> dict[str, Any]:
        code = normalize_group(group_code or group_name) or f"G{uuid.uuid4().hex[:6].upper()}"
        with self._tx() as conn:
            existing = self._get_group_conn(conn, code)
            if existing:
                existing.update({k: v for k, v in extra.items() if v is not None})
                if group_name:
                    existing["group_name"] = group_name
                if terminal:
                    existing["terminal"] = terminal
                self._upsert_group_conn(conn, existing)
                self._audit_conn(conn, "group_update", code, {"group_code": code})
                return {"ok": True, "message": f"协作组「{existing.get('group_name', code)}」已更新", "group": existing}
            group = {
                "group_code": code,
                "group_name": group_name or code,
                "aliases": aliases or [x for x in [group_name] if x],
                "terminal": terminal or f"{group_name or code}终端",
                "status": "active",
                "south_permission": south_permission,
                "created_at": now_iso(),
                **{k: v for k, v in extra.items() if v is not None},
            }
            self._upsert_group_conn(conn, group)
            self._audit_conn(conn, "group_register", code, {"group_code": code, "group_name": group["group_name"]})
        return {"ok": True, "message": f"协作组「{group['group_name']}」已登记", "group": group}

    @staticmethod
    def _upsert_group_conn(conn: sqlite3.Connection, group: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO rs_groups(group_code, payload) VALUES(?,?) "
            "ON CONFLICT(group_code) DO UPDATE SET payload=excluded.payload",
            (group["group_code"], json.dumps(group, ensure_ascii=False)),
        )

    def register_credential(self, *, credential_no: str | None = None, group_code: str,
                            round_key: str = DEFAULT_ROUND_KEY, entitlement: str = FINE,
                            status: str = "有效", valid_until: str | None = None,
                            note: str | None = None) -> dict[str, Any]:
        code = normalize_group(group_code)
        if not code:
            raise ScopeRuleError("GROUP_REQUIRED", "登记凭据必须指定协作组（group_code/group）")
        ent = normalize_precision(entitlement, default=FINE)
        if ent == FINE:
            ent_value = "fine_scope"
        else:
            ent_value = "partition_only"
        no = credential_no or f"CRED-{code}-{round_key}-{uuid.uuid4().hex[:6].upper()}"
        cred = {
            "credential_no": no,
            "group_code": code,
            "round_key": round_key,
            "entitlement": ent_value,
            "status": status,
            "issued_at": now_iso(),
            "valid_from": now_iso(),
            "valid_until": valid_until or "2026-12-31T23:59:59+08:00",
            "note": note or ("允许接收本次细范围的有效核对凭据" if ent_value == "fine_scope"
                             else "仅允许北段分区资料的核对凭据"),
        }
        with self._tx() as conn:
            group = self._get_group_conn(conn, code)
            if group is None:
                # 允许随凭据自动建档协作组
                group = {"group_code": code, "group_name": code, "aliases": [], "status": "active",
                         "south_permission": "original", "created_at": now_iso()}
                self._upsert_group_conn(conn, group)
            conn.execute(
                "INSERT INTO rs_credentials(credential_no, payload) VALUES(?,?) "
                "ON CONFLICT(credential_no) DO UPDATE SET payload=excluded.payload",
                (no, json.dumps(cred, ensure_ascii=False)),
            )
            self._audit_conn(conn, "credential_issue", code, {"credential_no": no, "entitlement": ent_value})
        return {"ok": True, "message": f"核对凭据「{no}」已发放给 {code}", "credential": cred}

    def _credential_active(self, cred: dict[str, Any] | None, round_key: str) -> bool:
        if cred is None:
            return False
        if cred.get("round_key") != round_key:
            return False
        if str(cred.get("status", "")).startswith("无效") or cred.get("status") == "已吊销":
            return False
        return True

    def create_application(self, *, application_no: str | None = None, group_code: str,
                           round_key: str = DEFAULT_ROUND_KEY, credential_no: str | None = None,
                           requested_precision: str = FINE,
                           reservation_no: str | None = None,
                           field_verification_no: str | None = None,
                           note: str | None = None,
                           created_at: str | None = None) -> dict[str, Any]:
        code = normalize_group(group_code)
        if not code:
            raise ScopeRuleError("GROUP_REQUIRED", "申请必须指定协作组（group_code/group）")
        precision = normalize_precision(requested_precision)
        no = application_no or f"APP-{code}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"
        with self._tx() as conn:
            group = self._get_group_conn(conn, code)
            if group is None:
                raise ScopeRuleError("GROUP_NOT_FOUND", f"协作组「{group_code}」未登记，请先登记协作组")
            cred = self._get_cred_conn(conn, credential_no) if credential_no else None
            if credential_no and cred is None:
                raise ScopeRuleError("CREDENTIAL_NOT_FOUND", f"核对凭据「{credential_no}」不存在")
            if cred and cred["group_code"] != code:
                raise ScopeRuleError(
                    "CREDENTIAL_GROUP_MISMATCH",
                    f"凭据「{credential_no}」属于 {cred['group_code']}，不能用于 {code} 的申请",
                )
            app = {
                "application_no": no,
                "group_code": code,
                "round_key": round_key,
                "credential_no": credential_no or (self._default_credential_no(conn, code, round_key)),
                "requested_precision": precision,
                "status": "submitted",
                "created_at": created_at or now_iso(),
                "reservation_no": reservation_no or group.get("reservation_no"),
                "field_verification_no": field_verification_no or group.get("field_verification_no"),
                "note": note,
                "claim_outcome": None,
            }
            conn.execute(
                "INSERT INTO rs_applications(application_no, payload) VALUES(?,?) "
                "ON CONFLICT(application_no) DO UPDATE SET payload=excluded.payload",
                (no, json.dumps(app, ensure_ascii=False)),
            )
            self._audit_conn(conn, "application_submit", code,
                             {"application_no": no, "requested": precision})
        return {"ok": True, "message": f"申请「{no}」已登记（{group.get('group_name', code)}）", "application": app}

    def _default_credential_no(self, conn: sqlite3.Connection, group_code: str, round_key: str) -> str | None:
        rows = conn.execute("SELECT payload FROM rs_credentials").fetchall()
        creds = [json.loads(r["payload"]) for r in rows]
        candidates = [
            c for c in creds
            if c.get("group_code") == group_code and c.get("round_key") == round_key
        ]
        candidates.sort(key=lambda c: 0 if c.get("entitlement") == "fine_scope" else 1)
        return candidates[0]["credential_no"] if candidates else None

    def find_or_create_application(self, *, group_code: str, round_key: str = DEFAULT_ROUND_KEY,
                                    credential_no: str | None = None,
                                    requested_precision: str = FINE) -> dict[str, Any]:
        code = normalize_group(group_code)
        existing = [a for a in self.list_applications(code) if a["round_key"] == round_key]
        pending = [a for a in existing if not a.get("claim_outcome")]
        if pending:
            return pending[0]
        if existing:
            return existing[-1]
        return self.create_application(
            group_code=code, round_key=round_key, credential_no=credential_no,
            requested_precision=requested_precision)["application"]

    # ── 领取 / 冲突仲裁 / 幂等重试 ──────────────────────────────────────
    def claim(self, *, application_no: str | None = None, group_code: str | None = None,
              round_key: str = DEFAULT_ROUND_KEY, credential_no: str | None = None,
              requested_precision: str = FINE, idempotency_key: str | None = None,
              is_retry: bool = False) -> dict[str, Any]:
        try:
            if application_no:
                return self._claim_by_application(application_no, idempotency_key, is_retry)
            if not group_code:
                raise ScopeRuleError("APPLICATION_REQUIRED", "领取必须提供 application_no 或 group_code")
            app = self.find_or_create_application(
                group_code=group_code, round_key=round_key,
                credential_no=credential_no, requested_precision=requested_precision)
            return self._claim_by_application(app["application_no"], idempotency_key, is_retry)
        except sqlite3.IntegrityError:
            # 并发同申请/同幂等键竞争：回退到已落库的首笔发放（只生成一份）
            if application_no:
                return self._replay_existing(application_no, idempotency_key, is_retry)
            if group_code:
                code = normalize_group(group_code)
                apps = [a for a in self.list_applications(code) if a["round_key"] == round_key]
                if apps:
                    return self._replay_existing(apps[-1]["application_no"], idempotency_key, is_retry)
            raise

    def _replay_existing(self, application_no: str, idempotency_key: str | None, is_retry: bool) -> dict[str, Any]:
        with self._connect() as conn:
            app = self._get_app_conn(conn, application_no)
            grant = None
            if idempotency_key:
                grant = self._grant_by_idem(conn, idempotency_key)
            if grant is None and app and app.get("claim_outcome"):
                grant = self._get_grant_conn(conn, app["claim_outcome"]["grant_no"])
            if grant is None:
                row = conn.execute(
                    "SELECT payload FROM rs_grants WHERE application_no=? AND source='claim' ORDER BY rowid LIMIT 1",
                    (application_no,)).fetchone()
                grant = self._row_payload(row)
        if grant is None:
            raise ScopeRuleError("CLAIM_RACE_RETRY", "领取并发冲突且未找到已落库发放，请重试")
        return self._outcome(grant, app, replayed=True, code=grant.get("result_code"), is_retry=is_retry)

    def _grant_by_idem(self, conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT payload FROM rs_grants WHERE idempotency_key=?", (key,)).fetchone()
        return self._row_payload(row)

    def retry_application(self, application_no: str, idempotency_key: str | None = None) -> dict[str, Any]:
        return self.claim(application_no=application_no, idempotency_key=idempotency_key, is_retry=True)

    def _claim_by_application(self, application_no: str, idempotency_key: str | None,
                              is_retry: bool) -> dict[str, Any]:
        with self._tx() as conn:
            app = self._get_app_conn(conn, application_no)
            if app is None:
                raise ScopeRuleError("APPLICATION_NOT_FOUND", f"申请「{application_no}」不存在，请先回看/登记协作申请")

            # 1) 幂等键重放（首笔响应丢失后用同一键重试）
            if idempotency_key:
                idem_grant = self._grant_by_idem(conn, idempotency_key)
                if idem_grant is not None:
                    return self._outcome(idem_grant, app, replayed=True, code="idempotent_replay",
                                         is_retry=is_retry)

            # 2) 同一申请已有领取结果：重试只返回原发放，绝不新增
            prior = app.get("claim_outcome")
            if prior and prior.get("grant_no"):
                old = self._get_grant_conn(conn, prior["grant_no"])
                if old is not None:
                    return self._outcome(old, app, replayed=True, code=old.get("result_code", "application_replay"),
                                         is_retry=is_retry)

            round_key = app["round_key"]
            cred = self._get_cred_conn(conn, app["credential_no"]) if app.get("credential_no") else None
            if app.get("credential_no") and cred is None:
                raise ScopeRuleError("CREDENTIAL_NOT_FOUND", f"申请凭据「{app['credential_no']}」不存在")

            # 3) 本轮唯一细范围名额是否已被另一份有效发放占用
            holder_row = conn.execute(
                "SELECT payload FROM rs_grants WHERE round_key=? AND precision='fine' "
                "AND status IN ('issued','downloaded','received','signed') ORDER BY rowid LIMIT 1",
                (round_key,),
            ).fetchone()
            holder = self._row_payload(holder_row)

            requested = normalize_precision(app.get("requested_precision"), default=FINE)
            fine_allowed = bool(cred and cred.get("entitlement") == "fine_scope"
                               and self._credential_active(cred, round_key))

            if requested == FINE and fine_allowed and holder is None:
                precision = FINE
                code = "fine_allocated"
                message = (f"领取成功：本轮完整细范围已发放给 {app['group_code']} 的申请 "
                           f"{application_no}；文件含北段确切逐点，凭文件签收后可提交逐点核对。")
            elif requested == FINE and not fine_allowed:
                precision = PARTITION
                code = "partition_entitlement"
                message = ("该申请所持核对凭据不含本次细范围接收资格，只能领取北段分区资料；"
                           "南段按各组原有许可照常提供。")
            else:
                precision = PARTITION
                code = "partition_conflict"
                holder_name = self._group_name(holder["group_code"]) if holder else "另一协作组"
                holder_no = holder["grant_no"] if holder else "—"
                message = (f"领取冲突：本轮完整细范围只交付一组，有效细范围发放已归属 "
                           f"{holder_name}（{holder['group_code']}，文件 {holder_no}）；"
                           f"申请 {application_no} 的重试不再生成细件，仅交付北段分区资料，"
                           f"可办理分区核对；南段按原许可。")

            grant = self._build_grant(
                conn, app=app, precision=precision, source="claim", result_code=code,
                idempotency_key=idempotency_key,
                note=message if code != "fine_allocated" else None,
            )
            app["status"] = "claimed"
            app["claim_outcome"] = {
                "grant_no": grant["grant_no"],
                "precision": precision,
                "result": code,
                "at": now_iso(),
                "idempotency_key": idempotency_key,
                "retry": is_retry,
            }
            self._upsert_app_conn(conn, app)
            self._audit_conn(
                conn, "retry_claim" if is_retry else "claim", app["group_code"],
                {"application_no": application_no, "grant_no": grant["grant_no"],
                 "precision": precision, "code": code,
                 "idempotency_key": idempotency_key, "replayed": False},
            )
            return self._outcome(grant, app, replayed=False, code=code, is_retry=is_retry, message=message)

    def _upsert_app_conn(self, conn: sqlite3.Connection, app: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO rs_applications(application_no, payload) VALUES(?,?) "
            "ON CONFLICT(application_no) DO UPDATE SET payload=excluded.payload",
            (app["application_no"], json.dumps(app, ensure_ascii=False)),
        )

    def _build_grant(self, conn: sqlite3.Connection, *, app: dict[str, Any], precision: str,
                     source: str, result_code: str, idempotency_key: str | None,
                     note: str | None = None, round_key: str | None = None,
                     group_code: str | None = None, credential_no: str | None = None) -> dict[str, Any]:
        rkey = round_key or app["round_key"]
        gcode = group_code or app["group_code"]
        cno = credential_no or app.get("credential_no")
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        suffix = uuid.uuid4().hex[:6].upper()
        prefix = "FINE" if precision == FINE else "PART"
        grant_no = f"SCOPE-{prefix}-{stamp}-{suffix}"
        issued = now_iso()
        catalog = build_round_catalog(rkey) if rkey == DEFAULT_ROUND_KEY else build_round_catalog(DEFAULT_ROUND_KEY)
        snapshot = _scope_snapshot(precision, catalog)
        grant = {
            "grant_no": grant_no,
            "application_no": app.get("application_no"),
            "group_code": gcode,
            "round_key": rkey,
            "credential_no": cno,
            "precision": precision,
            "source": source,
            "result_code": result_code,
            "status": "issued",
            "idempotency_key": idempotency_key,
            "scope_snapshot": snapshot,
            "issued_at": issued,
            "generated_at": issued,
            "downloaded_at": None,
            "download_count": 0,
            "received_at": None,
            "signed_at": None,
            "receipt_no": None,
            "checksum": "",
            "note": note,
            "seeded": False,
        }
        grant["checksum"] = canonical_hash({
            "grant_no": grant_no,
            "application_no": grant["application_no"],
            "group_code": gcode,
            "round_key": rkey,
            "precision": precision,
            "credential_no": cno,
            "issued_at": issued,
            "scope_snapshot": snapshot,
        })
        conn.execute(
            "INSERT INTO rs_grants(grant_no, application_no, group_code, round_key, precision, "
            "source, status, idempotency_key, payload, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (grant_no, grant["application_no"], gcode, rkey, precision, source, grant["status"],
             idempotency_key, json.dumps(grant, ensure_ascii=False), issued),
        )
        return grant

    def _outcome(self, grant: dict[str, Any], app: dict[str, Any] | None, *, replayed: bool,
                 code: str | None = None, is_retry: bool = False,
                 message: str | None = None) -> dict[str, Any]:
        doc = self.build_file_document(grant)
        if message is None:
            message = self._default_outcome_message(grant, code or grant.get("result_code"), replayed, is_retry)
        return {
            "ok": True,
            "message": message,
            "code": code or grant.get("result_code") or "ok",
            "replayed": replayed,
            "retry": is_retry,
            "outcome": grant["precision"],
            "application": app,
            "grant": self.grant_summary(grant),
            "file": doc,
            "download_url": f"/api/route-scope/files/{grant['grant_no']}/download",
        }

    @staticmethod
    def _default_outcome_message(grant: dict[str, Any], code: str | None, replayed: bool, is_retry: bool) -> str:
        verb = "重试" if is_retry else "领取"
        replay = "（幂等重放，返回原发放）" if replayed else ""
        if code == "fine_allocated":
            return f"{verb}成功：已发放唯一完整细范围 {grant['grant_no']}{replay}"
        if code == "partition_conflict":
            return f"{verb}完成：细范围名额冲突，本组取得北段分区资料 {grant['grant_no']}{replay}"
        if code == "partition_entitlement":
            return f"{verb}完成：凭据资格不足，仅交付北段分区资料 {grant['grant_no']}{replay}"
        if code == "idempotent_replay":
            return f"幂等重试命中首笔领取，仅返回同一份发放 {grant['grant_no']}"
        return f"范围发放已就绪：{grant['grant_no']}（{PRECISION_LABEL[grant['precision']]}）{replay}"

    # ── 分区导出/交付（“新增导出受限路线分区”） ────────────────────────────
    def deliver_partition(self, *, group_code: str, round_key: str = DEFAULT_ROUND_KEY,
                          credential_no: str | None = None,
                          application_no: str | None = None) -> dict[str, Any]:
        code = normalize_group(group_code)
        if not code:
            raise ScopeRuleError("GROUP_REQUIRED", "导出受限路线分区必须指定协作组")
        with self._tx() as conn:
            group = self._get_group_conn(conn, code)
            if group is None:
                raise ScopeRuleError("GROUP_NOT_FOUND", f"协作组「{group_code}」未登记")
            cred = None
            if credential_no:
                cred = self._get_cred_conn(conn, credential_no)
                if cred is None:
                    raise ScopeRuleError("CREDENTIAL_NOT_FOUND", f"核对凭据「{credential_no}」不存在")
                if cred["group_code"] != code:
                    raise ScopeRuleError("CREDENTIAL_GROUP_MISMATCH", "凭据与协作组不匹配")
            else:
                cno = self._default_credential_no(conn, code, round_key)
                cred = self._get_cred_conn(conn, cno) if cno else None
            if cred is not None and not self._credential_active(cred, round_key):
                raise ScopeRuleError("CREDENTIAL_INVALID", f"凭据「{cred['credential_no']}」当前不可用")

            app = self._get_app_conn(conn, application_no) if application_no else None
            if application_no and app is None:
                raise ScopeRuleError("APPLICATION_NOT_FOUND", f"申请「{application_no}」不存在")
            if app and app["group_code"] != code:
                raise ScopeRuleError("APPLICATION_GROUP_MISMATCH", "申请与协作组不匹配")
            # 未显式指定申请时，分区交付绑定该组本轮的协作申请，
            # 使终端可用“同一个申请”上的文件编号办理对应核对。
            if app is None:
                app_rows = conn.execute("SELECT payload FROM rs_applications ORDER BY rowid").fetchall()
                apps = [
                    json.loads(r["payload"]) for r in app_rows
                    if json.loads(r["payload"]).get("group_code") == code
                    and json.loads(r["payload"]).get("round_key") == round_key
                ]
                if apps:
                    app = apps[-1]

            # 该组本轮已有的分区发放（领取冲突结果或既有分区导出）直接复用
            existing = conn.execute(
                "SELECT payload FROM rs_grants WHERE group_code=? AND round_key=? AND precision='partition' "
                "ORDER BY rowid", (code, round_key),
            ).fetchall()
            claim_part = None
            export_part = None
            for row in existing:
                g = json.loads(row["payload"])
                if g.get("source") == "claim" and claim_part is None:
                    claim_part = g
                if g.get("source") == "partition_export" and export_part is None:
                    export_part = g
            grant = claim_part or export_part
            if grant is None:
                pseudo_app = app or {"application_no": application_no or f"PART-EXPORT-{code}",
                                     "group_code": code, "round_key": round_key,
                                     "credential_no": cred["credential_no"] if cred else None}
                grant = self._build_grant(
                    conn, app=pseudo_app, precision=PARTITION, source="partition_export",
                    result_code="partition_export", idempotency_key=None,
                    note="导出受限路线分区：北段仅分区资料，南段按各组原许可",
                    round_key=round_key, group_code=code,
                    credential_no=cred["credential_no"] if cred else None,
                )
                self._audit_conn(conn, "partition_export", code,
                                 {"grant_no": grant["grant_no"], "round": round_key})
            return self._outcome(
                grant, app, replayed=bool(claim_part or export_part),
                code="partition_export",
                message=f"已导出受限路线分区文件 {grant['grant_no']}：北段为分区精度，"
                        f"南段按 {code} 原许可包含；凭文件签收后可办理分区核对。",
            )

    def record_download(self, grant_no: str) -> None:
        with self._tx() as conn:
            grant = self._get_grant_conn(conn, grant_no)
            if grant is None:
                return
            grant["download_count"] = int(grant.get("download_count", 0)) + 1
            grant["downloaded_at"] = now_iso()
            if grant["status"] == "issued":
                grant["status"] = "downloaded"
            conn.execute(
                "UPDATE rs_grants SET payload=?, status=? WHERE grant_no=?",
                (json.dumps(grant, ensure_ascii=False), grant["status"], grant_no),
            )
            self._audit_conn(conn, "file_download", grant["group_code"],
                             {"grant_no": grant_no, "download_count": grant["download_count"]})

    # ── 范围文件内容（不可变凭据） ───────────────────────────────────────
    def build_file_document(self, grant: dict[str, Any]) -> dict[str, Any]:
        checksum = grant.get("checksum") or canonical_hash({
            "grant_no": grant["grant_no"],
            "application_no": grant.get("application_no"),
            "group_code": grant["group_code"],
            "round_key": grant["round_key"],
            "precision": grant["precision"],
            "credential_no": grant.get("credential_no"),
            "issued_at": grant["issued_at"],
            "scope_snapshot": grant["scope_snapshot"],
        })
        return {
            "文件编号": grant["grant_no"],
            "file_no": grant["grant_no"],
            "凭据编号": grant.get("credential_no"),
            "credential_no": grant.get("credential_no"),
            "申请编号": grant.get("application_no"),
            "application_no": grant.get("application_no"),
            "协作组": self._group_name(grant["group_code"]),
            "group_code": grant["group_code"],
            "复核轮次": grant["round_key"],
            "round_key": grant["round_key"],
            "范围精度": PRECISION_LABEL[grant["precision"]],
            "precision": grant["precision"],
            "精度级别": "point" if grant["precision"] == FINE else "partition",
            "发放时间": grant["issued_at"],
            "issued_at": grant["issued_at"],
            "不可变": True,
            "范围内容": grant["scope_snapshot"],
            "scope": grant["scope_snapshot"],
            "北段分享策略": "partition_only",
            "南段许可": "original_permission",
            "校验和算法": "sha256",
            "checksum": checksum,
            "receipt_token": f"RSCP-{grant['grant_no']}-{checksum[:16]}",
            "签收令牌": f"RSCP-{grant['grant_no']}-{checksum[:16]}",
        }

    def _group_name(self, code: str) -> str:
        for g in self.list_groups():
            if g["group_code"] == code:
                return g.get("group_name", code)
        return code

    def get_grant(self, grant_no: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return self._get_grant_conn(conn, grant_no)

    def get_file_document(self, file_no: str) -> dict[str, Any]:
        with self._connect() as conn:
            grant = self._get_grant_conn(conn, file_no)
        if grant is None:
            raise ScopeRuleError("FILE_NOT_FOUND", f"范围文件「{file_no}」不存在")
        return self.build_file_document(grant)

    def render_csv(self, doc: dict[str, Any]) -> str:
        import csv
        import io

        output = io.StringIO()
        output.write("﻿")
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow([
            "文件编号", "凭据编号", "申请编号", "协作组", "复核轮次", "范围精度", "发放时间",
            "段", "项类型", "项编号", "名称", "关联位置记录", "设备编号", "坐标/范围", "时间/说明",
            "checksum",
        ])

        def safe(value: Any) -> Any:
            text = "" if value is None else str(value)
            return ("'" + text) if text.startswith(("=", "+", "-", "@")) else text

        checksum = doc.get("checksum", "")
        for seg in doc.get("范围内容", {}).get("segments", []):
            seg_name = seg.get("name", seg.get("segment", ""))
            for zone in seg.get("partition_items", []):
                writer.writerow([
                    safe(doc["文件编号"]), safe(doc.get("凭据编号", "")), safe(doc.get("申请编号", "")),
                    safe(doc.get("协作组", "")), safe(doc.get("复核轮次", "")), safe(doc.get("范围精度", "")),
                    safe(doc.get("发放时间", "")), safe(seg_name), "分区", safe(zone.get("code", "")),
                    safe(zone.get("name", "")), "", "", safe(zone.get("bbox", "")),
                    safe(zone.get("summary", "")), safe(checksum),
                ])
            for point in seg.get("fine_points", []):
                writer.writerow([
                    safe(doc["文件编号"]), safe(doc.get("凭据编号", "")), safe(doc.get("申请编号", "")),
                    safe(doc.get("协作组", "")), safe(doc.get("复核轮次", "")), safe(doc.get("范围精度", "")),
                    safe(doc.get("发放时间", "")), safe(seg_name), "逐点", safe(point.get("code", "")),
                    safe(point.get("name", "")), safe(point.get("location_record_id", "")),
                    safe(point.get("device_code", "")), safe(point.get("coord", "")),
                    safe(f"{point.get('record_time', '')} {point.get('detail', '')}"), safe(checksum),
                ])
        return output.getvalue()

    # ── 终端文件核对与签收 ───────────────────────────────────────────────
    def confirm_receipt(self, *, file_no: str, checksum: str | None = None,
                        receipt_token: str | None = None, file_content: str | dict | None = None,
                        group_code: str | None = None, application_no: str | None = None,
                        confirmed_by: str | None = None, channel: str = "terminal") -> dict[str, Any]:
        # 允许终端直接回传收到的文件内容
        if file_content is not None:
            if isinstance(file_content, str):
                try:
                    parsed = json.loads(file_content)
                except json.JSONDecodeError as exc:
                    raise ScopeRuleError("FILE_CONTENT_INVALID", f"收到的文件不是有效 JSON：{exc}")
            else:
                parsed = file_content
            checksum = checksum or parsed.get("checksum") or parsed.get("校验和")
            receipt_token = receipt_token or parsed.get("receipt_token") or parsed.get("签收令牌")
            file_no = file_no or parsed.get("文件编号") or parsed.get("file_no")
        if not file_no:
            raise ScopeRuleError("FILE_REQUIRED", "签收核对必须指定范围文件编号 file_no")

        with self._tx() as conn:
            grant = self._get_grant_conn(conn, file_no)
            if grant is None:
                raise ScopeRuleError("FILE_NOT_FOUND", f"范围文件「{file_no}」不存在，无法核对签收")
            expected_token = f"RSCP-{file_no}-{grant['checksum'][:16]}"
            proof_ok = False
            if checksum and str(checksum).strip() == str(grant["checksum"]).strip():
                proof_ok = True
            if receipt_token and str(receipt_token).strip() == expected_token:
                proof_ok = True
            if not proof_ok:
                raise ScopeRuleError(
                    "RECEIPT_PROOF_MISMATCH",
                    "终端回传的校验和/签收令牌与工作台发放件不一致：收到的文件不是本份范围文件或已被改动，"
                    "不能据此登记签收",
                    expected_checksum=grant["checksum"],
                )
            if group_code and normalize_group(group_code) != grant["group_code"]:
                raise ScopeRuleError("RECEIPT_GROUP_MISMATCH",
                                     f"签收协作组与文件归属 {grant['group_code']} 不一致")
            if application_no and application_no != grant.get("application_no"):
                raise ScopeRuleError("RECEIPT_APPLICATION_MISMATCH",
                                     f"签收申请号与文件绑定申请 {grant.get('application_no')} 不一致")

            existing_receipt = conn.execute(
                "SELECT payload FROM rs_receipts WHERE grant_no=? ORDER BY rowid LIMIT 1", (file_no,)
            ).fetchone()
            if existing_receipt:
                receipt = json.loads(existing_receipt["payload"])
                return {
                    "ok": True,
                    "message": f"文件「{file_no}」已完成签收核对（幂等返回原签收记录 {receipt['receipt_no']}）",
                    "replayed": True,
                    "receipt": receipt,
                    "grant": self.grant_summary(grant),
                    "verified_precision": grant["precision"],
                    "file": self.build_file_document(grant),
                }

            receipt_no = f"RCV-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"
            confirmed_at = now_iso()
            receipt = {
                "receipt_no": receipt_no,
                "grant_no": file_no,
                "group_code": grant["group_code"],
                "application_no": grant.get("application_no"),
                "checksum": grant["checksum"],
                "receipt_token": expected_token,
                "confirmed_by": confirmed_by or f"{grant['group_code']}终端",
                "channel": channel,
                "confirmed_at": confirmed_at,
                "note": "终端使用实际收到的范围文件核对通过后登记签收",
            }
            conn.execute(
                "INSERT INTO rs_receipts(receipt_no, grant_no, payload, created_at) VALUES(?,?,?,?)",
                (receipt_no, file_no, json.dumps(receipt, ensure_ascii=False), confirmed_at),
            )
            grant["status"] = "signed"
            grant["received_at"] = grant.get("received_at") or confirmed_at
            grant["signed_at"] = grant.get("signed_at") or confirmed_at
            grant["receipt_no"] = receipt_no
            conn.execute(
                "UPDATE rs_grants SET payload=?, status=? WHERE grant_no=?",
                (json.dumps(grant, ensure_ascii=False), "signed", file_no),
            )
            self._audit_conn(conn, "receipt_confirm", receipt["confirmed_by"],
                             {"receipt_no": receipt_no, "grant_no": file_no,
                              "precision": grant["precision"], "application_no": grant.get("application_no")})
            return {
                "ok": True,
                "message": f"签收核对通过：终端实际持有的「{file_no}」与发放凭据一致"
                           f"（{PRECISION_LABEL[grant['precision']]}），已登记实际签收。",
                "replayed": False,
                "receipt": receipt,
                "grant": self.grant_summary(grant),
                "verified_precision": grant["precision"],
                "file": self.build_file_document(grant),
            }

    # ── 核对提交：精度/凭据/可提交范围必须相符 ───────────────────────────
    def submit_check(self, *, check_type: str, file_no: str | None = None,
                     application_no: str | None = None, group_code: str | None = None,
                     location_entry_ids: list[int] | None = None,
                     point_codes: list[str] | None = None,
                     remark: str | None = None, actor: str | None = None) -> dict[str, Any]:
        ctype = normalize_check_type(check_type)  #  raises CHECK_TYPE_INVALID
        label = "逐点核对" if ctype == FINE else "分区核对"
        gcode = normalize_group(group_code) if group_code else None

        grant = self._resolve_received_grant(file_no=file_no, application_no=application_no,
                                             group_code=gcode)

        # 凭据当前有效性
        if grant.get("credential_no"):
            with self._connect() as conn:
                cred = self._get_cred_conn(conn, grant["credential_no"])
            if cred is not None and not self._credential_active(cred, grant["round_key"]):
                raise ScopeRuleError("CREDENTIAL_INVALID",
                                     f"发放凭据「{grant['credential_no']}」当前不可用，不能提交{label}")

        snapshot = grant["scope_snapshot"]
        all_points = {p["code"]: p for seg in snapshot["segments"] for p in seg.get("fine_points", [])}
        all_zones = {z["code"]: z for seg in snapshot["segments"] for z in seg.get("partition_items", [])}

        # 解析本次核对覆盖的范围项
        requested_point_codes: list[str] = []
        requested_zone_codes: list[str] = []
        if point_codes:
            for code in point_codes:
                if code in all_points:
                    requested_point_codes.append(code)
                elif code in all_zones:
                    requested_zone_codes.append(code)
                else:
                    raise ScopeRuleError(
                        "SCOPE_OUT_OF_RANGE",
                        f"核对项「{code}」不在文件 {grant['grant_no']} 的范围内；"
                        "文件精度、发放凭据与可提交核对范围必须相符",
                    )
        if location_entry_ids:
            id_set = {int(i) for i in location_entry_ids}
            for pcode, point in all_points.items():
                if point.get("location_record_id") in id_set:
                    requested_point_codes.append(pcode)
            missing = id_set - {int(p.get("location_record_id")) for p in all_points.values()
                                if p.get("location_record_id") is not None}
            if missing and ctype == FINE:
                raise ScopeRuleError(
                    "SCOPE_OUT_OF_RANGE",
                    f"位置记录 {sorted(missing)} 不在细范围文件 {grant['grant_no']} 的逐点清单内",
                )

        if ctype == FINE:
            if grant["precision"] != FINE:
                raise ScopeRuleError(
                    "PRECISION_MISMATCH",
                    f"文件「{grant['grant_no']}」的实际精度是「{PRECISION_LABEL[grant['precision']]}」，"
                    f"不是细范围；不能用该文件编号办理逐点核对（只能办理分区核对）。"
                    f"若同一申请另有已签收细件，请使用细件编号。",
                )
            if grant["status"] != "signed":
                raise ScopeRuleError(
                    "FINE_NOT_RECEIVED",
                    f"细件「{grant['grant_no']}」虽已生成，但工作台没有与之绑定的终端签收核对记录，"
                    "不能仅凭文件已生成认定甲组实际收到细件；请先用终端收到的细件完成签收核对，"
                    "再提交逐点复核。",
                )
            if not requested_point_codes and not location_entry_ids:
                requested_point_codes = list(all_points.keys())
            if not requested_point_codes:
                raise ScopeRuleError("SCOPE_EMPTY", "细范围文件中没有可逐点核对的位置点")
            scope_refs = [{"kind": "point", "code": c, **all_points[c]} for c in dict.fromkeys(requested_point_codes)]
        else:
            if grant["precision"] not in (PARTITION, FINE):
                raise ScopeRuleError("PRECISION_MISMATCH", "文件精度无法支持分区核对")
            if grant["status"] != "signed":
                raise ScopeRuleError(
                    "RECEIPT_REQUIRED",
                    f"分区文件「{grant['grant_no']}」尚未完成终端签收核对，不能登记分区核对",
                )
            if not requested_zone_codes and not requested_point_codes:
                requested_zone_codes = list(all_zones.keys())
            scope_refs = [{"kind": "zone", "code": c, **all_zones[c]} for c in dict.fromkeys(requested_zone_codes)]
            scope_refs += [{"kind": "point", "code": c, **all_points[c]}
                           for c in dict.fromkeys(requested_point_codes)]

        check_no = f"CHK-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        created_at = now_iso()
        check = {
            "check_no": check_no,
            "check_type": label,
            "check_type_code": ctype,
            "precision": grant["precision"],
            "application_no": grant.get("application_no"),
            "group_code": grant["group_code"],
            "round_key": grant["round_key"],
            "grant_no": grant["grant_no"],
            "file_no": grant["grant_no"],
            "receipt_no": grant.get("receipt_no"),
            "scope_refs": scope_refs,
            "location_entry_ids": [int(i) for i in (location_entry_ids or [])],
            "remark": remark,
            "actor": actor or grant["group_code"],
            "status": "submitted",
            "created_at": created_at,
        }
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO rs_checks(check_no, application_no, grant_no, group_code, round_key, "
                "check_type, precision, status, payload, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (check_no, check["application_no"], check["grant_no"], check["group_code"],
                 check["round_key"], label, grant["precision"], "submitted",
                 json.dumps(check, ensure_ascii=False), created_at),
            )
            self._audit_conn(conn, f"submit_{ctype}_check", check["group_code"],
                             {"check_no": check_no, "grant_no": grant["grant_no"],
                              "application_no": check["application_no"],
                              "scope_codes": [r["code"] for r in scope_refs]})

        # 进入位置记录：把本次逐点/分区复核回写到对应位置数据行
        annotated = self._annotate_location_rows(check)
        check["annotated_location_ids"] = annotated
        return {
            "ok": True,
            "message": (f"{label}已登记（{check_no}）：依据实际签收的{PRECISION_LABEL[grant['precision']]}文件 "
                        f"{grant['grant_no']}，核对范围 {len(scope_refs)} 项，已同步位置记录 {annotated}"),
            "check": check,
            "grant_no": grant["grant_no"],
            "verified_precision": grant["precision"],
            "annotated_location_ids": annotated,
        }

    def _resolve_received_grant(self, *, file_no: str | None, application_no: str | None,
                                group_code: str | None) -> dict[str, Any]:
        with self._connect() as conn:
            if file_no:
                grant = self._get_grant_conn(conn, file_no)
                if grant is None:
                    raise ScopeRuleError("FILE_NOT_FOUND", f"范围文件「{file_no}」不存在")
                if group_code and grant["group_code"] != group_code:
                    raise ScopeRuleError(
                        "GROUP_SCOPE_MISMATCH",
                        f"文件 {file_no} 属于 {grant['group_code']}，与申请协作组 {group_code} 不符",
                    )
                if application_no and grant.get("application_no") != application_no:
                    raise ScopeRuleError(
                        "APPLICATION_SCOPE_MISMATCH",
                        f"文件 {file_no} 绑定申请 {grant.get('application_no')}，"
                        f"不能用申请 {application_no} 上的文件编号办理核对",
                    )
                return grant

            # 未显式给文件：从该申请/组实际已签收的文件中取最近一份
            sql = ("SELECT payload FROM rs_grants WHERE status='signed'")
            args: list[Any] = []
            if application_no:
                sql += " AND application_no=?"
                args.append(application_no)
            elif group_code:
                sql += " AND group_code=?"
                args.append(group_code)
            else:
                raise ScopeRuleError("SCOPE_REF_REQUIRED", "登记核对必须提供 file_no 或 application_no/group_code")
            sql += " ORDER BY signed_at DESC, rowid DESC LIMIT 1"
            row = conn.execute(sql, args).fetchone()
        if row is None:
            raise ScopeRuleError(
                "NO_RECEIVED_FILE",
                "尚未找到该申请/协作组终端已签收核对的范围文件；协作员只能从实际发到手的范围文件登记下一次核对",
            )
        return json.loads(row["payload"])

    @staticmethod
    def _annotate_location_rows(check: dict[str, Any]) -> list[int]:
        ids = [int(i) for i in check.get("location_entry_ids", [])]
        if not ids:
            # 逐点核对按范围项自动关联位置记录
            ids = [int(r["location_record_id"]) for r in check.get("scope_refs", [])
                   if r.get("kind") == "point" and r.get("location_record_id") is not None]
        if not ids:
            return []
        annotated: list[int] = []
        with store.edit("location_record"):
            rows = store.rows("location_record")
            id_set = set(ids)
            for row in rows:
                if int(row.get("id", -1)) in id_set:
                    refs = row.setdefault("scope_checks", [])
                    refs.append({
                        "check_no": check["check_no"],
                        "check_type": check["check_type"],
                        "file_no": check["grant_no"],
                        "application_no": check.get("application_no"),
                        "at": check["created_at"],
                    })
                    if check["check_type_code"] == FINE:
                        row["scope_point_verified"] = True
                        row["scope_point_check_no"] = check["check_no"]
                    else:
                        row["scope_partition_check_no"] = check["check_no"]
                    annotated.append(int(row["id"]))
        return annotated

    # ── 位置记录的分区分享视图 ───────────────────────────────────────────
    def location_share(self, *, group_code: str, segment: str = "north",
                       file_no: str | None = None) -> dict[str, Any]:
        code = normalize_group(group_code)
        catalog = build_round_catalog()
        seg = next((s for s in catalog["segments"] if s["segment"] == segment), None)
        if seg is None:
            raise ScopeRuleError("SEGMENT_NOT_FOUND", f"路线段「{segment}」不存在（north=北段/south=南段）")

        exact_points: list[dict[str, Any]] | None = None
        verified_grant = None
        if file_no:
            verified_grant = self.get_file_document(file_no)
            if verified_grant.get("precision") != FINE:
                raise ScopeRuleError(
                    "PRECISION_MISMATCH",
                    f"文件 {file_no} 为{verified_grant.get('范围精度')}，不能据此读取北段逐点位置",
                )
            if not self._is_signed(file_no):
                raise ScopeRuleError("FINE_NOT_RECEIVED",
                                     "细范围文件尚未完成终端签收核对，不能读取逐点位置")
            if code and verified_grant.get("group_code") != code:
                raise ScopeRuleError("GROUP_SCOPE_MISMATCH", "文件与协作组不匹配")
            exact_points = [
                {**p, "location_row": self._location_row(p.get("location_record_id"))}
                for p in seg.get("fine_points", [])
            ]

        # 分区聚合（不含精确坐标）
        zone_views = []
        loc_rows = store.rows("location_record")
        for zone in seg.get("partition_items", []):
            related_point_ids = [p.get("location_record_id") for p in seg.get("fine_points", [])
                                 if p.get("partition_code") == zone["code"]]
            related = [r for r in loc_rows if int(r.get("id", 0)) in {int(i) for i in related_point_ids if i}]
            speeds = []
            for r in related:
                try:
                    speeds.append(float(str(r.get("移动速度", "0")).replace("km/h", "").strip()))
                except ValueError:
                    pass
            zone_views.append({
                "code": zone["code"],
                "name": zone["name"],
                "bbox": zone.get("bbox"),
                "precision": PARTITION,
                "sharing": seg["sharing_policy"],
                "location_count": len(related),
                "speed_range_kmh": [min(speeds), max(speeds)] if speeds else None,
                "exact_coordinates": "仅细范围已签收文件可提供" if seg["sharing_policy"] == "partition_only" else "按原许可",
                "summary": zone.get("summary"),
            })
        return {
            "ok": True,
            "group_code": code,
            "segment": segment,
            "segment_name": seg["name"],
            "sharing_policy": seg["sharing_policy"],
            "mode": "point" if exact_points is not None else "partition",
            "verified_file": ({"file_no": file_no, "checksum": verified_grant.get("checksum")}
                              if verified_grant else None),
            "zones": zone_views,
            "exact_points": exact_points,
            "message": ("已按已签收细范围文件提供北段逐点位置" if exact_points is not None
                        else "北段按分区分享：仅提供分区聚合资料，不含逐点精确坐标"),
        }

    def _is_signed(self, file_no: str) -> bool:
        with self._connect() as conn:
            g = self._get_grant_conn(conn, file_no)
        return bool(g and g["status"] == "signed")

    @staticmethod
    def _location_row(entry_id: Any) -> dict[str, Any] | None:
        if entry_id is None:
            return None
        for row in store.rows("location_record"):
            if int(row.get("id", -1)) == int(entry_id):
                return row
        return None

    # ── 场景重置（供分支核对脚本/测试使用） ──────────────────────────────
    def reset_fixture(self) -> dict[str, Any]:
        with self._tx() as conn:
            for table in ("rs_checks", "rs_receipts", "rs_grants", "rs_applications",
                          "rs_credentials", "rs_groups", "rs_audit", "rs_meta"):
                conn.execute(f"DELETE FROM {table}")
            self._seed_conn(conn, _seed_fixture())
            conn.execute("INSERT INTO rs_meta(key, value) VALUES('seed_version', '1')")
        # 清除位置记录上由核对流程回写的临时标记，恢复示例数据
        pristine = copy.deepcopy(SEED_ROWS["location_record"])
        with store.edit("location_record"):
            rows = store.rows("location_record")
            rows[:] = pristine
        return self.state()


route_scope_service = RouteScopeService()
