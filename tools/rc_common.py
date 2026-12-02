# -*- coding: utf-8 -*-
"""复刻流程的共享底座（rc_* 全族共用）。

与 tools/rv_* 的关系：
  · rv_* 是「反推」——把视频拆成分镜表与提示词包，终点是文本；
  · rc_* 是「复刻」——把视频按段替换后重新生成为成片，终点是视频。
  两者共用同一套切分/取证/ffprobe 基座与本文件的配置层。

本模块只放确定性逻辑：读配置、算帧数、映射路径。不猜语义、不调模型。

帧数补齐规则（H3 系模型的硬约束，不是本项目的选择）：
  可生成帧数 = 22 + 17n（22 / 39 / 56 / … / 362）。
  段原始帧数必须抬到不小于它的最小可生成值，多出来的尾巴在组装时裁掉。

退出码（对齐 references/cli-contract.md）：0=成功, 1=校验失败, 2=用法/环境错误。
"""
import json
import sys
from pathlib import Path

FFMPEG_NAMES = ("ffmpeg", "ffprobe")
FRAME_BASE = 22        # H3 可生成帧数起点
FRAME_STEP = 17        # H3 可生成帧数步长
FRAME_MAX = 362        # H3 单段上限
SEG_DIGITS = 3         # 段号位数（001…）

# 老复刻包把「两人同框」写成 一号二号 一个词。支持它只为让老包能原地迁移，
# 新项目请在 role 里用逗号分隔角色名。
LEGACY_PAIR_ROLES = {"一号二号": ["一号", "二号"]}

# 场景重绘标记：该段要生成，但画面里没有人。用于「全片统一走模型生成、
# 统一画质与帧率」的场景（黑场、纯空镜、无人建筑镜头）。写进 role 字段，
# 与角色名互斥——不要把它和角色名写在同一个 role 里。
SCENE_ROLE = "__scene__"


class ConfigError(Exception):
    """配置缺失或自相矛盾。调用方转成 exit 2 并说明哪一项。"""


# ---------------------------------------------------------------- 帧数规则

def pad_frames(original, cap=FRAME_MAX):
    """原始帧数 → 不小于它的最小可生成帧数。

    这是 H3 硬约束的唯一实现处：任何需要「补齐后帧数」的地方都调这里，
    不要在别处重新推公式。
    """
    if original < 1:
        raise ValueError(f"帧数必须为正：{original}")
    if original > cap:
        raise ValueError(f"{original} 帧超过单段上限 {cap}，应拆段")
    n = 0
    while FRAME_BASE + FRAME_STEP * n < original:
        n += 1
    return FRAME_BASE + FRAME_STEP * n


def is_valid_frames(frames):
    """帧数是否落在 H3 可生成档位上。"""
    return (FRAME_BASE <= frames <= FRAME_MAX
            and (frames - FRAME_BASE) % FRAME_STEP == 0)


# ---------------------------------------------------------------- 配置加载

def default_config_path(root):
    return Path(root) / "replica.json"


def load_config(root):
    """读 replica.json。缺文件或字段不全直接抛 ConfigError，不做默认猜测。"""
    p = default_config_path(root)
    if not p.is_file():
        raise ConfigError(
            f"缺少 {p.name}。用 `python tools/rc_init.py <视频>` 建项目，"
            f"或参考 tools/replica.example.json 手写。")
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"{p.name} 不是合法 JSON：{e}")
    for key in ("segments", "fps", "audio_offset"):
        if key not in cfg:
            raise ConfigError(f"{p.name} 缺少必填项：{key}")
    segs = cfg["segments"]
    if not isinstance(segs, list) or not segs:
        raise ConfigError(f"{p.name}.segments 必须是非空数组")
    for i, s in enumerate(segs):
        for key in ("id", "frames"):
            if key not in s:
                raise ConfigError(f"{p.name}.segments[{i}] 缺少 {key}")
        if not isinstance(s["frames"], int) or s["frames"] < 1:
            raise ConfigError(f"{p.name}.segments[{i}].frames 必须是正整数")
        s.setdefault("role", "")          # 空 = 该段用原片，不生成
        s.setdefault("source", "")        # 空 = 按 id 在源目录里找
    cfg.setdefault("audio_source", "")    # 空 = 用原视频自带音轨
    cfg.setdefault("backend", {})
    cfg.setdefault("output", {})
    return cfg


