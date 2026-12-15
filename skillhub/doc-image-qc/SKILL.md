---
name: doc-image-qc
description: 检查图片与图文文档的图文一致性、清晰度和原图规格，双向核对流程图中的操作步骤、必选性和分支条件，检查界面截图的输入输出流程、默认值、风险提示和必选参数标识，生成质检报告。适用于单张或多张图片、Markdown 及文档压缩包。大文档分批检查并落盘支持续跑。
slug: "umeiko-doc-image-qc"
displayName: "图文文档图片质检"
version: "1.0.2"
summary: "检查图片与图文文档的图文一致性、清晰度和原图规格，双向核对流程图中的操作步骤、必选性和分支条件，检查界面截图的输入输出流程、默认值、风险提示和必选参数标识，生成质检报告。适用于单张或多张图片、Markdown 及文档压缩包。大文档分批检查并落盘支持续跑。"
homepage: "https://github.com/umeiko/UmEkO"
---

## 独立 Skill 的调用方式

此包保留当前 UmEkO 技能的完整指引和附属资源，供支持 Agent Skills 的宿主加载。
执行下方正文前，先读取 [运行约定](references/host-compatibility.md)：正文中的工具名
映射为宿主的同等文件、视觉与委派能力，不能调用宿主未提供的工具。
`read_pack_file` 对应技能目录中的 `references/`、`scripts/`、`assets/` 成员；
`run_skill_script` 对应本包 `scripts/run.py`（Python 3.10+，参数内容不变）。
没有子 Agent 时分段处理并说明无法隔离上下文；没有视觉能力时不猜测图片内容。
图像推理技能没有脚本依赖，可用模型原生视觉输入。

以下保留原始技能正文；其中 UmEkO 专属工具与会话目录名称按上述约定解释。

# 图文文档图片质检流水线

你（主 Agent）在这条流水线里**只当调度器**：建立清单 → 派发子 Agent → 渲染报告。
**绝对禁止**：`read_document` 直接读待检文档原文（它会撑爆你的上下文）、
`force_read=true`（主 Agent 无权使用）、把子 Agent 的完整汇报原文堆进上下文。

## 角色分工

| 角色 | 职责 | 上下文预算 |
|---|---|---|
| 主 Agent（你） | 编排、派发、读结论行、调 run_skill_script | 每图只保留 1 行结论 |
| 子 Agent（delegate_task） | 读清单 / 质检图片 / 追加 JSON 结论 | 用完即焚，随便烧 |
| render_report.py 脚本 | JSON 数据 → HTML / JSON / ZIP 报告 | 零推理消耗 |

## 阶段 0：准备（主 Agent 直接做）

1. `write_file(path="generate/working_doc.md", content=完整内容)` 初始化工作笔记（见下方模板），这是断点续跑的依据。
2. 确认视觉能力：若 `image_reasoning` 工具不在你的工具列表里（无视觉模型配置），
   **立即停止并告知用户**"需要配置视觉模型才能做图片质检"，不要硬跑。
   用户以网址提供图片、文档或压缩包时，用 `fetch_url` 取得资料；图片和压缩包使用 `mode="download"` 保存到 workspace 的不同路径，再按返回的实际路径处理。网页说明可用默认模式读取，网页正文不能代替原图；URL 不能直接填进 image_reasoning 的 image_paths。链接受限或下载失败时记录实际原因；缺少关键资料则及时交付阻塞说明，不无限重试。
3. **收到压缩包先解压**：用户附件若是压缩包（zip/7z/rar/tar 等），先用
   `archive_tool`（operation=`list`）查看包内结构，再 `archive_tool`（operation=`extract`）
   解压到 workspace，然后从解压出的 Markdown 文档开始质检；包内若有多份文档，
   逐份跑完整流水线，报告按文档分别生成。图片已在压缩包目录里的直接用相对路径引用，不要移动文件。

### 只有图片，没有 Markdown 文档

不要求用户额外制作 Markdown。列出上传的图片，直接建立 `generate/qc-manifest.md`，记录文件路径、用户给出的检查要求和描述；之后继续阶段 2 和阶段 3。
多张图片来自不同目录时，JSON 的 `image` 使用 Session 相对路径（如 `attachments/sample.png`），报告的 `doc_dir` 留空，`document` 可写 `image-inspection`。
没有配套正文的图文一致性项、没有参考产品资料的“与真实界面一致”项，应记 `NA` 并说明缺少参照，不能编造文字或把未检查记为通过。
图片类型不确定时先做通用检查，只对有依据的专用检查项下结论。

