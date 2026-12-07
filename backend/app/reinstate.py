"""逐站复接回执：黑名单按单位解除后，接收端按站点恢复接单的办理与溯源。

限制按（单位, 站点）登记，解除以「原限制编号」为幂等键签发逐站复接回执。
解除决定送往路由端途中掉线时，恢复连接后重提解除/领取/更正均返回首次
办理的持久结果，不产生重复效果。回执绑定站点，他站不得借用；复接被更正
（如补证归错站点）后，已合法领取的任务保留真实领办事实并交值班席移交，
仅看过候选路由、尚未取得租约的站点不得再领取。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/business", tags=["逐站复接"])

LEASE_SECONDS = 3600  # 与业务工作流一致的60分钟租约
DUTY_DESK = "值班席"


class StationRef(BaseModel):
    unit: str = Field(min_length=1, max_length=100, description="单位名称")
    station: str = Field(min_length=1, max_length=100, description="站点名称")


class RestrictionRequest(BaseModel):
    unit: str = Field(min_length=1, max_length=100, description="单位名称")
    station: str = Field(min_length=1, max_length=100, description="站点名称")
    reason: str = Field(min_length=1, max_length=500, description="限制原因")


class LiftRequest(BaseModel):
    restriction_no: str = Field(min_length=1, description="原限制编号")


class CorrectRequest(BaseModel):
    receipt_no: str = Field(min_length=1, description="复接回执编号")
    reason: str = Field(min_length=1, max_length=500, description="更正原因，如补证归错站点")


class StationDispatchRequest(BaseModel):
    task_type: str = Field(min_length=1, description="任务类型")
    task_ref: str = Field(min_length=1, description="关联任务编号")
    message: str = Field(min_length=1, max_length=2000, description="派发消息内容")
    stations: list[StationRef] = Field(min_length=1, description="候选路由站点")
    priority: int = Field(default=1, ge=1, le=5, description="优先级1-5")


class StationClaimRequest(BaseModel):
    task_id: str = Field(min_length=1, description="任务编号")
    unit: str = Field(min_length=1, max_length=100, description="单位名称")
    station: str = Field(min_length=1, max_length=100, description="站点名称")
    worker: str = Field(default="", max_length=100, description="班组/领取人")
    receipt_no: str = Field(default="", description="复接回执编号（受限解除站点据此出示）")


class TransferRequest(BaseModel):
    to_unit: str = Field(min_length=1, max_length=100, description="接收单位")
    to_station: str = Field(min_length=1, max_length=100, description="接收站点")
    operator: str = Field(min_length=1, max_length=100, description="值班席经办人")


def ensure_schema(conn) -> None:
    """建表并迁移既有 tasks 表（新增站点/资格/移交列）。"""
    conn.execute("""CREATE TABLE IF NOT EXISTS tasks (
        id INTEGER PRIMARY KEY,
        task_id TEXT UNIQUE NOT NULL,
        task_type TEXT NOT NULL,
        task_ref TEXT NOT NULL,
        message TEXT NOT NULL,
        priority INTEGER DEFAULT 1,
        target_endpoint TEXT,
        status TEXT DEFAULT 'pending',
        worker TEXT,
        token TEXT,
        lease_until REAL,
        result TEXT,
        summary TEXT,
        created_at REAL,
        dispatched_at REAL,
        completed_at REAL,
        unit TEXT,
        station TEXT,
        qualification TEXT,
        candidates TEXT,
        transfer_status TEXT,
        transfer_to TEXT,
        transfer_reason TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS station_restrictions (
        restriction_no TEXT PRIMARY KEY,
        unit TEXT NOT NULL,
        station TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT '生效',
        created_at REAL NOT NULL,
        lifted_at REAL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS resumption_receipts (
        receipt_no TEXT PRIMARY KEY,
        restriction_no TEXT UNIQUE NOT NULL,
        unit TEXT NOT NULL,
        station TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT '有效',
        delivery TEXT NOT NULL DEFAULT '待送达',
        issued_at REAL NOT NULL,
        corrected_at REAL,
        correction_reason TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS route_views (
        id INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL,
        unit TEXT NOT NULL,
        station TEXT NOT NULL,
        viewed_at REAL NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS claim_history (
        id INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL,
        unit TEXT,
        station TEXT,
        worker TEXT,
        qualification TEXT,
        token TEXT,
        claimed_at REAL,
        released_at REAL NOT NULL,
        release_reason TEXT
    )""")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
    for column in ("unit", "station", "qualification", "candidates",
                   "transfer_status", "transfer_to", "transfer_reason"):
        if column not in columns:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT")


@contextmanager
def reinstate_db():
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def _latest_restriction(conn, unit: str, station: str):
    return conn.execute(
        "SELECT * FROM station_restrictions WHERE unit=? AND station=? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (unit, station),
    ).fetchone()


def _receipt_for(conn, restriction_no: str):
    return conn.execute(
        "SELECT * FROM resumption_receipts WHERE restriction_no=?",
        (restriction_no,),
    ).fetchone()


def _qualification(conn, unit: str, station: str) -> tuple[bool, str, str]:
    """站点当前接单资格：返回(是否具备, 资格说明, 受限原因)。

    资格说明为「未受限」或复接回执编号，领取时随任务快照保存。
    """
    restriction = _latest_restriction(conn, unit, station)
    if restriction is None:
        return True, "未受限", ""
    if restriction["status"] == "生效":
        return False, "", f"{station}处于限制中（{restriction['restriction_no']}），不得接单"
    receipt = _receipt_for(conn, restriction["restriction_no"])
    if receipt is not None and receipt["status"] == "有效":
        return True, receipt["receipt_no"], ""
    return False, "", f"{station}的复接回执已更正，限制恢复生效"


def _receipt_view(receipt) -> dict:
    return {
        "receipt_no": receipt["receipt_no"],
        "restriction_no": receipt["restriction_no"],
        "unit": receipt["unit"],
        "station": receipt["station"],
        "status": receipt["status"],
        "delivery": receipt["delivery"],
        "issued_at": receipt["issued_at"],
        "corrected_at": receipt["corrected_at"],
        "correction_reason": receipt["correction_reason"],
    }


def _get_task(conn, task_id: str):
    task = conn.execute(
        "SELECT * FROM tasks WHERE task_id=?", (task_id,)
    ).fetchone()
    if task is None:
        raise HTTPException(404, detail=f"任务{task_id}不存在")
    return task


def _get_receipt(conn, receipt_no: str):
    receipt = conn.execute(
        "SELECT * FROM resumption_receipts WHERE receipt_no=?", (receipt_no,)
    ).fetchone()
    if receipt is None:
        raise HTTPException(404, detail=f"复接回执{receipt_no}不存在")
    return receipt


@router.post("/restrictions")
def register_restriction(req: RestrictionRequest):
    """登记站点限制：同一单位各站点分别受限；生效中的限制重复登记返回原编号"""
    with reinstate_db() as conn:
        existing = _latest_restriction(conn, req.unit, req.station)
        if existing is not None and existing["status"] == "生效":
            return {
                "ok": True,
                "restriction_no": existing["restriction_no"],
                "unit": existing["unit"],
                "station": existing["station"],
                "status": existing["status"],
                "message": "该站点限制已生效，返回原限制编号",
            }
        restriction_no = f"REST-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid4().hex[:6]}"
        conn.execute(
            "INSERT INTO station_restrictions"
            "(restriction_no,unit,station,reason,status,created_at) VALUES (?,?,?,?,?,?)",
            (restriction_no, req.unit, req.station, req.reason, "生效", time.time()),
        )
        return {
            "ok": True,
            "restriction_no": restriction_no,
            "unit": req.unit,
            "station": req.station,
            "status": "生效",
            "message": f"{req.unit}{req.station}已限制接单",
        }


@router.get("/restrictions")
def list_restrictions(
    unit: str | None = Query(None),
    station: str | None = Query(None),
    status: str | None = Query(None),
):
    """列出站点限制，可按单位/站点/状态过滤"""
    with reinstate_db() as conn:
        query = "SELECT * FROM station_restrictions WHERE 1=1"
        params: list[str] = []
        if unit:
            query += " AND unit=?"
            params.append(unit)
        if station:
            query += " AND station=?"
            params.append(station)
        if status:
            query += " AND status=?"
            params.append(status)
        rows = conn.execute(query + " ORDER BY created_at DESC", params).fetchall()
        return [dict(row) for row in rows]


@router.post("/reinstate/lift")
def lift_restriction(req: LiftRequest):
    """按原限制编号解除站点限制并签发逐站复接回执。

    解除决定送往路由端途中掉线时，恢复连接后重提本接口，
    返回首次签发的同一张回执（含其后的更正状态），不会重复签发。
    """
    with reinstate_db() as conn:
        restriction = conn.execute(
            "SELECT * FROM station_restrictions WHERE restriction_no=?",
            (req.restriction_no,),
        ).fetchone()
        if restriction is None:
            raise HTTPException(404, detail=f"限制编号{req.restriction_no}不存在")
        receipt = _receipt_for(conn, req.restriction_no)
        if receipt is not None:
            return {
                "ok": True,
                "replayed": True,
                "receipt": _receipt_view(receipt),
                "message": "解除决定已办理过，返回原复接回执",
            }
        if restriction["status"] != "生效":
            raise HTTPException(409, detail="该限制不处于生效状态，无法解除")
        now = time.time()
        conn.execute(
            "UPDATE station_restrictions SET status='已解除', lifted_at=? "
            "WHERE restriction_no=?",
            (now, req.restriction_no),
        )
        receipt_no = f"RCP-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid4().hex[:6]}"
        conn.execute(
            "INSERT INTO resumption_receipts"
            "(receipt_no,restriction_no,unit,station,status,delivery,issued_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (receipt_no, req.restriction_no, restriction["unit"],
             restriction["station"], "有效", "待送达", now),
        )
        receipt = _receipt_for(conn, req.restriction_no)
        return {
            "ok": True,
            "replayed": False,
            "receipt": _receipt_view(receipt),
            "message": f"{restriction['unit']}{restriction['station']}复接回执已签发，送往路由端",
        }


@router.get("/reinstate/receipts")
def list_receipts(
    station: str | None = Query(None),
    status: str | None = Query(None),
):
    """列出逐站复接回执，供值班席核对送达与更正情况"""
    with reinstate_db() as conn:
        query = "SELECT * FROM resumption_receipts WHERE 1=1"
        params: list[str] = []
        if station:
            query += " AND station=?"
            params.append(station)
        if status:
            query += " AND status=?"
            params.append(status)
        rows = conn.execute(query + " ORDER BY issued_at DESC", params).fetchall()
        return [_receipt_view(row) for row in rows]


@router.get("/reinstate/{restriction_no}")
def reinstate_status(restriction_no: str):
    """值班员凭原限制编号确认站点是否已经能实领工单"""
    with reinstate_db() as conn:
        restriction = conn.execute(
            "SELECT * FROM station_restrictions WHERE restriction_no=?",
            (restriction_no,),
        ).fetchone()
        if restriction is None:
            raise HTTPException(404, detail=f"限制编号{restriction_no}不存在")
        receipt = _receipt_for(conn, restriction_no)
        qualified, qualification, reason = _qualification(
            conn, restriction["unit"], restriction["station"])
        return {
            "restriction_no": restriction_no,
            "unit": restriction["unit"],
            "station": restriction["station"],
            "restriction_status": restriction["status"],
            "receipt": _receipt_view(receipt) if receipt is not None else None,
            "can_claim": qualified,
            "qualification": qualification or None,
            "message": "可以实领工单" if qualified else reason or "尚未办理解除",
        }


@router.post("/reinstate/receipts/{receipt_no}/confirm")
def confirm_delivery(receipt_no: str):
    """路由端确认收到解除决定；重复确认返回原状态"""
    with reinstate_db() as conn:
        _get_receipt(conn, receipt_no)
        conn.execute(
            "UPDATE resumption_receipts SET delivery='已送达' WHERE receipt_no=?",
            (receipt_no,),
        )
        return {"ok": True, "receipt_no": receipt_no, "delivery": "已送达"}


@router.post("/reinstate/correct")
def correct_receipt(req: CorrectRequest):
    """更正复接回执：补证归错站点等情形下作废回执、恢复限制。

    已合法领取的任务保留真实领办事实，标记待移交并交值班席办理；
    仅看过候选路由、尚未取得租约的站点自此不得再领取。
    重提更正返回首次办理结果，不重复移交。
    """
    with reinstate_db() as conn:
        receipt = _get_receipt(conn, req.receipt_no)
        if receipt["status"] == "已更正":
            transfers = [
                row["task_id"] for row in conn.execute(
                    "SELECT task_id FROM tasks WHERE qualification=? "
                    "AND transfer_status IS NOT NULL",
                    (req.receipt_no,),
                )
            ]
            return {
                "ok": True,
                "replayed": True,
                "receipt_no": req.receipt_no,
                "status": "已更正",
                "correction_reason": receipt["correction_reason"],
                "transfers": transfers,
                "message": "该回执已更正过，返回首次更正结果",
            }
        now = time.time()
        conn.execute(
            "UPDATE resumption_receipts SET status='已更正', corrected_at=?, "
            "correction_reason=? WHERE receipt_no=?",
            (now, req.reason, req.receipt_no),
        )
        conn.execute(
            "UPDATE station_restrictions SET status='生效', lifted_at=NULL "
            "WHERE restriction_no=?",
            (receipt["restriction_no"],),
        )
        conn.execute(
            "UPDATE tasks SET transfer_status='待移交', transfer_to=?, "
            "transfer_reason=? WHERE status='claimed' AND unit=? AND station=? "
            "AND qualification=?",
            (DUTY_DESK, req.reason, receipt["unit"], receipt["station"],
             req.receipt_no),
        )
        transfers = [
            row["task_id"] for row in conn.execute(
                "SELECT task_id FROM tasks WHERE transfer_status='待移交' "
                "AND qualification=?",
                (req.receipt_no,),
            )
        ]
        return {
            "ok": True,
            "replayed": False,
            "receipt_no": req.receipt_no,
            "status": "已更正",
            "restriction_no": receipt["restriction_no"],
            "restriction_status": "生效",
            "transfers": transfers,
            "message": (
                f"回执已更正（{req.reason}），{receipt['station']}恢复受限；"
                f"{len(transfers)}笔在办任务交{DUTY_DESK}移交"
            ),
        }


@router.post("/station-dispatch")
def station_dispatch(req: StationDispatchRequest):
    """按候选路由派发任务：以派发当时的站点资格计算可接单站点"""
    with reinstate_db() as conn:
        task_id = f"TASK-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid4().hex[:6]}"
        candidates = [{"unit": s.unit, "station": s.station} for s in req.stations]
        conn.execute(
            "INSERT INTO tasks(task_id,task_type,task_ref,message,priority,status,"
            "created_at,candidates) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, req.task_type, req.task_ref, req.message, req.priority,
             "pending", time.time(), json.dumps(candidates, ensure_ascii=False)),
        )
        eligible, ineligible = [], []
        for s in req.stations:
            qualified, qualification, reason = _qualification(conn, s.unit, s.station)
            entry = {"unit": s.unit, "station": s.station}
            if qualified:
                eligible.append(entry | {"qualification": qualification})
            else:
                ineligible.append(entry | {"reason": reason})
        return {
            "ok": True,
            "task_id": task_id,
            "status": "pending",
            "candidates": candidates,
            "eligible_stations": eligible,
            "ineligible_stations": ineligible,
            "message": f"任务{task_id}已按当前资格派发",
        }


@router.get("/tasks/{task_id}/candidates")
def task_candidates(
    task_id: str,
    unit: str | None = Query(None),
    station: str | None = Query(None),
):
    """查看任务候选路由及各站点当前资格；带单位与站点查询时记录一次查看"""
    with reinstate_db() as conn:
        task = _get_task(conn, task_id)
        candidates = json.loads(task["candidates"] or "[]")
        view = []
        for c in candidates:
            qualified, qualification, reason = _qualification(
                conn, c["unit"], c["station"])
            view.append({
                "unit": c["unit"],
                "station": c["station"],
                "qualified": qualified,
                "qualification": qualification or None,
                "reason": reason or None,
            })
        if unit and station:
            conn.execute(
                "INSERT INTO route_views(task_id,unit,station,viewed_at)"
                " VALUES (?,?,?,?)",
                (task_id, unit, station, time.time()),
            )
        return {"task_id": task_id, "status": task["status"], "candidates": view}


@router.post("/station-claim")
def station_claim(req: StationClaimRequest):
    """站点领取任务：校验候选路由与当前资格，记录领取当时所用的资格。

    恢复连接后同一站点重提领取，返回原租约令牌；回执绑定站点，
    他站借用他人回执一律拒绝。
    """
    with reinstate_db() as conn:
        now = time.time()
        task = _get_task(conn, req.task_id)
        candidates = json.loads(task["candidates"] or "[]")
        if not any(c["unit"] == req.unit and c["station"] == req.station
                   for c in candidates):
            raise HTTPException(
                409, detail=f"{req.unit}{req.station}不在该任务的候选路由中")
        if req.receipt_no:
            receipt = _get_receipt(conn, req.receipt_no)
            if receipt["unit"] != req.unit or receipt["station"] != req.station:
                raise HTTPException(
                    409,
                    detail=f"复接回执{req.receipt_no}属于"
                           f"{receipt['unit']}{receipt['station']}，"
                           f"{req.unit}{req.station}不得借用")
            if receipt["status"] != "有效":
                raise HTTPException(409, detail="复接回执已更正，不能作为接单资格")
        qualified, qualification, reason = _qualification(conn, req.unit, req.station)
        if not qualified:
            raise HTTPException(409, detail=reason)
        if task["status"] == "claimed" and (task["lease_until"] or 0) > now:
            if task["unit"] == req.unit and task["station"] == req.station:
                return {
                    "ok": True,
                    "replayed": True,
                    "task_id": req.task_id,
                    "token": task["token"],
                    "lease_until": task["lease_until"],
                    "qualification": task["qualification"],
                    "holder": {"unit": task["unit"], "station": task["station"]},
                    "message": "该站点已持有本任务租约，返回原令牌",
                }
            raise HTTPException(
                409, detail=f"任务已由{task['unit']}{task['station']}领取")
        if task["transfer_status"] == "待移交":
            raise HTTPException(409, detail=f"任务已交{DUTY_DESK}办理移交，暂不可领取")
        if task["status"] not in ("pending", "claimed"):
            raise HTTPException(409, detail="任务当前状态不可领取")
        token = uuid4().hex
        lease_until = now + LEASE_SECONDS
        conn.execute(
            "UPDATE tasks SET status='claimed', unit=?, station=?, worker=?, "
            "token=?, lease_until=?, qualification=?, dispatched_at=? WHERE id=?",
            (req.unit, req.station, req.worker, token, lease_until,
             qualification, now, task["id"]),
        )
        return {
            "ok": True,
            "replayed": False,
            "task_id": req.task_id,
            "token": token,
            "lease_until": lease_until,
            "lease_until_readable": datetime.fromtimestamp(lease_until).isoformat(),
            "qualification": qualification,
            "holder": {"unit": req.unit, "station": req.station},
            "message": f"{req.unit}{req.station}已领取任务{req.task_id}",
        }


@router.get("/transfers")
def list_transfers(status: str | None = Query(None)):
    """值班席移交清单：按移交状态过滤（默认列出待移交）"""
    with reinstate_db() as conn:
        query = "SELECT * FROM tasks WHERE transfer_status IS NOT NULL"
        params: list[str] = []
        if status:
            query += " AND transfer_status=?"
            params.append(status)
        rows = conn.execute(query + " ORDER BY dispatched_at DESC", params).fetchall()
        return [
            {
                "task_id": row["task_id"],
                "task_type": row["task_type"],
                "holder": {"unit": row["unit"], "station": row["station"]},
                "qualification": row["qualification"],
                "transfer_status": row["transfer_status"],
                "transfer_to": row["transfer_to"],
                "transfer_reason": row["transfer_reason"],
            }
            for row in rows
        ]


@router.post("/tasks/{task_id}/transfer")
def transfer_task(task_id: str, req: TransferRequest):
    """值班席办理移交：保留原站点真实领办事实，任务改派给具备资格的站点"""
    with reinstate_db() as conn:
        now = time.time()
        task = _get_task(conn, task_id)
        if task["transfer_status"] != "待移交":
            raise HTTPException(409, detail="任务不在待移交状态")
        candidates = json.loads(task["candidates"] or "[]")
        if not any(c["unit"] == req.to_unit and c["station"] == req.to_station
                   for c in candidates):
            raise HTTPException(
                409, detail=f"{req.to_unit}{req.to_station}不在该任务的候选路由中")
        qualified, qualification, reason = _qualification(
            conn, req.to_unit, req.to_station)
        if not qualified:
            raise HTTPException(409, detail=reason)
        cursor = conn.execute(
            "INSERT INTO claim_history(task_id,unit,station,worker,qualification,"
            "token,claimed_at,released_at,release_reason) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, task["unit"], task["station"], task["worker"],
             task["qualification"], task["token"], task["dispatched_at"], now,
             task["transfer_reason"]),
        )
        token = uuid4().hex
        conn.execute(
            "UPDATE tasks SET unit=?, station=?, worker=NULL, token=?, "
            "lease_until=?, qualification=?, dispatched_at=?, "
            "transfer_status='已移交' WHERE id=?",
            (req.to_unit, req.to_station, token, now + LEASE_SECONDS,
             qualification, now, task["id"]),
        )
        return {
            "ok": True,
            "task_id": task_id,
            "token": token,
            "holder": {"unit": req.to_unit, "station": req.to_station},
            "qualification": qualification,
            "preserved_claim_id": cursor.lastrowid,
            "transfer_status": "已移交",
            "message": f"任务已移交{req.to_unit}{req.to_station}，"
                       f"原{task['station']}领办事实已保留",
        }


@router.get("/tasks/{task_id}/provenance")
def task_provenance(task_id: str):
    """任务溯源：唯一实际持有人、领取当时所用的资格、后续移交责任"""
    with reinstate_db() as conn:
        task = _get_task(conn, task_id)
        history = conn.execute(
            "SELECT * FROM claim_history WHERE task_id=? ORDER BY id", (task_id,)
        ).fetchall()
        views = conn.execute(
            "SELECT unit,station,viewed_at FROM route_views WHERE task_id=?"
            " ORDER BY id",
            (task_id,),
        ).fetchall()
        holder = None
        if task["unit"] or task["station"]:
            holder = {
                "unit": task["unit"],
                "station": task["station"],
                "worker": task["worker"],
            }
        transfer = None
        if task["transfer_status"]:
            transfer = {
                "status": task["transfer_status"],
                "responsible": task["transfer_to"],
                "reason": task["transfer_reason"],
            }
        return {
            "task_id": task_id,
            "status": task["status"],
            "holder": holder,
            "qualification": task["qualification"],
            "lease_until": task["lease_until"],
            "transfer": transfer,
            "history": [
                {
                    "unit": row["unit"],
                    "station": row["station"],
                    "worker": row["worker"],
                    "qualification": row["qualification"],
                    "claimed_at": row["claimed_at"],
                    "released_at": row["released_at"],
                    "release_reason": row["release_reason"],
                }
                for row in history
            ],
            "route_views": [dict(row) for row in views],
        }