# ---------------------------------------------------------------- 路径解析

def roles_of(cfg):
    """{段号: [角色…]}；role 为空表示该段不需要生成。

    支持三种写法：
      "甲,乙" / "甲/乙"      → 两个角色（推荐，角色名里不要带分隔符）
      "一号二号"             → 兼容老复刻包的固定写法，拆成 一号 + 二号
      SCENE_ROLE             → 场景重绘：该段要生成，但画面里没有人，
                               所以不绑定任何参考图、不做角色校验
    """
    out = {}
    for s in cfg["segments"]:
        role = (s.get("role") or "").strip()
        if role == SCENE_ROLE:
            out[s["id"]] = []
            continue
        parts = [r.strip() for r in
                 role.replace("，", ",").replace("/", ",").split(",") if r.strip()]
        if len(parts) == 1 and parts[0] in LEGACY_PAIR_ROLES:
            parts = LEGACY_PAIR_ROLES[parts[0]]
        out[s["id"]] = parts
    return out


def is_scene_segment(cfg, seg_id):
    """该段是否是「场景重绘」——要生成，但画面里没有人。

    与 role 留空的区别：留空 = 直接用原片；场景重绘 = 仍交给模型生成，
    只是为了全片画质/帧率统一，不绑定参考图。
    """
    for s in cfg["segments"]:
        if s["id"] == seg_id:
            return (s.get("role") or "").strip() == SCENE_ROLE
    return False


def needs_generation(cfg, seg_id):
    """该段是否需要提交生成：有角色 或 声明为场景重绘。"""
    return bool(roles_of(cfg).get(seg_id)) or is_scene_segment(cfg, seg_id)


def role_names(cfg):
    """配置里出现过的所有角色名，按首次出现顺序去重。"""
    seen = []
    for roles in roles_of(cfg).values():
        for r in roles:
            r = r.strip()
            if r and r not in seen:
                seen.append(r)
    return seen


def dirs(root):
    """项目目录约定（复刻包内部结构）。

    2026-12-01 改名：补齐生成用→分段生成用、替换用参考图→角色替换参考图。
    老复刻包（--from-legacy）仍用原名，它的迁移路径在 rc_init.run_legacy 里单独认。

    两套 txt 分工不同，不能混：
      分段生成用/NNN.txt  源片中文描述（看片记录：逐秒写画面里有什么），给人读
      提示词/NNN.txt      生成提示词（中文单段 · 分号串联，喂 H3 模型），给模型读
    前者由 rc_init 出占位、agent 看片填；后者由 rc_plan 出骨架、agent 填。
    """
    root = Path(root)
    return {
        "src": root / "分段生成用",      # 段源片 + 源片中文描述 NNN.txt
        "prompt": root / "提示词",       # 生成提示词（中文单段）
        "ref": root / "角色替换参考图",
        "refprompt": root / "参考图提示词",   # 角色四视图提示词
        "out": root / "完成分段",
        "compare": root / "完成分段" / "对比",
        "final": root / "完成分段" / "最终组装",
        "trash": root / "完成分段" / "废弃",
        "state": root,
    }


def seg_source_path(root, cfg, seg):
    """该段的源视频路径。显式 source 优先，否则按段号前缀在源目录里找唯一一个。"""
    d = dirs(root)["src"]
    if seg.get("source"):
        p = Path(seg["source"])
        return p if p.is_absolute() else Path(root) / p
    hits = sorted(d.glob(f"{seg['id']} *.mp4")) + sorted(d.glob(f"{seg['id']}.mp4"))
    if len(hits) != 1:
        return None
    return hits[0]


def prompt_path(root, seg_id):
    return dirs(root)["prompt"] / f"{seg_id}.txt"


def ref_path(root, role):
    """角色参考图。扩展名不写死——同一角色留 png/jpg 都能认。"""
    d = dirs(root)["ref"]
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        p = d / f"{role}{ext}"
        if p.is_file():
            return p
    return None


def out_path(root, seg_id, ext="mp4"):
    return dirs(root)["out"] / f"{seg_id}.{ext}"


