#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KaguyaKit — Atelier Kaguya ([SCR-MESSAGE]ver4.0 / [SCR-PARAMS]v05.x / LINK6)
零 AI 依赖 · 全自动通用汉化脚手架工具（支持简洁图形工作台 / 拖放启动 / 通用 MCP）

用法：
  1. 初始化汉化工程（备份原版 + 复原脚本 + 导出 TSV + 生成免转区 Start_chs.exe + 翻译提示词）：
       python kaguya_kit.py init "游戏根目录路径" [--author 汉化版] [--title 自定义中文标题]
  2. 体检 TSV 译文质量（进度、格式、换行、占位符、GBK 缺字、超长行，支持点击行号跳转）：
       python kaguya_kit.py check [汉化工程目录路径]
  3. 切分 / 合并 TSV（方便多智能体或多人分片协作翻译）：
       python kaguya_kit.py split [汉化工程目录路径] [--lines 1500]
       python kaguya_kit.py merge [汉化工程目录路径]
  4. 一键导入 TSV 生成中文剧本 message.chs、部署进游戏并打包分享补丁：
       python kaguya_kit.py import [汉化工程目录路径] [--no-deploy]
  5. 一键将游戏目录复原为日文原版（SHA-256 校验）：
       python kaguya_kit.py restore [汉化工程目录路径]

