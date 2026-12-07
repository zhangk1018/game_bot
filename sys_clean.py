"""系统清理：清掉 .chrome-profile 里可再生、无用的缓存与日志。

只删白名单目录，绝不动登录与配置数据：
    Cookies / Login Data / Local Storage / Session Storage / Preferences /
    Extensions / Web Applications / IndexedDB 等一律保留。

两种级别：
    safe（默认）  浏览器缓存、组件与遥测、崩溃转储、日志
    deep          额外清站点文件缓存（File System）和 Chrome 下载的 AI 模型

用法：
    python sys_clean.py --scan            只统计占用，不删除
    python sys_clean.py --clean           标准清理
    python sys_clean.py --clean --deep    深度清理
"""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILE_DIR = Path(os.environ.get("GAME_BOT_PROFILE", ROOT / ".chrome-profile"))

# 白名单：相对 profile 根目录。level=safe 为标准清理，deep 需显式开启。
CATEGORIES = [
    {
        "id": "cache",
        "label": "浏览器缓存",
        "level": "safe",
        "paths": [
            "Default/Cache",
            "Default/Code Cache",
            "Default/GPUCache",
            "Default/DawnWebGPUCache",
            "Default/DawnGraphiteCache",
            "Default/ShaderCache",
            "Default/GrShaderCache",
            "Default/Media Cache",
            "Default/Service Worker/ScriptCache",
            "GPUPersistentCache",
            "GraphiteDawnCache",
        ],
    },
    {
        "id": "component",
        "label": "组件与遥测",
        "level": "safe",
        "paths": [
            "component_crx_cache",
            "extensions_crx_cache",
            "CertificateRevocation",
            "BrowserMetrics",
            "BrowserMetrics-spare.pma",
            "DeferredBrowserMetrics",
            "segmentation_platform",
            "ActorSafetyLists",
            "Safe Browsing",
            "Subresource Filter",
            "PKIMetadata",
            "Crowd Deny",
            "ZxcvbnData",
            "OptimizationHints",
            "TrustTokenKeyCommitments",
            "SafetyTips",
        ],
    },
    {
        "id": "crash",
        "label": "崩溃与日志",
        "level": "safe",
        "paths": ["Crashpad/reports", "chrome_debug.log"],
        "globs": ["*.dmp", "Default/*.dmp", "Default/*.log", "Default/LOG"],
    },
    {
        "id": "site",
        "label": "站点文件缓存",
        "level": "deep",
        "paths": ["Default/File System"],
    },
    {
        "id": "ai",
        "label": "AI 模型（可重新下载）",
        "level": "deep",
        "paths": [
            "OptGuideOnDeviceModel",
            "OptGuideOnDeviceClassifierModel",
            "optimization_guide_model_store",
            "OnDeviceHeadSuggestModel",
            "OptimizationGuideModelsManifest",
        ],
    },
    {
        "id": "media",
        "label": "语音与 DRM 组件",
        "level": "deep",
        "paths": ["WasmTtsEngine", "WidevineCdm"],
    },
]

_LOCK = threading.Lock()


def _size(path: Path) -> int:
    """目录/文件占用字节数，读不到的跳过"""
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.stat().st_size
        if not path.is_dir():
            return 0
    except OSError:
        return 0
    total = 0
    for base, _dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    return total


def _targets(profile: Path, cat: dict) -> list[Path]:
    out = [profile / rel for rel in cat.get("paths", [])]
    for pat in cat.get("globs", []):
        try:
            out.extend(profile.glob(pat))
        except OSError:
            pass
    return out


def _cat_size(profile: Path, cat: dict) -> int:
    seen = set()
    total = 0
    for p in _targets(profile, cat):
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        total += _size(p)
    return total


def _safe_target(profile: Path, path: Path) -> bool:
    """确保目标一定在 profile 目录内，避免误删"""
    try:
        root = profile.resolve()
        target = path.resolve()
        return target != root and root in target.parents
    except OSError:
        return False


def scan(profile: Path | str = PROFILE_DIR) -> dict:
    """统计配置目录总占用与各分类可清理大小"""
    profile = Path(profile)
    if not profile.is_dir():
        return {"ok": False, "error": f"配置目录不存在：{profile}"}
    cats = []
    for c in CATEGORIES:
        size = _cat_size(profile, c)
        cats.append({
            "id": c["id"],
            "label": c["label"],
            "level": c["level"],
            "size": size,
        })
    return {
        "ok": True,
        "profile": str(profile),
        "total": _size(profile),
        "cleanable": sum(x["size"] for x in cats),
        "categories": cats,
        "ts": int(time.time()),
    }


def clean(profile: Path | str = PROFILE_DIR, deep: bool = False,
          categories: list[str] | None = None) -> dict:
    """执行清理；返回实际释放量。默认只清 safe 分类。"""
    profile = Path(profile)
    if not profile.is_dir():
        return {"ok": False, "error": f"配置目录不存在：{profile}"}
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "error": "上一次清理还没完成，请稍候"}

    try:
        picked = [c for c in CATEGORIES if deep or c["level"] == "safe"]
        if categories:
            wanted = set(categories)
            picked = [c for c in picked if c["id"] in wanted]

        before = {c["id"]: _cat_size(profile, c) for c in picked}
        errors: list[str] = []
        removed = 0
        for c in picked:
            for p in _targets(profile, c):
                if not p.exists() or p.is_symlink():
                    continue
                if not _safe_target(profile, p):
                    continue
                try:
                    if p.is_dir():
                        shutil.rmtree(p)
                    else:
                        p.unlink()
                    removed += 1
                except OSError as e:
                    errors.append(f"{p.relative_to(profile)}: {e.strerror or e}")
        after = {c["id"]: _cat_size(profile, c) for c in picked}
        freed = sum(max(0, before[c["id"]] - after[c["id"]]) for c in picked)

        return {
            "ok": True,
            "deep": bool(deep),
            "freed": freed,
            "removed": removed,
            "errors": errors[:20],
            "error_count": len(errors),
            "categories": [
                {"id": c["id"], "label": c["label"],
                 "size": after[c["id"]], "freed": max(0, before[c["id"]] - after[c["id"]])}
                for c in picked
            ],
            "profile": str(profile),
            "ts": int(time.time()),
        }
    finally:
        _LOCK.release()


def human(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def main(argv: list[str]) -> int:
    args = set(argv[1:])
    profile = PROFILE_DIR
    for i, a in enumerate(argv):
        if a == "--profile" and i + 1 < len(argv):
            profile = Path(argv[i + 1])

    info = scan(profile)
    if not info.get("ok"):
        print(info.get("error"))
        return 1
    print(f"配置目录：{info['profile']}")
    print(f"总占用：{human(info['total'])}，可清理：{human(info['cleanable'])}")
    for c in info["categories"]:
        tag = "深度" if c["level"] == "deep" else "标准"
        print(f"  [{tag}] {c['label']}: {human(c['size'])}")

    if "--clean" not in args:
        return 0
    res = clean(profile, deep="--deep" in args)
    if not res.get("ok"):
        print(f"清理失败：{res.get('error')}")
        return 1
    print(f"已释放 {human(res['freed'])}，删除 {res['removed']} 项")
    if res["errors"]:
        print(f"被占用/跳过 {res['error_count']} 项：")
        for e in res["errors"]:
            print(f"  {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