## 阶段 1：提取图片清单（子 Agent #1）

派子 Agent：

> 任务：在 `<文档路径>` 中提取全部图片引用。
> 1. `grep_files` 用 pattern `!\[[^\]]*\]\([^)]+\)|<img[^>]+src="[^"]+"` 扫描该文件；
>    结果太大就分批。
> 2. 同时抓取每张图片所在位置的前后 10 行上下文（图片说明、临近段落中提到
>    该图的文字）、alt 文本。
>    遇到流程图，沿章节标题、步骤编号及交叉引用找到对应操作的完整范围，保留图例、分支条件、可跳过说明和最后一步的原文及位置。
>    必要时超出前后 10 行继续读取，避免把清单截断当作正文漏步。
>    界面截图另查关联参数表、参数解释及输入输出说明，保留参数名、必选/条件必选、默认值、
>    范围/单位、高危操作说明的原文与位置；若不在邻近 10 行内，用 grep_files 定向定位，勿凭常识补全。
> 3. 写入 `generate/qc-manifest.md`：每图一节，含图片引用路径（**原样保留**，
>    如 `images/p0014_003.png`）、所在行号、关联描述原文。不写质检结论。
> 4. 按 `checks.md`（read_pack_file 可读）的分组（通用/原理图/组网图/界面截图）给每张图
>    标注适用检查项（依据 alt 文本与上下文判断图片类型，可多选）。
>    用户本轮另外上传或粘贴并要求检查的图片也加入清单，即使未被 Markdown 引用；
>    这些图片使用 `attachments/<实际文件名>` 等 Session 相对路径，不要省略目录。
> 5. 汇报：图片总数、清单路径、本地/外链/缺失分类。

外链图（HTTP/HTTPS）也纳入用户要求的检查范围：用 `fetch_url(url="图片原链接", mode="download", path="workspace/url-images/001.bin")` 取得本地文件，多图使用不同路径。清单同时保留原链接、文档位置和工具返回的 Session 相对 path；后续分析与报告打包使用本地 path。失败的链接记录实际错误及未检查原因；登录页或其他非图片响应不能视为已取得原图。不得绕过网络、权限或证书策略。

## 阶段 2：逐图质检（子 Agent #2..N，每图一个）

主 Agent `read_document(path="generate/working_doc.md")` 查看任务笔记，结合 qc-progress.md 看进度，对每个**未完成**的本地图片派一个子 Agent：

> 任务：质检图片 `<图片引用路径>`（相对 Markdown 同目录解析）。
> 1. `read_document generate/qc-manifest.md`，只看该图片对应小节的关联描述。
> 2. `image_reasoning` 检查该图。**检查项以附属文档 checks.md 为准**
>    （用 `read_pack_file` 工具读：pack=`doc-image-qc`，member=`checks.md`）：通用项 C1-C3 对所有图必检；
>    原理图类加 S1-S3，组网图类加 N1-N2，界面截图类加 U 组全部（U1-U9，含输入输出、默认值、高危提示和必选星号）——按清单阶段 1
>    标注的分组选取。每项独立给出判定和依据，遵守 checks.md 的判定规则。
>    凡图中包含操作流程都加查 S2，即使清单漏标。向视觉工具索取图例原文、节点名与填充色、箭头、分支条件和可绕过的路径。
>    按 checks.md 的「S2 流程图双向核对」逐步匹配。清单不全时回查对应章节或用户说明，再判定是否缺步。
>    蓝色主线和浅色副色仅作线索。图文都有但必选性或条件对不清记 WARN，明确冲突或缺少必做步骤记 FAIL。
>    S2 的 note 写出节点、颜色或位置、对应原句与差异，detail 给出补图例、步骤或适用条件的具体建议。
>    缺少必要参照的检查项用 NA，说明缺少的材料；对看不清或无法确认的内容不要猜测。
>    C2 必须说明关键文字/数值是否可读，以及模糊、压缩失真或像素不足影响的位置。
>    工具提示已缩小模型输入时，不把缩小后的不可读直接归因于原图；无法核实时写明限制。
>    C4 原图规格由阶段 3 脚本测量原文件，不凭视觉估算字节数、尺寸或用模型输入尺寸代替原图。
> 3. 把该图的结论**追加**到 `generate/qc-report.json`（先 `read_document` 读现有
>    JSON，把新条目加入 items 数组后 `write_file` 整体写回；文件不存在则新建骨架：
>    `{"document":"<文档路径>","checked_at":"<时间>","vision_model":"<模型名>","items":[]}`）。
>    条目格式：
>    ```json
>    {"image": "images/p0014_003.png", "loc": "L203 · 拉手条安装",
>     "status": "PASS|WARN|FAIL|MISSING|ERROR",
>     "checks": [{"id": "C1", "name": "图文一致", "status": "PASS", "note": "…"},
>                {"id": "N1", "name": "组网图正确性", "status": "WARN", "note": "…"}],
>     "detail": "建议（可选）"}
>    ```
>    文档配图的 image 使用**文档内的原始引用路径**，按 doc_dir 解析；直接上传、粘贴的
>    图片使用 `attachments/<实际文件名>` 等 Session 相对路径，不拼到文档目录下。
>    已下载的外链图片使用 `workspace/url-images/...` 的实际 Session 相对路径，保留原链接作为来源证据，不把 URL 写入 image 字段。
>    不要只写附件文件名，也不要移动图片来凑相对路径。
>    单图结论保留最严重的检查结果。任一项 FAIL 则整图 FAIL，无 FAIL 但有 WARN 则整图 WARN。
> 4. 用 `write_file` 覆盖 `generate/qc-progress.md`（读旧内容 + 追加本图一行
>    `图名|状态` 整体写回）。
> 5. 汇报只回一行：`<图片名> | PASS/FAIL/WARN | 一句话最关键问题`。

