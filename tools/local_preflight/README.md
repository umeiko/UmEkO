# 无需内网部署，外部测试用

UmEkO 的 Python 代码预检。只读本地 Git 工作树和基线源码，不导入或执行项目代码，不连接服务，也不修改源码。发往 `main` 的 PR 和 `main` 推送都会运行 `codecheck` 作业。

## 使用方法

在仓库根目录，用 Python 3.10 或更新版本（Windows 可将 `python` 换成 `py -3`）：

```sh
python -m pip install -r tools/local_preflight/requirements.txt
python tools/local_preflight/check.py --base origin/main --new-only --fail-on warning --exclude-skill-sources
python tools/local_preflight/check.py --fail-on never --format json > preflight.json
python -m unittest discover -s tools/local_preflight -v
```

- 不加 `--base` 扫全仓受 Git 跟踪的 Python 源码。`--base origin/main` 扫与基线分叉以来变更的整个 Python 文件，包括已暂存和未暂存的修改；新文件须先 `git add -N` 或暂存。需要本地存在对应的基线引用和共同祖先。
- `--new-only` 比对同一检查器在基线和当前文件中的结果。跳过相同行上已存在的命中，即使该行因插入内容移动。Git 识别到的文件改名也参与映射。若修改函数体引入了定位在旧签名上的新问题，仍会报错。
- CI 的基线是 PR 目标提交或 `main` 推送前的提交。新增的 error 和 warning 阻断作业，格式类 convention 只报告。可去掉 `--new-only` 查看所选文件中的历史问题。
- 将上游同步到不同包名的仓库时，先保存目标仓库同步前的提交，再应用改名映射和适配补丁，并以该提交作为 `--base` 运行预检。导入根名、Cookie、令牌前缀、卷标和前端 meta 属于目标仓库的契约，在改名后的树上另做精确映射检查和部署冒烟测试。
- 可指定路径，如 `python tools/local_preflight/check.py umeko/server tests`。不扫描第三方环境、运行数据、未跟踪文件或符号链接。
- 默认任一级别命中退出 1；`--fail-on warning` 忽略仅有的格式告警，`--fail-on error` 只因错误返回 1；`--fail-on never` 只报告命中。工具环境或参数错误返回 2。
- 每条结果含相对路径、行、列、规则和级别，不展示源码、字符串或命中的身份内容。独立规则配置不读取项目的 lint 配置，也不接受行内禁用注释。
- 第一次安装只需公开的 Ruff 包；隔离环境可先准备它的 wheel 并从本地安装。扫描本身离线运行。
- 发版技能的 stdout 可能是宿主协议。单独检查服务和开发脚本时可加 `--exclude-skill-sources`；
  这只跳过技能包源码和打包使用的运行器模板，不跳过 `umeko/skills/` 中的服务运行时。
  默认仍扫描所有文件。诊断日志走 stderr，CLI 交互结果和结构化的 JSON 输出保持各自的接口。

## 检查项

| 编号 | 级别 | 检查 |
| --- | --- | --- |
| Q01 | error | `print()`、`sys.stdout.write()` |
| Q02 | error | 同个异常元组冗余捕获父类和子类 |
| Q03 | error | 相对导入 |
| Q04 | error | 测试源码中形似工号的标识（字母加八位数字） |
| Q05 | warning | 用 `type(value)` 与 `bool` 比较 |
| Q06 | warning | 函数内导入与模块层导入绑定重名 |
| Q07 | warning | 不使用 `self` 的实例方法 |
| Q08 | warning | 循环变量的延迟绑定 |
| Q09 | warning | 单个函数至少三个显式 `return`，不计其内部函数 |
| Q10 | warning | 浮点相等或不等比较 |
| Q11 | warning | 未直接由 `with` 管理的 `urllib.request.urlopen()` |
| Q12 | warning | `try` 保护体内的导入，提示人工确认名称是否可能未初始化 |
| Q13 | warning | 异常处理中重新抛异常且未指定 `from` |
| Q14 | warning | 绑定内置名或旧名称 `file` |
| Q15 | warning | 未使用的导入或局部赋值 |
| Q16 | warning | 非测试代码用 `assert`，以及在测试辅助函数中用 `assert server.started` 做启动检查 |
| Q17 | convention | 物理行超过 120 字符 |
| Q18 | convention | 模块超过 1000 物理行 |

这是静态预检，不是其他检查器的等价复刻。例如，Q04 识别形状，不验证身份；Q10 覆盖浮点字面量、直接转换和常见本地标注或赋值，不做跨模块类型推断；Q12 标出风险结构，不证明分支一定会引用未赋值的变量。Q02 识别 Python 内置异常的继承关系，不解析项目自定义异常。项目现有 CLI 协议输出、可选依赖等命中应按实际契约核对，而非机械替换。
