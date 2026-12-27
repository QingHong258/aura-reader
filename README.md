<p align="center">
  <img src="static/icon.png" alt="灵光阅读 · Aura Reader" width="96" height="96" />
</p>

<h1 align="center">灵光阅读 · Aura Reader</h1>

<p align="center">
  <strong>极简、羽毛级、零绑定的本地桌面电子书阅读器</strong><br />
  <sub>纯源码仅 ~326 KB · 无 Electron 巨型框架 · 支持 EPUB / PDF / TXT / Markdown · PDF 自由画笔批注与导出 · 流式翻译 · AI 共读 · Edge TTS 朗读</sub>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Version-v1.0.5-2c6d4e" alt="Version" />
  <img src="https://img.shields.io/badge/Source%20Code-326%20KB-4fa67a" alt="Code Size" />
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776ab" alt="Python" />
  <img src="https://img.shields.io/badge/License-AGPL--3.0-8b5638" alt="License" />
</p>

---

> *“一定距离之外的独一无二的现象，无论它有多近。” — 瓦尔特·本雅明《摄影小史》*  
> *在浙江吴语里，“灵光”也意为“厉害、好使、靠谱”。愿你翻开书页时，灵光常在。*

## 核心特性

- **极速轻量，拒绝臃肿**：全套前后端纯原生代码仅 **~326 KB**（零 React / Vue / Electron / PDF.js），Windows 绿色版压缩包仅 **~30 MB**，复用系统 Edge / Chrome 独立窗口（关闭窗口自动退出后台服务，无 Edge/Chrome 时自动回退默认浏览器），后端 3 本书 LRU 内存上限。
- **多格式阅读与大 PDF 秒开**：
  - 原生支持 **EPUB / PDF / TXT / Markdown**，直接拖入窗口即可导入；
  - **PDF 按章懒加载**：实测 1,090 页大部头 PDF 从 24 秒优化至 **~0.26 秒秒开**；
  - **重排 / 原版智能双模式**：自动识别扫描件、横向画册与双栏论文（默认进原版页）或单栏文字书（默认进智能重排），并按书自动记住你的切换偏好；
  - **PDF 原版页极简批注套件（v1.0.1 新增）**：右侧可折叠纯图标悬浮工具栏，支持 **4 色自由画笔、橡皮整笔擦除、可拖拽自由文本批注、撤销 / 重做（`Ctrl+Z` / `Ctrl+Y`）、页面缩放**，并支持**一键导出带永久矢量批注的新 PDF**；
  - **扫描件友好**：无文字扫描页自动显示原图，并在每页右下角提供极简 `P.x · ✎` 胶囊按钮随时记页级笔记。
- **安静克制的精读体验**：
  - **独立左侧多级折叠目录 + 全书关键词搜索**（保留 PDF / EPUB 原书多级书签树与精准跳页，懒加载 PDF 同样支持 100% 全书检索）；
  - **轻量多书标签栏**（最多同时挂 5 本书，零多余 DOM 内存）；
  - **三套精选皮肤**：`暖素纸` / `护眼绿` / `暗夜`（夜间模式自动柔和降亮 PDF 原版页）；
  - **三色荧光笔与批注**：晴蓝（重点）· 玫红（摘录）· 亮黄（疑问），支持跨段落选择并逐段精确恢复高亮，一键导出 Markdown；
  - 精确记忆滚动位置、右侧功能栏支持拖动调宽、书库按最近阅读自动置顶、等宽数字排版、`← / → / Esc` 快捷键。
- **零额外配置的 AI 共读与流式翻译**：
  - 接入任意 **OpenAI 兼容接口**（DeepSeek / 智谱 / OpenAI / 本地 Ollama 等），支持 `/v1`、`/v3`、`/v4` 自动路径识别；
  - **划词流式翻译**：选中外文单词或句子即刻逐字流式出译文（自动区分词典释义与学术/文学句段），支持 **`贴到段下`** 双语对照与 **`存为批注`**，不污染聊天历史；
  - **右侧 AI 聊书**：支持轻量 Markdown 渲染、按书自动保存最近 20 条记录、一键 **`复制对话`**。
