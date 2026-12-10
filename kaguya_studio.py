#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KaguyaKit Studio — 一体化本地表格工作台后端（纯 Python 标准库）
特性：
  - 内置轻量 HTTP API (127.0.0.1:18765)，同时服务极简桌面窗口与外部 MCP Agent 实时联动；
  - 选目录自动初始化/载入，内存缓存全部 TSV 条目，毫秒级检索、筛选与防丢失原子保存；
  - 集成离线中日机翻后台任务（支持暂停/续翻/进度推送/自动转义符保护）；
  - 自动以无地址栏独立桌面应用窗口启动（Edge / Chrome --app 模式，找不到则回退默认浏览器）。
"""

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

SCRIPT_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", SCRIPT_DIR))
if str(BUNDLE_DIR) not in sys.path:
    sys.path.insert(0, str(BUNDLE_DIR))
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import kaguya_kit as kk
import local_llm_translator as llt

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
APP_VERSION = "1.02"
UI_HTML_PATH = BUNDLE_DIR / "studio_ui.html"
ICON_PATH = BUNDLE_DIR / "app_icon.ico"


def sanitize_gbk(s: str) -> str:
    out = []
    for ch in s:
        try:
            ch.encode("gbk")
            out.append(ch)
        except UnicodeEncodeError:
            rep = kk.GBK_FALLBACK_MAP.get(ch)
            if rep is not None:
                out.append(rep)
            elif ch == "｢":
                out.append("「")
            elif ch == "｣":
                out.append("」")
            elif ch == "･":
                out.append("·")
            else:
                out.append("")
    return "".join(out)


def _row_warnings(
    row: dict,
    default_fn: str,
    default_ln: str,
    lang: str = "zh",
    rules: dict | None = None,
) -> list[str]:
    cn = row.get("cn", "")
    if not cn:
        return []
    r = kk.normalize_warn_rules(rules)
    is_en = (lang == "en")
    warns = []
    jp = row.get("jp", "")
    if r["check_missing_fn"] and "{FN}" in jp and "{FN}" not in cn:
        warns.append("Missing {FN}" if is_en else "缺少 {FN}")
    if r["check_missing_ln"] and "{LN}" in jp and "{LN}" not in cn:
        warns.append("Missing {LN}" if is_en else "缺少 {LN}")

    txt = kk.unescape_tsv(cn).replace("{FN}", default_fn).replace("{LN}", default_ln)
    trimmed = txt[:-1] if txt.endswith("\n") else txt
    lines = trimmed.split("\n")
    max_lines = r["max_lines"]
    max_chars = r["max_chars_per_line"]

    if r["check_max_lines"] and len(lines) > max_lines:
        warns.append(
            f"Too many lines ({len(lines)}, max {max_lines})"
            if is_en
            else f"行数超限({len(lines)}行，上限{max_lines}行)"
        )
    if r["check_max_chars"]:
        for seg in lines:
            if len(seg) > max_chars:
                warns.append(
                    f"Long line ({len(seg)} chars, max {max_chars})"
                    if is_en
                    else f"单行超长({len(seg)}字，上限{max_chars}字)"
                )
                break
    if r["check_total_overflow"]:
        _, can_fit, total_len, cap = kk.reflow_tsv_text(cn, default_fn, default_ln, max_chars, max_lines)
        if not can_fit:
            warns.append(
                f"Please increase max chars/line ({total_len}>{cap})"
                if is_en
                else f"请修改单行字符上限(共{total_len}字>{cap}字)"
            )
    if r["check_non_gbk"]:
        bad = []
        for ch in txt:
            try:
                ch.encode("gbk")
            except UnicodeEncodeError:
                if ch not in kk.GBK_FALLBACK_MAP and ch not in bad:
                    bad.append(ch)
        if bad:
            warns.append(f"Non-GBK:{''.join(bad[:4])}" if is_en else f"GBK缺字:{''.join(bad[:4])}")
    return warns


class StudioState:
    def __init__(self, port: int = DEFAULT_PORT):
        self.port = port
        self.lock = threading.RLock()
        self.rev = 1
        self.workdir: Path | None = None
        self.cfg: dict = {}
        self.rows: list[dict] = []
        self.id_to_idx: dict[str, int] = {}
        self.dirty = False

        # 最近一次操作日志与界面偏好（语言/主题）
        self.last_log = ""
        self.prefs = kk.load_prefs()

        # 窗口生命周期追踪（关闭窗口后自动退出后台进程，刷新页面 F5 不会误关）
        self.started_at = time.time()
        self.last_ui_ping = 0.0
        self.closing_at: float | None = None
        self.in_native_dialog = False
        self.server_ref = None
        self.win_proc = None
        self.local_llm = llt.LocalTranslationController(self, SCRIPT_DIR)

        # 启动时尝试自动加载最近工程
        last = kk.get_last_workdir()
        if last and (last / "project_config.json").exists():
            try:
                self.load_workdir(last)
            except Exception:
                pass

    def touch_ui(self):
        self.last_ui_ping = time.time()
        self.closing_at = None

    def mark_closing(self):
        self.closing_at = time.time()

    def request_shutdown(self):
        try:
            self.local_llm.stop_engine()
        except Exception:
            pass
        srv = self.server_ref
        if srv is not None:
            def _do():
                try:
                    srv.shutdown()
                except Exception:
                    pass
                os._exit(0)
            threading.Timer(0.15, _do).start()

    def _bump(self):
        self.rev += 1

    def list_targets(self) -> list[dict]:
        is_en = self.prefs.get("lang") == "en"
        items = []
        seen = set()
        for proj in kk.discover_projects():
            seen.add(proj.resolve())
            items.append({"kind": "project", "name": proj.name, "path": str(proj)})
        for game in kk.discover_games():
            if game.resolve() not in seen:
                has_proj = any(
                    (game.parent / f"{game.name}{sfx}" / "project_config.json").exists()
                    for sfx in ("_汉化工程", "_L10n_Project")
                )
                suffix = (" (Ready)" if has_proj else " (New)") if is_en else (" (已有工程)" if has_proj else " (未初始化)")
                items.append({
                    "kind": "game",
                    "name": game.name + suffix,
                    "path": str(game),
                })
        return items

    def _recompute_all_warnings_unlocked(self):
        if not self.workdir or not self.cfg:
            return
        cur_lang = self.prefs.get("lang", "zh")
        rules = self.prefs.get("warn_rules")
        fn = self.cfg.get("params", {}).get("default_first_name", "")
        ln = self.cfg.get("params", {}).get("default_last_name", "")
        for r in self.rows:
            r["warns"] = _row_warnings(r, fn, ln, lang=cur_lang, rules=rules)

    def set_prefs(self, lang: str | None = None, theme: str | None = None, warn_rules: dict | None = None) -> dict:
        with self.lock:
            self.prefs = kk.save_prefs(lang=lang, theme=theme, warn_rules=warn_rules)
            self._recompute_all_warnings_unlocked()
            self._bump()
            return self.prefs

    def auto_reflow_warned(self) -> dict:
        """一键排版：仅处理当前有告警的译文，按单行字符上限依次排列；若总容量装不下则不修改并提示修改单行字符上限。"""
        with self.lock:
            is_en = self.prefs.get("lang") == "en"
            if not self.workdir or not self.cfg:
                raise RuntimeError("Please open a project first." if is_en else "请先载入一个汉化工程。")
            rules = kk.normalize_warn_rules(self.prefs.get("warn_rules"))
            max_chars = rules["max_chars_per_line"]
            max_lines = rules["max_lines"]
            cur_lang = self.prefs.get("lang", "zh")
            fn = self.cfg.get("params", {}).get("default_first_name", "")
            ln = self.cfg.get("params", {}).get("default_last_name", "")

            warned_total = 0
            reflowed = 0
            overflow_skipped = 0
            other_warn_skipped = 0
            overflow_ids: list[str] = []

            for r in self.rows:
                if not r["cn"] or not r["warns"]:
                    continue
                warned_total += 1
                txt = kk.unescape_tsv(r["cn"]).replace("{FN}", fn).replace("{LN}", ln)
                trimmed = txt[:-1] if txt.endswith("\n") else txt
                cur_lines = trimmed.split("\n")
                needs_layout = (len(cur_lines) > max_lines) or any(len(seg) > max_chars for seg in cur_lines)
                if not needs_layout:
                    other_warn_skipped += 1
                    continue

                new_cn, can_fit, _, _ = kk.reflow_tsv_text(r["cn"], fn, ln, max_chars, max_lines)
                if not can_fit:
                    overflow_skipped += 1
                    if len(overflow_ids) < 20:
                        overflow_ids.append(r["id"])
                    continue

                if new_cn != r["cn"]:
                    r["cn"] = new_cn
                    r["warns"] = _row_warnings(r, fn, ln, lang=cur_lang, rules=rules)
                    reflowed += 1

            if reflowed > 0:
                self.save_tsv_unlocked()
                self._bump()

            return {
                "ok": True,
                "warned_total": warned_total,
                "reflowed": reflowed,
                "overflow_skipped": overflow_skipped,
                "other_warn_skipped": other_warn_skipped,
                "overflow_ids": overflow_ids,
                "max_chars": max_chars,
                "max_lines": max_lines,
                "rev": self.rev,
            }

    def load_workdir(self, workdir: Path):
        with self.lock:
            wd = workdir.resolve()
            cfg_path = wd / "project_config.json"
            if not cfg_path.exists():
                raise FileNotFoundError(f"未找到工程配置文件: {cfg_path}")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            tsv_path = wd / cfg["tsv_file"]
            _, raw_rows = kk.read_tsv(tsv_path)
            fn = cfg.get("params", {}).get("default_first_name", "")
            ln = cfg.get("params", {}).get("default_last_name", "")

            rows = []
            id_map = {}
            for idx, r in enumerate(raw_rows):
                tid = r["id"]
                kind = "NAME" if tid.startswith("NAME_") else ("SEL" if tid.startswith("SEL_") else "MSG")
                item = {
                    "idx": idx,
                    "line": r["line"],
                    "id": tid,
                    "kind": kind,
                    "jp": r["jp"],
                    "cn": r["cn"],
                }
                item["warns"] = _row_warnings(item, fn, ln, lang=self.prefs.get("lang", "zh"), rules=self.prefs.get("warn_rules"))
                rows.append(item)
                id_map[tid] = idx

            self.workdir = wd
            self.cfg = cfg
            self.rows = rows
            self.id_to_idx = id_map
            self.dirty = False
            kk.save_state(wd, cfg.get("author"))
            self._bump()

    def open_or_init(self, target_path: str, author: str = "") -> dict:
        lang = self.prefs.get("lang", "zh")
        is_en = (lang == "en")
        p = Path(target_path.strip().strip('"')).resolve()
        if not p.exists():
            raise FileNotFoundError(f"Folder not found: {p}" if is_en else f"目录不存在: {p}")

        default_auth = "Translated" if is_en else "汉化版"
        saved_auth = kk.load_state().get("last_author")
        if is_en and saved_auth == "汉化版":
            saved_auth = None
        use_author = (author or "").strip() or saved_auth or default_auth

        # 1. 已经是工程目录 -> 直接加载
        if (p / "project_config.json").exists():
            self.load_workdir(p)
            return {"action": "loaded", "workdir": str(p), "log": f"Loaded project: {p.name}" if is_en else f"已载入工程：{p.name}"}

        # 2. 游戏目录已有对应工程 -> 直接加载
        game_dir = kk.find_game_root(p)
        pref_suffixes = ("_L10n_Project", "_汉化工程") if is_en else ("_汉化工程", "_L10n_Project")
        for sfx in pref_suffixes:
            cand_wd = game_dir.parent / f"{game_dir.name}{sfx}"
            if (cand_wd / "project_config.json").exists():
                self.load_workdir(cand_wd)
                return {"action": "loaded", "workdir": str(cand_wd), "log": f"Loaded existing project: {cand_wd.name}" if is_en else f"检测到已有工程，已直接载入：{cand_wd.name}"}

        # 3. 新游戏 -> 自动初始化并加载（遵循当前中/英文模式生成全套对应语言文件）
        buf = io.StringIO()
        args = SimpleNamespace(
            game_dir=str(game_dir),
            workdir=None,
            name=None,
            author=use_author,
            title=None,
            lang=lang,
            force_tsv=False,
        )
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            wd = kk.cmd_init(args)
        self.load_workdir(wd)
        self.last_log = buf.getvalue()
        return {"action": "initialized", "workdir": str(wd), "log": self.last_log}

    def update_branding(self, author: str, custom_title: str = "") -> dict:
        """修改汉化署名与窗口标题：自动记忆默认署名，若已载入工程则立刻重建 Start_chs.exe。"""
        with self.lock:
            is_en = self.prefs.get("lang") == "en"
            author = (author or "").strip() or ("Translated" if is_en else "汉化版")
            custom_title = (custom_title or "").strip()
            kk.save_state(self.workdir, author)

            if not self.workdir or not self.cfg:
                self._bump()
                return {
                    "ok": True,
                    "author": author,
                    "cn_window_title": custom_title,
                    "rebuilt_exe": False,
                    "msg": f"Saved default ID \"{author}\"." if is_en else f"已保存默认署名「{author}」，初始化新游戏时将自动应用。",
                }

            safe_name = self.cfg.get("safe_name", self.workdir.name)
            new_title = custom_title or f"{safe_name} {author}"
            self.cfg["author"] = author
            self.cfg["cn_window_title"] = new_title
            (self.workdir / "project_config.json").write_text(
                json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf-8"
            )

            rebuilt = False
            orig_exe = kk.get_backup_dir(self.workdir, self.cfg) / "Start.exe"
            chs_exe = self.workdir / "Start_chs.exe"
            if orig_exe.exists():
                params_cfg = self.cfg.get("params", {})
                jp_title = params_cfg.get("title", "")
                kk.patch_start_exe_dynamic(
                    orig_exe,
                    chs_exe,
                    jp_title,
                    new_title,
                    default_first_name=params_cfg.get("default_first_name", ""),
                    default_last_name=params_cfg.get("default_last_name", ""),
                )
                rebuilt = True
                game_dir = kk.resolve_game_dir(self.workdir, self.cfg)
                if game_dir.exists() and (game_dir / "Start_chs.exe").exists():
                    import shutil
                    shutil.copy2(chs_exe, game_dir / "Start_chs.exe")
                    kk.fix_env_ini_default_name(
                        game_dir,
                        params_cfg.get("default_first_name", ""),
                        params_cfg.get("default_last_name", ""),
                    )

            self._bump()
            msg = (
                f"Updated window title to \"{new_title}\"" + (" and rebuilt Start_chs.exe!" if rebuilt else ".")
                if is_en
                else f"已更新窗口标题为「{new_title}」" + ("，并同步重建 Start_chs.exe！" if rebuilt else "。")
            )
            return {
                "ok": True,
                "author": author,
                "cn_window_title": new_title,
                "rebuilt_exe": rebuilt,
                "msg": msg,
            }

    def save_tsv_unlocked(self):
        if not self.workdir or not self.cfg:
            return
        tsv_path = self.workdir / self.cfg["tsv_file"]
        tmp = tsv_path.with_suffix(".tsv.tmp")
        header = "ID\tOriginal_JP\tTranslation\n" if self.cfg.get("lang") == "en" else "编号\t日文原文\t中文译文\n"
        with open(tmp, "w", encoding="utf-8-sig", newline="\n") as f:
            f.write(header)
            for r in self.rows:
                cn = r["cn"]
                f.write(f"{r['id']}\t{r['jp']}\t【{cn}】\n")
        tmp.replace(tsv_path)
        self.dirty = False

    def update_entries(self, updates: list[dict], sanitize: bool = False) -> dict:
        """批量更新译文（支持 GUI 手动编辑、离线机翻、MCP AI 写入），自动保护格式并原子落盘。"""
        with self.lock:
            if not self.workdir:
                raise RuntimeError("当前尚未载入任何汉化工程。")
            fn = self.cfg.get("params", {}).get("default_first_name", "")
            ln = self.cfg.get("params", {}).get("default_last_name", "")
            changed = 0
            not_found = []
            warnings_out = []

            for u in updates:
                tid = str(u.get("id", "")).strip()
                if tid not in self.id_to_idx:
                    not_found.append(tid)
                    continue
                idx = self.id_to_idx[tid]
                row = self.rows[idx]
                cn = str(u.get("cn", ""))
                # 兼容调用方带入外层【】的情况
                s = cn.strip()
                if s.startswith("【") and s.endswith("】") and len(s) >= 2:
                    cn = s[1:-1]
                # 防止真实换行/制表符破坏 TSV 列结构
                cn = cn.replace("\r\n", "\\n").replace("\r", "").replace("\n", "\\n").replace("\t", " ")
                if sanitize:
                    cn = sanitize_gbk(cn)
                # 自动补齐原文末尾的 \n（仅针对非空正文译文）
                if cn and row["kind"] == "MSG" and row["jp"].endswith("\\n") and not cn.endswith("\\n"):
                    cn += "\\n"

                if row["cn"] != cn:
                    row["cn"] = cn
                    row["warns"] = _row_warnings(row, fn, ln, lang=self.prefs.get("lang", "zh"), rules=self.prefs.get("warn_rules"))
                    changed += 1
                if row["warns"]:
                    warnings_out.append({"id": tid, "warns": row["warns"]})

            if changed > 0:
                self.save_tsv_unlocked()
                self._bump()
            return {"updated": changed, "not_found": not_found, "warnings": warnings_out[:20], "rev": self.rev}

    def get_summary(self) -> dict:
        with self.lock:
            total = len(self.rows)
            filled = sum(1 for r in self.rows if r["cn"])
            warn_cnt = sum(1 for r in self.rows if r["warns"])
            game_dir = kk.resolve_game_dir(self.workdir, self.cfg) if self.workdir else None
            has_chs_exe = bool(game_dir and (game_dir / "Start_chs.exe").exists())
            return {
                "rev": self.rev,
                "loaded": bool(self.workdir),
                "workdir": str(self.workdir) if self.workdir else "",
                "game_dir": str(game_dir) if game_dir else "",
                "safe_name": self.cfg.get("safe_name", ""),
                "author": self.cfg.get("author", kk.load_state().get("last_author", "Translated" if self.prefs.get("lang") == "en" else "汉化版")),
                "cn_window_title": self.cfg.get("cn_window_title", ""),
                "lang": self.prefs.get("lang", "zh"),
                "theme": self.prefs.get("theme", "light"),
                "warn_rules": kk.normalize_warn_rules(self.prefs.get("warn_rules")),
                "params": self.cfg.get("params", {}),
                "tsv_path": str(self.workdir / self.cfg["tsv_file"]) if self.workdir else "",
                "total": total,
                "filled": filled,
                "empty": total - filled,
                "warn_count": warn_cnt,
                "has_chs_exe": has_chs_exe,
                "version": APP_VERSION,
                "is_frozen": bool(getattr(sys, "frozen", False)),
                "exe_path": str(Path(sys.executable).resolve()),
                "port": self.port,
                "mcp_script": str(SCRIPT_DIR / "kaguya_mcp.py"),
            }

    def query_rows(self, q: str = "", flt: str = "all", page: int = 1, page_size: int = 100) -> dict:
        with self.lock:
            q_low = q.strip().lower()
            matched = []
            for r in self.rows:
                if flt == "untranslated" and r["cn"]:
                    continue
                elif flt == "translated" and not r["cn"]:
                    continue
                elif flt == "warn" and not r["warns"]:
                    continue
                elif flt in ("NAME", "SEL", "MSG") and r["kind"] != flt:
                    continue
                if q_low:
                    if (
                        q_low not in r["id"].lower()
                        and q_low not in r["jp"].lower()
                        and q_low not in r["cn"].lower()
                    ):
                        continue
                matched.append(r)

            total_m = len(matched)
            page_size = max(10, min(500, int(page_size)))
            total_pages = max(1, (total_m + page_size - 1) // page_size)
            page = max(1, min(total_pages, int(page)))
            st = (page - 1) * page_size
            ed = st + page_size
            return {
                "rev": self.rev,
                "total_matched": total_m,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "rows": matched[st:ed],
            }

    def get_untranslated_batch(self, offset: int = 0, limit: int = 40, context_lines: int = 3) -> dict:
        """供 MCP AI 分批拉取未翻译对白，顺带前文若干句上下文提升翻译连贯度。"""
        with self.lock:
            if not self.workdir:
                raise RuntimeError("当前尚未载入汉化工程。")
            untrans_indices = [i for i, r in enumerate(self.rows) if not r["cn"]]
            total_rem = len(untrans_indices)
            limit = max(1, min(100, int(limit)))
            offset = max(0, int(offset))
            slice_idx = untrans_indices[offset : offset + limit]

            context = []
            if slice_idx and context_lines > 0:
                first_i = slice_idx[0]
                for ci in range(max(0, first_i - context_lines), first_i):
                    cr = self.rows[ci]
                    context.append({"id": cr["id"], "jp": cr["jp"], "cn": cr["cn"]})

            items = [
                {"id": self.rows[i]["id"], "kind": self.rows[i]["kind"], "jp": self.rows[i]["jp"]}
                for i in slice_idx
            ]
            return {
                "remaining_total": total_rem,
                "offset": offset,
                "returned": len(items),
                "context_before": context,
                "items": items,
            }

    def run_kit_action(self, action: str, payload: dict | None = None) -> dict:
        payload = payload or {}
        lang = self.prefs.get("lang", "zh")
        if not self.workdir:
            raise RuntimeError("Please load a project first." if lang == "en" else "请先载入一个汉化工程。")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            if action == "import":
                args = SimpleNamespace(workdir=str(self.workdir), no_deploy=bool(payload.get("no_deploy", False)), lang=lang)
                kk.cmd_import(args)
            elif action == "check":
                args = SimpleNamespace(workdir=str(self.workdir), limit=20)
                kk.cmd_check(args)
            elif action == "restore":
                args = SimpleNamespace(workdir=str(self.workdir), lang=lang)
                kk.cmd_restore(args)
            elif action == "split":
                lines = int(payload.get("lines", 1500))
                args = SimpleNamespace(workdir=str(self.workdir), lines=lines, force=False)
                kk.cmd_split(args)
            elif action == "merge":
                args = SimpleNamespace(workdir=str(self.workdir), overwrite_empty=False)
                kk.cmd_merge(args)
                self.load_workdir(self.workdir)
            else:
                raise ValueError(f"Unsupported action: {action}")
        self.last_log = buf.getvalue()
        self._bump()
        return {"ok": True, "log": self.last_log}


def pick_folder_native(initial_dir: str, lang: str = "zh") -> str:
    """唤起原生 Windows 文件夹选择对话框，免手输路径。"""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    title = "Select Atelier Kaguya Game or Project Folder" if lang == "en" else "选择竹子社游戏文件夹或汉化工程文件夹"
    chosen = filedialog.askdirectory(title=title, initialdir=initial_dir)
    root.destroy()
    return chosen or ""


def pick_gguf_native(initial_dir: str, lang: str = "zh") -> str:
    """唤起原生 Windows 文件选择对话框，用于导入本地 .gguf 模型。"""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    title = "Select Local .gguf Model File" if lang == "en" else "选择本地 .gguf 模型文件"
    ftypes = [("GGUF Model (*.gguf)", "*.gguf"), ("All Files (*.*)", "*.*")]
    chosen = filedialog.askopenfilename(title=title, initialdir=initial_dir, filetypes=ftypes)
    root.destroy()
    return chosen or ""


def open_folder_foreground(target: Path):
    """打开资源管理器并强制置顶弹出到前台（解决只在任务栏闪烁不弹出的问题）。"""
    t = target.resolve()
    if sys.platform != "win32":
        os.startfile(str(t))
        return
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _list_explorer_hwnds():
        out = {}
        cls_buf = ctypes.create_unicode_buffer(128)
        ttl_buf = ctypes.create_unicode_buffer(256)
        def _cb(hwnd, _lp):
            if user32.IsWindowVisible(hwnd):
                user32.GetClassNameW(hwnd, cls_buf, 128)
                if cls_buf.value == "CabinetWClass":
                    user32.GetWindowTextW(hwnd, ttl_buf, 256)
                    out[hwnd] = ttl_buf.value
            return True
        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return out

    def _bring_front(hwnd):
        SW_RESTORE = 9
        HWND_TOPMOST = -1
        HWND_NOTOPMOST = -2
        SWP_FLAGS = 0x0001 | 0x0002 | 0x0040
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_FLAGS)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_FLAGS)
        user32.keybd_event(0x12, 0, 0x0002, 0)
        user32.SetForegroundWindow(hwnd)
        user32.BringWindowToTop(hwnd)

    before = _list_explorer_hwnds()
    t_name = t.name.lower()
    for hwnd, title in before.items():
        tl = title.lower()
        if tl == t_name or tl.startswith(t_name + " ") or tl.endswith("\\" + t_name):
            _bring_front(hwnd)
            return

    user32.AllowSetForegroundWindow(0xFFFFFFFF)
    subprocess.Popen(["explorer.exe", str(t)])

    def _poll_and_raise():
        for _ in range(25):
            time.sleep(0.08)
            cur = _list_explorer_hwnds()
            new_hwnds = [h for h in cur if h not in before]
            target_h = new_hwnds[0] if new_hwnds else None
            if not target_h:
                for h, ttl in cur.items():
                    if t_name in ttl.lower():
                        target_h = h
                        break
            if target_h:
                _bring_front(target_h)
                return

    threading.Thread(target=_poll_and_raise, daemon=True).start()


def make_handler(state: StudioState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, obj: dict, code: int = 200):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict:
            clen = int(self.headers.get("Content-Length", "0") or 0)
            if clen <= 0:
                return {}
            return json.loads(self.rfile.read(clen).decode("utf-8"))

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path in ("/", "/index.html"):
                    state.touch_ui()
                    html = UI_HTML_PATH.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                    return

                if path == "/favicon.ico" and ICON_PATH.exists():
                    ico = ICON_PATH.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/x-icon")
                    self.send_header("Content-Length", str(len(ico)))
                    self.end_headers()
                    self.wfile.write(ico)
                    return

                if path == "/api/status":
                    if qs.get("ui", [""])[0] == "1":
                        state.touch_ui()
                    self._send_json(state.get_summary())
                    return

                if path == "/api/targets":
                    self._send_json({"targets": state.list_targets()})
                    return

                if path == "/api/rows":
                    q = qs.get("q", [""])[0]
                    flt = qs.get("filter", ["all"])[0]
                    page = int(qs.get("page", ["1"])[0])
                    page_size = int(qs.get("page_size", ["100"])[0])
                    self._send_json(state.query_rows(q=q, flt=flt, page=page, page_size=page_size))
                    return

                if path == "/api/untranslated":
                    offset = int(qs.get("offset", ["0"])[0])
                    limit = int(qs.get("limit", ["40"])[0])
                    ctx = int(qs.get("context", ["3"])[0])
                    self._send_json(state.get_untranslated_batch(offset=offset, limit=limit, context_lines=ctx))
                    return

                if path == "/api/llm/status":
                    self._send_json(state.local_llm.get_status())
                    return

                self._send_json({"error": "Not Found"}, 404)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()
                if path == "/api/window_closing":
                    state.mark_closing()
                    self._send_json({"ok": True})
                    return

                if path == "/api/shutdown":
                    self._send_json({"ok": True})
                    state.request_shutdown()
                    return

                if path == "/api/prefs":
                    prefs = state.set_prefs(
                        lang=body.get("lang"),
                        theme=body.get("theme"),
                        warn_rules=body.get("warn_rules"),
                    )
                    self._send_json({"ok": True, "prefs": prefs, "status": state.get_summary()})
                    return

                if path == "/api/warn_rules":
                    prefs = state.set_prefs(warn_rules=body.get("warn_rules", body))
                    self._send_json({"ok": True, "warn_rules": prefs["warn_rules"], "status": state.get_summary()})
                    return

                if path == "/api/reflow":
                    res = state.auto_reflow_warned()
                    self._send_json({**res, "status": state.get_summary()})
                    return

                if path == "/api/browse":
                    state.in_native_dialog = True
                    try:
                        chosen = pick_folder_native(str(kk.KIT_DIR.parent), lang=state.prefs.get("lang", "zh"))
                    finally:
                        state.in_native_dialog = False
                        state.touch_ui()
                    self._send_json({"path": chosen})
                    return

                if path == "/api/open":
                    res = state.open_or_init(body.get("path", ""), body.get("author", ""))
                    self._send_json({"ok": True, **res, "status": state.get_summary()})
                    return

                if path == "/api/branding":
                    res = state.update_branding(body.get("author", ""), body.get("title", ""))
                    self._send_json({**res, "status": state.get_summary()})
                    return

                if path == "/api/update":
                    res = state.update_entries(body.get("items", []), sanitize=bool(body.get("sanitize", False)))
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/action":
                    act = body.get("action", "")
                    res = state.run_kit_action(act, body)
                    self._send_json(res)
                    return

                if path == "/api/launch":
                    with state.lock:
                        if not state.workdir:
                            raise RuntimeError("请先载入工程。")
                        game_dir = kk.resolve_game_dir(state.workdir, state.cfg)
                    exe = game_dir / "Start_chs.exe"
                    if not exe.exists():
                        raise FileNotFoundError("尚未生成 Start_chs.exe，请先点击「打包补丁」。")
                    subprocess.Popen([str(exe)], cwd=str(game_dir))
                    self._send_json({"ok": True, "exe": str(exe)})
                    return

                if path == "/api/open_folder":
                    with state.lock:
                        target = state.workdir or kk.KIT_DIR
                    open_folder_foreground(target)
                    self._send_json({"ok": True, "path": str(target)})
                    return

                if path == "/api/llm/start_engine":
                    info = state.local_llm.start_engine_only(
                        model_path=body.get("model_path", ""),
                        ctx_size=int(body.get("ctx_size", 2048) or 2048),
                    )
                    self._send_json({"ok": True, "engine": info})
                    return

                if path == "/api/llm/stop_engine":
                    st = state.local_llm.stop_engine()
                    self._send_json({"ok": True, **st})
                    return

                if path == "/api/llm/start":
                    st = state.local_llm.start_translation(body)
                    self._send_json({"ok": True, **st})
                    return

                if path == "/api/llm/stop":
                    st = state.local_llm.stop_translation()
                    self._send_json({"ok": True, **st})
                    return

                if path == "/api/llm/deploy":
                    lang = state.prefs.get("lang", "zh")
                    st = state.local_llm.deployer.start_deploy(
                        mirror_prefix=body.get("mirror_prefix", ""),
                        lang=lang,
                        force_model=bool(body.get("force_model", False)),
                    )
                    self._send_json({"ok": True, "deploy": st})
                    return

                if path == "/api/llm/deploy_cancel":
                    st = state.local_llm.deployer.cancel()
                    self._send_json({"ok": True, "deploy": st})
                    return

                if path == "/api/llm/import_model":
                    lang = state.prefs.get("lang", "zh")
                    src_path = (body.get("path") or "").strip()
                    if not src_path:
                        state.in_native_dialog = True
                        try:
                            src_path = pick_gguf_native(str(SCRIPT_DIR), lang=lang)
                        finally:
                            state.in_native_dialog = False
                            state.touch_ui()
                    if not src_path:
                        self._send_json({"ok": True, "cancelled": True, "deploy": state.local_llm.deployer.get_status()})
                        return
                    st = state.local_llm.deployer.import_local_model(src_path, lang=lang)
                    self._send_json({"ok": True, "deploy": st})
                    return

                self._send_json({"error": "Not Found"}, 404)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 400)

    return Handler


def is_port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) == 0


def _resolve_profile_dir(workdir: Path | None = None) -> Path:
    """将浏览器独立窗口缓存放到汉化工程内部（若尚无工程则放到系统 LocalAppData），绝不在最外层生成 .app_profile。"""
    wd = workdir or kk.get_last_workdir()
    if wd is not None and wd.exists():
        p = wd / ".app_profile"
    else:
        p = kk._app_data_dir() / "app_profile"
    p.mkdir(parents=True, exist_ok=True)
    return p


def open_desktop_window(url: str, workdir: Path | None = None):
    """优先使用 Edge/Chrome 无地址栏 --app 模式打开独立简洁窗口，找不到时回退默认浏览器。"""
    candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    profile_dir = _resolve_profile_dir(workdir)
    for exe in candidates:
        if exe.exists():
            try:
                return subprocess.Popen([
                    str(exe),
                    f"--app={url}",
                    "--window-size=1220,780",
                    f"--user-data-dir={profile_dir}",
                ])
            except Exception:
                pass
    webbrowser.open(url)
    return None


def _start_lifecycle_watchdog(state: StudioState, server: ThreadingHTTPServer):
    """监听窗口关闭信号与子进程退出：关闭窗口后 2.5 秒内自动优雅退出，不影响最小化与 F5 刷新。"""
    def _watch():
        while True:
            time.sleep(0.5)
            if state.in_native_dialog:
                continue
            now = time.time()
            # 1. 页面触发了 pagehide/beforeunload（点 × 关窗）且 2.5 秒内没有重新连上（排除 F5 刷新）
            if state.closing_at is not None and (now - state.closing_at) >= 2.5:
                state.request_shutdown()
                return
            # 2. 独立 --app 窗口进程已结束，且最近 5 秒无页面心跳
            if state.win_proc is not None and state.win_proc.poll() is not None:
                if state.last_ui_ping > 0 and (now - state.last_ui_ping) >= 5.0:
                    state.request_shutdown()
                    return
                if state.last_ui_ping == 0 and (now - state.started_at) >= 20.0:
                    state.request_shutdown()
                    return

    threading.Thread(target=_watch, daemon=True).start()


def main():
    # 内置 --mcp 与 --cli 入口，打包成独立 KaguyaKit.exe 后无需安装 Python 也能运行 MCP 与命令行
    if "--mcp" in sys.argv:
        import kaguya_mcp
        kaguya_mcp.main()
        return
    if "--cli" in sys.argv:
        sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if a != "--cli"]
        kk.main()
        return

    port = int(os.environ.get("KAGUYA_STUDIO_PORT", DEFAULT_PORT))
    url = f"http://{DEFAULT_HOST}:{port}"
    no_window = "--no-window" in sys.argv

    # 若已有实例运行，直接拉起窗口不重复开服务
    if is_port_open(DEFAULT_HOST, port):
        if not no_window:
            open_desktop_window(url)
        return

    state = StudioState(port=port)
    # 支持命令行传入目录直接加载
    for arg in sys.argv[1:]:
        if not arg.startswith("--") and Path(arg).exists():
            try:
                state.open_or_init(arg)
            except Exception:
                pass
            break

    server = ThreadingHTTPServer((DEFAULT_HOST, port), make_handler(state))
    server.daemon_threads = True
    state.server_ref = server
    print(f"KaguyaKit Studio 已启动：{url}", flush=True)
    if not no_window:
        def _launch_ui():
            state.win_proc = open_desktop_window(url, state.workdir)
        threading.Timer(0.35, _launch_ui).start()
        _start_lifecycle_watchdog(state, server)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
