# LocateAnything API 服务使用说明

LocateAnything-3B 是一个视觉定位（grounding）服务：输入一张图片 + 一段文字描述，输出匹配目标的**边界框（bbox）或坐标点（point）**，像素坐标。服务以 OpenAI Chat Completions 兼容协议提供 HTTP 接口，任何 OpenAI SDK / requests / curl 都能直接调用。

典型用途：GUI 元素定位（点按钮）、短语定位（单实例/多实例）、开放词表目标检测、场景文字检测、指向（pointing）。

---

## 1. 启动服务

```bash
python api_server.py --model-path /ssd/zj/LocateAnything-3B --port 8000
```

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--model-path` | `/ssd/zj/LocateAnything-3B` | 模型权重目录（HF 格式） |
| `--device` | `cuda` | 推理设备 |
| `--vision-attn` | `sdpa` | 视觉编码器 attention 实现 |
| `--host` | `0.0.0.0` | 监听地址 |
| `--port` | `8000` | 监听端口 |

启动后模型常驻显存，后续请求无需重复加载。首次请求会有一次预热（建议丢弃第一两次请求的耗时统计）。

## 2. 接口列表

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | `{"status": "ok"}`（模型已加载）/ `"loading"` |
| GET | `/v1/models` | 模型列表，返回 `locate-anything-3b` |
| POST | `/v1/chat/completions` | **核心接口**，所有任务都走这里 |

`/v1/chat/completions` 不支持流式：`stream=true` 返回 400。

## 3. 快速开始

### 3.1 curl

```bash
B64=$(base64 -w0 images/ui/40.jpg)
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d "{
    \"model\": \"locate-anything-3b\",
    \"task\": \"ground_gui_box\",
    \"messages\": [{
      \"role\": \"user\",
      \"content\": [
        {\"type\": \"text\", \"text\": \"the go on button\"},
        {\"type\": \"image_url\", \"image_url\": {\"url\": \"data:image/jpeg;base64,${B64}\"}}
      ]
    }]
  }"
```

### 3.2 Python + requests

```python
import base64, json, requests

def locate(image_path: str, query: str, task: str = "ground_gui_box") -> dict:
    b64 = base64.b64encode(open(image_path, "rb").read()).decode()
    resp = requests.post(
        "http://127.0.0.1:8000/v1/chat/completions",
        json={
            "model": "locate-anything-3b",
            "task": task,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": query},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }],
        },
        timeout=300,
    )
    resp.raise_for_status()
    return json.loads(resp.json()["choices"][0]["message"]["content"])

result = locate("images/ui/40.jpg", "the go on button")
print(result["boxes"])        # [{"x1": 975.24, "y1": 921.6, "x2": 1080.0, "y2": 992.64}]
print(result["no_object"])    # False
```

### 3.3 OpenAI SDK

```python
from openai import OpenAI
import base64, json

client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="not-needed")
b64 = base64.b64encode(open("images/ui/40.jpg", "rb").read()).decode()

