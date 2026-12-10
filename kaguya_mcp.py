#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KaguyaKit 通用 MCP Server（纯 Python 标准库 · 标准 JSON-RPC 2.0 over stdio）

适配所有主流支持 MCP 协议的 AI Agent：
  Antigravity / Claude Desktop / Cursor / Cherry Studio / Cline / Codex 等。

工作模式：
  - 实时联动模式（推荐）：若 KaguyaKit 图形工作台正在运行（默认 127.0.0.1:18765），
    本 MCP 直接与图形界面通信，AI 写回的每一批译文都会实时呈现在界面表格中！
  - 离线直连模式：即使图形界面未打开，也自动接管最近一次打开的汉化工程，直接安全读写 TSV。
"""

import io
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace

SCRIPT_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", SCRIPT_DIR))
for _p in (BUNDLE_DIR, SCRIPT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import kaguya_kit as kk

STUDIO_PORT = int(os.environ.get("KAGUYA_STUDIO_PORT", "18765"))
STUDIO_BASE = f"http://127.0.0.1:{STUDIO_PORT}"
SERVER_NAME = "kaguya-translator"
SERVER_VERSION = "1.02"

# 若 Studio 未运行时的本地回退内存态
_FALLBACK_STATE = None


def _http_call(method: str, path: str, body: dict | None = None, timeout: float = 15.0) -> dict | None:
    """尝试与正在运行的 KaguyaKit 图形工作台通信；未启动时返回 None。"""
    url = STUDIO_BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            err_obj = json.loads(raw)
            raise RuntimeError(err_obj.get("error", raw))
        except json.JSONDecodeError:
            raise RuntimeError(raw)
    except Exception:
        return None


def _get_fallback_state():
    global _FALLBACK_STATE
    if _FALLBACK_STATE is None:
        import kaguya_studio as ks
        _FALLBACK_STATE = ks.StudioState(port=STUDIO_PORT)
    return _FALLBACK_STATE


def _rules_text(params: dict) -> str:
    fn = params.get("default_first_name") or "（无）"
    ln = params.get("default_last_name") or "（无）"
    rules = kk.load_prefs().get("warn_rules", kk.DEFAULT_WARN_RULES)
    mc = rules.get("max_chars_per_line", 25)
    ml = rules.get("max_lines", 3)
    return (
        f"翻译规范：\n"
        f"1. 将日文译为自然流畅的简体中文，不要漏译、不要夹带日文解释。\n"
        f"2. 必须严格保留原文中的换行转义符 \\n（特别注意原文末尾有 \\n 时译文末尾也要保留）。\n"
        f"3. 占位符 {{FN}} 代表主角名字（默认：{fn}），{{LN}} 代表主角姓氏（默认：{ln}），必须原样保留不可删改。\n"
        f"4. 每条对白总行数不超过 {ml} 行、单行不超过 {mc} 个字符（超出将触发告警）；请使用常见 GBK 简体中文标点。\n"
        f"5. 提交时只需传纯中文内容（系统会自动包裹【】并做 GBK 安全清洗）。"
    )


# ==============================================================================
# MCP 工具定义
# ==============================================================================

TOOLS = [
    {
        "name": "kaguya_project_info",
        "description": "获取当前竹子社汉化工程的基本信息、游戏标题、主角默认姓名、翻译进度、可用工程列表与翻译格式规范。开始翻译前请先调用此工具。",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "kaguya_open_project",
        "description": "打开或初始化一个竹子社游戏文件夹或汉化工程目录（如果图形界面开着，会同步切换图形界面显示的表格）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "游戏根目录或 *_汉化工程 目录的完整路径"},
                "author": {"type": "string", "description": "可选：汉化署名后缀，默认 汉化版"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "kaguya_get_untranslated",
        "description": "分批获取尚未翻译的对白条目，自动附带前文几句上下文以保证语气和人称连贯。建议每批 25~50 条。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "offset": {"type": "integer", "description": "跳过前多少条未翻译条目（默认 0）", "default": 0},
                "limit": {"type": "integer", "description": "本次拉取条数（1~100，推荐 40）", "default": 40},
                "context_lines": {"type": "integer", "description": "附带前文上下文行数（默认 3）", "default": 3},
            },
        },
    },
    {
        "name": "kaguya_search",
        "description": "按关键词、编号或类型检索当前工程的对白条目（例如检索角色名以统一译名，或筛选告警条目）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索关键词（匹配编号、日文原文或中文译文）", "default": ""},
                "filter": {
                    "type": "string",
                    "enum": ["all", "untranslated", "translated", "warn", "NAME", "SEL", "MSG"],
                    "description": "筛选条件，默认 all",
                    "default": "all",
                },
                "page": {"type": "integer", "default": 1},
                "page_size": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "name": "kaguya_submit_translations",
        "description": "批量写回翻译结果。系统会自动保护 TSV 格式、处理 GBK 兼容字符并实时同步刷新图形工作台表格。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": "译文数组，每项包含 id 和 cn",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "条目编号，如 MSG_00010 / NAME_00001 / SEL_00000"},
                            "cn": {"type": "string", "description": "简体中文译文（保留 \\n、{FN}、{LN}，无需手加【】）"},
                        },
                        "required": ["id", "cn"],
                    },
                }
            },
            "required": ["items"],
        },
    },
    {
        "name": "kaguya_check_quality",
        "description": "执行译文质量体检，返回翻译进度、漏占位符、行数超框(≥4行)、超长行、GBK 缺字等告警列表。",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "kaguya_export_patch",
        "description": "一键将当前 TSV 译文封包生成 message.chs、部署至游戏目录并输出可分享的 ZIP 汉化补丁。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "no_deploy": {"type": "boolean", "description": "若为 true 则只打包补丁，不复制到游戏目录", "default": False}
            },
        },
    },
]


def handle_tool_call(name: str, args: dict) -> dict:
    live = _http_call("GET", "/api/status") is not None

    if name == "kaguya_project_info":
        st = _http_call("GET", "/api/status") if live else _get_fallback_state().get_summary()
        targets = (_http_call("GET", "/api/targets") or {}).get("targets", []) if live else _get_fallback_state().list_targets()
        return {
            "gui_live_connected": live,
            "loaded": st["loaded"],
            "safe_name": st["safe_name"],
            "workdir": st["workdir"],
            "game_dir": st["game_dir"],
            "params": st["params"],
            "progress": {
                "filled": st["filled"],
                "total": st["total"],
                "remaining": st["empty"],
                "warnings": st["warn_count"],
                "percent": round(st["filled"] * 100.0 / max(1, st["total"]), 2),
            },
            "rules": _rules_text(st.get("params", {})),
            "available_targets": targets,
        }

    if name == "kaguya_open_project":
        path = args.get("path", "")
        author = args.get("author", "")
        if live:
            return _http_call("POST", "/api/open", {"path": path, "author": author}, timeout=60.0)
        return _get_fallback_state().open_or_init(path, author)

    if name == "kaguya_get_untranslated":
        offset = int(args.get("offset", 0) or 0)
        limit = int(args.get("limit", 40) or 40)
        ctx = int(args.get("context_lines", 3) or 3)
        if live:
            qs = urllib.parse.urlencode({"offset": offset, "limit": limit, "context": ctx})
            return _http_call("GET", f"/api/untranslated?{qs}")
        return _get_fallback_state().get_untranslated_batch(offset=offset, limit=limit, context_lines=ctx)

    if name == "kaguya_search":
        q = str(args.get("query", "") or "")
        flt = str(args.get("filter", "all") or "all")
        page = int(args.get("page", 1) or 1)
        page_size = int(args.get("page_size", 50) or 50)
        if live:
            qs = urllib.parse.urlencode({"q": q, "filter": flt, "page": page, "page_size": page_size})
            return _http_call("GET", f"/api/rows?{qs}")
        return _get_fallback_state().query_rows(q=q, flt=flt, page=page, page_size=page_size)

    if name == "kaguya_submit_translations":
        items = args.get("items") or []
        if not isinstance(items, list):
            raise ValueError("items 必须是对象数组")
        if live:
            res = _http_call("POST", "/api/update", {"items": items, "sanitize": True}, timeout=30.0)
            res["gui_live_synced"] = True
            return res
        res = _get_fallback_state().update_entries(items, sanitize=True)
        res["gui_live_synced"] = False
        return res

    if name == "kaguya_check_quality":
        if live:
            return _http_call("POST", "/api/action", {"action": "check"}, timeout=30.0)
        return _get_fallback_state().run_kit_action("check")

    if name == "kaguya_export_patch":
        no_deploy = bool(args.get("no_deploy", False))
        if live:
            return _http_call("POST", "/api/action", {"action": "import", "no_deploy": no_deploy}, timeout=60.0)
        return _get_fallback_state().run_kit_action("import", {"no_deploy": no_deploy})

    raise ValueError(f"未知工具: {name}")


# ==============================================================================
# 标准 MCP JSON-RPC 2.0 over stdio 循环（同时兼容换行分隔与 Content-Length 帧）
# ==============================================================================

def _write_msg(msg: dict, framed: bool = False):
    raw = json.dumps(msg, ensure_ascii=False)
    if framed:
        b = raw.encode("utf-8")
        sys.stdout.buffer.write(f"Content-Length: {len(b)}\r\n\r\n".encode("ascii") + b)
        sys.stdout.buffer.flush()
    else:
        sys.stdout.buffer.write((raw + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()


def _read_msg() -> tuple[dict | None, bool]:
    buf = sys.stdin.buffer
    while True:
        line = buf.readline()
        if not line:
            return None, False
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = buf.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = buf.read(length)
            return json.loads(body.decode("utf-8")), True
        return json.loads(stripped.decode("utf-8")), False


def main():
    while True:
        try:
            req, framed = _read_msg()
        except Exception:
            break
        if req is None:
            break

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        # Notification（无 id）无需返回响应
        if req_id is None:
            continue

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or "2024-11-05"
                result = {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                tname = params.get("name", "")
                targs = params.get("arguments") or {}
                out = handle_tool_call(tname, targs)
                result = {
                    "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}],
                    "isError": False,
                }
            else:
                _write_msg({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }, framed=framed)
                continue

            _write_msg({"jsonrpc": "2.0", "id": req_id, "result": result}, framed=framed)
        except Exception as e:
            if method == "tools/call":
                _write_msg({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"执行出错: {e}"}],
                        "isError": True,
                    },
                }, framed=framed)
            else:
                _write_msg({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(e)},
                }, framed=framed)


if __name__ == "__main__":
    main()
