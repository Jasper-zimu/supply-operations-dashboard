# 供给运营指标看板

面向供给运营的 Windows 本地看板。可以导入有权限使用的数据，查看采购、缺品、发货、售后、供应商积分及周度商品负反馈。程序在本机浏览器中打开，数据保存在指定的数据目录。

## 下载后先跑起来

把源码解压到一个可写目录。在该目录打开 PowerShell，使用已安装的 Python 3.12 运行下面的命令。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-local.lock
.\.venv\Scripts\python.exe run_dashboard.py --data-dir "$PWD\本机数据"
```

浏览器会打开本机看板。新数据目录初次打开时为空。可在「数据与运行」查看各项导入和运行入口，先用自己有权使用的数据试跑。如果安装命令找不到某个锁定版本，先确认 Python 为 3.12，并使用团队正常访问的 Python 软件包源。

只想确认安装是否成功，可以运行以下自检。自检使用临时数据目录。

```powershell
.\.venv\Scripts\python.exe run_dashboard.py --self-test --no-browser
```

需要双击启动的 Windows 程序时，运行以下命令。构建完成后，项目根目录会生成 `启动看板.exe`。

```powershell
.\.venv\Scripts\python.exe tools/build_exe.py
```

## 自动取数需要的本机配置

手工导入可直接从页面开始。需要接入团队自动取数时，请先向对应数据负责人申请访问权限，然后在看板「数据与运行」里的自动更新设置填写自己的工作台目录和已确认的关键词规则工作簿。

| 来源 | 用途 | 本机配置 |
| --- | --- | --- |
| DM | 取得商品主档、门店货源、采购计划、订单和分类等文件的目录与签名下载链接 | 工作台目录下的 `credentials/dm_download.json`。填写自己的 DM 服务地址、允许访问的表编号及 API Key。Key 和服务地址也可分别通过 `WORKBENCH_DM_API_KEY`、`WORKBENCH_DM_BASE_URL` 提供 |
| OSS | 团队上游工作台可能有单独的 OSS 下载配置。看板当前自动取数走 DM 签名链接 | 只有上游流程明确需要时，在自己的工作台配置 OSS 账号及访问凭据，向源负责人确认使用的端点和存储空间 |
| SRM | 只读获取供应商合作身份、业务日历史和商管负责人 | 工作台目录下的 `resources/每日清单更新/config.json` 中配置 `postgres` 连接参数。私钥路径取工作台配置的 `files.srm_private_key` 或 `postgres.ssh_private_key`。数据库密码通过本机环境变量 `DAILY_CHECKLIST_POSTGRES_PASSWORD` 或本机的 `credentials/user_environment.json` 提供 |

下方是 DM 配置结构。空值是占位符，使用者应填写数据负责人提供的参数。表字段根据需要启用。

```json
{
  "base_url": "",
  "api_key": "",
  "tables": {
    "master": "",
    "store_supply": "",
    "new_plan": "",
    "legacy_plan": "",
    "new_orders": "",
    "legacy_orders": "",
    "categories": "",
    "suggestions": ""
  }
}
```

SRM 的 `postgres` 配置需要数据库名 `database`、数据库用户 `username`、数据库主机 `remote_host`、SSH 主机 `ssh_host` 和 SSH 用户 `ssh_username`。按数据负责人提供的值填写 `remote_port`、`ssh_port`、`schema` 以及私钥路径。`credentials`、数据库和业务明细请放在本机，勿提交到 GitHub。

## 用 AI 协助安装和排查

让 AI 从本说明及 `run_dashboard.py` 开始查看，再用以下文件定位问题。

| 问题 | 从这里看 |
| --- | --- |
| 看板打不开、启动或打包失败 | `app/launcher.py`、`tools/build_exe.py` |
| 自动更新或下载失败 | `app/automation.py`、`app/dm_downloads.py`、`app/remote_sources.py` |
| 负反馈、积分和余额 | `app/feedback.py`、`app/scoring_policy.py`、`app/supplier_score.py` |
| 前端界面和本机接口 | `frontend/`、`app/server.py` |

可以把脱敏后的报错和复现步骤发给 AI。需要新凭据或源数据权限时，由同事向对应的数据负责人申请。
