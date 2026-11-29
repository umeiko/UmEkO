# 虚拟工作区实验

当前磁盘工作区是默认方案。本实验没有接入线上会话路由，也不会迁移现有磁盘数据。实验构造 `DatabaseWorkspace(store, uuid4().hex)`，再用 `build_virtual_file_tools(workspace)` 获得可单独调用的工具集。原磁盘工具与实验工具使用相同的参数定义。

- **SQL 模式**：SQLite 或 PostgreSQL 保存目录清单、版本和文件内容，适合本地及跨实例跑通实验，不需要对象存储凭据。SQLite 测试数据库文件不是 Agent 工作目录。
- **混合模式**：`DatabaseWorkspace(store, id, blobs=ObsBlobs(client, bucket, namespace=...))`。OBS 保存按工作区隔离的不可变内容对象，SQL 保存目录清单和当前版本。同一部署的实例需要使用同一份可写数据库、OBS 桶、前缀和部署命名空间。OBS 客户端和已有私有桶由宿主提供，不自动创建桶、不自动读取云端凭据、不依赖 POSIX 挂载。
- 先上传新对象，再以旧版本号为条件提交新清单。另一个实例先提交时返回冲突，不静默覆盖。SQL 内容和清单同事务提交。底层另有数据库租约和递增接管代号，能拒绝过期实例提交；尚未接入会话路由和调度。OBS 写失败或版本冲突可能留下未引用对象；本实验未实现回收，不用于长期生产数据。
- 实验接入文本读取、全文搜索、列目录、查文件、写入、替换以及复制、移动、删除、建目录。宿主可用 `put_file` 和 `read_file` 测试二进制附件。文本读、写、替换直接访问虚拟清单和文件内容，不建立本地路径。搜索、目录查看与文件管理通过请求结束即删除的临时目录复用现有磁盘逻辑。**没有持久本地 Agent 工作目录，但不是零临时磁盘 I/O**。
- 工作区隔离靠服务端绑定的 ID，调用方不能把用户输入的 ID 当作权限凭据。实验只开放 `workspace/`、`attachments/`、`generate/`，拒绝路径穿越、链接和不安全名称；限制为 256 个条目、每文件 8 MiB、总计 32 MiB。独立虚拟工具集尚未接入现有 Web 会话、归档、图片队列、外部命令、自定义技能脚本及会话迁移。

运行 `pytest tests/test_virtual_workspace_experiment.py -q`。仓库原有 PostgreSQL 测试环境变量同样适用。OBS 路径通过 SDK 形状的测试替身验收，不等同于真实桶的认证、网络和一致性测试。

## 部署到独立 beta 实例

原型当前仅支持单实例任务所有权，不能和 `UMEKO_REPLICA_MODE=true` 一起启动。在独立 beta 实例显式启用文件服务；既有磁盘任务不自动迁移。

```dotenv
UMEKO_TASK_WORKSPACE_BACKEND=obs
UMEKO_REPLICA_MODE=false
UMEKO_TASK_WORKERS=1
UMEKO_OBS_ENDPOINT=https://obs-beta.example.com
UMEKO_OBS_BUCKET=umeko-beta-private
UMEKO_OBS_PREFIX=umeko-beta
UMEKO_OBS_NAMESPACE=beta
# 从部署密钥注入，不提交值：UMEKO_OBS_ACCESS_KEY_ID、UMEKO_OBS_SECRET_ACCESS_KEY
# 临时 AK/SK 可额外注入 UMEKO_OBS_SECURITY_TOKEN
# 内网 CA：UMEKO_OBS_CA_FILE=/path/to/trusted-root.pem
```

镜像中安装 Huawei OBS Python SDK（`pip install esdk-obs-python`）；使用私有桶和最小读写权限。服务端不向 Skill 子进程转发 OBS 配置；Skill 私有运行目录不是通用进程沙箱。建议用 PostgreSQL 存清单并固定 endpoint、namespace、桶及前缀。无 OBS 凭据可用 `UMEKO_TASK_WORKSPACE_BACKEND=sql` 验证 SQL 文件服务。此阶段未把所有线上会话切到文件服务默认值；`disk` 仅是现有部署的兼容路径。

beta 建议验收：

1. A2A 提交实际图片并从内网 HTTP 下载一个合成文件；MCP 提交任务并读取结果。
2. 比对生成文件、下载文件和原始图的 SHA-256，不用 OBS ETag 代替。重启服务并移开原任务的临时文件，确认已声明的常规产物链接仍能下载。
3. 让 OBS 临时不可达，验证已使用 OBS 的产物返回 503 而不是切回本地旧数据；验证无权限主体仍只能得到拒绝。
4. 不在同一工作区切换 SQL 和 OBS。停止新流量、保留老工作区读取或显式迁移，再调整选项。

现阶段现有 Web 会话、进行中的工作区读取、长任务接管、临时工作台续聊、目录 ZIP、断点续传与回收仍不属于此默认切换。普通机器产物链接可从已提交的文件服务读取，不要求原始任务目录存在。
## A2A / MCP 本地联调

可给实验实例传入 `create_app(..., experimental_task_checkpoint=VirtualTaskCheckpoint(...))`。兼容路径在当前任务的临时本地投影中运行，任务成功前将三个工作区目录提交对象存储清单；不改变默认机器协议及生产部署。单次任务的输入附件先上传，再允许调度；执行期间的读写与目录下载仍使用执行实例的投影。已登记的普通产物从文件服务读取，不回退到本地盘。普通 Web 会话的上传/下载全量改为对象后端、失败任务恢复、多 worker 进程所有权和持久任务 TTL 回收不在这次协议试验范围内。

`python scripts/virtual_workspace_live.py --fixture-bind <私有测试虚拟网卡IPv4>` 使用 SDK 走真正的 A2A 和 MCP HTTP 协议，另起回环 HTTP 对象服务，并尝试用 Kimi 测试合成图片与私有测试网卡上的合成 HTTP 文本下载。先在隔离虚拟环境安装 `boto3`；可选 `moto[server]`。没有 Moto 时脚本使用只支持此次 PUT/GET 验收的本地 HTTP 测试服务，不将其视为 Huawei OBS 实例。Kimi 密钥通过终端隐藏输入给固定的官方 API；不要写入文件或命令行。
