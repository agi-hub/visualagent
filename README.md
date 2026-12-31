# visualagent — 实时屏幕理解与标注系统

对 Windows 桌面做**实时截屏 → 多来源元素感知 → 帧差稀疏检测 → 合并标注**，
输出可视化窗口和机器可读的结果文件，为屏幕自动化 / GUI Agent 提供感知底座。

核心脚本：`screen_salient.py`（约 600 行，三进程架构）。

## 架构

```
进程1 采集 ──8fps──> share/latest_shot.jpg ──> 进程2 识别 ──> share/latest_annotated.jpg
 (mss 截图)          (原子替换写入)             (总取最新帧)     share/latest_result.json
                                                                进程3 回显: Tk 150ms 贴最新图
```

三个进程通过共享目录里的两个文件解耦，写入均为**原子替换**（`atomic_save`），
读取方永远拿到完整文件。识别耗时波动（0.28s ~ 3.7s/帧）不阻塞采集与回显——
回显永远贴最新帧 + 最新结果，允许滞后但永不冻结。

## 元素感知的四个来源（叠加互补）

| 来源 | 函数 | 覆盖范围 | 关键实现 |
|---|---|---|---|
| Windows UIA 控件树 | `uia_elements()` | 原生应用控件：按钮/菜单/文档区/标题栏 | 遍历深度 13、上限 800 个；`WindowFromPoint` 逐元素做**遮挡过滤**（被覆盖窗口的控件不报）；最小化窗口天然被尺寸过滤；COM 偶发超时自动重试 |
| CDP 网页 DOM | `web_clickables()` | 浏览器中无语义角色的 `div/span` 假按钮（UIA 看不见） | 连 Chrome DevTools 协议（`127.0.0.1:9222`），向每个标签页注入 JS：按 `role=button` / `onclick` / `cursor:pointer` 判定可点击，取 `getBoundingClientRect` + `aria-label`/`innerText`，只留视口内元素 |
| CSS→屏幕坐标映射 | `map_web_to_screen()` | 把网页坐标换算到屏幕 | 以尺寸最接近的 UIA `DocumentControl` 为文档区原点，按 `devicePixelRatio` 缩放，裁剪到文档区内 |
| 帧差显著区域 | `diff_regions()` | 画面里"刚变化的东西"：弹窗/新消息/加载动画 | 灰度帧差 → 阈值 → 连通域 → 矩形化 |

`--api` 时再叠加远程语义识别（`detect()`，LocateAnything 服务），
按类别（menu bar/window/title bar/taskbar/icon）框出目标。

### 稀疏处理（本系统的核心思路）

不对每帧全屏做重识别：

- UIA/CDP 语义结构缓存复用（变化少，非每帧重建）；
- 只对**帧差检出的稀疏变化区域**做细粒度识别；
- 静态屏约 0.28s/帧，开销集中在真正有变化的位置。

## 输出

- 可视化：`share/latest_annotated.jpg`（回显窗口实时贴图，Ctrl+C 或关窗停止）
- 机器可读：`share/latest_result.json` + `results/salient/log.jsonl`
  （每帧一行：时间戳、真实/发送分辨率、全部框的**全分辨率虚拟屏幕坐标**，
  可直接供下游自动化程序消费，不只给人看）

框色约定：
- 绿/多彩框 = UIA 桌面元素（颜色按控件名 hash 稳定分配，同名同色）
- 橙色框 = CDP 网页可点击元素
- 紫框 = 帧差显著区域（`--api`）
- 红框 = LocateAnything 检出（`--api`）

## 用法

```bash
# 基础: UIA 桌面元素 + 回显
python screen_salient.py --monitor 1

# 加网页元素 (浏览器需先开调试端口):
#   chrome/msedge --remote-debugging-port=9222 --force-renderer-accessibility
python screen_salient.py --cdp

# 变动元素模式: 只标注帧差区域内有变化的 UIA 元素
python screen_salient.py --moving

# 全量: 叠加远程语义识别
python screen_salient.py --api
```

常用参数：`--capture-fps`（采集帧率）、`--diff-threshold`（帧差灵敏度）、
`--max-regions`（最多显著区域数）、`--uia-depth`/`--uia-max-elems`（UIA 遍历范围）、
`--debug-uia`（打印根窗口列表及跳过原因，诊断弹窗/菜单漏检）。

## 依赖

```
pip install mss numpy pillow requests websocket-client uiautomation comtypes
```

远程识别（`--api`）另需可访问 `API_USAGE.md` 所述的 LocateAnything 服务，
服务地址用 `--host` 指定；不用 `--api` 则无需该服务。

## 已知边界

- Electron/CEF 应用（钉钉/VS Code 等）内部控件对 UIA 不透明，只能拿到
  `Chrome Legacy Window` 外壳——需加 `--force-renderer-accessibility` 启动参数；
- CDP 需浏览器以调试端口启动，且只覆盖 Chromium 系浏览器；
- 帧差对"无像素变化的状态变化"（如菜单已开但画面静止）无感；
- 多显示器下所有坐标为虚拟屏幕坐标系（可为负值），消费方需按原样使用。

## 其他文件

- `screen_recog.py` — 早期的整帧识别循环版本（单进程，`results/screen_log.jsonl`），
  保留作对照；
- `api_demo.py` — LocateAnything API 的独立调用示例；
- `_test_uia_child.py` — UIA 子树遍历的手工测试脚本。
