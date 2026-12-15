# Docker 部署

仓库根目录的 `Dockerfile` 构建单阶段 Linux 镜像，`compose.yaml` 用于单机部署。
默认使用公开的 Python 3.12 Debian slim 镜像和公共软件源。已打包前端、离线手册和管理 Skill，
运行时不需要 Node。镜像包含服务、PostgreSQL、OBS 和 Playwright 的 Python 依赖。

## 单机启动

在仓库根目录使用带 BuildKit 和 Compose v2 的 Docker。首次启动先准备运行配置。

```sh
cp docker.env.example docker.env.local
```

在 `docker.env.local` 填写 `UMEKO_ADMIN_USERNAME` 和 `UMEKO_ADMIN_PASSWORD`，限制文件读取权限。
容器入口在管理面开启时要求这两个值。它们只用于创建首个管理员，修改环境变量不会重置已有密码。
该文件已被 Git 和镜像构建上下文排除。生产环境可由部署平台直接注入环境变量和密钥。

```sh
docker compose up -d --build
docker compose ps
docker compose logs --tail 80 umeko
curl -fsS http://127.0.0.1:8080/health
```

| 入口 | 默认地址 | 首次使用 |
| --- | --- | --- |
| 管理面 | <http://127.0.0.1:9000/> | 登录，进入 Provider / Model 配置并激活模型 |
| 工作台 | <http://127.0.0.1:8080/> | 登录并发送一条测试消息 |
| 使用手册 | <http://127.0.0.1:8080/guide/> | 查阅管理操作与调用示例 |

Compose 默认只发布到宿主机回环地址。端口冲突时可在运行 Compose 的终端设置
`UMEKO_WEB_PORT` 和 `UMEKO_ADMIN_PORT`。要换用另一份运行配置，设置 `UMEKO_ENV_FILE`。
这三个变量用于 Compose 解析，放在容器的 `docker.env.local` 中不会改变端口映射或文件选择。
修改运行配置后用 `docker compose up -d --force-recreate` 重建容器。

## 镜像构建和流水线

可直接用 `docker build -t umeko:local .`，也可以把下面一行放入流水线的构建步骤。

```sh
sh .cloudbuild/build.sh
```

脚本在 Git 检出目录读取提交和分支，支持流水线传入 `BUILD_COMMIT`、`BUILD_BRANCH`。
分离头检出时建议传入实际分支。镜像名优先使用 `UMEKO_IMAGE`，否则使用
`${SERVICE_NAME}:${EDEVOPS_TIMESTAMP}`，缺省名称为 `umeko`，缺省标签为提交哈希。
推送制品、发布、不同环境的密钥注入和数据库变更流程由部署平台负责。

默认构建顺序为系统库、依赖清单和 uv、应用及静态资源、构建信息。
脚本默认启用 `--no-cache`，每次都会重装依赖。本地可用 `NO_CACHE=false` 复用未变化的层。
普通 `docker build` 和 Compose 默认允许缓存。构建只复制运行所需文件，不打包开发环境、会话和管理员技能库。

### 内网替换项

保持上述命令不变，在流水线里按需设置下列变量。直接运行 `docker build` 时，表格前六行对应同名
`--build-arg`。Compose 也可以从宿主环境读取 `BASE_IMAGE`、`SYSTEM_DEPS`、`RPM_EXTRA_PACKAGES`、
`LOCK_MODE` 和 `PYPI_INDEX_URL`。含认证信息的配置仅通过构建脚本的密钥文件挂载。

| 构建变量 | 作用 |
| --- | --- |
| `BASE_IMAGE` | 可替换为内网 Python 3.12 镜像，需提供 Python、pip、sh、可信 CA 和可用系统软件源 |
| `SYSTEM_DEPS` | 默认 `auto`，识别 apt、yum 或 dnf。可指定 `apt`、`rpm`，或为已备齐系统库的镜像选 `preinstalled` |
| `RPM_EXTRA_PACKAGES` | 追加发行版实际提供的包名，以空格分隔，例如中文字体和原生 7-Zip |
| `PYTHON`、`UV_VERSION` | 默认用 `python3` 安装固定版本 uv，可指定镜像内解释器的绝对路径及可用的 uv 版本 |
| `LOCK_MODE` | 默认 `frozen`，按仓库 `uv.lock` 安装。仅当构建环境需独立解析依赖时用 `resolve` |
| `PYPI_INDEX_URL` | 不含凭据的镜像源，供 pip 安装 uv 和 uv 解析项目依赖。锁文件中的外部下载地址无法访问时搭配 `LOCK_MODE=resolve` |
| `BUILD_NETWORK` | 脚本默认 `default`。构建机需要宿主网络且平台允许时可设为 `host`，仅影响构建步骤 |
| `PIP_CONF_FILE`、`UV_CONFIG_FILE` | 构建机上的 pip.conf 和 uv.toml 文件路径，脚本以 BuildKit secret 挂载，支持私有源及多源配置 |

多源的优先级、凭据和证书由构建环境维护。直接构建可使用
`--secret id=pip_conf,src=...` 与 `--secret id=uv_config,src=...`。
避免把令牌写进构建参数、镜像层或 Git。选择 `resolve` 时在构建层重新生成依赖解析结果，
不改宿主机锁文件，同一提交在不同时间可能解析出不同版本。发布时记录镜像摘要。

