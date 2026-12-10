#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KaguyaKit 本地大模型翻译引擎（纯 Python 标准库，零第三方依赖）

核心能力：
  1. 按需一键部署本地引擎与模型（LocalModelDeployer）：
     - 主程序保持 ~13 MB 轻量化，默认不预装大模型；
     - 支持从 GitHub Releases v1.02 自动拉取精简版 llama-server 引擎（~31 MB）
       与 GalTransl-v4-4B-2601 (Q5_K_S) 两段分卷（各 ~1.31 GiB，突破单文件 2 GiB 限制），
       支持 HTTP Range 断点续传、可选镜像前缀、SHA-256 校验与自动无损拼合；
     - 同时支持用户直接从本机导入已下载好的 .gguf 模型文件。
  2. 绿色版 llama-server.exe 生命周期管理：
     - 自动检测独立显卡（Vulkan0）与本地 .gguf 模型；
     - 默认针对 4 GB 显存调优（-np 1、-c 2048、KV Cache q8_0 量化、全层 GPU 加速）；
     - 一键启动 / 停止，并在主程序退出时自动关闭，彻底释放显存。
  3. 无状态滑动窗口批量翻译（彻底告别上下文爆满）：
     - 严格遵循 GalTransl-v4-4B / Sakura-GalTransl-v3.7 官方 Prompt 模板；
     - 每次请求均为全新独立请求：仅携带「最近 3~5 句译文历史 + 本批命中的人名/术语表 + 7~10 句待翻日文」；
     - 自动识别纯符号/纯占位符条目（如「……」、{FN}、？？？），免去无谓请求；
     - 自动校验行数对齐、{FN}/{LN} 占位符与防复读退化；若整批异常自动降级逐句重试，绝不串行漏翻；
     - 兼容任何本地或在线 OpenAI 兼容接口（llama-server / Ollama / LM Studio / Sakura Launcher）。