注：除 init 外，其余命令若省略目录参数（或传入 @auto），会自动使用最近一次操作的工程或扫描同级目录。
纯 Python 标准库实现，零第三方依赖，可完全离线使用。
"""

import argparse
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import zipfile
from collections import Counter
from pathlib import Path

# ==============================================================================
# 1. 通用编码与字符兼容表
# ==============================================================================

GBK_FALLBACK_MAP = {
    "♪": "☆",
    "♫": "☆",
    "♥": "☆",
    "♡": "☆",
    "・": "·",
    "〜": "～",
    "―": "—",
    "‐": "-",
    "‑": "-",
    "‒": "-",
    "–": "—",
    "〝": "“",
    "〟": "”",
    "\u00a0": " ",
}

BACKUP_REL_FILES = [
    "Start.exe",
    "message.dat",
    "params.dat",
    "vrm.arc",
    "Lib/Graphics.dll",
]

KIT_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent


def _app_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or str(Path.home())
    return Path(base) / "KaguyaKit"


DEFAULT_WARN_RULES = {
    "check_max_chars": True,
    "max_chars_per_line": 25,
    "check_max_lines": True,
    "max_lines": 3,
    "check_missing_fn": True,
    "check_missing_ln": True,
    "check_non_gbk": True,
    "check_total_overflow": True,
}


def normalize_warn_rules(raw: dict | None = None) -> dict:
    out = dict(DEFAULT_WARN_RULES)
    if isinstance(raw, dict):
        for k in ("check_max_chars", "check_max_lines", "check_missing_fn", "check_missing_ln", "check_non_gbk", "check_total_overflow"):
            if k in raw:
                out[k] = bool(raw[k])
        try:
            mc = int(raw.get("max_chars_per_line", out["max_chars_per_line"]))
            out["max_chars_per_line"] = max(1, min(200, mc))
        except (TypeError, ValueError):
            pass
        try:
            ml = int(raw.get("max_lines", out["max_lines"]))
            out["max_lines"] = max(1, min(20, ml))
        except (TypeError, ValueError):
            pass
    return out


def _tokenize_with_placeholders(text: str, default_fn: str, default_ln: str) -> list[tuple[str, int]]:
    """将含 {FN}/{LN} 的文本切分为不可拆分的原子单元及其显示宽度。"""
    fn_w = len(default_fn) if default_fn else 2
    ln_w = len(default_ln) if default_ln else 2
    tokens: list[tuple[str, int]] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("{FN}", i):
            tokens.append(("{FN}", fn_w))
            i += 4
        elif text.startswith("{LN}", i):
            tokens.append(("{LN}", ln_w))
            i += 4
        else:
            tokens.append((text[i], 1))
            i += 1
    return tokens


def reflow_tsv_text(cn: str, default_fn: str, default_ln: str, max_chars: int, max_lines: int) -> tuple[str, bool, int, int]:
    """
    按单行字符上限依次重排译文（保留末尾换行、不拆分 {FN}/{LN}）。
    返回 (new_cn, can_fit, total_display_len, capacity)。
    若 max_lines * max_chars 仍装不下，则返回 (原 cn, False, total_len, capacity)，绝不修改原排版。
    """
    max_chars = max(1, int(max_chars))
    max_lines = max(1, int(max_lines))
    cap = max_chars * max_lines
    raw = unescape_tsv(cn)
    had_trailing_nl = raw.endswith("\n")
    body = raw[:-1] if had_trailing_nl else raw
    flat = body.replace("\n", "")
    tokens = _tokenize_with_placeholders(flat, default_fn, default_ln)
    total_len = sum(w for _, w in tokens)

    if not tokens:
        return cn, True, 0, cap

    lines: list[str] = []
    cur_parts: list[str] = []
    cur_w = 0
    for tok, w in tokens:
        if cur_parts and cur_w + w > max_chars:
            lines.append("".join(cur_parts))
            cur_parts = [tok]
            cur_w = w
        else:
            cur_parts.append(tok)
            cur_w += w
    if cur_parts:
        lines.append("".join(cur_parts))

    if len(lines) > max_lines:
        return cn, False, total_len, cap

    rebuilt = "\n".join(lines) + ("\n" if had_trailing_nl else "")
    return escape_tsv(rebuilt), True, total_len, cap


def load_prefs() -> dict:
    pf = _app_data_dir() / "prefs.json"
    if pf.exists():
        try:
            d = json.loads(pf.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return {
                    "lang": d.get("lang") if d.get("lang") in ("zh", "en") else "zh",
                    "theme": d.get("theme") if d.get("theme") in ("light", "dark") else "light",
                    "warn_rules": normalize_warn_rules(d.get("warn_rules")),
                }
        except Exception:
            pass
    return {"lang": "zh", "theme": "light", "warn_rules": dict(DEFAULT_WARN_RULES)}


def save_prefs(lang: str | None = None, theme: str | None = None, warn_rules: dict | None = None) -> dict:
    prefs = load_prefs()
    if lang in ("zh", "en"):
        prefs["lang"] = lang
    if theme in ("light", "dark"):
        prefs["theme"] = theme
    if warn_rules is not None:
        prefs["warn_rules"] = normalize_warn_rules(warn_rules)
    try:
        ad = _app_data_dir()
        ad.mkdir(parents=True, exist_ok=True)
        (ad / "prefs.json").write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return prefs


def _project_scan_roots(base_dir: Path | None = None) -> list[Path]:
    if base_dir is not None:
        return [base_dir.resolve()]
    # 同时扫描程序所在目录和其上一级目录（兼容 exe 放在游戏同级或子目录两种摆法）
    roots = [KIT_DIR.resolve()]
    parent = KIT_DIR.resolve().parent
    if parent != KIT_DIR.resolve():
        roots.append(parent)
    return roots


def discover_projects(base_dir: Path | None = None) -> list[Path]:
    """扫描同级/上级工作目录下所有含 project_config.json 的汉化工程目录。"""
    found = []
    seen = set()
    for root in _project_scan_roots(base_dir):
        if not root.exists():
            continue
        for sub in sorted(root.iterdir()):
            if sub.is_dir() and (sub / "project_config.json").exists():
                rp = sub.resolve()
                if rp not in seen:
                    seen.add(rp)
                    found.append(rp)
    return found


def discover_games(base_dir: Path | None = None) -> list[Path]:
    """扫描同级/上级工作目录下所有竹子社游戏目录（含 message.dat + params.dat）。"""
    found = []
    seen = set()
    for root in _project_scan_roots(base_dir):
        if not root.exists():
            continue
        for sub in sorted(root.iterdir()):
            if not sub.is_dir() or sub.name.startswith(".") or sub.name == KIT_DIR.name or sub.name.endswith(("_汉化工程", "_L10n_Project")):
                continue
            if (sub / "message.dat").exists() and (sub / "params.dat").exists():
                rp = sub.resolve()
                if rp not in seen:
                    seen.add(rp)
                    found.append(rp)
            else:
                try:
                    for sub2 in sorted(sub.iterdir()):
                        if sub2.is_dir() and (sub2 / "message.dat").exists() and (sub2 / "params.dat").exists():
                            rp = sub2.resolve()
                            if rp not in seen:
                                seen.add(rp)
                                found.append(rp)
                except PermissionError:
                    pass
    return found


def get_last_workdir() -> Path | None:
    """从各汉化工程目录内的 .kaguya_state.json / project_config.json 自动识别最近使用的工程，不在外层留任何文件。"""
    projects = discover_projects()
    if not projects:
        return None
    best = None
    best_ts = -1.0
    for proj in projects:
        sf = proj / ".kaguya_state.json"
        ts = 0.0
        if sf.exists():
            try:
                data = json.loads(sf.read_text(encoding="utf-8"))
                ts = float(data.get("updated_at") or sf.stat().st_mtime)
            except Exception:
                ts = sf.stat().st_mtime
        else:
            ts = (proj / "project_config.json").stat().st_mtime
        if ts > best_ts:
            best_ts = ts
            best = proj
    return best


def load_state() -> dict:
    last = get_last_workdir()
    if last is not None:
        sf = last / ".kaguya_state.json"
        if sf.exists():
            try:
                return json.loads(sf.read_text(encoding="utf-8"))
            except Exception:
                pass
    fallback = _app_data_dir() / "state.json"
    if fallback.exists():
        try:
            return json.loads(fallback.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_state(workdir: Path | None = None, author: str | None = None):
    """状态文件仅写入对应汉化工程目录内部（无工程时暂存系统 AppData），绝不在最外层生成文件。"""
    import time as _time
    st = load_state()
    st["updated_at"] = _time.time()
    if author:
        st["last_author"] = author
    st.pop("last_workdir", None)
    st.pop("last_workdir_rel", None)
    try:
        if workdir is not None and workdir.exists():
            sf = workdir.resolve() / ".kaguya_state.json"
            sf.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            ad = _app_data_dir()
            ad.mkdir(parents=True, exist_ok=True)
            (ad / "state.json").write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def resolve_workdir(raw_arg: str | None) -> Path:
    """智能解析汉化工程目录：支持显式路径、游戏目录自动映射、@auto/省略时自动选用最近或扫描工程。"""
    if raw_arg and raw_arg.strip() and raw_arg.strip().lower() != "@auto":
        p = Path(raw_arg.strip().strip('"')).resolve()
        if (p / "project_config.json").exists():
            return p
        # 若传入的是游戏目录，自动找同级 <游戏名>_汉化工程 或 <游戏名>_L10n_Project
        for suffix in ("_汉化工程", "_L10n_Project"):
            cand = p.parent / f"{p.name}{suffix}"
            if (cand / "project_config.json").exists():
                return cand
        raise FileNotFoundError(f"未在 {p} 找到 project_config.json，请先执行初始化（init）。")

    last = get_last_workdir()
    projects = discover_projects()
    if last is not None and len(projects) <= 1:
        return last
    if len(projects) == 1:
        return projects[0]
    if len(projects) > 1:
        if sys.stdin.isatty():
            print("检测到多个汉化工程，请输入编号选择（直接回车默认选第 1 个）：")
            ordered = ([last] if last in projects else []) + [p for p in projects if p != last]
            for idx, p in enumerate(ordered, 1):
                mark = " [最近使用]" if p == last else ""
                print(f"  [{idx}] {p.name}{mark}")
            ans = input("请选择编号: ").strip()
            if not ans:
                return ordered[0]
            if ans.isdigit() and 1 <= int(ans) <= len(ordered):
                return ordered[int(ans) - 1]
            raise ValueError(f"无效选择: {ans}")
        if last is not None:
            return last
        return projects[0]
    raise FileNotFoundError(f"在 {KIT_DIR.parent} 下未找到任何汉化工程，请先初始化一个游戏工程。")


def resolve_game_dir(workdir: Path, cfg: dict) -> Path:
    """优先使用相对路径解析游戏目录，确保整个文件夹搬家后依然有效。"""
    rel = cfg.get("game_dir_rel")
    if rel:
        cand = (workdir / rel).resolve()
        if cand.exists():
            return cand
    ab = cfg.get("game_dir")
    if ab and Path(ab).exists():
        return Path(ab)
    sib = workdir.parent / cfg.get("safe_name", "")
    if sib.exists():
        return sib
    return Path(ab) if ab else sib


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def xor_bytes(b: bytes, key: int = 0xFF) -> bytes:
    return bytes(x ^ key for x in b)


def escape_tsv(s: str) -> str:
    s = s.replace("\ue000", "{FN}").replace("\ue001", "{LN}")
    return s.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")


def unescape_tsv(s: str) -> str:
    out = []
    i, n = 0, len(s)
    while i < n:
        if s[i] == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "n":
                out.append("\n"); i += 2; continue
            if nxt == "r":
                out.append("\r"); i += 2; continue
            if nxt == "t":
                out.append("\t"); i += 2; continue
        out.append(s[i])
        i += 1
    return "".join(out)


def find_game_root(path: Path) -> Path:
    """支持传入游戏根目录或其上一层包装目录，自动定位含 message.dat / params.dat 的真正根目录。"""
    p = path.resolve()
    if (p / "message.dat").exists() and (p / "params.dat").exists():
        return p
    if p.is_dir():
        for sub in sorted(p.iterdir()):
            if sub.is_dir() and (sub / "message.dat").exists() and (sub / "params.dat").exists():
                return sub
    raise FileNotFoundError(f"在 {p} 下未找到 Atelier Kaguya 核心文件 (message.dat + params.dat)")


# ==============================================================================
# 2. params.dat 自动解析（通吃 v05.7 / v05.8）
# ==============================================================================

def parse_params_dat(path: Path) -> dict:
    data = path.read_bytes()
    if not data.startswith(b"[SCR-PARAMS]"):
        raise ValueError(f"非 [SCR-PARAMS] 格式: {data[:16]!r}")
    version = data[:17].decode("ascii", errors="replace")
    width, height = struct.unpack_from("<II", data, 19)

    def read_u16_str(pos: int) -> tuple[str, int]:
        slen = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        s = data[pos : pos + slen].decode("utf-16le", errors="replace")
        return s, pos + slen

    p = 0x23
    title, p = read_u16_str(p)
    subtitle, p = read_u16_str(p)
    maker, p = read_u16_str(p)
    name_flag = data[p]; p += 1
    first_name, p = read_u16_str(p)
    last_name, p = read_u16_str(p)

    return {
        "version": version,
        "width": width,
        "height": height,
        "title": title,
        "subtitle": subtitle,
        "maker": maker,
        "name_flag": name_flag,
        "default_first_name": first_name,
        "default_last_name": last_name,
    }


# ==============================================================================
# 3. message.dat 无损解析与回封（[SCR-MESSAGE]ver4.0）
# ==============================================================================

def parse_message_dat(path: Path) -> dict:
    data = path.read_bytes()
    magic = data[:19]
    if magic != b"[SCR-MESSAGE]ver4.0":
        raise ValueError(f"不支持的剧本头: {magic!r}")
    flags = data[19:21]
    xor_key = flags[1]
    pos = 21

    def read_u16_section(p: int):
        cnt = struct.unpack_from("<I", data, p)[0]; p += 4
        raws, texts = [], []
        for _ in range(cnt):
            slen = struct.unpack_from("<H", data, p)[0]; p += 2
            raw = xor_bytes(data[p : p + slen], xor_key); p += slen
            raws.append(raw)
            texts.append(raw.decode("cp932", errors="surrogateescape"))
        return raws, texts, p

    names_raw, names_txt, pos = read_u16_section(pos)
    sels_raw, sels_txt, pos = read_u16_section(pos)

    msg_count = struct.unpack_from("<I", data, pos)[0]; pos += 4
    msgs_raw, msgs_txt, msgs_tail = [], [], []
    for _ in range(msg_count):
        blen = struct.unpack_from("<I", data, pos)[0]; pos += 4
        blk = xor_bytes(data[pos : pos + blen], xor_key); pos += blen
        slen = struct.unpack_from("<I", blk, 0)[0]
        raw = blk[4 : 4 + slen]
        tail = blk[4 + slen :]
        msgs_raw.append(raw)
        msgs_txt.append(raw.decode("cp932", errors="surrogateescape"))
        msgs_tail.append(tail)

    trailing = data[pos:]
    return {
        "magic": magic,
        "flags": flags,
        "xor_key": xor_key,
        "names_raw": names_raw,
        "names_txt": names_txt,
        "sels_raw": sels_raw,
        "sels_txt": sels_txt,
        "msgs_raw": msgs_raw,
        "msgs_txt": msgs_txt,
        "msgs_tail": msgs_tail,
        "trailing": trailing,
    }


def encode_gbk_safe(s: str, default_fn: str = "", default_ln: str = "") -> tuple[bytes, Counter, int]:
    """将译文编码为 GBK，并原样保留引擎动态主角姓名占位字节（{FN} -> 0xF0 0x40, {LN} -> 0xF0 0x41），
    确保玩家在游戏内自定义主角姓氏/名字时，所有汉化对白都能实时显示自定义姓名。"""
    s = s.replace("{FN}", "\ue000").replace("{LN}", "\ue001")
    out = bytearray()
    mapped = Counter()
    unknown_q = 0
    for ch in s:
        if ch == "\ue000":
            out.extend(b"\xf0\x40")
            continue
        if ch == "\ue001":
            out.extend(b"\xf0\x41")
            continue
        try:
            out.extend(ch.encode("gbk"))
        except UnicodeEncodeError:
            rep = GBK_FALLBACK_MAP.get(ch)
            if rep is not None:
                out.extend(rep.encode("gbk"))
                mapped[f"{ch}->{rep}"] += 1
            else:
                out.extend(b"?")
                unknown_q += 1
    return bytes(out), mapped, unknown_q


def build_message_binary(parsed: dict, trans: dict, encoding: str = "gbk",
                         default_fn: str = "", default_ln: str = "") -> tuple[bytes, dict]:
    xk = parsed["xor_key"]
    out = bytearray(parsed["magic"] + parsed["flags"])
    stats = {"applied": 0, "kept_orig": 0, "unknown_q": 0, "mapped": Counter()}

    def write_u16_sec(prefix: str, raws: list[bytes]):
        out.extend(struct.pack("<I", len(raws)))
        for i, orig_raw in enumerate(raws):
            tid = f"{prefix}_{i:05d}"
            if tid in trans:
                if encoding.lower() == "cp932":
                    raw = trans[tid].replace("{FN}", "\ue000").replace("{LN}", "\ue001").encode("cp932", errors="surrogateescape")
                else:
                    raw, mp, uq = encode_gbk_safe(trans[tid], default_fn, default_ln)
                    stats["mapped"].update(mp)
                    stats["unknown_q"] += uq
                stats["applied"] += 1
            else:
                raw = orig_raw
                stats["kept_orig"] += 1
            out.extend(struct.pack("<H", len(raw)) + xor_bytes(raw, xk))

    write_u16_sec("NAME", parsed["names_raw"])
    write_u16_sec("SEL", parsed["sels_raw"])

    out.extend(struct.pack("<I", len(parsed["msgs_raw"])))
    for i, (orig_raw, tail) in enumerate(zip(parsed["msgs_raw"], parsed["msgs_tail"])):
        tid = f"MSG_{i:05d}"
        if tid in trans:
            txt = trans[tid]
            if orig_raw.endswith(b"\n") and not txt.endswith("\n"):
                txt += "\n"
            if encoding.lower() == "cp932":
                raw = txt.replace("{FN}", "\ue000").replace("{LN}", "\ue001").encode("cp932", errors="surrogateescape")
            else:
                raw, mp, uq = encode_gbk_safe(txt, default_fn, default_ln)
                stats["mapped"].update(mp)
                stats["unknown_q"] += uq
            stats["applied"] += 1
        else:
            raw = orig_raw
            stats["kept_orig"] += 1
        blk = struct.pack("<I", len(raw)) + raw + tail
        out.extend(struct.pack("<I", len(blk)) + xor_bytes(blk, xk))

    out.extend(parsed["trailing"])
    return bytes(out), stats


def export_tsv(parsed: dict, tsv_path: Path, lang: str = "zh"):
    tsv_path.parent.mkdir(parents=True, exist_ok=True)
    header = "ID\tOriginal_JP\tTranslation\n" if lang == "en" else "编号\t日文原文\t中文译文\n"
    with open(tsv_path, "w", encoding="utf-8-sig", newline="\n") as f:
        f.write(header)
        for i, s in enumerate(parsed["names_txt"]):
            f.write(f"NAME_{i:05d}\t{escape_tsv(s)}\t【】\n")
        for i, s in enumerate(parsed["sels_txt"]):
            f.write(f"SEL_{i:05d}\t{escape_tsv(s)}\t【】\n")
        for i, s in enumerate(parsed["msgs_txt"]):
            f.write(f"MSG_{i:05d}\t{escape_tsv(s)}\t【】\n")


def read_tsv(tsv_path: Path) -> tuple[dict, list[dict]]:
    """读取 TSV，返回 (已填译文字典, 逐行完整记录列表供 QA 校验)。"""
    trans = {}
    rows = []
    with open(tsv_path, "r", encoding="utf-8-sig") as f:
        for lno, raw_line in enumerate(f, 1):
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            parts = line.split("\t")
            tid = parts[0].strip()
            if tid in ("编号", "ID"):
                continue
            jp = parts[1] if len(parts) >= 2 else ""
            cn_raw = "\t".join(parts[2:]).strip() if len(parts) >= 3 else ""
            cn_inner = cn_raw[1:-1] if (cn_raw.startswith("【") and cn_raw.endswith("】")) else cn_raw
            rows.append({"line": lno, "id": tid, "cols": len(parts), "jp": jp, "cn_raw": cn_raw, "cn": cn_inner})
            if cn_inner != "":
                trans[tid] = unescape_tsv(cn_inner)
    return trans, rows


# ==============================================================================
# 4. 动态 PE32 免转区修补引擎（零硬编码地址，自动通吃 v05.7 / v05.8）
# ==============================================================================

HARDCODED_UI_STRINGS = [
    ("【", "【"),
    (" \u3000", " \u3000"),
    ("】", "】"),
    ("…", "…"),
    ("\u3000", "\u3000"),
    ("%s\u3000(%d)", "%s\u3000(%d)"),
    ("？？？", "？？？"),
    ("\u3000タイトルに戻りますか？", "\u3000要返回标题画面吗？"),
    ("タイトルに戻りますか？", "要返回标题画面吗？"),
    ("\u3000ゲームを終了しますか？", "\u3000确定要结束游戏吗？"),
    ("ゲームを終了しますか？", "确定要结束游戏吗？"),
    ("ゲームを終了します。よろしいですか？", "确定要结束游戏吗？"),
    ("クイックセーブしますか？", "要进行快速存档吗？"),
    ("\u3000クイックロードしますか？", "\u3000要读取快速存档吗？"),
    ("クイックロードしますか？", "要读取快速存档吗？"),
    ("クイックセーブされたデータが存在しません！", "不存在快速存档数据！"),
    ("クイックセーブされたデータのロードに失敗しました！", "读取快速存档数据失败！"),
    ("オートセーブの初期化", "初始化自动存档"),
    ("オートセーブされたデータを全て削除します。よろしいですか？", "将删除全部自动存档数据，确定吗？"),
    ("クイックセーブの初期化", "初始化快速存档"),
    ("クイックセーブされたデータを全て削除します。よろしいですか？", "将删除全部快速存档数据，确定吗？"),
    ("登録名の名前が設定されていません！", "尚未设置角色名字！"),
    ("登録名の名字が設定されていません！", "尚未设置角色姓氏！"),
    ("名前が設定されていません！", "尚未设置名字！"),
    ("名字が設定されていません！", "尚未设置姓氏！"),
    ("\u3000名前が設定されていません！", "\u3000尚未设置名字！"),
    ("\u3000苗字が設定されていません！", "\u3000尚未设置姓氏！"),
    ("コメントの更新", "更新备注"),
    ("セーブデータ %02d", "存档数据 %02d"),
    ("これ以上ページを増やすことはできません！！", "无法再增加更多页面了！！"),
    ("ページ%sのセーブデータが全て削除されます。\nよろしいですか？", "将删除第%s页的全部存档。\n确定吗？"),
    ("ページ%sのセーブデータが全て削除されます。よろしいですか？", "将删除第%s页的全部存档，确定吗？"),
    ("【ページ %04d データ %02d】", "【第 %04d 页 存档 %02d】"),
    ("日付 [ %s ]", "日期 [ %s ]"),
    ("セーブの確認", "确认保存"),
    ("上書きセーブの確認", "确认覆盖存档"),
    ("セーブに失敗しました！", "保存失败！"),
    ("エラー ： セーブに失敗しました!!", "错误：保存失败!!"),
    ("\u3000セーブが完了しました。", "\u3000保存已完成。"),
    ("セーブが正常に終了しました。", "存档保存成功。"),
    ("ロードの確認", "确认读取"),
    ("【クイックセーブデータ %02d】", "【快速存档 %02d】"),
    ("【オートセーブデータ %02d】", "【自动存档 %02d】"),
    ("ロードに失敗しました！", "读取失败！"),
    ("エラー ： ロードに失敗しました!!", "错误：读取失败!!"),
    ("クイックセーブされたデータを全て削除します。\nよろしいですか？", "将删除全部快速存档数据。\n确定吗？"),
    ("オートセーブされたデータを全て削除します。\nよろしいですか？", "将删除全部自动存档数据。\n确定吗？"),
    ("ページ%sのセーブデータ%sを削除します。\nよろしいですか？", "将删除第%s页的存档%s。\n确定吗？"),
    ("ページ%sのセーブデータ%sを削除します。よろしいですか？", "将删除第%s页的存档%s，确定吗？"),
    ("クイックセーブ%02d", "快速存档%02d"),
    ("オートセーブ%02d", "自动存档%02d"),
    ("タイトル", "标题画面"),
    ("セーブ画面", "存档画面"),
    ("ロード画面", "读档画面"),
    ("閉じる", "关闭"),
    ("エラー", "错误"),
    ("クイックセーブ", "快速存档"),
    ("クイックロード", "快速读档"),
    ("画面変更の失敗", "切换画面失败"),
    ("フルスクリーン画面にできませんでした。", "无法切换至全屏模式。"),
    ("ＣＧ表示モード", "CG鉴赏模式"),
    ("シーン再生モード", "回想鉴赏模式"),
    ("音楽鑑賞モード", "音乐鉴赏模式"),
    ("メニュー表示", "显示菜单"),
    ("次へ", "下页"),
    ("前へ", "上页"),
    ("ウィンドウ消去", "隐藏对话框"),
    ("戻る", "返回"),
    ("デバイスロストが発生したので終了します！", "发生显示设备丢失，程序将退出！"),
    ("フルスクリーン画面にできませんでしたので、ウィンドウ画面に変更します。", "无法切换为全屏模式，已切换为窗口模式。"),
    ("システムバージョン", "系统版本"),
    ("ゲームバージョン", "游戏版本"),
    ("メッセージデータの読み込みに失敗しました", "读取剧本数据失败"),
    ("音声の再生に失敗しました！ : %s", "播放语音失败！: %s"),
]

MENU_TRANSLATIONS = {
    "ファイル(&F)...": "文件(&F)...",
    "セーブ(&S)\tF5": "存档(&S)\tF5",
    "ロード(&L)\tF6": "读档(&L)\tF6",
    "クイックセーブ(&A)\tF7": "快速存档(&A)\tF7",
    "クイックロード(&K)\tF8": "快速读档(&K)\tF8",
    "表示(&E)...": "显示(&E)...",
    "フルスクリーン表示(&F)": "全屏显示(&F)",
    "ウィンドウ表示(&W)": "窗口显示(&W)",
    "設定(&C)...": "设置(&C)...",
    "バージョン情報(&V)...": "版本信息(&V)...",
    "オートモード(&A)": "自动播放(&A)",
    "メッセージスキップ(&S)": "快进跳过(&S)",
    "メッセージ履歴(&B)": "对话履历(&B)",
    "音声の再生(&R)": "重播语音(&R)",
    "ウィンドウ消去(&D)": "隐藏对话框(&D)",
    "タイトルに戻る(&T)": "返回标题(&T)",
    "終了(&X)": "退出游戏(&X)",
    "シーン再生の中止(&X)": "结束回想(&X)",
    "ＣＧ鑑賞へ(&G)": "前往CG鉴赏(&G)",
    "シーン再生へ(&S)": "前往回想鉴赏(&S)",
    "音楽鑑賞へ(&M)": "前往音乐鉴赏(&M)",
    "CG選択(&S)": "选择CG(&S)",
    "戻る(&R)": "返回(&R)",
}

DIALOG_TRANSLATIONS = {
    "メッセージ": "文本设置",
    "ウィンドウ": "窗口设置",
    "サウンド": "声音设置",
    "セーブ＆ロード": "存档与读档",
    "システム その１": "系统设置 1",
    "システム その２": "系统设置 2",
    "バージョン情報": "版本信息",
    "起動設定": "启动设置",
    "名前の変更": "更改姓名",
    "音声": "语音设置",
    "システム": "系统设置",
    "フルスクリーン設定": "全屏显示设置",
    "画面設定 変更の確認": "确认更改画面设置",
    "しばらくお待ちください...": "请稍候...",
    "文字設定": "文字设置",
    "文字に影をつける": "为文字添加阴影",
    "文字にアンチエイリアスを使用する": "启用文字抗锯齿",
    "未読文章": "未读文本",
    "既読文章": "已读文本",
    "デフォルト": "恢复默认",
    "表示設定": "显示设置",
    "次のメッセージへ進むとき音声を消去する": "进入下一句时停止当前语音",
    "スピード": "速度",
    "速い": "快",
    "遅い": "慢",
    "待ち時間": "等待时间",
    "短い": "短",
    "長い": "长",
    "スキップ設定": "快进设置",
    "未読文章をスキップする": "快进未读文本",
    "選択肢またはマップ選択後スキップを継続する": "选择选项或地图后保持快进",
    "スキップ中音声を消去する": "快进时关闭语音",
    "スキップ中効果音を消去する": "快进时关闭音效",
    "背景色": "背景颜色",
    "透過率": "透明度",
    "音声再生時にメッセージウィンドウを消去する": "播放语音时隐藏对话框",
    "ボタンのポップアップウィンドウを表示する": "显示按钮提示框",
    "音量": "音量",
    "効果音": "音效",
    "動画": "视频",
    "音声をループして再生する": "循环播放语音",
    "動画を再生する": "播放视频",
    "タイプ別効果音": "分类音效",
    "テスト": "测试",
    "キャラクター別音声": "角色语音",
    "キャラクター別設定": "角色设置",
    "基本設定": "基本设置",
    "セーブする時サムネイルを作成する": "存档时生成缩略图",
    "メッセージ履歴をセーブする": "保存对话履历",
    "オートセーブ設定": "自动存档设置",
    "選択肢が表示する時に自動でセーブする": "出现选项时自动存档",
    "セーブデータを削除": "删除存档数据",
    "クイックセーブ設定": "快速存档设置",
    "クイックセーブする時に確認する": "快速存档时弹出确认",
    "クイックロードする時に確認する": "快速读档时弹出确认",
    "起動設定ダイアログを表示しない": "不显示启动设置窗口",
    "描画モードの状態": "当前渲染模式",
    "DirectX 描画": "DirectX 渲染",
    "DIB 描画": "DIB 渲染",
    "OpenGL 描画": "OpenGL 渲染",
    "アニメーション設定": "动画设置",
    "アニメーションを停止する": "关闭动画",
    "選択肢表示中のアニメーションを停止する": "显示选项时停止动画",
    "エフェクト設定": "特效设置",
    "画面エフェクトを使用しない": "关闭画面特效",
    "速度": "速度",
    "右クリック設定": "右键操作设置",
    "メニュー表示": "显示菜单",
    "ウィンドウ消去": "隐藏对话框",
    "登録名": "主角姓名",
    "名前変更ダイアログを表示しない": "不显示改名对话框",
    "名字": "姓氏",
    "名前": "名字",
    "選択肢を表示": "显示选项",
    "ブランド名": "制作社",
    "システムバージョン": "系统版本",
    "ゲームバージョン": "游戏版本",
    "コピーライト": "版权信息",
    "キャンセル": "取消",
    "ゲーム起動": "启动游戏",
    "終了": "退出",
    "次回からこのダイアログを表示しない": "下次不再显示此窗口",
    "※DirectX描画で起動しない場合は、DIB描画をお試し下さい。": "※若 DirectX 模式无法启动，请改选 DIB 渲染模式。",
    "描画モード": "渲染模式",
    "フルスクリーン画面で起動": "以全屏模式启动",
    "名前を設定してください": "请设置主角姓名",
    "設定": "确定",
    "ミュート": "静音",
    "ループ効果音": "循环音效",
    "キャラクター別": "角色分类",
    "全てミュート": "全部静音",
    "全て解除": "全部取消",
    "コメントのコピー": "复制备注",
    "表示モード": "显示模式",
    "画面サイズに合わせる": "适应屏幕尺寸",
    "アスペクト比を固定する": "保持宽高比",
    "原寸表示": "原尺寸显示",
    "登録": "确定",
    "画面設定": "画面设置",
    "画面の解像度": "屏幕分辨率",
    "小": "小",
    "大": "大",
    "モニタの設定": "显示器设置",
    "画面のリフレッシュ\u3000レート": "屏幕刷新率",
    "表示中の画面設定": "当前画面设置",
    "表示": "显示",
    "画面設定を変更しました。この設定でよろしいですか？": "画面设置已更改，确定保留当前设置吗？",
    "現在の画面設定": "当前画面设置",
    "解像度": "分辨率",
    "リフレッシュ レート": "刷新率",
    "15 秒で元の設定に戻ります。": "15 秒后将自动恢复原设置。",
}


def _read_u16z(buf: bytes, pos: int):
    end = pos
    while end + 2 <= len(buf) and buf[end : end + 2] != b"\x00\x00":
        end += 2
    return buf[pos:end].decode("utf-16le"), end + 2


def _rebuild_rt_menu(raw: bytes) -> tuple[bytes, int]:
    ver, hdr_sz = struct.unpack_from("<HH", raw, 0)
    if ver != 0 or hdr_sz != 0:
        return raw, 0
    out = bytearray(raw[:4])
    pos = 4
    replaced = 0
    while pos < len(raw):
        flags = struct.unpack_from("<H", raw, pos)[0]; pos += 2
        out.extend(struct.pack("<H", flags))
        if not (flags & 0x10):
            mid = struct.unpack_from("<H", raw, pos)[0]; pos += 2
            out.extend(struct.pack("<H", mid))
        txt, pos = _read_u16z(raw, pos)
        if txt in MENU_TRANSLATIONS:
            txt = MENU_TRANSLATIONS[txt]
            replaced += 1
        out.extend(txt.encode("utf-16le") + b"\x00\x00")
    return bytes(out), replaced


def _rebuild_rt_dialog(raw: bytes) -> tuple[bytes, int]:
    sig1, sig2 = struct.unpack_from("<HH", raw, 0)
    if not (sig1 == 1 and sig2 == 0xFFFF):
        return raw, 0
    out = bytearray()
    replaced = 0
    style = struct.unpack_from("<I", raw, 12)[0]
    citems = struct.unpack_from("<H", raw, 16)[0]
    out.extend(raw[:26])
    pos = 26

    def copy_sz_or_ord(b: bytes, p: int):
        v = struct.unpack_from("<H", b, p)[0]
        if v == 0:
            return b"\x00\x00", "", p + 2
        if v == 0xFFFF:
            return b[p : p + 4], None, p + 4
        s, np = _read_u16z(b, p)
        return b[p:np], s, np

    chunk, _, pos = copy_sz_or_ord(raw, pos); out.extend(chunk)
    chunk, _, pos = copy_sz_or_ord(raw, pos); out.extend(chunk)

    title, pos = _read_u16z(raw, pos)
    if title in DIALOG_TRANSLATIONS:
        title = DIALOG_TRANSLATIONS[title]
        replaced += 1
    out.extend(title.encode("utf-16le") + b"\x00\x00")

    if style & 0x40:
        pt, weight, italic, charset = struct.unpack_from("<HHBB", raw, pos); pos += 6
        font, pos = _read_u16z(raw, pos)
        if charset == 0x80 or "ゴシック" in font or "メイリオ" in font:
            charset = 0x86
            font = "Microsoft YaHei UI"
        out.extend(struct.pack("<HHBB", pt, weight, italic, charset))
        out.extend(font.encode("utf-16le") + b"\x00\x00")

    for _ in range(citems):
        pos = (pos + 3) & ~3
        while len(out) % 4 != 0:
            out.append(0)
        out.extend(raw[pos : pos + 24]); pos += 24
        chunk, _, pos = copy_sz_or_ord(raw, pos); out.extend(chunk)
        chunk, ctext, pos = copy_sz_or_ord(raw, pos)
        if ctext is not None and ctext in DIALOG_TRANSLATIONS:
            out.extend(DIALOG_TRANSLATIONS[ctext].encode("utf-16le") + b"\x00\x00")
            replaced += 1
        else:
            out.extend(chunk)
        extra = struct.unpack_from("<H", raw, pos)[0]
        out.extend(raw[pos : pos + 2 + extra]); pos += 2 + extra

    return bytes(out), replaced


def patch_pe_resources(exe_path: Path) -> tuple[int, int, int]:
    """动态枚举并汉化 EXE 内的 RT_MENU 与 RT_DIALOG 资源（无需硬编码 ID）。"""
    k32 = ctypes.windll.kernel32
    k32.LoadLibraryExW.argtypes = [wt.LPCWSTR, wt.HANDLE, wt.DWORD]
    k32.LoadLibraryExW.restype = wt.HMODULE
    k32.FreeLibrary.argtypes = [wt.HMODULE]
    k32.FreeLibrary.restype = wt.BOOL
    k32.FindResourceExW.argtypes = [wt.HMODULE, ctypes.c_void_p, ctypes.c_void_p, wt.WORD]
    k32.FindResourceExW.restype = wt.HRSRC
    k32.LoadResource.argtypes = [wt.HMODULE, wt.HRSRC]
    k32.LoadResource.restype = wt.HGLOBAL
    k32.LockResource.argtypes = [wt.HGLOBAL]
    k32.LockResource.restype = ctypes.c_void_p
    k32.SizeofResource.argtypes = [wt.HMODULE, wt.HRSRC]
    k32.SizeofResource.restype = wt.DWORD
    k32.BeginUpdateResourceW.argtypes = [wt.LPCWSTR, wt.BOOL]
    k32.BeginUpdateResourceW.restype = wt.HANDLE
    k32.UpdateResourceW.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, wt.WORD, ctypes.c_void_p, wt.DWORD]
    k32.UpdateResourceW.restype = wt.BOOL
    k32.EndUpdateResourceW.argtypes = [wt.HANDLE, wt.BOOL]
    k32.EndUpdateResourceW.restype = wt.BOOL

    hmod = k32.LoadLibraryExW(str(exe_path), None, 0x00000002)
    if not hmod:
        raise RuntimeError(f"LoadLibraryExW 失败: {exe_path}")

    updates = []
    menu_hits = dlg_hits = dlg_count = 0
    try:
        # 扫描常见菜单与对话框资源 ID (1..400, 语言 0x0411 日语)
        for mid in range(1, 400):
            hr = k32.FindResourceExW(hmod, ctypes.c_void_p(4), ctypes.c_void_p(mid), 0x0411)
            if not hr:
                continue
            raw = ctypes.string_at(k32.LockResource(k32.LoadResource(hmod, hr)), k32.SizeofResource(hmod, hr))
            new_raw, cnt = _rebuild_rt_menu(raw)
            if cnt > 0:
                menu_hits += cnt
                updates.append((4, mid, 0x0411, new_raw))

        for did in range(1, 400):
            hr = k32.FindResourceExW(hmod, ctypes.c_void_p(5), ctypes.c_void_p(did), 0x0411)
            if not hr:
                continue
            raw = ctypes.string_at(k32.LockResource(k32.LoadResource(hmod, hr)), k32.SizeofResource(hmod, hr))
            new_raw, cnt = _rebuild_rt_dialog(raw)
            if cnt > 0:
                dlg_hits += cnt
                dlg_count += 1
                updates.append((5, did, 0x0411, new_raw))
    finally:
        k32.FreeLibrary(hmod)

    if updates:
        hupd = k32.BeginUpdateResourceW(str(exe_path), False)
        if not hupd:
            raise RuntimeError(f"BeginUpdateResourceW 失败: {k32.GetLastError()}")
        ok_all = True
        try:
            for rtype, rid, lang, data in updates:
                cbuf = ctypes.create_string_buffer(data, len(data))
                if not k32.UpdateResourceW(hupd, ctypes.c_void_p(rtype), ctypes.c_void_p(rid), lang, cbuf, len(data)):
                    ok_all = False
                    raise RuntimeError(f"UpdateResourceW 失败 type={rtype} id={rid}")
        finally:
            if not k32.EndUpdateResourceW(hupd, not ok_all):
                raise RuntimeError("EndUpdateResourceW 失败")
    return menu_hits, dlg_hits, dlg_count


def _build_wc2mb_stub(iat_wc2mb: int, table_va: int) -> bytes:
    """
    构建支持主角默认姓名 GBK(936) 豁免的 WideCharToMultiByte 转发桩。
    仅当 CodePage==CP_THREAD_ACP(3) 且 lpWideCharStr 精确匹配 table_va 中登记的 UTF-16LE 姓名
    （兼容 cch==N、cch==-1 且末尾为 \\0、或 cch==N+1 且末尾为 \\0）时改用 CP936(GBK)，
    其余字符串（脚本/CG/音频/归档名等）一律保持 CP932(Shift-JIS)，零回归风险。
    """
    code = bytearray()
    labels: dict[str, int] = {}
    fixups: list[tuple[int, str]] = []

    def emit(b: bytes):
        code.extend(b)

    def jcc8(op: int, label: str):
        code.append(op)
        fixups.append((len(code), label))
        code.append(0)

    # cmp dword ptr [esp+4], 3
    emit(b"\x83\x7c\x24\x04\x03")
    jcc8(0x75, "go_orig")
    # mov dword ptr [esp+4], 932 (0x03A4)
    emit(b"\xc7\x44\x24\x04\xa4\x03\x00\x00")
    # mov eax, [esp+0x0c]  (lpWideCharStr)
    emit(b"\x8b\x44\x24\x0c")
    # cmp eax, 0x10000
    emit(b"\x3d\x00\x00\x01\x00")
    jcc8(0x72, "go_orig")
    # push ebx; push esi; push edi
    emit(b"\x53\x56\x57")
    # mov ebx, table_va
    emit(b"\xbb" + struct.pack("<I", table_va))

    labels["loop"] = len(code)
    # mov edi, [ebx]; test edi, edi; jz done
    emit(b"\x8b\x3b\x85\xff")
    jcc8(0x74, "done")
    # mov ecx, [ebx+4]; add ebx, 8
    emit(b"\x8b\x4b\x04\x83\xc3\x08")
    # mov edx, [esp+0x1c]  (cchWideChar)
    emit(b"\x8b\x54\x24\x1c")
    # cmp edx, ecx; je cmp_exact
    emit(b"\x39\xca")
    jcc8(0x74, "cmp_exact")
    # cmp edx, -1; je cmp_null
    emit(b"\x83\xfa\xff")
    jcc8(0x74, "cmp_null")
    # dec edx; cmp edx, ecx; jne loop
    emit(b"\x4a\x39\xca")
    jcc8(0x75, "loop")

    labels["cmp_null"] = len(code)
    # mov esi, eax; cld; repz cmpsw; jne loop
    emit(b"\x89\xc6\xfc\xf3\x66\xa7")
    jcc8(0x75, "loop")
    # cmp word ptr [esi], 0; jne loop; jmp set_gbk
    emit(b"\x66\x83\x3e\x00")
    jcc8(0x75, "loop")
    jcc8(0xEB, "set_gbk")

    labels["cmp_exact"] = len(code)
    # mov esi, eax; cld; repz cmpsw; jne loop
    emit(b"\x89\xc6\xfc\xf3\x66\xa7")
    jcc8(0x75, "loop")

    labels["set_gbk"] = len(code)
    # mov dword ptr [esp+0x10], 936 (0x03A8 = GBK)
    emit(b"\xc7\x44\x24\x10\xa8\x03\x00\x00")

    labels["done"] = len(code)
    # pop edi; pop esi; pop ebx
    emit(b"\x5f\x5e\x5b")

    labels["go_orig"] = len(code)
    # jmp dword ptr [iat_wc2mb]
    emit(b"\xff\x25" + struct.pack("<I", iat_wc2mb))

    for pos, lbl in fixups:
        rel = labels[lbl] - (pos + 1)
        if not (-128 <= rel <= 127):
            raise RuntimeError(f"wc2mb stub rel8 overflow for {lbl}: {rel}")
        code[pos] = rel & 0xFF
    return bytes(code)


def fix_env_ini_default_name(game_dir: Path, default_fn: str, default_ln: str) -> bool:
    """若游戏 Save/env.ini 已缓存旧版 Shift-JIS 默认主角姓名（在中文版中会显示为乱码），自动原位转为 GBK。"""
    if not default_fn or not default_ln:
        return False
    env_ini = game_dir / "Save" / "env.ini"
    if not env_ini.exists():
        return False
    try:
        old_pair = default_fn.encode("cp932") + b"\x00" + default_ln.encode("cp932") + b"\x00"
        new_pair = default_fn.encode("gbk") + b"\x00" + default_ln.encode("gbk") + b"\x00"
    except UnicodeEncodeError:
        return False
    if old_pair == new_pair or len(old_pair) != len(new_pair):
        return False
    raw = env_ini.read_bytes()
    if old_pair not in raw:
        return False
    env_ini.write_bytes(raw.replace(old_pair, new_pair, 1))
    return True


def patch_start_exe_dynamic(
    src_exe: Path,
    dst_exe: Path,
    jp_title: str,
    cn_window_title: str,
    default_first_name: str = "",
    default_last_name: str = "",
) -> dict:
    """
    全自动动态扫描并修补 Atelier Kaguya Start.exe -> Start_chs.exe（零硬编码地址）。
    - 自动解析 PE32 段表与导入表
    - 自动将 message.dat -> message.chs
    - 自动将全部 LOGFONTA.lfCharSet (0x80 -> 0x86) 与日文字体名 -> SimHei（并同步 CString 长度压栈）
    - 自动在 .text 末尾代码洞仅重定向 WideCharToMultiByte (CP_THREAD_ACP=3 -> 932)，
      刻意保留 MultiByteToWideChar 原生系统编码，确保中文/日文路径下音频完全正常！
    - 自动修补窗口标题栏乱码
    - 自动汉化 .rdata 硬编码提示/履历括号与 Win32 .rsrc 菜单/对话框
    """
    buf = bytearray(src_exe.read_bytes())
    e_lfanew = struct.unpack_from("<I", buf, 0x3C)[0]
    if buf[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        raise ValueError("不是有效的 PE 文件")
    num_sec = struct.unpack_from("<H", buf, e_lfanew + 6)[0]
    opt_sz = struct.unpack_from("<H", buf, e_lfanew + 20)[0]
    opt_off = e_lfanew + 24
    if struct.unpack_from("<H", buf, opt_off)[0] != 0x10B:
        raise ValueError("仅支持 32 位 PE32 程序")
    img_base = struct.unpack_from("<I", buf, opt_off + 28)[0]
    dll_chars = struct.unpack_from("<H", buf, opt_off + 70)[0]
    if dll_chars & 0x40:
        # 禁用 ASLR 标志以保证代码洞内绝对地址安全
        struct.pack_into("<H", buf, opt_off + 70, dll_chars & ~0x40)
    imp_rva = struct.unpack_from("<I", buf, opt_off + 96 + 8)[0]

    sec_off = opt_off + opt_sz
    sections = []
    sec_by_name = {}
    for i in range(num_sec):
        s = sec_off + i * 40
        name = buf[s : s + 8].rstrip(b"\x00").decode("latin1")
        vsz, va, rsz, ro = struct.unpack_from("<IIII", buf, s + 8)
        info = {"name": name, "va": va, "vsz": vsz, "ro": ro, "rsz": rsz, "hdr_off": s}
        sections.append(info)
        sec_by_name[name] = info

    def rva_to_foff(rva: int) -> int:
        for sc in sections:
            if sc["va"] <= rva < sc["va"] + max(sc["vsz"], sc["rsz"]):
                return sc["ro"] + (rva - sc["va"])
        raise ValueError(f"RVA 0x{rva:x} 不在任何区段内")

    def foff_to_va(foff: int) -> int:
        for sc in sections:
            if sc["ro"] <= foff < sc["ro"] + sc["rsz"]:
                return img_base + sc["va"] + (foff - sc["ro"])
        raise ValueError(f"偏移 0x{foff:x} 不在任何区段内")

    text_sec = sec_by_name[".text"]
    rdata_sec = sec_by_name[".rdata"]
    data_sec = sec_by_name[".data"]
    text_start = text_sec["ro"]
    text_end = text_sec["ro"] + text_sec["rsz"]
    rdata_start = rdata_sec["ro"]
    rdata_end = rdata_sec["ro"] + rdata_sec["rsz"]

    # 定位 .text 末尾纯零代码洞 & .rdata 末尾纯零只读数据洞
    # 关键：必须从 max(最后一个非零字节+4, sec_start + VirtualSize) 之后开始分配，
    # 严禁侵占区段 VirtualSize 内的末尾 \x00（例如合并在 .rdata 末尾的导入函数名 UnregisterClassA\0 结束符）！
    z = text_end
    while z > text_start and buf[z - 1] == 0:
        z -= 1
    cave_start = (max(z + 4, text_start + text_sec["vsz"]) + 3) & ~3
    cave_free = text_end - cave_start
    if cave_free < 128:
        raise RuntimeError(f".text 末尾代码洞空间不足: {cave_free} 字节")

    zr = rdata_end
    while zr > rdata_start and buf[zr - 1] == 0:
        zr -= 1
    rcave_start = (max(zr + 4, rdata_start + rdata_sec["vsz"]) + 3) & ~3
    rcave_cur = rcave_start

    def alloc_rdata(payload: bytes) -> int | None:
        nonlocal rcave_cur
        if rcave_cur + len(payload) <= rdata_end:
            off = rcave_cur
            buf[off : off + len(payload)] = payload
            rcave_cur = (off + len(payload) + 3) & ~3
            return off
        return None

    # 解析导入表，动态获取目标 API 的 IAT 虚拟地址
    iat_map = {}
    p = rva_to_foff(imp_rva)
    while True:
        oft, _, _, nrva, frva = struct.unpack_from("<IIIII", buf, p)
        if nrva == 0:
            break
        tp = rva_to_foff(oft if oft else frva)
        idx = 0
        while True:
            val = struct.unpack_from("<I", buf, tp + idx * 4)[0]
            if val == 0:
                break
            if not (val & 0x80000000):
                hf = rva_to_foff(val)
                fn = buf[hf + 2 : buf.index(b"\x00", hf + 2)].decode("latin1")
                if fn in ("WideCharToMultiByte", "MultiByteToWideChar", "CreateWindowExA", "SetWindowTextA"):
                    iat_map[fn] = img_base + frva + idx * 4
            idx += 1
        p += 20

    report = {}

    # 1. message.dat -> message.chs
    m_offs = []
    pos = rdata_start
    while True:
        pos = buf.find(b"message.dat\x00", pos, rdata_end)
        if pos == -1:
            break
        buf[pos : pos + 12] = b"message.chs\x00"
        m_offs.append(hex(pos))
        pos += 12
    if not m_offs:
        raise RuntimeError("未在 .rdata 中找到 message.dat 字符串")
    report["message_dat_patched"] = m_offs

    # 2. 动态查找并修补全部 LOGFONTA.lfCharSet = 0x80 -> 0x86
    #    匹配模式 A：静态 LOGFONTA 或 MSVC 32 位合并赋值 `00 00 00 80` 紧邻 `00 00 02 30`（lfQuality=2, lfPitchAndFamily=0x30）
    #    匹配模式 B：单字节赋值 `c6 .. 80` 且附近 24 字节内含 `00 02 30` 或 `lfPitchAndFamily=0x30`
    charset_offs = set()
    for m in re.finditer(rb"\x00\x00\x00\x80.{0,12}\x00\x00[\x00-\x05]\x30", buf):
        off = m.start() + 3
        ctx = buf[max(0, m.start() - 8) : m.end() + 8]
        if b"\x00\x00\x02\x30" in ctx or b"\x14\x00\x00\x00\x80" in ctx:
            charset_offs.add(off)
    # 兼容部分 v05.8 编译器拆分为单字节 mov byte ptr [reg+0x17], 0x80 的情况
    for m in re.finditer(rb"\xc6[\x40-\x47\x80-\x87].{1,5}\x80", buf[text_start:cave_start]):
        off = text_start + m.end() - 1
        ctx = buf[max(text_start, off - 32) : off + 32]
        if (b"\xbc\x02\x00\x00" in ctx or b"\x2c\x01\x00\x00" in ctx or b"\x90\x01\x00\x00" in ctx) and (
            b"\x02\x30" in ctx or b"\x1b\x30" in ctx or b"\x1a\x02" in ctx
        ):
            charset_offs.add(off)
    if not charset_offs:
        raise RuntimeError("未定位到 LOGFONTA.lfCharSet (0x80) 位置")
    for off in sorted(charset_offs):
        buf[off] = 0x86
    report["lfCharSet_patched"] = [hex(x) for x in sorted(charset_offs)]

    # 3. 动态查找并替换全部日文字体名（ＭＳ ゴシック / メイリオ / Meiryo UI）-> SimHei
    font_patched = []
    len_pushes = 0
    font_targets = [
        ("MS Gothic", "ＭＳ ゴシック".encode("cp932")),
        ("Meiryo", "メイリオ".encode("cp932")),
        ("Meiryo UI", b"Meiryo UI"),
    ]
    search_end = data_sec["ro"] + data_sec["rsz"]
    for fname, raw_jp in font_targets:
        pat = raw_jp + b"\x00"
        pos = rdata_start
        while True:
            pos = buf.find(pat, pos, search_end)
            if pos == -1:
                break
            rep = b"SimHei" + b"\x00" * (len(pat) - 6)
            buf[pos : pos + len(pat)] = rep
            font_patched.append(f"{fname}@0x{pos:x}")
            # 如果代码中有 push <old_len>; push <VA> 的 CString 赋值指令，同步更新长度为 6
            if rdata_start <= pos < rdata_end and len(raw_jp) < 128:
                va = foff_to_va(pos)
                old_p = bytes([0x6A, len(raw_jp), 0x68]) + struct.pack("<I", va)
                new_p = bytes([0x6A, 6, 0x68]) + struct.pack("<I", va)
                tp = text_start
                while True:
                    tp = buf.find(old_p, tp, cave_start)
                    if tp == -1:
                        break
                    buf[tp : tp + len(old_p)] = new_p
                    len_pushes += 1
                    tp += len(old_p)
            pos += len(pat)
    report["fonts_patched"] = font_patched
    report["font_len_pushes_updated"] = len_pushes

    # 4. 代码洞注入：
    #    (a) 仅重定向 WideCharToMultiByte (CP_THREAD_ACP=3 -> 932)，不碰 MultiByteToWideChar，
    #        确保中文/日文/全角路径下 Sound.dll 音频加载完全正常！
    #    (b) 重定向 CreateWindowExA / SetWindowTextA，自动修复窗口标题栏乱码
    cur = cave_start

    def redirect_iat_calls(iat_va: int, target_foff: int) -> int:
        target_va = foff_to_va(target_foff)
        cnt = 0
        for op_old, op_new in ((b"\xff\x15", 0xE8), (b"\xff\x25", 0xE9)):
            pat = op_old + struct.pack("<I", iat_va)
            p = text_start
            while True:
                p = buf.find(pat, p, cave_start)
                if p == -1:
                    break
                rel = target_va - (foff_to_va(p) + 5)
                buf[p : p + 6] = bytes([op_new]) + struct.pack("<i", rel) + b"\x90"
                cnt += 1
                p += 6
        return cnt

    # (a) WideCharToMultiByte stub
    #     若存在主角默认姓名（苗字/名前），将其 UTF-16LE 登记表写入 .rdata 数据洞，
    #     让默认姓名改走 CP936(GBK) 避免乱码，同时其余全部字符串维持 CP932(Shift-JIS)。
    iat_wc2mb = iat_map["WideCharToMultiByte"]
    cave_wc2mb = cur
    gbk_exempt_names = []
    for nm in (default_first_name, default_last_name):
        if nm and nm not in gbk_exempt_names:
            try:
                nm.encode("gbk")
                gbk_exempt_names.append(nm)
            except UnicodeEncodeError:
                pass

    stub_wc2mb = None
    if gbk_exempt_names and (cur + 112 <= text_end):
        entries = []
        ok_alloc = True
        for nm in gbk_exempt_names:
            wbytes = nm.encode("utf-16le") + b"\x00\x00"
            off = alloc_rdata(wbytes)
            if off is None:
                ok_alloc = False
                break
            entries.append((foff_to_va(off), len(nm)))
        if ok_alloc and entries:
            tbl_bytes = b"".join(struct.pack("<II", va, ln) for va, ln in entries) + b"\x00" * 8
            tbl_off = alloc_rdata(tbl_bytes)
            if tbl_off is not None:
                cand_stub = _build_wc2mb_stub(iat_wc2mb, foff_to_va(tbl_off))
                if cur + len(cand_stub) <= text_end:
                    stub_wc2mb = cand_stub
                    report["default_names_gbk_fixed"] = gbk_exempt_names

    if stub_wc2mb is None:
        stub_wc2mb = b"\x83\x7c\x24\x04\x03\x75\x08\xc7\x44\x24\x04\xa4\x03\x00\x00\xff\x25" + struct.pack("<I", iat_wc2mb)

    buf[cave_wc2mb : cave_wc2mb + len(stub_wc2mb)] = stub_wc2mb
    cur = (cave_wc2mb + len(stub_wc2mb) + 3) & ~3
    report["wc2mb_sites"] = redirect_iat_calls(iat_wc2mb, cave_wc2mb)

    # (b) 窗口标题修复桩（标题字符串优先放入 .rdata 数据洞以节省 .text 空间）
    jp_prefix4 = jp_title.encode("cp932", errors="ignore")[:4]
    title_gbk = cn_window_title.encode("gbk", errors="replace") + b"\x00"
    if len(jp_prefix4) == 4 and "CreateWindowExA" in iat_map and "SetWindowTextA" in iat_map:
        title_off = alloc_rdata(title_gbk)
        need_text = 72 if title_off is not None else (72 + len(title_gbk))
        if cur + need_text <= text_end:
            cave_cwin = cur; cur = (cur + 33 + 3) & ~3
            cave_stxt = cur; cur = (cur + 33 + 3) & ~3
            if title_off is None:
                title_off = cur
                buf[title_off : title_off + len(title_gbk)] = title_gbk
                cur = (title_off + len(title_gbk) + 3) & ~3
            title_va = foff_to_va(title_off)

            def make_title_stub(arg_disp: int, iat_va: int) -> bytes:
                return (
                    bytes([0x8B, 0x44, 0x24, arg_disp])
                    + b"\x3d\x00\x00\x01\x00"
                    + b"\x72\x10"
                    + b"\x81\x38" + jp_prefix4
                    + b"\x75\x08"
                    + bytes([0xC7, 0x44, 0x24, arg_disp])
                    + struct.pack("<I", title_va)
                    + b"\xff\x25" + struct.pack("<I", iat_va)
                )

            buf[cave_cwin : cave_cwin + 33] = make_title_stub(0x0C, iat_map["CreateWindowExA"])
            buf[cave_stxt : cave_stxt + 33] = make_title_stub(0x08, iat_map["SetWindowTextA"])
            report["cwin_sites"] = redirect_iat_calls(iat_map["CreateWindowExA"], cave_cwin)
            report["stxt_sites"] = redirect_iat_calls(iat_map["SetWindowTextA"], cave_stxt)
            report["window_title"] = cn_window_title

    # 确保扩展写入 .text / .rdata 尾洞后，区段 VirtualSize 覆盖实际写入范围
    used_text_vsz = cur - text_start
    if used_text_vsz > text_sec["vsz"]:
        struct.pack_into("<I", buf, text_sec["hdr_off"] + 8, used_text_vsz)
    used_rdata_vsz = rcave_cur - rdata_start
    if used_rdata_vsz > rdata_sec["vsz"]:
        struct.pack_into("<I", buf, rdata_sec["hdr_off"] + 8, used_rdata_vsz)

    # 5. 动态定位并汉化 .rdata 里的硬编码 UI/弹窗/履历括号字符串
    rdata_ui_cnt = 0
    ui_len_pushes = 0
    for jp_str, zh_str in HARDCODED_UI_STRINGS:
        orig_b = jp_str.encode("cp932")
        new_b = zh_str.encode("gbk")
        if len(new_b) > len(orig_b):
            continue
        pat = b"\x00" + orig_b + b"\x00"
        pos = rdata_start
        while True:
            pos = buf.find(pat, pos, rdata_end)
            if pos == -1:
                break
            foff = pos + 1
            # 避开资源路径上下文（前后 20 字节内含 .alp/.bmp/.scr/.arc/vrm: 时跳过）
            ctx = bytes(buf[max(rdata_start, foff - 20) : min(rdata_end, foff + len(orig_b) + 20)])
            if any(k in ctx for k in (b".alp", b".bmp", b".scr", b".arc", b"vrm:")):
                pos += 1
                continue
            buf[foff : foff + len(orig_b) + 1] = new_b + b"\x00" * (len(orig_b) - len(new_b) + 1)
            rdata_ui_cnt += 1
            if len(orig_b) < 128 and len(new_b) != len(orig_b):
                va = foff_to_va(foff)
                old_p = bytes([0x6A, len(orig_b), 0x68]) + struct.pack("<I", va)
                new_p = bytes([0x6A, len(new_b), 0x68]) + struct.pack("<I", va)
                tp = text_start
                while True:
                    tp = buf.find(old_p, tp, cave_start)
                    if tp == -1:
                        break
                    buf[tp : tp + len(old_p)] = new_p
                    ui_len_pushes += 1
                    tp += len(old_p)
            pos += len(orig_b) + 1
    report["rdata_ui_patched"] = rdata_ui_cnt
    report["rdata_ui_len_pushes"] = ui_len_pushes

    dst_exe.parent.mkdir(parents=True, exist_ok=True)
    dst_exe.write_bytes(bytes(buf))

    # 6. 动态汉化 Win32 .rsrc 菜单与弹窗
    menu_hits, dlg_hits, dlg_cnt = patch_pe_resources(dst_exe)
    report["rsrc_menu_items"] = menu_hits
    report["rsrc_dialog_strings"] = dlg_hits
    report["rsrc_dialogs"] = dlg_cnt
    return report


# ==============================================================================
# 5. 生成双击即用的便携 .bat 脚本 & AI 翻译规范提示词
# ==============================================================================

def get_backup_dir(workdir: Path, cfg: dict | None = None) -> Path:
    if cfg and cfg.get("backup_dir"):
        cand = workdir / cfg["backup_dir"]
        if cand.exists():
            return cand
    for name in ("Original_Backup", "原版备份"):
        cand = workdir / name
        if cand.exists():
            return cand
    return workdir / ("Original_Backup" if (cfg and cfg.get("lang") == "en") else "原版备份")


def write_helper_bats(workdir: Path, game_dir: Path, kit_script: Path, lang: str = "zh", bak_dir_name: str | None = None):
    """生成使用相对路径的便携 .bat 脚本（自动适配独立 KaguyaKit.exe 与源码 .py，以及中/英文模式）。"""
    is_en = (lang == "en")
    bak_name = bak_dir_name or ("Original_Backup" if is_en else "原版备份")
    is_frozen = getattr(sys, "frozen", False)
    runner = Path(sys.executable).resolve() if is_frozen else kit_script.resolve()
    try:
        rel_from_work = os.path.relpath(runner, workdir)
    except ValueError:
        rel_from_work = str(runner)
    try:
        rel_from_bak = os.path.relpath(runner, workdir / bak_name)
    except ValueError:
        rel_from_bak = str(runner)

    def make_cmd(subcmd: str) -> str:
        lang_flag = " --lang en" if is_en else ""
        if is_frozen:
            return f'"%KIT%" --cli {subcmd} "%WORK%"{lang_flag}'
        return f'python "%KIT%" {subcmd} "%WORK%"{lang_flag}'

    res_title = f"Restore Original Game Files ({game_dir.name})" if is_en else f"一键恢复原版文件 ({game_dir.name})"
    imp_title = f"Import TSV and Build Translation Patch ({game_dir.name})" if is_en else f"一键导入 TSV 译文并生成汉化补丁 ({game_dir.name})"
    res_work_name = "Restore_Original.bat" if is_en else "一键恢复原版.bat"
    res_bak_name = "Restore_Original.bat" if is_en else "恢复原版.bat"
    imp_work_name = "Import_TSV_And_Build_Patch.bat" if is_en else "一键导入TSV生成补丁.bat"

    restore_work_bat = (
        "@echo off\n"
        "chcp 65001 >nul\n"
        'set "WORK=%~dp0"\n'
        'if "%WORK:~-1%"=="\\" set "WORK=%WORK:~0,-1%"\n'
        f'set "KIT=%WORK%\\{rel_from_work}"\n'
        f'if not exist "%KIT%" set "KIT={runner}"\n'
        "echo ======================================================\n"
        f"echo   {res_title}\n"
        "echo ======================================================\n"
        "pause\n"
        f"{make_cmd('restore')}\n"
        "pause\n"
    )
    (workdir / res_work_name).write_text(restore_work_bat, encoding="utf-8")

    restore_bak_bat = (
        "@echo off\n"
        "chcp 65001 >nul\n"
        'for %%I in ("%~dp0..") do set "WORK=%%~fI"\n'
        f'set "KIT=%~dp0{rel_from_bak}"\n'
        f'if not exist "%KIT%" set "KIT={runner}"\n'
        "echo ======================================================\n"
        f"echo   {res_title}\n"
        "echo ======================================================\n"
        "pause\n"
        f"{make_cmd('restore')}\n"
        "pause\n"
    )
    (workdir / bak_name / res_bak_name).write_text(restore_bak_bat, encoding="utf-8")

    import_bat = (
        "@echo off\n"
        "chcp 65001 >nul\n"
        'set "WORK=%~dp0"\n'
        'if "%WORK:~-1%"=="\\" set "WORK=%WORK:~0,-1%"\n'
        f'set "KIT=%WORK%\\{rel_from_work}"\n'
        f'if not exist "%KIT%" set "KIT={runner}"\n'
        "echo ======================================================\n"
        f"echo   {imp_title}\n"
        "echo ======================================================\n"
        f"{make_cmd('import')}\n"
        "pause\n"
    )
    (workdir / imp_work_name).write_text(import_bat, encoding="utf-8")
    return imp_work_name, res_work_name


def write_ai_prompt_doc(workdir: Path, cfg: dict, counts: tuple[int, int, int] | None = None, lang: str | None = None):
    """根据当前语言与游戏 params.dat 自动生成中/英文翻译规范与 AI 提示词文档。"""
    is_en = (lang or cfg.get("lang", "zh")) == "en"
    params = cfg.get("params", {})
    fn = params.get("default_first_name") or ("(None)" if is_en else "（无）")
    ln = params.get("default_last_name") or ("(None)" if is_en else "（无）")
    title = params.get("title") or cfg.get("safe_name", "")
    maker = params.get("maker") or "Atelier Kaguya"

    if is_en:
        count_line = ""
        if counts:
            n_cnt, s_cnt, m_cnt = counts
            count_line = f"- **Entries**: {n_cnt} names / {s_cnt} choices / {m_cnt} dialogues (Total: {n_cnt + s_cnt + m_cnt:,})\n"
        doc = (
            f"# {cfg.get('safe_name', title)} — Translation Guide & AI Prompt\n\n"
            f"> Auto-generated by KaguyaKit. Share this prompt with your AI Agent (via MCP or file editing) to keep formatting consistent.\n\n"
            f"## 1. Game Metadata\n"
            f"- **Original Title**: {title}\n"
            f"- **Developer**: {maker}\n"
            f"- **Default Protagonist Name**: Last `{ln}` / First `{fn}`\n"
            f"{count_line}"
            f"- **Main TSV File**: `{cfg.get('tsv_file', 'Dialogue_JP_TR.tsv')}`\n\n"
            f"## 2. Prompt Template for AI Agents\n\n"
            f"```text\n"
            f"You are translating the Japanese visual novel \"{title}\". Follow these rules strictly:\n"
            f"1. The TSV file is tab-separated with 3 columns: ID, Original_JP, Translation.\n"
            f"2. Never modify column 1 (ID) or column 2 (Original_JP), never add/remove rows, and never insert raw Tabs or raw newlines.\n"
            f"3. Put natural, fluent translated text inside the 【】 brackets in column 3 (e.g. 【Hello.\\n】).\n"
            f"4. Preserve escaped line breaks \\n properly (especially trailing \\n when present in the original text); keep each entry to at most 3 lines (4+ lines will overflow the textbox).\n"
            f"5. Preserve placeholders {{FN}} (protagonist first name, default: {fn}) and {{LN}} (last name, default: {ln}) verbatim.\n"
            f"6. Use standard ASCII or GBK-compatible punctuation so the game engine renders every character cleanly.\n"
            f"7. Keep character names, pronouns, and tone consistent throughout the story.\n"
            f"```\n"
        )
        out_name = "AI_Translation_Prompt.md"
    else:
        count_line = ""
        if counts:
            n_cnt, s_cnt, m_cnt = counts
            count_line = f"- **文本规模**：角色名 {n_cnt} 条 / 选项 {s_cnt} 条 / 正文 {m_cnt} 条（共 {n_cnt + s_cnt + m_cnt:,} 条）\n"
        doc = (
            f"# {cfg.get('safe_name', title)} — 翻译规范与 AI 协作提示词\n\n"
            f"> 本文件由 KaguyaKit 自动生成。使用 AI 客户端或 MCP 翻译时，直接把下方提示词交给 AI 即可。\n\n"
            f"## 一、当前游戏信息\n"
            f"- **游戏原名**：{title}\n"
            f"- **制作社**：{maker}\n"
            f"- **主角默认姓名**：姓 `{ln}` / 名 `{fn}`\n"
            f"{count_line}"
            f"- **主对白文件**：`{cfg.get('tsv_file', '游戏对白_日中对照.tsv')}`\n\n"
            f"## 二、可直接复制给 AI / 子智能体的提示词\n\n"
            f"```text\n"
            f"你正在协助汉化日语视觉小说《{title}》。请严格按以下规则翻译给定的 TSV 文件：\n"
            f"1. 文件采用制表符（Tab）分隔，共 3 列：编号、日文原文、中文译文。\n"
            f"2. 严禁修改第 1 列（编号）和第 2 列（日文原文），严禁增删行数，严禁在译文中插入真实的 Tab 或真实换行。\n"
            f"3. 将自然流畅的简体中文译文填入第 3 列的【】括号内部（例如：【你好。\\n】）。\n"
            f"4. 若原文包含换行转义符 \\n，译文也须合理保留 \\n（尤其原文末尾有 \\n 时，译文末尾也保留 \\n）；每条对白最多 3 行（达到 4 行及以上会超出文本框），单行尽量不超过 34 个汉字。\n"
            f"5. 占位符 {{FN}} 代表主角名字（默认：{fn}），{{LN}} 代表主角姓氏（默认：{ln}），必须原样保留占位符，绝不可删改或翻成中文。\n"
            f"6. 游戏采用 GBK 编码显示，请使用常见简体中文标点（如“”……——～·☆），避免使用生僻颜文字或无法用 GBK 编码的冷门符号。\n"
            f"7. 人名、称呼与语气保持前后统一；对话自然贴合角色性格，不生硬机翻。\n"
            f"```\n"
        )
        out_name = "AI翻译提示词.md"
    (workdir / out_name).write_text(doc, encoding="utf-8")
    return out_name


# ==============================================================================
# 6. 六大子命令：init / check / split / merge / import / restore
# ==============================================================================

def _pick_game_dir(raw_arg: str | None) -> Path:
    if raw_arg and raw_arg.strip() and raw_arg.strip().lower() != "@auto":
        return find_game_root(Path(raw_arg.strip().strip('"')))
    games = discover_games()
    if len(games) == 1:
        return games[0]
    if len(games) > 1:
        if sys.stdin.isatty():
            print("检测到以下竹子社游戏目录，请输入编号选择：")
            for idx, g in enumerate(games, 1):
                mark = " [已有工程]" if (g.parent / f"{g.name}_汉化工程" / "project_config.json").exists() else ""
                print(f"  [{idx}] {g.name}{mark}")
            ans = input("请选择编号: ").strip()
            if ans.isdigit() and 1 <= int(ans) <= len(games):
                return games[int(ans) - 1]
            raise ValueError(f"无效选择: {ans}")
        return games[0]
    raise FileNotFoundError(f"在 {KIT_DIR.parent} 下未自动扫描到含 message.dat + params.dat 的游戏目录，请传入路径。")


def cmd_init(args):
    lang = getattr(args, "lang", None) or load_prefs().get("lang", "zh")
    is_en = (lang == "en")
    game_dir = _pick_game_dir(args.game_dir)
    params = parse_params_dat(game_dir / "params.dat")
    safe_name = re.sub(r'[\\/:*?"<>|]+', "_", args.name or game_dir.name).strip()
    proj_suffix = "_L10n_Project" if is_en else "_汉化工程"
    bak_name = "Original_Backup" if is_en else "原版备份"
    tsv_name = "Dialogue_JP_TR.tsv" if is_en else "游戏对白_日中对照.tsv"
    author_val = args.author or ("Translated" if is_en else "汉化版")

    workdir = Path(args.workdir).resolve() if args.workdir else (game_dir.parent / f"{safe_name}{proj_suffix}")
    bak_dir = workdir / bak_name
    bak_dir.mkdir(parents=True, exist_ok=True)

    print("============================================================")
    if is_en:
        print(f"  KaguyaKit Project Init: {params['title']} ({params['version']})")
        print("============================================================")
        print(f"  Game Dir    : {game_dir}")
        print(f"  Project Dir : {workdir}")
        print(f"  Resolution  : {params['width']}x{params['height']} | Maker: {params['maker']}")
        print(f"  Protagonist : {params['default_last_name']} {params['default_first_name']}")
        print("\n[1/4] Backing up original files and generating SHA-256 manifest...")
    else:
        print(f"  KaguyaKit 工程初始化：{params['title']} ({params['version']})")
        print("============================================================")
        print(f"  游戏目录  : {game_dir}")
        print(f"  工程目录  : {workdir}")
        print(f"  分辨率    : {params['width']}x{params['height']} | 制作社: {params['maker']}")
        print(f"  默认主角名: {params['default_last_name']} {params['default_first_name']}")
        print("\n[1/4] 备份原版核心文件并生成校验清单...")

    manifest_lines = []
    backed_files = []
    for rel in BACKUP_REL_FILES:
        src = game_dir / rel
        if not src.exists():
            print(f"  [Skip] Missing {rel}" if is_en else f"  [跳过] 未找到 {rel}")
            continue
        dst = bak_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists():
            shutil.copy2(src, dst)
            print(f"  [Backup] {rel} ({dst.stat().st_size:,} bytes)" if is_en else f"  [备份] {rel} ({dst.stat().st_size:,} 字节)")
        else:
            print(f"  [Kept] Existing backup {rel}" if is_en else f"  [已有] 保留既有原版备份 {rel}")
        h = sha256_file(dst)
        manifest_lines.append(f"{rel} | SHA256={h}")
        backed_files.append(rel)
    (bak_dir / "sha256_manifest.txt").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    print("\n[2/4] Exporting all text to TSV and verifying 100% lossless round-trip..." if is_en else "\n[2/4] 导出全量文本至单文件 TSV 并执行无损回环校验...")
    orig_msg = bak_dir / "message.dat"
    parsed = parse_message_dat(orig_msg)
    tsv_path = workdir / tsv_name
    counts = (len(parsed["names_txt"]), len(parsed["sels_txt"]), len(parsed["msgs_txt"]))
    if tsv_path.exists() and not args.force_tsv:
        print(f"  [Kept] Existing {tsv_path.name} preserved" if is_en else f"  [保留] 检测到已有 {tsv_path.name}，跳过覆盖（如需重新导出请加 --force-tsv）")
    else:
        export_tsv(parsed, tsv_path, lang=lang)
        _, rows = read_tsv(tsv_path)
        rt_trans = {r["id"]: unescape_tsv(r["jp"]) for r in rows}
        rebuilt, _ = build_message_binary(parsed, rt_trans, encoding="cp932")
        if rebuilt != orig_msg.read_bytes():
            raise RuntimeError("TSV lossless round-trip verification failed!" if is_en else "TSV 无损回环校验失败！请检查 message.dat 格式。")
        if is_en:
            print(f"  [Exported] {tsv_path}")
            print(f"  [Counts]   Names={counts[0]}, Choices={counts[1]}, Lines={counts[2]}, Total={len(rows)}")
            print(f"  [Verified] 100% byte-exact round-trip (SHA256={sha256_file(orig_msg)[:16]}...)")
        else:
            print(f"  [导出成功] {tsv_path}")
            print(f"  [条目统计] 角色名={counts[0]}, 选项={counts[1]}, 正文={counts[2]}, 总计={len(rows)}")
            print(f"  [无损校验] 100% 逐字节回环一致 (SHA256={sha256_file(orig_msg)[:16]}...)")

    print("\n[3/4] Patching Start.exe -> Start_chs.exe (locale-free)..." if is_en else "\n[3/4] 动态扫描并生成免转区中文主程序 Start_chs.exe...")
    cn_title = args.title or f"{safe_name} {author_val}"
    orig_exe = bak_dir / "Start.exe"
    chs_exe = workdir / "Start_chs.exe"
    if orig_exe.exists():
        exe_report = patch_start_exe_dynamic(
            orig_exe,
            chs_exe,
            params["title"],
            cn_title,
            default_first_name=params.get("default_first_name", ""),
            default_last_name=params.get("default_last_name", ""),
        )
        fix_env_ini_default_name(game_dir, params.get("default_first_name", ""), params.get("default_last_name", ""))
        if is_en:
            print(f"  [Patched] {chs_exe} ({chs_exe.stat().st_size:,} bytes)")
            print(f"    - message.dat -> message.chs : {exe_report['message_dat_patched']}")
            print(f"    - LOGFONTA charset 0x80->0x86: {exe_report['lfCharSet_patched']}")
            print(f"    - Font -> SimHei             : {exe_report['fonts_patched']}")
            print(f"    - WideCharToMultiByte hook   : {exe_report['wc2mb_sites']} sites")
            if "window_title" in exe_report:
                print(f"    - Window title               : {exe_report['window_title']!r}")
        else:
            print(f"  [修补完成] {chs_exe} ({chs_exe.stat().st_size:,} 字节)")
            print(f"    - message.dat -> message.chs : {exe_report['message_dat_patched']}")
            print(f"    - LOGFONTA 字符集 0x80->0x86 : {exe_report['lfCharSet_patched']}")
            print(f"    - 日文字体 -> SimHei         : {exe_report['fonts_patched']} (长度压栈同步 {exe_report['font_len_pushes_updated']} 处)")
            print(f"    - WideCharToMultiByte 重定向 : {exe_report['wc2mb_sites']} 处（保留 MultiByteToWideChar 以支持中文/日文路径音频）")
            if "window_title" in exe_report:
                print(f"    - 窗口标题修复               : {exe_report['window_title']!r} (CreateWindowExA={exe_report['cwin_sites']}, SetWindowTextA={exe_report['stxt_sites']})")
            print(f"    - .rdata 硬编码提示汉化      : {exe_report['rdata_ui_patched']} 处")
            print(f"    - Win32 资源菜单/弹窗汉化    : 菜单 {exe_report['rsrc_menu_items']} 项 + {exe_report['rsrc_dialogs']} 个弹窗共 {exe_report['rsrc_dialog_strings']} 条")
    else:
        print("  [Warning] Original Start.exe not found; skipped Start_chs.exe." if is_en else "  [警告] 未在游戏目录中找到原版 Start.exe，已跳过生成 Start_chs.exe。")

    print("\n[4/4] Writing project config, helper scripts, and AI prompt..." if is_en else "\n[4/4] 写入便携工程配置、一键脚本与 AI 翻译规范...")
    try:
        game_dir_rel = os.path.relpath(game_dir, workdir)
    except ValueError:
        game_dir_rel = ""
    cfg = {
        "lang": lang,
        "backup_dir": bak_name,
        "game_dir": str(game_dir),
        "game_dir_rel": game_dir_rel,
        "safe_name": safe_name,
        "author": author_val,
        "cn_window_title": cn_title,
        "params": params,
        "backed_files": backed_files,
        "tsv_file": tsv_path.name,
    }
    (workdir / "project_config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    imp_bat_name, res_bat_name = write_helper_bats(workdir, game_dir, Path(__file__).resolve(), lang=lang, bak_dir_name=bak_name)
    prompt_name = write_ai_prompt_doc(workdir, cfg, counts=counts, lang=lang)
    save_state(workdir, author_val)
    if is_en:
        print(f"  [Created] {workdir / imp_bat_name}")
        print(f"  [Created] {workdir / res_bat_name}")
        print(f"  [Created] {workdir / prompt_name}")
        print("\nInitialization complete! You can now edit translations directly in the table or connect an AI Agent via MCP.")
    else:
        print(f"  [已生成] {workdir / imp_bat_name}（便携相对路径）")
        print(f"  [已生成] {workdir / res_bat_name}（便携相对路径）")
        print(f"  [已生成] {workdir / prompt_name}")
        print("\n全部初始化完成！现在可以直接在表格中翻译，或通过 MCP 连接 AI 自动翻译。")
    return workdir


def cmd_check(args):
    workdir = resolve_workdir(args.workdir)
    save_state(workdir)
    cfg = json.loads((workdir / "project_config.json").read_text(encoding="utf-8"))
    tsv_path = workdir / cfg["tsv_file"]
    trans, rows = read_tsv(tsv_path)
    limit = getattr(args, "limit", 10) or 10

    total = len(rows)
    filled = len(trans)
    empty = total - filled
    bad_cols = [r for r in rows if r["cols"] != 3]
    bad_brackets = [
        r for r in rows
        if r["cn_raw"] and not (r["cn_raw"].startswith("【") and r["cn_raw"].endswith("】"))
    ]
    missing_nl = [r for r in rows if r["id"].startswith("MSG_") and r["cn"] and r["jp"].endswith("\\n") and not r["cn"].endswith("\\n")]
    rules = load_prefs().get("warn_rules", DEFAULT_WARN_RULES)
    max_chars = rules["max_chars_per_line"]
    max_lines = rules["max_lines"]
    fn_def = cfg["params"]["default_first_name"]
    ln_def = cfg["params"]["default_last_name"]
    missing_ph = [
        r for r in rows
        if r["cn"] and (
            (rules["check_missing_fn"] and "{FN}" in r["jp"] and "{FN}" not in r["cn"])
            or (rules["check_missing_ln"] and "{LN}" in r["jp"] and "{LN}" not in r["cn"])
        )
    ]
    long_lines = []
    too_many_lines = []
    total_overflows = []
    non_gbk = Counter()
    unmapped = Counter()
    unmapped_hits = []

    for r in rows:
        if not r["cn"]:
            continue
        txt = unescape_tsv(r["cn"]).replace("{FN}", fn_def).replace("{LN}", ln_def)
        trimmed = txt[:-1] if txt.endswith("\n") else txt
        lines = trimmed.split("\n")
        if rules["check_max_lines"] and len(lines) > max_lines:
            too_many_lines.append((r["line"], r["id"], len(lines), r["cn"][:44]))
        if rules["check_max_chars"]:
            for seg in lines:
                if len(seg) > max_chars:
                    long_lines.append((r["line"], r["id"], len(seg), seg[:40]))
                    break
        if rules["check_total_overflow"]:
            _, can_fit, tot_len, cap = reflow_tsv_text(r["cn"], fn_def, ln_def, max_chars, max_lines)
            if not can_fit:
                total_overflows.append((r["line"], r["id"], tot_len, cap, r["cn"][:40]))
        if rules["check_non_gbk"]:
            bad_chs = []
            for ch in txt:
                try:
                    ch.encode("gbk")
                except UnicodeEncodeError:
                    if ch in GBK_FALLBACK_MAP:
                        non_gbk[f"{ch}->{GBK_FALLBACK_MAP[ch]}"] += 1
                    else:
                        unmapped[ch] += 1
                        if ch not in bad_chs:
                            bad_chs.append(ch)
            if bad_chs:
                unmapped_hits.append((r["line"], r["id"], "".join(bad_chs), r["cn"][:36]))

    print(f"=== TSV 质量体检报告：{cfg['safe_name']} ({tsv_path.name}) ===")
    print(f"  翻译进度      : {filled:,} / {total:,} ({filled / max(1, total) * 100:.2f}%) | 留空未翻: {empty:,}")
    print(f"  列数异常行    : {len(bad_cols)}")
    print(f"  括号格式异常  : {len(bad_brackets)}")
    print(f"  缺末尾 \\n 行  : {len(missing_nl)}（导入时会自动补齐）")
    print(f"  漏占位符行    : {len(missing_ph)}（{{FN}}/{{LN}}）")
    print(f"  行数超限(>{max_lines}行): {len(too_many_lines)}")
    print(f"  超长行(>{max_chars}字) : {len(long_lines)}")
    print(f"  容量超限(>{max_lines*max_chars}字): {len(total_overflows)}")
    print(f"  自动兼容映射  : {dict(non_gbk) if non_gbk else '无'}")
    print(f"  未知缺字(?风险): {dict(unmapped) if unmapped else '0 个（安全！）'}")

    def show_locs(title: str, items: list[tuple[int, str, str]]):
        if not items:
            return
        print(f"\n  [{title}]：")
        for lno, tid, msg in items[:limit]:
            print(f"    第 {lno} 行  [{tid}] {msg}")
        if len(items) > limit:
            print(f"    ... 还有 {len(items) - limit} 条未展开（可加 --limit 50 查看更多）")

    show_locs("列数异常", [(r["line"], r["id"], f"当前为 {r['cols']} 列（应为 3 列，检查是否误打 Tab）") for r in bad_cols])
    show_locs("括号未成对包裹", [(r["line"], r["id"], f"译文应放在【】内：{r['cn_raw'][:36]}") for r in bad_brackets])
    show_locs("漏占位符 {FN}/{LN}", [(r["line"], r["id"], f"原文含占位符但译文丢失：{r['cn'][:36]}") for r in missing_ph])
    show_locs("GBK 缺字（会变成 ?）", [(lno, tid, f"无法编码字符「{chs}」-> {snip}") for lno, tid, chs, snip in unmapped_hits])
    show_locs(f"行数超限(>{max_lines}行)", [(lno, tid, f"{ln}行 -> {snip}") for lno, tid, ln, snip in too_many_lines])
    show_locs(f"超长行(>{max_chars}字)", [(lno, tid, f"{ln}字 -> {snip}") for lno, tid, ln, snip in long_lines])
    show_locs("容量超限（请修改单行字符上限）", [(lno, tid, f"共{tl}字>{cap}字 -> {snip}") for lno, tid, tl, cap, snip in total_overflows])

    if not bad_cols and not bad_brackets and not missing_ph and not unmapped_hits and not too_many_lines and not long_lines and not total_overflows:
        print("\n  体检通过：未发现会破坏格式或导致乱码的严重问题！")


def cmd_split(args):
    workdir = resolve_workdir(args.workdir)
    save_state(workdir)
    cfg = json.loads((workdir / "project_config.json").read_text(encoding="utf-8"))
    tsv_path = workdir / cfg["tsv_file"]
    chunk_size = max(100, int(args.lines))
    split_dir = workdir / "TSV分片"

    # 若已有分片且里面已写入译文，防止未加 --force 时误覆盖
    if split_dir.exists() and not args.force:
        existing_parts = sorted(split_dir.glob("part_*.tsv"))
        if existing_parts:
            filled_in_parts = 0
            for pf in existing_parts:
                t, _ = read_tsv(pf)
                filled_in_parts += len(t)
            if filled_in_parts > 0:
                print(f"[保护提示] {split_dir} 内已有 {len(existing_parts)} 个分片（含 {filled_in_parts:,} 条译文）。")
                print("  为防止覆盖已有译文，已跳过重新切分；请先执行 merge 合并回总表，或加 --force 强制覆盖。")
                return

    with open(tsv_path, "r", encoding="utf-8-sig") as f:
        lines = [ln.rstrip("\r\n") for ln in f if ln.rstrip("\r\n")]
    if not lines:
        raise ValueError(f"TSV 文件为空: {tsv_path}")
    header = lines[0]
    body = lines[1:]

    split_dir.mkdir(parents=True, exist_ok=True)
    for old in split_dir.glob("part_*.tsv"):
        old.unlink()

    manifest_parts = []
    num_parts = (len(body) + chunk_size - 1) // chunk_size
    for idx in range(num_parts):
        st = idx * chunk_size
        ed = min(len(body), st + chunk_size)
        chunk = body[st:ed]
        pname = f"part_{idx + 1:03d}.tsv"
        ppath = split_dir / pname
        with open(ppath, "w", encoding="utf-8-sig", newline="\n") as out:
            out.write(header + "\n")
            for row in chunk:
                out.write(row + "\n")
        first_id = chunk[0].split("\t", 1)[0]
        last_id = chunk[-1].split("\t", 1)[0]
        manifest_parts.append({
            "file": pname,
            "count": len(chunk),
            "start_row": st + 2,
            "end_row": ed + 1,
            "first_id": first_id,
            "last_id": last_id,
        })

    manifest = {
        "source_tsv": tsv_path.name,
        "total_rows": len(body),
        "chunk_size": chunk_size,
        "parts": manifest_parts,
    }
    (split_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # 若工程还没有 AI 翻译提示词，顺手生成一份
    if not (workdir / "AI翻译提示词.md").exists():
        write_ai_prompt_doc(workdir, cfg)

    print(f"=== TSV 切分完成：{cfg['safe_name']} ===")
    print(f"  总计条目 : {len(body):,} 条")
    print(f"  分片大小 : 每份 {chunk_size:,} 条，共生成 {num_parts} 份")
    print(f"  输出目录 : {split_dir}")
    print(f"  提示词   : {workdir / 'AI翻译提示词.md'}")
    print("  翻完后点击「合并 TSV」（或运行 kaguya_kit.py merge）即可无损合回总表。")


def cmd_merge(args):
    workdir = resolve_workdir(args.workdir)
    save_state(workdir)
    cfg = json.loads((workdir / "project_config.json").read_text(encoding="utf-8"))
    tsv_path = workdir / cfg["tsv_file"]
    split_dir = workdir / "TSV分片"
    parts = sorted(split_dir.glob("part_*.tsv"))
    if not parts:
        raise FileNotFoundError(f"未在 {split_dir} 中找到 part_*.tsv 分片文件，请先执行切分（split）。")

    # 读入所有分片译文（按编号映射，记录重复与异常）
    part_map = {}
    dup_ids = []
    part_bad_cols = []
    for pf in parts:
        _, prows = read_tsv(pf)
        for r in prows:
            if r["cols"] != 3:
                part_bad_cols.append((pf, r["line"], r["id"], r["cols"]))
            tid = r["id"]
            if tid in part_map:
                dup_ids.append((pf.name, tid))
            part_map[tid] = r["cn_raw"]

    # 读入主 TSV 并逐行回填
    with open(tsv_path, "r", encoding="utf-8-sig") as f:
        master_lines = [ln.rstrip("\r\n") for ln in f if ln.rstrip("\r\n")]
    header = master_lines[0]
    out_lines = [header]

    updated = 0
    kept_master = 0
    filled_total = 0
    missing_ids = 0
    overwrite_empty = getattr(args, "overwrite_empty", False)

    for raw in master_lines[1:]:
        cols = raw.split("\t")
        tid = cols[0].strip()
        jp = cols[1] if len(cols) >= 2 else ""
        old_cn_raw = "\t".join(cols[2:]).strip() if len(cols) >= 3 else "【】"
        old_inner = old_cn_raw[1:-1] if (old_cn_raw.startswith("【") and old_cn_raw.endswith("】")) else old_cn_raw

        if tid in part_map:
            new_cn_raw = part_map[tid]
            new_inner = new_cn_raw[1:-1] if (new_cn_raw.startswith("【") and new_cn_raw.endswith("】")) else new_cn_raw
            if new_inner != "":
                final_raw = new_cn_raw if (new_cn_raw.startswith("【") and new_cn_raw.endswith("】")) else f"【{new_cn_raw}】"
                if final_raw != old_cn_raw:
                    updated += 1
            elif overwrite_empty:
                final_raw = "【】"
            else:
                final_raw = old_cn_raw or "【】"
                if old_inner != "":
                    kept_master += 1
        else:
            missing_ids += 1
            final_raw = old_cn_raw or "【】"

        final_inner = final_raw[1:-1] if (final_raw.startswith("【") and final_raw.endswith("】")) else final_raw
        if final_inner != "":
            filled_total += 1
        out_lines.append(f"{tid}\t{jp}\t{final_raw}")

    # 合并前先保存安全备份
    bak_tsv = workdir / "游戏对白_日中对照.合并前备份.tsv"
    shutil.copy2(tsv_path, bak_tsv)
    with open(tsv_path, "w", encoding="utf-8-sig", newline="\n") as f:
        for ln in out_lines:
            f.write(ln + "\n")

    total = len(master_lines) - 1
    print(f"=== TSV 分片合并完成：{cfg['safe_name']} ===")
    print(f"  合并分片数 : {len(parts)} 份（合并前总表已备份至 {bak_tsv.name}）")
    print(f"  更新译文行 : {updated:,} 条 | 保留原总表已有译文: {kept_master:,} 条")
    print(f"  当前总进度 : {filled_total:,} / {total:,} ({filled_total / max(1, total) * 100:.2f}%)")
    if missing_ids:
        print(f"  [提示] 有 {missing_ids} 个总表编号未出现在分片中，已原样保留。")
    if dup_ids:
        print(f"  [警告] 分片中检测到 {len(dup_ids)} 处重复编号：{dup_ids[:5]}")
    if part_bad_cols:
        print(f"  [警告] 分片中检测到 {len(part_bad_cols)} 行列数异常，请检查：")
        for pf, lno, tid, c in part_bad_cols[:5]:
            print(f"    {pf}:{lno}  [{tid}] 当前 {c} 列")


def cmd_import(args):
    workdir = resolve_workdir(args.workdir)
    save_state(workdir)
    cfg = json.loads((workdir / "project_config.json").read_text(encoding="utf-8"))
    lang = getattr(args, "lang", None) or cfg.get("lang") or load_prefs().get("lang", "zh")
    is_en = (lang == "en")
    game_dir = resolve_game_dir(workdir, cfg)
    bak_dir = get_backup_dir(workdir, cfg)
    tsv_path = workdir / cfg["tsv_file"]
    safe_name = cfg["safe_name"]
    patch_dir = workdir / (f"{safe_name}_Translation_Patch" if is_en else f"{safe_name}_简体中文汉化补丁")
    zip_path = workdir / (f"{safe_name}_Translation_Patch.zip" if is_en else f"{safe_name}_简体中文汉化补丁.zip")
    patch_dir.mkdir(parents=True, exist_ok=True)

    # 顺手升级旧工程配置，补齐便携相对路径与便携 .bat / 提示词
    if "game_dir_rel" not in cfg and game_dir.exists():
        try:
            cfg["game_dir_rel"] = os.path.relpath(game_dir, workdir)
            (workdir / "project_config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            write_helper_bats(workdir, game_dir, Path(__file__).resolve(), lang=lang, bak_dir_name=bak_dir.name)
        except Exception:
            pass
    prompt_file = "AI_Translation_Prompt.md" if is_en else "AI翻译提示词.md"
    if not (workdir / prompt_file).exists():
        write_ai_prompt_doc(workdir, cfg, lang=lang)

    print(f"=== Building Translation Patch: {safe_name} ===" if is_en else f"=== 导入 TSV 并打包补丁：{safe_name} ===")
    parsed = parse_message_dat(bak_dir / "message.dat")
    trans, rows = read_tsv(tsv_path)
    out_bytes, stats = build_message_binary(
        parsed,
        trans,
        encoding="gbk",
        default_fn=cfg["params"]["default_first_name"],
        default_ln=cfg["params"]["default_last_name"],
    )
    chs_path = patch_dir / "message.chs"
    chs_path.write_bytes(out_bytes)

    chk = parse_message_dat(chs_path)
    assert len(chk["names_raw"]) == len(parsed["names_raw"])
    assert len(chk["sels_raw"]) == len(parsed["sels_raw"])
    assert len(chk["msgs_raw"]) == len(parsed["msgs_raw"])
    assert len(chk["trailing"]) == len(parsed["trailing"])
    if is_en:
        print(f"  [Script Packed] {chs_path} ({len(out_bytes):,} bytes)")
        print(f"    Applied={stats['applied']:,} | Original kept={stats['kept_orig']:,} | Fallback '?'={stats['unknown_q']} | Mapped={dict(stats['mapped'])}")
    else:
        print(f"  [剧本封包成功] {chs_path} ({len(out_bytes):,} 字节)")
        print(f"    应用译文={stats['applied']:,} | 留空保留原文={stats['kept_orig']:,} | 无法编码替问号={stats['unknown_q']} | 兼容替换={dict(stats['mapped'])}")

    chs_exe_src = workdir / "Start_chs.exe"
    orig_exe = bak_dir / "Start.exe"
    if orig_exe.exists():
        params_cfg = cfg.get("params", {})
        patch_start_exe_dynamic(
            orig_exe,
            chs_exe_src,
            params_cfg.get("title", ""),
            cfg.get("cn_window_title", safe_name),
            default_first_name=params_cfg.get("default_first_name", ""),
            default_last_name=params_cfg.get("default_last_name", ""),
        )
    pack_files = ["message.chs"]
    if chs_exe_src.exists():
        shutil.copy2(chs_exe_src, patch_dir / "Start_chs.exe")
        pack_files.insert(0, "Start_chs.exe")

    ui_vrm = workdir / "ui_patch" / "vrm.arc"
    if ui_vrm.exists():
        shutil.copy2(ui_vrm, patch_dir / "vrm.arc")
        pack_files.append("vrm.arc")

    if is_en:
        readme = patch_dir / "Patch_README.txt"
        readme.write_text(
            f"==================================================\n"
            f"  {cfg['cn_window_title']} Translation Patch\n"
            f"==================================================\n\n"
            f"[How to Install & Play]\n"
            f"1. Copy all files in this folder into the game root folder (next to Start.exe).\n"
            f"2. Launch [Start_chs.exe] directly (do NOT use Locale Emulator on Start_chs.exe).\n\n"
            f"[Notes]\n"
            f"- Original Start.exe and message.dat are never overwritten.\n"
            f"- Built with KaguyaKit.\n",
            encoding="utf-8",
        )
    else:
        readme = patch_dir / "汉化补丁使用说明.txt"
        readme.write_text(
            f"==================================================\n"
            f"  {cfg['cn_window_title']} 简体中文汉化补丁\n"
            f"==================================================\n\n"
            f"【安装与启动】\n"
            f"1. 将本文件夹内的全部文件复制到游戏根目录（与原版 Start.exe 同级）。\n"
            f"2. 在简体中文版 Windows 下，直接双击【Start_chs.exe】运行即可！\n"
            f"   （请勿使用 Locale Emulator 转区启动 Start_chs.exe，否则会乱码。）\n\n"
            f"【说明】\n"
            f"- 原版 Start.exe 与 message.dat 均不会被覆盖。\n"
            f"- 由 KaguyaKit 通用工作台自动构建。\n",
            encoding="utf-8",
        )
    pack_files.append(readme.name)

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for fn in pack_files:
            zf.write(patch_dir / fn, arcname=f"{patch_dir.name}/{fn}")
    print(f"  [Patch Archive] {zip_path} ({zip_path.stat().st_size:,} bytes)" if is_en else f"  [补丁压缩包]   {zip_path} ({zip_path.stat().st_size:,} 字节)")

    if not args.no_deploy and game_dir.exists():
        for fn in ("Start_chs.exe", "message.chs", "vrm.arc"):
            if fn in pack_files:
                shutil.copy2(patch_dir / fn, game_dir / fn)
                print(f"  [Deployed]      {game_dir / fn}" if is_en else f"  [已部署至游戏] {game_dir / fn}")
        params_cfg = cfg.get("params", {})
        if fix_env_ini_default_name(game_dir, params_cfg.get("default_first_name", ""), params_cfg.get("default_last_name", "")):
            print("  [Fixed Save]    Updated cached default protagonist name in Save/env.ini" if is_en else "  [已修复存档名] 已自动将 Save/env.ini 缓存的默认主角姓名转为 GBK")


def cmd_restore(args):
    workdir = resolve_workdir(args.workdir)
    save_state(workdir)
    cfg = json.loads((workdir / "project_config.json").read_text(encoding="utf-8"))
    lang = getattr(args, "lang", None) or cfg.get("lang") or load_prefs().get("lang", "zh")
    is_en = (lang == "en")
    game_dir = resolve_game_dir(workdir, cfg)
    bak_dir = get_backup_dir(workdir, cfg)

    print(f"=== Restoring Original Game Files: {game_dir} ===" if is_en else f"=== 正在复原游戏目录为日文原版：{game_dir} ===")
    for rel in cfg.get("backed_files", BACKUP_REL_FILES):
        src = bak_dir / rel
        if src.exists():
            dst = game_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            h1, h2 = sha256_file(src), sha256_file(dst)
            assert h1 == h2, f"SHA256 mismatch: {rel}"
            print(f"  [Restored] {rel:<18s} SHA256={h2[:16]}..." if is_en else f"  [已恢复] {rel:<18s} SHA256={h2[:16]}...")
    for extra in ("Start_chs.exe", "message.chs"):
        ep = game_dir / extra
        if ep.exists():
            ep.unlink()
            print(f"  [Removed]  {extra}" if is_en else f"  [已清理] {extra}")
    print("Restore complete! All original files verified via SHA-256." if is_en else "复原完成，全部原版文件 SHA-256 校验通过！")


def main():
    ap = argparse.ArgumentParser(description="KaguyaKit — Atelier Kaguya 零 AI 通用汉化脚手架")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="初始化工程：备份原版 + 导出 TSV + 生成免转区 Start_chs.exe + 提示词")
    p_init.add_argument("game_dir", nargs="?", default=None, help="游戏根目录路径（省略时自动扫描同级目录）")
    p_init.add_argument("--workdir", default=None, help="可选：自定义汉化工程输出目录")
    p_init.add_argument("--name", default=None, help="可选：自定义工程简称")
    p_init.add_argument("--author", default=None, help="窗口标题后缀/汉化署名")
    p_init.add_argument("--title", default=None, help="可选：完整自定义窗口标题")
    p_init.add_argument("--lang", choices=["zh", "en"], default=None, help="输出语言（zh/en）")
    p_init.add_argument("--force-tsv", action="store_true", help="强制重新导出并覆盖已有 TSV")

    p_chk = sub.add_parser("check", help="检查 TSV 翻译进度、格式、占位符与 GBK 兼容性（支持行号跳转）")
    p_chk.add_argument("workdir", nargs="?", default=None, help="汉化工程目录路径（省略时自动选用当前工程）")
    p_chk.add_argument("--limit", type=int, default=10, help="每类问题最多显示条数（默认 10）")

    p_spl = sub.add_parser("split", help="将大 TSV 切分为若干小分片，便于多智能体或多人并行翻译")
    p_spl.add_argument("workdir", nargs="?", default=None, help="汉化工程目录路径（省略时自动选用当前工程）")
    p_spl.add_argument("--lines", type=int, default=1500, help="每个分片包含的对白条数（默认 1500）")
    p_spl.add_argument("--force", action="store_true", help="强制覆盖已有分片（即使其中含译文）")

    p_mrg = sub.add_parser("merge", help="将 TSV分片/part_*.tsv 校验并无损合并回主 TSV")
    p_mrg.add_argument("workdir", nargs="?", default=None, help="汉化工程目录路径（省略时自动选用当前工程）")
    p_mrg.add_argument("--overwrite-empty", action="store_true", help="允许分片中的空白行覆盖主表已有译文")

    p_imp = sub.add_parser("import", help="导入 TSV 生成 message.chs、部署游戏并打包 ZIP 补丁")
    p_imp.add_argument("workdir", nargs="?", default=None, help="汉化工程目录路径（省略时自动选用当前工程）")
    p_imp.add_argument("--lang", choices=["zh", "en"], default=None, help="输出语言（zh/en）")
    p_imp.add_argument("--no-deploy", action="store_true", help="仅生成补丁包，不复制到游戏目录")

    p_res = sub.add_parser("restore", help="将游戏目录一键复原为日文原版")
    p_res.add_argument("workdir", nargs="?", default=None, help="汉化工程目录路径（省略时自动选用当前工程）")
    p_res.add_argument("--lang", choices=["zh", "en"], default=None, help="输出语言（zh/en）")

    args = ap.parse_args()
    if args.cmd == "init":
        cmd_init(args)
    elif args.cmd == "check":
        cmd_check(args)
    elif args.cmd == "split":
        cmd_split(args)
    elif args.cmd == "merge":
        cmd_merge(args)
    elif args.cmd == "import":
        cmd_import(args)
    elif args.cmd == "restore":
        cmd_restore(args)


if __name__ == "__main__":
    main()
