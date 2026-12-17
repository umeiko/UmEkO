# UmEkO Skills 发行快照

这里维护四个独立的 Agent Skill 快照。

| ZIP | 技能 | 随包资源 |
| --- | --- | --- |
| `doc-image-qc.zip` | 单图／多图、Markdown 文档和压缩包图文质检 | 完整检查规范、HTML/JSON/ZIP 离线报告脚本 |
| `doc-image-qc-lite.zip` | 轻量图文质检，同样核对 18 项，直接回复结论 | 图片规格脚本、可选的截图取证脚本、智能体定义 |
| `drawio-flowchart.zip` | 简明流程图与分层架构图 | 完整原始默认 style、两类绘图规范、XML 校验与布局内核、委派及生成脚本 |
| `image-reasoning.zip` | 单图或最多 5 张图片的开放式问答 | 几何解题、跨图比较、因果推理及场景线索分析指引 |

图像质检可下载 [Lite v1.0.4](https://github.com/umeiko/UmEkO/releases/tag/image-qc-lite-v1.0.4) 或 [完整版 v1.0.2](https://github.com/umeiko/UmEkO/releases/tag/image-qc-lite-v1.0.2)，其他技能见 [umeko-skills](https://github.com/umeiko/UmEkO/releases/tag/umeko-skills)。
每个 ZIP 的根目录直接包含 `SKILL.md`，可逐个上传到 SkillHub，或解压到宿主的同名技能目录。
它们补充了 SkillHub 发布标识／展示名／版本，同时保留 Agent Skills 的名称与描述。
发布标识采用 `umeiko-<技能名>`，没有向 SkillHub 提交上架申请，标识占用和审核由提交时检查。
绘图包已更新为 `1.0.2`：补齐 Linux 原生安装、配置 `_help`、无桌面导出包装脚本、
Docker 构建文件及无模型验收脚本，并明确返回缺少渲染器、导出失败和超时诊断。
建议下载带版本号的 `drawio-flowchart-1.0.2.zip`。Linux 详细说明位于
[linux-deployment.md](drawio-flowchart/drawio-flowchart/linux-deployment.md)。

## 图像质检 Lite v1.0.4

密码提示按实际限制核对。允许范围相同的措辞或符号顺序差异可通过，字符看不清或转录冲突报 WARN，确证限制矛盾才报 FAIL。
从 v1.0.3 升级只需替换 [技能正文](https://github.com/umeiko/UmEkO/releases/download/image-qc-lite-v1.0.4/doc-image-qc-lite.md)，两个脚本均未改动。

截图和操作步骤逐一对照，关键文字独立转录两次，有疑点至少报 WARN，明确不符报 FAIL。
可单独更新技能正文。可选的 `screenshot_evidence.py` 支持从已解包的 Word 文档定位截图和局部放大，上传后须在管理员技能库批准。
升级及验收见 [Lite 安装与判例](doc-image-qc-lite/README.md)。下方 v1.0.2 的流程图规则继续有效。

## 图像质检 v1.0.2

两版都要求逐步双向对照图和正文，并核对可选、必选和条件必选。配色只提供线索。
没有足够依据确认某个浅色节点是否可跳过时记 WARN，明确矛盾或缺失必做步骤记 FAIL。
完整版把未解决的警告写入单图结论和离线报告。[Lite 安装与判例](doc-image-qc-lite/README.md)。

完整版内置于 UmEkO。升级时只更新能识别的原版文件和提示词，管理员修改的版本保留。
新版本的 `scripts/render_report.py` 内容有变化，在「技能库 → 安全门禁」核对并批准后再用新任务验证。
如果维护自定义版本，请对照 `SKILL.md`、`references/checks.md` 和脚本按需合并。旧会话沿用已有副本。
Lite 的 `image_spec.py` 与上版发布文件相同。已装 Lite 可只替换技能正文。

## 运行环境

公开包清空了本机 `drawio_path`，不包含 draw.io 程序或字体文件。
图表视觉复检仍是用户要求时一到两轮。文档与 XML 优先交给宿主已有子 Agent，
宿主不支持委派时可分段处理，但无法获得子上下文隔离效果。

Python 脚本要求 Python 3.10+，图片规格测量需要 Pillow。PNG/SVG/PDF 导出另需 draw.io 桌面程序，
字体需在运行环境安装。图片质检和图像推理需要宿主可用的视觉能力。
详细的工具映射和运行命令位于每个包的 `references/host-compatibility.md`。

## 重新打包

从仓库内已审核的快照打包，不读取运行时目录或数据库：

```sh
python scripts/package_skillhub_skills.py
```

输出为 `dist/skills/skillhub/` 下的四个 ZIP、`manifest.json` 与 `SHA256SUMS.txt`。
ZIP 内的 `package-manifest.json` 记录源文件和发行文件的 SHA-256；打包前校验文件清单、
入口字段、UTF-8 纯文本、Python 语法，打包后检查 ZIP 完整性、文件数与大小。

需要更新管理员编辑后的技能时，**显式**传当前技能库路径，提取到全新的快照目录再比较：

```sh
python scripts/package_skillhub_skills.py --source-root skills --snapshot-dir dist/skills/next-snapshot --output-dir dist/skills/next-release --version 1.0.1
```

此命令不改写原技能库，也不读取数据库、Provider 或模型密钥。
源码快照不会随后台编辑自动同步；审核新快照后更新这里的内容及版本，再重新打包发布。
仓库当前没有许可证声明，打包不自行添加 MIT 等新的许可授权。

格式依据：[SkillHub 发布规范](https://skillhub.cn/ai/release.md)、
[Skills ZIP 文件规范](https://cloud.tencent.cn/document/product/1759/134602)。
