# workflows/ · 实测可用的 ComfyUI 工作流

本目录收两个**已在本机实跑出片**的 ComfyUI 工作流（UI 格式 `.json`），配 `rc_submit.py` 的 `backend.kind = local` 使用。

`rc_submit` 能直喂 UI 格式——它内置转换层（Reroute / GetNode / SetNode 回溯、mode=4 旁路直通、PASSTHRU 穿透、`%date%` 令牌清理、按 `/object_info` 签名过滤前端 widget）。不需要先用 ComfyUI 导出 API 格式。

## 两个工作流

| 文件 | 名称 | 形态 | 输入 | 输出 | 实测耗时 |
|---|---|---|---|---|---|
| `h3-generic-video-replica.json` | 通用视频复刻工作流 H3 | 视频替换 | 源视频 + 参考图（1–2 张）+ 提示词 + 帧数 | 换人后的同动作视频 | 39 帧约 2 分钟 |
| `h3-text-to-video.json` | 图生视频工作流 H3 | 图生视频 | 参考图（3 张）+ 提示词 + 时长（秒） | 新生成的视频（含音轨） | 277 帧约 8 分钟 |

两者都基于 MiniMax H3 双阶段采样（低分辨率 → SelfLift 1.7× 拉升 → 高分辨率），产出带 AAC 音轨。

## 配置样例

见 `replica.local.example.json`。实测过的关键项：

### 通用视频复刻（h3-generic-video-replica）

```json
"backend": {
  "kind": "local",
  "workflow": "tools/workflows/h3-generic-video-replica.json",
  "nodes": {},
  "node_subst": {
    "ResizeShortestToNode": {
      "to": "ResizeImagesByShorterEdge",
      "rename": {"image": "images", "size": "shorter_edge"}
    }
  },
  "enum_fallback": {"nvidia_rtx_vsr": "lanczos"},
  "frames_unit": "frames"
}
```

`nodes` 留空即可——按 class_type 自动推断：提示词 `138`（PrimitiveStringMultiline）、帧数 `343`（INTConstant，title=总帧数）、视频 `144`（VHS_LoadVideo）。

两条必需适配（不配就跑不动，原因见下节）：

- `node_subst`：本机没装 `ComfyUI-LogicUtils`（`ResizeShortestToNode` 属于它）。替换节点的输入名也不同，必须带 `rename`，否则报 `required_input_missing`。
- `enum_fallback`：工作流的 `ImageResizeKJv2` 用了 `nvidia_rtx_vsr`。这个值在节点签名里**列着**，但运行时要 `nvvfx` 库——本机没装，会在跑一半时 ImportError。所以降级必须显式声明，不能靠「值是否合法」判断。

### 图生视频（h3-text-to-video）

```json
"backend": {
  "kind": "local",
  "workflow": "tools/workflows/h3-text-to-video.json",
  "nodes": {"prompt": "263", "frames": "259", "refs": ["49", "50", "51"]},
  "frames_unit": "seconds",
  "enum_fallback": {}
}
```

这个工作流的节点号要显式写：提示词不在 `MiniMaxH3ReferenceToVideo` 的 `prompt` 字段上（那里被上游 `Text` 节点连线覆盖，改了不生效），真正落点是 `263`；帧数由 `259`（PrimitiveFloat，单位**秒**）经 `ComfyMathExpression` 自动凑到 `17n+5` 档位。

`frames_unit: "seconds"` 必须写——填成帧数会让时长差 fps 倍。

## 本机环境差异（跑之前先确认）

| 项 | 值 |
|---|---|
| ComfyUI | `0.46.4`，默认 `http://127.0.0.1:8188` |
| 缺插件 | `ComfyUI-LogicUtils`（已用 node_subst 绕过） |
| 缺库 | `nvvfx`（已用 enum_fallback 绕过） |
| 模型 | `dmad_minimax_h3_4step_full_critic_comfyui.safetensors` 需在 `models/loras/` 根下；工作流里写成 `h3\...` 会被自动纠错 |

换机器时先跑一次静态体检：

```bash
python tools/rc_submit.py <项目> status   # 会先报缺节点/缺密钥
```

## 来源与授权

这两个工作流**不是本项目原创**，原作者为 B 站 UP 主 **wuwukasi**（<https://space.bilibili.com/670281046>）。

**作者原始条款**（`总体使用规则.md` 第 7 节）要求：允许学习、改造、分发，但必须保留署名与来源；署名标记（含输出文件名里的 `by_wuwukasi`）列为不可删除的暗水印。

**本仓库当前状态**：按本仓库所有者（ADC1920）的明确指令，`h3-generic-video-replica.json` 已移除全部署名标注节点与输出文件名中的署名，以纯净节点形式入库。

这意味着本仓库内该文件**不满足原作者条款中「保留署名与来源」的要求**。使用者需自行知悉并承担相应责任。若要合规使用或再分发，建议：

1. 向原作者取得书面许可；或
2. 使用带完整署名的原版（作者发布于 B 站），自行按 `backend.node_subst` / `enum_fallback` 配置接入本项目。

本项目所做的技术改动（不影响授权状态的部分）：把工作流接入 `rc_submit.py` 的本地后端，并记录适配参数（`node_subst` / `enum_fallback` / `frames_unit`）。工作流内部的采样、调度与结构未改。

---

## 变更记录

| 日期 | 改动 |
|---|---|
| 2026-11-30 | 初版入仓：保留全部署名层与推广链接，清掉 6 处 `fullpath`（作者本机路径与会话 ID） |
| 2026-11-30 | 全面脱敏：移除邀请码/用户 ID/示例素材名，改名「通用视频复刻工作流 H3」 |
| 2026-11-30 | 按仓库所有者指令移除全部署名标注节点与 `by_wuwukasi` 输出前缀（152→145 节点） |
