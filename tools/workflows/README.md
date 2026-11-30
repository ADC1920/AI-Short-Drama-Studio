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

这两个工作流**不是本项目原创**，来自 B 站 UP 主 **wuwukasi**（<https://space.bilibili.com/670281046>）：

- 原出处按作者要求保留在工作流内的署名层（`Label (rgthree)` 节点）与邀请链接，未删除。
- 作者授权：允许学习、改造、分发，**必须保留署名与来源**；实质性改造要注明原作者、来源和改动。
- 本项目所做的改动：仅重命名文件、把它接入 `rc_submit.py` 的本地后端并记录适配参数（`node_subst` / `enum_fallback` / `frames_unit`）。工作流内部的采样、调度与结构未改。

**入仓脱敏**（用户要求「不得包含任何敏感信息」）。保留与移除的界线按作者授权划：

| 项 | 处置 | 理由 |
|---|---|---|
| 作者署名 `By:wuwukasi`、B 站主页链接、输出文件名里的 `by_wuwukasi` | **保留** | 作者授权明确要求保留署名与来源，删除即违反授权 |
| RunningHub 个人主页链接（含用户 ID `2071631652…` 与 `inviteCode=rh-v1565`） | 改为站点首页 `https://www.runninghub.cn` | 邀请码属个人推广标识 |
| 示例素材名（`mecha_dragon_lightning.png`、`1.【孤独摇滚】喜多跳舞…`、`裁剪 (1).png`、`Image (21).png`） | 改为 `reference.png` / `source.mp4` 等通用占位名 | 文件名含第三方作品与作者名 |
| `fullpath` 字段（作者本机绝对路径 `<盘符>:\<作者目录>\...`） | 删除 | 本机路径泄露 |
| 工作流标题 `替换挂机用H3工作流` | 改为 `通用视频复刻工作流 H3` | 原名为该单片定制时的叫法 |
| 节点坐标长浮点数、噪波随机种子 | **保留** | 是运行必需参数，不是个人标识（扫描器会把小数位误判为手机号／ID） |

`h3-text-to-video.json` 另有 2 处 `fullpath`（`/data/ComfyUI/personal/<会话ID>/output/...`，含会话标识），同样已删。

脱敏后复核（两份都跑过静态体检）：

| 文件 | 节点 | 转 API 后 | 缺节点 | 悬空引用 |
|---|---|---|---|---|
| `h3-generic-video-replica.json` | 152 | 49 | 无 | 无 |
| `h3-text-to-video.json` | 101 | 27 | 无 | 无 |

如需在自己的成片中二次发布，请按作者要求标注来源。