def state_path(root, backend):
    return dirs(root)["state"] / f"rc_state_{backend}.json"


# ---------------------------------------------------------------- 入口守卫

def require_tools(names=FFMPEG_NAMES):
    """缺外部命令返回名字列表；调用方 exit 2，不降级。"""
    import shutil
    return [n for n in names if not shutil.which(n)]


def utf8_stdout():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def selftest():
    """帧数规则与配置校验的单点回归。"""
    # 规则 1：补齐后帧数是最小的 22+17n 且不小于原值
    cases = [(1, 22), (22, 22), (23, 39), (36, 39), (39, 39), (40, 56),
             (48, 56), (56, 56), (57, 73), (140, 141), (141, 141), (362, 362)]
    for original, want in cases:
        got = pad_frames(original)
        assert got == want, f"pad_frames({original}) = {got}, 应为 {want}"
    # 边界：0 与超上限必须报错，不许静默夹紧
    for bad in (0, -1, 363):
        try:
            pad_frames(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"pad_frames({bad}) 应抛 ValueError")
    # 规则 2：档位判定与生成器一致
    for n in range(0, 21):
        f = FRAME_BASE + FRAME_STEP * n
        assert is_valid_frames(f), f"{f} 应是合法档位"
        assert not is_valid_frames(f + 1), f"{f + 1} 不应是合法档位"
    assert not is_valid_frames(FRAME_MAX + FRAME_STEP), "超过上限应判非法"
    # 规则 3：配置缺字段时抛 ConfigError 而不是 KeyError
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        try:
            load_config(root)
        except ConfigError:
            pass
        else:
            raise AssertionError("缺 replica.json 应抛 ConfigError")
        (root / "replica.json").write_text('{"segments": []}', encoding="utf-8")
        try:
            load_config(root)
        except ConfigError:
            pass
        else:
            raise AssertionError("segments 为空应抛 ConfigError")
        (root / "replica.json").write_text(
            '{"segments": [{"id": "001", "frames": 39, "role": "甲,乙"}],'
            ' "fps": 24, "audio_offset": 0}', encoding="utf-8")
        cfg = load_config(root)
        assert roles_of(cfg)["001"] == ["甲", "乙"], roles_of(cfg)["001"]
        assert role_names(cfg) == ["甲", "乙"], role_names(cfg)
        assert needs_generation(cfg, "001")
        assert not needs_generation(cfg, "999")
        # 规则 4：老包的复合角色名要拆成两人
        (root / "replica.json").write_text(
            '{"segments": [{"id": "001", "frames": 39, "role": "一号二号"}],'
            ' "fps": 24, "audio_offset": 0}', encoding="utf-8")
        cfg = load_config(root)
        assert roles_of(cfg)["001"] == ["一号", "二号"], roles_of(cfg)["001"]
        assert role_names(cfg) == ["一号", "二号"], role_names(cfg)
        # 空角色 = 用原片
        (root / "replica.json").write_text(
            '{"segments": [{"id": "001", "frames": 39, "role": ""}],'
            ' "fps": 24, "audio_offset": 0}', encoding="utf-8")
        cfg = load_config(root)
        assert not needs_generation(cfg, "001"), "空角色段不应要求生成"
        # 场景重绘：要生成，但没有任何角色（不绑参考图、不做角色校验）
        (root / "replica.json").write_text(
            '{"segments": [{"id": "001", "frames": 39, "role": "__scene__"}],'
            ' "fps": 24, "audio_offset": 0}', encoding="utf-8")
        cfg = load_config(root)
        assert needs_generation(cfg, "001"), "场景段应要求生成"
        assert roles_of(cfg)["001"] == [], "场景段不应有角色"
        assert is_scene_segment(cfg, "001"), "场景段标记应被识别"
        assert not is_scene_segment(cfg, "002"), "不存在的段不应误判为场景段"
        # 场景段不参与角色名汇总——它没有参考图
        assert role_names(cfg) == [], role_names(cfg)
    print("selftest PASS（帧数补齐 12 例 + 边界报错 + 档位判定 + 配置校验 + "
          "角色解析 + 场景重绘）")
    return 0


def main():
    and_ = None
    if "--selftest" in sys.argv:
        return selftest()
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
