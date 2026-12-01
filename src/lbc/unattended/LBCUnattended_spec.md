# LBC-Unattended 技术规格

适用范围为 `src/lbc/unattended/` 及其与 LBC 现有模块的接口。边界见 [LBC-Unattended 设计原则](LBCUnattended_principles.md)，跨 LBC/LBS 的交付契约见 [无人值守技术规格](../../../docs/operations/unattended-spec.md)。下列参数与接口以当前源码为基线。

## 源码与运行入口

| 实现 | 职责 |
| --- | --- |
| [supervisor.py](supervisor.py) | Guardian 管理 Web 工作进程、定时探测、工作进程代次门禁和更新交接。 |
| [core_recovery.py](core_recovery.py) | Web 工作进程内的恢复线程处理 Core 退出和可确认归属的无响应进程。 |
| [lifeline.py](lifeline.py) | Lifeline 检查 Guardian 的当前进展，处理退出、挂起及更新交接。 |
| [control_health.py](control_health.py) | 记录 LBS 控制链路、认证后心跳、错误分类及恢复时间线。 |
| [module_maintenance.py](module_maintenance.py) | 维护独立 SSH、Tunnel 和文件工作进程，并在交接确认后清理可回收产物。 |
| [SSHEx 更新收件箱](../update/update_inbox.py) | 根据安装启用项扫描签名收件箱，向更新器或固定的 LBC 维护入口提交已授权请求。 |
| [service_runtime.py](service_runtime.py) | 在服务模式下验证实例路径，执行启停与恢复，并衔接现有安装迁移流程。 |
| [host_maintenance.py](host_maintenance.py) | 验证已签名的维护请求并调度已安装的固定任务。 |
| [ClientService.cs](ClientService.cs) | Windows 服务宿主。安装器编译为 `LbcService.exe`，由其监督服务工作进程并检查 Lifeline 进展。 |

Python 运行包为 `lbc.unattended`。整包继续带上该子包及现有兼容导入入口。运行监控与开机启动分别配置。服务运行入口保留 `lbc.service_runtime` 兼容路径，授权维护保留 `lbc.host_maintenance` 兼容路径。

## 故障判定与恢复

| 层级 | 判定及处置 |
| --- | --- |
| LBS 主控制链路 | 连接器负责 DNS、TLS、握手、心跳及网络异常的重连。等待审批按 `pending-approval` 记录并退避。仅当 `control_health.current=true` 且 `state=healthy` 时，LBC 侧才确认当前代次控制连接就绪。正式验收另从 LBS 核对目标 UID。 |
| Core | 恢复线程约每 250 毫秒检查一次。需要有效注册信息及 Web、连接运行意图。初次启动后的自动恢复受监控开关控制。发现退出或明确无响应，取得操作锁后复查。无响应进程须与持有的进程句柄及当前 PID 匹配。恢复仅启动或替换该 Core。 |
| Web 工作进程 | Guardian 通过本机命名管道或回环 HTTP 发起认证探测，单次传输超时设为 2 秒，核对 `lbc-web/v1` 和预期进程。启动等待窗口为 15 秒。运行中连续 3 次周期性失败或子进程退出进入恢复判定。先尝试正常停止，再按最新意图使用本方持有的进程组或 Windows Job 清理。 |
| Guardian | Lifeline 检查 PID、所有者代次和单调时钟进展。正常阶段 45 秒无进展视为超时，已确认属于当前代次的更新阶段使用 240 秒。更新交接请求只匹配当前 Lifeline 代次。 |
| Windows 服务宿主 | 服务模式下检查当前 Lifeline 的心跳。签名热更新或回退后，宿主确认接替进程属于本服务的 Windows Job、运行映像属于当前版本，且心跳属于该进程，再继续监督。满足恢复条件且启用自动恢复时，宿主退出，由 Windows 服务控制管理器重启该服务。 |
| 可选组件 | 通过各自的监督入口处理失败。独立组件首轮维护完成时发布 `components_ready`，具体组件是否就绪看各自状态。内置 SSH 监听失败独立退避，保持控制连接可用。 |

Core 预算为滚动 600 秒内最多 5 次尝试，初次由恢复线程发起的启动也计入。执行前将时间写入 `core-recovery.json`。预算满后等最早一条释放配额。系统时钟回拨时重锚未来时间戳，进程内用单调时钟计时。Guardian 和 Lifeline 各自的进程内启动预算为每 600 秒最多 5 次，包含首次启动。监控关闭时仍可首次启动，已经启动过的子进程退出后保持停止，直到重新启用监控或主动发起新的启动。

## 操作意图与运维接口

| 项目 | 契约 |
| --- | --- |
| 本机状态 | `lbc watchdog-status` 直接查询指定实例的守护快照。已认证客户端可通过 `GET /api/watchdog` 或 MCP `lbc_watchdog_status` 查询。综合状态 `GET /api/status` 提供 `watchdog`、可用时的 `core_recovery` 和 `control_health`。 |
| 设置监控 | `lbc watchdog-config --enabled true --interval 10`、`POST /api/watchdog` 或 MCP `lbc_watchdog_config`。API 和 MCP 接收布尔值 `enabled` 与整数 `interval_seconds`，默认启用且间隔 10 秒，范围 5–300 秒。所用入口须指向同一个实例。 |
| 主动停止与断开 | 实例退出先写入 `web_desired=false` 和 `connection_desired=false`。单独断开保留本机管理能力，恢复路径遵从 `connection_desired=false`。关闭监控以 `enabled=false` 表达，保留现有运行意图。 |
| 人工重启 | 使用既有授权重启入口。重启 LBC 以新代次的健康证据及所需的控制连接状态验收。宿主机重启是单独的 `reboot-host` 维护动作，由现有主机维护模块授权和执行。 |

