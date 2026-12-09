# Hermes Ops Kit

给「长期跑在你自己电脑上的 AI 助手」用的三件运维小工具 —— 不依赖任何云服务，只读本地状态库。

Three small tools for running an AI agent as a long-lived operations assistant on your own machine.
No cloud dependency; everything reads local state read-only.

> 这个仓库只放**方法论与工具**，不含任何业务数据、客户资料或凭据。

## 为什么有这三件

长期用 AI 干活，出问题的地方往往不是「模型不够聪明」，而是这三件事：

| 症状 | 后果 | 这里的对策 |
|---|---|---|
| 数字和口径靠印象复述 | 报价、参数、日期写错一位，没人发现 | `claim_ledger.py` 把每条数字连同出处记账，同 key 不同值直接报冲突 |
| 用户说「不对」，你当场改了，下次冷启动又按老做法来 | 同一个错误被纠正五遍 | `correction_router.py` 把纠正写成结构化条目，追加进该技能的修订史 |
| 派了长任务就等它自己回来 | 中途卡死、假装完成、交付物其实没落盘 | `progress_snapshot.py` 从工具调用记录里抽出**真实落盘路径**，不采信模型自述 |

三件工具分别对应三条规矩，文档在 `docs/`：

1. [数字与口径必须交叉质证](docs/01-three-rules.md#1-数字与口径类结论必须交叉质证) —— `tools/claim_ledger.py`
2. [用户纠正必须当场落库](docs/01-three-rules.md#2-用户纠正必须当场落库) —— `tools/correction_router.py`
3. [后台长任务主动给进度快照](docs/01-three-rules.md#3-后台长任务主动给进度快照) —— `tools/progress_snapshot.py`

配套的[授权三档](docs/02-authority-tiers.md)（直接做 / 做后报 / 先问）和[纠正四元组 q·r·e·o](docs/03-correction-loop.md) 是这套东西的底层约定。

## 环境

- Python 3.9+（只用标准库，无第三方依赖）
- 默认读 `%LOCALAPPDATA%\hermes`（Windows）或 `$HERMES_HOME` 指向的目录
- 时区默认本机，可用环境变量 `OPS_TZ_OFFSET`（小时，如 `8`）覆盖

```bash
git clone https://github.com/pjyayl/hermes-ops-kit.git
cd hermes-ops-kit
python tests/smoke_test.py          # 三个工具各跑一遍，应全绿
```

## 1. claim_ledger.py —— 数字记账与冲突检测

```bash
# 两个来源各自取证，记进同一个 key（--ledger 放在子命令前或后都接受）
python tools/claim_ledger.py --ledger claims.jsonl record \
    --key "系统效率" --value "23.2%" --source "datasheet.pdf p.4" --agent A
python tools/claim_ledger.py --ledger claims.jsonl record \
    --key "系统效率" --value "23.4%" --source "quote.xlsx 行12" --agent B

python tools/claim_ledger.py --ledger claims.jsonl check      # 冲突退出码 1，坏行退出码 2
python tools/claim_ledger.py --ledger claims.jsonl packet --out review.md
```

`check` 遇到同 key 不同值只报冲突、**不裁决**——回源裁决是人的事，取平均或先到先得都会把错误固化。  
`check` 的坏行（JSON 坏了、缺 `key`/`value`）不再静默跳过：逐行报行号、转存到 `claims.jsonl.rejected`、退出码 2。少了一条就不该报"无冲突"。  
`23.2%` 与 `23.20%` 这类只差写法的值归入"疑似同一值"，不和真冲突混排；缺出处的 claim 逐条列出（不是同 key 全缺才报）。
`packet` 生成给独立复核代理的提示词：**只给结论和出处，不给推理过程**。看过原推理的复核者会被锚定，只会替对方背书；只给结论，它才必须自己打开原件逐位比对小数点和单位。

## 2. correction_router.py —— 纠正落库

```bash
# 扫最近的用户纠正（读本地会话库，只读）
python tools/correction_router.py scan --since-hours 24

# 把一条纠正写进目标技能的修订史，并可选直接打补丁
python tools/correction_router.py log --skill my-skill \
    --q "把 X 说成了 Y" --r "改为先查 Z 再答" --e "用户 2026-01-01 指出" --o ACCEPT
```

落库格式是四元组：`q` 诊断（错在哪）、`r` 修订（改成什么）、`e` 证据（谁在什么时候说的）、`o` 结果（采纳/驳回/仅本轮）。问题、修订、证据分开放，是为了三个月后能只看 `q` 就判断这条还成不成立。

**先打补丁、成功后才写记录**：顺序反了，补丁失败时会留下一条"其实没改"的假记录。

## 3. progress_snapshot.py —— 后台任务快照

```bash
python tools/progress_snapshot.py --hours 6
python tools/progress_snapshot.py --hours 24 --out snapshot.md
```

输出每个后台批次的状态、耗时、子代理数量，以及**从 `tool_calls` 里抽出的写文件路径**——模型自述"已生成三份报告"不算数，只有调用记录里的路径才算交付物。临时件按目录识别（`scratch`/`temp`/`tmp` 内），不按后缀——按 `.json`/`.csv` 一刀切会把真实数据产物丢掉。工具名可配置：`OPS_DELIVER_TOOLS="write_file,patch"`。

报错计数剔除了 `"error": null` 这类正常返回，否则成功结果也会被算成失败。

## 适用范围与不适用

**适用**：Hermes Agent（本项目按它的 `state.db` / `kanban.db` schema 写的）；任何把工具调用记录存进 SQLite 的 agent 框架，改一下查询就能用。  
**不适用**：ChatGPT / Claude 网页版这类拿不到本地会话库的形态 —— 这三件工具的数据源全在本地。  
**不含**：模型接入、提示词模板、技能库内容。那些东西和具体业务强绑定，不适合公开。

## 设计取舍

- **只读打开数据库**：一律 `sqlite3.connect(f"file:{path}?mode=ro", uri=True)`。抢锁会和正在跑的 agent 打架，宁可读不到也不要写坏。
- **不猜、不补**：读不到库就明说"读不到"，不用空表冒充"没有任务"。
- **冲突不自动裁决**：工具只负责把矛盾摆到桌面上。
- **退出码有意义**：`check` 有冲突返回 1、有坏行返回 2（数据不完整时"无冲突"不可信），可直接接进 CI 或 pre-commit。

## License

MIT
