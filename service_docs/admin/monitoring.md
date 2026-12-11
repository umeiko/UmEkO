# 资源监控与排查

![资源指标、模型队列与机器调用记录](../assets/screenshots/admin-monitoring.jpg)

## 先判断卡在哪一层

| 看到的情况 | 建议查看 |
| --- | --- |
| Task 一直 queued | 任务 Worker、任务队列和调用者额度 |
| Task 已 running，但模型在等待 | 对应模型的当前并发和等待队列 |
| 模型已经回复错误 | Provider 上游返回、证书、工具兼容和模型能力 |
| 工具反复失败 | 工具参数、实际返回、缺失材料或技能信任状态 |
| 临时工作台或文件不见了 | 节点是否过期，调用记录是否仍在保留期内 |

## 点开机器任务详情

点击机器调用任务记录，查看来源协议、状态、调用者与来源 IP、输入输出、执行上下文和工具调用过程。不要把来源 IP 当作账号或鉴权依据。

![机器任务详情中的上下文、工具与文件树标签](../assets/screenshots/admin-task.jpg)

文件树标签显示附件、工作目录和生成目录的名称、结构、类型和大小等元数据。节点文件被清理后，保留期内仍可查看保存的快照；它不是完整文件备份，也不保证能重新打开原文件内容。

## 清理机器工作区

「PID」是当前服务进程号。在容器内常显示为 1。「机器工作区」统计尚未清理的机器任务会话。

在「机器工作区清理」选择「已到期工作区」，或者选择「所有空闲机器工作区」提前释放已结束任务的附件、工作文件和产物。确认后页面显示清理、跳过和失败的数量。仍在排队、执行或续聊的任务会保留。被清理的任务工作台与文件下载随即失效，正文、调用历史和文件树快照继续保留到任务记录清理。

自动清理默认开启，可分别设置纯机器工作区和已打开的浏览器工作台的空闲秒数。新租期使用保存后的值，已有到期时间在续期时更新。关闭自动清理会暂停定时删除工作区及任务记录，到期链接仍会失效。OBS 对象的物理回收遵循部署配置的对象生命周期。

## 管理服务器文件

打开控制台的「服务器文件」，页面显示当前实例及实际目录。选中文件或文件夹后用「复制到」或「移动到」，目标填写相对于运维根目录的完整路径。移动也可用于改名。同名目标已存在时，页面会提示先换一个目标路径。

部署方配置文件床后，点「从文件床拉取」。可以浏览目录、点选文件预览，也可手动填写相对于约定前缀的 OBS 对象路径。文本显示前 64 KiB，HTML 和 SVG 显示源码。常见图片可以直接查看，二进制显示文件信息。点击「拉取到当前目录」才会把文件下载到服务器。

7-Zip 的摘要被文件床发布者批准后，选中服务器目录里的二进制即可点击「启用此 7-Zip 版本」。下一次压缩或解压使用已启用的版本。

管理页面显示的目录是当前实例的运维目录。副本使用独立磁盘时，文件和已启用的二进制应逐实例验收。切换到另一实例后，页面会要求刷新目录再继续操作。

## 停止与故障复盘

需要停止长任务时使用取消操作，再观察状态是否成为 `cancelled`。取消是协作式的，不能把“已请求取消”等同于每个子进程已经退出。

Agent 因关键材料不可得而提交情况说明时，Task 可以是 `completed`，但文本会说明没有完成业务检查。复盘必须同时看结果文字、产物和工具返回，不能仅把 completed 当作检查通过。

导出日志或截图求助前，去除模型密钥、服务凭据、用户文件内容和临时工作台的完整能力链接。

## 服务错误日志（OBS）

机器任务页只记录已创建的任务。MCP `initialize`、`tools/list`、`get_agent_info` 不创建任务；
协议进入业务层之前的 500 也没有任务记录。运行时错误日志与任务记录是两套数据。

### 启用与保留

1. 安装 `umeko[obs]`，配置 `UMEKO_OBS_ENDPOINT`、`UMEKO_OBS_BUCKET`、
   `UMEKO_OBS_PREFIX`、`UMEKO_OBS_ACCESS_KEY_ID` 和 `UMEKO_OBS_SECRET_ACCESS_KEY`。
   临时凭据可加 `UMEKO_OBS_SECURITY_TOKEN`，内网 CA 可设 `UMEKO_OBS_CA_FILE`。
2. 在每个实例上设 `UMEKO_OPS_LOGS=true` 后重启。日志默认关闭，可独立于 OBS 工作区模式启用。
   同一套服务各实例使用相同命名空间，不同环境用不同前缀。可设 `UMEKO_OPS_LOG_INSTANCE` 为不含机密的副本标签，
   并通过 `UMEKO_BUILD_REVISION` 传入构建提交号。
