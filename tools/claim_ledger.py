#!/usr/bin/env python3
"""Claim ledger — 交叉质证的机械部分（并行取源 → 独立复核 → 汇总）。

三件事：
  record  记录一条 claim（key / value / source / agent）
  check   同一 key 上多个 agent 给出不同 value → 冲突清单
  packet  生成给「独立复核代理」的提示词包 —— 只给结论+出处，不给推理过程

设计要点（为什么 packet 不含过程）：
  复核代理若看到原代理的推理链，会被锚定，只能替对方背书；
  只给结论与原始出处，复核代理必须自己回源核对，才能发现抄错一位小数。

用法：
  claim_ledger.py record --ledger L.jsonl --key "系统效率" --value "23.2%" \
      --source "./data/datasheet.pdf p.2" --agent A
  claim_ledger.py check  --ledger L.jsonl
  claim_ledger.py packet --ledger L.jsonl --out review_prompt.md [--title "..."]
  claim_ledger.py status --ledger L.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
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


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def _load(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _append(path: str, row: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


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
    rows = _load(a.ledger)
    if not rows:
        print(f"ledger 空：{a.ledger}")
        return 0
    by_key: "OrderedDict[str, list[dict]]" = OrderedDict()
    for r in rows:
        by_key.setdefault(r["key"], []).append(r)
    conflicts, no_source, single = [], [], []
    for key, items in by_key.items():
        vals = OrderedDict()
        for it in items:
            vals.setdefault(it["value"], []).append(it)
        if len(vals) > 1:
            conflicts.append((key, vals))
        elif len(items) == 1:
            single.append(key)
        if all(not it["source"] for it in items):
            no_source.append(key)
    print(f"claims={len(rows)}  keys={len(by_key)}")
    if conflicts:
        print(f"\n!! 冲突 {len(conflicts)} 处（必须回源裁决，不能取平均/先到先得）：")
        for key, vals in conflicts:
            print(f"  [{key}]")
            for v, items in vals.items():
                agents = ",".join(sorted({i['agent'] for i in items}))
                src = items[0].get("source") or "(无出处)"
                print(f"     - {v}   [{agents}]  出处: {src}")
    if no_source:
        print(f"\n! 全部缺少出处的 key {len(no_source)}: {', '.join(no_source)}")
    if single and not a.hide_single:
        print(f"\n(单源未交叉的 key {len(single)}): {', '.join(single)}")
    return 1 if conflicts else 0


def cmd_status(a) -> int:
    rows = _load(a.ledger)
    by_key: "OrderedDict[str, list[dict]]" = OrderedDict()
    for r in rows:
        by_key.setdefault(r["key"], []).append(r)
    cross = sum(1 for items in by_key.values() if len({i['agent'] for i in items}) > 1)
    print(f"ledger: {a.ledger}")
    print(f"claims={len(rows)}  keys={len(by_key)}  已交叉的 key={cross}")
    for key, items in by_key.items():
        agents = ",".join(sorted({i['agent'] for i in items}))
        print(f"  - {key}: {len(items)} 条 [{agents}]")
    return 0


def cmd_packet(a) -> int:
    rows = _load(a.ledger)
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
    else:
        print(text)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="claim ledger — 交叉质证机械件")
    ap.add_argument("--ledger", required=True, help="ledger jsonl 路径")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("record")
    p.add_argument("--key", required=True)
    p.add_argument("--value", required=True)
    p.add_argument("--source", default="")
    p.add_argument("--agent", default="unknown")
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("check")
    p.add_argument("--hide-single", action="store_true")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("status")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("packet")
    p.add_argument("--out", default="")
    p.add_argument("--title", default="")
    p.set_defaults(func=cmd_packet)

    a = ap.parse_args()
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main())
