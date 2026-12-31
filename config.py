"""配置层：读取 / 校验 / 保存 config.json，并把配置翻译成运行参数。

设计原则：
  * config.json 是页面维护的唯一配置源，字段与 modules.py 的 schema 一一对应；
  * 页面保存时先过 validate()，不合法直接拒绝，不让坏配置进运行进程；
  * game_auto.py 支持 --config，配置值写入 argparse 结果；命令行显式给出的
    同名参数优先，保证老的 run.sh 用法继续可用。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

import modules

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATS_PATH = ROOT / "flower_stats.json"

_VERSION = 2


# --------------------------------------------------------------------------
# 鲜花清单
# --------------------------------------------------------------------------

_stats_cache = {"mtime": None, "data": None}


def flower_stats(force: bool = False) -> dict:
    """读取 flower_stats.json（按 mtime 缓存），失败时返回空结构。

    force=True 时跳过缓存重新读文件，供控制台下拉实时取库存使用。
    """
    try:
        mtime = STATS_PATH.stat().st_mtime
    except OSError:
        return {}
    if not force and _stats_cache["mtime"] == mtime and _stats_cache["data"] is not None:
        return _stats_cache["data"]
    try:
        data = json.loads(STATS_PATH.read_text("utf-8"))
    except Exception:
        data = {}
    _stats_cache.update(mtime=mtime, data=data)
    return data


def flowers_by_quality(force: bool = False) -> dict:
    """{品质: [{"name": 名称, "iid": 花 id}, ...]}，只包含已拥有的鲜花"""
    data = flower_stats(force=force)
    out = {q: [] for q in modules.QUALITIES}
    for quality, items in (data.get("owned") or {}).items():
        bucket = out.setdefault(quality, [])
        for it in items or []:
            try:
                bucket.append({
                    "name": it.get("name") or "",
                    "iid": int(it.get("iid") or 0),
                    "lv": int(it.get("lv") or 0),
                    "growSec": int(it.get("growSec") or 0),
                    "growTime": it.get("growTime") or "",
                    "stock": it.get("stock"),
                    "perPlotHarvest": it.get("perPlotHarvest"),
                })
            except (TypeError, ValueError):
                continue
    return out


def flower_quality_counts(force: bool = False) -> dict:
    """{品质: 已拥有数量}，给「我的鲜花」卡片用"""
    counts = flower_stats(force=force).get("counts") or {}
    out = {}
    for q in modules.QUALITIES:
        c = counts.get(q) or {}
        out[q] = c.get("owned", 0)
    return out


def _name_to_iid() -> dict:
    mapping = {}
    for items in flowers_by_quality().values():
        for it in items:
            if it["name"]:
                mapping[it["name"]] = it["iid"]
    return mapping


def build_layout_plan(rows: list) -> tuple:
    """把页面上的 8 行布局登记转成 [(花 id, 地块数), ...]

    返回 (plan, errors)。名称不在已拥有清单里时记入 errors，由调用方决定
    是拒绝保存（页面）还是跳过该行（运行端兜底）。
    """
    mapping = _name_to_iid()
    if not mapping:
        # 还没生成 flower_stats.json：不做名称校验，运行端会按缺省花种植
        return [], []
    plan, errors, seen = [], [], {}
    for idx, row in enumerate(rows or [], 1):
        name = (row or {}).get("name") or ""
        plots = (row or {}).get("plots") or 0
        try:
            plots = int(plots)
        except (TypeError, ValueError):
            plots = 0
        if not name and plots <= 0:
            continue
        if not name:
            errors.append(f"第 {idx} 行：填了地块数但没有选择鲜花")
            continue
        if name not in mapping:
            errors.append(f"第 {idx} 行：鲜花「{name}」不在已拥有清单里")
            continue
        if plots <= 0:
            errors.append(f"第 {idx} 行：地块数需大于 0")
            continue
        fid = mapping[name]
        if fid in seen:
            errors.append(f"第 {idx} 行：鲜花「{name}」重复填写")
            continue
        seen[fid] = True
        plan.append({"fid": fid, "name": name, "plots": plots})
    return plan, errors


# --------------------------------------------------------------------------
# 读写
# --------------------------------------------------------------------------

def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load(path=None) -> dict:
    """读取配置并与默认值合并；文件不存在时返回默认配置"""
    p = Path(path) if path else CONFIG_PATH
    cfg = modules.default_config()
    try:
        raw = json.loads(p.read_text("utf-8"))
    except FileNotFoundError:
        return cfg
    except Exception:
        # 配置损坏时退回默认值，不阻塞启动（页面保存会原子覆盖）
        return cfg
    if not isinstance(raw, dict):
        return cfg
    return _deep_merge(cfg, raw)


def save(cfg: dict, path=None) -> None:
    """原子写入：先写临时文件再 os.replace，避免写一半掉电留坏文件"""
    p = Path(path) if path else CONFIG_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config.", suffix=".json", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


# --------------------------------------------------------------------------
# 校验
# --------------------------------------------------------------------------

_WINDOW_RE = re.compile(
    r"^\s*周([一二三四五六日天])\s*(\d{1,2}):(\d{2})\s*[–\-~至]\s*"
    r"周([一二三四五六日天])\s*(\d{1,2}):(\d{2})\s*$"
)
_HHMM_RE = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*$")


def parse_hhmm(text: str):
    """解析「00:00」「7:00」→ 当天分钟数，格式不合法返回 None"""
    m = _HHMM_RE.match(text or "")
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def parse_window(text: str):
    """解析「周二 09:00 – 周日 21:00」→ (开始(day,min), 结束(day,min))，失败返回 None

    day 用 Python weekday：周一=0 … 周日=6。
    """
    m = _WINDOW_RE.match(text or "")
    if not m:
        return None
    days = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
    sd, sh, sm, ed, eh, em = m.groups()
    sh, sm, eh, em = int(sh), int(sm), int(eh), int(em)
    if not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59):
        return None
    return (days[sd], sh * 60 + sm), (days[ed], eh * 60 + em)


def _int(value, default, lo, hi):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _land_total() -> int:
    """当前拥有的地块总数（挂机每轮写入 land_state.json；读不到时返回 0 表示不校验）"""
    try:
        data = json.loads((ROOT / "land_state.json").read_text(encoding="utf-8"))
        return int(data.get("total") or 0)
    except Exception:
        return 0


def validate(cfg: dict) -> tuple:
    """返回 (清洗后的配置, {字段路径: 错误信息})；errors 为空表示可以保存"""
    clean = modules.default_config()
    errors = {}
    src_mods = (cfg or {}).get("modules") or {}

    for m in modules.MODULES:
        mid = m["id"]
        src = src_mods.get(mid) or {}
        dst = clean["modules"][mid]
        if not m.get("no_switch"):
            dst["enabled"] = bool(src.get("enabled", dst["enabled"]))
        elif m.get("custom") == "quality":
            dst["enabled"] = True
        for p in m.get("params", []):
            key = p["key"]
            val = src.get(key, p.get("default"))
            path = f"modules.{mid}.{key}"
            typ = p["type"]
            if typ == "number":
                dst[key] = _int(val, p.get("default", 0), p.get("min", 0), p.get("max", 10 ** 9))
            elif typ == "switch":
                dst[key] = bool(val)
            elif typ in ("radio", "select"):
                allowed = [o[0] for o in p.get("options") or []]
                if val not in allowed:
                    errors[path] = f"取值必须是：{'、'.join(allowed)}"
                else:
                    dst[key] = val
            elif typ == "text":
                dst[key] = str(val or "")
            elif typ == "flower_name":
                dst[key] = str(val or "")
            elif typ == "chips":
                items = p.get("items") or []
                allowed = [it["value"] for it in items]
                values = val if isinstance(val, list) else []
                picked, bad = [], []
                for v in values:
                    if v in allowed:
                        if v not in picked:
                            picked.append(v)
                    else:
                        bad.append(str(v))
                if bad:
                    errors[path] = f"包含未知类型：{'、'.join(bad)}"
                if not picked:
                    errors[path] = "至少选择一项"
                dst[key] = picked
            elif typ == "flower_rows":
                rows = val if isinstance(val, list) else []
                out_rows = []
                for i in range(p.get("rows") or 8):
                    row = rows[i] if i < len(rows) and isinstance(rows[i], dict) else {}
                    q = row.get("quality") or ""
                    if q and q not in modules.QUALITIES:
                        errors[f"{path}.{i}.quality"] = "未知品质"
                        q = ""
                    plots = _int(row.get("plots", 0), 0, 0, 999)
                    out_rows.append({"quality": q, "name": row.get("name") or "", "plots": plots})
                dst[key] = out_rows
                plan, plan_errors = build_layout_plan(out_rows)
                if plan_errors:
                    for e in plan_errors:
                        errors[path] = e
                elif len(plan) > 0 and sum(x["plots"] for x in plan) > 999:
                    errors[path] = "地块总数过大"
            else:
                dst[key] = val

    # 跨字段规则
    garden = clean["modules"]["garden"]
    if garden["mode"] == "stock" and garden["plant_under"] <= 0:
        errors["modules.garden.plant_under"] = "补库存模式需要填写大于 0 的阈值"
    if garden["mode"] == "layout":
        plan, plan_errors = build_layout_plan(garden["layout"])
        if plan_errors:
            # 行级错误（未选鲜花 / 不在已拥有清单 / 地块数为 0）优先保留，
            # 不要被下面的汇总检查覆盖成笼统提示
            for e in plan_errors:
                errors.setdefault("modules.garden.layout", e)
        elif not plan:
            errors["modules.garden.layout"] = "布局登记至少填写一行鲜花与地块数"
        else:
            # 种花按 4 块一组：每个品种的地块数必须是 4 的倍数
            odd = [x for x in plan if int(x.get("plots") or 0) % 4]
            total = _land_total()
            plots_sum = sum(int(x.get("plots") or 0) for x in plan)
            if odd:
                errors["modules.garden.layout"] = "布局登记每个品种的地块数必须是 4 的倍数"
            elif total and plots_sum > total:
                errors["modules.garden.layout"] = (
                    f"布局登记地块总数 {plots_sum} 超过已拥有地块数 {total}")

    race = clean["modules"]["race"]
    if parse_window(race["window"]) is None:
        errors["modules.race.window"] = "格式应为：周二 09:00 – 周日 21:00"

    night = clean["modules"]["night"]
    night_start, night_end = parse_hhmm(night["start"]), parse_hhmm(night["end"])
    if night_start is None:
        errors["modules.night.start"] = "格式应为 HH:MM，例如 00:00"
    if night_end is None:
        errors["modules.night.end"] = "格式应为 HH:MM，例如 07:00"
    if night_start is not None and night_start == night_end:
        errors["modules.night.end"] = "结束时间不能与开始时间相同"

    residents = clean["modules"]["residents"]
    if residents["order_max"] <= 0:
        errors["modules.residents.order_max"] = "订单上限需大于 0"

    clean["version"] = 1
    clean["config_version"] = _VERSION
    return clean, errors


# --------------------------------------------------------------------------
# 配置 → argparse
# --------------------------------------------------------------------------

def _cli_given(argv, *names) -> bool:
    """命令行里是否显式出现过某个开关（含 --no-xxx 形式）"""
    for a in argv or ():
        for n in names:
            if a == n or a.startswith(n + "="):
                return True
    return False


def apply(args, cfg: dict, argv=()) -> None:
    """把配置写入 argparse.Namespace；命令行显式给出的同名参数优先"""
    mods = cfg.get("modules") or {}

    def mod(mid):
        return mods.get(mid) or {}

    if not _cli_given(argv, "--interval"):
        args.interval = float(mod("poll").get("interval") or 30)

    # 夜间低写入：0:00-7:00 只收成熟鲜花，其余写操作推迟到白天
    n = mod("night")
    args.night = bool(n.get("enabled", True))
    args.night_start = str(n.get("start") or "00:00")
    args.night_end = str(n.get("end") or "07:00")
    args.night_interval = float(n.get("interval") or 240)
    args.night_plant = bool(n.get("plant", True))
    args.night_orders = bool(n.get("orders", True))
    args.night_guild = bool(n.get("guild", True))
    args.night_race = bool(n.get("race", False))
    args.night_rack = bool(n.get("rack", True))
    args.night_daily = bool(n.get("daily", True))
    args.night_pearl = bool(n.get("pearl", True))
    args.night_frd_steal = bool(n.get("frd_steal", True))
    args.night_game = bool(n.get("game", False))

    # 基础
    g = mod("garden")
    if not _cli_given(argv, "--garden", "--no-garden"):
        args.garden = bool(g.get("enabled", True))
    if not _cli_given(argv, "--plant-under"):
        args.plant_under = int(g.get("plant_under") or 0) if g.get("mode") == "stock" else 0
    if not _cli_given(argv, "--plant-layout"):
        plan, _ = build_layout_plan(g.get("layout") or []) if g.get("mode") == "layout" else ([], [])
        args.layout_plan = plan
    if not _cli_given(argv, "--plant-mode"):
        args.plant_mode = str(g.get("mode") or "layout")
    if not _cli_given(argv, "--default-mode"):
        mode = str(g.get("default_mode") or "flower")
        args.default_mode = mode if mode in ("flower", "empty") else "flower"
    # 缺省种植鲜花：品质 + 名称 → 花 id（只从已拥有的鲜花里选）
    if not _cli_given(argv, "--default-flower"):
        iid = 0
        for it in flowers_by_quality().get(g.get("default_quality") or "") or []:
            if it.get("name") == (g.get("default_name") or ""):
                iid = int(it.get("iid") or 0)
                break
        if iid:
            args.default_flower = iid
    if not _cli_given(argv, "--free-speedup"):
        # 免费加速窗口固定 60 秒（游戏配置），配置里只保留开/关
        args.free_speedup = 60 if g.get("free_speedup", True) else 0
    if not _cli_given(argv, "--water", "--no-water"):
        args.water = bool(g.get("water", True))

    # 基础：我的水滴（收桶补水）
    w = mod("water")
    if not _cli_given(argv, "--water-drops", "--no-water-drops"):
        args.water_drops = bool(w.get("enabled", True))
    if not _cli_given(argv, "--water-ad", "--no-water-ad"):
        args.water_ad = bool(w.get("ad", True))
    if not _cli_given(argv, "--water-keep-ad", "--no-water-keep-ad"):
        args.water_keep_ad = bool(w.get("keep_ad", True))
    if not _cli_given(argv, "--water-free", "--no-water-free"):
        args.water_free = bool(w.get("free", True))


    # 好友鲜花摘取（默认关闭：写操作，需手动开启）
    fs = mod("frdSteal")
    if not _cli_given(argv, "--frd-steal", "--no-frd-steal"):
        args.frd_steal = bool(fs.get("enabled", False))
    args.frd_steal_lands = int(fs.get("landsPerFriend") or 10)
    args.frd_steal_friends = int(fs.get("maxFriends") or 5)
    args.frd_steal_gap_min = float(fs.get("gapMin") or 8)
    args.frd_steal_gap_max = float(fs.get("gapMax") or 12)

    # 分享奖励：等级提升(4) / 新花艺(6) / 培育成功(7) 的纯分享奖励自动领取
    sr = mod("shareReward")
    if not _cli_given(argv, "--share-reward", "--no-share-reward"):
        args.share_reward = bool(sr.get("enabled", True))
    args.share_reward_max = int(sr.get("maxPerRound") or 2)
    args.share_reward_gap_min = float(sr.get("gapMin") or 15)
    args.share_reward_gap_max = float(sr.get("gapMax") or 20)

    # 订单
    o = mod("orders")
    if not _cli_given(argv, "--orders", "--no-orders"):
        args.orders = bool(o.get("enabled", True))
    if not _cli_given(argv, "--order-max"):
        args.order_max = int(o.get("order_max") or 3)
    if not _cli_given(argv, "--customer-num-min"):
        # 只接花艺数量大于该值的订单：0 表示不限制（1~9 个花艺的订单都做）
        args.customer_num_min = max(0, min(9, int(o.get("num_min") or 0)))

    r = mod("residents")
    if not _cli_given(argv, "--residents", "--no-residents"):
        args.residents = bool(r.get("enabled", True))
    if not _cli_given(argv, "--resident-order-max"):
        args.resident_order_max = int(r.get("order_max") or 3)
    if not _cli_given(argv, "--resident-types"):
        args.resident_types = list(r.get("types") or [])
    # 居民团体单是居民订单的一种，跟着居民订单的类型选择启停
    if not _cli_given(argv, "--team", "--no-team"):
        args.team = bool(r.get("enabled", True) and "team" in args.resident_types)

    # 经营：花架
    k = mod("racks")
    if not _cli_given(argv, "--racks", "--no-racks"):
        args.racks = bool(k.get("enabled", True))
    if not _cli_given(argv, "--rack-num"):
        args.rack_num = int(k.get("rack_num") or 0)
    if not _cli_given(argv, "--rack-ad-on"):
        args.rack_ad_on = k.get("ad_on_mode") or "auto"

    # 经营：珍珠
    p = mod("pearls")
    if not _cli_given(argv, "--pearls", "--no-pearls"):
        args.pearls = bool(p.get("enabled", True))
    if not _cli_given(argv, "--pearl-source"):
        args.pearl_source = p.get("source") or "world"
    if not _cli_given(argv, "--pearl-max-hire"):
        args.pearl_max_hire = int(p.get("max_hire") or 3)
    if not _cli_given(argv, "--pearl-draw-budget"):
        args.pearl_draw_budget = int(p.get("draw_budget") or 10000)

    # 游戏：巧手烹糕
    fe = mod("feast")
    if not _cli_given(argv, "--feast", "--no-feast"):
        args.feast = bool(fe.get("enabled", True))
    if not _cli_given(argv, "--feast-times"):
        args.feast_times = int(fe.get("times") or 0)
    if not _cli_given(argv, "--feast-reserve"):
        args.feast_reserve = int(fe.get("reserve") or 0)

    # 公会
    u = mod("guild")
    if not _cli_given(argv, "--guild", "--no-guild"):
        args.guild = bool(u.get("enabled", True))
    if not _cli_given(argv, "--guild-interval"):
        args.guild_interval = int(u.get("interval") or 120)

    race = mod("race")
    if not _cli_given(argv, "--race", "--no-race"):
        args.race = bool(race.get("enabled", True))
    if not _cli_given(argv, "--race-auto-take", "--no-race-auto-take"):
        args.race_auto_take = bool(race.get("auto_take", True))
    if not _cli_given(argv, "--race-score"):
        args.race_score = int(race.get("score_min") or 20)
    if not _cli_given(argv, "--race-types"):
        args.race_types = [int(x) for x in (race.get("types") or [])]
    if not _cli_given(argv, "--race-window"):
        args.race_window = race.get("window") or "周二 09:00 – 周日 21:00"

    # 其他
    a = mod("ads")
    if not _cli_given(argv, "--ads", "--no-ads"):
        args.ads = bool(a.get("enabled", True))
    if not _cli_given(argv, "--ads-daily", "--no-ads-daily"):
        args.ads_daily = bool(a.get("daily_ad", True))
    if not _cli_given(argv, "--ads-notice", "--no-ads-notice"):
        args.ads_notice = bool(a.get("notice", True))
    if not _cli_given(argv, "--ads-wish", "--no-ads-wish"):
        args.ads_wish = bool(a.get("wish", True))
