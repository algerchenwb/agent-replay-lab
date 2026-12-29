# Agent Replay Lab

**工具成功了，Agent 却没收到结果。重启时，应该重试吗？**

本实验模拟一个排队积压告警。模型计划创建工单，人批准后，工具将工单写入独立数据库。此时强制终止进程，不让 Agent 写入结果。重启后检查真实工单数，而不是相信 Agent 自述。

## 30 秒复现

在项目根目录执行，推荐 Python 3.12（含 SQLite），无第三方依赖、网络请求、API Key 或业务数据。Windows 可用 `py -3.12` 替代 `python3`。

```sh
python3 -m replay_lab demo
python3 -m unittest discover -v
```

演示用临时目录，自动模拟批准；每一步都启动新解释器。预期：

```text
init     pending    calls=0 tickets=0
approve  ready      calls=0 tickets=0
CRASH after-commit (exit 86); starting fresh process
status   in_flight  calls=1 tickets=1
run      done       calls=2 tickets=1
replay   done       fixture matched; no tool calls
```

两次调用只产生一张工单。相同请求键的去重发生在工具端，不依赖 Agent 猜测上次是否成功。

## 手动走一次

以下命令按行执行，非零退出码是实验的一部分。默认保存到当前目录的 `.lab/`。需要新实验时，每条命令都在子命令前加同一个参数，如 `python3 -m replay_lab --state .lab/case2 init --unsafe`。

```sh
python3 -m replay_lab init
python3 -m replay_lab run                    # 退出 3：未批准，不发请求
python3 -m replay_lab status                 # 查看计划和动作键
python3 -m replay_lab approve                # 仅批准，不执行
python3 -m replay_lab run --crash after-commit  # 退出 86
python3 -m replay_lab status                 # 此时工单已存在，但事件里没有 result
python3 -m replay_lab run                    # 恢复，再执行也不会增加工单
python3 -m replay_lab record > snapshot.json
python3 -m replay_lab replay --fixture snapshot.json
```

最后两行使用 Bash 或其他 UTF-8 重定向环境。也可以直接执行 `python3 -m replay_lab replay` 对照内置样本。修改 snapshot.json 的 ticket_id 后回放将以 2 退出，可作为回归测试。

| 故障注入命令 | 最后持久化事件 | 下次 run |
| --- | --- | --- |
| approve --crash after-approval | approve | 无需重新批准，首次调用 |
| run --crash before-call | approve（首次执行） | 尚未写 dispatch，可调用 |
| run --crash after-dispatch | dispatch，但没有发出请求 | 有幂等键可重试；无幂等键仍暂停 |
| run --crash after-commit | dispatch | 复用同一键，返回原工单 |
| 同上，但用 init --unsafe 初始化 | dispatch | 进入 uncertain，退出 4；再次 run 仍不重试 |

## 持久化设计

- **worker.db**：SQLite 写锁跨进程串行化同一目录的命令。锁所在的数据库与事件数据库分开，因此持锁期间仍可提交检查点。进程退出后系统释放锁，不能靠删锁文件恢复。
- **events.db**：按序追加 plan → approve → dispatch → result。每条事件独立提交，状态通过重放推导。连续序号与 SHA-256 链会发现中间的事件丢失或负载被修改；这不是签名，也不能检测可重新计算哈希的攻击者或任意尾部截断。首次计划固定随机操作键，审批和每次请求都绑定该键。
- **tickets.db**：工单表的唯一键约束与调用审计在同一个工具事务里提交。关闭幂等能力时键为 NULL，不依赖唯一约束。状态命令可查看两侧的计数，但恢复逻辑不根据计数猜测成功。
- **不确定窗口**：dispatch 先于工具执行落盘，因此写完 dispatch、尚未请求时崩溃也可能进入人工核对。这是有意的保守取舍。uncertain 禁止自动重发，必须明确人工核对或放弃。
- **回放**：sample.json 是合成的模型工具选择及预期响应。init 从中读取计划，工具响应来自实际 SQLite 事务；record 导出计划与响应。replay 只读本地事件，校验转换、审批、键及与样本的一致性，无需下游在线。它不评估模型推理质量。

## 边界与扩展

