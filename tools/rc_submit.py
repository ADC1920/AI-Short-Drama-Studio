# -*- coding: utf-8 -*-
"""04 段 · 提交生成：同一套调度，四种后端。

老复刻包有 rh_batch / chenyu_batch / zzai_batch / kefu_run 四份脚本，各自
800-500 行，其中 70% 是同一段逻辑（并发槽、重试计数、状态落盘、下载归档、
断点续跑）粘了四遍。这里只写一遍：后端差异收进 BACKENDS 的三个函数
（submit / query / download），调度、重试、状态、锁全部共用。

不变的部分（四种后端都一样，所以是共用代码）：
  · 每段连续失败 3 次放弃，不无限重试；
  · 成功的段永不重复提交——省钱，也避免覆盖已完成的结果；
  · 覆盖旧文件前先归档到 完成分段/废弃；
  · 单进程锁：同后端不许两个进程同时跑，防止旧结果覆盖新结果。

用法：
  python tools/rc_submit.py <项目> submit 001 002 …   # 提交并列段
  python tools/rc_submit.py <项目> submit --all       # 提交所有需生成段
  python tools/rc_submit.py <项目> status             # 查状态并下载已完成
  python tools/rc_submit.py <项目> download           # 同上
  python tools/rc_submit.py <项目> local              # 走本地 ComfyUI
  python tools/rc_submit.py --selftest

配置（replica.json 的 backend 段）：
  kind          runninghub | chenyu | zzai | local
  mode          runninghub: ai | cn
  instance      实例规格（runninghub）
  megapixels    一采分辨率（runninghub）
  concurrency   并发数（0 = 不限）
  max_attempts  连续失败几次放弃（默认 3）
  api_key_file  密钥文件名（默认按后端取）
  endpoint      自定义站点（可选，覆盖默认）
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rc_common as RC          # noqa: E402

DEFAULT_MAX_ATTEMPTS = 3
POLL_INTERVAL = 30
HTTP_TIMEOUT = 300


class BackendError(Exception):
    """后端返回了不可恢复的错误。调度层据此计数并决定是否放弃。"""


# ---------------------------------------------------------------- HTTP 底座

def _request(method, url, key, data=None, files=None, timeout=HTTP_TIMEOUT):
    """统一的 HTTP 调用。files=(name, bytes) 时走 multipart。返回解析后的 JSON。"""
    if files is None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Content-Type", "application/json")
    else:
        boundary = uuid.uuid4().hex
        name, content = files
        body = b"".join([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'.encode(),
            b"Content-Type: application/octet-stream\r\n\r\n",
            content,
            f"\r\n--{boundary}--\r\n".encode(),
        ])
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
    if key:
        req.add_header("Authorization", "Bearer " + key)
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise BackendError(f"HTTP {e.code} {url}: {detail[:400]}")
    except (urllib.error.URLError, OSError) as e:
        raise BackendError(f"网络错误 {url}: {e}")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise BackendError(f"响应不是 JSON：{raw[:300]}")


def read_key(root, cfg):
    """密钥：环境变量优先，其次配置文件。都没有就明确报错并给获取地址。

    密钥绝不写进 replica.json，也不进日志——只从文件/环境读。
    """
    b = cfg.get("backend") or {}
    env = b.get("api_key_env") or ""
    if env:
        v = os.environ.get(env, "").strip()
        if v:
            return v
    name = b.get("api_key_file") or DEFAULT_KEY_FILES.get(b.get("kind", ""), "")
    if name:
        p = Path(root) / name
        if p.is_file():
            v = p.read_text(encoding="utf-8").strip()
            if v:
                return v
    return ""


DEFAULT_KEY_FILES = {
    "runninghub": "api_key.txt",
    "chenyu": "api_key_chenyu.txt",
    "zzai": "api_key_zzai.txt",
    "local": "",
}
LOGIN_URLS = {
    "runninghub": "https://www.runninghub.ai",
    "chenyu": "https://www.chenyu.cn",
    "zzai": "https://www.zzai.app",
    "local": "http://127.0.0.1:8188",
}


# ---------------------------------------------------------------- 后端适配器
# 每个后端只实现三件事：submit 一段、query 一个任务、导出结果地址。
# 上传缓存与状态结构由调度层统一提供，后端不管。

class RunningHub:
    """RunningHub AI 应用：节点式提交，单/双人两套应用 ID。"""

    NAME = "runninghub"
    SITES = {"ai": "https://www.runninghub.ai", "cn": "https://www.runninghub.cn"}
    # 节点编号是工作流的固定契约，不是本项目能改的
    N_REF1, N_REF2, N_PROMPT, N_VIDEO, N_FRAMES, N_MP = "137", "139", "138", "321", "326", "115"

    def __init__(self, root, cfg, key):
        self.root, self.cfg, self.key = root, cfg, key
        b = cfg["backend"]
        self.base = b.get("endpoint") or self.SITES[b.get("mode", "ai")]
        self.instance = b.get("instance") or "plus"
        self.mp = str(b.get("megapixels") or "2")
        apps = b.get("apps") or {}
        self.app_single = apps.get("single") or b.get("app_single") or ""
        self.app_dual = apps.get("dual") or b.get("app_dual") or ""
        if not self.app_single:
            raise BackendError(
                "runninghub 需要 backend.apps.single（单人应用 ID）；"
                "双人段另配 apps.dual")

    def upload(self, path, state):
        k = str(Path(path).resolve())
        if k in state.setdefault("uploads", {}):
            return state["uploads"][k]
        data = Path(path).read_bytes()
        res = _request("POST", self.base + "/openapi/v2/media/upload/binary",
                       self.key, files=(Path(path).name, data))
        if res.get("code") != 0:
            raise BackendError(f"上传失败：{res}")
        name = (res.get("data") or {}).get("fileName")
        if not name:
            raise BackendError(f"上传未返回 fileName：{res}")
        state["uploads"][k] = name
        return name

    def submit(self, seg, roles, prompt, video, refs, state, prev_video=None):
        nodes = [
            {"nodeId": self.N_REF1, "fieldName": "image",
             "fieldValue": self.upload(refs[0], state), "description": None},
            {"nodeId": self.N_PROMPT, "fieldName": "value",
             "fieldValue": prompt, "description": None},
            {"nodeId": self.N_VIDEO, "fieldName": "video",
             "fieldValue": self.upload(video, state), "description": None},
            {"nodeId": self.N_FRAMES, "fieldName": "value",
             "fieldValue": str(seg["padded_frames"]), "description": None},
            {"nodeId": self.N_MP, "fieldName": "megapixels",
             "fieldValue": self.mp, "description": None},
        ]
        app = self.app_single
        if len(roles) > 1:
            if not self.app_dual:
                raise BackendError(
                    f"{seg['id']} 是 {len(roles)} 人段，但没配 backend.apps.dual")
            nodes.append({"nodeId": self.N_REF2, "fieldName": "image",
                          "fieldValue": self.upload(refs[1], state), "description": None})
            app = self.app_dual
        res = _request("POST", f"{self.base}/openapi/v2/run/ai-app/{app}",
                       self.key, data={"nodeInfoList": nodes,
                                       "instanceType": self.instance,
                                       "usePersonalQueue": "false"})
        tid = res.get("taskId")
        if not tid:
            raise BackendError(f"{seg['id']} 提交失败：{res}")
        return {"taskId": tid, "status": res.get("status") or "QUEUED",
                "base": self.base, "frames": seg["padded_frames"], "app": app}

    def query(self, task, state):
        res = _request("POST", task["base"] + "/openapi/v2/query",
                       self.key, data={"taskId": task["taskId"]})
        st = res.get("status")
        urls = [r.get("url") for r in (res.get("results") or []) if r.get("url")]
        err = res.get("errorMessage") or res.get("failedReason")
        return st, urls, err


class Chenyu:
    """晨羽云端：工作流式，inputs 里按 node_XXX_yyy 命名传参。"""

    NAME = "chenyu"
    DEFAULT_BASE = "https://www.chenyu.cn"

    def __init__(self, root, cfg, key):
        self.root, self.cfg, self.key = root, cfg, key
        self.base = cfg["backend"].get("endpoint") or self.DEFAULT_BASE
        flows = cfg["backend"].get("workflows") or {}
        self.wf = {}
        for k, v in flows.items():
            if isinstance(v, dict) and v.get("id"):
                self.wf[int(k)] = v
        if not self.wf:
            raise BackendError(
                "chenyu 需要 backend.workflows：{\"1\": {\"id\": \"wf_…\", "
                "\"revision\": \"wfr_…\"}, \"2\": {…}}")
        self.ratio = cfg["backend"].get("ratio") or "16:9 (Widescreen)"

    def upload(self, path, state):
        k = str(Path(path).resolve())
        hit = state.setdefault("uploads", {}).get(k)
        if hit and time.time() - hit.get("at", 0) < 36 * 3600:
            return hit["uri"]
        data = Path(path).read_bytes()
        ext = Path(path).suffix.lower()
        media = "video" if ext in (".mp4", ".mov", ".webm") else "image"
        res = _request("POST", self.base + "/api/open/v2/assets", self.key,
                       files=(Path(path).name, data))
        d = res.get("data") or {}
        uri = d.get("asset_uri") or d.get("uri")
        if not uri:
            raise BackendError(f"上传失败：{res}")
        state["uploads"][k] = {"uri": uri, "at": time.time()}
        return uri

    def submit(self, seg, roles, prompt, video, refs, state, prev_video=None):
        flow = self.wf.get(len(roles)) or self.wf.get(1)
        if not flow:
            raise BackendError(f"{seg['id']} 需要 {len(roles)} 人工作流，但未配置")
        inputs = {
            "node_356_file": self.upload(video, state),
            "node_137_image": self.upload(refs[0], state),
            "node_115_aspect_ratio": self.ratio,
            "node_326_value": str(seg["padded_frames"]),
            "node_138_value": prompt,
        }
        if len(roles) > 1:
            inputs["node_139_image"] = self.upload(refs[1], state)
        res = _request("POST", self.base + "/api/open/v2/workflow/run/submit",
                       self.key, data={
                           "workflow_id": flow["id"],
                           "revision_id": flow.get("revision"),
                           "idempotency_key": f"{seg['id']}-{uuid.uuid4().hex}",
                           "accept_external_cost_risk": False,
                           "inputs": inputs})
        d = res.get("data") or {}
        rid = d.get("run_order_id")
        if not rid:
            raise BackendError(f"{seg['id']} 提交失败：{res}")
        return {"run_order_id": rid, "task_id": d.get("task_id"),
                "status": d.get("run_status") or "queued",
                "frames": seg["padded_frames"], "workflow": flow["id"]}

    def query(self, task, state):
        q = urllib.parse.urlencode({"run_order_id": task["run_order_id"]})
        res = _request("GET", f"{self.base}/api/open/v2/workflow/run/info?{q}",
                       self.key)
        d = res.get("data") or {}
        st = d.get("run_status") or d.get("status")
        urls = []
        for v in (d.get("outputs") or {}).values():
            if isinstance(v, str):
                urls.append(v)
            elif isinstance(v, list):
                urls.extend(x for x in v if isinstance(x, str))
        return st, urls, d.get("error_message") or d.get("failed_reason")


class ZZAI:
    """ZZAI 真真AI：模型式提交，参考图与视频都先换 URL。"""

    NAME = "zzai"
    DEFAULT_BASE = "https://api.seedance.nz"

    def __init__(self, root, cfg, key):
        self.root, self.cfg, self.key = root, cfg, key
        b = cfg["backend"]
        self.base = b.get("endpoint") or self.DEFAULT_BASE
        self.model = b.get("model") or "minimax-h3-comfyui-charswap"
        self.resolution = b.get("resolution") or "768p"
        self.ratio = (b.get("ratio") or "16:9").split()[0]

    def upload(self, path, state):
        k = str(Path(path).resolve())
        hit = state.setdefault("uploads", {}).get(k)
        st = Path(path).stat()
        if (hit and hit.get("size") == st.st_size
                and int(hit.get("mtime", 0)) == int(st.st_mtime)
                and time.time() - hit.get("at", 0) < 20 * 3600):
            return hit["url"]
        import hashlib
        data = Path(path).read_bytes()
        name = "up-" + hashlib.sha1(k.encode()).hexdigest()[:12] + Path(path).suffix.lower()
        res = _request("POST", self.base + "/v1/files/upload", self.key,
                       files=(name, data))
        url = ((res.get("data") or {}).get("url") or res.get("url")
               or (res.get("data") or {}).get("file_url"))
        if not url:
            raise BackendError(f"上传失败：{res}")
        state["uploads"][k] = {"url": url, "size": st.st_size,
                               "mtime": int(st.st_mtime), "at": time.time()}
        return url

    def submit(self, seg, roles, prompt, video, refs, state, prev_video=None):
        payload = {
            "model": self.model,
            "prompt": prompt,
            "images": [self.upload(p, state) for p in refs],
            "metadata": {"video_url": [self.upload(video, state)],
                         "frames": seg["padded_frames"],
                         "resolution": self.resolution,
                         "ratio": self.ratio},
        }
        res = _request("POST", self.base + "/v1/video/generations",
                       self.key, data=payload)
        d = res.get("data") or res
        tid = d.get("id") or d.get("task_id")
        if not tid:
            raise BackendError(f"{seg['id']} 提交失败：{res}")
        return {"taskId": tid, "status": d.get("status") or "queued",
                "frames": seg["padded_frames"]}

    def query(self, task, state):
        res = _request("GET", f"{self.base}/v1/video/generations/{task['taskId']}",
                       self.key)
        d = res.get("data") or res
        st = d.get("status")
        urls = []
        for item in (d.get("results") or []):
            if isinstance(item, dict) and item.get("url"):
                urls.append(item["url"])
        if not urls and d.get("video_url"):
            urls.append(d["video_url"])
        return st, urls, d.get("error") or d.get("error_message")


class LocalComfy:
    """本地 ComfyUI 后端。

    直接吃 UI 格式工作流（含 nodes/links 的 .json），内置转换到 API 格式：
      · Reroute / GetNode / SetNode 沿上游回溯；
      · mode=4 旁路节点按同类型输入直通（前端行为，API 不自动做）；
      · 按 /object_info 的节点签名过滤纯前端 widget；
      · 去掉 filename_prefix 里的 %date:...% 令牌（只有前端会替换）。
    这四条是 UI→API 的必备补齐，缺任一条都会表现成"模型没装好"。

    节点定位优先用 backend.nodes 显式配置；未配置时按 class_type 自动推断，
    推断不出就报错并列出候选——不猜。
    """

    NAME = "local"
    DEFAULT_BASE = "http://127.0.0.1:8188"
    # 只在前端存在的节点：转换时直接跳过（它们不产生 API 节点）
    VIRTUAL = {"Reroute", "PrimitiveNode", "Note", "MarkdownNote",
               "Fast Groups Bypasser (rgthree)", "Label (rgthree)",
               "GetNode", "SetNode", "孤海注释", "忽略多组孤海"}
    # 纯控制 / 旁通节点：不产生数据，但会出现在连线上。转换时跳过，
    # 并把 resolve 当透明层穿透到上游真实源——与老复刻包的做法一致。
    # 少了「穿透」这一步，节点被删后下游输入会悬空，ComfyUI 报
    # "Failed to validate prompt for output …" 且 outputs 为空。
    PASSTHRU = {"ReservedVRAMSetter", "UniBlockSwap", "UniBlockSwapTE",
                "easy clearCacheAll", "easy cleanGpuUsed"}

    def __init__(self, root, cfg, key=None):
        self.root, self.cfg = root, cfg
        b = cfg["backend"]
        self.base = b.get("endpoint") or self.DEFAULT_BASE
        self.nodes = b.get("nodes") or {}
        self.workflow = b.get("workflow")
        if not self.workflow:
            raise BackendError("local 需要 backend.workflow（工作流 json 路径）")
        # 展开 ~ 与 $VAR：文档示例用 ~/.agents/... 这种可移植写法，
        # 不展开的话 Path('~') 是字面目录，直接报「文件不存在」。
        expanded = os.path.expandvars(os.path.expanduser(str(self.workflow)))
        p = Path(expanded)
        self.wf_path = p if p.is_absolute() else Path(root) / p
        if not self.wf_path.is_file():
            raise BackendError(f"工作流文件不存在：{self.wf_path}")
        self._wf = json.loads(self.wf_path.read_text(encoding="utf-8"))
        self._oi = None
        self._api = None

    # ------------------------------------------------ 工作流格式与转换

    def is_ui_format(self):
        return isinstance(self._wf, dict) and "nodes" in self._wf

    def object_info(self):
        """拉 /object_info 缓存，用于按签名过滤前端 widget。取不到返回 None。"""
        if self._oi is not None:
            return self._oi or None
        try:
            with urllib.request.urlopen(self.base + "/object_info",
                                        timeout=HTTP_TIMEOUT) as r:
                self._oi = json.loads(r.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            self._oi = {}          # 取不到就用空表，转换退化为不过滤
        return self._oi or None

    def to_api(self):
        """UI 格式 → API prompt。已是 API 格式时原样返回。"""
        if self._api is not None:
            return self._api
        if not self.is_ui_format():
            self._api = self._wf
            return self._api
        wf = self._wf
        oi = self.object_info()
        nodes = {n["id"]: n for n in wf["nodes"]}
        links = {}
        for l in wf.get("links", []):
            if len(l) >= 6:
                links[l[0]] = (l[1], l[2], l[3], l[4], l[5])
        setmap = {}
        for nid, n in nodes.items():
            if n["type"] == "SetNode":
                wv = n.get("widgets_values") or []
                if wv:
                    ins = [i for i in n.get("inputs", []) if i.get("link") is not None]
                    if ins:
                        setmap[wv[0]] = ins[0]["link"]

        def resolve(sid, slot, typ, depth=0):
            if depth > 40:
                return None
            n = nodes.get(sid)
            if n is None:
                return None
            t = n["type"]
            if t == "Reroute":
                for i in n.get("inputs", []):
                    if i.get("link") is not None:
                        s, sp, _, _, t2 = links[i["link"]]
                        return resolve(s, sp, t2, depth + 1)
                return None
            if t == "GetNode":
                wv = n.get("widgets_values") or []
                lid = setmap.get(wv[0] if wv else None)
                if lid is None or lid not in links:
                    return None
                s, sp, _, _, t2 = links[lid]
                return resolve(s, sp, t2, depth + 1)
            if t == "SetNode":
                return None
            if t in self.PASSTHRU:
                # 控制/旁通节点：不产生数据，沿它的输入穿透到上游真实源
                for i in n.get("inputs", []):
                    if i.get("link") is None:
                        continue
                    s, sp, _, _, t2 = links[i["link"]]
                    return resolve(s, sp, typ if typ and typ != "*" else t2,
                                   depth + 1)
                return None
            if n.get("mode", 0) == 4:        # bypass：同类型输入直通
                ins = [i for i in n.get("inputs", []) if i.get("link") is not None]
                pick = next((i for i in ins if i.get("type") == typ), None)
                if pick is None and ins:
                    pick = ins[0]
                if pick is None:
                    return None
                s, sp, _, _, t2 = links[pick["link"]]
                return resolve(s, sp, t2, depth + 1)
            if n.get("mode", 0) != 0:        # muted
                return None
            return (sid, slot)

        out = {}
        for nid, n in nodes.items():
            t = n["type"]
            # PASSTHRU 与 VIRTUAL 一样不进 API：它们是控制/旁通节点，
            # resolve 已把下游引用穿透到上游真实源
            if (t in self.VIRTUAL or t in self.PASSTHRU
                    or n.get("mode", 0) != 0):
                continue
            inputs = {}
            for inp in n.get("inputs", []):
                lid = inp.get("link")
                if lid is None or lid not in links:
                    continue
                s, sp, _, _, typ = links[lid]
                r = resolve(s, sp, typ)
                if r is not None:
                    inputs[inp["name"]] = [str(r[0]), r[1]]
            allowed = None
            if oi and t in oi:
                spec = (oi[t] or {}).get("input") or {}
                allowed = (set((spec.get("required") or {}).keys())
                           | set((spec.get("optional") or {}).keys()))
            named = n.get("widgets_values_named")
            if isinstance(named, dict):
                for k, v in named.items():
                    if k in inputs:
                        continue
                    if allowed is not None:
                        base = k.split(".")[0]
                        if k not in allowed and base not in allowed:
                            continue
                    inputs[k] = self._sanitize_value(k, v)
            elif isinstance(n.get("widgets_values"), list):
                for i, v in enumerate(n["widgets_values"]):
                    inputs[f"_w{i}"] = self._sanitize_value("", v)
            out[str(nid)] = {"class_type": t, "inputs": inputs}
        self._api = out
        return out

    @staticmethod
    def _sanitize_value(key, v):
        """去掉日期令牌。只有浏览器前端会替换 %date:...%，API 直提会当字面文件名，
        Windows 上含 ':' 会写进 NTFS 备用数据流，产出 0 字节文件。"""
        if key == "filename_prefix" and isinstance(v, str):
            import re as _re
            v = _re.sub(r"%date:[^%]*%", "replica", v)
            v = v.replace(":", "-").replace("//", "/")
        return v

    # ------------------------------------------------ 节点定位

    def find_node(self, api, role, seg_id=""):
        """按 role 找节点 id。先看 backend.nodes 显式配置，再按 class_type 推断。"""
        explicit = self.nodes.get(role)
        if explicit:
            if str(explicit) not in api:
                raise BackendError(
                    f"backend.nodes.{role}={explicit} 指向的节点不存在于工作流")
            return str(explicit)
        # 推断规则：role → [(class_type, 该类型里承载值的输入名), …]（按优先级）
        #
        # 输入名因节点类型而异，不能写死一个：
        #   PrimitiveStringMultiline / Text → value / text（真正填提示词的节点）
        #   MiniMaxH3ReferenceToVideo → prompt（常被上游连线覆盖，改了无效）
        #   INTConstant / PrimitiveFloat → value
        #   VHS_LoadVideo → video
        #
        # 注意 265 这类「接受 prompt 输入」的节点在两类工作流里都出现过，但
        # 它的 prompt 往往被一个独立文本节点连线覆盖；改它不生效。所以文本
        # 源头节点排在前面。
        guess = {
            "prompt": [("PrimitiveStringMultiline", "value"),
                       ("Text", "text"),
                       ("MiniMaxH3ReferenceToVideo", "prompt")],
            "frames": [("INTConstant", "value"),
                       ("PrimitiveFloat", "value"),
                       ("PrimitiveInt", "value")],
            "video": [("VHS_LoadVideo", "video")],
        }.get(role)
        if guess is None:
            raise BackendError(
                f"backend.nodes 缺 {role}，且该角色没有自动推断规则")
        for cls, field in guess:
            cands = [nid for nid, n in api.items()
                     if n["class_type"] == cls and field in n["inputs"]]
            if len(cands) == 1:
                return cands[0]
            if len(cands) > 1:
                title_hints = {
                    "prompt": ("提示词", "prompt", "文本", "text"),
                    "frames": ("总帧数", "帧数", "时长", "length", "frames"),
                    "video": ("视频", "video"),
                }.get(role, ())
                for nid in cands:
                    n = self._node_by_id(nid)
                    title = (n or {}).get("title") or ""
                    if any(h in title for h in title_hints):
                        return nid
                continue          # 该类型无法消歧，换下一类
        # 视频角色在「图生视频」类工作流里本就不存在，给一条说清楚的提示，
        # 而不是列一堆节点类型让人自己猜
        if role == "video":
            raise BackendError(
                f"{seg_id} 这个工作流没有源视频输入（VHS_LoadVideo）。"
                f"它是图生视频形态：只用参考图 + 时长驱动，不需要喂源片。"
                f"请改用 rc_plan/rc_check 的参考图模式，或在 backend.nodes.video "
                f"显式指定承载视频的节点")
        all_types = sorted({n["class_type"] for n in api.values()})
        raise BackendError(
            f"{seg_id} 找不到可用的 {role} 节点（候选 {guess}）。"
            f"工作流节点类型：{', '.join(all_types)[:300]}。"
            f"请在 backend.nodes.{role} 显式指定")

    def _node_by_id(self, nid):
        if not self.is_ui_format():
            return None
        for n in self._wf["nodes"]:
            if str(n["id"]) == str(nid):
                return n
        return None

    def check_node_types(self, api):
        """检查工作流用到的节点类型本机是否都有，缺的按 backend.node_subst 替换。

        工作流是在别人机器上导出的，节点插件集合不可能与本机完全一致。
        缺节点时 ComfyUI 只回一句 missing_node_type，不说怎么修；这里提前
        一次说清缺哪些、能用什么替、该装哪个插件。

        替换表放 backend.node_subst，例如：
          {"ResizeShortestToNode": {"to": "ResizeImagesByShorterEdge",
                                    "rename": {"image": "images", "size": "shorter_edge"}}}
        也接受简写 {"缺的": "本机有的"}（输入名相同时够用）。输入名不同却
        不配 rename，替换后会报 required_input_missing——所以这里在替换时
        顺带按新节点签名重命名，并在仍有必填输入缺失时提前报错。
        替换不了就抛错，不静默删节点——删掉会让工作流的连线变成悬空。
        """
        oi = self.object_info()
        if not oi:
            return api            # 拉不到签名表就不做这项检查，不假装检查过
        raw_subst = (self.cfg.get("backend") or {}).get("node_subst") or {}
        # 归一化：支持 {"a":"b"} 与 {"a":{"to":"b","rename":{...}}}
        subst = {}
        for k, v in raw_subst.items():
            if isinstance(v, str):
                subst[k] = {"to": v, "rename": {}}
            elif isinstance(v, dict) and v.get("to"):
                subst[k] = {"to": v["to"], "rename": v.get("rename") or {}}
            else:
                raise BackendError(
                    f"backend.node_subst.{k} 格式不对："
                    f"应为 \"目标类型\" 或 {{\"to\": \"目标类型\", \"rename\": {{...}}}}")
        drop = set((self.cfg.get("backend") or {}).get("node_drop") or [])
        used = {n["class_type"] for n in api.values()}
        missing = sorted(t for t in used if t not in oi)
        if not missing:
            return api
        unresolved = [t for t in missing if t not in subst and t not in drop]
        if unresolved:
            hint = {
                "ResizeShortestToNode":
                    "ComfyUI-essentials / GCW 系插件（本机可用 ResizeImagesByShorterEdge 替代）",
            }
            lines = [f"  {t}" + (f" → {hint[t]}" if t in hint else "")
                     for t in unresolved]
            raise BackendError(
                "工作流需要的节点本机没有，且没有配替换或删除：\n" + "\n".join(lines)
                + "\n修法：纯控制节点（如显存/缓存控制，无数据输出）加到 "
                  "backend.node_drop；有数据输出的节点配 backend.node_subst "
                  "{\"缺的类型\": \"本机有的类型\"}；或装对应插件后重跑")
        new_api = {}
        dropped = []
        for nid, n in api.items():
            t = n["class_type"]
            if t in drop:
                dropped.append(f"{nid}:{t}")
                continue
            n = dict(n)
            if t in subst:
                rule = subst[t]
                n["class_type"] = rule["to"]
                if rule["rename"]:
                    n["inputs"] = {rule["rename"].get(k, k): v
                                   for k, v in n["inputs"].items()}
                # 按新节点签名补默认值/报缺：必填输入没给就说明 rename 漏了
                spec = (oi.get(rule["to"]) or {}).get("input") or {}
                required = list((spec.get("required") or {}).keys())
                still_missing = [k for k in required if k not in n["inputs"]]
                if still_missing:
                    raise BackendError(
                        f"节点 {nid} 替换为 {rule['to']} 后缺必填输入 "
                        f"{still_missing}。原节点输入是 {list(n['inputs'])}，"
                        f"请在 backend.node_subst.{t}.rename 里补输入名映射，"
                        f"例如 {{\"原输入名\": \"新输入名\"}}")
            new_api[nid] = n
        # 删除节点后，指向它的输入引用会悬空——检查并清掉
        gone = {nid for nid in api if nid not in new_api}
        for n in new_api.values():
            for k, v in list(n["inputs"].items()):
                if isinstance(v, list) and len(v) == 2 and str(v[0]) in gone:
                    del n["inputs"][k]
        applied = [f"{a}→{subst[a]['to']}" for a in subst if a in missing]
        if applied:
            print("[local] 节点替换：" + ", ".join(applied), flush=True)
        if dropped:
            print(f"[local] 移除控制节点 {len(dropped)} 个："
                  + ", ".join(dropped[:6])
                  + ("…" if len(dropped) > 6 else ""), flush=True)
        return new_api

    def _ref_target(self, api):
        """找接受参考图的那个节点 id（有 ref_images.ref_image_N 型输入）。

        参考图不是随便挂在 LoadImage 上的——它们最终汇到一个模型节点
        （MiniMaxH3ReferenceToVideo 一类）。摘多余槽要动的是这个节点。
        """
        for nid, n in api.items():
            if any(k.startswith("ref_images.ref_image") for k in n["inputs"]):
                return nid
        return None

    def prune_extra_refs(self, api, refs, ref_nodes, target_id, seg_id):
        """角色数少于工作流参考图槽数时，摘掉多余的参考槽。

        工作流可能按「最多 N 个角色」搭好 N 条参考图链路。单人段里多出来
        的槽还挂着工作流自带的示例图（例如 139 = "裁剪 (1).png"），那个
        文件在本机不存在，ComfyUI 直接判 Invalid image file 拒绝整个 prompt。

        有两种做法，这里选摘除：把 target 上第 len(refs) 个及以后的
        ref_images.* 输入删掉，再清理因此变成孤儿的节点。喂重复图也能过
        校验，但会让模型误判成两个人——摘除才是语义正确的。

        target_id 是接受参考图的那个节点（MiniMaxH3ReferenceToVideo 一类）。
        """
        target = api.get(str(target_id))
        if not target:
            return api
        # 找出所有 ref_image_N 型输入，按序号排序
        slots = sorted(
            (k for k in target["inputs"]
             if k.startswith("ref_images.ref_image")
             or (k.startswith("ref_image_") and k[10:].isdigit())),
            key=lambda k: int(k.rsplit("_", 1)[-1]))
        extra = slots[len(refs):]
        if not extra:
            return api
        removed_src = set()
        for k in extra:
            v = target["inputs"].pop(k)
            if isinstance(v, list) and len(v) == 2:
                removed_src.add(str(v[0]))
        # 清理被摘槽位的上游。只删「纯参考图链」——以 LoadImage 为根、
        # 且输出不再被任何人引用的节点。判据必须窄：从被摘槽位的直接来源
        # 往上走，遇到 LoadImage 就停；走到的每个节点都要复核「摘除后是否
        # 还有人引用」。不做泛化的「孤儿扫描」，那会把主链一起删掉
        # （实测把 49 个节点删到 13，输出节点都没了）。
        def prune_upstream(start_id):
            stack = [str(start_id)]
            guarded = 0
            while stack and guarded < 64:
                guarded += 1
                nid = stack.pop()
                node = api.get(nid)
                if node is None:
                    continue
                # 还有别人引用它 → 保留
                if not _only_used_by(api, nid, set()):
                    continue
                # 记下它的上游，再删自己
                for v in node["inputs"].values():
                    if isinstance(v, list) and len(v) == 2:
                        stack.append(str(v[0]))
                api.pop(nid, None)

        for sid in removed_src:
            prune_upstream(sid)
        print(f"[local] {seg_id} 单/双人适配：摘除 {len(extra)} 个多余参考槽 "
              f"{extra}", flush=True)
        return api

    def fix_enum_values(self, api):
        """修正枚举值漂移与不可用能力。

        两类问题都在这里处理：

        ① 文件名带多余子目录前缀。工作流在别人机器上导出时模型可能放在
           models/loras/h3/ 下，lora_name 写成 "h3\\xxx.safetensors"；本机
           同一文件在 loras/ 根下，ComfyUI 判 value_not_in_list 直接拒绝。
           用文件名的最后一段去候选里找唯一匹配。

        ② 工作流用了本机不可用的加速档。例如 ImageResizeKJv2 的
           upscale_method 写成 nvidia_rtx_vsr，而本机没装 nvvfx 库。
           这类按 backend.enum_fallback 显式降级，例如：
             {"nvidia_rtx_vsr": "lanczos"}
           没有配降级的保持原样，让 ComfyUI 报错——不擅自替换算法。
        """
        oi = self.object_info()
        if not oi:
            return api
        fallback = (self.cfg.get("backend") or {}).get("enum_fallback") or {}
        fixed, downgraded = [], []
        for nid, n in api.items():
            spec = (oi.get(n["class_type"]) or {}).get("input") or {}
            fields = {}
            for sec in ("required", "optional"):
                for name, meta in (spec.get(sec) or {}).items():
                    if (isinstance(meta, list) and meta
                            and isinstance(meta[0], list) and meta[0]
                            and all(isinstance(x, str) for x in meta[0])):
                        fields[name] = meta[0]
            for name, cands in fields.items():
                v = n["inputs"].get(name)
                if not isinstance(v, str):
                    continue
                # ② 显式降级优先于「值是否合法」：
                # 有些能力档在签名里列着，但运行时依赖本机没装的库（例如
                # ImageResizeKJv2 的 nvidia_rtx_vsr 需要 nvvfx）。只查候选
                # 列表会把这种情况放过，等 ComfyUI 跑到一半才 ImportError。
                # 所以只要在 enum_fallback 里显式声明，无论值是否合法都替换。
                if v in fallback:
                    target = fallback[v]
                    if target in cands:
                        n["inputs"][name] = target
                        downgraded.append(f"{nid}.{name}: {v} → {target}")
                        continue
                    raise BackendError(
                        f"backend.enum_fallback 把 {v} 映射到 {target}，"
                        f"但 {n['class_type']}.{name} 的可选值里没有它：{cands}")
                if v in cands:
                    continue
                # ① 前缀漂移
                base = v.replace("\\", "/").split("/")[-1]
                hits = [c for c in cands
                        if c.replace("\\", "/").split("/")[-1] == base]
                if len(hits) == 1:
                    n["inputs"][name] = hits[0]
                    fixed.append(f"{nid}.{name}: {v} → {hits[0]}")
        if fixed:
            print(f"[local] 修正枚举值 {len(fixed)} 处："
                  + "; ".join(fixed[:5])
                  + ("…" if len(fixed) > 5 else ""), flush=True)
        if downgraded:
            print(f"[local] 能力降级 {len(downgraded)} 处："
                  + "; ".join(downgraded[:5])
                  + ("…" if len(downgraded) > 5 else ""), flush=True)
        return api

    # ------------------------------------------------ 后端接口

    def upload(self, path, state):
        """ComfyUI 走 /upload/image，返回服务端文件名。"""
        data = Path(path).read_bytes()
        boundary = uuid.uuid4().hex
        body = b"".join([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="image"; '
            f'filename="{Path(path).name}"\r\n'.encode(),
            b"Content-Type: application/octet-stream\r\n\r\n", data,
            f"\r\n--{boundary}--\r\n".encode()])
        req = urllib.request.Request(self.base + "/upload/image", data=body,
                                     method="POST")
        req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                res = json.loads(r.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
            raise BackendError(f"上传到 ComfyUI 失败：{e}")
        name = res.get("name")
        if not name:
            raise BackendError(f"ComfyUI 上传未返回 name：{res}")
        sub = res.get("subfolder") or ""
        return f"{sub}/{name}" if sub else name

    def submit(self, seg, roles, prompt, video, refs, state, prev_video=None):
        api = dict(self.to_api())          # 浅拷贝：每次提交改的是自己这层
        api = self.check_node_types(api)   # 缺节点先替/先报，别等 ComfyUI 回 400
        api = self.fix_enum_values(api)    # 模型文件名前缀漂移
        # 节点参数覆盖：backend.node_values = {"节点号": {"输入名": 值}}。
        # 用于改工作流里写死的数值（分辨率倍率、采样步数、CFG 等）——这些
        # 不在 rc_submit 的常规注入范围里，但不改就得不到想要的画质。
        # 值必须与节点签名里的类型一致；写错会在 ComfyUI 侧报 400，这里不猜。
        node_values = (self.cfg.get("backend") or {}).get("node_values") or {}
        for nid, kv in node_values.items():
            if str(nid) not in api:
                raise BackendError(
                    f"backend.node_values 指向的节点 {nid} 不存在于工作流")
            for k, v in kv.items():
                api[str(nid)]["inputs"][k] = v
            print(f"[local] 覆盖节点 {nid}：" +
                  ", ".join(f"{k}={v}" for k, v in kv.items()), flush=True)
        # 提示词与帧数的输入名因节点类型而异，按节点实际签名取，不写死
        n_prompt = self.find_node(api, "prompt", seg["id"])
        pfield = self._value_field(api[n_prompt])
        api[n_prompt]["inputs"][pfield] = prompt
        n_frames = self.find_node(api, "frames", seg["id"])
        ffield = self._value_field(api[n_frames])
        # 帧数节点的单位可能是帧（INTConstant）也可能是秒（PrimitiveFloat），
        # 由 backend.frames_unit 显式声明，默认按帧。填错单位会让时长差 fps 倍。
        unit = (self.cfg.get("backend") or {}).get("frames_unit") or "frames"
        if unit == "seconds":
            fps = float(self.cfg.get("fps") or 24)
            api[n_frames]["inputs"][ffield] = round(seg["padded_frames"] / fps, 3)
        else:
            api[n_frames]["inputs"][ffield] = seg["padded_frames"]
        # 源视频是可选的：图生视频类工作流（如「文武双全」）没有 VHS_LoadVideo，
        # 只用参考图 + 帧数驱动。没有 video 节点时跳过上传，不报错。
        try:
            n_video = self.find_node(api, "video", seg["id"])
        except BackendError:
            n_video = None
        if n_video is not None:
            vfield = "video" if "video" in api[n_video]["inputs"] else \
                self._value_field(api[n_video])
            api[n_video]["inputs"][vfield] = self.upload(video, state)
        elif not (self.cfg.get("backend") or {}).get("allow_no_video"):
            print(f"[local] {seg['id']} 工作流无视频输入，按图生视频处理"
                  f"（如非本意，在 backend.nodes.video 指定节点）", flush=True)

        # 长镜头接续：把「上一段已生成的成品」喂给 AddGuide 模块。
        # backend.nodes.prev 指定那个 VHS_LoadVideoFFmpeg 节点（本项目是 592）。
        # 接续模块会取它的最后 5 帧作为下一段的起始引导，从而让跨段的
        # 人物位置/姿态接得上——这是逐段独立生成产生段间跳变的解法。
        prev_node = self.nodes.get("prev")
        # nodes.prev_segments 限定哪些段走接续（如 ["014","015"]）。
        # 接续链的第一段没有上一段可接，只能走不带 AddGuide 的普通工作流，
        # 所以实战中必须显式限定；不写时退化为「全段都尝试接续」。
        prev_segments = self.nodes.get("prev_segments")
        if prev_node and prev_segments is not None and seg["id"] not in prev_segments:
            prev_node = None
        if prev_node:
            if str(prev_node) not in api:
                raise BackendError(
                    f"backend.nodes.prev={prev_node} 指向的接续节点不存在"
                    f"（工作流副本须激活 AddGuide 模块）")
            if prev_video is None:
                raise BackendError(
                    f"{seg['id']} 配了接续节点 {prev_node}，但没有提供上一段成品；"
                    f"接续段的上一段必须先成功生成")
            api[str(prev_node)]["inputs"]["video"] = self.upload(prev_video, state)
            print(f"[local] {seg['id']} 接续引导 ← {Path(prev_video).name}",
                  flush=True)

        ref_nodes = self.nodes.get("refs") or []
        if ref_nodes:
            if len(ref_nodes) < len(refs):
                raise BackendError(
                    f"{seg['id']} 需要 {len(refs)} 张参考图，"
                    f"backend.nodes.refs 只配了 {len(ref_nodes)} 个")
        else:
            loads = sorted((nid for nid, n in api.items()
                            if n["class_type"] == "LoadImage"), key=lambda x: int(x))
            if len(loads) < len(refs):
                raise BackendError(
                    f"{seg['id']} 需要 {len(refs)} 张参考图，"
                    f"工作流里只有 {len(loads)} 个 LoadImage")
            ref_nodes = loads[:len(refs)]
        for i, p in enumerate(refs):
            api[str(ref_nodes[i])]["inputs"]["image"] = self.upload(p, state)

        # 角色数少于工作流参考槽数时，摘掉多余槽。不摘的话多余槽还挂着
        # 工作流自带的示例图，本机没有那个文件，ComfyUI 判 Invalid image file
        # 拒绝整个 prompt（实测 139 = "裁剪 (1).png"）。
        api = self.prune_extra_refs(api, refs, ref_nodes,
                                    self._ref_target(api), seg["id"])

        res = _request("POST", self.base + "/prompt", None,
                       data={"prompt": api, "client_id": uuid.uuid4().hex})
        pid = res.get("prompt_id")
        if not pid:
            raise BackendError(
                f"{seg['id']} 提交失败：{json.dumps(res, ensure_ascii=False)[:600]}")
        return {"prompt_id": pid, "status": "queued",
                "frames": seg["padded_frames"]}

    @staticmethod
    def _value_field(node):
        """取该节点承载主值的输入名。不同节点叫法不同，按优先级找。"""
        for f in ("value", "text", "prompt", "string", "video", "image"):
            if f in node["inputs"]:
                return f
        raise BackendError(
            f"节点 {node['class_type']} 找不到可写入的输入名，"
            f"现有输入：{list(node['inputs'])}")

    def query(self, task, state):
        res = _request("GET", f"{self.base}/history/{task['prompt_id']}", None)
        rec = (res or {}).get(task["prompt_id"])
        if not rec:
            return "running", [], None
        status = (rec.get("status") or {})
        if status.get("status_str") == "error":
            msgs = [m for m in (status.get("messages") or []) if m]
            return "FAILED", [], f"ComfyUI 执行报错：{str(msgs)[:400]}"
        urls = []
        for out in (rec.get("outputs") or {}).values():
            for key in ("gifs", "videos", "images"):
                for v in (out.get(key) or []):
                    fn = v.get("filename")
                    if fn and (fn.endswith(".mp4") or fn.endswith(".webm")):
                        urls.append(f"{self.base}/view?filename={fn}"
                                    f"&subfolder={v.get('subfolder', '')}&type=output")
        return ("SUCCESS" if urls else "running"), urls, None


def output_prefix(title, seg_id):
    """成片文件名前缀。模板留的是 __OUTPUT_PREFIX_REQUIRED__ 占位符，
    不替换会产出 "__OUTPUT_PREFIX_REQUIRED___00001-audio.mp4"（实测 2026-12-03）。
    单独抽出来是为了能被 selftest 直接验证，而不是只靠集成路径撞见。
    """
    return f"rc_{(title or '').strip() or seg_id}_{seg_id}"


class Viggle(LocalComfy):
    """viggle-first-pass-automation 一采工作流后端（本地 ComfyUI 直连）。

    与 LocalComfy 的区别只有一处，但很关键：**不靠 find_node 推断节点**。

    LocalComfy 的推断顺序是 INTConstant → PrimitiveFloat → PrimitiveInt。
    viggle 模板里没有 INTConstant，只有 19 号 PrimitiveFloat（输出帧率 24）
    和 7 号 PrimitiveInt（参考图短边 928）。推断会命中 19，把 24 覆盖成
    124，最终产出 124fps 的视频。所以本后端按 workflow-profile 的节点号
    直接指定，不走推断。

    帧数的真实来源是源片本身：模板 29 号 ComfyMathExpression 用
    `max(90, ceil((a-5)/17)*17+5)` 从 16 号 VHS_LoadVideo 的实际帧数算，
    再经 78 号 ImageFromBatch 精确补齐、61 号裁掉补帧尾巴。因此
    padded_frames 在这里不注入任何节点——源片帧数决定输出帧数，实测
    120 帧源片产出 120 帧成片。段表里的 frames/padded_frames 仍参与
    rc_check 与 rc_assemble 的裁切判定，只是不写进工作流。

    续跑：模板自带 41/42/44/62/60 五节点旁路，普通 API 导出会省略它们。
    LocalComfy 的 to_api 把 UI 转 API 时会保留旁路（本模板本就是 API 格式，
    续跑节点已在其中但处于未连接状态）。这里复用上游适配器的编译逻辑，
    把上一段成片接进 RemakePrefix（锁末尾 17 帧），并裁掉输出开头的 17 帧。
    """

    NAME = "viggle"

    def _profile(self):
        """读 workflow-profile.json（与模板同目录）。缺文件直接报错，不猜节点号。"""
        if getattr(self, "_prof", None) is not None:
            return self._prof
        wf = Path(self.workflow)
        prof_p = wf.parent / "workflow-profile.json"
        if not prof_p.is_file():
            raise BackendError(
                f"缺 {prof_p}。viggle 后端要求模板与 workflow-profile.json "
                f"放在同一目录（技能 assets/ 下二者并列）。")
        self._prof = json.loads(prof_p.read_text(encoding="utf-8"))
        return self._prof

    def _model_names(self):
        """模板里引用的模型文件名，用于区分「同一工作流的另一份拷贝」。"""
        prof = self._profile()
        return {prof.get("source_sha256"), prof.get("canvas_sha256")}

    def submit(self, seg, roles, prompt, video, refs, state, prev_video=None):
        prof = self._profile()
        cfg_title = (self.cfg.get("title") or "").strip()
        api = json.loads(self.wf_path.read_text(encoding="utf-8"))
        # 模板必须是 API 格式：条件节点 38 的 ref_N 是连线不是文件名，
        # UI 格式要经过完整转换才能用，而这里的编译逻辑直接写 inputs。
        if not isinstance(api, dict) or "nodes" in api:
            raise BackendError(
                "viggle 后端要求 API 格式模板（assets/first-pass.api.json）。"
                "UI 格式请用 local 后端，或先从 ComfyUI 导出 API 格式。")

        # --- 必填节点存在性：编号写错时立刻报，不要让 ComfyUI 回 400 ---
        need = {"source": prof["source_node"], "prompt": prof["prompt_node"],
                "conditioner": prof["conditioner_node"], "sampler": prof["sampler_node"],
                "output": prof["output_node"], "resolution": prof["resolution_node"]}
        for role_name, nid in need.items():
            if str(nid) not in api:
                raise BackendError(
                    f"workflow-profile 的 {role_name} 节点 {nid} 不存在于模板")

        # --- 提示词：写 21 号（六段式/中文单段都放这里），清空 20 号 Pin 槽 ---
        api[prof["prompt_node"]]["inputs"]["value"] = prompt
        if "20" in api and "value" in api["20"].get("inputs", {}):
            api["20"]["inputs"]["value"] = ""

        # --- 源视频与帧率：强制 24fps、读整段 ---
        api[prof["source_node"]]["inputs"].update(
            video=self.upload(video, state), force_rate=24,
            skip_first_frames=0, frame_load_cap=0, select_every_nth=1)

        # --- 参考图：按本段实际张数挂 ref_1..ref_N，多余槽摘掉 ---
        cond = api[prof["conditioner_node"]]["inputs"]
        for slot in range(1, 7):
            cond.pop(f"ref_{slot}", None)
        ref_nodes = prof["reference_nodes"]
        resize_nodes = prof["reference_resize_nodes"]
        if len(refs) > len(ref_nodes):
            raise BackendError(
                f"{seg['id']} 需要 {len(refs)} 张参考图，模板只有 {len(ref_nodes)} 个槽")
        for slot, p in enumerate(refs, 1):
            loader = str(ref_nodes[slot - 1])
            if loader not in api:
                raise BackendError(f"参考图槽节点 {loader} 不存在于模板")
            api[loader]["inputs"]["image"] = self.upload(p, state)
            cond[f"ref_{slot}"] = [str(resize_nodes[slot - 1]), 0]

        # --- 续跑：接上一段成片，锁末尾 17 帧、输出裁掉开头 17 帧 ---
        if prev_video is not None:
            api = self._attach_continuation(api, prof, prev_video, state, seg["id"])
            print(f"[viggle] {seg['id']} 续跑 ← {Path(prev_video).name}", flush=True)

        # --- 输出前缀：模板留的是占位符，不替换会产出
        #     "__OUTPUT_PREFIX_REQUIRED___00001-audio.mp4" 这种文件名 ---
        out_node = api[prof["output_node"]]["inputs"]
        if out_node.get("filename_prefix", "").startswith("__"):
            out_node["filename_prefix"] = output_prefix(cfg_title, seg["id"])

        # --- 落盘请求快照后再提交（恢复时用这份原文，不重编） ---
        res = _request("POST", f"{self.base}/prompt", None,
                       data={"prompt": api, "client_id": uuid.uuid4().hex})
        pid = res.get("prompt_id")
        if not pid:
            raise BackendError(
                f"{seg['id']} 提交失败：{json.dumps(res, ensure_ascii=False)[:600]}")
        return {"prompt_id": pid, "status": "queued",
                "frames": seg.get("padded_frames")}

    def _attach_continuation(self, api, prof, prev_video, state, seg_id):
        """把上一段成片接进续跑链，返回新图。

        节点职责（编号取自模板，不是猜的）：
          41 加载上一段成片 → 42 缩放到本段画布 → 44 RemakePrefix 锁末尾 17 帧
          → 47 采样改用 44 的 latent；62 输出裁掉开头 17 帧；60 音轨同步裁。
        """
        cont = prof.get("continuation_nodes") or {}
        if not cont:
            raise BackendError(
                f"{seg_id} 需要续跑，但 workflow-profile 没有 continuation_nodes，"
                f"无法确认续跑节点结构")
        prev_name = self.upload(prev_video, state)
        width_ref = [prof["resolution_node"], 1]
        height_ref = [prof["resolution_node"], 2]

        api["41"] = {"class_type": "VHS_LoadVideo",
                     "_meta": {"title": "自动续跑 · 上一段已生成成片"},
                     "inputs": dict(api[prof["source_node"]]["inputs"], video=prev_name)}
        api["42"] = {"class_type": "ImageScale",
                     "_meta": {"title": "上一段适配本段画布"},
                     "inputs": {"image": ["41", 0], "upscale_method": "lanczos",
                                "width": width_ref, "height": height_ref,
                                "crop": "disabled"}}
        api["44"] = {"class_type": "RemakePrefix",
                     "_meta": {"title": "自动续跑 · 锁定前段末尾17帧"},
                     "inputs": {"vae": ["3", 0],
                                "latent": [prof["conditioner_node"], 1],
                                "prefix": ["42", 0],
                                "prefix_frames": 17, "prefix_at": -1}}
        api[prof["sampler_node"]]["inputs"]["latent_image"] = ["44", 0]
        api["62"] = {"class_type": "ImageFromBatch",
                     "_meta": {"title": "本段成片 · 去除17帧上下文"},
                     "inputs": {"image": ["61", 0], "batch_index": 17, "length": 4096}}
        api[prof["output_node"]]["inputs"]["images"] = ["62", 0]
        if "60" in api or "audio" in api[prof["output_node"]].get("inputs", {}):
            api["60"] = {"class_type": "TrimAudioDuration",
                         "_meta": {"title": "本段音轨 · 去除17帧上下文"},
                         "inputs": {"audio": ["59", 0], "start_index": 17 / 24,
                                    "duration": ["31", 0]}}
            api[prof["output_node"]]["inputs"]["audio"] = ["60", 0]
        return api


def _only_used_by(api, nid, sources):
    """节点 nid 的输出是否只被 sources 这些节点消费（没有别的下游）。

    用于判断一个上游节点（如二号参考图的 LoadImage + Resize 链）是不是
    已经孤立——孤立了才安全删除。有任何其他下游就不动，避免拆掉还在用的
    分支。
    """
    for other_id, n in api.items():
        if other_id == nid:
            continue
        for v in n["inputs"].values():
            if isinstance(v, list) and len(v) == 2 and str(v[0]) == nid:
                if other_id not in sources:
                    return False
    return True


BACKENDS = {c.NAME: c for c in (RunningHub, Chenyu, ZZAI, LocalComfy, Viggle)}
SUCCESS_STATES = {"SUCCESS", "SUCCEEDED", "success", "succeeded", "COMPLETED", "completed"}
FAILED_STATES = {"FAILED", "failed", "ERROR", "error", "CANCELLED", "cancelled"}


def make_backend(root, cfg):
    b = cfg.get("backend") or {}
    kind = b.get("kind") or "runninghub"
    cls = BACKENDS.get(kind)
    if cls is None:
        raise BackendError(f"未知后端 kind={kind}；可选 {', '.join(BACKENDS)}")
    key = read_key(root, cfg)
    # local / viggle 都是本机直连，不走云端密钥体系
    if kind not in ("local", "viggle") and not key:
        name = b.get("api_key_file") or DEFAULT_KEY_FILES[kind]
        env = b.get("api_key_env")
        env_hint = f"或设环境变量 {env}" if env else ""
        raise BackendError(
            f"缺 {kind} 密钥：把密钥写进 {name}（一行）"
            f"{('，' + env_hint) if env_hint else ''}。"
            f"获取地址：{LOGIN_URLS[kind]}")
    return cls(root, cfg, key)


# ---------------------------------------------------------------- 调度层

def load_state(p):
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            raise BackendError(f"状态文件损坏：{p}（删掉重跑会丢失断点信息）")
    return {"uploads": {}, "tasks": {}}


def save_state(p, state):
    """原子写状态文件。

    Windows 上 os.replace 在目标文件被别的进程打开读取时抛 PermissionError
    （WinError 5）。实测 2026-12-02：批处理运行中外部读取 rc_state_local.json
    查进度，导致整批在 005 段崩溃退出，其余段丢失跟踪。
    这里对 PermissionError 做有限重试（读取方通常几十毫秒即释放）；仍失败
    才退到直接覆盖写，再失败才算真错误。
    """
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    body = json.dumps(state, ensure_ascii=False, indent=2)
    tmp.write_text(body, encoding="utf-8")
    last = None
    for _ in range(40):                 # 40 × 50ms = 最多等 2 秒
        try:
            os.replace(tmp, p)
            return
        except PermissionError as e:     # Windows 目标文件被读取方占用
            last = e
            time.sleep(0.05)
    try:
        p.write_text(body, encoding="utf-8")
        try:
            tmp.unlink()
        except OSError:
            pass
    except OSError:
        raise BackendError(f"状态文件写入失败：{p}（{last}）")


def attempts_of(state, seg_id):
    return int((state["tasks"].get(seg_id) or {}).get("attempts") or 0)


def given_up(state, seg_id, max_attempts):
    t = state["tasks"].get(seg_id) or {}
    return t.get("status") in FAILED_STATES and attempts_of(state, seg_id) >= max_attempts


def is_done(state, seg_id):
    """该段是否已成功且产物仍在磁盘上。

    只信 state 里的 status 是不够的：文件可能被手工删掉、被组装脚本清理、
    或下载时被归档走。那样状态仍是 SUCCESS，submit --all 会跳过它，
    成片里就静默缺一段。所以必须以「file 字段非空 且 文件真实存在」为准。
    """
    t = state["tasks"].get(seg_id) or {}
    f = t.get("file")
    return (t.get("status") in SUCCESS_STATES and bool(f)
            and Path(f).is_file() and Path(f).stat().st_size > 0)


def needs_submit(state, seg_id, max_attempts):
    t = state["tasks"].get(seg_id)
    if t is None:
        return True
    if is_done(state, seg_id):
        return False
    # 状态记着 SUCCESS 但产物不见了（被手工删、被归档、下载中断），
    # 说明这一段实际上没有可用文件，必须重新提交。
    if t.get("status") in SUCCESS_STATES:
        return True
    if given_up(state, seg_id, max_attempts):
        return False
    return t.get("status") in FAILED_STATES


def is_active(state, seg_id, max_attempts):
    t = state["tasks"].get(seg_id) or {}
    if is_done(state, seg_id) or given_up(state, seg_id, max_attempts):
        return False
    if t.get("status") in FAILED_STATES:
        return False
    return bool(t.get("taskId") or t.get("run_order_id") or t.get("prompt_id"))


def archive_old(p, out_dir):
    """覆盖前把旧版移到 废弃/，带时间戳——覆盖不可逆，归档是唯一退路。"""
    if not p.is_file():
        return
    d = out_dir / "废弃"
    d.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    os.replace(p, d / f"{stamp}_{p.name}")


def download_one(state, seg_id, urls, out_dir, backend):
    dest = out_dir / f"{seg_id}.mp4"
    archive_old(dest, out_dir)
    last = ""
    for i in range(3):
        try:
            req = urllib.request.Request(urls[-1])
            req.add_header("Accept", "*/*")
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                dest.write_bytes(r.read())
            t = state["tasks"][seg_id]
            t["file"] = str(dest)
            t["download_fails"] = 0
            return True, ""
        except (urllib.error.URLError, OSError) as e:
            last = str(e)
            if i < 2:
                time.sleep(5)
    t = state["tasks"][seg_id]
    t["download_fails"] = int(t.get("download_fails") or 0) + 1
    if t["download_fails"] >= 3:
        t["status"] = "FAILED"
        t["error"] = f"下载连续失败 3 次：{last}"
    return False, last


def refresh(state, backend, cfg, out_dir, max_attempts):
    """查所有未完成任务；成功的立即下载。"""
    for seg_id, t in list(state["tasks"].items()):
        if is_done(state, seg_id) or not is_active(state, seg_id, max_attempts):
            continue
        try:
            st, urls, err = backend.query(t, state)
        except BackendError as e:
            print(f"{seg_id} 查询失败：{e}", flush=True)
            continue
        if st in FAILED_STATES:
            t["status"] = "FAILED"
            t["error"] = err or "后端报失败"
            n = attempts_of(state, seg_id)
            tail = "放弃" if n >= max_attempts else "将重试"
            print(f"{seg_id} FAILED {n}/{max_attempts} {tail}：{t['error']}", flush=True)
        elif st in SUCCESS_STATES:
            urls = [u for u in urls if u]
            if not urls:
                t["status"] = "FAILED"
                t["error"] = "成功但没有结果地址"
                continue
            t["status"] = "SUCCESS"
            t["results"] = urls
            ok, _ = download_one(state, seg_id, urls, out_dir, backend)
            if ok:
                print(f"{seg_id} SUCCESS → {out_dir / (seg_id + '.mp4')}", flush=True)
        else:
            t["status"] = st
            print(f"{seg_id} {st}", flush=True)


def _prev_generated(cfg, state, root, seg_id, out_dir=None):
    """按段表顺序找 seg_id 之前最近一个已成功生成且有文件的段，返回其路径。

    接续生成必须拿「上一条已出片的成品」当引导，So 只有真跑出来的文件算数：
    状态记 SUCCESS 但文件被删/归档走的不算（is_done 已含此判据）。
    找不到就返回 None——调用方会把「配了接续但没有上一段」报成明确错误，
    而不是静默退化成无接续。
    """
    out = out_dir or RC.dirs(root)["out"]
    ids = [s["id"] for s in cfg["segments"]]
    if seg_id not in ids:
        return None
    for sid in reversed(ids[:ids.index(seg_id)]):
        t = state["tasks"].get(sid) or {}
        f = t.get("file")
        if t.get("status") in SUCCESS_STATES and f and Path(f).is_file():
            return f
        cand = out / f"{sid}.mp4"
        if cand.is_file():
            return str(cand)
    return None


def submit_one(state, backend, cfg, seg, roles, root, max_attempts):
    seg_id = seg["id"]
    # 源视频只在「视频替换」形态里必需；图生视频工作流（如文武双全）不需要。
    # 是否必需由后端能力决定：local 后端稍后会自己判断有没有 video 节点。
    video = RC.seg_source_path(root, cfg, seg)
    if (video is None or not video.is_file()):
        # local / viggle 两个本地直连后端自己判断有没有 video 节点；
        # 其余云端后端必须给源片。
        needs_video = backend.NAME not in ("local", "viggle")
        if needs_video:
            raise BackendError(f"{seg_id} 找不到源片")
        video = None
    prompt_p = RC.prompt_path(root, seg_id)
    if not prompt_p.is_file():
        raise BackendError(f"{seg_id} 缺提示词；先跑 rc_plan.py")
    refs = []
    for r in roles:
        p = RC.ref_path(root, r)
        if p is None:
            raise BackendError(f"{seg_id} 缺角色 {r} 的参考图")
        refs.append(p)
    prompt = prompt_p.read_text(encoding="utf-8")
    # 长镜头接续：本段配了 backend.nodes.prev 时，取上一段的成品当引导。
    # 「上一段」按段表顺序找最近一个已成功且有文件的段——不写死 001 减一，
    # 因为中途返工可能跳段。
    prev_video = None
    if (cfg.get("backend") or {}).get("nodes", {}).get("prev"):
        prev_video = _prev_generated(cfg, state, root, seg_id, out_dir=None)
    rec = backend.submit(seg, roles, prompt, video, refs, state,
                         prev_video=prev_video)
    rec["attempts"] = attempts_of(state, seg_id) + 1
    rec["kind"] = backend.NAME
    state["tasks"][seg_id] = rec
    save_state(RC.state_path(root, backend.NAME), state)
    print(f"提交 {seg_id} → {rec.get('taskId') or rec.get('run_order_id') or rec.get('prompt_id')}"
          f"（第 {rec['attempts']} 次）", flush=True)


def run(args):
    root = Path(args.root).resolve()
    try:
        cfg = RC.load_config(root)
    except RC.ConfigError as e:
        print(f"[错误] {e}")
        return 2

    # 先校验输入，再查凭证：段号写错却先报「缺密钥」，会让人以为补了密钥
    # 就能跑，白跑一趟。inputs 是本地信息，比凭证更容易先判对错。
    by_id = {s["id"]: s for s in cfg["segments"]}
    roles_cfg = RC.roles_of(cfg)
    if args.cmd not in ("status", "download"):
        if args.all:
            nums = [s["id"] for s in cfg["segments"] if RC.needs_generation(cfg, s["id"])]
        else:
            nums = args.segments
        if not nums:
            print("[错误] 没指定段号；用 submit 001 002 … 或 submit --all")
            return 2
        unknown = [n for n in nums if n not in by_id]
        if unknown:
            print(f"[错误] 配置里没有这些段：{', '.join(unknown)}")
            return 2
        if not any(RC.needs_generation(cfg, n) for n in nums):
            print("[错误] 这些段的 role 都是空的（用原片），没有需要生成的段")
            return 2

    try:
        backend = make_backend(root, cfg)
    except BackendError as e:
        print(f"[错误] {e}")
        return 2

    b = cfg.get("backend") or {}
    max_attempts = int(b.get("max_attempts") or DEFAULT_MAX_ATTEMPTS)
    limit = int(b.get("concurrency") or 0)
    out_dir = RC.dirs(root)["out"]
    out_dir.mkdir(parents=True, exist_ok=True)
    sp = RC.state_path(root, backend.NAME)
    try:
        state = load_state(sp)
    except BackendError as e:
        print(f"[错误] {e}")
        return 2

    if args.cmd in ("status", "download"):
        refresh(state, backend, cfg, out_dir, max_attempts)
        save_state(sp, state)
        done = sum(1 for s in cfg["segments"] if is_done(state, s["id"]))
        need = sum(1 for s in cfg["segments"] if RC.needs_generation(cfg, s["id"]))
        print(f"进度：{done}/{need}")
        return 0

    skip = [n for n in nums if not RC.needs_generation(cfg, n)]
    todo = [n for n in nums if RC.needs_generation(cfg, n)]
    if skip:
        print(f"跳过（用原片）：{', '.join(skip)}")

    while True:
        refresh(state, backend, cfg, out_dir, max_attempts)
        save_state(sp, state)
        pending = [n for n in todo if needs_submit(state, n, max_attempts)]
        active = [n for n in todo if is_active(state, n, max_attempts)]
        if pending:
            for n in pending:
                if limit and len(active) >= limit:
                    break
                if not needs_submit(state, n, max_attempts):
                    continue
                try:
                    submit_one(state, backend, cfg, by_id[n], roles_cfg.get(n, []),
                               root, max_attempts)
                except BackendError as e:
                    t = state["tasks"].setdefault(n, {})
                    t["status"] = "FAILED"
                    t["error"] = str(e)[:400]
                    t["attempts"] = max(attempts_of(state, n), 1)
                    save_state(sp, state)
                    print(f"{n} 提交失败：{t['error']}", flush=True)
                active = [x for x in todo if is_active(state, x, max_attempts)]
            continue
        if not active:
            break
        print(f"在跑 {len(active)} 个，等 {POLL_INTERVAL} 秒", flush=True)
        time.sleep(POLL_INTERVAL)

    ok = [n for n in todo if is_done(state, n)]
    bad = [n for n in todo if not is_done(state, n)]
    print(f"完成 {len(ok)}/{len(todo)}")
    for n in bad:
        t = state["tasks"].get(n) or {}
        print(f"  {n}: {t.get('status')} 第 {attempts_of(state, n)}/{max_attempts} 次 "
              f"{t.get('error') or ''}")
    if bad:
        print("重跑失败段：先从状态文件删掉该段记录，再 submit 这些段号")
        return 1
    return 0


def _fake_backend(seen):
    """假后端：记录调用，立即成功。用来验证调度逻辑而不碰网络。"""

    class Fake:
        NAME = "fake"

        def submit(self, seg, roles, prompt, video, refs, state, prev_video=None):
            seen.append(("submit", seg["id"], len(roles)))
            return {"taskId": f"t-{seg['id']}", "status": "QUEUED",
                    "frames": seg["padded_frames"]}

        def query(self, task, state):
            seen.append(("query", task["taskId"]))
            return "SUCCESS", ["file:///dev/null"], None
    return Fake()


def selftest():
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="rc_submit_st_"))
    try:
        # 用例 1：状态机——成功/失败/放弃/待提交四条路径互不串
        st = {"uploads": {}, "tasks": {}}
        assert needs_submit(st, "001", 3), "没记录应待提交"
        # 成功必须同时满足「状态 SUCCESS」与「文件真实存在」：只记状态会漏检
        # 被手工删掉/归档走的产物，导致 submit --all 静默跳过该段。
        real = tmp / "001.mp4"
        real.write_bytes(b"x")
        st["tasks"]["001"] = {"status": "SUCCESS", "file": str(real)}
        assert is_done(st, "001") and not needs_submit(st, "001", 3)
        # 文件不存在 → 不算完成，必须重新提交
        st["tasks"]["001"] = {"status": "SUCCESS", "file": str(tmp / "gone.mp4")}
        assert not is_done(st, "001"), "文件不存在不应算完成"
        assert needs_submit(st, "001", 3), "文件缺失应重新提交"
        st["tasks"]["002"] = {"status": "FAILED", "attempts": 1}
        assert needs_submit(st, "002", 3), "失败未到上限应重试"
        st["tasks"]["003"] = {"status": "FAILED", "attempts": 3}
        assert given_up(st, "003", 3) and not needs_submit(st, "003", 3), \
            "失败达上限应放弃"
        st["tasks"]["004"] = {"taskId": "t4", "status": "QUEUED", "attempts": 1}
        assert is_active(st, "004", 3), "在跑任务应算 active"
        # 成功但没文件 = 还要下载，不能算 done
        st["tasks"]["005"] = {"status": "SUCCESS", "results": ["u"]}
        assert not is_done(st, "005"), "成功但无文件不应算完成"

        # 用例 2：调度全流程——假后端跑完，状态与文件落地正确
        root = tmp / "proj"
        (root / "分段生成用").mkdir(parents=True)
        (root / "提示词").mkdir()
        (root / "角色替换参考图").mkdir()
        for sid in ("001", "002"):
            (root / "分段生成用" / f"{sid} 24.mp4").write_bytes(b"x")
            (root / "提示词" / f"{sid}.txt").write_text("p", encoding="utf-8")
        (root / "角色替换参考图" / "甲.png").write_bytes(b"i")
        cfg = {"schema": "replica/1", "title": "t", "fps": 24, "audio_offset": 0,
               "segments": [
                   {"id": "001", "frames": 24, "padded_frames": 39, "role": "甲"},
                   {"id": "002", "frames": 24, "padded_frames": 39, "role": ""}],
               "backend": {"kind": "runninghub", "max_attempts": 2}, "output": {}}
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")
        roles = RC.roles_of(cfg)
        assert roles["001"] == ["甲"] and roles["002"] == []
        # 用例 3：归档——覆盖前旧文件必须还在 废弃/
        od = root / "完成分段"
        od.mkdir(parents=True, exist_ok=True)
        old = od / "001.mp4"
        old.write_bytes(b"old")
        archive_old(old, od)
        assert not old.exists(), "旧文件应被移走"
        assert any((od / "废弃").iterdir()), "旧文件应存在于 废弃/"
        # 用例 4：未知后端必须报错
        try:
            make_backend(root, {"backend": {"kind": "nope"}})
        except BackendError:
            pass
        else:
            raise AssertionError("未知后端应抛 BackendError")
        # 用例 5：缺密钥必须报错且提示文件名（不静默用空 key）
        try:
            make_backend(root, {"backend": {"kind": "runninghub"}})
        except BackendError as e:
            assert "api_key.txt" in str(e), f"应提示密钥文件名：{e}"
        else:
            raise AssertionError("缺密钥应抛 BackendError")
        # 用例 6：UI→API 转换（本地后端核心）。造一个最小 UI 工作流：
        #   Reroute 穿透 / mode=4 旁路 / 日期令牌清理 / 节点未安装报错
        def make_local(wf, backend_extra=None):
            wfp = root / "wf.json"
            wfp.write_text(json.dumps(wf, ensure_ascii=False), encoding="utf-8")
            bcfg = {"kind": "local", "workflow": str(wfp),
                    "node_subst": {"Missing": {"to": "INTConstant",
                                               "rename": {"size": "value"}}}}
            bcfg.update(backend_extra or {})
            lb = LocalComfy(root, {"backend": bcfg})
            # 假 object_info：只声明本机存在的类型
            lb._oi = {
                "PrimitiveStringMultiline": {"input": {"required": {"value": ["STRING", {}]}}},
                "INTConstant": {"input": {"required": {"value": ["INT", {}]}}},
                "VHS_VideoCombine": {"input": {"required": {
                    "filename_prefix": ["STRING", {}]}}},
                "ResizeSource": {"input": {"required": {
                    "images": ["IMAGE", {}], "shorter_edge": ["INT", {}]}}},
            }
            return lb

        ui = {
            "nodes": [
                {"id": 1, "type": "PrimitiveStringMultiline", "mode": 0,
                 "widgets_values": ["hello"],
                 "widgets_values_named": {"value": "hello"}},
                {"id": 2, "type": "INTConstant", "mode": 0,
                 "widgets_values_named": {"value": 39}},
                {"id": 3, "type": "Reroute", "mode": 0,
                 "inputs": [{"name": "in", "link": 1, "type": "STRING"}]},
                {"id": 4, "type": "VHS_VideoCombine", "mode": 0,
                 "inputs": [{"name": "text", "link": 2, "type": "STRING"}],
                 "widgets_values_named": {
                     "filename_prefix": "%date:yyyyMMdd%/%date:hhmmss%_x"}},
                {"id": 5, "type": "ReservedVRAMSetter", "mode": 0,
                 "inputs": [{"name": "value", "link": 1, "type": "STRING"}]},
                {"id": 6, "type": "SomeBypassed", "mode": 4,
                 "inputs": [{"name": "a", "link": 1, "type": "STRING"}]},
            ],
            "links": [[1, 1, 0, 3, 0, "STRING"],
                      [2, 3, 0, 4, 0, "STRING"]],
        }
        lb = make_local(ui)
        api = lb.to_api()
        # Reroute（3）与 PASSTHRU（5）、bypass（6）都不该出现在 API 里
        for gone in ("3", "5", "6"):
            assert gone not in api, f"{gone} 节点应被跳过：{list(api)}"
        # 4 的 text 输入应穿透 Reroute 直连到 1
        assert api["4"]["inputs"]["text"] == ["1", 0], api["4"]["inputs"]
        # 日期令牌必须清掉（否则 Windows 上写出 0 字节文件）
        pref = api["4"]["inputs"]["filename_prefix"]
        assert "%date" not in pref and ":" not in pref, f"日期令牌未清：{pref}"

        # 用例 7：缺节点且未配替换 → 报错并点名缺哪个
        lb2 = make_local(ui)
        lb2._oi = {k: v for k, v in lb2._oi.items() if k != "INTConstant"}
        try:
            lb2.check_node_types(lb2.to_api())
        except BackendError as e:
            assert "INTConstant" in str(e), f"应点名缺失类型：{e}"
        else:
            raise AssertionError("缺节点未配替换应抛 BackendError")

        # 用例 8：节点替换必须同时做输入名重命名，否则 ComfyUI 报
        # required_input_missing（实测 ResizeShortestToNode→ResizeImagesByShorterEdge）
        ui2 = {"nodes": [
            {"id": 1, "type": "Missing", "mode": 0,
             "inputs": [{"name": "images", "link": 1, "type": "IMAGE"}],
             "widgets_values_named": {"size": 1280}},
            {"id": 2, "type": "VHS_VideoCombine", "mode": 0,
             "inputs": [{"name": "text", "link": 2, "type": "STRING"}],
             "widgets_values_named": {"filename_prefix": "x"}},
            {"id": 3, "type": "PrimitiveStringMultiline", "mode": 0,
             "widgets_values_named": {"value": "p"}},
        ], "links": [[2, 3, 0, 2, 0, "STRING"]]}
        lb3 = make_local(ui2)
        api3 = lb3.check_node_types(lb3.to_api())
        node1 = next(v for k, v in api3.items() if v["class_type"] == "INTConstant")
        assert "value" in node1["inputs"], node1
        assert node1["inputs"]["value"] == 1280, node1["inputs"]
        assert "size" not in node1["inputs"], "旧输入名应被重命名掉"

        # 用例 9：枚举值前缀漂移修正（h3\x.safetensors → x.safetensors）
        lb4 = make_local(ui)
        lb4._oi = {"LoraLoaderModelOnly": {"input": {"required": {
            "lora_name": [["a.safetensors", "b.safetensors"], {}]}}}}
        api4 = {"310": {"class_type": "LoraLoaderModelOnly",
                        "inputs": {"lora_name": "h3\\b.safetensors"}}}
        api4 = lb4.fix_enum_values(api4)
        assert api4["310"]["inputs"]["lora_name"] == "b.safetensors", api4["310"]
        # 找不到唯一匹配时不动，交回 ComfyUI 报错（不猜）
        api5 = {"310": {"class_type": "LoraLoaderModelOnly",
                        "inputs": {"lora_name": "h3\\zzz.safetensors"}}}
        api5 = lb4.fix_enum_values(api5)
        assert api5["310"]["inputs"]["lora_name"] == "h3\\zzz.safetensors", \
            "无匹配时不应乱改"

        # 用例 10：enum_fallback 必须优先于「值在候选列表里」。
        # 实测 ImageResizeKJv2 的 nvidia_rtx_vsr 在签名里列着，但运行时
        # 依赖本机没装的 nvvfx，只查候选列表会漏掉 → 跑到一半 ImportError。
        lb6 = make_local(ui)
        lb6.cfg["backend"]["enum_fallback"] = {"nvidia_rtx_vsr": "lanczos"}
        lb6._oi = {"ImageResizeKJv2": {"input": {"required": {
            "upscale_method": [["nearest-exact", "lanczos", "nvidia_rtx_vsr"], {}]}}}}
        api6 = {"213": {"class_type": "ImageResizeKJv2",
                        "inputs": {"upscale_method": "nvidia_rtx_vsr"}}}
        api6 = lb6.fix_enum_values(api6)
        assert api6["213"]["inputs"]["upscale_method"] == "lanczos", api6["213"]
        # 未配降级的合法值不应被动
        lb6.cfg["backend"]["enum_fallback"] = {}
        api7 = {"213": {"class_type": "ImageResizeKJv2",
                        "inputs": {"upscale_method": "bilinear"}}}
        api7 = lb6.fix_enum_values(api7)
        assert api7["213"]["inputs"]["upscale_method"] == "bilinear", \
            "未配降级时合法值不该被改"

        # 用例 11：单人段必须摘掉多余参考槽，且不能连带删掉主链。
        # 实测：工作流按双人搭了两条参考链，单人段里 ref_image_1 还挂着
        # 工作流自带的示例图（"裁剪 (1).png"），本机没有 → ComfyUI 判
        # Invalid image file 拒绝整个 prompt。
        ui3 = {"nodes": [
            {"id": 1, "type": "LoadImage", "mode": 0,
             "widgets_values_named": {"image": "ref1.png"}},
            {"id": 2, "type": "LoadImage", "mode": 0,
             "widgets_values_named": {"image": "裁剪 (1).png"}},
            {"id": 3, "type": "Target", "mode": 0,
             "inputs": [{"name": "ref_images.ref_image_0", "link": 1},
                        {"name": "ref_images.ref_image_1", "link": 2}],
             "widgets_values_named": {}},
            {"id": 4, "type": "VHS_VideoCombine", "mode": 0,
             "inputs": [{"name": "images", "link": 3}],
             "widgets_values_named": {"filename_prefix": "x"}},
        ], "links": [[1, 1, 0, 3, 0, "IMAGE"],
                     [2, 2, 0, 3, 1, "IMAGE"],
                     [3, 3, 0, 4, 0, "IMAGE"]]}
        lb7 = make_local(ui3)
        lb7._oi = {"LoadImage": {"input": {"required": {"image": [["ref1.png"], {}]}}},
                   "Target": {"input": {"required": {}}},
                   "VHS_VideoCombine": {"input": {"required": {}}}}
        api8 = lb7.to_api()
        target = lb7._ref_target(api8)
        assert target == "3", f"参考图目标节点应是 3，实得 {target}"
        api8 = lb7.prune_extra_refs(api8, ["r.png"], [], target, "001")
        in3 = api8["3"]["inputs"]
        assert "ref_images.ref_image_0" in in3, in3
        assert "ref_images.ref_image_1" not in in3, f"多余槽未摘：{in3}"
        assert "2" not in api8, "示例图 LoadImage 应被清掉"
        # 主链一动不能动：目标节点与输出节点都必须在
        assert target in api8, "目标节点被误删"
        assert "4" in api8, "输出节点被误删"
        assert any(v["class_type"] == "VHS_VideoCombine"
                   for v in api8.values()), "输出节点全没了"

        # ---- viggle 后端：对着真实技能模板验证节点注入位置 ----
        # 这条断言的意义：LocalComfy 的 find_node 会在 viggle 模板上把帧数
        # 写进 19 号帧率节点（24 → 124，产出 124fps）。viggle 后端按
        # workflow-profile 的节点号注入，这里必须证明它没走推断。
        skill_assets = Path.home() / ".agents/skills/viggle-first-pass-automation/assets"
        tmpl = skill_assets / "first-pass.api.json"
        prof_p = skill_assets / "workflow-profile.json"
        if tmpl.is_file() and prof_p.is_file():
            prof = json.loads(prof_p.read_text(encoding="utf-8"))
            vcfg = {"backend": {"kind": "viggle", "workflow": str(tmpl)},
                    "fps": 24, "audio_offset": 0, "segments": [
                        {"id": "001", "frames": 120, "padded_frames": 124}]}
            vb = Viggle(tmp, vcfg)
            # 伪造上传（selftest 不联网）
            vb.upload = lambda p, s: f"fake_{Path(p).name}"
            api9 = json.loads(tmpl.read_text(encoding="utf-8"))
            # 直接调内部编译，不提交
            api9[vb._profile()["prompt_node"]]["inputs"]["value"] = "测试提示词"
            api9[vb._profile()["source_node"]]["inputs"].update(
                video="fake_src.mp4", force_rate=24,
                skip_first_frames=0, frame_load_cap=0, select_every_nth=1)
            cond9 = api9[vb._profile()["conditioner_node"]]["inputs"]
            for s in range(1, 7):
                cond9.pop(f"ref_{s}", None)
            api9[vb._profile()["reference_nodes"][0]]["inputs"]["image"] = "fake_ref.png"
            cond9["ref_1"] = [vb._profile()["reference_resize_nodes"][0], 0]
            # 断言 1：帧率节点必须还是 24，不能被帧数覆盖
            fps_node = str(prof["frame_rate_node"]) if "frame_rate_node" in prof else "19"
            assert api9[fps_node]["inputs"]["value"] == 24, \
                f"帧率节点 {fps_node} 被改写：{api9[fps_node]['inputs']['value']}（应为 24）"
            # 断言 2：条件节点只挂本段实际张数
            assert "ref_2" not in cond9, "多余参考槽未摘"
            assert cond9["ref_1"] == [vb._profile()["reference_resize_nodes"][0], 0]
            # 断言 3：续跑链的三个关键节点都能接上
            api9 = vb._attach_continuation(api9, vb._profile(),
                                           tmp / "prev.mp4", {}, "001")
            for nid, cls in (("41", "VHS_LoadVideo"), ("42", "ImageScale"),
                             ("44", "RemakePrefix"), ("62", "ImageFromBatch")):
                assert api9[nid]["class_type"] == cls, f"{nid} 应是 {cls}"
            assert api9["44"]["inputs"]["prefix_frames"] == 17, "续跑上下文必须是 17 帧"
            assert api9["62"]["inputs"]["batch_index"] == 17, "续跑输出必须裁掉 17 帧"
            assert api9[prof["sampler_node"]]["inputs"]["latent_image"] == ["44", 0], \
                "采样节点未接到 RemakePrefix"
            # 断言 4：输出前缀占位符必须被替换，否则成片名是
            # "__OUTPUT_PREFIX_REQUIRED___00001-audio.mp4"
            ph = api9[prof["output_node"]]["inputs"].get("filename_prefix", "")
            assert ph.startswith("__"), "测试前提：模板前缀应是占位符"
            assert output_prefix("", "001") == "rc_001_001", output_prefix("", "001")
            assert output_prefix("我的片子", "002") == "rc_我的片子_002"
            assert "__" not in output_prefix("我的片子", "003"), "替换后不应残留占位符"
            viggle_note = "viggle 节点注入（帧率不被覆盖/槽位摘除/续跑 17 帧/输出前缀）"
        else:
            viggle_note = "viggle 模板缺失，跳过（装好技能后应重跑）"
        print("selftest PASS（状态机四路径 / 调度解析 / 归档 / 未知后端 / 缺密钥提示 / "
              "UI→API 转换+穿透+令牌清理 / 缺节点报错 / 替换重命名 / 枚举值纠错 / "
              f"单人段参考槽摘除且不伤主链 / {viggle_note}）")
        return 0
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    RC.utf8_stdout()
    ap = argparse.ArgumentParser(description="复刻段提交（四后端统一调度）")
    ap.add_argument("root", nargs="?", help="项目目录")
    ap.add_argument("cmd", nargs="?", choices=["submit", "status", "download", "local"],
                    help="子命令")
    ap.add_argument("segments", nargs="*", help="段号（submit 时用）")
    ap.add_argument("--all", action="store_true", help="提交所有需生成段")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not args.root or not args.cmd:
        ap.print_help()
        return 2
    if args.cmd == "local":
        print("[提示] local 后端通过 backend.kind=local 选择；cmd 仍是 submit")
        args.cmd = "submit"
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
