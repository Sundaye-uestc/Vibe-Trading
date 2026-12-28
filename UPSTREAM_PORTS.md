# Vibe-Trading 上游功能移植

本分支保留个人版的对话、模型配置、HiThink 数据接入、经典智能体团队和 ClickHouse 模拟交易。本轮对照 [HKUDS/Vibe-Trading v0.1.21](https://github.com/HKUDS/Vibe-Trading/tree/v0.1.21) 移入研究工作流、策略回测、持仓分析和自动化功能。上游基线为 `8f0b16649b0f65b907e56e75d557acc45e01443b`。安装包仍使用个人版的版本号。

## 从一次研究开始

1. 在[研究台](http://127.0.0.1:5899/desk)查看团队分工、数据需求和预算。选择模板后可直接预览，复制到自己的流程后才能编辑。只有提交运行才会调用已配置的模型。
2. 在[研究课题](http://127.0.0.1:5899/projects)创建课题。在聊天输入框上方关联该课题，或从报告页点击“归入课题”。手动关联会固定目标，切换前先等当前会话和排队消息处理完毕。
3. 在 [Alpha 因子库](http://127.0.0.1:5899/alpha-zoo)选择因子，展开组合构建器，填写标的、历史日期、调仓周期和成交成本。使用本地行情时，先在 data-bridge 配置所需标的的 CSV。
4. 运行完成后，在[报告库](http://127.0.0.1:5899/reports)查看净值、成交、未成交原因和回撤。进入[研究实验室](http://127.0.0.1:5899/research-lab)复用已保存的输入，对比成本情景、样本外表现或重放记录。若输入或报告内容被替换，旧链接会拒绝读取。刷新报告列表并核对新版本后再归档。

## 两个模拟入口

| 功能 | 原模拟交易 | 策略模拟 |
| --- | --- | --- |
| 页面 | [模拟交易](http://127.0.0.1:5899/paper-trading) | [策略模拟](http://127.0.0.1:5899/paper-ledger) |
| 账户接口 | `/api/paper-accounts` | `/api/paper-ledger/accounts` |
| 命令行 | `vibe-trading paper` | `vibe-trading paper-ledger` |
| 用途 | 继续管理现有账户、维护 A 股 ClickHouse 数据和推进日线结算 | 从版本固定的回测跟踪策略，查看模拟成交、持仓及影子对照 |
| 默认数据位置 | `paper-trading/accounts.db` | `paper/paper.db` |

两个目录均相对运行时根目录，通常为 `~/.vibe-trading/`。两个账户接口独立，系统不会把原账本自动转为策略模拟账本。旧 `paper_trade_step` 与 `paper_trade_reconcile` 仍可使用。需要模拟 5 分钟撮合时使用 `paper_trade` 的 `simulate` 操作，并提供相应的分钟数据和交易日历。

## 自动化和数据权限

- [自动化中心](http://127.0.0.1:5899/scheduled)提供任务收件箱、事件规则、跟踪状态和定时研究。收件箱执行器需要单独启动。排队状态只表示任务已保存。
- 定时调度和自动模拟结算默认关闭。调度需要 `VIBE_TRADING_ENABLE_SCHEDULER=1`。自动模拟结算还需要开启 `VIBE_TRADING_PAPER_AUTO_SETTLE=1` 并核对账户的跟踪状态。修改环境配置后重启服务。历史 JSON 任务首次导入时暂停，恢复前核对时间、关联课题和投递目标。
- 在[消息渠道](http://127.0.0.1:5899/settings#channels)配置投递渠道，在[任务通知](http://127.0.0.1:5899/settings#notifications)管理通知目标、规则和投递记录。macOS 本机分析完成提示仍由通用设置控制。测试投递会向所选目标发送消息。
- [行情数据](http://127.0.0.1:5899/settings#data)保留 HiThink 与 Tushare，新增历史行情管理和聚源可选功能。聚源需要单独配置凭据并逐项勾选。行情服务仅在显式指定 `source="gildata"` 时使用。行情网关区分原始价格与复权价格，不能用缺失行或未知口径补作结算价。
- 经典记忆继续使用 `memory/`。带版本研究笔记、投资假设与复盘记录使用 `research-memory/`，不改写经典记忆索引。投资假设的跟踪期限为 1、3、6 个月。
- 所有新模拟入口都只作用于本地模拟账户。已有券商连接的实盘权限仍需单独配置。MT5 账户或标的与授权记录不符时，操作会被拒绝。

## 本地核对

在项目根目录运行 `bash scripts/dev status` 查看前后端。使用已激活的 Python 环境执行以下只读命令可检查本地可用性和结果。

```sh
vibe-trading setup-status
vibe-trading desk list
vibe-trading project list
vibe-trading reports --limit 10
vibe-trading inbox status
vibe-trading automation status
```

回测报告和模拟结算有不同的数据要求。历史回测能够运行，并不代表未来交易日已有可用于结算的原始行情。若返回等待行情，先检查交易日历、时区、停牌及数据源的价格口径。
