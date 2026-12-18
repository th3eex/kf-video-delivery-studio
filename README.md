# K&F Video Delivery Studio

原生 macOS 商业视频自动化后期交付桌面软件（跨平台架构，核心引擎与 UI 可无缝扩展至 Windows / Linux）。

## 快速启动

1. 在工作区根目录直接双击打开原生桌面应用：
   - **`K&F Video Delivery Studio.app`**
2. 启动后即可体验：
   - 点击右上角 **「载入样例项目」**（或直接把包含 4K 母版、`.fcpxmld`、字幕表 `.csv/.xlsx` 的文件夹拖入窗口）；
   - 进入 **「人工校对台」** 查看三色风险雷达、7 语种自动分行与实时 16:9 / 3:4 / 9:16 单帧预览，并逐镜头切换竖屏构图（满屏裁切焦点偏移 / 完整+模糊底 / 左右→上下分屏 / 自由缩放）；
   - 返回 **「交付工作台」** 点击 **「一键批量生成所选版本」** 并发产出全部 12 个标准化成品与 `Delivery_QA_Report.csv` 自动体检单。

## 工程目录结构

```text
kf-delivery-studio/
├── engine/                 # 跨平台核心引擎 (Python 3 + FFmpeg)
│   ├── config.py           # 12 版本标准矩阵、四槽位品牌资产自动发现与持久化
│   ├── fcpxml_parser.py    # FCPXML / .fcpxmld 递归解析 (时间节点 + 坐标 + 镜头切点 + 片尾入点 + AI标识)
│   ├── subtitle_table.py   # CSV / XLSX 多语言需求表容错解析与对齐
│   ├── layout_engine.py    # 四层多语言自适应排版引擎 + 三色风险雷达
│   ├── renderer.py         # FFmpeg 滤镜编排、单帧预览、按镜头横转竖、控体积(<100MB/≤50MB)与 Auto-QA
│   └── server.py           # 本地 HTTP JSON API 服务
├── native-macos/           # 原生 macOS Swift 宿主与渲染器
│   ├── text_renderer.swift # CoreText / CoreGraphics 像素宽度测算与超清透明字幕 PNG 渲染器
│   ├── app_main.swift      # AppKit + WKWebView 原生窗口宿主 (原生拖放/NSOpenPanel/Finder/通知)
│   └── build_macos.sh      # 一键重新编译 `K&F Video Delivery Studio.app`
├── ui/                     # 极简 macOS HIG 前端 (4 大视图 + 偏好设置，零构建依赖)
└── scripts/
    └── test_e2e_sample.py  # 真实样本端到端回归验收脚本
```

## 重新编译原生 macOS 应用

```zsh
./native-macos/build_macos.sh
```
