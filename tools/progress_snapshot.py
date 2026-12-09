#!/usr/bin/env python3
"""Progress snapshot — 后台长任务的主动进度快照（读真库，不靠模型记忆）。

数据源（全部只读，URI mode=ro，绝不抢锁）：
  state.db  async_delegations / sessions / messages
  kanban.db tasks

输出：每个后台批次一行 + 每个子代理一行（状态、耗时、工具调用数、已落盘文件、最近动作、报错），
      外加未完结的 kanban 卡。用途：派发后台任务后主动给用户报进度，而不是等它回来。

用法：
  progress_snapshot.py                 # 默认最近 6 小时内派发的批次
  progress_snapshot.py --hours 24 --out snapshot.md
  progress_snapshot.py --session <session_id>   # 只看某个父会话的子代理
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

def _tz():
    """时区：默认本机，可用环境变量 OPS_TZ_OFFSET（小时，如 "8"）覆盖。"""
    off = os.environ.get("OPS_TZ_OFFSET")
    if off:
        try:
            return timezone(timedelta(hours=float(off)))
        except ValueError:
            pass
    return datetime.now().astimezone().tzinfo or timezone.utc


TZ = _tz()
HOME = os.environ.get("HERMES_HOME") or os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "hermes"
)
STATE_DB = os.path.join(HOME, "state.db")
KANBAN_DB = os.path.join(HOME, "kanban.db")
ACTIVE_STATES = {"pending", "dispatched", "running", "claimed", "in_progress"}
DONE_STATES = {"completed", "failed", "cancelled", "canceled", "timed_out", "delivered"}

# 交付物识别：只认「写文件」类工具名。不同框架命名不同（write/write_file/edit/patch），
# 所以做成可配置：OPS_DELIVER_TOOLS="write_file,patch" 之类。
DELIVER_TOOLS = {
    t.strip() for t in (
        os.environ.get("OPS_DELIVER_TOOLS")
        or "write_file,patch,kanban_attach,write,edit"
    ).split(",")
    if t.strip()
}



def _ro(path: str) -> sqlite3.Connection | None:
    if not os.path.exists(path):
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def _ts(v) -> str:
    if not v:
        return "-"
    try:
        return datetime.fromtimestamp(float(v), TZ).strftime("%m-%d %H:%M")
    except (TypeError, ValueError):
        return str(v)


def _dur(a, b) -> str:
    try:
        d = float(b or 0) - float(a or 0)
    except (TypeError, ValueError):
        return "-"
    if d < 0:
        d = 0
    m, s = divmod(int(d), 60)
    return f"{m}m{s:02d}s" if m < 60 else f"{m // 60}h{m % 60:02d}m"


def _child_files(db: sqlite3.Connection, sid: str) -> list[str]:
    """从子代理的 tool_calls 里抽 write_file 的落盘路径（真实产物，不是模型自述）。"""
    out: list[str] = []
    try:
        rows = db.execute(
            "select tool_calls from messages where session_id=? and tool_calls is not null "
            "and tool_calls!='' order by id", (sid,)
        ).fetchall()
    except sqlite3.Error:
        return out
    for (raw,) in rows:
        try:
            calls = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(calls, list):
            continue
        for c in calls:
            fn = (c.get("function") or {}) if isinstance(c, dict) else {}
            name = fn.get("name")
            if name not in DELIVER_TOOLS:
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            for k in ("path", "file_path", "filename"):
                if args.get(k):
                    out.append(str(args[k]))
                    break
    # 去重保序
    seen, uniq = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def _child_errors(db: sqlite3.Connection, sid: str) -> int:
    """真报错计数。剔除 '"error": null' 这类正常返回（write_file 等成功结果也带该字段）。"""
    try:
        row = db.execute(
            "select count(*) from messages where session_id=? and role='tool' and ("
            "content like '%Traceback (most recent call last)%' "
            "or content like '%ModuleNotFoundError%' "
            "or content like '%FileNotFoundError%' "
            "or content like '%\"error\": \"%' "
            "or content like '%\"error\": %s' "
            "or content like '%PermissionError%' "
            "or content like '%Non-UTF8%')",
            (sid,),
        ).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def _is_helper(path: str) -> bool:
    """临时脚本 / 中间产物：只按所在目录判断，不按后缀。

    早期按 .py/.log/.json/.txt/.csv 一刀切，会把真实数据交付物（报告 json、对账 csv）
    误判成临时件，正好丢掉最该报的那一类。scratch/tmp 目录外的文件一律算交付物。
    """
    p = path.replace("\\", "/").lower()
    return ("/cache/scratch/" in p or "/temp/" in p or "/tmp/" in p
            or p.startswith(("temp/", "tmp/")))


def _last_action(db: sqlite3.Connection, sid: str) -> str:
    try:
        rows = db.execute(
            "select role,tool_name,content from messages where session_id=? order by id desc limit 12",
            (sid,),
        ).fetchall()
    except sqlite3.Error:
        return "-"
    for role, tool, content in rows:
        if role == "tool" and tool:
            return f"tool:{tool}"
        if role == "assistant" and content:
            return (content or "").strip().replace("\n", " ")[:70]
    return "-"


def collect(hours: int, session_filter: str | None) -> list[str]:
    lines: list[str] = []
    db = _ro(STATE_DB)
    if db is None:
        return [f"⚠ 读不到 {STATE_DB}"]
    cutoff = (datetime.now(TZ) - timedelta(hours=hours)).timestamp()
    lines.append(f"# 进度快照  {datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')} 窗口={hours}h")
    lines.append("")

    delegs = []
    try:
        for r in db.execute(
            "select delegation_id,state,dispatched_at,completed_at,origin_session,origin_ui_session_id,"
            "parent_session_id,task_json,result_json from async_delegations order by dispatched_at desc limit 40"
        ):
            delegs.append(r)
    except sqlite3.Error as e:
        lines.append(f"⚠ async_delegations 查询失败: {e}")
        delegs = []

    picked = []
    for d in delegs:
        if session_filter and session_filter not in (d[4] or "", d[5] or "", d[6] or ""):
            continue
        if not session_filter and (d[2] or 0) < cutoff:
            continue
        picked.append(d)

    if not picked:
        lines.append(f"（窗口内无后台 delegation）")

    for did, state, disp, comp, osess, ouis, pssid, task_json, res_json in picked:
        goal = ""
        try:
            t = json.loads(task_json or "{}")
            goal = str(t.get("goal", ""))[:90]
        except (json.JSONDecodeError, TypeError):
            pass
        flag = "▶ 进行中" if state in ACTIVE_STATES else "✔ 结束"
        lines.append(f"## {flag} 批次 {did}  [{state}]  {_ts(disp)} → {_ts(comp)}  用时 {_dur(disp, comp)}")
        if goal:
            lines.append(f"  目标: {goal}")
        # 子代理：parent_session_id 指向父会话。
        # 关键：同一父会话下可能先后跑过多个批次，只认「在本批次派发窗口内启动」的子代理，
        # 否则早期批次会把后期子代理也认领（多个批次共享父会话时，早期批次会把后来的子代理也认领过来）。
        parents = {x for x in (osess, ouis, pssid) if x}
        kids = []
        if parents:
            q = ",".join("?" for _ in parents)
            try:
                all_kids = db.execute(
                    f"select id,title,started_at,ended_at,message_count,tool_call_count,end_reason "
                    f"from sessions where parent_session_id in ({q}) order by started_at",
                    tuple(parents),
                ).fetchall()
            except sqlite3.Error:
                all_kids = []
            lo = float(disp or 0) - 120.0          # 允许 2 分钟启动偏差
            hi = float(comp or disp or 0) + 600.0 if comp else float("inf")
            for k in all_kids:
                st = float(k[2] or 0)
                if lo <= st <= hi:
                    kids.append(k)
            if not kids and len(picked) == 1:
                kids = all_kids                  # 只有一个批次时不过滤，避免漏报
        if not kids:
            lines.append("  （无子代理会话记录）")
        for kid, title, st, en, mc, tc, reason in kids:
            lines.append(
                f"  - 子代理 {kid}  {_dur(st, en)}  msgs={mc} tools={tc}  end={reason or '-'}"
            )
            if title:
                lines.append(f"      任务: {str(title)[:100]}")
            files = _child_files(db, kid)
            if files:
                deliv = [p for p in files if not _is_helper(p)]
                helper = len(files) - len(deliv)
                if deliv:
                    lines.append(f"      交付物({len(deliv)}): " + "; ".join(deliv[:6])
                                 + (" …" if len(deliv) > 6 else ""))
                if helper:
                    lines.append(f"      临时脚本/中间件 {helper} 个（scratch 内，非交付物）")
            errs = _child_errors(db, kid)
            if errs:
                lines.append(f"      ⚠ 工具报错痕迹 {errs} 处")
            lines.append(f"      最近动作: {_last_action(db, kid)}")
        if res_json:
            snippet = res_json.strip().replace("\n", " ")
            lines.append(f"  结果摘要: {snippet[:300]}")
        lines.append("")

    # kanban 未完结
    kb = _ro(KANBAN_DB)
    try:
        if kb is not None:
            try:
                rows = kb.execute(
                    "select id,title,status,assignee,created_at,started_at,completed_at "
                    "from tasks where status not in ('done','archived') order by created_at desc limit 20"
                ).fetchall()
            except sqlite3.Error:
                rows = []
            if rows:
                lines.append("## Kanban 未完结卡")
                for tid, title, status, assignee, c, s, comp in rows:
                    lines.append(f"  - [{status}] {tid[:8]} {str(title)[:70]} | assignee={assignee or '-'} | 起 {_ts(c)} 用时 {_dur(s, comp)}")
                lines.append("")
        else:
            lines.append(f"⚠ 读不到 {KANBAN_DB}")
    finally:
        # 两个连接都要关：只读连接长期不关，会把 -shm/-wal 与句柄留在库里
        if kb is not None:
            kb.close()
        db.close()
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description="后台长任务进度快照")
    ap.add_argument("--hours", type=int, default=6)
    ap.add_argument("--session", default=None)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    text = "\n".join(collect(a.hours, a.session))
    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)) or ".", exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        print(f"[snapshot] 已写入 {a.out}")
        print(text)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
