# wechat-collector

从本机**已登录的微信**只读导出群聊 / 私聊，生成 [wechat-cli](https://github.com/micoalida533-dotcom/wechat-cli) 可以直接导入的标准 JSONL 导出目录。

- **只读**：只读数据库，不发送消息、不修改微信数据；数据库密钥只在进程内存里使用，不落盘。
- **本机运行**：不上传任何聊天内容（只有装依赖时需要联网）。
- 需要 **Windows x64** + **微信 4.x 已登录**（`Weixin.exe` 在运行）+ **Python 3.10+**。
- ⚠️ 非腾讯官方工具，只用于导出**你自己账号、你有权处理**的聊天记录；可能违反微信用户协议，微信客户端升级后也可能失效——使用风险自担。

## 准备（一次性）

1. 安装 Python 3.10+（推荐 3.11）：<https://www.python.org/downloads/windows/> ，安装时勾选 **Add python.exe to PATH**。检查：`python --version`
2. 在解压目录建虚拟环境并装依赖（4 个包，版本锁定在 `requirements.txt`）：
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python -m pip install -r requirements.txt
   ```
3. 登录电脑版微信，保持 `Weixin.exe` 在运行。
4. 检查微信版本（可选）：
   ```powershell
   (Get-Item (Get-Process Weixin | Select-Object -First 1).Path).VersionInfo.ProductVersion
   ```
   实测版本：**4.1.15.13**。其它版本会打印警告但**仍会继续尝试（不阻断）**。

## 用法：本地网页控制台（推荐）

```powershell
.\.venv\Scripts\python collect.py web
```
然后打开 <http://127.0.0.1:8765/>（只绑定本机，不对外网开放）。页面四步：

1. **连接 wechat-cli**：填 wechat-cli 的路径（`...\wechat-cli\wechat-cli.cmd` 或 `...\wechat_cli.py`）和索引目录（例如 `D:\wechat-index`），保存。
2. **选会话**：`群聊` 页可直接搜；`私聊` 页必须输入关键词（备注名/昵称）才列出。勾选 → 保存选择。
3. **立即扫描**：导出选中的会话 → 调 `wechat-cli sync` 去重入库 → 删掉本次导出的副本。
4. **定时**（可选）：`每 N 分钟` 或 `每天 HH:MM,…` → 保存。用 Windows 任务计划（schtasks）跑，**网页关掉也会继续**；schtasks 不可用时会退回“内置定时器”（需控制台开着，页面会写明）。

数据都在仓库下 `data/`（`--data` 可改）：`config.json`（索引目录/wechat-cli 路径）、`selection.json`（选中的会话）、`state.json`（上次扫描结果/定时状态）、`exports/`（扫描时临时目录，成功后自动删）。

> 无新消息的那次扫描也算成功（`inserted: 0`，`duplicates: N`）。电脑休眠或微信没登录，那一轮会失败并在状态里写明，下一轮补上（按 `message_id` 去重，不会重复入库）。

## 命令行（不用网页也能跑）

```powershell
.\.venv\Scripts\python collect.py accounts                          # 看本机微信账号目录
.\.venv\Scripts\python collect.py sessions --kind group --match 关键词
.\.venv\Scripts\python collect.py sessions --kind direct --match 关键词
.\.venv\Scripts\python collect.py scan                             # 按 selection.json 扫一轮
.\.venv\Scripts\python collect.py status                           # 状态 + 上次扫描结果
```

- `--data 目录` 所有命令都支持（默认仓库下 `data/`）。
- 私聊必须带 `--match` 才列出（不会列全部好友）；服务号/系统号（`gh_` 开头等）已排除。
- 导出格式与群聊完全一致，只是 `kind` 为 `direct`。

## 旧版用法（v1.0，仍可用）

```powershell
# 1) discovery（只读 contact.db）
.\.venv\Scripts\python collect.py --season 17 --match 关键词 --out out
# 2) 导出
.\.venv\Scripts\python collect.py --season 17 --match 关键词 --groups out\discovery-<时间戳>.json --out out
# 3) 把整个 export 目录投进 wechat-cli 的 inbox 子目录，或直接 sync --source manifest.json
```

| 参数 | 说明 |
|---|---|
| `--season N` | 期号数字。按群名筛 `S1-N` / `第N期` 这样的名字；与 `--match` 至少给一个 |
| `--match 文字` | 群名包含的关键字 |
| `--account 目录名` | 微信账号目录名；默认自动选最近活跃的账号 |
| `--db-dir 目录` | 微信数据目录（含账号子目录的父目录）；默认自动探测 |
| `--out 目录` | 输出目录，默认 `.\out` |
| `--groups 文件` | discovery 清单**或**上一份 export 的 `manifest.json`；给了就执行导出 |
| `--list-accounts` | 列出本机可读的微信账号目录后退出 |

## 数据与安全

- **全在本机**：不联网（只有 `pip install` 那一步需要），不向任何地方上传。
- **密钥只在内存**：不改写微信数据、不把密钥写文件；导出的数据库临时缓存跑完即删；输出目录会尽量用 `icacls` 收紧为当前用户 + SYSTEM。
- **去重后不留重复**：扫描时导出 → `wechat-cli sync` 按消息 ID 去重入库 → 成功即删除本次导出副本。
- **授权范围**：只导出你自己的账号、你有权处理的群与私聊；不要导出别人的私聊。
- **只读**：不能发送、撤回、修改微信消息。
- 导出内容含真实聊天，请自行保管 `data/`、不要把 `data/` 打包发给别人。

## 常见问题

| 现象 | 怎么办 |
|---|---|
| `未找到微信数据库目录` | 先登录电脑版微信；或用 `--db-dir` 指到微信数据父目录（含 `xwechat_files` 的那一层，或 `xwechat_files` 本身） |
| `未检测到 Weixin.exe` | 打开并登录电脑版微信后再跑 |
| `尚未选择任何会话` | 先在网页里勾选并保存选择（或手写 `data/selection.json`） |
| `未配置索引目录或 wechat-cli 路径` | 网页第 1 步里填好并保存 |
| `wechat-cli sync failed` | 检查 wechat-cli 路径与索引目录是否正确、索引目录是否可写 |
| 微信版本不在已验证列表 | 工具会警告但继续；失败时请回退/升级微信，或改用 wechat-cli 离线导入已有导出文件 |
| 定时没跑 | 看 `collect.py status` 的 `schedule.registered`；若为 false 说明 schtasks 注册失败（改用内置定时器需控制台开着） |

## 许可与致谢

Apache License 2.0，见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

`vendor/reader.py` 修改自 [fanyuantaier/wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica)（Apache-2.0，固定提交 `c030e8f2b101143365d76c6a5546d8634e576cb7`，v1.2.4.2），改动见 `vendor/ORIGIN.md`。