- **免费高拟真语音朗读（Edge TTS）**：支持多款中英文自然语音、语速调节、**划词读选段**，以及开启朗读栏后**单击任意段落开始连读**。
- **数据完全归你所有**：所有书籍、封面与 JSON 笔记均存在本地，支持在书库 **`⚙ 数据目录`** 中一键迁移整个数据目录（方便接入 OneDrive / 坚果云同步，AI API Key 独立保存在本机应用目录中，不会随数据目录上传云盘）、一键清理临时缓存，以及页脚手动 **`检查更新`**（连接 GitHub Releases，绝不静默弹窗）。
- **批注可靠保存（v1.0.3）**：PDF 原版页采用「手动保存（顶栏保存图标 / `Ctrl+S`）+ 每 30 秒自动保存」，离开或切书前提供三选一提醒；按页独立保存并自动保留 `.bak` 备份，支持多窗口同页自动合并；全阅读模式统一顶栏保存状态，失败时标红并可一键重试；后台仅在明确关窗后宽限退出，电脑休眠或切屏不再误杀；支持跨版本自动记住数据目录位置。
- **版本更新小报**：升级后首次打开自动显示本版本更新内容，点“知道了”后把已读版本记入当前书库的 `settings.json`，同一份数据里不再重复打扰；重新解压到新的数据目录可重新看到提示。书库页脚“更新内容”可随时回看，从旧版本升级时会合并展示跨过的版本说明。
- **选择数据目录更可靠**：Windows 文件夹选择器使用真实显示的置顶 owner 窗口并主动切到前台，避免被浏览器窗口盖住后找不到。
- **划线与批注可随手清理**：阅读侧栏和首页“全部划线”的每条记录都有同一枚线性垃圾桶按钮；确认框只保留标题、摘录与取消／删除。成功后立即重取服务端列表并刷新正文、侧栏和当前弹窗，不用重开；失败保留原记录。
- **删除范围说清楚**：删单条划线只影响软件内记录与未来导出，已导出的 Markdown／PDF 不变；删整本书只删书库副本、进度、划线和手写，原始导入文件与已导出成品不受影响。

---

## 快速开始

### 方式一：Windows 绿色免安装版（推荐普通用户）
1. 前往本仓库右侧 **[Releases](../../releases)** 下载 `灵光阅读-v1.0.5-绿色免安装版.zip`；
2. 完整解压到任意目录，双击 **`灵光阅读.exe`** 即可使用（无需安装 Python）；
3. 首次运行如遇 Windows SmartScreen 提示，点「更多信息 → 仍要运行」即可。

### 方式二：通过 Scoop 安装（Windows）
```powershell
scoop bucket add aura-reader https://github.com/QingHong258/aura-reader
scoop install aura-reader/aura-reader
```
安装后会自动创建开始菜单快捷方式「灵光阅读」及命令行入口 `aura-reader`，升级时自动保留本地书库与配置。

### 方式三：源码运行（Windows / macOS / Linux）
需要 Python 3.10+：

```bash
git clone https://github.com/QingHong258/aura-reader.git
cd aura-reader
pip install -r requirements.txt
python launcher.py
```

---

## 自行打包 Windows 绿色版 & 运行测试

### 一键构建绿色免安装版
```powershell
pip install pyinstaller
powershell -ExecutionPolicy Bypass -File .\scripts\build_portable.ps1
```
打包脚本会自动压缩内嵌静态前端、剔除未使用的 PyMuPDF 可选模型与 Tk 运行时、写入 `.exe` 版本与版权属性，并在 `dist/` 下生成纯净的 `灵光阅读-v1.0.5-绿色免安装版.zip`（绝不包含本地 `data/` 与 `storage.json`）。

### 运行自动化回归测试
```bash
python tests/test_smoke.py
```
测试会自动在临时目录与随机端口上启动隔离实例，验证 DOM ID 完整性、PDF 上传/懒加载/重排/搜索/JPEG 渲染、三色批注导出、存储安全校验、明确告别式自动退出、按页版本冲突、`.bak` 灾难恢复、旧批注无损迁移与级联删除。

---

## 开源协议与致谢

- 本项目遵循 **[AGPL-3.0](LICENSE)** 开源协议，免费开放使用与学习；二次分发请保留原作者署名并遵守协议条款。
- 第三方依赖许可见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

---

<p align="center">
  <strong>作者: 清泓 · bilibili: 清泓也 · Co-built with 她的吉米奈猫 · 2027</strong>
</p>