保留身份重装可通过 `--with-restart-task` 登记由 SYSTEM 按需运行的 `LanBridgeClient-Maintenance-Restart`。该任务固定执行受保护宿主的 `--maintenance-restart`，LBC 服务 SID 具有读取和启动权限。安装失败时恢复事务清理本次创建的任务和标记。

LBC 所有者经本机认证入口 `/api/authorizations` 提交 `{"operation":"issue-restart"}`。授权绑定目标 UID 和当前 LBS 公钥，有效期为一小时，唯一签名范围为 `host.maintenance`，唯一可用动作是 `restart-lbc`。LBS 完整管理员将授权码提交到该 UID 的设备重启 API，授权码按凭据处理。测试结束后用授权 ID 撤销。LBS 设备自身的远程操作策略、活动会话检查、请求时限和防重放规则仍生效。`lbc doctor` 的 `recovery.restart_task_installed` 显示重启任务的安装标记是否存在。LBC 本机维护日志记录经过格式校验的请求 ID，可与 LBS 回执关联。

## 状态记录

以下文件位于目标实例状态目录，正式服务模式通常为安装根下的 `data/state`。通过受支持接口查询或设置状态。锁用于协调当前所有者和写入者，状态文件提供诊断证据。

| 文件 | 要点 |
| --- | --- |
| `watch-control.json` | 持久化 `enabled`、`interval_seconds`、`web_desired`、`connection_desired`。 |
| `watch-status.json` | 记录代次、工作进程 PID、阶段、检查时间、失败数、恢复数和下次重试时间。快照结合实例锁；进行中的监控如果没有有效时间戳，或观测超过 `max(45, interval_seconds * 3 + 10)` 秒，则快照标为 `stale`。 |
| `guardian-heartbeat.json` | 记录 Guardian PID、Lifeline 所有者代次、单调进展和运行阶段，供当前 Lifeline 判定超时。 |
| `lifeline-status.json`、`lifeline-handover.json` | 前者记录启动保护的观察与退避，后者记录更新交接的目标代次。 |
| `core-recovery.json` | 持久化 Core 恢复尝试的时间戳列表 `attempts`。 |
| `control-health.json` | Schema 为 `lbc-control-health/v1`，阶段为 `connecting`、`awaiting-heartbeat`、`healthy`、`reconnecting`、`stopped`、`revoked`。保留最近 48 条状态事件。运行状态按 Core 代次计算 `current`。 |

## 更新与独立救援

- Guardian 检查更新器的待处理状态，按其回调安排维护线程退出、工作进程停止和 Lifeline 交接。更新器按候选版本和进程身份判定启动，要求在短窗口内持续可用。控制链路正在重连可满足候选的本机启动健康条件，正式上线验收另确认当前 UID 的心跳。候选失败进入既有回退流程。
- 安装根的 `bin/sshex-unattended.enabled`、`bin/sshex-rescue.enabled` 分别启用相应适配器功能。收件箱扫描独立于 Core 启动。更新检查设备绑定、当前有效管理员授权与发布证明。救援重启走固定的 `restart-lbc` 维护入口，使用请求 ID 和回执跟踪，结果不明时先查回执及代次。详细协议见 [SSHEx 规格](../../sshex/sshex-spec.md)。

## 验收

| Dev 或隔离场景 | 通过条件 | 现有测试入口 |
| --- | --- | --- |
| 正常启动、重复启动 | 单实例；本机探测、当前控制心跳、可选组件状态分别可观察。 | [test_watchdog.py](../../../tests/lbc_client/test_watchdog.py) |
| Core 退出或挂起、恢复预算耗尽 | 只恢复有归属的 Core，健康 Web 保持运行；预算耗尽进入退避；覆盖操作锁下的意图复核和旧代次读数。 | [test_core_recovery.py](../../../tests/lbc_client/test_core_recovery.py) |
| Web 工作进程或 Guardian 退出、挂起 | 仅对应监督层接管，保留实例路径及显式端口；旧代次记录无法触发错误恢复。 | [test_watchdog.py](../../../tests/lbc_client/test_watchdog.py)、[test_ha_process.py](../../../tests/lbc_client/test_ha_process.py) |
| 断网、待审批、设备撤销、单独断开或主动停服 | 断网进入重连，网络恢复后同一 UID 回连；审批及撤销按身份规则处理；主动停止和断开意图持续生效。 | [test_reconnect.py](../../../tests/lbc_client/test_reconnect.py)、[test_runtime.py](../../../tests/lbc_client/test_runtime.py) |
| 签名更新、候选失败、独立救援 | 匹配候选代次并通过稳定观察；失败安全回退，核对原设备身份和回连；未授权请求被拒绝。 | [test_update_startup_health.py](../../../tests/lbc_client/test_update_startup_health.py)、[test_online_update.py](../../../tests/lbc_client/test_online_update.py) |

正式交付核对运行包中的 `lbc.unattended`、Windows 服务身份、实际程序和状态路径，以及预期设备 UID 的控制心跳。流程见[运行和更新手册](../../../docs/operations/dev-runtime-release.md)。
