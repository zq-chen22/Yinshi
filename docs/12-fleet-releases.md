# 多主机统一发布与无损迁移

仅需共享源码、或主机之间不能 SSH？见[通过 GitHub 协作](14-github-handoff.md)。生产定时器只跟随 stable，不会因为默认分支新增候选源码而自动切到 candidate。

## 仅升级桥代码

已完成模型策略迁移的节点，后续功能发布在私有inventory设置
`preserve_runtime_settings = true` 和 `preserve_codex_runtime = true`（JSON使用布尔值）。
前者保留全局及各对话模型、思考强度、Fast、权限和用户偏好，不重新应用旧迁移策略；
后者核对当前完整CLI与构建包的版本和全量指纹一致，保留原CLI目录和链接。
版本不匹配、组件缺失或执行宿主离线闭环失败时停止暂存，不冒充兼容。
不要把这两个保留选项用于首次迁移或需要单独授权CLI升级的节点。

构建支持detached工作树，仅凭不可变tag导出Git bundle，不要求创建临时分支。
构建和暂存均校验完整官方runtime、代码宿主及资源，并执行不调用模型的JavaScript与嵌套工具往返；
主二进制加手写manifest不能通过。暂存完成仍不等于服务已加载，必须排空后再核进程与status回复。

Codex CLI 0.177.3 的代码宿主默认使用 gRPC stdio；旧版仍走原生长度前缀协议。
两种门禁均要求真实工具回调和结果回读，不能用版本号或模型目录代替；
不改变其它节点的固定版本、凭据和现有模型档位。

如 CLI 升级涉及 SQLite schema 迁移，可在本机发布请求用 `codex_sqlite_home`
指向桥状态目录内预先准备的私有 SQLite 目录。新服务及辅助任务使用该目录，
回退恢复旧服务原有环境；不迁移登录文件，也不替换飞书桥的消息数据库。

唯一源码仓库为 `https://github.com/zq-chen22/Yinshi`。不要再从独立旧仓库部署，
也不要在正在运行的 source 或 site-packages 中修改代码。正式运行包必须来自
不可变 release tag，并记录完整 Git SHA、桥版本和 Codex CLI 版本。

## 统一的代码与独立的主机状态

- 同一发布包包含中文停止/追加、富文本附件解析、群协作者授权、持久收发、
  任务恢复、图片代理、统计及心跳模块。镜像由 SSH 分发，节点不必访问 GitHub。
- App Secret、配对、host_id、数据库、Codex 登录和文件全部保留在各自节点。
- 主机名称、网络代理、工作区授权范围、统计错峰、外部心跳 URL 是本机配置，
  不复制其他节点的配置，也不以统一能力为由扩大工作区权限。
- 迁移现有私有部署时 `data_retention_days=0`，不引入新的历史删除政策。

## 模型策略

配置支持 `random_model`、`random_reasoning_effort`、`random_service_tier`，对标题
包含 random（忽略大小写）的新对话生效。其他新对话继承桥的普通默认值。
每个对话的显式 `/model`、`/effort`、`/fast` 仍有最高优先级。

首次迁移会用一个明确的 `policy_revision` 修改所有已有对话的模型、强度和
速度，保留权限和历史。相同 revision 在后续更新中不重复覆盖用户新选择。
每次切换前读取真实 `model/list`，核实两种模型、强度以及 Fast 层级可用。

## 发布与同步

1. 在 Yinshi 分支开发，完整测试、检查配置模板、打 wheel、扫描待发布内容。
2. 更新 `deploy/stable.json` 的桥/CLI 版本及新 tag；提交源码并发布不可变 tag。
3. 创建 Git bundle、wheelhouse 和逐文件 SHA-256 清单，不包含任何用户数据。
4. `fleet-controller.py reconcile` 经已有、严格校验主机密钥的 SSH 别名分发。
5. 节点在本机 `releases/<sha>` 建立 detached Git worktree 和独立 venv。
6. 用户 timer 检查持久队列；有活动任务或待投递结果时延期，不杀掉当前任务。
7. 持续空闲后才停止旧桥；旧桥的 graceful drain 防护检查与停止之间的新消息。
8. SQLite backup API 在服务停止后生成本机一致性备份。切换只更改运行目录和
   ExecStart，保留原服务的环境文件、代理及配对。
