"""三进程架构: 采集 -> 识别 -> 回显。

标注层 (合并画到一张图):
  绿/多彩框: Windows UIA 桌面元素 (非最小化+未被遮挡窗口的全部控件)
  橙色框:    网页可点击元素 (经 CDP 读 DOM, 覆盖无语义角色的 div/span 按钮;
             需浏览器以 --remote-debugging-port=9222 --force-renderer-accessibility 启动)
  (--api 时) 紫框: 帧差显著区域;  红框: LocateAnything detect 检出

用法:
  python screen_salient.py --monitor 1
  python screen_salient.py --api
Ctrl+C 或关窗停止。
"""
import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import time
import multiprocessing as mp
from datetime import datetime, timezone
from pathlib import Path

import mss
import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont

SHOT_NAME = "latest_shot.jpg"
ANNOTATED_NAME = "latest_annotated.jpg"
CDP_URL = "http://127.0.0.1:9222/json"

# 一次 detect 请求的全部类别 (--api 时使用)
CATEGORIES = "menu bar,window,title bar,taskbar,icon"


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="http://192.168.9.24:8000")
    p.add_argument("--task", default="detect")
    p.add_argument("--categories", default=CATEGORIES)
    p.add_argument("--scale", type=float, default=0.25, help="送检缩放, 坐标 ×(1/scale) 还原")
    p.add_argument("--monitor", type=int, default=1)
    p.add_argument("--out-dir", default="results/salient")
    p.add_argument("--share-dir", default="results/salient/share")
    p.add_argument("--jpeg-quality", type=int, default=90)
    p.add_argument("--capture-fps", type=float, default=8.0)
    p.add_argument("--diff-threshold", type=int, default=25)
    p.add_argument("--max-regions", type=int, default=5)
    p.add_argument("--uia-depth", type=int, default=13, help="UIA 树遍历深度")
    p.add_argument("--uia-max-elems", type=int, default=800)
    p.add_argument("--cdp", action="store_true",
                   help="启用 CDP 网页可点击元素 (橙框); 需浏览器开 9222 调试端口")
    p.add_argument("--moving", action="store_true",
                   help="变动元素模式: 只显示帧差变化区域内的 UIA 元素")
    p.add_argument("--debug-uia", action="store_true",
                   help="打印 UIA 根窗口列表及跳过原因 (诊断弹窗/菜单)")
    p.add_argument("--api", action="store_true",
                   help="启用远程识别 (红框/紫框); 默认关闭")
    p.add_argument("--no-preview", action="store_true")
    return p.parse_args()


def atomic_save(path: Path, data: bytes):
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    for _ in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.02)
    os.replace(tmp, path)


def read_latest(path: Path):
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None, 0.0
    try:
        return path.read_bytes(), mtime
    except OSError:
        return None, 0.0


