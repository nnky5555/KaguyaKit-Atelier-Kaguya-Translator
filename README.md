# KaguyaKit — 竹子社 (Atelier Kaguya / アトリエかぐや) 通用汉化工具

> **Atelier Kaguya (`[SCR-MESSAGE]ver4.0` / `[SCR-PARAMS]v05.x` / `LINK6`) 引擎通用 Galgame 汉化工作台与 MCP 服务**  
> Universal Localization Studio & MCP Server for Atelier Kaguya Visual Novels — Zero Python required for end users.

[![Release](https://img.shields.io/github/v/release/nnky5555/KaguyaKit-Atelier-Kaguya-Translator?style=flat-square)](https://github.com/nnky5555/KaguyaKit-Atelier-Kaguya-Translator/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows-0078D6?style=flat-square)]()

---

## 45 秒上手教程动画 | Video Tutorial

https://github.com/user-attachments/assets/794366f7-7124-43de-8eae-ab22ff3bdc8c

---

## 简介 | Overview

**KaguyaKit** 是一款专为**竹子社（Atelier Kaguya / アトリエかぐや）**自研 ADV 引擎开发的**一站式开源汉化工具**，无需安装 VS Code 或 Python 环境，双击即可使用：

- **自动解包与原版保护**：自动识别 `[SCR-MESSAGE]ver4.0` 剧本与 `[SCR-PARAMS]v05.x` 配置，备份核心原版文件并生成 SHA-256 校验清单，支持一键无损恢复日文原版。
- **动态免转区 `Start_chs.exe` 修补**：零硬编码地址，自动动态扫描 32 位 PE 结构，完成 `message.dat → message.chs` 重定向、中文字库 `SimHei` / `GB2312 (0x86)` 修补、免转区编码钩子（保留中文/日文路径音频不丢失）、窗口标题自定义及常见系统菜单/弹窗汉化。
- **简洁可视化表格工作台**：自动以清晰表格呈现全部角色名、选项与正文对白；`\n` 与 `{FN}/{LN}` 占位符彩色徽章高亮显示；支持实时检索、按状态/类型筛选、原地点击手动修改与快捷键操作。
- **通用 AI Agent 联动 & 按需本地大模型翻译**：
  - **内置标准 MCP Server**：纯 Python 标准库实现，打包版 `KaguyaKit.exe --mcp` 免装 Python 即可接入 **Antigravity、Claude Desktop、Cursor、Cherry Studio、Cline** 等任意主流支持 MCP 的 AI 客户端，AI 翻译进度**实时同步到图形窗口表格**。
  - **按需一键部署本地翻译模型（v1.02 新增）**：主程序保持约 13 MB 轻量化，默认不预装大模型；点击顶部 **`本地模型翻译`** 即可一键从 GitHub Releases 自动拉取精简版 `llama-server`（Vulkan GPU 加速，约 31 MB）与 `GalTransl-v4-4B-2601 (Q5_K_S)`（约 2.63 GB，4 GB 显存即可流畅运行），支持断点续传、SHA-256 校验拼合与无状态滑动窗口翻译，也支持直接导入本地 `.gguf` 模型或接入 Ollama / LM Studio。
- **自定义告警规则与一键排版（v1.02 新增）**：支持自由配置单行字数与行数上限、缺字/占位符检测，并提供「一键排版」自动重排超限译文；动态保留 `{FN}/{LN}` 主角姓名占位符并自动修复 `Save/env.ini` 缓存姓名。
- **双语与主题切换**：内置 **简体中文 / English** 一键切换（切换为英文后界面文字及生成的工程目录、TSV 表头、脚本与补丁说明全为英文）以及 **白天 / 夜间模式**。
- **自定义署名与一键出包**：支持任意译者/汉化组自定义 ID 与游戏窗口标题，一键打包可分享的 `.zip` 汉化补丁并直接启动测试。

---

## 下载与快速上手 | Quick Start

### 普通用户（推荐，免装 Python）
1. 前往右侧 **[Releases](https://github.com/nnky5555/KaguyaKit-Atelier-Kaguya-Translator/releases)** 页面下载最新版 **`KaguyaKit_v1.02.zip`** 并解压（仅约 13 MB，默认不内置本地大模型）。
2. 双击 **`KaguyaKit.exe`** 启动独立工作台窗口。
3. 点击左上角 **`选文件夹` (`Folder`)** 选中竹子社游戏根目录（包含 `Start.exe` 与 `message.dat`），点击 **`运行 / 载入` (`Open / Init`)** 即可自动初始化并展示全部对白表格。
4. 任选一种方式完成翻译：
   - **本地模型一键翻译**：点击顶部绿色按钮 **`本地模型翻译`** → 点击 **`一键部署本地模型`**，软件会自动下载、校验并部署同款 Vulkan 推理引擎与 `GalTransl-v4-4B` 模型（也可直接导入本机已有的 `.gguf` 模型或对接 Ollama / LM Studio）；
   - **接入外部 AI Agent**：点击右上角 **`连接 AI (MCP)`** 接入你的 AI 客户端完成翻译；
   - **手动精修**：直接在表格中点击译文修改，并可使用右上角 `更多 ▾` 里的 **`定义告警规则`** 与 **`一键排版`**。
5. 点击 **`打包补丁` (`Build Patch`)** 生成 `message.chs`、部署进游戏并导出可分享的 `.zip` 补丁，点击 **`启动中文版` (`Launch Game`)** 即可开玩！

> **注意**：在简体中文 Windows 下请直接双击 `Start_chs.exe` 启动，**切勿使用 Locale Emulator 等转区工具运行 `Start_chs.exe`**，否则会导致乱码。

---

## 连接任意主流 AI Agent（MCP 配置）

点击软件右上角 **`连接 AI (MCP)`** 可一键复制适配你当前电脑路径的配置 JSON。标准格式如下：

```json
{
  "mcpServers": {
    "kaguya_translator": {
      "command": "D:\\Path\\To\\KaguyaKit.exe",
      "args": ["--mcp"]
    }
  }
}
```

内置 MCP 工具列表：
- `kaguya_project_info`：读取当前游戏元数据、主角默认姓名、翻译进度与格式规范
- `kaguya_open_project`：打开或初始化指定游戏目录
- `kaguya_get_untranslated`：分批拉取未翻译对白（自动附带前文上下文）
- `kaguya_search`：按关键词、编号、角色名或告警状态检索条目
- `kaguya_submit_translations`：批量写回译文（自动保护 `\n`、`{FN}`、`{LN}` 及 GBK 编码并实时刷新界面）
- `kaguya_check_quality`：执行质量体检与缺字检查
- `kaguya_export_patch`：一键封包并导出可分享补丁

---

## 从源码运行与自行打包 | Build from Source

本项目核心代码仅使用 **Python 标准库**（零第三方运行依赖）：

```bash
# 直接以源码运行图形工作台
python kaguya_studio.py

# 使用 PyInstaller 打包单文件独立 EXE（需安装 pyinstaller）
pip install pyinstaller
pyinstaller --noconfirm --clean --onefile --noconsole --name KaguyaKit ^
  --icon app_icon.ico ^
  --hidden-import kaguya_kit --hidden-import kaguya_mcp --hidden-import local_llm_translator ^
  --add-data "studio_ui.html;." --add-data "app_icon.ico;." ^
  kaguya_studio.py
```

---

## 适用引擎与关键词 | Supported Engine

- 制作社 / Brand：**竹子社 / Atelier Kaguya / アトリエかぐや**（含 Honky-Tonk Pumpkin、Berkshire Yorkshire、Dreizehn 等分支）
- 引擎特征 / Engine Signature：`[SCR-MESSAGE]ver4.0`、`[SCR-PARAMS]v05.7` / `v05.8`、`LINK6` `.arc`、`Start.exe` (32-bit PE)

## 开源协议 | License

本项目代码基于 [MIT License](LICENSE) 开源，仅供个人学习与游戏本地化技术交流使用，请支持正版游戏。  
可选一键部署的本地模型 `SakuraLLM/GalTransl-v4-4B-2601` 遵循其原仓库协议 **[CC BY-NC-SA 4.0](https://huggingface.co/SakuraLLM/GalTransl-v4-4B-2601)**（仅限个人学习与非商业汉化交流使用，严禁商用）；推理引擎基于 MIT 协议的 `llama.cpp`。
