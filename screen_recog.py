"""持续截屏 -> LocateAnything 识别 -> 结果落盘。

用法:
  python screen_recog.py                     # 默认 detect_text(场景文字), 写 results/screen_log.jsonl
  python screen_recog.py --task ground_gui_box --query "the search box"
  python screen_recog.py --monitor 1 --scale 0.25 --fps
参数:
  --host     服务地址 (默认 http://192.168.9.24:8000)
  --task     见 API_USAGE.md 七种 task (默认 detect_text)
  --query    文字查询 (detect_text 不需要)
  --scale    缩放比例, 默认 0.25 (真实分辨率的 1/4)
  --monitor  mss 显示器编号, 默认 1 (主屏)
  --out      结果文件 (默认 results/screen_log.jsonl, JSONL 追加)
按 Ctrl+C 停止。
"""
import argparse
import base64
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import mss
import requests
from PIL import Image

TASKS_WITHOUT_QUERY = {"detect_text"}



def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="http://192.168.9.24:8000")
    p.add_argument("--task", default="detect_text")
    p.add_query = p.add_argument("--query", default=None)
    p.add_argument("--scale", type=float, default=0.25)
    p.add_argument("--monitor", type=int, default=1)
    p.add_argument("--out", default="results/screen_log.jsonl")
    p.add_argument("--jpeg-quality", type=int, default=80)
    return p.parse_args()


def capture_scaled(sct, monitor: int, scale: float, quality: int):
    shot = sct.grab(sct.monitors[monitor])
    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    if scale != 1.0:
        img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))),
                         Image.BILINEAR)
    import io
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue(), img.width, img.height, shot.size


def main():
    args = parse_args()
    if args.query is None and args.task not in TASKS_WITHOUT_QUERY:
        args.query = "screen elements"  # 兜底查询, 可 --query 覆盖
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    print(f"endpoint={args.host} task={args.task} scale={args.scale} -> {out}")

    frame = 0
    with mss.mss() as sct:
        while True:
            t0 = time.perf_counter()
            jpeg, w, h, real = capture_scaled(sct, args.monitor, args.scale, args.jpeg_quality)
            t1 = time.perf_counter()
            record = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "frame": frame,
                "real_size": list(real),
                "sent_size": [w, h],
                "query": args.query,
            }
            try:
                resp = session.post(
                    f"{args.host}/v1/chat/completions",
                    json={
                        "model": "locate-anything-3b",
                        "task": args.task,
                        "messages": [{
                            "role": "user",
                            "content": (
                                ([{"type": "text", "text": args.query}] if args.query else [])
                                + [{"type": "image_url",
                                    "image_url": {"url": "data:image/jpeg;base64,"
                                                  + base64.b64encode(jpeg).decode()}}]
                            ),
                        }],
                    },
                    timeout=300,
                )
                resp.raise_for_status()
                record["result"] = json.loads(resp.json()["choices"][0]["message"]["content"])
                record["ok"] = True
            except Exception as e:  # 网络抖动不中断循环
                record["ok"] = False
                record["error"] = repr(e)
            t2 = time.perf_counter()
            record["latency_ms"] = {
                "capture": round((t1 - t0) * 1000, 1),
                "infer": round((t2 - t1) * 1000, 1),
                "total": round((t2 - t0) * 1000, 1),
            }
            with out.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            if record["ok"]:
                r = record["result"]
                print(f"[{frame}] {w}x{h} total={record['latency_ms']['total']}ms "
                      f"no_object={r.get('no_object')} boxes={len(r.get('boxes', []))}")
            else:
                print(f"[{frame}] FAILED: {record['error']}", file=sys.stderr)
            frame += 1


if __name__ == "__main__":
    main()