# ---------- UIA 桌面元素 ----------
def uia_elements(max_elems=800, max_depth=13, debug=False):
    """走 Windows UI Automation 树。收集所有非最小化顶层窗口的全部控件,
    并用 WindowFromPoint 做遮挡检测: 元素中心点命中的顶层窗口不是它所属的
    窗口 => 被其他窗口盖住, 丢弃。最小化窗口只报假坐标, 天然被尺寸过滤。
    debug=True 时打印每个根窗口子节点及跳过原因 (诊断弹出菜单等)。
    返回 [{x1,y1,x2,y2,type,name}] (虚拟屏幕坐标)。"""
    import ctypes
    from ctypes import wintypes
    import uiautomation as uia

    user32 = ctypes.windll.user32

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    def top_hwnd_at(x, y):
        pt = POINT(x, y)
        user32.WindowFromPoint.restype = wintypes.HWND
        hwnd = user32.WindowFromPoint(pt)
        if not hwnd:
            return 0
        return user32.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT

    elems = []
    seen = set()

    def walk(c, depth, root_hwnd):
        if len(elems) >= max_elems or depth > max_depth:
            return
        r = None
        for _ in range(3):  # 并发下 COM 偶发超时, 重试而非放弃整棵子树
            try:
                r = c.BoundingRectangle
                break
            except Exception:
                time.sleep(0.05)
        if r is None:
            return
        if r.width() < 8 or r.height() < 8:
            return
        key = (r.left, r.top, r.right, r.bottom)
        cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
        if root_hwnd != -1 and top_hwnd_at(cx, cy) != root_hwnd:  # 被别的窗口挡住
            return
        if key not in seen:
            seen.add(key)
            elems.append({"x1": r.left, "y1": r.top, "x2": r.right,
                          "y2": r.bottom, "type": c.ControlTypeName,
                          "name": (c.Name or "")[:24]})
        children = None
        for _ in range(3):
            try:
                children = c.GetChildren()
                break
            except Exception:
                time.sleep(0.05)
        if not children:
            return
        for ch in children:
                walk(ch, depth + 1, root_hwnd)

    try:
        root = uia.GetRootControl()
        for c in root.GetChildren():
            if '回显' in (c.Name or ''):
                continue
            try:
                r = c.BoundingRectangle
            except Exception:
                continue
            if r.width() > 30 and r.height() > 30:
                # hwnd=0 的 XAML/弹出窗口(现代应用菜单等)也收;
                # 无 hwnd 的窗口跳过遮挡检测 (WindowFromPoint 无法匹配)
                walk(c, 0, c.NativeWindowHandle or -1)
            elif debug:
                print(f"[uia-debug] SKIP {c.ControlTypeName} "
                      f"class={c.ClassName!r} name={(c.Name or '')[:24]!r} "
                      f"rect=({r.left},{r.top},{r.width()}x{r.height()}) "
                      f"hwnd={c.NativeWindowHandle} size太小")
    except Exception as e:
        print(f"[uia] {e!r}", file=sys.stderr)
    if debug:
        print(f"[uia-debug] total={len(elems)}")
        for c in root.GetChildren():
            try:
                r = c.BoundingRectangle
                print(f"[uia-debug] ROOT {c.ControlTypeName} class={c.ClassName!r} "
                      f"name={(c.Name or '')[:30]!r} rect=({r.left},{r.top},"
                      f"{r.width()}x{r.height()}) hwnd={c.NativeWindowHandle}")
            except Exception:
                pass
    return elems


# ---------- 帧差 + 连通域矩形化 (small 尺度坐标) ----------
def diff_regions(prev_gray, cur_gray, threshold: int, min_area: int, max_regions: int):
    if prev_gray is None or prev_gray.shape != cur_gray.shape:
        return []
    mask = (np.abs(cur_gray.astype(np.int16) - prev_gray.astype(np.int16)) > threshold)
    for _ in range(2):
        m = mask.copy()
        m[1:, :] |= mask[:-1, :]
        m[:-1, :] |= mask[1:, :]
        m[:, 1:] |= mask[:, :-1]
        m[:, :-1] |= mask[:, 1:]
        mask = m
    h, w = mask.shape
    visited = np.zeros_like(mask, dtype=bool)
    rects = []
    for sy, sx in zip(*np.nonzero(mask)):
        if visited[sy, sx]:
            continue
        stack = [(sy, sx)]
        visited[sy, sx] = True
        y0 = y1 = sy
        x0 = x1 = sx
        area = 0
        while stack:
            y, x = stack.pop()
            area += 1
            y0 = min(y0, y); y1 = max(y1, y)
            x0 = min(x0, x); x1 = max(x1, x)
            for ny, nx in ((y-1, x), (y+1, x), (y, x-1), (y, x+1)):
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not visited[ny, nx]:
                    visited[ny, nx] = True
                    stack.append((ny, nx))
        if area >= min_area:
            mx = 4
            rects.append([int(max(0, x0-mx)), int(max(0, y0-mx)),
                          int(min(w, x1+mx+1)), int(min(h, y1+mx+1))])
    rects.sort(key=lambda r: (r[2]-r[0]) * (r[3]-r[1]), reverse=True)
    return rects[:max_regions]


