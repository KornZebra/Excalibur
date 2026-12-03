"""离线评估：把 P0/P1/P2 的机制收益从"推定"变成"可测"。

为什么需要它
------------
本轮改造（终态语义、结算、意图契约、触发式调度、steer、写回纪律、目标量化、
经验自举、知识库）全部是机制层面的改进，收益此前只有估算。要判断参数
（``retry_max_attempts`` / ``settled_confirmations`` / ``ledger_wake_min_seconds``）
该调大还是调小，必须有历史数据的口径。本模块只读数据库、不改任何状态。

用法::

    python -m ctfagent.evaluation --db data/ctfagent.db
    python -m ctfagent.evaluation --db data/ctfagent.db --json out.json --md out.md

四个核心口径（与 ``docs/refactor-artex-aligned.md`` 的验收标准对应）：

1. **提前终止嫌疑**：判了 EXHAUSTED 但总共只探过很少方向——这正是 P0 要修的"丢题"症状；
2. **掐断回收率**：``exhausted`` 之后被重派（attempt ≥ 2）并最终 ``verified`` 的比例；
3. **方向产出效率**：``verified`` 占全部已收尾方向的比例；
4. **单位题成本**：token 与模型调用次数均值（用于判断 P1 提效项是否奏效）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

__all__ = [
    "EARLY_STOP_DIRECTION_LIMIT",
    "collect_metrics",
    "render_markdown",
]

#: 判了 EXHAUSTED 但探过的方向数不超过这个值 → 视为"提前终止嫌疑"
EARLY_STOP_DIRECTION_LIMIT = 2

#: 单表读取上限（防止误指向超大库时把内存打满）
ROW_LIMIT = 20_000

_SUCCESS = "TERMINATE_SUCCESS"
_EXHAUSTED = "TERMINATE_EXHAUSTED"


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _minutes(started: Any, ended: Any) -> float:
    if not started or not ended:
        return 0.0
    from datetime import datetime

    try:
        start = datetime.fromisoformat(str(started))
        end = datetime.fromisoformat(str(ended))
    except ValueError:
        return 0.0
    return max(0.0, (end - start).total_seconds() / 60)


def _attempt_of(idea: dict[str, Any]) -> int:
    meta = idea.get("meta") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (TypeError, ValueError):
            meta = {}
    return _int((meta or {}).get("attempt"))


async def collect_metrics(repos: Any) -> dict[str, Any]:
    """读取账本并聚合四项口径（只读，不写库）。"""
    db = repos.db
    challenges = await db.fetchall("SELECT id, name, category FROM challenges LIMIT ?", (ROW_LIMIT,))
    sessions = {
        str(row["challenge_id"]): row
        for row in await db.fetchall("SELECT * FROM challenge_sessions LIMIT ?", (ROW_LIMIT,))
    }
    ideas = await db.fetchall(
        "SELECT challenge_id, status, meta, created_at FROM ideas LIMIT ?", (ROW_LIMIT,)
    )
    solver_runs = await db.fetchall(
        "SELECT challenge_id, status, task_type, started_at, ended_at FROM solver_runs LIMIT ?",
        (ROW_LIMIT,),
    )
    runs = await db.fetchall(
        "SELECT conversation_id, prompt_tokens, completion_tokens, model_calls, started_at, "
        "finished_at FROM runs LIMIT ?",
        (ROW_LIMIT,),
    )
    # runs 是按会话登记的；会话 → 题目的映射从 conversations 取
    conv_rows = await db.fetchall(
        "SELECT id, challenge_id FROM conversations WHERE challenge_id IS NOT NULL LIMIT ?",
        (ROW_LIMIT,),
    )
    conv_to_challenge = {str(r["id"]): str(r["challenge_id"]) for r in conv_rows}

    per_challenge: dict[str, dict[str, Any]] = {}
    for row in challenges:
        cid = str(row["id"])
        per_challenge[cid] = {
            "id": cid,
            "name": str(row.get("name") or cid),
            "category": str(row.get("category") or ""),
            "verdict": "",
            "minutes": 0.0,
            "ideas": {},
            "directions": 0,
            "verified": 0,
            "reclaimed": 0,
            "was_cut": 0,
            "exhausted": 0,
            "solvers": {},
            "solver_minutes": 0.0,
            "tokens": 0,
            "model_calls": 0,
        }

    for cid, session in sessions.items():
        item = per_challenge.setdefault(
            cid,
            {
                "id": cid,
                "name": cid,
                "category": "",
                "ideas": {},
                "directions": 0,
                "verified": 0,
                "reclaimed": 0,
                "was_cut": 0,
                "exhausted": 0,
                "solvers": {},
                "solver_minutes": 0.0,
                "tokens": 0,
                "model_calls": 0,
            },
        )
        item["verdict"] = str(session.get("verdict") or session.get("status") or "")
        item["minutes"] = _minutes(session.get("started_at"), session.get("ended_at"))

    for idea in ideas:
        cid = str(idea["challenge_id"])
        item = per_challenge.setdefault(
            cid,
            {
                "id": cid,
                "name": cid,
                "category": "",
                "verdict": "",
                "minutes": 0.0,
                "ideas": {},
                "directions": 0,
                "verified": 0,
                "reclaimed": 0,
                "was_cut": 0,
                "exhausted": 0,
                "solvers": {},
                "solver_minutes": 0.0,
                "tokens": 0,
                "model_calls": 0,
            },
        )
        status = str(idea["status"])
        item["ideas"][status] = item["ideas"].get(status, 0) + 1
        if status in {"verified", "failed", "skipped", "exhausted", "blocked", "stopped"}:
            item["directions"] += 1
        attempt = _attempt_of(idea)
        if status == "verified":
            item["verified"] += 1
            if attempt >= 2:
                item["reclaimed"] += 1
        # 分母口径：**曾经**被掐断/重投过（attempt≥2 说明被重派过），或此刻仍待重派
        if attempt >= 2 or status in {"exhausted", "blocked"}:
            item["was_cut"] += 1
        if status == "exhausted":
            item["exhausted"] += 1

    for run in solver_runs:
        cid = str(run["challenge_id"])
        item = per_challenge.get(cid)
        if item is None:
            continue
        status = str(run.get("status") or "")
        item["solvers"][status] = item["solvers"].get(status, 0) + 1
        item["solver_minutes"] += _minutes(run.get("started_at"), run.get("ended_at"))

    for run in runs:
        cid = conv_to_challenge.get(str(run.get("conversation_id") or ""))
        item = per_challenge.get(cid) if cid else None
        if item is None:
            continue
        item["tokens"] += _int(run.get("prompt_tokens")) + _int(run.get("completion_tokens"))
        item["model_calls"] += _int(run.get("model_calls"))

    rows = list(per_challenge.values())
    for item in rows:
        item["early_stop_suspect"] = (
            item.get("verdict") == _EXHAUSTED
            and item["directions"] <= EARLY_STOP_DIRECTION_LIMIT
            and item["verified"] == 0
        )

    total_directions = sum(item["directions"] for item in rows)
    total_verified = sum(item["verified"] for item in rows)
    total_exhausted = sum(item["was_cut"] for item in rows)
    total_reclaimed = sum(item["reclaimed"] for item in rows)
    finished = [item for item in rows if item.get("verdict")]
    solver_status: dict[str, int] = {}
    for item in rows:
        for status, count in item["solvers"].items():
            solver_status[status] = solver_status.get(status, 0) + count

    return {
        "challenges": sorted(rows, key=lambda item: item["id"]),
        "totals": {
            "challenges": len(rows),
            "finished": len(finished),
            "success": sum(1 for item in finished if item.get("verdict") == _SUCCESS),
            "exhausted_verdicts": sum(
                1 for item in finished if item.get("verdict") == _EXHAUSTED
            ),
            "early_stop_suspect": sum(1 for item in rows if item["early_stop_suspect"]),
            "directions": total_directions,
            "verified": total_verified,
            "verified_rate": (total_verified / total_directions) if total_directions else 0.0,
            "exhausted_directions": total_exhausted,
            "exhausted_open": sum(item["exhausted"] for item in rows),
            "reclaimed": total_reclaimed,
            "reclaim_rate": (total_reclaimed / total_exhausted) if total_exhausted else 0.0,
            "tokens": sum(item["tokens"] for item in rows),
            "tokens_avg": (sum(item["tokens"] for item in rows) / len(finished))
            if finished
            else 0.0,
            "minutes_avg": (sum(item["minutes"] for item in finished) / len(finished))
            if finished
            else 0.0,
            "solver_status": solver_status,
            "solver_avg_minutes": (
                sum(item["solver_minutes"] for item in rows)
                / max(1, sum(solver_status.values()))
            ),
        },
    }


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_markdown(metrics: dict[str, Any]) -> str:
    """渲染成 Markdown 报告（可直接贴进复盘文档）。"""
    totals = metrics.get("totals") or {}
    lines = [
        "# 解题引擎评估报告",
        "",
        "## 总览",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 题目总数 | {totals.get('challenges', 0)} |",
        f"| 已结束 | {totals.get('finished', 0)} |",
        f"| 成功 | {totals.get('success', 0)} |",
        f"| 成功率 | {_pct((totals.get('success', 0) / totals['finished']) if totals.get('finished') else 0)} |",
        f"| 判枯竭（EXHAUSTED） | {totals.get('exhausted_verdicts', 0)} |",
        f"| 提前终止嫌疑 | {totals.get('early_stop_suspect', 0)} |",
        f"| 方向总数 | {totals.get('directions', 0)} |",
        f"| 方向成功率 | {_pct(float(totals.get('verified_rate', 0)))} |",
        f"| 掐断恢复数 / 掐断总数 | {totals.get('reclaimed', 0)} / {totals.get('exhausted_directions', 0)} |",
        f"| 掐断回收率 | {_pct(float(totals.get('reclaim_rate', 0)))} |",
        f"| 平均单题 token | {int(totals.get('tokens_avg', 0))} |",
        f"| 平均单题耗时（分钟） | {float(totals.get('minutes_avg', 0)):.1f} |",
        f"| Solver 平均时长（分钟） | {float(totals.get('solver_avg_minutes', 0)):.1f} |",
        "",
        "## 逐题明细",
        "",
        "| 题目 | 结局 | 分钟 | 方向 | 成功 | 掐断 | 恢复 | token | Solver 状态 | 提前终止嫌疑 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for item in metrics.get("challenges") or []:
        solver_text = ", ".join(f"{k}={v}" for k, v in sorted(item.get("solvers", {}).items())) or "-"
        lines.append(
            "| {name} | {verdict} | {minutes:.1f} | {directions} | {verified} | {exh} | "
            "{rec} | {tokens} | {solvers} | {suspect} |".format(
                name=item.get("name") or item.get("id"),
                verdict=item.get("verdict") or "-",
                minutes=float(item.get("minutes") or 0),
                directions=item.get("directions", 0),
                verified=item.get("verified", 0),
                exh=item.get("was_cut", 0),
                rec=item.get("reclaimed", 0),
                tokens=item.get("tokens", 0),
                solvers=solver_text,
                suspect="是" if item.get("early_stop_suspect") else "",
            )
        )

    solver_status = totals.get("solver_status") or {}
    if solver_status:
        lines += ["", "## Solver 状态分布", "", "| 状态 | 数量 |", "|---|---|"]
        for status, count in sorted(solver_status.items()):
            lines.append(f"| {status} | {count} |")

    lines += [
        "",
        "## 口径说明",
        "",
        "- **提前终止嫌疑**：判了 EXHAUSTED，但已收尾方向数 ≤ 2 且没有任何 verified——"
        "这正是 P0 要修的「跑了几分钟就宣布解不出」的症状。",
        "- **掐断回收率**：分母是「曾被掐断/重投过」的方向（attempt ≥ 2 或当前仍处于 "
        "exhausted/blocked），分子是其中最终 ``verified`` 的；为 0 说明续派机制没有真正生效。",
        "- **方向成功率**：``verified`` / 全部已收尾方向；用于区分「探索广度不够」与「方法不对」。",
        "- 数据库里没有题目元数据时（``challenges`` 表为空），报告只能反映既有会话。",
        "",
    ]
    return "\n".join(lines)


async def _run(db_path: str) -> dict[str, Any]:
    from .storage.db import Database
    from .storage.repos import Repos

    database = Database(db_path)
    await database.connect()
    try:
        return await collect_metrics(Repos(database))
    finally:
        await database.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ctfagent.evaluation",
        description="离线评估：从数据库聚合解题指标（只读，不修改任何状态）",
    )
    parser.add_argument("--db", required=True, help="SQLite 数据库路径")
    parser.add_argument("--json", default="", help="把原始指标写入该 JSON 文件")
    parser.add_argument("--md", default="", help="把 Markdown 报告写入该文件")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"数据库不存在：{db_path}", file=sys.stderr)
        return 2

    metrics = asyncio.run(_run(str(db_path)))
    report = render_markdown(metrics)

    if args.json:
        Path(args.json).write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if args.md:
        Path(args.md).write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":  # pragma: no cover - 手动执行的入口
    raise SystemExit(main())
