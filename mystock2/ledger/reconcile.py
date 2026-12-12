"""对账：事件重建的持仓与现金 vs 券商快照（LG-07）。

持仓数量必须逐标的完全一致；现金逐币种差异须在阈值内；待匹配项、不完整 FX 组、碎股一并列出——
**不隐藏未对账项**。差异的「可解释」由人逐项在回执中说明，本模块只负责如实列出。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal

from mystock2.core.config import ConfigError
from mystock2.core.money import dec
from mystock2.ledger.events import open_pending
from mystock2.ledger.projection import incomplete_fx_groups, project

DEFAULT_CASH_TOLERANCE = Decimal("0.01")


def known_cash_diffs_from(raw_cfg: dict | None) -> dict[str, Decimal]:
    """从配置的 reconcile.known_cash_diffs 读出已登记基线（币种 → 账本 − 券商）。CLI 与 Web 共用，保证两处口径一致（审核 R-12）。"""
    known: dict[str, Decimal] = {}
    for k, v in (((raw_cfg or {}).get("reconcile") or {}).get("known_cash_diffs") or {}).items():
        if not isinstance(v, (str, int)) or isinstance(v, bool):           # YAML 不加引号的小数是 float：金额不经 float（审核 P3）
            raise ConfigError(f"reconcile.known_cash_diffs.{k} 必须写成带引号的十进制字符串（如 \"-1.23\"），现为 {v!r}")
        known[str(k).upper()] = dec(v)
    return known


@dataclass
class ReconcileReport:
    snapshot_id: str
    position_diffs: list[dict] = field(default_factory=list)
    cash_diffs: list[dict] = field(default_factory=list)
    baseline_cash_diffs: list[dict] = field(default_factory=list)   # 已登记的既知残差：照列不隐藏，但不算新差异
    open_pending: int = 0
    incomplete_fx_groups: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (self.position_diffs or self.cash_diffs or self.open_pending or self.incomplete_fx_groups)


def reconcile(conn: sqlite3.Connection, account_id: str, snapshot_id: str,
              cash_tolerance: dict[str, Decimal] | Decimal = DEFAULT_CASH_TOLERANCE,
              known_cash_diffs: dict[str, Decimal] | None = None) -> ReconcileReport:
    """known_cash_diffs：币种 → 已登记的既知差额（账本 − 券商）。差额与基线之差在容差内视为「无新差异」，
    仍记入 baseline_cash_diffs；一旦偏离基线（哪怕只多 0.02）就进 cash_diffs 并使 ok=False。"""
    snap = conn.execute("SELECT * FROM account_snapshot WHERE snapshot_id=? AND account_id=?", (snapshot_id, account_id)).fetchone()
    if not snap:
        raise ValueError(f"快照不存在：{snapshot_id}")
    if snap["source"] == "v1-date-only":
        raise ValueError("V1 日快照没有采集时刻（captured_at 只是占位），不能用于对账；请用带真实时刻的快照（collect futu --what snapshot）")
    proj = project(conn, account_id, as_of=snap["captured_at"])
    rep = ReconcileReport(snapshot_id)
    rep.warnings = list(proj.warnings)
    spos = {r["code"]: dec(r["qty"]) for r in conn.execute("SELECT code, qty FROM snapshot_position WHERE snapshot_id=?", (snapshot_id,))}
    scash = {r["currency"]: dec(r["cash"]) for r in conn.execute("SELECT currency, cash FROM snapshot_cash WHERE snapshot_id=?", (snapshot_id,))}
    for code in sorted(set(spos) | set(proj.positions)):
        a, b = proj.positions.get(code, Decimal(0)), spos.get(code, Decimal(0))
        if a != b:
            rep.position_diffs.append({"code": code, "ledger": str(a), "broker": str(b), "diff": str(a - b)})
    for ccy in sorted(set(scash) | set(proj.cash)):
        a, b = proj.cash.get(ccy, Decimal(0)), scash.get(ccy, Decimal(0))
        tol = cash_tolerance.get(ccy, DEFAULT_CASH_TOLERANCE) if isinstance(cash_tolerance, dict) else cash_tolerance
        base = (known_cash_diffs or {}).get(ccy)
        if ccy not in scash:                                  # 券商快照没返回该币种：不能拿基线去抵（未返回≠余额为零，审核 R-12）
            rep.warnings.append(f"券商快照缺 {ccy} 现金，按 0 比较且不套用已登记基线")
            base = None
        if base is not None and abs(a - b) > tol and abs((a - b) - base) <= tol:
            rep.baseline_cash_diffs.append({"currency": ccy, "ledger": str(a), "broker": str(b), "diff": str(a - b), "baseline": str(base), "tolerance": str(tol)})
        elif abs(a - b - (base or Decimal(0))) > tol:
            rep.cash_diffs.append({"currency": ccy, "ledger": str(a), "broker": str(b), "diff": str(a - b), "tolerance": str(tol),
                                   **({"baseline": str(base)} if base is not None else {})})
    rep.open_pending = len(open_pending(conn))
    rep.incomplete_fx_groups = incomplete_fx_groups(conn, account_id)
    return rep