9. 短暂以 KillMode=process 停止旧主进程，避免清理仍有研究用途的后台子进程；
   新服务恢复原来的 mixed 行为。后台研究工作应逐步移到独立用户 service。
10. 核对新 MainPID 的运行路径、active 状态、版本与模型策略，并持久投递部署通知。

控制节点定时从 Yinshi 读取 stable channel，比较所有节点实际 deployment.json。
节点断网时保持现有服务，下次连接再分发。缺少已验证的发布产物时拒绝自动
部署，不能下载一个未经测试的 main 然后冒充成熟发布。

## 运行命令

节点清单只放在控制主机的私有状态目录，示例字段：

```json
{
  "nodes": [{"alias": "local", "home": "/home/USER", "python": "/absolute/python3.12"}],
  "policy": {"model": "gpt-6.1-sol", "effort": "xhigh", "random_model": "gpt-6-astra", "random_effort": "ultra"},
  "policy_revision": "OWNER_APPROVED_REVISION",
  "artifacts_root": "/private/verified-release-artifacts"
}
```

```bash
python3 codex-feishu-bridge/scripts/fleet-controller.py reconcile \
  --repo /path/to/Yinshi --inventory /private/fleet.json
python3 codex-feishu-bridge/scripts/fleet-controller.py status \
  --repo /path/to/Yinshi --inventory /private/fleet.json
```

每个节点的 `codex-feishu-release-activate.timer` 等待空闲窗口；控制节点的用户
timer 定期执行 reconcile。控制主机离线时不会破坏其他节点已运行的版本。

## 回滚与边界

### 构建可重复验证的发布产物

发布者用组件 requirements.lock 准备对应 Python/CPU 平台的依赖 wheelhouse，
从提交的源码构建 bridge wheel；再校验 wheel 与 tag 逐文件一致并创建产物：

    python3 codex-feishu-bridge/scripts/build-fleet-artifact.py \
      --repo /path/to/Yinshi --tag bridge-vVERSION \
      --wheelhouse /private/wheelhouse \
      --cli-package /path/to/official/standalone/package \
      --output-root /private/verified-release-artifacts

cli-package 只能是含 codex-package.json 的官方无状态安装包目录，不是整个
CODEX_HOME。控制 timer 每小时第 20 分钟核对，节点每 30 秒等待空闲；这些检查
走 SSH/本机 SQLite，不消耗飞书 API 额度。既有统计 timer 错峰保持不变。
已安装的统计及桥心跳 job 的 ExecStart 随主服务指向同一发布包，环境变量不变。

### 同一账户只由一个节点统计额度

每日任务数是各主机的独立数据，应分别同步；Codex 账户额度可能由多个主机
共享，指定一个节点采样即可。从桥 0.4.2 起，两者可以独立启用：

```toml
[daily_stats]
enabled = true
quota_enabled = false
# spreadsheet_token、sheet_id 和 timezone 保留该节点已有值
```

额度负责人节点使用 `quota_enabled = true`（默认值，兼容已有配置）；其他节点
设为 false。关闭后仍计算今天/昨天的任务和长任务并更新共享汇总，但不调用
Codex 额度 API、不读写本机额度采样文件、不新增或更新额度列。既有额度列及
历史数据保留，读回验证会检查这些非本次写入列未改变。不要关闭整个每日统计
timer，否则该主机的任务数也会停止更新。

此项是节点配置，不是全局模型策略；后续统一发布不会覆盖各节点的额度分工。

### 回滚规则

- 保留原安装目录及私有未提交改动；不执行 reset --hard 或覆盖旧工作树。
- 启动失败时恢复配置与 systemd drop-in，并重新启动旧桥。
- 不把数据库备份直接覆盖回 live DB：这会丢失备份之后收到的消息。
- 本次迁移不删除群、不重建配对、不复制数据库、不强制切断活动 turn。
- 统计/外部心跳要运行仍需各节点拥有文档权限和独立监控 URL。代码能力统一
  不代表可以凭空获得外部服务授权。
