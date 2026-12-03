# -*- coding: utf-8 -*-
"""复刻流程的共享底座（rc_* 全族共用）。

与 tools/rv_* 的关系：
  · rv_* 是「反推」——把视频拆成分镜表与提示词包，终点是文本；
  · rc_* 是「复刻」——把视频按段替换后重新生成为成片，终点是视频。
  两者共用同一套切分/取证/ffprobe 基座与本文件的配置层。

本模块只放确定性逻辑：读配置、算帧数、映射路径。不猜语义、不调模型。

帧数补齐规则（H3 系模型的硬约束，不是本项目的选择）：
  可生成帧数 = 5 + 17n，且 90 ≤ frames ≤ 345（90 / 107 / 124 / … / 345）。
  段原始帧数必须抬到不小于它的最小可生成值，多出来的尾巴在组装时裁掉。

  这组边界来自新一采工作流（viggle-first-pass-automation）条件节点的签名：
  QiuRemakeConditioning6Refs.frames = INT(default 124, min 90, max 345, step 17)，
  tooltip 明确为「17n+5」。旧值 22+17n / 362 属 YCNodes 体系，已随旧工作流弃用。
  下限 90 是硬门槛：短于 90 帧的内容模型按 90 帧出，多出的部分在组装时裁掉。

退出码（对齐 references/cli-contract.md）：0=成功, 1=校验失败, 2=用法/环境错误。
"""
import json
import math
import sys
from pathlib import Path

FFMPEG_NAMES = ("ffmpeg", "ffprobe")
FRAME_BASE = 5         # H3 可生成帧数公式起点（5 + 17n）
FRAME_MIN = 90         # H3 可生成帧数下限（节点签名 min）
FRAME_STEP = 17        # H3 可生成帧数步长
FRAME_MAX = 345        # H3 单段上限（节点签名 max）
SEG_DIGITS = 3         # 段号位数（001…）
MIN_SEG_SEC = 4.0      # 复刻分段时长下限（秒）。太短的段生成量翻倍、内容还是编的

