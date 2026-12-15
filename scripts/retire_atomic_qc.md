# 停用独立发布的原子质检智能体

只在曾导入原子质检 v1.0.0 的环境运行。UmEkO 默认不安装这 12 个智能体。此工具不改动图像质检、图像质检 Lite、文档检查、超链接检查或技能库。

在解压目录或仓库根目录使用 Python 3.10 及以上版本。通过受控环境变量提供 `UMEKO_ADMIN_URL`、`UMEKO_ADMIN_USERNAME`、`UMEKO_ADMIN_PASSWORD`。管理地址包含实际管理前缀，例如 `https://admin.example.org/operations/console`。私有 CA 和代理可通过 `UMEKO_ADMIN_CA_FILE`、`UMEKO_ADMIN_PROXY` 指定。

1. 运行 `python -m scripts.retire_atomic_qc` 查看拟停用和跳过的条目。预览只读取配置。
2. 确认无人同时编辑这些智能体，再运行 `python -m scripts.retire_atomic_qc --apply`。只停用访问路径、名称、版本、描述、提示词及技能列表与原版相符的条目。保留分组、模型和技能文件。已停用或已定制的条目会跳过。
3. 再次预览应显示拟停用 0 个。若中途失败，已成功的修改会保留，先核对结果再重试。需恢复时在「服务接入 → 智能体」重新启用对应条目。

工具通过管理员 API 逐个修改。停用后不再接受该入口的新任务，不删除历史数据。已定制的条目请在管理台单独核对。