每目录一个动作、支持同机多个进程竞争（锁串行化，不支持跨主机），仅适用于有可靠 SQLite 文件锁的本地磁盘；不是多租户审批系统，也不防本地日志篡改。示例用显式 CLI 审批代替身份鉴权。未接真实 LLM、MCP 或 HTTP；不承诺任意外部系统的 exactly-once。下一步可将 create_ticket 替换为具有明确幂等契约的远程适配器，并复用 tests/test_cli.py 的故障矩阵。分布式工作进程还需要支持租约、过期处理及防止陈旧执行者继续写入。旧版实验数据库没有哈希列，请为本版选择新的 --state 目录，不要复用旧数据库。

## 十项扩展：从故障复现到人工处置

| 能力 | 入口与验证 |
|---|---|
| 1. 版本化模型快照 | `init --fixture file.json`：接受可选的 `schema_version: 1`，旧文件等同 v1；未知版本在建账前拒绝。 |
| 2. 拒绝审批 | `reject --reason "Duplicate request"`：记录原因，阻止后来运行或批准触发调用。 |
| 3. 持久尝试预算 | `init --max-attempts 2`：重启不重置预算，耗尽后暂停；预算计入 dispatch，即使不确定请求是否真正发出。旧版默认不限制。 |
| 4. 可注入超时 | `run --timeout before-tool` 或 `after-tool`：模拟没有可依赖的响应（退出 5），前者不写工单，后者先提交工单。不是实际网络超时计时器。 |
| 5. 人工裁决 | `resolve --ticket-id 1 --reason "Checked ticket"` 或 `resolve --abandon --reason "Not safe"`：只处理 uncertain，不发新请求。确认检查模拟数据库的 ID 和标题，仍由人工负责确认归属。 |
| 6. 只读预演 | `preview`：判断下一次无故障 run 会不会发请求；不修改状态、不访问工具数据库。 |
| 7. 快照比较 | `diff previous.json next.json`：报告模型计划/工具响应实际差异，差异退出 7。 |
| 8. 可移植审计轨迹 | `trace > trace.json`，随后可在无数据库目录运行 `verify-trace trace.json`：校验状态机、摘要和末尾状态；不是外部签名。 |
| 9. 故障矩阵 | `matrix`：独立运行六个场景，检查审批、崩溃、重试、超时、真实副作用计数。 |
| 10. 聚合报告 | `matrix --summary`：JSON 输出通过数、调用和工单计数及逐场景断言，断言失败退出 6，适合 CI。 |

手动试一下最危险的组合：先在新目录使用 `init --unsafe`，
随后 `approve`、`run --timeout after-tool`、`run`。此时 `status`
会显示已写入 1 张工单但状态不确定；使用 `resolve --ticket-id 1 --reason "已人工检查"`
关闭事件，无需重发。所有命令应共用同一个 `--state`。拒绝或放弃后的 run 退出 8。

## 模型 + 只读 MCP：记录真实交互，离线复跑

这条调查链和前面的工单故障实验独立，不建立工单。默认假模型，不联网、不需要密钥：

```sh
python3 -m replay_lab.investigate record queue --out investigation.json
python3 -m replay_lab.investigate replay investigation.json
```

运行时启动本地 MCP stdio 子进程，完成 initialize、initialized、tools/list、tools/call。只允许 read_metric 读取选定的 queue 或 worker 合成指标，不允许网络 MCP 地址、挂载目录、通用命令或写工具。每轮最多四次工具调用；本地子进程有 3 秒限制。

可选真实 OpenAI Chat Completions：先在本地环境设置 `OPENAI_API_KEY` 与 `OPENAI_MODEL`（选择支持 Chat Completions 严格工具调用的 API 模型），再运行：

```sh
python3 -m replay_lab.investigate record queue --provider openai --out live-investigation.json
```

仅这一显式路径联网且可能产生费用；固定官方 API 地址、不跟随跳转、不自动重试。HTTP 套接字超时 10 秒，不是全流程硬截止时间。模型参数、输出及工具结果记录在轨迹内，不含密钥；真实模型文本仍应在分享前检查。API 模型设置仅用于作品运行，不代表开发代理的模型。

回放不重新生成答案：编排器重新计算每个模型/工具请求并与轨迹逐一比对，从记录中读回响应。请求漂移、漏读、尾部多余交互或摘要不符都报错；摘要不是签名。一次请求获得最终结果后才写出轨迹，不支持恢复被中断的调查。协议采用 [MCP 2025-06-18 stdio](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports)，API 用 [Chat Completions](https://platform.openai.com/docs/api-reference/chat/create)。测试覆盖本地 MCP 子进程与模拟 HTTP 的 API 请求/响应契约，不调用付费 API。

Support the creator: [Railcheck Lab on Afdian](https://afdian.com/a/railcheck-lab)