resp = client.chat.completions.create(
    model="locate-anything-3b",
    messages=[{
        "role": "user",
        "content": [
            {"type": "text", "text": "the go on button"},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ],
    }],
    extra_body={"task": "ground_gui_point"},   # 自定义扩展字段
)
print(json.loads(resp.choices[0].message.content))
```

## 4. 请求参数

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `model` | str | `"locate-anything-3b"` | 模型 ID |
| `messages` | list | 必填 | 取**最后一条** user 消息；content 必须是数组且含 `image_url` 部分（纯字符串 content 报 400）。多个 text 部分用空格拼接为查询词；只取第一个 `image_url`。多轮历史被忽略 |
| `task` | str | `"ground_multi"` | 见下表 |
| `categories` | list[str] | `null` | 仅 `task="detect"` 使用；缺省时回退用查询词作为单类别 |
| `temperature` | float | `0.7` | 采样温度 |
| `top_p` | float | `0.9` | nucleus 采样 |
| `max_tokens` | int | `2048` | 最大生成 token 数（映射到 `max_new_tokens`） |
| `stream` | bool | `false` | **必须为 false**，true 报 400 |
| `output_type` | str | `null` | 保留字段，当前**无效果**（box/point 由 `task` 决定） |

图片要求：`image_url.url` 支持 `data:image/jpeg;base64,...` 数据 URI 或裸 base64 字符串；PIL 能打开的任意格式（JPEG/PNG 等）均可。查询词对 `detect_text` 非必需。

> 注意：服务端固定 `do_sample=True`，`temperature=0` 并不等于确定性贪心解码。同一请求多次结果可能略有差异（尤其是目标不存在时，框会跳动）。需要稳定输出时，见 §8 进程内 `generation_mode="slow"`。

### task 一览

| task | 功能 | 文字描述（query） | 输出 |
|---|---|---|---|
| `ground_gui_box` | GUI 元素定位（按钮/图标/输入框…） | 必填 | bbox |
| `ground_gui_point` | GUI 元素定位，返回可点击点 | 必填 | point |
| `ground_single` | 短语定位，单个实例 | 必填 | bbox |
| `ground_multi` | 短语定位，全部实例 | 必填 | bbox |
| `detect` | 开放词表检测 / 文档版面分析 | 可选（可用 `categories` 代替） | bbox（带类别） |
| `detect_text` | 场景文字检测（OCR 定位） | 不需要 | bbox |
| `point` | 指向：任意物体返回一个点 | 必填 | point |

## 5. 响应格式

标准 Chat Completions 外壳；`choices[0].message.content` 是一个 **JSON 字符串**，解析后：

```json
{
  "query": "the go on button",
  "task": "ground_gui_box",
  "image_width": 1080,
  "image_height": 1920,
  "no_object": false,
  "boxes": [{"x1": 975.24, "y1": 921.6, "x2": 1080.0, "y2": 992.64}],
  "points": [],
  "raw_answer": "<ref>the go on button</ref><box><903><480><1000><517></box><|im_end|>"
}
```

| 字段 | 说明 |
|---|---|
| `image_width` / `image_height` | 服务端解码后图片尺寸，坐标的参照系 |
| `no_object` | `true` 表示没找到目标（`raw_answer` 含 `<box>none</box>`），此时 `boxes`/`points` 为空 |
| `boxes` | 像素坐标 bbox 列表 `{x1, y1, x2, y2}` |
| `points` | 像素坐标点列表 `{x, y}` |
| `raw_answer` | 模型原始输出。token 格式：bbox `<ref>标签</ref><box><x1><y1><x2><y2></box>`，point `<box><x><y></box>`，坐标是 `[0,1000]` 整数（÷1000 即相对坐标）；`detect` 任务会输出多个 `<ref>类别</ref><box>…</box>` 对，需要类别名时从 `raw_answer` 里取 |

`usage` 字段为占位（全 0），耗时请客户端自测。

## 6. 全部任务示例

完整可运行代码见 **`api_demo.py`**（含可视化）。最小片段：

```python
from api_demo import LocateAnythingClient

client = LocateAnythingClient()                     # 默认 http://127.0.0.1:8000
img_b64_url = client.encode_file("images/ui/40.jpg")

# 1. GUI 元素 → bbox
client.ground_gui_box(img_b64_url, "the go on button")
# 2. GUI 元素 → 可点击点
client.ground_gui_point(img_b64_url, "the go on button")
# 3. 单实例短语定位
client.ground_single(img_b64_url, "the go on button")
# 4. 多实例短语定位
client.ground_multi(img_b64_url, "buttons")
# 5. 开放词表检测（可多类别，也支持自然语言类别描述）
client.detect(img_b64_url, categories=["button", "icon", "text"])
# 6. 场景文字检测
client.detect_text(img_b64_url)
# 7. 指向任意物体
client.point(img_b64_url, "the go on button")
```

运行整个演示并保存标注图：

```bash
python api_demo.py --image images/ui/40.jpg          # 跑全部 7 个任务
python api_demo.py --image images/ui/40.jpg --task ground_gui_point
python api_demo.py --image shot.png --max-width 540  # 客户端降采样，提速 ~10×
```

## 7. 错误处理

| HTTP 状态 | 触发条件 |
|---|---|
| 400 | `stream=true`；task 不在 7 个枚举内；没有 user 消息；content 是纯字符串；没有 `image_url`；base64 / 图片解码失败；`detect` 既无 `categories` 也无查询词 |
| 503 | 模型尚未加载完成 |
| 其余 | 网络超时等（推理大图可能 >10 s，客户端超时建议 ≥300 s） |

## 8. 性能参考与调优

单并发端到端实测（`bench_bbox.py`，warmup 后 20 次均值）：

| 输入分辨率 | 平均延迟 | 帧率 |
|---|---|---|
| 1080×1920 | ~4.1–4.3 s | ~0.24 FPS |
| 540×960 | ~0.43 s | ~2.3 FPS |

- **耗时由输入分辨率（视觉 token 数）决定，与内容无关**：像素 4× → 耗时约 10×。
- 采集端如果是 1080p，先在客户端缩到 540 宽再编码发送，帧率约 2.3 FPS（`api_demo.py --max-width 540`）。
- 延迟极稳定（组内 min–max 波动 <1%），无长尾；服务为串行处理，并发请求会排队。
- 查询目标不存在时（`no_object=true`），bbox 输出每次可能不同，属模型采样行为。

## 9. 备选：进程内直接调用（不走 HTTP）

不启服务也能用，加载一次模型常驻，省去 base64/HTTP 开销，且暴露全部能力（生成模式、视觉提示、batch runtime）：

```python
from PIL import Image
from locateanything_worker import LocateAnythingWorker

