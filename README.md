# iCloud Drive 单向同步脚本（P0 形态）

配套文档：`/Users/nickallen/Desktop/iCloud同步方案可行性评估.md`

## 一、它能做什么

在 Android / Termux 上，把 iCloud Drive 的文件**单向拉取**到本地目录：

- 远端新增 → 本地新增
- 远端修改（etag 变化）→ 本地覆盖
- 远端删除 → 本地不动（单向，绝不删本地文件）
- 不上传、不写云端、不碰照片/备忘录/通讯录

核心保护：**先写 `.part`，校验大小后原子 `os.replace`**。断电、断网不会留下半截文件。
纯 Python 3 标准库，无第三方依赖。

## 二、凭据获取（一次性，最关键的一步）

脚本不复刻苹果密码协议，直接复用你**在浏览器登录后的会话凭据**。

1. 电脑浏览器打开并登录：
   - 国内账号：`https://www.icloud.com.cn`
   - 国际账号：`https://www.icloud.com`
2. 打开开发者工具（F12）→ Network → 刷新页面，点任意发往 `icloud.com` 的请求。
3. 在 Request Headers 里找到并记录：
   - `X-APPLE-WEBAUTH-TOKEN`：整段值填入 `account.cookies.X-APPLE-WEBAUTH-TOKEN`
   - `Cookie` 头里的 `myacinfo=...`：值填入 `account.cookies.myacinfo`
4. 同一 Network 面板找发往 `...-webdav.icloud.com` 的请求，URL 路径第一段就是 **DSID**；
   或在 iCloud 账户设置页查看。填入 `account.dsid`。
5. 域名 `account.domain` 按账号归属选 `icloud.com.cn` 或 `icloud.com`，填错必然 403。

> 这类 Cookie 寿命通常只有数十分钟到数小时。本脚本负责"用完即用"，**不负责自动续期**。
> Cookie 失效时脚本返回码 3 并提示重新抓取，不会静默失败。

## 三、配置

```bash
cp config.example.json config.json
# 编辑 config.json，填入 domain / dsid / cookies
```

关键字段：

| 字段 | 含义 | 建议 |
|---|---|---|
| `webdav.shard` | 分片号，先留 `null`，跑 `--probe` 后回填 | 探测得到如 `1` 表示 `p01` |
| `webdav.root_path` | 同步根的远端路径 | 支持 `{dsid}` 占位符，如 `/{dsid}/Principal` |
| `webdav.candidates` | 探测用的入口路径候选 | 官方文档无定论，保留默认三条即可 |
| `local.target_dir` | 本地落盘目录 | 脚本以 `root_path` 为基准映射子路径 |
| `behavior.request_interval` | 请求间隔（秒） | ≥0.3；风控敏感时调到 1.0 |
| `behavior.max_daily_requests` | 单日请求上限 | 默认 5000，触发即停 |
| `behavior.restore_mtime` | 把远端修改时间写回本地 | 默认 true |

## 四、运行

```bash
# 1) 探测分片与入口（不需要改配置就能验证凭据是否有效）
python3 icloud_dav_sync.py --config config.json --probe

# 2) 干跑：只列差异，不写任何文件。先跑这个核对差异清单
python3 icloud_dav_sync.py --config config.json --dry-run

# 3) 正式同步
python3 icloud_dav_sync.py --config config.json
```

`--probe` 输出示例：`{"shard": "p01", "root_path": "/123456789/Principal"}`
把 `shard` 的 `1` 回填到 config.json 的 `webdav.shard`。

结束时输出统计：`{"added": 3, "updated": 2, "skipped": 41, "failed": 0, "dirs": 7}`

## 五、返回码（便于脚本判断）

| 码 | 含义 | 处理 |
|---|---|---|
| 0 | 成功 | — |
| 2 | 配置/协议错误 | 看日志，多为入口路径或分片不对 |
| 3 | Cookie 失效（401/403） | 重新抓 Cookie 与 token |
| 4 | 触发单日请求上限 | 次日再跑或调低并发 |
| 130 | 用户中断 | — |

## 六、Termux 部署要点

```bash
pkg install python
termux-setup-storage      # 授权访问 /sdcard
cp -r iCloudDriveSync /sdcard/Download/
# target_dir 设为 /sdcard/Download/iCloudDrive
```

HyperOS 后台管控严格，需同时做三件事，否则定时任务会被杀：

1. 设置 → 应用 → Termux → 电池：**不限电 / 忽略电池优化**
2. 加入后台运行白名单、自启动白名单
3. 用 `termux-job-scheduler` 或 `cron` 30 分钟触发一次；失败用 Termux:API 发通知

## 七、已知边界

- **不自动续期 Cookie**：这是可行性评估里判定的头号风险。若实测存活 < 2 小时，本工具退化为"每周手动更新凭据"的半自动档。
- **入口路径属经验值**：`/{dsid}/principal/` 是否可用必须在你的账号上实测。`--probe` 会依次尝试三条候选；全失败则文档中的技术前提不成立。
- **不删除本地文件**：远端删文件后本地副本会保留，如需清理需人工介入。
- **频率阈值未知**：默认 0.3s 间隔 + 单日 5000 上限是保守估计，不是苹果公开数据。首次建议用小号跑 24h 观察验证码次数。

## 八、离线自测

不需要账号即可验证脚本核心逻辑：

```bash
python3 selftest.py
```