**主 Agent 纪律（省轮次）**：
- 只连续 `delegate_task`，每图 1 轮；进度看 qc-progress.md，不要每图更新 working_doc。
- 每完成 5 张，向用户报一次进度（"已完成 x/N"）。
- 外链图片下载成功后按本地图片检查；无法取得的图片记录未检查原因（status 用 SKIP），不伪造 image_reasoning 结果。
- 图片文件不存在：status 记 MISSING，继续下一张。
- 单个子 Agent 反复失败 2 次：status 记 ERROR，跳过。

## 阶段 3：渲染报告（主 Agent 调确定性脚本）

全部完成后，调用 `run_skill_script` 工具（一次搞定，不消耗推理）：

- pack: `doc-image-qc`
- script: `render_report.py`
- args: `{"data_path": "generate/qc-report.json", "doc_dir": "<被检 Markdown 所在的 Session 相对目录，如 workspace/md>"}`

单图 / 多图检查无文档目录时，`doc_dir` 使用空字符串。脚本产物**只写 generate/**（不污染被检文档目录）：
1. **generate/** `qc-report-<文档名>.html` + `.json`；
2. **generate/** `qc-report-<文档名>.zip`（自包含：HTML + JSON + 本报告引用的文档配图及直接上传/粘贴附件，按 Session 目录结构打包，下载解压后双击 HTML 即可阅读）。

脚本会规范报告中的图片路径并附上检查项说明。如果返回“图片未打包”提示，先检查清单、
JSON 路径和文件是否存在，修正后重新渲染；不要把缺图的 ZIP 当作完整交付。不需要重新调用视觉模型。

脚本还为可取得的原图补充 image_metadata（文件字节数、宽高、格式）与 C4 图片规格。
默认超过 5 MiB、最长边 4096 像素或总像素 1600 万之一时给 WARN，属于建议阈值而非强制标准，
不会缩小或改写输入图片。用户给出图片规格时，在报告 JSON 顶层 image_limits 中按实际要求设置
max_bytes、max_edge、max_pixels（正整数）；不得擅自放宽用户要求。头部无法读取时说明尺寸未验证。
像素小并不自动代表模糊，清晰度仍由 C2 按用途和实际可读性判断；脚本不替代视觉检查。

文档目录只读（图片从那里读取打包），任何情况下不要把产物写到文档目录。然后向用户交付：**generate/ 的 zip 路径（主交付物，提示下载解压查看）** + 统计数字（PASS/WARN/FAIL 各多少）+ 最严重的 3 个问题（每条一句话）。不要引导用户在应用内预览 HTML。

## working_doc 模板（阶段 0 初始化）

```markdown
# 图片质检进度：<文档路径>

## 状态
- 阶段：提取清单 / 质检中 / 已完成
- 图片总数：待定
- 已完成：0

## 进度表
| 图片 | 状态 | 结论行 |
|---|---|---|
```

## 断点续跑规则

用户说"继续"时：`read_document(path="generate/working_doc.md")` + `read_document(path="generate/qc-progress.md")`
→ 从第一个未完成图片继续阶段 2。qc-report.json 已有的条目不重复检查。阶段 3 的渲染由 run_skill_script 确定性完成。
清单文件若不存在则重跑阶段 1。