worker = LocateAnythingWorker("/ssd/zj/LocateAnything-3B")   # device="cuda"
img = Image.open("example.jpg").convert("RGB")

# 与 HTTP task 一一对应的便捷方法（返回 {"answer": "<ref>..</ref><box>..</box>", ...}）
worker.detect(img, ["person", "car", "bicycle"])      # 开放词表检测
worker.detect_text(img)                               # 场景文字检测
worker.ground_single(img, "the search button")        # 单实例
worker.ground_multi(img, "people wearing red shirts") # 多实例
worker.ground_gui(img, "the search button", output_type="point")  # GUI，box|point
worker.point(img, "the traffic light")                # 指向

# 底层通用接口：generation_mode = "fast"(MTP) | "slow"(NTP) | "hybrid"(默认)
result = worker.predict(img, "Point to: the traffic light.",
                        generation_mode="hybrid", max_new_tokens=2048,
                        temperature=0.7, top_p=0.9, top_k=0, repetition_penalty=1.1)

# 坐标解析（answer → 像素坐标）
boxes  = LocateAnythingWorker.parse_boxes(result["answer"], img.width, img.height)
points = LocateAnythingWorker.parse_points(result["answer"], img.width, img.height)
```

构造参数：`model_path, device="cuda", dtype=bfloat16, use_batch_runtime=False, attn="la_flash", vision_attn="auto", scheduler="pipeline", group_size=0, strict_attn=False`。

**batch runtime（高吞吐）**：需要 HF 仓库的 `batch_utils/`、`kernel_utils/` 在 `PYTHONPATH` 上（`hf download nvidia/LocateAnything-3B --local-dir LocateAnything-3B` 后进入该目录）：

```python
worker = LocateAnythingWorker(
    "nvidia/LocateAnything-3B",
    use_batch_runtime=True,        # 开启后 predict 自动走 batch 路径
    attn="la_flash",               # FlashAttention varlen 稀疏 range plan
    vision_attn="flash_attention_2",
    scheduler="pipeline",
)
results = worker.detect_batch([
    (Image.open("street_1.jpg"), ["person", "car"]),
    (Image.open("street_2.jpg"), ["traffic light", "bus"]),
])
```

**视觉提示（以图搜图）**：用图片裁剪代替文字类别查询。`visual_prompt`（PIL 图）或 `visual_prompt_box`（从原图裁剪，坐标格式 `normalized_1000`/`normalized_1`/`pixel`），占位符 `<visual_prompt>` / `{visual_prompt}` 或 `replace_text` 指定插入位置。⚠️ 当前发布的 `nvidia/LocateAnything-3B` 权重**尚不支持**视觉提示推理，此接口面向后续权重版本。

```python
worker.detect_visual_prompt(img, visual_prompt_box=[500, 500, 700, 600])  # 0-1000 归一化
worker.predict(img, "Find <visual_prompt> in the image.", visual_prompt=crop_img)
```

## 10. 相关文件

| 文件 | 说明 |
|---|---|
| `api_server.py` | FastAPI 服务本体（OpenAI 兼容层） |
| `locateanything_worker.py` | 进程内 worker，全部模型能力 |
| `api_demo.py` | **完整功能演示客户端**（7 个 task + 可视化 + 计时） |
| `bench_bbox.py` | 延迟/帧率基准测试 |
| `locate.py` | OpenAI SDK 最小示例 |
| `test_api_client.py` | 接口冒烟测试 |
