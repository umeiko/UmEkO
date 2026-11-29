# 虚拟工作区实验

当前磁盘工作区是默认方案。本实验没有接入线上会话路由，也不会迁移现有磁盘数据。实验构造 `DatabaseWorkspace(store, uuid4().hex)`，再用 `build_virtual_file_tools(workspace)` 获得可单独调用的工具集。原磁盘工具与实验工具使用相同的参数定义。

- **SQL 模式**：SQLite 或 PostgreSQL 保存目录清单、版本和文件内容，适合本地及跨实例跑通实验，不需要对象存储凭据。SQLite 测试数据库文件不是 Agent 工作目录。
- **混合模式**：`DatabaseWorkspace(store, id, blobs=ObsBlobs(client, bucket, namespace=...))`。OBS 保存按工作区隔离的不可变内容对象，SQL 保存目录清单和当前版本。同一部署的实例需要使用同一份可写数据库、OBS 桶、前缀和部署命名空间。OBS 客户端和已有私有桶由宿主提供，不自动创建桶、不自动读取云端凭据、不依赖 POSIX 挂载。
- 先上传新对象，再以旧版本号为条件提交新清单。另一个实例先提交时返回冲突，不静默覆盖。SQL 内容和清单同事务提交。OBS 写失败或版本冲突可能留下未引用对象；本实验未实现回收，不用于长期生产数据。
- 实验接入文本读取、全文搜索、列目录、查文件、写入、替换以及复制、移动、删除、建目录。宿主可用 `put_file` 和 `read_file` 测试二进制附件。文本读、写、替换直接访问虚拟清单和文件内容，不建立本地路径。搜索、目录查看与文件管理通过请求结束即删除的临时目录复用现有磁盘逻辑。**没有持久本地 Agent 工作目录，但不是零临时磁盘 I/O**。
- 工作区隔离靠服务端绑定的 ID，调用方不能把用户输入的 ID 当作权限凭据。实验只开放 `workspace/`、`attachments/`、`generate/`，拒绝路径穿越、链接和不安全名称；限制为 256 个条目、每文件 8 MiB、总计 32 MiB。独立虚拟工具集尚未接入现有 Web 会话、归档、图片队列、外部命令、自定义技能脚本及会话迁移。

运行 `pytest tests/test_virtual_workspace_experiment.py -q`。仓库原有 PostgreSQL 测试环境变量同样适用。OBS 路径通过 SDK 形状的测试替身验收，不等同于真实桶的认证、网络和一致性测试。

## A2A / MCP 本地联调

可给实验实例传入 `create_app(..., experimental_task_checkpoint=VirtualTaskCheckpoint(...))`。兼容路径在当前任务的临时本地投影中运行，任务成功前将三个工作区目录提交对象存储清单；不改变默认机器协议及生产部署。常规上传、执行期间的读写与协议附件下载仍使用执行实例的投影。上传/下载全量改为对象后端、失败任务恢复、多 worker 进程所有权和持久任务 TTL 回收不在这次协议试验范围内。

`python scripts/virtual_workspace_live.py --fixture-bind <私有测试虚拟网卡IPv4>` 使用 SDK 走真正的 A2A 和 MCP HTTP 协议，另起回环 HTTP 对象服务，并尝试用 Kimi 测试合成图片与私有测试网卡上的合成 HTTP 文本下载。先在隔离虚拟环境安装 `boto3`；可选 `moto[server]`。没有 Moto 时脚本使用只支持此次 PUT/GET 验收的本地 HTTP 测试服务，不将其视为 Huawei OBS 实例。Kimi 密钥通过终端隐藏输入给固定的官方 API；不要写入文件或命令行。