"""

from __future__ import annotations

import atexit
import collections
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path


DEFAULT_LLAMA_PORT = 18080
RELEASE_TAG = "v1.02"
RELEASE_BASE_URL = (
    f"https://github.com/nnky5555/KaguyaKit-Atelier-Kaguya-Translator/releases/download/{RELEASE_TAG}"
)

LOCAL_LLM_DEPLOY_SPEC = {
    "release_tag": RELEASE_TAG,
    "model_name": "Galtransl-v4-4B-2601-Q5_K_S.gguf",
    "model_license": "CC BY-NC-SA 4.0",
    "engine": {
        "filename": "KaguyaKit_LocalLLM_Engine_win64.zip",
        "url": f"{RELEASE_BASE_URL}/KaguyaKit_LocalLLM_Engine_win64.zip",
        "size": 32830221,
        "sha256": "3c1e89ca1a25536f2eacfea7abc620bc1aedb37898dea25ac94e7111ad5766e2",
    },
    "model_full_size": 2823707232,
    "model_full_sha256": "2458cd336abc86d91f37df1a4375d59b96d32012fe6382c8265e640e84cea204",
    "model_parts": [
        {
            "filename": "Galtransl-v4-4B-2601-Q5_K_S.gguf.part1",
            "url": f"{RELEASE_BASE_URL}/Galtransl-v4-4B-2601-Q5_K_S.gguf.part1",
            "size": 1411853616,
            "sha256": "19e6e983d76bdb46635417e2655958db11d90cac15dad19eff9b14d048063166",
        },
        {
            "filename": "Galtransl-v4-4B-2601-Q5_K_S.gguf.part2",
            "url": f"{RELEASE_BASE_URL}/Galtransl-v4-4B-2601-Q5_K_S.gguf.part2",
            "size": 1411853616,
            "sha256": "f15f06da0fa4371a5de232698d83ae55751c80c00710a9aa43e91d1396680442",
        },
    ],
}

GALTRANSL_SYSTEM_PROMPT = (
    "你是一个视觉小说翻译模型，可以通顺地使用给定的术语表以指定的风格将日文翻译成简体中文，"
    "并联系上下文正确使用人称代词，注意不要混淆使役态和被动态的主语和宾语，"
    "不要擅自添加原文中没有的特殊符号，也不要擅自增加或减少换行。"
)

# 纯标点/省略号/数字/空白/占位符检测（无需送模型，原样保留或做标点规范化）
_JAPANESE_OR_CJK_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\u4e00-\u9fff\uff66-\uff9fA-Za-z]")
_REPETITION_RE = re.compile(r"(.{2,14}?)\1{4,}")
_SINGLE_CHAR_RUN_RE = re.compile(r"(.)\1{19,}")
_JP_ELONG_RE = re.compile(r"(.)\1{3,}|[ー〜～…!！?？]{3,}")
_PROMPT_LEAK_MARKERS = (
    "参考以下术语表",
    "根据以上术语表",
    "结合历史剧情",
    "将下面的文本从日文",
    "将下面的日文",
    "将下面的视觉小说",
    "历史翻译：",
    "src->dst",
)


def _is_port_open(host: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.35)
            return s.connect_ex((host, port)) == 0
    except Exception:
        return False


def _find_llama_server(base_dir: Path) -> Path | None:
    candidates = [
        base_dir / "local_llm" / "bin" / "llama-server.exe",
        base_dir / "local_llm" / "llama-server.exe",
    ]
    for c in candidates:
        if c.exists():
            return c
    local_root = base_dir / "local_llm"
    if local_root.exists():
        for p in local_root.rglob("llama-server.exe"):
            return p
    return None


def _list_gguf_models(base_dir: Path) -> list[dict]:
    out = []
    mod_dir = base_dir / "local_llm" / "models"
    if not mod_dir.exists():
        return out
    for p in sorted(mod_dir.glob("*.gguf")):
        try:
            sz = p.stat().st_size
        except OSError:
            sz = 0
        # 跳过尚未下完的极小残片（< 10MB）
        if sz < 10 * 1024 * 1024:
            continue
        out.append({
            "name": p.name,
            "path": str(p.resolve()),
            "size_mb": round(sz / (1024 * 1024), 1),
        })
    return out


def _detect_best_vulkan_device(server_exe: Path) -> tuple[str, list[str]]:
    """调用 llama-server --list-devices 自动挑选 NVIDIA/独立显卡设备，避免误用核显。"""
    devices = []
    chosen = ""
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.run(
            [str(server_exe), "--list-devices"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=creationflags,
        )
        raw = (proc.stdout or "") + "\n" + (proc.stderr or "")
        for line in raw.splitlines():
            m = re.match(r"^\s*(Vulkan\d+|CUDA\d+|ROCm\d+):\s*(.+)$", line)
            if m:
                dev_id = m.group(1)
                desc = m.group(2).strip()
                devices.append(f"{dev_id}: {desc}")
                if not chosen and ("NVIDIA" in desc.upper() or "RTX" in desc.upper() or "GTX" in desc.upper()):
                    chosen = dev_id
        if not chosen and devices:
            chosen = devices[0].split(":", 1)[0]
    except Exception:
        pass
    return chosen, devices


def _sha256_file(path: Path, cancel_event: threading.Event | None = None) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("cancelled")
            buf = f.read(4 * 1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _format_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f} MB"


class LocalModelDeployer:
    """按需在线下载、校验并部署本地引擎与 GalTransl-v4-4B 分卷模型（支持断点续传与本地导入）。"""

    def __init__(self, base_dir: Path):
        self.base_dir = base_dir.resolve()
        self.lock = threading.RLock()
        self.running = False
        self.cancel_event = threading.Event()
        self.worker_thread: threading.Thread | None = None

        self.phase = "idle"  # idle | downloading | verifying | extracting | merging | importing | done | cancelled | error
        self.message = ""
        self.error = ""
        self.current_item = ""
        self.mirror_prefix = ""
        self.downloaded_bytes = 0
        self.total_bytes = 0
        self.speed_mbps = 0.0
        self.lang = "zh"

    def _is_en(self) -> bool:
        return self.lang == "en"

    def get_status(self) -> dict:
        srv = _find_llama_server(self.base_dir)
        models = _list_gguf_models(self.base_dir)
        default_model = self.base_dir / "local_llm" / "models" / LOCAL_LLM_DEPLOY_SPEC["model_name"]
        engine_ok = srv is not None
        model_ok = len(models) > 0
        with self.lock:
            pct = 0.0
            if self.total_bytes > 0:
                pct = min(100.0, round(self.downloaded_bytes * 100.0 / self.total_bytes, 1))
            return {
                "running": self.running,
                "phase": self.phase,
                "message": self.message,
                "error": self.error,
                "current_item": self.current_item,
                "mirror_prefix": self.mirror_prefix,
                "downloaded_bytes": self.downloaded_bytes,
                "total_bytes": self.total_bytes,
                "percent": pct,
                "speed_mbps": self.speed_mbps,
                "engine_installed": engine_ok,
                "model_installed": model_ok,
                "default_model_installed": default_model.exists(),
                "ready": engine_ok and model_ok,
                "spec": {
                    "release_tag": LOCAL_LLM_DEPLOY_SPEC["release_tag"],
                    "model_name": LOCAL_LLM_DEPLOY_SPEC["model_name"],
                    "model_license": LOCAL_LLM_DEPLOY_SPEC["model_license"],
                    "engine_mb": round(LOCAL_LLM_DEPLOY_SPEC["engine"]["size"] / (1024 * 1024), 1),
                    "model_gb": round(LOCAL_LLM_DEPLOY_SPEC["model_full_size"] / (1024 * 1024 * 1024), 2),
                },
            }

    def cancel(self) -> dict:
        with self.lock:
            if self.running:
                self.cancel_event.set()
                self.message = "Stopping deployment (partial progress kept)..." if self._is_en() else "正在暂停部署（已下载部分会保留，下次可断点续传）..."
        return self.get_status()

    def _build_url(self, raw_url: str, mirror_prefix: str) -> str:
        mp = (mirror_prefix or "").strip()
        if not mp:
            return raw_url
        if not (mp.startswith("http://") or mp.startswith("https://")):
            raise ValueError("加速镜像前缀必须以 http:// 或 https:// 开头" if not self._is_en() else "Mirror prefix must start with http:// or https://")
        return mp.rstrip("/") + "/" + raw_url

    def _ensure_writable_and_space(self, min_free_bytes: int):
        local_root = self.base_dir / "local_llm"
        dl_dir = local_root / "_downloads"
        try:
            dl_dir.mkdir(parents=True, exist_ok=True)
            probe = dl_dir / ".write_test"
            probe.write_bytes(b"ok")
            probe.unlink(missing_ok=True)
        except OSError as e:
            raise PermissionError(
                f"无法写入目录 {local_root}（请将 KaguyaKit 移出只读目录后重试）：{e}"
                if not self._is_en()
                else f"Cannot write to {local_root} (move KaguyaKit out of read-only folder): {e}"
            )
        usage = shutil.disk_usage(str(dl_dir))
        if usage.free < min_free_bytes:
            need_gb = min_free_bytes / (1024 * 1024 * 1024)
            free_gb = usage.free / (1024 * 1024 * 1024)
            raise RuntimeError(
                f"磁盘剩余空间不足：至少需要约 {need_gb:.1f} GB 可用空间，当前仅剩 {free_gb:.1f} GB。"
                if not self._is_en()
                else f"Insufficient disk space: need ~{need_gb:.1f} GB free, only {free_gb:.1f} GB available."
            )

    def start_deploy(
        self,
        mirror_prefix: str = "",
        lang: str = "zh",
        force_model: bool = False,
    ) -> dict:
        with self.lock:
            if self.running:
                return self.get_status()
            self.lang = "en" if lang == "en" else "zh"
            self.mirror_prefix = (mirror_prefix or "").strip()

            need_engine = _find_llama_server(self.base_dir) is None
            has_model = len(_list_gguf_models(self.base_dir)) > 0
            need_model = (not has_model) or force_model
            if not need_engine and not need_model:
                self.phase = "done"
                self.message = "Engine and local model are already installed." if self._is_en() else "本地推理引擎与模型已就绪，无需重复部署。"
                return self.get_status()

            min_space = 4_600_000_000 if need_model else 220_000_000
            self._ensure_writable_and_space(min_space)

            total = 0
            if need_engine:
                total += LOCAL_LLM_DEPLOY_SPEC["engine"]["size"]
            if need_model:
                total += LOCAL_LLM_DEPLOY_SPEC["model_full_size"]

            self.cancel_event.clear()
            self.running = True
            self.phase = "downloading"
            self.error = ""
            self.downloaded_bytes = 0
            self.total_bytes = total
            self.speed_mbps = 0.0
            self.current_item = ""
            self.message = "Preparing deployment..." if self._is_en() else "正在初始化下载任务..."

            self.worker_thread = threading.Thread(
                target=self._run_deploy,
                args=(need_engine, need_model, self.mirror_prefix),
                daemon=True,
            )
            self.worker_thread.start()
            return self.get_status()

    def _download_one_resumable(
        self,
        label: str,
        url: str,
        dst_path: Path,
        expected_size: int,
        expected_sha256: str,
        base_offset: int,
    ):
        part_tmp = dst_path.with_name(dst_path.name + ".downloading")
        dst_path.parent.mkdir(parents=True, exist_ok=True)

        # 若已完成且校验通过，直接跳过
        if dst_path.exists() and dst_path.stat().st_size == expected_size:
            with self.lock:
                self.phase = "verifying"
                self.current_item = label
                self.downloaded_bytes = base_offset + expected_size
                self.message = (f"Verifying {label}..." if self._is_en() else f"正在校验已下载文件：{label}...")
            if _sha256_file(dst_path, self.cancel_event).lower() == expected_sha256.lower():
                return
            dst_path.unlink(missing_ok=True)

        for attempt in range(4):
            if self.cancel_event.is_set():
                raise InterruptedError("cancelled")

            cur_size = part_tmp.stat().st_size if part_tmp.exists() else 0
            if cur_size > expected_size:
                part_tmp.unlink(missing_ok=True)
                cur_size = 0

            if cur_size == expected_size:
                break

            headers = {"User-Agent": f"KaguyaKit/{RELEASE_TAG}"}
            if cur_size > 0:
                headers["Range"] = f"bytes={cur_size}-"

            req = urllib.request.Request(url, headers=headers, method="GET")
            opener = urllib.request.build_opener()
            try:
                with opener.open(req, timeout=30) as resp:
                    status = getattr(resp, "status", 200)
                    if cur_size > 0 and status == 200:
                        # 服务器忽略了 Range，从头覆写
                        cur_size = 0
                        mode = "wb"
                    elif cur_size > 0 and status == 206:
                        mode = "ab"
                    else:
                        cur_size = 0
                        mode = "wb"

                    with self.lock:
                        self.phase = "downloading"
                        self.current_item = label
                        self.downloaded_bytes = base_offset + cur_size

                    win_start = time.time()
                    win_bytes = 0
                    with part_tmp.open(mode) as f:
                        while True:
                            if self.cancel_event.is_set():
                                raise InterruptedError("cancelled")
                            chunk = resp.read(256 * 1024)
                            if not chunk:
                                break
                            f.write(chunk)
                            cur_size += len(chunk)
                            win_bytes += len(chunk)

                            now = time.time()
                            dt = now - win_start
                            if dt >= 0.35:
                                spd = round((win_bytes / (1024 * 1024)) / dt, 2)
                                with self.lock:
                                    self.downloaded_bytes = base_offset + cur_size
                                    self.speed_mbps = spd
                                    self.message = (
                                        f"Downloading {label}: {_format_mb(cur_size)} / {_format_mb(expected_size)} ({spd} MB/s)"
                                        if self._is_en()
                                        else f"正在下载 {label}：{_format_mb(cur_size)} / {_format_mb(expected_size)}（{spd} MB/s）"
                                    )
                                win_start = now
                                win_bytes = 0

                if part_tmp.exists() and part_tmp.stat().st_size == expected_size:
                    break
            except InterruptedError:
                raise
            except urllib.error.HTTPError as e:
                if e.code == 416 and part_tmp.exists() and part_tmp.stat().st_size == expected_size:
                    break
                if attempt >= 3:
                    raise RuntimeError(
                        f"下载 {label} 失败（HTTP {e.code}）：请检查网络或代理设置，或填写加速镜像前缀。"
                        if not self._is_en()
                        else f"Failed to download {label} (HTTP {e.code}). Check network/proxy or mirror prefix."
                    )
                time.sleep(1.5)
            except Exception as e:
                if attempt >= 3:
                    raise RuntimeError(
                        f"下载 {label} 失败：{e}"
                        if not self._is_en()
                        else f"Failed to download {label}: {e}"
                    )
                time.sleep(1.5)

        if not part_tmp.exists() or part_tmp.stat().st_size != expected_size:
            raise RuntimeError(
                f"{label} 下载不完整，请点击重新部署以继续断点续传。"
                if not self._is_en()
                else f"Incomplete download for {label}; click Deploy again to resume."
            )

        with self.lock:
            self.phase = "verifying"
            self.current_item = label
            self.downloaded_bytes = base_offset + expected_size
            self.speed_mbps = 0.0
            self.message = f"Verifying SHA-256 of {label}..." if self._is_en() else f"正在校验 {label} 文件指纹 (SHA-256)..."

        got_hash = _sha256_file(part_tmp, self.cancel_event)
        if got_hash.lower() != expected_sha256.lower():
            part_tmp.unlink(missing_ok=True)
            raise RuntimeError(
                f"{label} 校验和不一致（文件可能损坏），已清除损坏缓存，请重试。"
                if not self._is_en()
                else f"Checksum mismatch for {label}; corrupted temp file removed, please retry."
            )
        part_tmp.replace(dst_path)

    def _extract_engine_zip(self, zip_path: Path):
        bin_dir = self.base_dir / "local_llm" / "bin"
        tmp_dir = self.base_dir / "local_llm" / "bin_tmp"
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)

        with self.lock:
            self.phase = "extracting"
            self.message = "Extracting llama-server engine..." if self._is_en() else "正在解压精简版 llama-server 推理引擎..."

        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                if self.cancel_event.is_set():
                    raise InterruptedError("cancelled")
                rel = Path(member.filename)
                if rel.is_absolute() or ".." in rel.parts:
                    raise RuntimeError(f"Unsafe zip path: {member.filename}")
                zf.extract(member, tmp_dir)

        if bin_dir.exists():
            shutil.rmtree(bin_dir, ignore_errors=True)
        tmp_dir.replace(bin_dir)
        if not (bin_dir / "llama-server.exe").exists():
            raise RuntimeError("引擎解压后未找到 llama-server.exe" if not self._is_en() else "llama-server.exe missing after extraction")

    def _merge_model_parts(self, part1: Path, part2: Path, target_model: Path):
        target_model.parent.mkdir(parents=True, exist_ok=True)
        merging = target_model.with_name(target_model.name + ".merging")
        if merging.exists():
            merging.unlink(missing_ok=True)

        with self.lock:
            self.phase = "merging"
            self.message = "Merging model parts (1/2 + 2/2)..." if self._is_en() else "正在无损拼合模型分卷（不额外占用双倍磁盘空间）..."

        # 直接将已校验的 part1 重命名为 merging，再把 part2 流式追加到末尾
        part1.replace(merging)
        part2_total = part2.stat().st_size
        appended = 0
        with merging.open("ab") as out_f, part2.open("rb") as in_f:
            while True:
                if self.cancel_event.is_set():
                    raise InterruptedError("cancelled")
                buf = in_f.read(4 * 1024 * 1024)
                if not buf:
                    break
                out_f.write(buf)
                appended += len(buf)
                pct = round(appended * 100.0 / max(1, part2_total), 1)
                with self.lock:
                    self.message = (
                        f"Merging model parts... {pct}%"
                        if self._is_en()
                        else f"正在拼合模型分卷... {pct}%"
                    )

        part2.unlink(missing_ok=True)

        with self.lock:
            self.phase = "verifying"
            self.message = "Verifying merged model integrity..." if self._is_en() else "正在校验完整模型 SHA-256 指纹..."

        full_hash = _sha256_file(merging, self.cancel_event)
        if full_hash.lower() != LOCAL_LLM_DEPLOY_SPEC["model_full_sha256"].lower():
            merging.unlink(missing_ok=True)
            raise RuntimeError(
                "拼合后的模型校验失败，请重试部署。"
                if not self._is_en()
                else "Merged model SHA-256 verification failed, please retry."
            )
        merging.replace(target_model)

    def _run_deploy(self, need_engine: bool, need_model: bool, mirror_prefix: str):
        dl_dir = self.base_dir / "local_llm" / "_downloads"
        try:
            offset = 0
            if need_engine:
                eng = LOCAL_LLM_DEPLOY_SPEC["engine"]
                eng_zip = dl_dir / eng["filename"]
                eng_url = self._build_url(eng["url"], mirror_prefix)
                eng_lbl = "Inference Engine (~31 MB)" if self._is_en() else "推理引擎包 (~31 MB)"
                self._download_one_resumable(
                    label=eng_lbl,
                    url=eng_url,
                    dst_path=eng_zip,
                    expected_size=eng["size"],
                    expected_sha256=eng["sha256"],
                    base_offset=offset,
                )
                offset += eng["size"]
                self._extract_engine_zip(eng_zip)
                eng_zip.unlink(missing_ok=True)

            if need_model:
                parts = LOCAL_LLM_DEPLOY_SPEC["model_parts"]
                downloaded_parts: list[Path] = []
                for idx, part in enumerate(parts, start=1):
                    p_dst = dl_dir / part["filename"]
                    p_url = self._build_url(part["url"], mirror_prefix)
                    p_lbl = (
                        f"Model Part {idx}/{len(parts)}"
                        if self._is_en()
                        else f"本地模型分卷 {idx}/{len(parts)}"
                    )
                    self._download_one_resumable(
                        label=p_lbl,
                        url=p_url,
                        dst_path=p_dst,
                        expected_size=part["size"],
                        expected_sha256=part["sha256"],
                        base_offset=offset,
                    )
                    offset += part["size"]
                    downloaded_parts.append(p_dst)

                target_model = self.base_dir / "local_llm" / "models" / LOCAL_LLM_DEPLOY_SPEC["model_name"]
                self._merge_model_parts(downloaded_parts[0], downloaded_parts[1], target_model)

            # 清理空下载缓存目录
            if dl_dir.exists() and not any(dl_dir.iterdir()):
                dl_dir.rmdir()

            with self.lock:
                self.phase = "done"
                self.speed_mbps = 0.0
                self.current_item = ""
                self.message = (
                    "Local engine and model deployed! Ready to translate."
                    if self._is_en()
                    else "部署完成！已配置好同款本地模型与 Vulkan 推理引擎，点击「开始 / 继续翻译」即可使用。"
                )
        except InterruptedError:
            with self.lock:
                self.phase = "cancelled"
                self.speed_mbps = 0.0
                self.message = (
                    "Deployment paused (partial files kept for resume)."
                    if self._is_en()
                    else "已暂停部署（已下载分片已保存，随时可续传）。"
                )
        except Exception as e:
            with self.lock:
                self.phase = "error"
                self.speed_mbps = 0.0
                self.error = str(e)
                self.message = (f"Deploy failed: {e}" if self._is_en() else f"部署出错：{e}")
        finally:
            with self.lock:
                self.running = False
                self.cancel_event.clear()

    def import_local_model(self, src_path: str, lang: str = "zh") -> dict:
        with self.lock:
            if self.running:
                raise RuntimeError("当前正在执行部署任务，请先等待完成或暂停。" if lang != "en" else "Another deployment task is running.")
            self.lang = "en" if lang == "en" else "zh"

            src = Path(src_path).resolve()
            if not src.exists() or not src.is_file():
                raise FileNotFoundError("未找到所选模型文件。" if not self._is_en() else "Selected model file not found.")
            if src.suffix.lower() != ".gguf":
                raise ValueError("请选择扩展名为 .gguf 的模型文件。" if not self._is_en() else "Please select a .gguf model file.")
            sz = src.stat().st_size
            if sz < 10 * 1024 * 1024:
                raise ValueError("所选文件过小，不像有效的 GGUF 模型。" if not self._is_en() else "Selected file is too small to be a valid GGUF model.")

            models_dir = self.base_dir / "local_llm" / "models"
            models_dir.mkdir(parents=True, exist_ok=True)
            dst = (models_dir / src.name).resolve()

            if dst == src:
                self.phase = "done"
                self.message = f"已检测到模型：{src.name}" if not self._is_en() else f"Detected model: {src.name}"
                return self.get_status()

            usage = shutil.disk_usage(str(models_dir))
            if usage.free < sz + 100 * 1024 * 1024:
                raise RuntimeError(
                    "目标磁盘剩余空间不足以复制该模型文件。"
                    if not self._is_en()
                    else "Not enough free disk space to copy this model."
                )

            self.cancel_event.clear()
            self.running = True
            self.phase = "importing"
            self.error = ""
            self.downloaded_bytes = 0
            self.total_bytes = sz
            self.speed_mbps = 0.0
            self.current_item = src.name
            self.message = f"Importing {src.name}..." if self._is_en() else f"正在导入模型 {src.name}..."

            self.worker_thread = threading.Thread(
                target=self._run_import_copy,
                args=(src, dst, sz),
                daemon=True,
            )
            self.worker_thread.start()
            return self.get_status()

    def _run_import_copy(self, src: Path, dst: Path, sz: int):
        tmp = dst.with_name(dst.name + ".importing")
        try:
            copied = 0
            t0 = time.time()
            with src.open("rb") as fin, tmp.open("wb") as fout:
                while True:
                    if self.cancel_event.is_set():
                        raise InterruptedError("cancelled")
                    buf = fin.read(4 * 1024 * 1024)
                    if not buf:
                        break
                    fout.write(buf)
                    copied += len(buf)
                    dt = max(0.05, time.time() - t0)
                    spd = round((copied / (1024 * 1024)) / dt, 1)
                    with self.lock:
                        self.downloaded_bytes = copied
                        self.speed_mbps = spd
                        self.message = (
                            f"Importing {src.name}: {_format_mb(copied)} / {_format_mb(sz)}"
                            if self._is_en()
                            else f"正在导入 {src.name}：{_format_mb(copied)} / {_format_mb(sz)}"
                        )
            tmp.replace(dst)
            with self.lock:
                self.phase = "done"
                self.speed_mbps = 0.0
                self.message = (
                    f"Imported {src.name}!"
                    if self._is_en()
                    else f"模型 {src.name} 导入成功！"
                )
        except InterruptedError:
            tmp.unlink(missing_ok=True)
            with self.lock:
                self.phase = "cancelled"
                self.message = "Import cancelled." if self._is_en() else "已取消导入模型。"
        except Exception as e:
            tmp.unlink(missing_ok=True)
            with self.lock:
                self.phase = "error"
                self.error = str(e)
                self.message = f"Import failed: {e}" if self._is_en() else f"导入模型失败：{e}"
        finally:
            with self.lock:
                self.running = False
                self.cancel_event.clear()


class LlamaServerManager:
    """管理绿色版 llama-server.exe 后台子进程。"""

    def __init__(self, base_dir: Path, port: int = DEFAULT_LLAMA_PORT):
        self.base_dir = base_dir.resolve()
        self.port = port
        self.lock = threading.RLock()
        self.proc: subprocess.Popen | None = None
        self.status = "stopped"  # stopped | starting | ready | error
        self.error = ""
        self.model_path = ""
        self.device = ""
        self.devices_info: list[str] = []
        self.ctx_size = 2048
        self.logs: collections.deque[str] = collections.deque(maxlen=80)
        atexit.register(self.stop)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def _health_ok(self) -> bool:
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/health", method="GET")
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                return resp.status == 200 and data.get("status") == "ok"
        except Exception:
            return False

    def _reader_thread(self, pipe):
        try:
            for line in iter(pipe.readline, ""):
                s = line.strip()
                if s:
                    with self.lock:
                        self.logs.append(s)
        except Exception:
            pass

    def get_info(self) -> dict:
        with self.lock:
            srv = _find_llama_server(self.base_dir)
            models = _list_gguf_models(self.base_dir)
            if self.proc is not None and self.proc.poll() is not None:
                rc = self.proc.returncode
                self.proc = None
                if self.status in ("starting", "ready"):
                    self.status = "error" if rc != 0 else "stopped"
                    if rc != 0 and not self.error:
                        self.error = f"llama-server 意外退出 (code={rc})"
            elif self.proc is None and self.status == "stopped" and self._health_ok():
                self.status = "ready"

            return {
                "server_found": srv is not None,
                "server_path": str(srv) if srv else "",
                "models": models,
                "status": self.status,
                "error": self.error,
                "port": self.port,
                "base_url": self.base_url,
                "model_path": self.model_path,
                "device": self.device,
                "devices_info": self.devices_info,
                "ctx_size": self.ctx_size,
                "log_tail": "\n".join(list(self.logs)[-18:]),
            }

    def start(
        self,
        model_path: str = "",
        ctx_size: int = 2048,
        gpu_layers: int = 99,
        kv_quant: bool = True,
        wait_ready: bool = True,
        timeout_sec: float = 90.0,
    ) -> dict:
        with self.lock:
            srv = _find_llama_server(self.base_dir)
            if srv is None:
                raise FileNotFoundError("未找到 local_llm/bin/llama-server.exe，请先点击「一键部署本地模型」。")

            models = _list_gguf_models(self.base_dir)
            if not model_path:
                if not models:
                    raise FileNotFoundError("local_llm/models 目录下未检测到 .gguf 模型文件，请先点击「一键部署本地模型」或导入本地模型。")
                model_path = models[0]["path"]
            mp = Path(model_path).resolve()
            if not mp.exists():
                raise FileNotFoundError(f"模型文件不存在: {mp}")

            ctx_size = max(2048, min(8192, int(ctx_size)))

            if (
                self.proc is not None
                and self.proc.poll() is None
                and self.model_path == str(mp)
                and self.ctx_size == ctx_size
                and self._health_ok()
            ):
                self.status = "ready"
                return self.get_info()

            self.stop()

            if _is_port_open("127.0.0.1", self.port):
                if self._health_ok():
                    self.status = "ready"
                    self.model_path = str(mp)
                    return self.get_info()
                for cand_port in range(18081, 18110):
                    if not _is_port_open("127.0.0.1", cand_port):
                        self.port = cand_port
                        break

            best_dev, all_devs = _detect_best_vulkan_device(srv)
            self.device = best_dev
            self.devices_info = all_devs
            self.model_path = str(mp)
            self.ctx_size = ctx_size
            self.error = ""
            self.logs.clear()
            self.status = "starting"

            cmd = [
                str(srv),
                "--model", str(mp),
                "--host", "127.0.0.1",
                "--port", str(self.port),
                "--ctx-size", str(ctx_size),
                "--n-gpu-layers", str(int(gpu_layers)),
                "--parallel", "1",
                "--no-webui",
                "--no-warmup",
            ]
            if best_dev:
                cmd.extend(["--device", best_dev])
            if kv_quant:
                cmd.extend(["--cache-type-k", "q8_0", "--cache-type-v", "q8_0", "--flash-attn", "on"])

            self.logs.append("CMD: " + " ".join(cmd))
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(srv.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
            threading.Thread(target=self._reader_thread, args=(self.proc.stdout,), daemon=True).start()

        if not wait_ready:
            return self.get_info()

        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if self.proc is None or self.proc.poll() is not None:
                with self.lock:
                    self.status = "error"
                    tail = "\n".join(list(self.logs)[-8:])
                    self.error = f"llama-server 启动失败，请检查显存或模型文件。\n{tail}"
                    raise RuntimeError(self.error)
            if self._health_ok():
                with self.lock:
                    self.status = "ready"
                return self.get_info()
            time.sleep(0.45)

        self.stop()
        with self.lock:
            self.status = "error"
            self.error = "llama-server 启动超时（模型加载时间过长）。"
        raise TimeoutError(self.error)

    def stop(self):
        with self.lock:
            p = self.proc
            self.proc = None
            if p is not None:
                try:
                    p.terminate()
                    p.wait(timeout=4)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
            self.status = "stopped"
            self.error = ""


# ==============================================================================
# GalTransl 无状态滑动窗口翻译核心
# ==============================================================================

def _needs_llm(jp_clean: str) -> bool:
    """判断一条文本是否真需要调用模型（纯省略号、纯占位符、纯数字标点可直接放行）。"""
    stripped = jp_clean.replace("{FN}", "").replace("{LN}", "").replace("\\n", "").strip()
    if not stripped:
        return False
    return bool(_JAPANESE_OR_CJK_RE.search(stripped))


def _passthrough_cn(jp_raw: str) -> str:
    """对于纯标点/占位符条目做无损放行。"""
    return jp_raw.replace("｢", "「").replace("｣", "」")


def _parse_glossary_text(text: str) -> list[tuple[str, str, str]]:
    """解析用户输入的术语表：每行支持 `日文->中文 #备注` 或 `日文=中文` 或 `日文\t中文`。"""
    entries: list[tuple[str, str, str]] = []
    if not text:
        return entries
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        note = ""
        if "#" in line:
            line, note = line.split("#", 1)
            line = line.strip()
            note = note.strip()
        src = dst = ""
        for sep in ("->", "=>", "=", "\t"):
            if sep in line:
                a, b = line.split(sep, 1)
                src, dst = a.strip(), b.strip()
                break
        if src and dst:
            entries.append((src, dst, note))
    return entries


def _build_galtransl_user_prompt(
    lines_jp: list[str],
    history_cn: list[str],
    glossary: list[tuple[str, str, str]],
    kind: str = "MSG",
) -> str:
    if kind == "NAME":
        return (
            "将下面的日文角色名或称呼逐行翻译为简体中文"
            "（每行只输出对应的中文名称，保持行数一致，不要输出任何多余解释）：\n"
            + "\n".join(lines_jp)
        )

    gloss_lines = []
    joined_jp = "\n".join(lines_jp)
    seen_src = set()
    for src, dst, note in glossary:
        if src in seen_src:
            continue
        if src in joined_jp:
            seen_src.add(src)
            if note:
                gloss_lines.append(f"{src}->{dst} #{note}")
            else:
                gloss_lines.append(f"{src}->{dst}")
        if len(gloss_lines) >= 24:
            break

    if kind == "SEL":
        parts = []
        if gloss_lines:
            parts.append("参考术语：\n" + "\n".join(gloss_lines))
        parts.append(
            "将下面的视觉小说选项逐行翻译为自然简洁的简体中文"
            "（每行只输出对应的中文译文，保持行数一致，不要输出任何多余解释）："
        )
        parts.append("\n".join(lines_jp))
        return "\n".join(parts)

    parts = []
    if history_cn:
        parts.append("历史翻译：" + "\n".join(history_cn))
    parts.append("参考以下术语表（可为空，格式为src->dst #备注）：")
    if gloss_lines:
        parts.append("\n".join(gloss_lines))
    parts.append("根据以上术语表的对应关系和备注，结合历史剧情和上下文，将下面的文本从日文翻译成简体中文：")
    parts.append("\n".join(lines_jp))
    return "\n".join(parts)


def call_openai_chat(
    base_url: str,
    model_name: str,
    system_prompt: str,
    user_prompt: str,
    api_key: str = "",
    temperature: float = 0.3,
    top_p: float = 0.8,
    frequency_penalty: float = 0.05,
    max_tokens: int = 1024,
    timeout: float = 120.0,
) -> tuple[str, dict]:
    """调用任意 OpenAI 兼容 /chat/completions 接口（不使用系统代理访问本机地址）。"""
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        if not url.endswith("/v1"):
            url += "/v1"
        url += "/chat/completions"

    payload = {
        "model": model_name or "local-model",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "top_p": top_p,
        "frequency_penalty": frequency_penalty,
        "max_tokens": max_tokens,
        "stream": False,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    is_local = any(h in url for h in ("127.0.0.1", "localhost", "::1"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if is_local else urllib.request.build_opener()
    with opener.open(req, timeout=timeout) as resp:
        res = json.loads(resp.read().decode("utf-8", errors="replace"))

    choices = res.get("choices") or []
    if not choices:
        raise RuntimeError(f"模型返回为空: {res}")
    content = (choices[0].get("message") or {}).get("content") or ""
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
    usage = res.get("usage") or {}
    timings = res.get("timings") or {}
    return content, {"usage": usage, "timings": timings}


def _strip_trailing_nl_tok(s: str) -> tuple[str, bool]:
    if s.endswith("\\n"):
        return s[:-2], True
    return s, False


def _clean_model_line(line: str) -> str:
    s = line.strip()
    if s.startswith("```") or s.endswith("```"):
        return ""
    if s.startswith("【") and s.endswith("】") and len(s) >= 2:
        s = s[1:-1]
    return s


def _has_true_repetition(jp_core: str, cn_core: str) -> bool:
    """区分真正的模型复读退化（如多字短语循环）与视觉小说正常的长拟声词/拉长音（如 啊啊啊啊啊 / ！！！！）。"""
    for m in _REPETITION_RE.finditer(cn_core):
        unit = m.group(1)
        if len(set(unit)) >= 2 and not _REPETITION_RE.search(jp_core):
            return True
    if _SINGLE_CHAR_RUN_RE.search(cn_core) and not _JP_ELONG_RE.search(jp_core):
        return True
    return False


def _validate_pair(jp_core: str, cn_core: str, kind: str = "MSG") -> tuple[bool, str]:
    if not cn_core.strip():
        return False, "译文为空"
    for mk in _PROMPT_LEAK_MARKERS:
        if mk in cn_core:
            return False, f"检测到提示词复读({mk})"
    if "{FN}" in jp_core and "{FN}" not in cn_core:
        return False, "丢失 {FN}"
    if "{LN}" in jp_core and "{LN}" not in cn_core:
        return False, "丢失 {LN}"
    segs = [x.strip() for x in cn_core.split("\\n") if x.strip()]
    if len(segs) >= 2 and len(set(segs)) == 1 and len(segs) > jp_core.count("\\n") + 1:
        return False, "检测到重复行退化"
    jp_nl = jp_core.count("\\n")
    cn_nl = cn_core.count("\\n")
    if kind in ("NAME", "SEL") and cn_nl > jp_nl:
        return False, "短文本多出非法换行"
    if kind == "MSG" and cn_nl > jp_nl + 2:
        return False, "正文多出过多换行"
    if _has_true_repetition(jp_core, cn_core):
        return False, "检测到重复退化"
    if kind == "NAME":
        max_len = max(16, int(len(jp_core) * 3.0))
    elif kind == "SEL":
        max_len = max(36, int(len(jp_core) * 3.5))
    else:
        max_len = max(60, int(len(jp_core) * 3.2))
    if len(cn_core) > max_len:
        return False, "译文异常过长"
    return True, ""


def translate_batch_stateless(
    batch_rows: list[dict],
    history_cn: list[str],
    glossary: list[tuple[str, str, str]],
    base_url: str,
    model_name: str = "local-model",
    api_key: str = "",
    temperature: float = 0.3,
) -> tuple[list[dict], dict]:
    """
    无状态翻译一批条目（推荐 7~10 条）：
    1. 先把纯符号/占位符条目直接放行；
    2. 按类型（NAME / SEL / MSG）选用最适配的指令整批送入（1 条 1 行）；
    3. 严格校验行数、提示词泄漏、占位符与复读退化；若整批校验未通过，自动降级逐条翻译重试（绝不串行、绝不污染历史）。
    """
    results: dict[str, str] = {}
    need_items: list[tuple[dict, str, bool]] = []
    batch_kind = batch_rows[0]["kind"] if batch_rows else "MSG"

    for r in batch_rows:
        jp_core, had_trail = _strip_trailing_nl_tok(r["jp"])
        if not _needs_llm(jp_core):
            results[r["id"]] = _passthrough_cn(r["jp"])
        else:
            need_items.append((r, jp_core, had_trail))

    meta = {"prompt_tokens": 0, "completion_tokens": 0, "tok_per_sec": 0.0, "fallbacks": 0, "skipped": 0}
    if not need_items:
        return [{"id": r["id"], "cn": results[r["id"]]} for r in batch_rows], meta

    eff_temp = 0.1 if batch_kind == "NAME" else (0.2 if batch_kind == "SEL" else temperature)
    eff_hist = history_cn[-5:] if batch_kind == "MSG" else []

    def _single_translate(row_obj: dict, jp_core: str, had_trail: bool, hist: list[str]) -> tuple[str, bool]:
        rkind = row_obj["kind"]
        jp_nl = jp_core.count("\\n")
        for attempt in range(2):
            fp = 0.08 if attempt == 0 else 0.3
            temp = 0.1 if rkind == "NAME" else (eff_temp if attempt == 0 else min(0.5, eff_temp + 0.15))
            if rkind in ("NAME", "SEL") or attempt > 0:
                up = _build_galtransl_user_prompt([jp_core], [], glossary, kind=rkind if rkind != "MSG" else "SEL")
            else:
                up = _build_galtransl_user_prompt([jp_core], hist[-4:], glossary, kind="MSG")
            text, info = call_openai_chat(
                base_url=base_url,
                model_name=model_name,
                system_prompt=GALTRANSL_SYSTEM_PROMPT,
                user_prompt=up,
                api_key=api_key,
                temperature=temp,
                frequency_penalty=fp,
                max_tokens=max(96 if rkind == "NAME" else 256, len(jp_core) * 4),
            )
            u = info.get("usage") or {}
            meta["prompt_tokens"] += int(u.get("prompt_tokens", 0) or 0)
            meta["completion_tokens"] += int(u.get("completion_tokens", 0) or 0)
            tinfo = info.get("timings") or {}
            if tinfo.get("predicted_per_second"):
                meta["tok_per_sec"] = round(float(tinfo["predicted_per_second"]), 1)

            lines = [_clean_model_line(x) for x in text.splitlines() if _clean_model_line(x)]
            if not lines:
                continue
            cand = lines[0] if jp_nl == 0 else "\\n".join(lines)
            if rkind == "NAME" and cand.endswith("。") and not jp_core.endswith("。"):
                cand = cand[:-1]
            ok, _ = _validate_pair(jp_core, cand, kind=rkind)
            if ok:
                return cand + ("\\n" if had_trail and not cand.endswith("\\n") else ""), True

        return "", False

    if len(need_items) == 1:
        r0, jp0, tr0 = need_items[0]
        val, ok = _single_translate(r0, jp0, tr0, eff_hist)
        if ok:
            results[r0["id"]] = val
        else:
            meta["skipped"] += 1
    else:
        jp_list = [x[1] for x in need_items]
        up = _build_galtransl_user_prompt(jp_list, eff_hist, glossary, kind=batch_kind)
        max_tok = min(1800, max(256 if batch_kind == "NAME" else 512, sum(len(x) for x in jp_list) * 3))
        text, info = call_openai_chat(
            base_url=base_url,
            model_name=model_name,
            system_prompt=GALTRANSL_SYSTEM_PROMPT,
            user_prompt=up,
            api_key=api_key,
            temperature=eff_temp,
            max_tokens=max_tok,
        )
        u = info.get("usage") or {}
        meta["prompt_tokens"] += int(u.get("prompt_tokens", 0) or 0)
        meta["completion_tokens"] += int(u.get("completion_tokens", 0) or 0)
        tinfo = info.get("timings") or {}
        if tinfo.get("predicted_per_second"):
            meta["tok_per_sec"] = round(float(tinfo["predicted_per_second"]), 1)

        out_lines = [_clean_model_line(x) for x in text.splitlines() if _clean_model_line(x)]
        batch_ok = (len(out_lines) == len(need_items))
        if batch_ok:
            for (row_obj, jp_core, had_trail), cn_line in zip(need_items, out_lines):
                ok, _ = _validate_pair(jp_core, cn_line, kind=row_obj["kind"])
                if not ok:
                    batch_ok = False
                    break

        if batch_ok:
            for (row_obj, jp_core, had_trail), cn_line in zip(need_items, out_lines):
                results[row_obj["id"]] = cn_line + ("\\n" if had_trail and not cn_line.endswith("\\n") else "")
        else:
            meta["fallbacks"] += 1
            rolling_hist = list(eff_hist) if batch_kind == "MSG" else []
            for row_obj, jp_core, had_trail in need_items:
                cn_val, ok = _single_translate(row_obj, jp_core, had_trail, rolling_hist)
                if ok:
                    results[row_obj["id"]] = cn_val
                    if row_obj["kind"] == "MSG":
                        rolling_hist.append(cn_val[:-2] if cn_val.endswith("\\n") else cn_val)
                else:
                    meta["skipped"] += 1

    ordered = [{"id": r["id"], "cn": results[r["id"]]} for r in batch_rows if r["id"] in results]
    return ordered, meta


class LocalTranslationController:
    """管理 KaguyaKit 后台自动翻译任务与按需部署（支持暂停、断点续翻、实时推送状态）。"""

    def __init__(self, studio_state, base_dir: Path):
        self.state = studio_state
        self.server_mgr = LlamaServerManager(base_dir)
        self.deployer = LocalModelDeployer(base_dir)
        self.lock = threading.RLock()
        self.running = False
        self.stop_event = threading.Event()
        self.worker_thread: threading.Thread | None = None

        self.mode = "builtin"  # builtin | custom
        self.custom_base_url = "http://127.0.0.1:18080/v1"
        self.custom_model = "GalTransl-v4-4B"
        self.custom_api_key = ""
        self.batch_size = 8
        self.history_lines = 5
        self.temperature = 0.3
        self.glossary_text = ""

        self.phase = "idle"  # idle | starting_engine | translating | stopping | done | error
        self.message = "待命中"
        self.done_session = 0
        self.started_at = 0.0
        self.last_prompt_tokens = 0
        self.last_tok_per_sec = 0.0
        self.fallbacks = 0
        self.recent_pairs: collections.deque[dict] = collections.deque(maxlen=6)
        self.last_error = ""

    def get_status(self) -> dict:
        srv_info = self.server_mgr.get_info()
        dep_info = self.deployer.get_status()
        with self.lock:
            elapsed = (time.time() - self.started_at) if (self.running and self.started_at > 0) else 0.0
            lpm = round(self.done_session * 60.0 / elapsed, 1) if elapsed >= 3.0 else 0.0
            return {
                "running": self.running,
                "phase": self.phase,
                "message": self.message,
                "last_error": self.last_error,
                "done_session": self.done_session,
                "speed_lpm": lpm,
                "last_prompt_tokens": self.last_prompt_tokens,
                "last_tok_per_sec": self.last_tok_per_sec,
                "fallbacks": self.fallbacks,
                "recent_pairs": list(self.recent_pairs),
                "config": {
                    "mode": self.mode,
                    "custom_base_url": self.custom_base_url,
                    "custom_model": self.custom_model,
                    "batch_size": self.batch_size,
                    "history_lines": self.history_lines,
                    "temperature": self.temperature,
                    "glossary_text": self.glossary_text,
                },
                "engine": srv_info,
                "deploy": dep_info,
            }

    def start_engine_only(self, model_path: str = "", ctx_size: int = 2048) -> dict:
        return self.server_mgr.start(model_path=model_path, ctx_size=ctx_size, wait_ready=True)

    def stop_engine(self) -> dict:
        self.deployer.cancel()
        self.stop_translation()
        self.server_mgr.stop()
        return self.get_status()

    def stop_translation(self) -> dict:
        with self.lock:
            if self.running:
                self.stop_event.set()
                self.phase = "stopping"
                self.message = "正在等待当前批次写回并暂停..."
        return self.get_status()

    def start_translation(self, opts: dict) -> dict:
        with self.lock:
            if not self.state.workdir:
                raise RuntimeError("请先在上方载入一个竹子社汉化工程。")
            if self.running:
                return self.get_status()

            self.mode = opts.get("mode", "builtin")
            if self.mode == "builtin":
                dep = self.deployer.get_status()
                if not dep["ready"]:
                    raise RuntimeError("尚未部署本地模型或推理引擎，请先点击弹窗内的「一键部署本地模型」。")
            self.custom_base_url = (opts.get("base_url") or self.custom_base_url).strip()
            self.custom_model = (opts.get("model_name") or self.custom_model).strip()
            self.custom_api_key = (opts.get("api_key") or "").strip()
            self.batch_size = max(1, min(15, int(opts.get("batch_size", 8) or 8)))
            self.history_lines = max(0, min(8, int(opts.get("history_lines", 5) or 5)))
            self.temperature = max(0.0, min(1.0, float(opts.get("temperature", 0.3) or 0.3)))
            self.glossary_text = str(opts.get("glossary_text", self.glossary_text) or "")
            model_path = str(opts.get("model_path", "") or "")
            ctx_size = int(opts.get("ctx_size", 2048) or 2048)
            max_items = int(opts.get("max_items", 0) or 0)

            self.stop_event.clear()
            self.running = True
            self.done_session = 0
            self.fallbacks = 0
            self.last_error = ""
            self.started_at = time.time()
            self.phase = "starting_engine" if self.mode == "builtin" else "translating"
            self.message = "正在拉起本地 llama-server 引擎并载入模型进显卡..." if self.mode == "builtin" else "正在连接接口开始翻译..."

            self.worker_thread = threading.Thread(
                target=self._run_loop,
                args=(model_path, ctx_size, max_items),
                daemon=True,
            )
            self.worker_thread.start()
            return self.get_status()

    def _collect_auto_glossary(self) -> list[tuple[str, str, str]]:
        """自动合并：用户自定义术语表 + 工程里已翻好且校验干净的 NAME_ 角色名 + 主角默认姓名。"""
        items = _parse_glossary_text(self.glossary_text)
        with self.state.lock:
            params = self.state.cfg.get("params", {})
            fn = params.get("default_first_name", "")
            ln = params.get("default_last_name", "")
            if fn:
                items.append(("{FN}", "{FN}", f"主角名字占位符(默认:{fn})，必须原样保留"))
            if ln:
                items.append(("{LN}", "{LN}", f"主角姓氏占位符(默认:{ln})，必须原样保留"))
            cand_names = []
            dst_counts: dict[str, int] = {}
            for r in self.state.rows:
                if r["kind"] != "NAME" or not r["cn"] or r.get("warns"):
                    continue
                jp, cn = r["jp"], r["cn"]
                if jp in ("？？？", "{FN}", "{LN}"):
                    continue
                if "・" in jp or "\\n" in jp or "\\n" in cn or len(jp) > 8:
                    continue
                ok, _ = _validate_pair(jp, cn, kind="NAME")
                if not ok:
                    continue
                cand_names.append((jp, cn))
                dst_counts[cn] = dst_counts.get(cn, 0) + 1
            for jp, cn in cand_names:
                if dst_counts.get(cn, 0) == 1:
                    items.append((jp, cn, "角色名"))
        return items

    def _run_loop(self, model_path: str, ctx_size: int, max_items: int):
        try:
            if self.mode == "builtin":
                info = self.server_mgr.start(model_path=model_path, ctx_size=ctx_size, wait_ready=True)
                base_url = info["base_url"]
                model_name = Path(info["model_path"]).stem or "GalTransl-v4-4B"
                api_key = ""
            else:
                base_url = self.custom_base_url
                model_name = self.custom_model
                api_key = self.custom_api_key

            with self.lock:
                self.phase = "translating"
                self.message = "翻译进行中（无状态滑动窗口模式，上下文恒定不溢出）..."
                self.started_at = time.time()

            skipped_ids: set[str] = set()
            while not self.stop_event.is_set():
                if max_items > 0 and self.done_session >= max_items:
                    break

                with self.state.lock:
                    untrans = [
                        i for i, r in enumerate(self.state.rows)
                        if not r["cn"] and r["id"] not in skipped_ids
                    ]
                    if not untrans:
                        break
                    cur_limit = self.batch_size
                    if max_items > 0:
                        cur_limit = min(cur_limit, max_items - self.done_session)
                    first_idx = untrans[0]
                    first_kind = self.state.rows[first_idx]["kind"]
                    batch_indices = [first_idx]
                    for idx in untrans[1:]:
                        if len(batch_indices) >= cur_limit:
                            break
                        if self.state.rows[idx]["kind"] != first_kind:
                            break
                        batch_indices.append(idx)

                    batch_rows = [dict(self.state.rows[i]) for i in batch_indices]

                    hist_cn = []
                    if first_kind == "MSG" and self.history_lines > 0:
                        for ci in range(max(0, first_idx - self.history_lines), first_idx):
                            prev_cn = self.state.rows[ci]["cn"]
                            if prev_cn:
                                hist_cn.append(prev_cn[:-2] if prev_cn.endswith("\\n") else prev_cn)

                glossary = self._collect_auto_glossary()
                updates, meta = translate_batch_stateless(
                    batch_rows=batch_rows,
                    history_cn=hist_cn,
                    glossary=glossary,
                    base_url=base_url,
                    model_name=model_name,
                    api_key=api_key,
                    temperature=self.temperature,
                )

                upd_map = {u["id"]: u["cn"] for u in updates}
                for row_obj in batch_rows:
                    if row_obj["id"] not in upd_map:
                        skipped_ids.add(row_obj["id"])

                if updates:
                    self.state.update_entries(updates, sanitize=True)

                with self.lock:
                    self.done_session += len(updates)
                    self.last_prompt_tokens = meta["prompt_tokens"]
                    if meta["tok_per_sec"] > 0:
                        self.last_tok_per_sec = meta["tok_per_sec"]
                    self.fallbacks += meta["fallbacks"]
                    for row_obj in batch_rows:
                        if row_obj["id"] in upd_map:
                            self.recent_pairs.append({
                                "id": row_obj["id"],
                                "jp": row_obj["jp"],
                                "cn": upd_map[row_obj["id"]],
                            })
                    self.message = (
                        f"翻译中 · 本次已完成 {self.done_session} 条"
                        + (f" · 跳过 {len(skipped_ids)} 条" if skipped_ids else "")
                        + (f" · 上批上下文 {self.last_prompt_tokens} tokens" if self.last_prompt_tokens else "")
                        + (f" · 生成速度 {self.last_tok_per_sec} tok/s" if self.last_tok_per_sec else "")
                    )

            with self.lock:
                if self.stop_event.is_set():
                    self.phase = "idle"
                    self.message = f"已暂停（本次已完成 {self.done_session} 条，已全部保存，随时可续翻）"
                else:
                    self.phase = "done"
                    skip_note = f"（另有 {len(skipped_ids)} 条异常行已跳过，可筛选「未翻译」人工微调）" if skipped_ids else ""
                    self.message = f"翻译完成！本次共处理 {self.done_session} 条{skip_note}。"
        except Exception as e:
            with self.lock:
                self.phase = "error"
                self.last_error = str(e)
                self.message = f"出错已暂停：{e}"
        finally:
            with self.lock:
                self.running = False
                self.stop_event.clear()
