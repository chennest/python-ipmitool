"""REST + WebSocket 路由。

控制器实例挂在 ``app.state`` 上，路由通过 ``request.app.state`` 取用 ——
不引入全局单例，方便将来写测试时替换成假的控制器。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, Field

from .controller import FanController

logger = logging.getLogger(__name__)

router = APIRouter()

#: WebSocket 推送间隔（秒）。比控制周期快，前端看起来才像"实时"。
WS_PUSH_INTERVAL = 2.0


# ------------------------------------------------------------------ 请求模型


class ModeRequest(BaseModel):
    mode: Literal["auto", "manual"] = Field(description="auto=曲线自动；manual=手动固定")


class ManualDutyRequest(BaseModel):
    slot: str = Field(description="风扇位名，如 FRNT_FAN1")
    duty: int | None = Field(
        default=None,
        ge=1,
        le=100,
        description="占空比百分比。传 null 表示把该位交回 BMC 自动控制。",
    )


class AssignmentItem(BaseModel):
    """一个散热源的风扇分配。**主体是源（GPU），它去挑风扇接口。**"""

    key: str = Field(description="源的唯一键：gpu:<uuid> 或 cpu")
    kind: Literal["gpu", "cpu"] = Field(
        default="gpu",
        description="gpu = 某张具体的卡；cpu = CPU 核温度 Tctl",
    )
    gpu_uuid: str | None = Field(
        default=None, description="kind=gpu 时的 GPU UUID（绝不用 index）"
    )
    slots: list[str] = Field(
        default_factory=list, description="分配给该源的风扇位（可多选）"
    )


class AssignmentsRequest(BaseModel):
    assignments: list[AssignmentItem]


# ------------------------------------------------------------------ 工具


def _controller(request: Request) -> FanController:
    controller = getattr(request.app.state, "controller", None)
    if controller is None:  # pragma: no cover - 正常启动流程不会走到
        raise HTTPException(status_code=503, detail="控制器尚未初始化")
    return controller


# ------------------------------------------------------------------ 查询


@router.get("/health", summary="健康检查")
async def health(request: Request) -> dict[str, Any]:
    controller = _controller(request)
    snap = controller.snapshot()
    return {
        "status": "ok",
        "control_loop_running": snap.running,
        "mode": snap.mode,
        "emergency": snap.emergency,
        "consecutive_failures": snap.consecutive_failures,
    }


@router.get("/status", summary="完整状态快照")
async def status(request: Request) -> dict[str, Any]:
    return _controller(request).describe()


@router.get("/gpus", summary="GPU 指标")
async def gpus(request: Request) -> list[dict[str, Any]]:
    return _controller(request).describe()["gpus"]


@router.get("/fans", summary="风扇位状态")
async def fans(request: Request) -> list[dict[str, Any]]:
    return _controller(request).describe()["fans"]


@router.get("/curve", summary="当前控制曲线")
async def curve(request: Request) -> dict[str, Any]:
    return _controller(request).describe()["curve"]


class SettingsPatch(BaseModel):
    """运行时设置的部分更新。

    只传要改的键即可（**部分更新语义**）。
    """

    control_enabled: bool | None = Field(
        default=None, description="控制总开关。false = 完全不调档，风扇保持现状"
    )
    control_interval: float | None = Field(
        default=None, gt=0, le=3600, description="控制周期（秒）"
    )
    control_mode: Literal["auto", "manual"] | None = Field(
        default=None, description="控制模式：auto=按曲线调档；manual=滑块直控"
    )
    curve: dict[str, Any] | None = Field(
        default=None,
        description="整条曲线 {points:[{temp,duty}], hysteresis, min_duty, max_duty}",
    )
    emergency_temp: float | None = Field(
        default=None, description="紧急散热触发温度（°C）"
    )
    emergency_resume_temp: float | None = Field(
        default=None, description="紧急散热解除温度（°C）"
    )
    managed_gpus: list[str] | None = Field(
        default=None,
        description=(
            "管控的 GPU UUID 列表（只控制这几张卡）。"
            "空数组 = 全部管控（保守默认，新插的卡自动纳入）"
        ),
    )


class CurvePreviewPayload(BaseModel):
    """曲线试算请求（**不落库** —— 纯粹是「改着看」）。

    ``from`` 是 Python 关键字，字段用 ``from_`` + alias 收。
    """

    model_config = {"populate_by_name": True}

    points: list[dict[str, Any]] = Field(
        default_factory=list, description="折点 [{temp,duty}]"
    )
    hysteresis: float = Field(default=3.0, description="滞回带 °C")
    min_duty: int = Field(default=20, description="占空比下限 %")
    max_duty: int = Field(default=100, description="占空比上限 %")
    from_: float = Field(default=30.0, alias="from", description="采样起点 °C")
    to: float = Field(default=100.0, description="采样终点 °C")
    step: float = Field(default=1.0, description="采样步长 °C")


@router.post("/curve/preview", summary="试算一条曲线的输出（不落库）")
async def curve_preview(
    payload: CurvePreviewPayload, request: Request
) -> dict[str, Any]:
    """用**真实的控制器算法**算一遍还没保存的曲线，给前端画预览图。

    之所以不让前端照着公式自己画：阶梯语义（温度要达到折点才升档）+ 上下限
    钳制这套逻辑只有一份实现才不会漂移。后端算出来的就是保存后真正会下发的。

    顺带承担校验职责 —— 折点温度重复 / 占空比越界 / 上下限倒置都会在这里
    先撞成 400，界面上就能红出来，不用等点保存才报错。
    """
    controller = _controller(request)
    try:
        return controller.preview_curve(
            {
                "points": payload.points,
                "hysteresis": payload.hysteresis,
                "min_duty": payload.min_duty,
                "max_duty": payload.max_duty,
                "from": payload.from_,
                "to": payload.to,
                "step": payload.step,
            }
        )
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/settings", summary="读取运行时设置")
async def get_settings(request: Request) -> dict[str, Any]:
    """当前生效的设置。

    这些值来自 SQLite（配置文件只提供初始值）—— 也就是**界面上改过的就是权威值**。
    """
    return _controller(request).export_settings()


@router.patch("/settings", summary="修改运行时设置")
async def patch_settings(
    payload: SettingsPatch, request: Request
) -> dict[str, Any]:
    """部分更新：只传要改的键。

    改完立即生效（控制周期会在下一轮循环读到，曲线立即用于下一轮计算），
    **不需要重启服务**，同时落库持久化。
    """
    controller = _controller(request)
    store = getattr(request.app.state, "store", None)

    # 把 API 的扁平字段映射回内部的点号键
    patch: dict[str, Any] = {}
    if payload.control_enabled is not None:
        patch["control.enabled"] = payload.control_enabled
    if payload.control_interval is not None:
        patch["control.interval"] = payload.control_interval
    if payload.control_mode is not None:
        patch["control.mode"] = payload.control_mode
    if payload.curve is not None:
        patch["curve"] = payload.curve
    if payload.emergency_temp is not None:
        patch["safety.emergency_temp"] = payload.emergency_temp
    if payload.emergency_resume_temp is not None:
        patch["safety.emergency_resume_temp"] = payload.emergency_resume_temp
    if payload.managed_gpus is not None:
        patch["control.managed_gpus"] = payload.managed_gpus

    if not patch:
        raise HTTPException(status_code=400, detail="没有提供任何要修改的设置")

    try:
        controller.apply_settings(patch)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 管控范围变化会连带清除被移出卡的分配（controller 内处理），
    # 这里把分配的最新状态一并落库，保证「设置 ↔ 分配」持久层也打通
    if payload.managed_gpus is not None and store is not None:
        try:
            store.save_assignments(controller.export_assignments())
        except Exception:  # noqa: BLE001
            logger.exception("分配联动清除已生效，但持久化失败")

    if store is not None:
        try:
            store.save_settings(patch)
            store.log(
                "api_call",
                "api",
                "修改设置: "
                + ", ".join(f"{k}={v!r}" for k, v in sorted(patch.items())),
            )
        except Exception:  # noqa: BLE001 - 持久化失败不该让设置回滚
            logger.exception("设置已生效，但持久化失败（重启后会回到旧值）")

    return {"ok": True, "settings": controller.export_settings()}


@router.get("/history", summary="历史趋势（本地 SQLite 采样记录）")
async def history(
    request: Request,
    minutes: int = Query(
        default=30, ge=5, le=10080, description="回溯时长（分钟，最多 7 天 = 10080）"
    ),
    start: float | None = Query(
        default=None, description="自定义开始时间（Unix 秒或毫秒，需与 end 同时传入）"
    ),
    end: float | None = Query(
        default=None, description="自定义结束时间（Unix 秒或毫秒，需与 start 同时传入）"
    ),
) -> dict[str, Any]:
    """历史曲线。

    直接从本地 SQLite 读取控制回路直连 exporter 采集到的历史样本，
    完全不依赖外部 Prometheus 服务。支持按最近 ``minutes`` 查询，
    也支持传入 ``start`` 和 ``end`` 查询自定义时间段。
    """
    store = getattr(request.app.state, "store", None)
    if store is None:
        return {
            "minutes": minutes,
            "series": [],
            "note": "持久化存储未初始化，暂无历史趋势数据",
        }

    start_ts: float | None = None
    end_ts: float | None = None
    if start is not None or end is not None:
        if start is None or end is None:
            raise HTTPException(status_code=400, detail="自定义时间查询必须同时提供 start 和 end")
        # 兼容毫秒时间戳（JS Date.getTime()）与秒时间戳
        start_ts = start / 1000.0 if start > 1e11 else start
        end_ts = end / 1000.0 if end > 1e11 else end
        if start_ts >= end_ts:
            raise HTTPException(status_code=400, detail="开始时间必须早于结束时间")

    series = await asyncio.to_thread(
        store.query_metrics, minutes, 400, start_ts, end_ts
    )
    if not series:
        note = (
            "该时间段内暂无历史数据（仅保留最近 7 天采集记录）"
            if start_ts is not None
            else "暂无历史数据（控制回路采集后自动记录）"
        )
        return {
            "minutes": minutes,
            "series": [],
            "note": note,
        }
    return {"minutes": minutes, "series": series}


# ------------------------------------------------------------------ 调控


@router.post("/mode", summary="切换控制模式")
async def set_mode(payload: ModeRequest, request: Request) -> dict[str, Any]:
    controller = _controller(request)
    store = getattr(request.app.state, "store", None)
    try:
        controller.set_mode(payload.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if store is not None:
        store.log("api_call", "api", f"切换控制模式 → {payload.mode}")
    return {"ok": True, "mode": controller.mode}


@router.post("/manual", summary="手动设定某个风扇位的占空比")
async def set_manual(payload: ManualDutyRequest, request: Request) -> dict[str, Any]:
    controller = _controller(request)
    try:
        controller.set_manual_duty(payload.slot, payload.duty)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "slot": payload.slot, "duty": payload.duty}


@router.post("/restore-auto", summary="立即把全部风扇位交回 BMC 自动控制")
async def restore_auto(request: Request) -> dict[str, Any]:
    """"我要松手了" 按钮。

    这是**安全方向**的操作，任何时候都允许调用，不受当前模式限制 ——
    用户想紧急交还控制权的时候不该被任何状态检查拦住。
    """
    ipmi = getattr(request.app.state, "ipmi", None)
    if ipmi is None:  # pragma: no cover
        raise HTTPException(status_code=503, detail="IPMI 客户端尚未初始化")

    result = await asyncio.to_thread(ipmi.restore_auto)
    if result is None:
        raise HTTPException(status_code=500, detail="回退失败，请手动检查风扇！")

    store = getattr(request.app.state, "store", None)
    if store is not None:
        store.log(
            "ipmi_write",
            "restore_auto",
            f"手动触发「交回 BMC」 | {result.summary()}",
            ok=result.ok,
        )
    return {"ok": result.ok, "output": result.stdout.strip(), "rc": result.returncode}


@router.put("/assignments", summary="更新散热源与风扇位的分配")
async def update_assignments(payload: AssignmentsRequest, request: Request) -> dict[str, Any]:
    """设置「哪个源用哪些风扇」—— **GPU 是主体，它挑自己的风扇接口**。

    - ``kind=gpu`` 必须带 ``gpu_uuid``（**绝不用 index** —— 这台机器的两张卡
      换过一次 PCI 槽位，index 和 pci_bus_id 都变过，只有 UUID/SN 稳定）
    - 一个风扇位只能被一个源占用（冲突返回 400）
    - ``slots`` 传空数组 = 该源不占用任何风扇（未分配的位程序一根线不碰）
    - ``gpu:all`` 是「所有 GPU 最热」的合成源，用于还没摸清物理对应关系时
      的安全配置
    """
    controller = _controller(request)
    store = getattr(request.app.state, "store", None)
    items = [a.model_dump() for a in payload.assignments]

    try:
        controller.update_assignments(items)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if store is not None:
        try:
            # 存控制器的**当前完整状态**，而不是请求体 —— 请求体可能只带了一部分。
            store.save_assignments(controller.export_assignments())
            store.log(
                "api_call",
                "api",
                "更新分配: "
                + "; ".join(
                    f"{a['key']}→{a['slots'] or '(无)'}" for a in items
                ),
            )
        except Exception:  # noqa: BLE001 - 持久化失败不该让分配改动回滚
            logger.exception("分配已生效，但持久化失败（重启后会回到旧值）")

    return {"ok": True, "assignments": controller.describe()["assignments"]}


@router.get("/audit", summary="操作审计")
async def audit(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000, description="返回条数"),
) -> dict[str, Any]:
    """最近的 IPMI 写入与 API 调用记录。

    **这张表存在的意义**：2026-09-28 两个 GPU 风扇位从 3000 RPM 掉回 BMC
    自动档，uvicorn 日志被重启覆盖、IPMI raw 命令又不进 BMC SEL，**两边都查不出
    是谁发的**。有了审计表，这类问题直接查库即可。
    """
    store = getattr(request.app.state, "store", None)
    if store is None:  # pragma: no cover
        return {"records": []}
    return {"records": store.recent_audit(limit)}


# ------------------------------------------------------------------ 实时推送


@router.websocket("/ws")
async def websocket_status(websocket: WebSocket) -> None:
    """按固定间隔推送状态快照。前端断了就静默收工，不刷日志。"""
    await websocket.accept()
    controller: FanController | None = getattr(
        websocket.app.state, "controller", None
    )
    if controller is None:  # pragma: no cover
        await websocket.close(code=1011)
        return

    try:
        while True:
            await websocket.send_json(controller.describe())
            await asyncio.sleep(WS_PUSH_INTERVAL)
    except WebSocketDisconnect:
        logger.debug("前端 WebSocket 断开")
    except Exception:  # pragma: no cover - 网络抖动不该刷满日志
        logger.debug("WebSocket 推送异常，连接关闭", exc_info=True)
