<div align="center">

# 飞行桥

让 Codex 留在设备上持续工作，你只需要打开飞书。

</div>

## 我们的宗旨

越接近通用的 AI，越应该用最自然的方式协作。<br>
协调 Codex 项目，最符合人类认知规律的方式，就是**聊天软件**。<br>
**飞书**，是其中实际体验最好的国内方案。我们致力于推动它。

## 我们的功能

在启用多模型组的主机，可用同一个飞书机器人切换 Codex / Claude Code，或请两方独立回答同一问题。见[口令、共享日志与交叉印证](../docs/13-model-groups.md)。

<p>
<strong>01 / 不同设备</strong>&ensp;在飞书里协调不同设备上的 Codex<br>
<strong>02 / 状态同步</strong>&ensp;飞书任务中的思考状态、进展与计划，可通过飞书卡片及时同步<br>
<strong>03 / 文件流转</strong>&ensp;支持上传文件、图片和视频；任务完成后，Codex 会发来必要的图片、文件和视频<br>
<strong>04 / 无需梯子</strong>&ensp;没有梯子，也能流畅使用 Codex<br>
<strong>05 / 原生引用</strong>&ensp;群聊和私聊的进度与回复自动引用本轮提问，排队和长回复保持关联
</p>

## 我们的承诺

<p>
<strong>01 / 放心使用</strong>&ensp;不植入病毒，不加入恶意指令<br>
<strong>02 / 真实稳定</strong>&ensp;每人每天 100+ 轮次对话，持续稳定运行<br>
<strong>03 / 无限 DIY</strong>&ensp;特别功能都可以交给 Agent 快速实现，DIY 空间没有上限
</p>

## 使用方法

<p><strong>10min · 无门槛</strong>&ensp;使用 Codex-5.6 或更高水平的 AI Agent 模型，拉取当前项目并遵循指令即可。</p>

<p align="center">
  <img src="showcase/assets/feature-multi-device.png" width="32%" alt="多端协作，随时继续对话">
  <img src="showcase/assets/feature-progress-report.png" width="32%" alt="实时汇报，进度计划可见">
  <img src="showcase/assets/feature-image-download.png" width="32%" alt="图片处理，完成即可下载">
</p>

<div align="center">

如果它帮到了你，欢迎点亮 ⭐ Star。

</div>

## 可选：Codex 周额度后的 API 备用

默认关闭。开启前确认供应商侧可用的实际金额上限（或专用预付费余额），以及所选群的题面和项目数据允许由该提供方处理。按正常版本发布流程，在不打断活动任务的窗口修改配置。可以列出具体飞书群 ID；若明确授权本机所有现有和未来绑定群，可使用 `all_chats = true`，此时 `chat_ids` 必须为空：

```toml
[weekly_fallback]
enabled = true
all_chats = false
chat_ids = ["oc_example"]
max_turns_per_week = 3
```

将仅含密钥的一行文本保存在桥配置文件同目录的 `weekly-fallback-4router.key`（当前服务用户拥有，权限 `0600`，禁止链接）；不要把密钥填入 TOML 或覆盖官方 Codex 登录。备用使用 4Router 的 AppCodex Responses 接口、`gpt-6.2-sol`、`low`，不开 Fast。每个官方周窗口的启动上限在本机数据库中跨群持久化；一次代理任务可能产生多个推理请求，轮数不是金额上限。

- 仅对已配对所有者发在所选且工作目录已授权的绑定群的纯文本新消息生效。全群模式不修改各群模型组；Claude 任务、私聊、转发/引用、附件、跨组代答与普通断网或 429 都不会触发。
- 只在官方 CLI 确认 ChatGPT 登录、周窗已用完且明确不可继续时选备用。查询只读、按需缓存，不消耗模型推理；下一条任务重新按相同门禁选路，恢复后回订阅。不中断进行中的任务，不跨渠道重放已提交的任务。
- 回复和共享日志标明备用。固定在原工作目录，保留同群、排队和原生引用。备用使用自己独立的 Codex 历史，只读必要的已授权项目日志，不传送订阅侧历史；因此不等同于逐 token 续接原会话。允许在原权限范围内使用工作区及本轮交付目录，不继承全盘权限、Fast 或主服务环境。附件投递仍遵守既有目录授权；备用进行中可停止，追加按新任务排队。
- 需固定并实际验收支持自定义权限配置的官方原生 Codex CLI。若后备凭据不可用、达到本机轮数上限或额度证据缺失，不外发。若后备已选路但结果未知，保留原消息记录并报告待确认，不自动重试。
