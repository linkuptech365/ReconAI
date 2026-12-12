# 财务对账平台 (Finance Web)

[English](README_EN.md) | 简体中文

基于 Flask + SQLite 的财务数据中心：统一导入银行流水、发票、成本等数据，按项目进行对账、拆分与入槽，并提供仪表板、数据备份与多主体管理。

## 主要功能

- **多业务主体**：在「系统设置」中维护业务主体、币种与品牌名称，数据按主体隔离。
- **数据导入**：支持 Excel / CSV 的银行流水、发票等导入；银行流水可启用 **AI 智能表头识别**（任意 OpenAI 兼容接口），并支持按主体配置的特殊导入规则。
- **项目画布**：卡片池、拆分、入槽、忽略与归档，**AI 推荐对账**只读推理，给出建议后由人工确认。
- **仪表板**：毛利润、纯利润等汇总卡片，按主体与币种展示。
- **数据备份**：每日自动热备份、保留天数轮转，管理员可在线手动备份、下载与恢复。
- **账号权限**：管理员 / 普通用户角色，管理员可新增用户与重置密码。

## 快速开始

环境要求：Python 3.10+（推荐 3.12）。

```bash
pip install -r requirements.txt
python app.py
```

启动后访问 <http://127.0.0.1:5000>。服务使用 waitress，默认只监听回环地址；需要对外访问时设置环境变量 `HOST=0.0.0.0`，生产环境建议前置 Nginx。

**首次登录**：用户名 `admin`，密码 `admin`。请登录后立即在用户管理中修改密码。

## 配置

所有配置均为可选。复制 `config.example.yaml` 为 `config.yaml`（已加入 `.gitignore`）后按需修改，配置文件路径也可通过环境变量 `FINANCE_CONFIG` 指定。

| 配置项 | 说明 |
| --- | --- |
| `database.path` | 数据库路径，默认 `data/finance.db`，不存在时自动新建。已有其他文件名的数据库请在此显式指定 |
| `brand` | 全新环境的品牌名称与副标题初始值 |
| `entities` | 业务主体初始化、默认主体与别名 |
| `import_profiles` | 按主体代号配置银行流水的表头行、列名映射与账户名称 |
| `backup` | 自动备份开关、时间、保留天数、目录 |
| `ai` | AI 表头识别的接口地址、模型与超时；密钥推荐用环境变量 `AI_API_KEY` |
| `security.secret_key` | 会话密钥；也可用环境变量 `SECRET_KEY`（优先级更高）。均未设置时自动生成并保存到数据目录 |

数据库路径解析顺序：`config.yaml` 的 `database.path` 优先，否则使用 `data/finance.db`。

## 部署

### Docker

```bash
mkdir -p config && cp config.example.yaml config/config.yaml
docker compose up -d --build
```

数据库、备份、上传文件和配置分别挂载到 `./data`、`./backups`、`./uploads`、`./config`，容器重建不会丢失数据。默认只对本机开放 `127.0.0.1:5000`。

### Windows 服务

以管理员身份运行 `install_service.bat`，通过 NSSM 将程序注册为开机自启的 Windows 服务；卸载运行 `uninstall_service.bat`。需要先安装 NSSM 并加入 PATH，详见脚本内提示。

### 构建发行包

```bash
python build_release.py            # 生成 dist/ 下的发行目录与 zip
python build_release.py --no-zip   # 只生成目录
```

发行包不含数据库、备份、上传文件、本地配置与调试脚本，新环境首次启动时会自动创建空库。

## 目录结构

```
app.py              应用入口
config.py           配置读取与数据库路径解析
core/               业务逻辑（对账、卡片池、备份、AI、认证等）
routes/             Flask 路由蓝图
templates/          页面模板
static/             前端静态资源
modules/            可扩展模块
build_release.py    发行包构建
Dockerfile / docker-compose.yml   容器部署
```

## 数据安全提示

- `data/`、`backups/`、`uploads/`、`config.yaml` 均已被 `.gitignore` 忽略，请勿提交真实业务数据。
- 升级前建议先在「设置 - 数据备份与恢复」中手动备份一次。