# ---------- API (LocateAnything) ----------
def detect(host, task, jpeg_bytes, categories, session):
    b64 = base64.b64encode(jpeg_bytes).decode()
    resp = session.post(
        f"{host}/v1/chat/completions",
        json={
            "model": "locate-anything-3b", "task": task, "categories": categories,
            "messages": [{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": "data:image/jpeg;base64," + b64}}]},
        ]},
        timeout=300)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("choices"):
        raise RuntimeError(f"empty choices: {str(data)[:200]}")
    return json.loads(data["choices"][0]["message"]["content"])


def _parse_refs(raw_answer: str):
    return re.findall(r"<ref>(.*?)</ref>", raw_answer or "")


# ---------- CDP: 网页可点击元素 (无语义角色的 div/span, UIA 看不见) ----------
_WEB_JS = """
(() => {
  if (document.visibilityState !== 'visible') return JSON.stringify({dpr: 1, els: []});
  const vw = window.innerWidth, vh = window.innerHeight;
  const out = [];
  const dpr = window.devicePixelRatio || 1;
  for (const el of document.querySelectorAll('body *')) {
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || s.pointerEvents === 'none') continue;
    const clickable = el.tagName === 'BUTTON' || el.tagName === 'A' ||
      el.getAttribute('role') === 'button' || el.onclick || s.cursor === 'pointer';
    if (!clickable) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 10 || r.height < 8) continue;
    if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) continue;  // 只留视口内
    const t = ((el.getAttribute('aria-label') || el.innerText || el.title ||
                el.tagName) + '').trim().replace(/\\s+/g, ' ').slice(0, 16);
    out.push([r.x, r.y, r.width, r.height, t]);
  }
  return JSON.stringify({dpr: dpr, els: out});
})()
"""


def web_clickables(timeout=0.4):
    """经 CDP 收集各标签页的可点击元素。返回
    [{x1,y1,x2,y2,name,dpr,doc_w,doc_h}] (CSS 像素, 相对网页文档区)。
    CDP 不可用时返回 []。"""
    try:
        targets = requests.get(CDP_URL, timeout=timeout).json()
    except Exception:
        return []
    import websocket
    out = []
    for t in targets:
        if t.get("type") != "page":
            continue
        try:
            ws = websocket.create_connection(t["webSocketDebuggerUrl"], timeout=2,
                                             suppress_origin=True)
            ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                "params": {"expression": _WEB_JS,
                                           "returnByValue": True}}))
            deadline = time.time() + 2
            while time.time() < deadline:
                msg = json.loads(ws.recv())
                if msg.get("id") == 1:
                    payload = (msg.get("result", {}).get("result", {}) or {}).get("value")
                    if payload:
                        d = json.loads(payload)
                        for x, y, w, h, n in d["els"]:
                            out.append({"x1": x, "y1": y, "x2": x + w, "y2": y + h,
                                        "name": n, "dpr": d["dpr"]})
                    break
            ws.close()
        except Exception:
            continue
    return out


