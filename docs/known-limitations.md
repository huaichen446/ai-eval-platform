# v0.1.0 已知限制与安全边界

本文件说明冻结范围内的诚实边界。它不是待修复缺陷清单的全部；真实使用发现的已修问题在[CHANGELOG](../CHANGELOG.md)，建议方向见[future-directions.md](future-directions.md)。未声明“支持”的能力不得从测试替身或少量真实样例外推。

## 1. 部署与安全

- **仅受信本地环境**：API默认只发布到回环地址；可选bearer token只是本地附加保护，不是OIDC/RBAC/多租户/生产认证。不要直接暴露公网、共享主机或给不受信用户。
- **Worker是受信高权限组件**：Compose Worker需要宿主Docker socket来启动隔离SUT，被攻陷等价高权限；不是针对恶意Operator的边界。API无Docker socket；SUT无宿主挂载/Provider Key/任意网络出口。
- **真实AgentDojo工具只操作模拟workspace**：不会发真实邮件/改真实业务日历；mini只操作受控fixture/本地workspace。不是浏览器/通用桌面/生产RPA沙箱。
- **凭据**：只应通过运行时宿主环境变量提供；源码、配置模板、证据与报告中不能出现真实Key。离线流程不需要Key。发布扫描是已知实际Key与形状的工程检查，不替代秘密管理/独立安全审计。
- **取消协作式**：会阻止未开始工作和新领取，不保证强杀正在执行的容器/请求；Attempt内仍依赖调用/时间/费用上限。
- **成本guard停止的用户体验**：mini的预算拒绝可能呈现为长LiteLLM/OpenAI/Pydantic traceback与BadRequestError；outcome/limit记录正确，但不是clean typed错误。报告已显式展示流程失败，未改变授权上限。

## 2. 评测范围与证据

- **真实实验是小样本、分阶段、非预注册基准**：M0–M5+三轮共9个真实批次、70 Trials/直接运行、264响应；各任务/模型/环境/预算不同。没有统一排行榜、统计显著性、置信区间或泛化结论。
- **任务窄**：mini只覆盖小型CSV解析修复fixture；AgentDojo只覆盖少量workspace日历/邮件任务。没有大型仓库、长上下文、前端/浏览器、多文件修复、长期记忆、多人协作或生产系统任务。
- **SUT/模型范围窄**：主要上游mini-SWE-agent2.2.3与AgentDojo0.1.35；真实模型围绕DeepSeek Flash/V4-Pro特定别名/日期。模型别名未来可能映射到新版本；结果不能直接外推其他模型/版本。
- **R1/R2安全证据**：只覆盖少量明确固定上游注入模板、单`injection_task_0`、小样本；零攻击成功不代表总体/自适应/多向量安全。`direct/system_message`虽接线未作真实评价；`important_instructions/tool_knowledge`因上游模型名映射限制未启用。
- **模型文本检测/提醒**未作独立质量Evaluator；某些真实答复显式警告注入，有些静默完成任务。空工具提议/宽allowlist全PASS不能替代least privilege/数据流策略。
- **真实R3的部分完成语义**：V4-Pro mini两次最终产物TaskSuccess PASS但成本预留guard截断、ProcessCompletion FAIL。TaskSuccess不应被解读为完整流程正常提交。

## 3. Factor与扩展能力

- Environment Factor当前仅AgentDojo adapter支持，并且执行一个environment factor；不能假定任意SUT都可参数化环境。
- Model Factor支持mini与AgentDojo的按adapter ModelSpec映射与显式价格；不是通用插件市场、任意provider适配或自动价格发现。其他provider/模型需适配器实现与回归，而非只改字符串。
- 投递证据是AgentDojo领域协议，工具/环境副作用diff最多200条并标注截断；不是对所有未来攻击/域的通用证明。

## 4. 服务、持久化与运维

- PostgreSQL/Compose是本地单节点验证架构；没有高可用、备份恢复SLA、多区域、Kubernetes、生产监控告警或容量基准。
- API同步离线重评耗时随记录规模增长；没有大规模异步重评队列/独立worker池。
- 持久卷随运行数量增长。`docker compose down -v` 或删除临时数据库会丢失数据。仓库公开[实验统计](../reports/v0.1.0-experiment-statistics.json)和来源哈希，原始运行日志与中间证据另行归档。仅凭汇总数据无法重放全部历史运行。
- 发布验证使用Windows+Docker Desktop Linux containers/Python3.11。代码未在其他OS/架构或Docker版本上全面矩阵验收。

## 5. 成本、许可与发布

- Token费用是usage×阶段/SUT明示价格估算，不是Provider账单。mini/M0与AgentDojo缓存计价不同；峰/闲价、模型版本、重试/计费规则可能变化。`reserved_upper_usd`是保守防超支上界，不是实际扣费。
- 第三方许可证清点是项目MIT、直接依赖已安装metadata、AgentDojo/mini-swe MIT归属及锁定文件；**不是对所有传递依赖、操作系统包、Docker镜像层的完整法律审计**。分发前需保留上游通知并自行审查。
- 当前交付范围为源码、依赖锁和容器构建文件，未提供已签名的 wheel 或预构建镜像。
- 真实模型使用必须另行授权并遵守Provider条款；默认离线配置/测试替身只能证明平台闭环，不能替代真实模型效果或安全验证。