### 版本与验收

构建时将应用版本、提交、分支、UTC 时间写入镜像中的 `umeko/_build_info.json`。
管理员登录后请求 `GET /admin/v1/version`，经过代理时在前面加管理前缀。直接构建或 Compose
未提供 Git 参数时，提交与分支显示 `unknown`。多副本逐实例核对，避免只看到其中一台的版本。

可在有 Python、httpx 和 Docker Compose 的构建机上执行以下检查。脚本创建随机项目、回环端口、
临时凭据和独立卷，验证登录、版本、离线手册和容器重建后的配置，再清理该项目。全程无需模型或浏览器内核。

```sh
UMEKO_IMAGE=umeko:check sh .cloudbuild/build.sh
python scripts/docker/smoke.py umeko:check --commit "$(git rev-parse HEAD)"
```

## 部署到容器平台

入口为 `sh scripts/start-backend.sh`，以 UID/GID `10001:10001` 启动服务，日志由容器采集。
同一镜像可用于不同环境。由各环境注入 `UMEKO_*` 配置，独立服务无需宿主应用的环境选择脚本。

- **工作台和机器接口**使用容器端口 `8080`，管理面使用 `9000`。管理端口只开放给受控网络。
  仅提供用户服务时设置 `UMEKO_ADMIN_ENABLED=false` 并移除管理端口映射。
- **网关**将两个入口分别转发给对应端口。设置 `UMEKO_BASE_PATH`、独立的 `UMEKO_ADMIN_BASE_PATH`
  和用户服务的完整 `UMEKO_PUBLIC_URL`。后者的路径须与用户前缀一致。代理转发前各移除一次前缀，
  保留子路径和查询参数，关闭 SSE 缓冲。容器健康检查直连 `8080/health`，外部探针带对应前缀。
- **持久化**将可写卷挂到 `/var/lib/umeko`。使用宿主目录或 PVC 时预先授予运行 UID 读写权限。
  默认 `data/` 保存 SQLite、会话及信任记录，`skills/` 保存管理员技能库，`sevenzip/` 保存运维安装的程序，
  `output/` 用作工作目录。避免用空目录覆盖镜像内的 `/opt/umeko`。
- **多副本**按 [PostgreSQL 多副本](deployment.md#postgresql-replicas) 配置同一数据库、共享数据卷和技能库。
  单机 Compose 里的命名卷只在本机有效。运维文件床可单独启用，不能让不同实例共享工作区。
  [无共享卷 OBS 模式](obs-replica-checkpoints.md) 目前只供隔离环境验证，需要空库和独立对象前缀。

## 复用宿主的文件床

独立容器在部署平台注入 `UMEKO_OBS_*` 和独立的 `UMEKO_ADMIN_FILES_OBS_PREFIX`，
可复用当前环境的桶。若由宿主 Python 服务挂载子应用，直接传入存储配置与取凭据的函数。
两种方式的接入示例、授权边界和验收步骤见[运维文件床](deployment.md#admin-filebed)。

## 运行时配置 Chrome

默认 Debian 镜像已装原生 7-Zip、中文字体和 Chromium 系统库。RPM 镜像需要按实际软件源补齐字体和
7-Zip，也可从[运维文件床启用 7-Zip](deployment.md#archive-support)。镜像不下载 Chrome。
服务启动和健康检查均不依赖浏览器内核。

1. 在部署平台注入运维文件床的桶、前缀、连接及凭据，见 `docker.env.example`。
   将适合目标系统和架构的完整内核包及批准摘要放到文件床。也可以使用预装的 Chrome 绝对路径。
2. 登录管理面，打开 **服务器文件 → 无头浏览器**，选择来源，点击 **测试启动**。
   确认命中实例与版本后启用并保存，检查工具权限。下一轮生效，无需登录容器或重启服务。
3. 每个实例首次使用时各自下载和校验。确保缓存目录允许执行程序。保留 Chromium 沙箱，
   为浏览器提供足够的共享内存，Compose 已设置 `512m`。若容器策略限制沙箱启动，
   由平台管理员审核并配置适配的 seccomp 策略，按实例复测。详见[无头浏览器部署](deployment.md#headless-browser)。

若平台已提供审核通过的 Chromium seccomp 配置，单机部署可将它放在宿主机上，
在仓库根目录另建 `compose.browser.local` 并引用实际路径。无需把策略文件复制到镜像里。

```yaml
services:
  umeko:
    security_opt:
      - seccomp=./chromium-seccomp.local
```

指定第二份配置启动 `docker compose -f compose.yaml -f compose.browser.local up -d`。
以后修改浏览器路径、切换已批准的内核版本都在管理面完成。

## 升级与回滚

启动升级前备份数据库和整个运行卷，保存当前镜像摘要。切换到目标代码后执行
`docker compose up -d --build`。核对版本、登录、会话文件和[技能安全门禁](deployment.md#skill-security-upgrade)。
若需回滚，核对数据库兼容性，必要时成套恢复备份及原镜像。
`docker compose down` 会保留命名卷，`docker compose down -v` 会删除卷中的运行数据。
