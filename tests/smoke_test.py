#!/usr/bin/env python3
"""三个工具的最小自检：不联网、不碰真实状态库，全在临时目录里跑。

覆盖的是「工具该有的行为」，不是「工具能跑起来」：
  - claim_ledger  同 key 不同值必须报冲突且退出码 1；packet 不含推理链
  - correction_router  落库写出 q/r/e/o；补丁 old_string 不唯一时必须拒改
  - progress_snapshot  没有状态库时给明确提示，不能崩
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOOLS = os.path.join(ROOT, "tools")
PY = sys.executable

results: list[tuple[bool, str]] = []


def run(script: str, *args: str, home: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["HERMES_HOME"] = home
    env["OPS_TZ_OFFSET"] = "8"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [PY, os.path.join(TOOLS, script), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
    )


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append((cond, name))
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  <- {detail[:300]}"))


def test_claim_ledger(tmp: str) -> None:
    ledger = os.path.join(tmp, "claims.jsonl")
    for key, val, src, agent in [
        ("系统效率", "23.2%", "datasheet p.4", "A"),
        ("系统效率", "23.4%", "quote 行12", "B"),
        ("质保年限", "12 年", "datasheet p.1", "A"),
        ("质保年限", "12 年", "quote 行3", "B"),
    ]:
        r = run("claim_ledger.py", "--ledger", ledger, "record",
                "--key", key, "--value", val, "--source", src, "--agent", agent, home=tmp)
        check(f"record {key}={val}", r.returncode == 0, r.stderr)

    r = run("claim_ledger.py", "--ledger", ledger, "check", home=tmp)
    check("同 key 不同值 -> 退出码 1", r.returncode == 1, f"rc={r.returncode} {r.stdout}")
    check("冲突被列出", "系统效率" in r.stdout and "23.2%" in r.stdout and "23.4%" in r.stdout, r.stdout)
    check("一致项不报冲突", "质保年限" not in r.stdout.split("冲突", 1)[-1], r.stdout)

    review = os.path.join(tmp, "review.md")
    r = run("claim_ledger.py", "--ledger", ledger, "packet", "--out", review, home=tmp)
    body = open(review, encoding="utf-8").read() if os.path.exists(review) else ""
    check("packet 写出文件", r.returncode == 0 and os.path.exists(review), r.stderr)
    check("packet 含出处列", "datasheet p.4" in body and "quote 行12" in body, body[:200])
    check("packet 不含推理链", "因为" not in body and "推导" not in body, body[:200])

    r = run("claim_ledger.py", "--ledger", os.path.join(tmp, "nope.jsonl"), "check", home=tmp)
    check("ledger 不存在时不崩", r.returncode == 0 and "空" in r.stdout, r.stdout)


def test_correction_router(tmp: str) -> None:
    skill_dir = os.path.join(tmp, "skills", "demo-skill")
    os.makedirs(skill_dir, exist_ok=True)
    skill_file = os.path.join(skill_dir, "SKILL.md")
    with open(skill_file, "w", encoding="utf-8") as fh:
        fh.write("# demo\n\n- 旧判据：按印象复述数字\n")

    r = run("correction_router.py", "log", "--skill", "demo-skill",
            "--q", "数字按印象复述", "--r", "先记账再答", "--e", "用户指出", "--o", "ACCEPT", home=tmp)
    evo = os.path.join(skill_dir, "EVOLUTION.md")
    body = open(evo, encoding="utf-8").read() if os.path.exists(evo) else ""
    check("log 写出 EVOLUTION.md", r.returncode == 0 and os.path.exists(evo), r.stderr)
    check("四元组齐全", all(k in body for k in ["q（诊断）", "r（修订）", "e（证据）", "o（结果）"]), body)

    old = os.path.join(tmp, "old.txt")
    new = os.path.join(tmp, "new.txt")
    open(old, "w", encoding="utf-8").write("旧判据：按印象复述数字")
    open(new, "w", encoding="utf-8").write("新判据：先记账")
    r = run("correction_router.py", "log", "--skill", "demo-skill", "--q", "q2", "--r", "r2",
            "--patch-file", old, "--new-file", new, home=tmp)
    check("补丁生效", r.returncode == 0 and "先记账" in open(skill_file, encoding="utf-8").read(), r.stderr)

    # old_string 在文中出现两次 -> 必须拒改
    with open(skill_file, "w", encoding="utf-8") as fh:
        fh.write("重复行\n重复行\n")
    open(old, "w", encoding="utf-8").write("重复行")
    r = run("correction_router.py", "log", "--skill", "demo-skill", "--q", "q3", "--r", "r3",
            "--patch-file", old, "--new-file", new, home=tmp)
    check("不唯一的 old_string 被拒", r.returncode == 3, f"rc={r.returncode} {r.stdout}")

    r = run("correction_router.py", "log", "--skill", "no-such-skill", "--q", "x", "--r", "y", home=tmp)
    check("技能不存在时明确报错", r.returncode == 2 and "找不到" in (r.stderr + r.stdout), r.stdout + r.stderr)


def test_progress_snapshot(tmp: str) -> None:
    r = run("progress_snapshot.py", "--hours", "6", home=os.path.join(tmp, "empty-home"))
    out = r.stdout + r.stderr
    check("无状态库时不崩", r.returncode == 0, out)
    check("无状态库时给出提示", "读不到" in out, out)
    check("没有假装成空任务列表", "窗口内无后台" not in out, out)


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        test_claim_ledger(tmp)
        test_correction_router(tmp)
        test_progress_snapshot(tmp)
    ok = sum(1 for c, _ in results if c)
    bad = [(n, c) for c, n in results if not c]
    print(f"\n合计 通过={ok} 失败={len(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