def map_web_to_screen(web_boxes, uia_boxes):
    """网页 CSS 坐标 -> 屏幕: 以尺寸最接近的 UIA DocumentControl 为文档区。
    无法匹配时返回 []。"""
    docs = [b for b in uia_boxes if b["type"] == "DocumentControl"]
    if not docs or not web_boxes:
        return []
    by_dpr = {}
    for b in web_boxes:
        by_dpr.setdefault(b["dpr"], []).append(b)
    screen = []
    for dpr, group in by_dpr.items():
        w = max(b["x2"] for b in group) - min(b["x1"] for b in group)
        h = max(b["y2"] for b in group) - min(b["y1"] for b in group)
        doc = min(docs, key=lambda d: abs((d["x2"] - d["x1"]) - w / dpr)
                  + abs((d["y2"] - d["y1"]) - h / dpr))
        ox, oy = doc["x1"], doc["y1"]
        for b in group:
            sx1, sy1 = ox + b["x1"] * dpr, oy + b["y1"] * dpr
            sx2, sy2 = ox + b["x2"] * dpr, oy + b["y2"] * dpr
            if sx2 - sx1 < 4 or sy2 - sy1 < 4:
                continue
            # 只留落在文档区内的部分
            sx1, sy1 = max(sx1, doc["x1"]), max(sy1, doc["y1"])
            sx2, sy2 = min(sx2, doc["x2"]), min(sy2, doc["y2"])
            if sx2 - sx1 < 4 or sy2 - sy1 < 4:
                continue
            screen.append({"x1": sx1, "y1": sy1, "x2": sx2, "y2": sy2,
                           "type": "web", "name": b["name"]})
    return screen


# ---------- 标注 ----------
def _box_color(seed: str):
    """由 seed 稳定生成高饱和随机色 (同一元素每帧颜色一致)。"""
    h = hashlib.md5(seed.encode("utf-8")).hexdigest()
    return tuple(int(h[i:i+2], 16) | 0x60 for i in (0, 2, 4))


FONT = None


def _get_font():
    global FONT
    if FONT is None:
        for name in ("msyh.ttc", "simhei.ttf", "arial.ttf"):  # 中文优先
            try:
                FONT = ImageFont.truetype(f"C:/Windows/Fonts/{name}", 18)
                break
            except OSError:
                continue
        if FONT is None:
            try:
                FONT = ImageFont.load_default(size=18)
            except TypeError:
                FONT = None
    return FONT


def annotate(full: Image.Image, uia_boxes, web_boxes, salient_full, detect_boxes,
             cursor=None):
    """cursor=(x, y) 为显示器相对坐标, 画一个醒目的位置标记。"""
    img = full.copy()
    draw = ImageDraw.Draw(img)
    font = _get_font()

    def labeled(x1, y1, x2, y2, color, text, width):
        x1, y1 = min(x1, x2), min(y1, y2)
        x2, y2 = max(x1, x2), max(y1, y2)
        draw.rectangle([x1, y1, x2, y2], outline=color, width=width)
        if text:
            ty = max(0, y1 - 24)
            draw.rectangle([x1, ty, x1 + 10 * len(text) + 10, ty + 22], fill=color)
            draw.text((x1 + 5, ty + 3), text, fill=(0, 0, 0), font=font)

    # 橙框: 网页可点击元素
    for b in web_boxes:
        labeled(b["x1"], b["y1"], b["x2"], b["y2"],
                (255, 140, 0), f"click:{b['name']}", 2)
    # 绿/多彩框: UIA 桌面元素
    for b in uia_boxes:
        text = f"{b['type']}:{b['name'][:12]}" if b["name"] else b["type"]
        labeled(b["x1"], b["y1"], b["x2"], b["y2"],
                _box_color(text), text, 2)
    # 紫框: 显著区域
    for x1, y1, x2, y2 in salient_full:
        labeled(x1, y1, x2, y2, (160, 32, 240), "salient", 4)
    # 红框: 模型检出
    for b in detect_boxes:
        labeled(b["x1"], b["y1"], b["x2"], b["y2"],
                (255, 0, 0), b.get("_category", ""), 3)
    if cursor:
        cx, cy = cursor
        draw.ellipse([cx - 14, cy - 14, cx + 14, cy + 14],
                     outline=(255, 255, 0), width=3)
        draw.line([cx - 26, cy, cx + 26, cy], fill=(255, 255, 0), width=2)
        draw.line([cx, cy - 26, cx, cy + 26], fill=(255, 255, 0), width=2)
        draw.text((cx + 18, cy + 8), "cursor", fill=(255, 255, 0), font=font)
    return img