3. 开启的实例约每 30 秒把结构化错误批量写到私有 `<前缀>/logs/`。
   给该子前缀最小的列举、读、写、删除权限。保留两小时：接口始终排除已过期事件；
   物理删除按批次和轮转周期执行，OBS 不可用、实例全停或积压时会延迟。日志建议使用无版本控制、无对象锁的私有桶，
   否则普通删除可能保留历史版本。可用 `UMEKO_OPS_OBS_BUCKET` 和 `UMEKO_OPS_OBS_PREFIX`
   为日志单独指定桶与命名空间，复用 OBS 地址和凭据。这里不是合规审计系统，也不保证所有错误无丢失。

日志只含时间、实例标签、进程标识、PID、部署提交、请求 ID、协议、状态、异常类型、日志组件名及裁剪后的栈帧。
不复制请求路径、请求体、Cookie、凭据、原始异常消息、文件绝对路径或局部变量。
只收集 UmEkO HTTP 5xx、未捕获异常（含子应用启动阶段）和 UmEkO/MCP/A2A 模块的 ERROR 日志；
未到达 UmEkO 的 ALB 错误、构造之前的错误及其他宿主服务日志不在此处。
OBS 失败不阻断业务。队列、单次上传与查询均有上限，故障突发或进程崩溃时可能丢失部分待上传事件。

### 查询接口

| 入口 | 鉴权 | 用途 |
| --- | --- | --- |
| `GET /admin/v1/diagnostics/logs` | 独立管理服务的管理员 Cookie | 读取所有已上传实例的错误，路径应带管理前缀 |
| `GET /internal/umeko/logs` | 宿主提供的私有运维鉴权 | 嵌入式宿主的等价日志查询（需显式挂载运维路由） |
| `GET /internal/umeko/startup` | 同上 | 读直连实例的启动状态与诊断，不能代替请求级日志 |
| `POST /internal/umeko/startup/retry` | 同上；Cookie 鉴权另需 CSRF 防护 | 修正依赖后，按 `{"instance_id":"诊断返回的实例 ID"}` 对同一失败实例热重试 |

两个日志查询接口都支持 `minutes`（1–120，默认 15）、`limit`（1–200，默认 50）、
`protocol`（`mcp`、`a2a`、`rest`、`http`、`background`）、`request_id`。
返回 `events`、`retention_seconds` 和 `partial`。时间是 UTC Unix 秒；
`partial=true` 表示有更多数据、读取窗口达到上限或有批次读取失败，不表示当前窗口没有其他错误。
未开启或 OBS 不可用时返回 503。响应不缓存，不提供日志下载凭据。

示例：`GET /admin/v1/diagnostics/logs?protocol=mcp&minutes=10&limit=30`。

### 定位一次 MCP 500

启用后记录客户端响应头 `X-Umeko-Request-Id`，等一个上传周期后按 `request_id` 检索。
若网关提供 UUID 或十六进制格式的 `X-Request-ID`，UmEkO 会回显用于关联。让受信网关覆盖外部同名头，
利用网关日志对照 HTTP 状态、上游状态和命中副本。请求 ID 不是认证信息，不能代替 ALB 日志。
`mcp_lifespan_missing` 表示 MCP SDK 报告任务组未初始化，需核对命中 worker 的子应用 lifespan。
新版本遇到子应用尚未启动时，MCP 会直接返回 `503`、`code=mcp_lifespan_unavailable` 和 `Retry-After: 5`，
不会执行 MCP 工具。反复出现该代码时要修复宿主启动，不要仅靠客户端重试。
其他错误按异常类型、栈帧、实例和 PID 对照一条同方法的成功请求，不要仅凭失败比例判断故障节点。

### 启动诊断和热重试

`ManagedRuntime` 是可选的嵌入式运行方式。宿主需在自身 lifespan 中管理它，并通过
`runtime.operations_router(authorize=...)` 把上述三个运维接口挂到私有前缀。
推荐注册方式（保留 FastAPI 宿主原有的 lifespan）：

```python
from umeko.server.managed_runtime import mount_managed_runtime

runtime = mount_managed_runtime(
    host, "/engine", build_umeko_app,
    operations_prefix="/internal/umeko", authorize=require_ops_admin,
)
```

`build_umeko_app` 既有工厂必须每次返回新建子应用；`require_ops_admin` 使用宿主现有管理员鉴权。
如不传 `operations_prefix` 和 `authorize`，只挂载业务路由，不开放运维接口。
在每个 worker 构造宿主时注册一次，保留 ASGI lifespan；不要重复 `host.mount()` 或手动启动同一 runtime。

表中 `/internal/umeko` 是示例，不是默认开放的端口或地址。宿主仍须阻止公网 ALB 转发这些路由。
子应用未成功启动时，启动诊断仍可用；如果构造前就失败，日志查询须通过另一已配置实例或由宿主提前注入日志读取器。

热重试的 202 只表示已安排。再次查询同一实例的 `/startup`，确认 `ready` 后再做真实协议调用。
健康实例和错误实例 ID 会被拒绝；`restart_required` 应由运维摘流量并重建该实例。热重试不是故障探针。

独立服务没有默认热重试入口。启动失败时可从保留的容器日志导出受控字段：

```sh
python -m umeko.startup_diagnostics < container.log > umeko-startup.json
```
