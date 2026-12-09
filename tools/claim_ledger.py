#!/usr/bin/env python3
"""Claim ledger — 交叉质证的机械部分（并行取源 → 独立复核 → 汇总）。

三件事：
  record  记录一条 claim（key / value / source / agent）
  check   同一 key 上多个 agent 给出不同 value → 冲突清单
  packet  生成给「独立复核代理」的提示词包 —— 只给结论+出处，不给推理过程

设计要点（为什么 packet 不含过程）：
  复核代理若看到原代理的推理链，会被锚定，只能替对方背书；
  只给结论与原始出处，复核代理必须自己回源核对，才能发现抄错一位小数。

坏行纪律（为什么不能静默跳过）：
  这个工具存在的意义就是防止数字在流转中被丢掉。读不出来的行直接 continue，
  等于让「少了一条」看起来像「没有冲突」。所以坏行一律逐行报行号，check 时
  转存到 <ledger>.rejected，并让退出码为 2。

用法（--ledger 放在子命令前或后都可以）：
  claim_ledger.py --ledger L.jsonl record --key "系统效率" --value "23.2%" \
      --source "./data/datasheet.pdf p.2" --agent A
  claim_ledger.py record --ledger L.jsonl --key "系统效率" --value "23.2%" \
      --source "./data/datasheet.pdf p.2" --agent A
  claim_ledger.py check  --ledger L.jsonl
  claim_ledger.py packet --ledger L.jsonl --out review_prompt.md [--title "..."]
  claim_ledger.py status --ledger L.jsonl

退出码：
  0  干净（或仅有单源未交叉）
  1  存在冲突，必须回源裁决
  2  存在坏行：ledger 不完整，任何「无冲突」结论都不可信
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import OrderedDict
from datetime import datetime, timezone, timedelta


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

REQUIRED_FIELDS = ("key", "value")

# 数值 + 单位：用于把 "23.20%" 与 "23.2 %" 认成同一个值，避免格式差异混进真冲突
_NUM_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*(.*)$")


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def _norm(value: str):
    """归一成 (单位, 数值)；解析不了返回 None（退回按原字符串比较）。"""
    s = str(value).strip().replace(",", "").replace("，", "")
    m = _NUM_RE.match(s)
    if not m:
        return None
    try:
        num = float(m.group(1))
    except ValueError:
        return None
    unit = m.group(2).strip().lower().replace(" ", "")
    return (unit, round(num, 12))


def _load(path: str) -> tuple[list[dict], list[tuple[int, str, str]]]:
    """读 ledger，返回 (rows, bad)。

    bad 每项为 (行号, 原因, 原始行)。坏行绝不被静默吞掉：
    解析失败、不是对象、缺 key/value 都算坏行，由调用方决定怎么报。
    """
    if not os.path.exists(path):
        return [], []
    rows: list[dict] = []
    bad: list[tuple[int, str, str]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            raw = line.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError as e:
                bad.append((lineno, f"JSON 解析失败：{e.msg}", raw))
                continue
            if not isinstance(obj, dict):
                bad.append((lineno, "不是 JSON 对象", raw))
                continue
            missing = [
                f for f in REQUIRED_FIELDS
                if f not in obj or obj[f] is None or str(obj[f]).strip() == ""
            ]
            if missing:
                bad.append((lineno, "缺字段：" + ",".join(missing), raw))
                continue
            obj["key"] = str(obj["key"]).strip()
            obj["value"] = str(obj["value"]).strip()
            obj["source"] = str(obj.get("source") or "").strip()
            obj["agent"] = str(obj.get("agent") or "unknown").strip()
            rows.append(obj)
    return rows, bad


def _append(path: str, row: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _report_bad(bad: list[tuple[int, str, str]], path: str, dump: bool = False) -> None:
    """坏行报到 stderr（不污染 check 的 stdout），可选转存 .rejected。"""
    if not bad:
        return
    print(f"\n!! 坏行 {len(bad)} 条（已跳过，不计入 claims）：", file=sys.stderr)
    for lineno, why, raw in bad:
        print(f"   行 {lineno}: {why} | {raw[:160]}", file=sys.stderr)
    if dump:
        out = path + ".rejected"
        try:
            with open(out, "w", encoding="utf-8") as fh:
                for lineno, why, raw in bad:
                    fh.write(f"# 行 {lineno} | {why}\n{raw}\n")
            print(f"   原文已转存 {out}（修好后可手工回灌）", file=sys.stderr)
        except OSError as e:
            print(f"   !! 转存 {out} 失败：{e}", file=sys.stderr)


def cmd_record(a) -> int:
    if not a.key or not a.value:
        print("record 需要 --key 与 --value", file=sys.stderr)
        return 2
    row = {
        "ts": _now(),
        "key": a.key.strip(),
        "value": str(a.value).strip(),
        "source": (a.source or "").strip(),
        "agent": (a.agent or "unknown").strip(),
    }
    _append(a.ledger, row)
    print(f"[recorded] {row['key']} = {row['value']}  (agent={row['agent']})")
    return 0


def cmd_check(a) -> int:
    rows, bad = _load(a.ledger)
    _report_bad(bad, a.ledger, dump=True)
    if not rows:
        print(f"ledger 空：{a.ledger}")
        return 2 if bad else 0

    by_key: "OrderedDict[str, list[dict]]" = OrderedDict()
    for r in rows:
        by_key.setdefault(r["key"], []).append(r)

    conflicts, fmt_only, single = [], [], []
    missing_src: list[tuple[str, str, str]] = []

    for key, items in by_key.items():
        # 按归一值分组：数值相同、只有写法不同的，不算冲突
        groups: "OrderedDict[tuple, list[dict]]" = OrderedDict()
        for it in items:
            nk = _norm(it["value"])
            gk = nk if nk is not None else ("raw", it["value"])
            groups.setdefault(gk, []).append(it)

        if len(groups) > 1:
            conflicts.append((key, groups))
        else:
            raws = list(dict.fromkeys(it["value"] for it in items))
            if len(raws) > 1:
                fmt_only.append((key, raws))
            elif len(items) == 1:
                single.append(key)

        for it in items:
            if not it["source"]:
                missing_src.append((key, it["agent"], it["value"]))

    print(f"claims={len(rows)}  keys={len(by_key)}")
    if conflicts:
        print(f"\n!! 冲突 {len(conflicts)} 处（必须回源裁决，不能取平均/先到先得）：")
        for key, groups in conflicts:
            print(f"  [{key}]")
            for its in groups.values():
                agents = ",".join(sorted({i["agent"] for i in its}))
                vals = " / ".join(dict.fromkeys(i["value"] for i in its))
                srcs = "; ".join(dict.fromkeys((i["source"] or "(无出处)") for i in its))
                print(f"     - {vals}   [{agents}]  出处: {srcs}")
    if fmt_only:
        print(f"\n~ 疑似同一值（仅写法不同，不计冲突）{len(fmt_only)} 处：")
        for key, raws in fmt_only:
            print(f"  [{key}] {' / '.join(raws)}")
    if missing_src:
        print(f"\n! 缺出处的 claim {len(missing_src)} 条（每条都要能回源）：")
        for key, agent, val in missing_src:
            print(f"  [{key}] = {val}   (agent={agent})")
    if single and not a.hide_single:
        print(f"\n(单源未交叉的 key {len(single)}): {', '.join(single)}")

    if bad:
        print(f"\n!! {len(bad)} 条坏行被跳过，ledger 不完整，本次结论不可信（退出码 2）",
              file=sys.stderr)
        return 2
    return 1 if conflicts else 0


def cmd_status(a) -> int:
    rows, bad = _load(a.ledger)
    _report_bad(bad, a.ledger)
    by_key: "OrderedDict[str, list[dict]]" = OrderedDict()
    for r in rows:
        by_key.setdefault(r["key"], []).append(r)
    cross = sum(1 for items in by_key.values() if len({i["agent"] for i in items}) > 1)
    print(f"ledger: {a.ledger}")
    print(f"claims={len(rows)}  keys={len(by_key)}  已交叉的 key={cross}  坏行={len(bad)}")
    for key, items in by_key.items():
        agents = ",".join(sorted({i["agent"] for i in items}))
        print(f"  - {key}: {len(items)} 条 [{agents}]")
    return 2 if bad else 0


def cmd_packet(a) -> int:
    rows, bad = _load(a.ledger)
    _report_bad(bad, a.ledger)
    if not rows:
        print(f"ledger 空：{a.ledger}", file=sys.stderr)
        return 2
    by_key: "OrderedDict[str, list[dict]]" = OrderedDict()
    for r in rows:
        by_key.setdefault(r["key"], []).append(r)
    title = a.title or "独立复核"
    lines = [
        f"# 复核任务：{title}",
        "",
        "你是**独立复核代理**。下面是一批已给出的结论与它们各自的原始出处。",
        "",
        "## 硬性纪律",
        "",
        "1. **只给结论与出处，不给推理过程** —— 你看不到原代理的推理链，这是刻意的。",
        "   不要试图推测对方怎么想的，也不要替对方辩护。",
        "2. **必须自己回源核对**：打开 `--source` 指出的文件/页面/链接，亲眼确认这个值。",
        "   找不到或打不开 → 直接判「无法核实」，不要用常识补。",
        "3. **不许用常识推断**。你的记忆不是证据，只有 source 指向的原件是证据。",
        "4. 每个 key 输出一行：`结论 | 核实结果(✅符合/❌不符/⚠️无法核实) | 你实际看到的值 | 你核对的出处`。",
        "5. **逐位比数字**：小数点、单位、量纲、币种、正负号，逐项对，不要「数量级一致」就算过。",
        "6. 你的判断与给定值不一致时，**以你回源看到的为准**，不要让步。",
        "7. 只输出复核表，不要写总结、不要寒暄。",
        "",
        "## 待复核结论",
        "",
        "| key | 给定值 | 提出者 | 原始出处 |",
        "|---|---|---|---|",
    ]
    for key, items in by_key.items():
        for i in items:
            val = str(i["value"]).replace("|", "\\|")
            src = (i.get("source") or "(未给出处)").replace("|", "\\|")
            lines.append(f"| {key} | {val} | {i.get('agent','')} | {src} |")
    lines += [
        "",
        "## 输出格式（严格照抄表头）",
        "",
        "| key | 给定值 | 核实结果 | 实测值 | 核对出处 |",
        "|---|---|---|---|---|",
        "",
    ]
    text = "\n".join(lines)
    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)) or ".", exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"[packet] 已写入 {a.out}（{len(by_key)} 个 key，{len(rows)} 条 claim）")
        if bad:
            print(f"[packet] !! 另有 {len(bad)} 条坏行未进入复核包", file=sys.stderr)
    else:
        print(text)
    return 2 if bad else 0


def _add_ledger_arg(p: argparse.ArgumentParser) -> None:
    """每个子命令也收 --ledger（dest 分开，避免覆盖顶层同名参数）。"""
    p.add_argument("--ledger", dest="ledger_sub", default="",
                   help="ledger jsonl 路径（也可放在子命令之前）")


def main() -> int:
    ap = argparse.ArgumentParser(description="claim ledger — 交叉质证机械件")
    ap.add_argument("--ledger", default="", help="ledger jsonl 路径")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("record")
    _add_ledger_arg(p)
    p.add_argument("--key", required=True)
    p.add_argument("--value", required=True)
    p.add_argument("--source", default="")
    p.add_argument("--agent", default="unknown")
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("check")
    _add_ledger_arg(p)
    p.add_argument("--hide-single", action="store_true")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("status")
    _add_ledger_arg(p)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("packet")
    _add_ledger_arg(p)
    p.add_argument("--out", default="")
    p.add_argument("--title", default="")
    p.set_defaults(func=cmd_packet)

    a = ap.parse_args()
    a.ledger = (a.ledger or getattr(a, "ledger_sub", "") or "").strip()
    if not a.ledger:
        ap.error("缺少 --ledger（放在子命令前或后都可以）")
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main())
