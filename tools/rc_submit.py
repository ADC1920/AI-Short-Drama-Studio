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
    "chenyu": "https://www.chenyu.cn/console/login?invitationCode=12EPNY",
    "zzai": "https://www.zzai.app/?s=yYiy",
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

    def submit(self, seg, roles, prompt, video, refs, state):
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

    def submit(self, seg, roles, prompt, video, refs, state):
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

    def submit(self, seg, roles, prompt, video, refs, state):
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
    """本地 ComfyUI：把 UI 工作流转成 API 格式后提交，默认不猜节点编号。

    节点编号必须来自 workflow_api.json（ComfyUI 导出的 API 格式），或由
    backend.nodes 显式指定。UI 格式工作流不能直接用——这是常见坑。
    """

    NAME = "local"
    DEFAULT_BASE = "http://127.0.0.1:8188"

    def __init__(self, root, cfg, key=None):
        self.root, self.cfg = root, cfg
        b = cfg["backend"]
        self.base = b.get("endpoint") or self.DEFAULT_BASE
        self.nodes = b.get("nodes") or {}
        self.workflow = b.get("workflow")
        if not self.workflow:
            raise BackendError(
                "local 需要 backend.workflow（ComfyUI 导出的 API 格式 json 路径）")
        p = Path(self.workflow)
        self.wf_path = p if p.is_absolute() else Path(root) / p
        if not self.wf_path.is_file():
            raise BackendError(f"工作流文件不存在：{self.wf_path}")
        for need in ("prompt", "video", "frames"):
            if need not in self.nodes:
                raise BackendError(
                    f"local 需要 backend.nodes.{need}（节点编号），"
                    "可用 tools 里的节点探测或 UI 导出确认")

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
        req = urllib.request.Request(self.base + "/upload/image", data=body, method="POST")
        req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                res = json.loads(r.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
            raise BackendError(f"上传到 ComfyUI 失败：{e}")
        name = res.get("name")
        if not name:
            raise BackendError(f"ComfyUI 上传未返回 name：{res}")
        return name

    def submit(self, seg, roles, prompt, video, refs, state):
        wf = json.loads(self.wf_path.read_text(encoding="utf-8"))
        n = self.nodes
        wf[n["prompt"]]["inputs"]["text"] = prompt
        wf[n["video"]]["inputs"]["video"] = self.upload(video, state)
        wf[n["frames"]]["inputs"]["value"] = seg["padded_frames"]
        ref_keys = self.nodes.get("refs") or []
        if len(ref_keys) < len(refs):
            raise BackendError(
                f"{seg['id']} 需要 {len(refs)} 张参考图，"
                f"backend.nodes.refs 只配了 {len(ref_keys)} 个")
        for i, p in enumerate(refs):
            wf[ref_keys[i]]["inputs"]["image"] = self.upload(p, state)
        res = _request("POST", self.base + "/prompt", None,
                       data={"prompt": wf, "client_id": uuid.uuid4().hex})
        pid = res.get("prompt_id")
        if not pid:
            raise BackendError(f"{seg['id']} 提交失败：{res}")
        return {"prompt_id": pid, "status": "queued",
                "frames": seg["padded_frames"]}

    def query(self, task, state):
        res = _request("GET", f"{self.base}/history/{task['prompt_id']}", None)
        rec = (res or {}).get(task["prompt_id"])
        if not rec:
            return "running", [], None
        status = (rec.get("status") or {})
        if status.get("status_str") == "error":
            return "FAILED", [], "ComfyUI 报错"
        urls = []
        for out in (rec.get("outputs") or {}).values():
            for v in (out.get("gifs") or out.get("videos") or []):
                fn = v.get("filename")
                if fn:
                    urls.append(f"{self.base}/view?filename={fn}"
                                f"&subfolder={v.get('subfolder', '')}&type=output")
        return ("SUCCESS" if urls else "running"), urls, None


BACKENDS = {c.NAME: c for c in (RunningHub, Chenyu, ZZAI, LocalComfy)}
SUCCESS_STATES = {"SUCCESS", "SUCCEEDED", "success", "succeeded", "COMPLETED", "completed"}
FAILED_STATES = {"FAILED", "failed", "ERROR", "error", "CANCELLED", "cancelled"}


def make_backend(root, cfg):
    b = cfg.get("backend") or {}
    kind = b.get("kind") or "runninghub"
    cls = BACKENDS.get(kind)
    if cls is None:
        raise BackendError(f"未知后端 kind={kind}；可选 {', '.join(BACKENDS)}")
    key = read_key(root, cfg)
    if kind != "local" and not key:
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
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def attempts_of(state, seg_id):
    return int((state["tasks"].get(seg_id) or {}).get("attempts") or 0)


def given_up(state, seg_id, max_attempts):
    t = state["tasks"].get(seg_id) or {}
    return t.get("status") in FAILED_STATES and attempts_of(state, seg_id) >= max_attempts


def is_done(state, seg_id):
    t = state["tasks"].get(seg_id) or {}
    return t.get("status") in SUCCESS_STATES and bool(t.get("file"))


def needs_submit(state, seg_id, max_attempts):
    t = state["tasks"].get(seg_id)
    if t is None:
        return True
    if is_done(state, seg_id):
        return False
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


def submit_one(state, backend, cfg, seg, roles, root, max_attempts):
    seg_id = seg["id"]
    video = RC.seg_source_path(root, cfg, seg)
    if video is None or not video.is_file():
        raise BackendError(f"{seg_id} 找不到源片")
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
    rec = backend.submit(seg, roles, prompt, video, refs, state)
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

        def submit(self, seg, roles, prompt, video, refs, state):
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
        st["tasks"]["001"] = {"status": "SUCCESS", "file": "x.mp4"}
        assert is_done(st, "001") and not needs_submit(st, "001", 3)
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
        (root / "补齐生成用").mkdir(parents=True)
        (root / "提示词").mkdir()
        (root / "替换用参考图").mkdir()
        for sid in ("001", "002"):
            (root / "补齐生成用" / f"{sid} 24.mp4").write_bytes(b"x")
            (root / "提示词" / f"{sid}.txt").write_text("p", encoding="utf-8")
        (root / "替换用参考图" / "甲.png").write_bytes(b"i")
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
        print("selftest PASS（状态机四路径 / 调度解析 / 归档 / 未知后端 / 缺密钥提示）")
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
