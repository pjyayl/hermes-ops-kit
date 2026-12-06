#!/usr/bin/env python3
"""Correction router — 「用户纠正 → skill 补丁」的显式回路（第 5 项）。

问题：用户说「不对」时，最常见的失败是把纠正消化在当前会话里，
下一轮冷启动又按旧做法重来。修法是让纠正**当场落到 skill** 并留痕。

两个动作：
  scan   在当前/指定会话里扫用户纠正语句，列出「尚未落库的纠正候选」
  log    把一条纠正写进目标 skill 的 EVOLUTION.md（q,r,e,o 四元组），并可选直接打补丁

用法：
  correction_router.py scan [--session <id>] [--since-hours 12] [--json]
  correction_router.py log --skill my-skill --q "..." --r "..." --e "..." --o ACCEPT
  correction_router.py log --skill <name> --patch-file old.txt --new-file new.txt
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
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
SKILLS_DIR = os.path.join(HOME, "skills")
# 技能根可以不止一个：主库 skills/ 与用户自建 my-skills/ 都算数。
# 只认其中一个时，另一处的技能落库会报「找不到技能目录」。
MY_SKILLS_DIR = os.path.join(HOME, "my-skills")
SKILL_ROOTS = [SKILLS_DIR, MY_SKILLS_DIR]

# 用户纠正的信号词（中文为主，够用即可；宁可多列不漏列，scan 只给人看不自动改）
CORRECTION_PATTERNS = [
    r"不对", r"错了", r"不是这样", r"我说的是", r"搞错", r"偏了", r"理解错",
    r"重来", r"重做", r"再改", r"改回", r"撤销", r"回滚", r"删掉", r"别这样",
    r"不要这样", r"我不是要", r"你理解成", r"应该是", r"应该是这样", r"要的是",
]
NEGATIVE = re.compile(r"没错|不反对|不需要改|不用改|没有错")


def _ro() -> sqlite3.Connection | None:
    if not os.path.exists(STATE_DB):
        return None
    try:
        return sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def _find_skill_dir(name: str) -> str | None:
    """按技能名找目录（支持 category/name 形式与 name 形式，覆盖 skills/ 与 my-skills/）。"""
    name = name.strip().replace("/", os.sep)
    for root_dir in SKILL_ROOTS:
        direct = os.path.join(root_dir, name)
        if os.path.isfile(os.path.join(direct, "SKILL.md")):
            return direct
    base = os.path.basename(name)
    hits = []
    for root_dir in SKILL_ROOTS:
        if not os.path.isdir(root_dir):
            continue
        for root, dirs, files in os.walk(root_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            if "SKILL.md" in files:
                if os.path.basename(root) == base:
                    hits.append(root)
    return hits[0] if hits else None


def cmd_scan(a) -> int:
    db = _ro()
    if db is None:
        print(f"⚠ 读不到 {STATE_DB}")
        return 2
    cutoff = (datetime.now(TZ) - timedelta(hours=a.since_hours)).timestamp()
    if a.session:
        rows = db.execute(
            "select m.session_id, m.timestamp, m.content from messages m "
            "where m.role='user' and m.session_id=? order by m.id", (a.session,)
        ).fetchall()
    else:
        rows = db.execute(
            "select session_id, timestamp, content from messages where role='user' "
            "and timestamp > ? order by id desc limit 400", (cutoff,)
        ).fetchall()

    hits = []
    for sid, ts, content in rows:
        text = content or ""
        if not text or NEGATIVE.search(text):
            continue
        matched = [p for p in CORRECTION_PATTERNS if re.search(p, text)]
        if not matched:
            continue
        if len(text) > 1200:  # 太长的是长任务派活，不是纠正
            continue
        hits.append({
            "session_id": sid,
            "time": datetime.fromtimestamp(ts, TZ).strftime("%m-%d %H:%M"),
            "signals": sorted(set(matched)),
            "text": text.strip().replace("\n", " ")[:300],
        })
    if a.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return 0
    if not hits:
        print(f"（近 {a.since_hours}h 无纠正候选）")
        return 0
    print(f"纠正候选 {len(hits)} 条 —— 每条必须裁决：落 skill / 落 memory / 只是本轮偏好\n")
    for h in hits:
        print(f"· [{h['time']}] ({h['session_id'][:18]}…) 信号={'/'.join(h['signals'])}")
        print(f"    {h['text'][:260]}\n")
    return 0


def cmd_log(a) -> int:
    skill_dir = _find_skill_dir(a.skill)
    if not skill_dir:
        print(f"✗ 找不到技能目录：{a.skill}", file=sys.stderr)
        return 2

    # 先做补丁（可失败），成功后才追加 EVOLUTION —— 顺序反了会在补丁失败时留下假记录
    patched_target = None
    if a.patch_file or a.new_file:
        if not (a.patch_file and a.new_file):
            print("✗ --patch-file 与 --new-file 必须成对提供", file=sys.stderr)
            return 2
        try:
            with open(a.patch_file, "r", encoding="utf-8") as fh:
                old = fh.read()
            with open(a.new_file, "r", encoding="utf-8") as fh:
                new = fh.read()
        except OSError as e:
            print(f"✗ 读取补丁文件失败：{e}", file=sys.stderr)
            return 2
        target = os.path.join(skill_dir, a.target or "SKILL.md")
        if not os.path.exists(target):
            print(f"✗ 目标文件不存在：{target}", file=sys.stderr)
            return 2
        with open(target, "r", encoding="utf-8") as fh:
            body = fh.read()
        if old not in body:
            print(f"✗ old_string 在 {target} 中找不到，未改动任何文件", file=sys.stderr)
            return 3
        if body.count(old) > 1:
            print(f"✗ old_string 在 {target} 中出现 {body.count(old)} 次，不唯一，未改动", file=sys.stderr)
            return 3
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(body.replace(old, new))
        patched_target = target
        print(f"[patched] {target}")

    stamp = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    block = [
        "",
        f"## {stamp} {os.path.basename(skill_dir)}（用户纠正落库）",
        "",
        f"- q（诊断）: {a.q}",
        f"- r（修订）: {a.r}",
        f"- e（证据）: {a.e}",
        f"- o（结果）: {a.o}" + (f" —— {a.note}" if a.note else ""),
    ]
    if patched_target:
        block.append(f"- 改动文件: {patched_target}")
    block.append("")
    evo = os.path.join(skill_dir, "EVOLUTION.md")
    os.makedirs(skill_dir, exist_ok=True)
    with open(evo, "a", encoding="utf-8") as fh:
        fh.write("\n".join(block))
    print(f"[logged] 已追加 {evo}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="用户纠正 → skill 补丁回路")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("scan")
    p.add_argument("--session", default=None)
    p.add_argument("--since-hours", type=int, default=12)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("log")
    p.add_argument("--skill", required=True)
    p.add_argument("--q", required=True)
    p.add_argument("--r", required=True)
    p.add_argument("--e", default="用户反馈")
    p.add_argument("--o", default="ACCEPT")
    p.add_argument("--note", default="")
    p.add_argument("--patch-file", default="")
    p.add_argument("--new-file", default="")
    p.add_argument("--target", default="", help="skill 目录内相对路径，默认 SKILL.md")
    p.set_defaults(func=cmd_log)

    a = ap.parse_args()
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main())
