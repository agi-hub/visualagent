#!/usr/bin/env python3
"""api_demo.py — LocateAnything API 完整功能示例。

覆盖全部 7 个 task（ground_gui_box / ground_gui_point / ground_single /
ground_multi / detect / detect_text / point），带计时、结果解析与可视化。

用法:
    python api_demo.py                              # 默认图片跑全部任务
    python api_demo.py --image images/ui/40.jpg
    python api_demo.py --image shot.png --task ground_gui_point
    python api_demo.py --image shot.png --max-width 540   # 降采样提速 ~10x

前置: 服务已启动  python api_server.py --model-path /ssd/zj/LocateAnything-3B
文档: API_USAGE.md
"""
import argparse
import base64
import io
import json
import re
import sys
import time

import requests
from PIL import Image, ImageDraw

DEFAULT_BASE_URL = "http://127.0.0.1:8000"


# --------------------------------------------------------------------------- #
# 客户端封装
# --------------------------------------------------------------------------- #

class LocateAnythingClient:
    """LocateAnything 服务的轻量客户端（requests 实现，无 OpenAI SDK 依赖）。"""

    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout: float = 300.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    # ---- 基础 ----

    @staticmethod
    def encode_file(path: str) -> str:
        """本地图片 → base64 数据 URI。"""
        with open(path, "rb") as f:
            return "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()

    @staticmethod
    def encode_image(img: Image.Image, fmt: str = "JPEG", quality: int = 90) -> str:
        """PIL Image → base64 数据 URI（先 resize 再用这个）。"""
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format=fmt, quality=quality)
        return f"data:image/{fmt.lower()};base64," + base64.b64encode(buf.getvalue()).decode()

    def health(self) -> dict:
        return self._get("/health")

    def models(self) -> dict:
        return self._get("/v1/models")

    # ---- 核心请求 ----

    def request(
        self,
        image_url: str,
        query: str = "",
        task: str = "ground_multi",
        categories: list = None,
        temperature: float = 0.7,
        top_p: float = 0.9,
        max_tokens: int = 2048,
    ) -> dict:
        """发一次请求，返回解析后的 payload dict（见 API_USAGE.md §5）。

        raises requests.HTTPError: 4xx/5xx（detail 在响应体里）
        """
        payload = {
            "model": "locate-anything-3b",
            "task": task,
            "temperature": temperature,
            "top_p": top_p,
            "max_tokens": max_tokens,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": query},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ],
            }],
        }
        if categories:
            payload["categories"] = categories

        t0 = time.perf_counter()
        resp = requests.post(
            f"{self.base_url}/v1/chat/completions", json=payload, timeout=self.timeout
        )
        dt = time.perf_counter() - t0
        resp.raise_for_status()
        result = json.loads(resp.json()["choices"][0]["message"]["content"])
        result["latency_s"] = dt
        return result

    # ---- 7 个 task 的语义化封装 ----

    def ground_gui_box(self, image_url: str, phrase: str, **kw) -> dict:
        """GUI 元素定位 → bbox（点按钮前先拿框）。"""
        return self.request(image_url, phrase, task="ground_gui_box", **kw)

    def ground_gui_point(self, image_url: str, phrase: str, **kw) -> dict:
        """GUI 元素定位 → 可点击点。"""
        return self.request(image_url, phrase, task="ground_gui_point", **kw)

    def ground_single(self, image_url: str, phrase: str, **kw) -> dict:
        """短语定位，返回单个实例 bbox。"""
        return self.request(image_url, phrase, task="ground_single", **kw)

    def ground_multi(self, image_url: str, phrase: str, **kw) -> dict:
        """短语定位，返回全部实例 bbox。"""
        return self.request(image_url, phrase, task="ground_multi", **kw)

    def detect(self, image_url: str, categories: list = None, query: str = "", **kw) -> dict:
        """开放词表检测 / 文档版面分析。categories 优先，缺省回退 query。"""
        return self.request(image_url, query, task="detect", categories=categories, **kw)

    def detect_text(self, image_url: str, **kw) -> dict:
        """场景文字检测（OCR 定位），无需查询词。"""
        return self.request(image_url, task="detect_text", **kw)

    def point(self, image_url: str, phrase: str, **kw) -> dict:
        """指向：返回目标一个点。"""
        return self.request(image_url, phrase, task="point", **kw)

    # ---- 内部 ----

    def _get(self, path: str) -> dict:
        resp = requests.get(f"{self.base_url}{path}", timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()


# --------------------------------------------------------------------------- #
# 结果解析与可视化
# --------------------------------------------------------------------------- #

def parse_labels(raw_answer: str) -> dict:
    """从 raw_answer 提取 '坐标 token → 类别名' 映射（detect 任务用）。

    格式: <ref>label</ref><box><x1><y1><x2><y2></box> 或 <box><x><y></box>
    """
    labels = {}
    for m in re.finditer(r"(?:<ref>(.*?)</ref>)?<box>((?:<\d+>)+)</box>", raw_answer):
        if m.group(1):
            labels[m.group(2)] = m.group(1)
    return labels


def draw_result(image: Image.Image, result: dict, save_path: str) -> None:
    """把服务端返回的 boxes/points 画到图片上并保存。"""
    img = image.copy()
    draw = ImageDraw.Draw(img)
    labels = parse_labels(result.get("raw_answer", ""))

    for box in result.get("boxes", []):
        coords = (box["x1"], box["y1"], box["x2"], box["y2"])
        draw.rectangle(coords, outline="red", width=4)
        label = labels.get(
            "<" + "><".join(str(int(round(v / (img.width if i % 2 == 0 else img.height) * 1000)))
                            for i, v in enumerate(coords[:4])) + ">", ""
        )
        if label:
            draw.text((box["x1"] + 4, box["y1"] + 4), label, fill="red")

    for pt in result.get("points", []):
        x, y, r = pt["x"], pt["y"], 8
        draw.ellipse((x - r, y - r, x + r, y + r), fill="blue", outline="white", width=2)

    img.save(save_path)


def print_result(title: str, result: dict) -> None:
    status = "no_object=True (未找到目标)" if result.get("no_object") else ""
    print(f"[{title}] {result['latency_s']:.2f}s  "
          f"boxes={len(result.get('boxes', []))}  points={len(result.get('points', []))}  {status}")
    print(f"  raw_answer: {result.get('raw_answer', '')[:200]}")
    print(f"  boxes:  {json.dumps(result.get('boxes', [])[:3], ensure_ascii=False)}"
          + (" ..." if len(result.get("boxes", [])) > 3 else ""))
    print(f"  points: {json.dumps(result.get('points', [])[:3], ensure_ascii=False)}"
          + (" ..." if len(result.get("points", [])) > 3 else ""))


# --------------------------------------------------------------------------- #
# 演示主流程
# --------------------------------------------------------------------------- #

def load_image(path: str, max_width: int = 0) -> Image.Image:
    img = Image.open(path).convert("RGB")
    if max_width and img.width > max_width:
        h = round(img.height * max_width / img.width)
        img = img.resize((max_width, h))
    return img


def run_task(client: LocateAnythingClient, name: str, image_url: str) -> dict:
    """按 task 名执行对应的演示调用。"""
    if name == "ground_gui_box":
        return client.ground_gui_box(image_url, "the go on button")
    if name == "ground_gui_point":
        return client.ground_gui_point(image_url, "the go on button")
    if name == "ground_single":
        return client.ground_single(image_url, "the go on button")
    if name == "ground_multi":
        return client.ground_multi(image_url, "buttons")
    if name == "detect":
        return client.detect(image_url, categories=["button", "icon", "text"])
    if name == "detect_text":
        return client.detect_text(image_url)
    if name == "point":
        return client.point(image_url, "the go on button")
    raise ValueError(f"unknown task {name!r}")


ALL_TASKS = ["ground_gui_box", "ground_gui_point", "ground_single",
             "ground_multi", "detect", "detect_text", "point"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", default="images/ui/40.jpg", help="输入图片路径")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--task", choices=ALL_TASKS, help="只跑单个 task（默认全部）")
    parser.add_argument("--out", default="demo_output", help="可视化结果保存目录")
    parser.add_argument("--max-width", type=int, default=0,
                        help="客户端降采样到指定宽度（如 540，提速 ~10x）")
    args = parser.parse_args()

    client = LocateAnythingClient(args.base_url)
    print("health:", client.health())
    print("models:", client.models())

    image = load_image(args.image, args.max_width)
    image_url = (client.encode_file(args.image) if not args.max_width
                 else client.encode_image(image))
    print(f"image: {args.image} -> {image.width}x{image.height}"
          + (" (resized)" if args.max_width else ""))

    import os
    os.makedirs(args.out, exist_ok=True)

    tasks = [args.task] if args.task else ALL_TASKS
    total = 0.0
    for name in tasks:
        print(f"\n=== {name} ===")
        try:
            result = run_task(client, name, image_url)
        except requests.HTTPError as exc:
            detail = exc.response.text[:300] if exc.response is not None else ""
            print(f"  HTTP {exc.response.status_code if exc.response is not None else '?'}: {detail}")
            continue
        total += result["latency_s"]
        print_result(name, result)
        draw_result(image, result, f"{args.out}/{name}.jpg")

    n = len(tasks)
    if n:
        print(f"\n共 {n} 个 task，总耗时 {total:.1f}s，平均 {total / n:.2f}s "
              f"({n / total:.2f} FPS)，标注图已保存到 {args.out}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
