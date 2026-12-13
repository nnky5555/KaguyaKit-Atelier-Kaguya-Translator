# KaguyaKit — 竹子社 (Atelier Kaguya / アトリエかぐや) 通用汉化工具

> **Atelier Kaguya (`[SCR-MESSAGE]ver4.0` / `[SCR-PARAMS]v05.x` / `LINK6`) 引擎通用 Galgame 汉化工作台与 MCP 服务**  
> Universal Localization Studio & MCP Server for Atelier Kaguya Visual Novels — Zero Python required for end users.

[![Release](https://img.shields.io/github/v/release/nnky5555/KaguyaKit-Atelier-Kaguya-Translator?style=flat-square)](https://github.com/nnky5555/KaguyaKit-Atelier-Kaguya-Translator/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows-0078D6?style=flat-square)]()

---

## 简介 | Overview


https://github.com/user-attachments/assets/acf396e1-676c-400f-832d-a625bef0f561


**KaguyaKit** 是一款专为**竹子社（Atelier Kaguya / アトリエかぐや）**自研 ADV 引擎开发的**一站式开源汉化工具**，免装 Python 与 VS Code，双击即可使用：

- **自动解包与原版保护**：自动识别 `[SCR-MESSAGE]ver4.0` 剧本与 `[SCR-PARAMS]v05.x` 配置，备份核心原版文件并生成 SHA-256 校验清单，支持一键无损恢复日文原版。
- **动态免转区 `Start_chs.exe` 修补**：零硬编码地址，动态扫描 32 位 PE 结构，完成 `message.dat → message.chs` 重定向、中文字库 `SimHei` / `GB2312 (0x86)` 修补、免转区编码钩子（保留中文/日文路径音频不丢失）、动态 `{FN}/{LN}` 主角姓名兼容及常见系统菜单汉化。
- **简洁可视化表格工作台**：清晰呈现全部角色名、选项与正文对白；`\n` 与 `{FN}/{LN}` 占位符彩色徽章高亮显示；支持实时检索、按状态/类型筛选、原地点击编辑与快捷键操作。
- **按需一键部署本地大模型（v1.02 新增）**：主程序保持约 13 MB 轻量化，默认不预装大模型；需要离线翻译时可在软件内一键部署 Vulkan 加速 `llama-server` 引擎与 `GalTransl-v4-4B-2601 (Q5_K_S)` 模型（4 GB 显存即可运行），支持断点续传、SHA-256 校验拼合、无状态滑动窗口翻译及本地 `.gguf` 导入。
- **通用 AI Agent 联动（内置标准 MCP Server）**：纯 Python 标准库实现，`KaguyaKit.exe --mcp` 免装 Python 即可接入 **Antigravity、Claude Desktop、Cursor、Cherry Studio、Cline** 等任意主流支持 MCP 的 AI 客户端，AI 翻译进度**实时同步到图形窗口表格**。
- **自定义告警规则与一键排版（v1.02 新增）**：支持自由设置单行字符与行数上限、缺字/占位符检测，并提供「一键排版」自动重排超限译文。
- **双语与主题切换**：内置 **简体中文 / English** 一键切换（同步切换生成的工程目录、TSV 表头与补丁说明语言）以及 **白天 / 夜间模式**。

---

## 详细使用教程 | User Guide

### 第一步：下载并启动工作台

1. 前往右侧 **[Releases](https://github.com/nnky5555/KaguyaKit-Atelier-Kaguya-Translator/releases)** 页面，在最新版（`v1.02`）附件中下载 **`KaguyaKit_v1.02.zip`**（约 12.9 MB）或 **`KaguyaKit_v1.02_Lite.zip`**（约 0.14 MB）并解压到任意**非系统只读目录**（如桌面或文档文件夹）。
   > 注：Release 页面中的 `KaguyaKit_LocalLLM_Engine_win64.zip` 与 `.part1` / `.part2` 是供软件内“一键部署”自动拉取的资源包，**普通用户无需手动下载**。
2. 双击 **`KaguyaKit.exe`**，程序会自动弹出简洁独立的工作台窗口。

---

### 第二步：载入游戏并初始化汉化工程

1. 点击顶部左上角 **`选文件夹`**（`Folder`），选中竹子社游戏根目录（即包含 `Start.exe` 与 `message.dat` 的文件夹）。
2. 点击 **`运行 / 载入`**（`Open / Init`）：
   - 首次载入时，程序会自动在游戏同级目录下创建一个 `*_汉化工程` 文件夹，完整备份原版核心文件、导出全部日文对白到 TSV 表格，并生成免转区修补版 `Start_chs.exe`。
   - 载入完成后，界面主表格会按编号展示全部条目，每条带类型标签（`名` 角色名 / `选` 选项 / `文` 正文）：
     - 蓝色 `↵` 徽章代表原文中的换行符 `\n`；
     - 紫色 `{主角名}` / `{主角姓}` 徽章代表游戏主角动态姓名占位符 `{FN}` / `{LN}`（翻译时请原样保留，游戏内玩家改名后才会实时生效）。
3. **手动编辑快捷键**：点击表格任意一行“中文译文”列即可直接修改；常用快捷键：`Ctrl + Enter` 保存当前行、`Tab` 保存并跳至下一行、`Shift + Tab` 跳至上一行、`Esc` 取消编辑。

---

### 第三步：完成翻译（三种方式任选或混用）

#### 方式 A：软件内一键部署「本地大模型」自动翻译（推荐 · 免费离线）

1. 点击顶部绿色按钮 **`本地模型翻译`**（`Local AI Translate`）。
2. 首次使用时，面板会提示尚未安装本地组件，点击 **`一键部署本地模型 (~2.7 GB)`**：
   - 程序会自动从 GitHub Releases 下载精简版 `llama-server`（Vulkan GPU 推理引擎，约 31.3 MB）与 `GalTransl-v4-4B-2601-Q5_K_S` 模型两段分卷（共约 2.63 GB）；
   - 支持 **断点续传**（可随时点暂停，下次接着下）与 **SHA-256 指纹校验**，下载完毕后自动无损拼合到 `local_llm/` 目录。
   - **网络小贴士**：若直连 GitHub 下载较慢，可在面板内的「GitHub 下载加速前缀」输入框中填入你可用的加速镜像前缀（留空则走系统代理/直连）；如果本机已有现成的 `.gguf` 模型文件，也可直接点击 **`导入已有 .gguf 模型`**。
3. 部署完成后（显示 `本地组件：推理引擎 ✓ · 本地模型 ✓`），确认参数（4 GB 显存保持默认即可：`每批句数 8`、`滑动上文 5`、`显存上下文上限 2048`），也可在「自定义人名 / 术语表」中填入角色译名（格式：`日文->中文 #备注`）。
4. 点击 **`开始 / 继续翻译`**：
   - 程序会自动拉起显卡加速推理，采用**无状态滑动窗口**（每次只携带前几句上文与命中的术语，翻完即清上下文），**翻上万句也不会爆上下文或掉速**；
   - 每一批译文会自动写回表格并实时刷新进度，支持随时点击 **`暂停翻译`** 或 **`隐藏窗口（后台继续）`**；翻译完可点击 **`关闭引擎释放显存`**（直接关闭主窗口也会自动回收显存）。
5. **对接外部本地推理服务**：若你已在用 Ollama、LM Studio 或 Sakura Launcher，也可将「运行模式」切换为 **`自定义 OpenAI 兼容接口`**，填入接口地址与模型名直接调用。

#### 方式 B：接入外部 AI Agent（通用 MCP 协议联动）

1. 点击顶部 **`连接 AI (MCP)`**，一键复制自动生成好的配置 JSON（已自动适配你电脑上的 `KaguyaKit.exe` 路径）。
2. 将配置粘贴到 **Antigravity、Claude Desktop、Cursor、Cherry Studio、Cline** 等任意支持 MCP 的客户端并启用。
3. 在弹窗内点击 **`复制 AI 指令`** 发给你的 AI 客户端，AI 就会分批拉取未翻文本并写回工作台——**工作台表格会实时同步显示每一批最新译文**。

#### 方式 C：手动精修与质检排版

- 利用顶部搜索框与筛选胶囊（`全部` / `未翻译` / `已翻译` / `有告警` / `角色名` / `选项`）快速定位条目。
- 点击右上角 **`更多 ▾ → 定义告警规则`**，可按目标游戏的对话框大小自由调整「单行字符上限」（默认 25 字）、「行数上限」（默认 3 行）、是否检测缺失 `{FN}/{LN}` 及 GBK 缺字。
- 若批量机翻出现单行过长或行数超限告警，点击 **`更多 ▾ → 一键排版`** 即可自动按字符上限重新折行（保留末尾 `\n` 且不会拆散 `{FN}/{LN}`）。

---

### 第四步：署名、打包补丁与启动试玩

1. **自定义汉化署名与窗口标题**：点击进度条右侧 **`署名：汉化版 ✎`**，输入你的 ID 或汉化组名（可选自定义游戏中文窗口标题），保存后会立刻同步更新 `Start_chs.exe`。
2. **打包并部署补丁**：点击蓝色按钮 **`打包补丁`**（`Build Patch`），程序会自动做 GBK 安全编码清洗、生成 `message.chs`、部署进游戏目录，并在工程文件夹内导出一份可直接分享给他人的 `.zip` 补丁包。
3. **开始游戏**：点击顶部 **`启动中文版`**（`Launch Game`），或在游戏根目录直接双击 **`Start_chs.exe`** 即可运行！
4. **随时还原日文原版**：如需卸载汉化，点击 **`更多 ▾ → 恢复游戏为日文原版`**，程序会按 SHA-256 清单完整还原原版文件（你的 `*_汉化工程` 译文文件会被保留，不会丢失）。

---

### 注意事项与常见问题 | FAQ

- **切勿对 `Start_chs.exe` 使用转区工具**：在简体中文 Windows 下请直接双击运行 `Start_chs.exe`；若使用 Locale Emulator 等转区工具启动，会导致中文文本乱码。
- **游戏存档中的主角名乱码**：若之前先用日文原版运行过并保存了系统存档，新版封包与工作台会自动将 `Save/env.ini` 缓存的旧主角姓名迁移为 GBK 编码，无需手动删档。
- **端口与多开**：图形工作台默认监听本地 `127.0.0.1:18765`，MCP 与外部客户端通过同一端口实时联动；所有状态与窗口缓存均保存在对应的 `*_汉化工程` 内部（无工程时保存在系统 `LocalAppData/KaguyaKit`），不会污染程序同级目录。

---

## 连接任意主流 AI Agent（MCP 配置参考）

标准配置格式如下（推荐直接在软件内点 **`连接 AI (MCP)`** 一键复制当前本机路径）：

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