# H3 工作流的原生生成帧率：新一采工作流第 19 号节点
# （PrimitiveFloat「统一输出帧率 · 24 fps」）与 63 号 VHS_VideoCombine
# 的 frame_rate 都取 24。生成帧率不等于它时，段源片会在工作流里被二次
# 重采样，段表帧号与生成内容错位——所以生成帧率默认取 24，
# 源片不是 24fps 时先把源片重采样成 24fps 中间片再切段。
GEN_FPS = 24
SRC_FPS_TOL = 0.01     # 源片帧率与生成帧率差超过此值才重采样（23.976 要重采样）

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
    """原始帧数 → 不小于它的最小可生成帧数（5 + 17n，夹在 90~345）。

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
    return max(FRAME_MIN, FRAME_BASE + FRAME_STEP * n)


def is_valid_frames(frames):
    """帧数是否落在 H3 可生成档位上（5 + 17n 且 90 ≤ frames ≤ 345）。"""
    return (FRAME_MIN <= frames <= FRAME_MAX
            and (frames - FRAME_BASE) % FRAME_STEP == 0)


def min_seg_frames(fps, min_sec=MIN_SEG_SEC):
    """分段时长下限换算成帧数：向上取整，并抬到 H3 生成下限之上。

    这是「分段不得短于 4 秒」的唯一换算处。向上取整不是保守——用
    round/int 都可能让边界镜头算出 95 帧（3.958s），下游再按帧切就是违规段。
    """
    return max(FRAME_MIN, int(math.ceil(float(min_sec) * float(fps))))


def max_gen_fps(cap=FRAME_MAX, min_sec=MIN_SEG_SEC):
    """还能合规的最大生成帧率。

    判据是 ceil(min_sec × fps) ≤ cap，即 4 秒换算成帧后仍装在单段硬上限里。
    超过它，任何切法都会要么超上限、要么跌破 4 秒——数学上无解，不是参数没调好。
    4s / 345 帧 → 86.25fps。
    """
    return cap / float(min_sec)


def needs_resample(src_fps, gen_fps=GEN_FPS, vfr=False):
    """源片要不要先重采样成生成帧率。

    VFR 源必转：可变帧率的时间轴无法用固定帧号切段，重采样顺便把它变 CFR。
    其余按容差判：23.976 与 24 差 0.1%，组装时会累积成秒级漂移，也要转。
    """
    if vfr:
        return True
    try:
        return abs(float(src_fps) - float(gen_fps)) > SRC_FPS_TOL
    except (TypeError, ValueError):
        return True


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


def min_seg_sec(cfg):
    """配置里的分段时间下限（秒）；未声明返回 None = 不做这项机检。

    rc_init 建的新包写 `min_seg_sec`；老包接管与手写配置可能没有这项，
    此时返回 None 让 rc_check 明确跳过并打 WARN，不假装查过。
    """
    v = cfg.get("min_seg_sec")
    return float(v) if isinstance(v, (int, float)) and v > 0 else None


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
    # 规则 1：补齐后帧数是最小的 5+17n 且不小于原值，且不低于 90 下限
    cases = [(1, 90), (5, 90), (89, 90), (90, 90), (91, 107), (96, 107),
             (107, 107), (108, 124), (120, 124), (124, 124), (141, 141),
             (192, 192), (240, 243), (344, 345), (345, 345)]
    for original, want in cases:
        got = pad_frames(original)
        assert got == want, f"pad_frames({original}) = {got}, 应为 {want}"
    # 边界：0 与超上限必须报错，不许静默夹紧
    for bad in (0, -1, 346):
        try:
            pad_frames(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"pad_frames({bad}) 应抛 ValueError")
    # 规则 2：档位判定与生成器一致——90..345 之间步长 17，下限之下不是档位
    for n in range(0, 21):
        f = FRAME_BASE + FRAME_STEP * n
        if f < FRAME_MIN:
            assert not is_valid_frames(f), f"{f} 低于下限 90，不应是合法档位"
            continue
        assert is_valid_frames(f), f"{f} 应是合法档位"
        assert not is_valid_frames(f + 1), f"{f + 1} 不应是合法档位"
    assert is_valid_frames(90), "90 是节点签名下限，必须合法"
    assert is_valid_frames(345), "345 是节点签名上限，必须合法"
    assert not is_valid_frames(362), "362 属旧 YCNodes 档位，新工作流不接受"
    assert not is_valid_frames(FRAME_MAX + FRAME_STEP), "超过上限应判非法"
    # 规则 3：4 秒下限换算——向上取整，不低于 H3 生成下限
    assert min_seg_frames(24) == 96, min_seg_frames(24)
    assert min_seg_frames(30) == 120, min_seg_frames(30)
    assert min_seg_frames(23.976) == 96, min_seg_frames(23.976)   # 95.9 → 96
    assert min_seg_frames(25) == 100, min_seg_frames(25)
    assert min_seg_frames(1) == FRAME_MIN, "极低帧率时不应低于 H3 下限 90"
    assert min_seg_frames(24, 6.0) == 144, min_seg_frames(24, 6.0)
    # 规则 4：生成帧率可行为上限——4 秒换算成帧后必须装进单段硬上限
    assert abs(max_gen_fps() - 86.25) < 1e-9, max_gen_fps()
    assert min_seg_frames(86) <= FRAME_MAX, "86fps 仍应可行"
    assert min_seg_frames(87) > FRAME_MAX, "87fps 应超上限（数学无解）"
    assert GEN_FPS == 24, "生成帧率默认值应与 H3 工作流原生帧率一致"
    # 规则 5：源片要不要重采样
    assert not needs_resample(24, 24), "同为 24fps 不应重采样"
    assert not needs_resample(24.0, 24.0), "浮点 24.0 与 24 等同"
    assert needs_resample(30, 24), "30fps 源片必须重采样"
    assert needs_resample(120, 24), "120fps 源片必须重采样"
    assert needs_resample(23.976, 24), "23.976 与 24 差 0.1%，会累积漂移，要重采样"
    assert needs_resample(24, 24, vfr=True), "VFR 源必转（时间轴不可按固定帧号切）"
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