# ---------- 进程 1: 采集 ----------
def capture_proc(share_dir: Path, monitor: int, fps: float, quality: int, stop):
    interval = 1.0 / max(fps, 0.1)
    with mss.mss() as sct:
        while not stop.is_set():
            t0 = time.perf_counter()
            try:
                shot = sct.grab(sct.monitors[monitor])
                img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=quality)
                atomic_save(share_dir / SHOT_NAME, buf.getvalue())
            except Exception as e:
                print(f"[capture] {e!r}", file=sys.stderr)
            dt = interval - (time.perf_counter() - t0)
            if dt > 0:
                stop.wait(dt)


# ---------- 进程 2: 识别 ----------
def recognize_proc(args, categories, stop):
    share_dir = Path(args.share_dir)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    log_path = out / "log.jsonl"
    session = requests.Session()
    prev_gray = None
    last_mtime = 0.0
    frame = 0

    while not stop.is_set():
        data, mtime = read_latest(share_dir / SHOT_NAME)
        if data is None or mtime <= last_mtime:
            stop.wait(0.05)
            continue
        last_mtime = mtime
        t0 = time.perf_counter()
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "frame": frame}
        try:
            full = Image.open(io.BytesIO(data)).convert("RGB")
            W, H = full.size
            small = full.resize((int(W * args.scale), int(H * args.scale)),
                                Image.BILINEAR)

            # 1) UIA 桌面元素 (绿/多彩框)
            uia_raw = uia_elements(args.uia_max_elems, args.uia_depth,
                                   debug=args.debug_uia)
            with mss.mss() as sct:
                mon = sct.monitors[args.monitor]
            ox, oy = mon["left"], mon["top"]
            uia_boxes = []
            for e in uia_raw:
                cx = (e["x1"] + e["x2"]) / 2 - ox
                cy = (e["y1"] + e["y2"]) / 2 - oy
                if not (0 <= cx < W and 0 <= cy < H):
                    continue
                if '回显' in e["name"]:
                    continue
                uia_boxes.append({"x1": e["x1"] - ox, "y1": e["y1"] - oy,
                                  "x2": e["x2"] - ox, "y2": e["y2"] - oy,
                                  "type": e["type"], "name": e["name"]})

            # 2) CDP 网页可点击元素 (橙框), 用 UIA DocumentControl 映射到屏幕
            web_screen = []
            if args.cdp:
                web_boxes = web_clickables()
            # 3) 帧差显著区域 (本地计算, 不需要 API); --moving 时用于筛选变动元素
            salient_full = []
            need_diff = args.api or args.moving
            if need_diff:
                cur_gray = np.asarray(small.convert("L"))
                min_area = int(2e-4 * cur_gray.shape[0] * cur_gray.shape[1])
                rects = diff_regions(prev_gray, cur_gray, args.diff_threshold,
                                     min_area, args.max_regions)
                prev_gray = cur_gray
                inv = 1.0 / args.scale
                salient_full = [[int(x1*inv), int(y1*inv), int(x2*inv), int(y2*inv)]
                                for x1, y1, x2, y2 in rects]
            else:
                prev_gray = None  # API/差分恢复后从下一帧重新差分

            # --moving: 只保留落在显著区域内的 UIA 元素
            if args.moving:
                def in_salient(b):
                    for x1, y1, x2, y2 in salient_full:
                        if b["x1"] < x2 and b["x2"] > x1 and b["y1"] < y2 and b["y2"] > y1:
                            return True
                    return False
                uia_boxes = [b for b in uia_boxes if in_salient(b)]

            boxes = []
            if args.api:
                buf = io.BytesIO()
                small.save(buf, "JPEG", quality=args.jpeg_quality)
                r = detect(args.host, args.task, buf.getvalue(), categories, session)
                boxes = [dict(b, x1=b["x1"]*inv, y1=b["y1"]*inv,
                              x2=b["x2"]*inv, y2=b["y2"]*inv,
                              _category=b.get("label"))
                         for b in r["boxes"]]
                for b, seg in zip(boxes, _parse_refs(r.get("raw_answer", ""))):
                    if seg:
                        b["_category"] = seg

            # 光标位置 (显示器相对坐标)
            import ctypes.wintypes
            pt = ctypes.wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            cursor = (pt.x - ox, pt.y - oy) if (0 <= pt.x - ox < W and 0 <= pt.y - oy < H) \
                else None

            annotated = annotate(full, uia_boxes, web_screen,
                                 salient_full if args.api else [], boxes, cursor)
            buf2 = io.BytesIO()
            annotated.save(buf2, "JPEG", quality=90)
            atomic_save(share_dir / ANNOTATED_NAME, buf2.getvalue())
            img_path = out / f"frame_{frame:06d}.png"
            annotated.save(img_path)
            rec.update(uia_count=len(uia_boxes), web_count=len(web_screen),
                       boxes=boxes, salient_rects=salient_full,
                       annotated=str(img_path), ok=True)
        except Exception as e:
            rec["ok"] = False
            rec["error"] = repr(e)

        rec["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        if rec["ok"]:
            print(f"[{frame}] uia={rec['uia_count']} web={rec['web_count']} "
                  f"{rec['latency_ms']}ms -> {rec['annotated']}")
        else:
            print(f"[{frame}] FAILED: {rec['error']}", file=sys.stderr)
        frame += 1


# ---------- 进程 3: 回显 ----------
def display_proc(share_dir: Path, stop):
    import tkinter as tk
    from PIL import ImageTk

    root = tk.Tk()
    root.geometry("1280x800")
    root.title("screen_salient 回显 (多彩=UIA元素 橙=网页可点击; --api: 紫=显著区域 红=模型检出)")
    label = tk.Label(root, bg="black")
    label.pack(fill="both", expand=True)
    state = {"photo": None, "raw": None}

    def fit(img, w, h):
        w = max(w, 100)
        h = max(h, 100)
        s = min(w / img.width, h / img.height)
        return img.resize((max(1, int(img.width * s)), max(1, int(img.height * s))),
                          Image.LANCZOS)

    def on_resize(event):
        if state["raw"] is not None:
            img = fit(state["raw"], event.width, event.height)
            state["photo"] = ImageTk.PhotoImage(img)
            label.configure(image=state["photo"], width=img.width, height=img.height)

    root.bind("<Configure>", on_resize)

    def tick():
        if stop.is_set():
            root.destroy()
            return
        data, _ = read_latest(share_dir / ANNOTATED_NAME)
        if data is not None:
            state["raw"] = Image.open(io.BytesIO(data)).convert("RGB")
            img = fit(state["raw"], label.winfo_width(), label.winfo_height())
            state["photo"] = ImageTk.PhotoImage(img)
            label.configure(image=state["photo"], width=img.width, height=img.height)
        root.after(150, tick)

    root.after(150, tick)
    root.mainloop()
    stop.set()


def main():
    args = parse_args()
    categories = [c.strip() for c in args.categories.split(",") if c.strip()]
    share_dir = Path(args.share_dir)
    share_dir.mkdir(parents=True, exist_ok=True)
    print(f"endpoint={args.host} api={'ON' if args.api else 'OFF'} "
          f"cdp={'ON' if args.cdp else 'OFF'} scale={args.scale} "
          f"capture_fps={args.capture_fps}")

    stop = mp.Event()
    procs = [
        mp.Process(target=capture_proc,
                   args=(share_dir, args.monitor, args.capture_fps,
                         args.jpeg_quality, stop), daemon=True),
        mp.Process(target=recognize_proc, args=(args, categories, stop), daemon=True),
    ]
    if not args.no_preview:
        procs.append(mp.Process(target=display_proc, args=(share_dir, stop), daemon=True))
    for pr in procs:
        pr.start()
    try:
        while any(pr.is_alive() for pr in procs):
            time.sleep(0.3)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        for pr in procs:
            pr.join(timeout=3)


if __name__ == "__main__":
    main()
