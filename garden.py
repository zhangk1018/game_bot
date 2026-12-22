"""功能模块 1：种花、浇花、收花。

空地统一按地号从小到大分配：公会竞赛鲜花任务优先，其次按布局登记或补库存种植；
补库存补满后的剩余空地可选择种缺省花或保留。两种模式都走系统批量种（不分轮、不设上限）。
"""

from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path

import core
import fml_race
import water_drops

# 鲜花统计：含每种花的等级与每块地预计收获朵数
STATS_FILE = Path(__file__).resolve().parent / "flower_stats.json"
# 页面配置：读取补库存阈值（工会竞赛升级鲜花后同步库存时没有 args 可用）
CONFIG_FILE = Path(__file__).resolve().parent / "config.json"
# 当前拥有的地块总数（挂机每轮写入，布局登记保存时校验各品种地块数之和）
LAND_STATE_FILE = Path(__file__).resolve().parent / "land_state.json"
# 当前地块使用情况：按鲜花品种汇总地块数、成熟时间与最早剩余时间（控制台展示）
LAND_USAGE_FILE = Path(__file__).resolve().parent / "land_usage_state.json"
# 加速卡相关状态：今日全部加速已用次数 + 拥有的加速卡张数（控制台展示）
SPEED_STATE_FILE = Path(__file__).resolve().parent / "garden_speed_state.json"
SPEED_SHARE_LIMIT = 6       # 全部加速（看广告养花视频加速）每天 6 次
# 账户余额：金币(11)、元宝(1)、加速卡(1001)、花坊币(1002)、珍珠(1006)
ACCOUNT_JS = """
() => {
  try {
    const u = document.getElementById('game-iframe').contentWindow.G.usrCtrl;
    const n = (i) => { try { return Number(u.getItemNum(i) || 0); } catch (e) { return 0; } };
    return { ok: true, coin: n(11), yuanbao: n(1), card: n(1001),
             flowerCoin: n(1002), pearl: n(1006) };
  } catch (e) { return { ok: false }; }
}
"""
# 当前场景判定：用户可能正在图鉴/商店/竞赛等页面浏览，此时不要抢回主场景
SCENE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const cc = W && W.cc;
  if (!cc) return { ok: false };
  const shell = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell');
  if (!shell) return { ok: true, atHome: false, loading: true, scenes: [] };
  const scenes = shell.children.filter(n => n.activeInHierarchy).map(n => n.name);
  const disp = 'Canvas/root/safeRoot/uiStage/contentSceneShell/contentScene/tray_display/';
  const loading = !!(cc.find(disp + 'module_IndexEnter') || cc.find(disp + 'module_IndexLoading'));
  return { ok: true, atHome: scenes.indexOf('PHomeScene') >= 0, loading, scenes };
}
"""
# 今日「全部加速卡」已用次数：c_share id=3（sharingPlantSpeed），shareCnt 每天归零
SHARE_USED_JS = """
() => {
  try {
    const W = document.getElementById('game-iframe').contentWindow;
    const mb = W.G.shareMgr.getMb(3);
    return { ok: !!mb, cnt: Number((mb && mb.shareCnt) || 0) };
  } catch (e) { return { ok: false }; }
}
"""
# 控制台「立即成熟」按钮：写请求文件，由挂机下一轮执行（内容 {"at": 时间戳, "mode": "all"/"card"}）
RIPEN_REQUEST_FILE = Path(__file__).resolve().parent / "ripen.request"
# 控制台「地块使用-加速」按钮：写请求文件，由挂机下一轮用加速卡催熟指定品种
FLOWER_SPEED_REQUEST_FILE = Path(__file__).resolve().parent / "garden_flower_speed.request"
# 缺省花：水蓝球根海棠（花 id 23632，种子 id 21632），剩余空地统一种它
DEFAULT_FLOWER_ID = 23632
DEFAULT_FLOWER_NAME = "水蓝球根海棠"
# 竞赛鲜花需求的签名：同一批任务只在开始/变化时提示一次，避免每轮刷屏
_RACE_DEMAND_SIG = None
# 「地里产量已够、无需补种」的签名：同一组缺口只提示一次
_RACE_COVERED_SIG = None
# 补库存计划只在本次运行第一次输出，避免每轮重复刷同样的缺口
_STOCK_PLAN_LOGGED = False
# 「保留空地」提示只在本次运行输出一次，避免每轮刷屏
_RESERVE_EMPTY_LOGGED = False
# 「没有空地」只在缺地状态开始时提示一次，避免每个品种每轮重复刷屏
_LAYOUT_SHORTAGE_LOGGED = False

LAND_GROUP = (
    "Canvas/root/safeRoot/uiStage/contentSceneShell/PHomeScene/"
    "tray_background/module_FarmMap/$skin-FarmMap/scr_map/content/grp_ele/grp_land"
)

OP_PLANT, OP_WATER, OP_HARVEST = 1, 2, 3
# 免费加速窗口：剩余时间 ≤ 该秒数时游戏允许免费加速（对应 c_gameCfg.$freeSpeedUp）
FREE_SPEEDUP_SEC = 60

# 场景让路：用户在其它页面浏览时不再强行 pop 回主场景，只在鲜花「该处理」时返回。
# 到期时间由每次成功扫描的地块推算并持久化，重启后仍有效。
DUE_STATE_FILE = Path(__file__).resolve().parent / "garden_due_state.json"
AWAY_GRACE_SEC = 60        # 到了成熟时间先等 60 秒，用户还没回主场景才切回去
AWAY_IDLE_SEC = 900        # 缺水/空地这类非收获事项：让路时最多等 15 分钟再处理
AWAY_BACKOFF_SEC = 1800    # 兜底：连续让路超过 30 分钟，强制回一次主场景
_due_at = 0.0              # 下一次需要回主场景的时间（unix 秒，0 表示未知）
# 收获节奏与轮询间隔解耦：记录下一块花成熟的时间，上层据此提前唤醒、立即收获
HARVEST_RETRY_SEC = 5.0    # 已过成熟时间却没收到：按该间隔重试，避免空转/频繁请求
_harvest_due_at = 0.0      # 下一块鲜花成熟时间（unix 秒，0 表示没有待收/生长中的花）
_away_since = 0.0          # 本轮让路的起点；0 表示当前在主场景
_away_scene = ""           # 让路时用户所在的场景名，仅用于日志

# 竞赛占用中的地块 → 竞赛花 id（仅内存，用于收获后刷新任务进度）
_race_lands: dict[str, int] = {}
# 竞赛种植期间标记，用于在竞赛结束时输出一次恢复提示
_race_active = False
# 上一次输出的地块状态摘要，状态没变化就不重复打印
_last_land_key = None
# 本轮提交过收获的地块名：服务端推送有延迟，种植前要等它们落定
_HARVEST_NAMES: list[str] = []
# 「同批地块还没全部进入免费窗口」只提示一次，避免每轮刷屏
_FREE_SPLIT_LOGGED = False

# 免费加速最小间隔：每 30 秒一轮都触发会让服务端看到远超人类的操作频率
FREE_GAP_SEC = 60.0
_last_free_ts = 0.0

# 「全部加速（看广告）」限流：游戏本身每天只有少数几次，狂点会被判第三方工具
RIPEN_AD_DAILY_MAX = 6
RIPEN_AD_GAP_SEC = 60.0     # 两次之间至少间隔 60 秒（与人工连续使用全熟卡的节奏一致）
_ripen_ad = {"date": "", "count": 0, "last": 0.0}


def _prune_race_lands(lands: list[dict], race_lands: dict[str, int]) -> None:
    """竞赛花已收获/被替换的地块，从竞赛占用表移除"""
    for x in lands:
        fid = race_lands.get(x["name"])
        if fid and (x.get("flowerId") or 0) != fid:
            race_lands.pop(x["name"], None)


def _log_race_restore(demand: dict, race_lands: dict[str, int]) -> None:
    """竞赛任务结束（不再有鲜花需求）时提示一次：地块回到常规种植规则"""
    global _race_active
    if demand:
        _race_active = True
    elif _race_active:
        _race_active = False
        if race_lands:
            core.log(f"竞赛种植结束：{len(race_lands)} 块竞赛地块恢复常规种植", mod="公会竞赛")


def is_mature(x: dict) -> bool:
    """成熟判定：服务端已给 state=3，或本地倒计时已到头（state 仍是 2 表示推送还没到）"""
    if x.get("state") == 3:
        return True
    left = x.get("leftSec")
    return x.get("state") == 2 and left is not None and left <= 0


# 收获前等服务端成熟推送的最长时间：本地倒计时已到、推送还没到时先短等
SERVER_PUSH_WAIT = 3.0


def wait_push(page, lands: list[dict], timeout: float = SERVER_PUSH_WAIT) -> list[dict]:
    """收获前优先等服务端把成熟状态推下来。

    本地倒计时已到（state=2、leftSec≤0）但服务端还没推 state=3 时先短等重读。
    凭本地估算立刻发收获请求，服务端多半回「未生效」，等于白多一次写请求。
    """
    if any(x["state"] == 3 for x in lands):
        return lands
    if not any(x["state"] == 2 and is_mature(x) for x in lands):
        return lands
    latest = lands
    end = time.time() + timeout
    while not core.STOP and time.time() < end:
        page.wait_for_timeout(300)
        latest = read_lands(page).get("lands") or latest
        if any(x["state"] == 3 for x in latest):
            break
        if not any(x["state"] == 2 and is_mature(x) for x in latest):
            break
    return latest


def flower_meta() -> dict[int, dict]:
    """读取 flower_stats.json 的 owned：{花 id: {name, lv, perPlotHarvest}}"""
    try:
        data = json.loads(STATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    meta: dict[int, dict] = {}
    for q, items in (data.get("owned") or {}).items():
        for it in items or []:
            try:
                iid = int(it["iid"])
            except (KeyError, TypeError, ValueError):
                continue
            it["quality"] = q          # 供库存模式按品质低→高排序（只在内存里）
            meta[iid] = it
    return meta


def write_land_usage(lands: list[dict]) -> dict:
    """按鲜花品种汇总当前地块使用情况，写入 land_usage_state.json

    rows: [{flowerId, name, plots, growSec, growTime, remainingSec, leftCnt}]
    remainingSec 取该品种所有生长中地块里最早的剩余秒数（已成熟为 0）。
    leftCnt 取该品种所有地块里的最小剩余收获次数（frequencys - harvestCnt），
    含义是"最早耗尽的那块地还能收几次"（含当前这次）。
    """
    meta = flower_meta()
    groups: dict[int, dict] = {}
    for x in lands or []:
        st = x.get("state")
        fid = x.get("flowerId")
        if st in (None, 0) or not fid:
            continue          # 空地或服务端数据未同步
        try:
            fid = int(fid)
        except (TypeError, ValueError):
            continue
        m = meta.get(fid) or {}
        row = groups.setdefault(fid, {
            "flowerId": fid,
            "name": m.get("name") or f"花 {fid}",
            "growSec": int(m.get("growSec") or 0),
            "growTime": m.get("growTime") or "",
            "plots": 0,
            "remainingSec": None,
            "leftCnt": None,
        })
        row["plots"] += 1
        # 剩余收获次数：JS 侧已按公式 frequencys - harvestCnt 算好
        rh = x.get("remainingHarvest")
        if rh is not None:
            try:
                rh = int(rh)
            except (TypeError, ValueError):
                rh = None
        if rh is not None:
            row["leftCnt"] = rh if row["leftCnt"] is None else min(row["leftCnt"], rh)
        if st == 3 or is_mature(x):
            left = 0
        elif st == 2:
            left = x.get("leftSec")
        else:
            left = None
        if left is not None:
            left = max(0, int(left))
            if row["remainingSec"] is None or left < row["remainingSec"]:
                row["remainingSec"] = left
    rows = sorted(groups.values(),
                  key=lambda r: (r["remainingSec"] is None,
                                 r["remainingSec"] or 0, r["name"]))
    data = {
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "total": len(lands or []),
        "rows": rows,
    }
    try:
        tmp = LAND_USAGE_FILE.with_name(LAND_USAGE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, LAND_USAGE_FILE)
    except OSError as e:
        core.log(f"地块使用情况写入失败：{e}")
    return data


_land_total_cached = None


def write_land_total(total: int) -> None:
    """把当前拥有的地块总数写入 land_state.json，供布局登记校验使用"""
    global _land_total_cached
    total = int(total or 0)
    if total <= 0 or total == _land_total_cached:
        return
    _land_total_cached = total
    try:
        LAND_STATE_FILE.write_text(json.dumps(
            {"total": total, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")},
            ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as e:
        core.log(f"地块总数写入失败：{e}")


def read_speed_state() -> dict:
    try:
        data = json.loads(SPEED_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_speed_state(update: dict) -> None:
    data = read_speed_state()
    data.update(update)
    data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        SPEED_STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    except OSError as e:
        core.log(f"加速卡状态写入失败：{e}")


def note_share_used(n: int = 1) -> None:
    """全部加速（看广告）成功一次，累计今日已用次数"""
    prev = read_speed_state()
    today = time.strftime("%Y-%m-%d")
    used = int(prev.get("share_used") or 0) if prev.get("date") == today else 0
    used = min(SPEED_SHARE_LIMIT, used + n)
    _write_speed_state({"date": today, "share_used": used,
                        "share_limit": SPEED_SHARE_LIMIT,
                        "card_num": int(prev.get("card_num") or 0)})


def sync_speed_state(page) -> None:
    """同步账户余额（金币/元宝/加速卡/花坊币/珍珠）与今日全部加速已用次数。

    已用次数以游戏侧 `shareMgr.getMb(3).shareCnt` 为准（手机端用过的也算进来），
    读不到时退回本地累计值；跨天时游戏计数会自然归零。
    """
    try:
        acc = page.evaluate(ACCOUNT_JS) or {}
    except Exception:
        acc = {}
    try:
        sb = page.evaluate(SHARE_USED_JS) or {}
    except Exception:
        sb = {}
    prev = read_speed_state()
    today = time.strftime("%Y-%m-%d")
    used = int(prev.get("share_used") or 0) if prev.get("date") == today else 0
    if sb.get("ok"):
        used = max(0, min(SPEED_SHARE_LIMIT, int(sb.get("cnt") or 0)))
    # 读不到余额时保留上一次的值，避免断线瞬间显示成 0
    ok = bool(acc.get("ok"))
    def _num(key, fallback_key):
        if ok:
            return int(acc.get(key) or 0)
        return int(prev.get(fallback_key) or 0)
    card = _num("card", "card_num")
    coin = _num("coin", "coin")
    yuanbao = _num("yuanbao", "yuanbao")
    flower_coin = _num("flowerCoin", "flower_coin")
    pearl = _num("pearl", "pearl")
    if (prev.get("date") != today or prev.get("card_num") != card
            or prev.get("share_used") != used or prev.get("coin") != coin
            or prev.get("yuanbao") != yuanbao or prev.get("flower_coin") != flower_coin
            or prev.get("pearl") != pearl):
        _write_speed_state({"date": today, "share_used": used,
                            "share_limit": SPEED_SHARE_LIMIT, "card_num": card,
                            "coin": coin, "yuanbao": yuanbao,
                            "flower_coin": flower_coin, "pearl": pearl})


def round4(n: int) -> int:
    """种植地块数统一向上取 4 的倍数：种花必须按 4 块一组"""
    n = int(n or 0)
    return ((n + 3) // 4) * 4


def per_plot_harvest(fid: int, meta: dict[int, dict]) -> int:
    """每块地预计收获朵数：优先统计里的 perPlotHarvest，其次按等级规则，最后按 1"""
    it = meta.get(fid) or {}
    v = it.get("perPlotHarvest")
    if v:
        try:
            return max(1, int(v))
        except (TypeError, ValueError):
            pass
    lv = it.get("lv")
    if isinstance(lv, int):
        if lv >= 20:
            return 25
        if lv >= 17:
            return 20
        if lv >= 16:
            return 16
        if lv >= 11:
            return 12
        return 1
    return 12


FLOWER_COUNTS_JS = """
(fids) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const u = G.usrCtrl, D = G.D;
  const out = {};
  for (const fid of fids) {
    let num = 0, seed = 0, seedId = 0;
    try { num = u.getItemNum(fid) || 0; } catch (e) {}
    try { seedId = (D.c_flower(fid) || {}).seedId || 0; } catch (e) {}
    try { if (seedId) seed = u.getItemNum(seedId) || 0; } catch (e) {}
    out[fid] = { num: num, seed: seed, seedId: seedId };
  }
  return out;
}
"""


def flower_counts(page, fids) -> dict[int, dict]:
    """读取每种花的仓库数量与剩余种子数：{花 id: {num, seed, seedId}}"""
    if not fids:
        return {}
    try:
        raw = page.evaluate(FLOWER_COUNTS_JS, list(fids)) or {}
    except Exception:
        return {}
    out: dict[int, dict] = {}
    for k, v in raw.items():
        try:
            out[int(k)] = v or {}
        except (TypeError, ValueError):
            continue
    return out


def write_stats_plan(counts: dict[int, dict], target: int) -> None:
    """把现有库存与按阈值算出的补充地块数写回 flower_stats.json"""
    try:
        data = json.loads(STATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(data, dict):
        return
    changed = False
    target = max(0, int(target or 0))
    for items in (data.get("owned") or {}).values():
        for it in items or []:
            try:
                iid = int(it.get("iid") or 0)
            except (TypeError, ValueError):
                continue
            c = counts.get(iid)
            if c is None:
                continue
            stock = int(c.get("num") or 0)
            per = int(it.get("perPlotHarvest") or 0) or per_plot_harvest(iid, {iid: it})
            need = max(0, target - stock)
            add = (need + per - 1) // per if per > 0 else 0
            add = round4(add)       # 展示的补充地块数也按 4 块一组
            if it.get("stock") != stock or it.get("addPlots") != add:
                it["stock"] = stock
                it["addPlots"] = add
                changed = True
    if not changed:
        return
    data["planMode"] = "stock"
    data["planStock"] = target
    try:
        tmp = STATS_FILE.with_name(STATS_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATS_FILE)
    except OSError as e:
        core.log(f"库存计划写入失败：{e}")


# 游戏内鲜花等级（培育管理器）：等级会变（竞赛升级），成熟时间要跟着刷新
FLOWER_META_SYNC_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const map = G.gMgr && G.gMgr.cultivateMgr && G.gMgr.cultivateMgr.mbMap;
  if (!map) return { ok: false, reason: '培育管理器不可用' };
  const out = {};
  for (const k of Object.keys(map)) {
    const mb = map[k];
    const lv = (mb && mb.d && mb.d.lvl) || 0;
    if (!lv) continue;
    let cd = 0, t = '', per = 0;
    try {
      const cfg = G.UT.getFlowerLvlCfg(Number(k), lv);
      cd = (cfg && cfg.cd) || 0;
      t = cd ? G.TimeUT.getTimeDescBySec(cd) : '';
      per = ((cfg && cfg.cropGets) || 0) * ((cfg && cfg.frequencys) || 0);
    } catch (e) {}
    out[k] = { lv: lv, growSec: cd, growTime: t, per: per };
  }
  return { ok: true, flowers: out };
}
"""


def sync_flower_stats(page, target: int = 0) -> dict:
    """启动同步：用游戏内等级刷新鲜花的成熟时间/每块产量（补库存模式顺带刷新库存）。

    只更新 flower_stats.json 里已有的花，不新增图鉴里没有的品种。
    返回 {total, updated, need}，供启动日志汇总。
    """
    out = {"total": 0, "updated": 0, "need": 0}
    try:
        info = page.evaluate(FLOWER_META_SYNC_JS) or {}
    except Exception:
        info = {}
    live: dict[int, dict] = {}
    for k, v in (info.get("flowers") or {}).items():
        try:
            live[int(k)] = v
        except (TypeError, ValueError):
            continue
    try:
        data = json.loads(STATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return out
    if not isinstance(data, dict):
        return out
    iids: list[int] = []
    updated = 0
    for items in (data.get("owned") or {}).values():
        for it in items or []:
            try:
                iid = int(it.get("iid") or 0)
            except (TypeError, ValueError):
                continue
            iids.append(iid)
            v = live.get(iid)
            if not v:
                continue
            lv = int(v.get("lv") or 0)
            cd = int(v.get("growSec") or 0)
            gt = v.get("growTime") or ""
            per = per_plot_harvest(iid, {iid: {"lv": lv}})
            if (it.get("lv") != lv or it.get("growSec") != cd
                    or it.get("growTime") != gt or it.get("perPlotHarvest") != per):
                it["lv"] = lv
                it["growSec"] = cd
                it["growTime"] = gt
                it["perPlotHarvest"] = per
                updated += 1
    out["total"] = len(iids)
    out["updated"] = updated
    if updated:
        try:
            tmp = STATS_FILE.with_name(STATS_FILE.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, STATS_FILE)
        except OSError as e:
            core.log(f"鲜花等级同步写入失败：{e}")
    if target > 0 and iids:
        counts = flower_counts(page, iids)
        write_stats_plan(counts, target)
        out["need"] = sum(1 for c in counts.values() if int(c.get("num") or 0) < target)
    return out


def plan_target() -> int:
    """config.json 里的补库存阈值；布局登记模式或读不到配置时返回 0"""
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8")) or {}
        g = ((cfg.get("modules") or {}).get("garden") or {})
        if g.get("mode") != "stock":
            return 0
        return max(0, int(g.get("plant_under") or 0))
    except Exception:
        return 0


def sync_live_stats(page, target: int | None = None) -> dict:
    """从游戏实时读取鲜花等级/成熟时间与仓库库存，写回 flower_stats.json。

    每轮挂机调用一次（库存实时刷新）；收获鲜花、公会竞赛升级鲜花后会立即再调用一次。
    只有数据真的变化才写文件；库存接口读不到时不动已有库存，避免把数值清成 0。
    """
    out = {"ok": False, "updated": 0, "stock": 0}
    try:
        info = page.evaluate(FLOWER_META_SYNC_JS) or {}
    except Exception:
        info = {}
    live: dict[int, dict] = {}
    for k, v in (info.get("flowers") or {}).items():
        try:
            live[int(k)] = v or {}
        except (TypeError, ValueError):
            continue
    try:
        data = json.loads(STATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return out
    if not isinstance(data, dict):
        return out
    owned = data.get("owned") or {}
    if not owned:
        return out
    iids: list[int] = []
    for items in owned.values():
        for it in items or []:
            try:
                iid = int(it.get("iid") or 0)
            except (TypeError, ValueError):
                continue
            if iid > 0:
                iids.append(iid)
    if target is None:
        target = plan_target()
    target = max(0, int(target or 0))
    # 接口异常时 flower_counts 返回空字典：此时跳过库存更新，保留原值
    counts = flower_counts(page, iids)
    out["stock"] = len(counts)
    changed = 0
    for items in owned.values():
        for it in items or []:
            try:
                iid = int(it.get("iid") or 0)
            except (TypeError, ValueError):
                continue
            v = live.get(iid)
            if v:
                lv = int(v.get("lv") or 0)
                cd = int(v.get("growSec") or 0)
                gt = v.get("growTime") or ""
                per = per_plot_harvest(iid, {iid: {"lv": lv}})
                if lv < 11:
                    # 等级分档规则不覆盖低等级花：用游戏配置的「每块产量」兜底
                    per = int(v.get("per") or 0) or per
                if (it.get("lv") != lv or it.get("growSec") != cd
                        or it.get("growTime") != gt or it.get("perPlotHarvest") != per):
                    it["lv"] = lv
                    it["growSec"] = cd
                    it["growTime"] = gt
                    it["perPlotHarvest"] = per
                    changed += 1
            c = counts.get(iid)
            if c is None:
                continue
            stock = int(c.get("num") or 0)
            add = 0
            if target > 0:
                per = int(it.get("perPlotHarvest") or 0) or per_plot_harvest(iid, {iid: it})
                need = max(0, target - stock)
                add = round4((need + per - 1) // per) if per > 0 else 0
            if it.get("stock") != stock or it.get("addPlots") != add:
                it["stock"] = stock
                it["addPlots"] = add
                changed += 1
    out["ok"] = True
    out["updated"] = changed
    if not changed:
        return out
    try:
        data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        tmp = STATS_FILE.with_name(STATS_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATS_FILE)
    except OSError as e:
        core.log(f"鲜花统计实时同步写入失败：{e}", mod="我的鲜花")
        out["ok"] = False
    return out


def water_batch_count(dry_count: int, water: int | None) -> int:
    """本轮可浇水的块数：取 min(缺水, 水滴)。

    浇水是 1 滴/块，不受种植「4 块一组」的分组限制；水滴不够时先浇能浇的块数，
    其余下轮再补，不阻塞主循环。
    """
    try:
        dry_count = max(0, int(dry_count or 0))
    except (TypeError, ValueError):
        return 0
    if dry_count <= 0:
        return 0
    if water is None:
        return dry_count
    try:
        water = max(0, int(water))
    except (TypeError, ValueError):
        return dry_count
    return min(dry_count, water)


def land_no(land: dict) -> int:
    """地号：land12 → 12，用于按地号从小到大安排空地"""
    digits = "".join(ch for ch in str(land.get("name") or "") if ch.isdigit())
    try:
        return int(digits)
    except ValueError:
        return 0


READ_LANDS_JS = """
(base) => {
  const cc = document.getElementById('game-iframe').contentWindow.cc;
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  const grp = cc.find(base);
  if (!grp) return { ok: false, reason: 'FarmMap 不在当前场景' };
  const now = Date.now();
  const lands = grp.children.map(n => {
    const c = (n._components || []).find(x => x._proxy);
    const d = c && c.ddWgt && c.ddWgt.target && c.ddWgt.target.$$data;
    const ld = (d && d.landData) || null;
    let next = null;
    if (ld && ld.nextTime) {
      next = typeof ld.nextTime.getTime === 'function' ? ld.nextTime.getTime() : new Date(ld.nextTime).getTime();
    }
    // 剩余收获次数 = 花配置 frequencys（可收获次数）- harvestCnt（已收次数）
    // cropGets 是「每一茬」的朵数；剩余可产 = cropGets × 剩余次数
    // 例：frequencys=4、cropGets=3、已收 3 次 → 还能收 1 次 × 3 朵，而不是整茬 12 朵
    // harvestCnt 是"已完成收获次数"，从 0 开始；收完最后一次（frequencys 次）地块会变空地
    let remainingHarvest = null;
    let cropGets = null;
    if (ld && ld.flowerId != null && G) {
      const raw = ld.harvestCnt;
      const hc = (raw === null || raw === undefined) ? null : Number(raw);
      let cfg = null;
      try { cfg = G.UT.getFlowerLvlCfg(Number(ld.flowerId), Number(ld.lvl) || 1); } catch (e) {}
      if (!cfg) { try { cfg = G.UT.getFlowerLvlCfg(Number(ld.flowerId), 1); } catch (e) {} }
      const totalGets = cfg ? Number(cfg.frequencys) || 0 : 0;
      cropGets = cfg ? (Number(cfg.cropGets) || 0) : null;
      if (totalGets > 0 && hc !== null && Number.isFinite(hc)) {
        remainingHarvest = Math.max(0, totalGets - hc);
      }
    }
    return {
      name: n.name,
      landId: d && d.cfg ? d.cfg.id : null,
      // landData 为 null/undefined = 服务端数据未同步（未知）；
      // landData 为对象但无 state 字段（空对象 {}）= 空地，服务端对无作物的地就发空对象
      state: ld ? (ld.state === undefined || ld.state === null ? 0 : ld.state) : null,
      hasData: !!ld,
      flowerId: ld ? ld.flowerId : null,
      harvestCnt: ld ? ld.harvestCnt : null,
      remainingHarvest,
      cropGets,
      leftSec: next ? Math.round((next - now) / 1000) : null,
      nextTime: next,
      busy: !!(c && c._proxy && c._proxy._isRqsting)
    };
  });
  return { ok: true, lands };
}
"""

ACT_JS = """
([base, name, op, flowerId]) => {
  const cc = document.getElementById('game-iframe').contentWindow.cc;
  const grp = cc.find(base);
  if (!grp) return { ok: false, reason: 'FarmMap 不在当前场景' };
  const n = grp.children.find(x => x.name === name);
  if (!n) return { ok: false, reason: '找不到地块 ' + name };
  const c = (n._components || []).find(x => x._proxy);
  if (!c) return { ok: false, reason: '地块组件缺失' };
  const px = c._proxy;
  if (px._isRqsting) return { ok: false, reason: 'busy' };
  const d = c.ddWgt && c.ddWgt.target && c.ddWgt.target.$$data;
  if (op === 1 && !(d && d.landData)) return { ok: false, reason: 'no-landData' };
  const wp = new cc.Vec3(n.worldPosition.x, n.worldPosition.y, 0);
  try {
    px._rqstByItem(op, wp, flowerId || undefined);
  } catch (e) {
    return { ok: false, reason: '异常: ' + e.message };
  }
  return { ok: true };
}
"""

STATE_OF_JS = """
([base, name]) => {
  const cc = document.getElementById('game-iframe').contentWindow.cc;
  const grp = cc.find(base);
  const n = grp && grp.children.find(x => x.name === name);
  if (!n) return null;
  const c = (n._components || []).find(x => x._proxy);
  const d = c && c.ddWgt && c.ddWgt.target && c.ddWgt.target.$$data;
  const ld = (d && d.landData) || null;
  const now = Date.now();
  let next = null;
  if (ld && ld.nextTime) {
    next = typeof ld.nextTime.getTime === 'function' ? ld.nextTime.getTime() : new Date(ld.nextTime).getTime();
  }
  return {
    state: ld ? (ld.state === undefined || ld.state === null ? 0 : ld.state) : null,
    flowerId: ld ? ld.flowerId : null,
    leftSec: next ? Math.round((next - now) / 1000) : null
  };
}
"""

BUSY_RESET_JS = """
(name) => {
  const cc = document.getElementById('game-iframe').contentWindow.cc;
  const grp = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/PHomeScene/tray_background/module_FarmMap/$skin-FarmMap/scr_map/content/grp_ele/grp_land');
  const n = grp && grp.children.find(x => x.name === name);
  const c = n && (n._components || []).find(x => x._proxy);
  if (!c) return { ok: false };
  c._proxy._isRqsting = false;   // 后台挂起时回调丢失会把这面锁一直卡住
  return { ok: true };
}
"""

BULK_JS = """
(args) => {
  const base = args[0], names = args[1], op = args[2], flowerId = args[3], gap = args[4] || 350;
  const cc = document.getElementById('game-iframe').contentWindow.cc;
  const grp = cc.find(base);
  if (!grp) return { ok: false, reason: 'FarmMap 不在当前场景' };
  const queue = names.map(n => grp.children.find(x => x.name === n)).filter(Boolean);
  if (!queue.length) return { ok: false, reason: '没有目标地块' };
  const stat = { total: queue.length, fired: 0, skipped: 0, done: false };
  window.__bulk = stat;
  const step = (i) => {
    if (i >= queue.length) { stat.done = true; return; }
    const n = queue[i];
    const c = (n._components || []).find(x => x._proxy);
    if (c) {
      const px = c._proxy;
      const wp = new cc.Vec3(n.worldPosition.x, n.worldPosition.y, 0);
      try { px._rqstByItem(op, wp, flowerId || undefined); stat.fired++; }
      catch (e) { stat.skipped++; }
    } else stat.skipped++;
    setTimeout(() => step(i + 1), gap);
  };
  step(0);
  return { ok: true, total: queue.length };
}
"""

BULK_STATUS_JS = "() => window.__bulk || null"

# 系统「批量种」：一次请求种下整组地块。服务端对同一请求内的地块统一设置成熟时间，
# 这是「同批种、同批熟、同批收」的关键；逐块提交会让成熟时间东差西差，收获参差不齐
PLANT_BATCH_JS = """
([ids, flowerId]) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G && W.G.usrLandCtrl;
  if (!c || typeof c.plantBatch !== 'function') return { ok: false, reason: '找不到 usrLandCtrl.plantBatch' };
  // 锁超过 20 秒视为失效：服务端不回包时不能永久卡住后续几轮
  if (W.__plantBatch && !W.__plantBatch.done && Date.now() - (W.__plantBatch.t || 0) < 20000)
    return { ok: false, reason: '上一次批量种植还没回包' };
  W.__plantBatch = { done: false, ok: false, err: null, t: Date.now() };
  const bad = (e) => { W.__plantBatch = { done: true, ok: false,
                    err: (e && (e.msg || e.message)) ? String(e.msg || e.message) : String(e) }; };
  try {
    c.plantBatch(
      ids,
      flowerId,
      () => { W.__plantBatch = { done: true, ok: true, err: null }; },
      bad
    );
  } catch (e) {
    return { ok: false, reason: '异常: ' + e.message };
  }
  return { ok: true };
}
"""

PLANT_BATCH_STATUS_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  return (W && W.__plantBatch) || null;
}
"""

# 系统「一键收」：usrLandCtrl.harvestOneKey，一次收完全部成熟地块
HARVEST_ONE_KEY_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G && W.G.usrLandCtrl;
  if (!c || typeof c.harvestOneKey !== 'function') return { ok: false, reason: '找不到 usrLandCtrl.harvestOneKey' };
  // 锁超过 20 秒视为失效：服务端不回包时不能永久卡住后续几轮
  if (W.__harvestOne && !W.__harvestOne.done && Date.now() - (W.__harvestOne.t || 0) < 20000)
    return { ok: false, reason: '上一次一键收获还没回包' };
  W.__harvestOne = { done: false, ok: false, err: null, t: Date.now() };
  const bad = (e) => { W.__harvestOne = { done: true, ok: false,
                    err: (e && (e.msg || e.message)) ? String(e.msg || e.message) : String(e) }; };
  try {
    c.harvestOneKey(
      () => { W.__harvestOne = { done: true, ok: true, err: null }; },
      bad
    );
  } catch (e) {
    return { ok: false, reason: '异常: ' + e.message };
  }
  return { ok: true };
}
"""

HARVEST_ONE_KEY_STATUS_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  return (W && W.__harvestOne) || null;
}
"""

# 系统「批量浇水」：一次请求浇下指定地块（1 滴/块）。
# 用批量接口而不是 waterOneKey，是为了严格按本轮水滴预算选地，不超浇
WATER_BATCH_JS = """
(ids) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G && W.G.usrLandCtrl;
  if (!c || typeof c.waterBatch !== 'function') return { ok: false, reason: '找不到 usrLandCtrl.waterBatch' };
  // 锁超过 20 秒视为失效：服务端不回包时不能永久卡住后续几轮
  if (W.__waterBatch && !W.__waterBatch.done && Date.now() - (W.__waterBatch.t || 0) < 20000)
    return { ok: false, reason: '上一次批量浇水还没回包' };
  W.__waterBatch = { done: false, ok: false, err: null, t: Date.now() };
  const bad = (e) => { W.__waterBatch = { done: true, ok: false,
                     err: (e && (e.msg || e.message)) ? String(e.msg || e.message) : String(e) }; };
  try {
    c.waterBatch(
      ids,
      () => { W.__waterBatch = { done: true, ok: true, err: null }; },
      bad
    );
  } catch (e) {
    return { ok: false, reason: '异常: ' + e.message };
  }
  return { ok: true };
}
"""

WATER_BATCH_STATUS_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  return (W && W.__waterBatch) || null;
}
"""

# 免费加速：游戏在剩余时间进入免费窗口时开放 usrLandCtrl.speedUpFree，服务端一次加速所有窗口内地块
SPEED_FREE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G || {};
  const ctrl = G.gMgr && G.gMgr.usrLandCtrl;
  if (!ctrl || typeof ctrl.speedUpFree !== 'function') return { ok: false, reason: '找不到 usrLandCtrl.speedUpFree' };
  const prev = window.__speedFree;
  // 锁超过 20 秒视为失效：服务端不回包时不能永久卡住后续几轮
  if (prev && !prev.done && Date.now() - (prev.t || 0) < 20000)
    return { ok: false, reason: '上一次免费加速还没回包' };
  const st = { done: false, ok: false, t: Date.now() };
  window.__speedFree = st;
  try {
    ctrl.speedUpFree(
      () => { st.done = true; st.ok = true; },
      () => { st.done = true; st.ok = false; }
    );
  } catch (e) {
    st.done = true;
    st.reason = '异常: ' + e.message;
    return { ok: false, reason: st.reason };
  }
  return { ok: true };
}
"""

SPEED_FREE_STATUS_JS = "() => window.__speedFree || null"

# 全部加速：游戏里是「看广告养花视频加速」（c_share id=3，tag=sharingPlantSpeed，
# 每天 6 次），不是道具，也不能用 speedUpOneKey（那个扣的是普通加速卡 1001）
RIPEN_AD_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  W.__ripen = { done: false, ok: false, err: null };
  const ok = () => { W.__ripen = { done: true, ok: true, err: null }; };
  const bad = (e) => {
    W.__ripen = { done: true, ok: false,
                  err: (e && (e.msg || e.message)) ? String(e.msg || e.message) : '广告未完成' };
  };
  try {
    G.UT.share(3, { opType: 1 }, ok, bad);
  } catch (e) {
    return { ok: false, reason: '异常: ' + e.message };
  }
  return { ok: true };
}
"""

# 批量用加速卡：对传入的每块地使用加速卡，效果同样是全部催熟
# 分片调用时带 token，避免上一片迟到的回调把下一片误判成完成
RIPEN_BATCH_JS = """
([ids, token]) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G && W.G.usrLandCtrl;
  if (!c || typeof c.speedUpBatch !== 'function') return { ok: false, reason: '找不到 usrLandCtrl.speedUpBatch' };
  W.__ripen = { token: token, done: false, ok: false, err: null };
  try {
    c.speedUpBatch(
      ids,
      () => { W.__ripen = { token: token, done: true, ok: true, err: null }; },
      (e) => { W.__ripen = { token: token, done: true, ok: false, err: (e && (e.msg || e.message)) || String(e) }; }
    );
  } catch (e) {
    return { ok: false, reason: '异常: ' + e.message };
  }
  return { ok: true };
}
"""

RIPEN_STATUS_JS = "() => window.__ripen || null"

# 加速卡催熟分片：单次请求最多 12 块，片间隔 1 秒；任何一片失败立即停止，不重试
CARD_SPEED_CHUNK = 12
CARD_SPEED_GAP_SEC = 1.0
CARD_SPEED_WAIT_SEC = 15.0


def speed_up_cards(page, targets: list[dict]) -> dict:
    """用加速卡分片催熟指定地块。

    服务端对单请求批量改写几十块地状态很敏感（实测 52 块一次提交后账号被临时锁定），
    这里强制分片：每片 ≤12 块、片间 1 秒；任一片失败/超时都停止，不再继续提交后面的。
    提交前重新读一次地块状态，剔除已经成熟、被收获或编号变化的旧 landId。
    """
    wanted = {x.get("name") for x in targets}
    fresh = (read_lands(page).get("lands") or [])
    current = [x for x in fresh
               if x.get("name") in wanted and x.get("state") == 2 and x.get("landId")]
    dropped = len(targets) - len(current)
    if dropped > 0:
        core.log(f"催熟分片：重新读取后剔除 {dropped} 块状态已变化的地块")
    if not current:
        return {"ok": True, "nothing": True, "done": 0}
    total_chunks = (len(current) + CARD_SPEED_CHUNK - 1) // CARD_SPEED_CHUNK
    run_tag = str(int(time.time() * 1000))
    done = 0
    for idx in range(0, len(current), CARD_SPEED_CHUNK):
        if core.STOP:
            return {"ok": False, "done": done, "reason": "已停止"}
        part = current[idx:idx + CARD_SPEED_CHUNK]
        ids = [x["landId"] for x in part]
        names = {x["name"] for x in part}
        chunk_no = idx // CARD_SPEED_CHUNK + 1
        token = f"{run_tag}-{chunk_no}"
        res = page.evaluate(RIPEN_BATCH_JS, [ids, token]) or {}
        if not res.get("ok"):
            core.log(f"催熟分片 {chunk_no}/{total_chunks} 触发失败："
                     f"{res.get('reason') or '未知原因'}，停止后续分片")
            return {"ok": False, "done": done, "reason": res.get("reason") or "触发失败"}
        end = time.time() + CARD_SPEED_WAIT_SEC
        st = {}
        done_by_state = False
        while time.time() < end and not core.STOP:
            st = page.evaluate(RIPEN_STATUS_JS) or {}
            if st.get("token") == token and st.get("done"):
                break
            now = read_lands(page).get("lands") or []
            if not any(x["name"] in names and x["state"] in (1, 2) for x in now):
                done_by_state = True
                break
            page.wait_for_timeout(500)
        if st.get("token") == token and st.get("done") and not st.get("ok"):
            core.log(f"催熟分片 {chunk_no}/{total_chunks} 失败："
                     f"{st.get('err') or '未知错误'}，停止后续分片")
            return {"ok": False, "done": done, "err": st.get("err")}
        if not (st.get("token") == token and st.get("done")) and not done_by_state and not core.STOP:
            core.log(f"催熟分片 {chunk_no}/{total_chunks} 等待超时，停止后续分片")
            return {"ok": False, "done": done, "reason": "timeout"}
        done += len(part)
        core.log(f"催熟分片 {chunk_no}/{total_chunks}：{len(part)} 块已催熟")
        if idx + CARD_SPEED_CHUNK < len(current):
            time.sleep(CARD_SPEED_GAP_SEC)
    return {"ok": True, "done": done}


def take_ripen_request() -> str | None:
    """控制台点了「立即成熟」：返回请求里的方式（all/card），没有请求返回 None"""
    try:
        if not RIPEN_REQUEST_FILE.exists():
            return None
        # 超过 10 分钟的旧请求直接丢弃，避免挂机重启后才触发一次莫名其妙的加速
        if time.time() - RIPEN_REQUEST_FILE.stat().st_mtime > 600:
            RIPEN_REQUEST_FILE.unlink()
            return None
        raw = RIPEN_REQUEST_FILE.read_text(encoding="utf-8").strip()
        RIPEN_REQUEST_FILE.unlink()
    except OSError as e:
        core.log(f"立即成熟：读取请求失败：{e}")
        return None
    mode = ""
    if raw:
        try:
            mode = str((json.loads(raw) or {}).get("mode") or "")
        except (ValueError, TypeError, AttributeError):
            mode = ""
    return mode if mode in ("all", "card") else "all"


def ripen_all(page, mode: str = "all") -> dict:
    """用加速卡把地里已种且未成熟的鲜花全部催熟（手动按钮触发）

    mode=all  → 游戏「一键全部加速」speedUpOneKey；
    mode=card → 对每块已种鲜花 speedUpBatch，逐块消耗加速卡。
    """
    data = read_lands(page)
    if not data.get("ok"):
        core.log(f"立即成熟：读取地块失败：{data.get('reason')}")
        return data
    lands = data.get("lands") or []
    # 只催熟「生长中」的鲜花：未浇水的种子地加速没有意义（生长计时还没开始），
    # 白白消耗加速卡/广告次数，所以单独挑出来跳过。
    planted = [x for x in lands if x.get("state") == 2 and x.get("landId")]
    dry = [x for x in lands if x.get("state") == 1 and x.get("landId")]
    if not planted:
        core.log("立即成熟：没有生长中的鲜花"
                 + (f"（{len(dry)} 块未浇水，先浇水再催熟）" if dry else ""))
        return {"ok": True, "nothing": True}
    label = "全部加速（看广告）" if mode == "all" else "加速（批量用卡）"
    if mode == "all":
        # 看广告的全部加速是游戏稀缺资源（每天少数几次），狂点最容易被判「第三方工具」：
        # 每日上限 + 最小间隔，超限自动降级为加速卡模式
        today = time.strftime("%Y-%m-%d")
        if _ripen_ad["date"] != today:
            _ripen_ad.update(date=today, count=0, last=0.0)
        if _ripen_ad["count"] >= RIPEN_AD_DAILY_MAX:
            core.log(f"立即成熟：今日看广告加速已达上限 {RIPEN_AD_DAILY_MAX} 次，改用加速卡")
            mode = "card"
            label = "加速（批量用卡）"
        elif _ripen_ad["count"] > 0 and time.time() - _ripen_ad["last"] < RIPEN_AD_GAP_SEC:
            core.log(f"立即成熟：距上次看广告加速不足 {int(RIPEN_AD_GAP_SEC)} 秒，本轮跳过")
            return {"ok": False, "reason": "ad-gap"}
        else:
            _ripen_ad.update(count=_ripen_ad["count"] + 1, last=time.time())
    core.log(f"立即成熟：{label}，目标 {len(planted)} 块生长中鲜花"
             + (f"（跳过 {len(dry)} 块未浇水种子）" if dry else "") + "…")
    if mode == "all":
        # 走「建单 → 广告时长 → 领取」协议：UT.share 内部标记一旦卡住会永久静默无操作
        ar = core.ad_share(page, 3)
        if not ar.get("ok"):
            core.log(f"立即成熟失败：广告领奖未生效（{ar.get('reason') or '未知原因'}）")
            return {"ok": False, "reason": ar.get("reason") or "ad-unavailable"}
        res = {"ok": True}
    else:
        # 加速卡分片催熟：每片 ≤12 块、片间 1 秒，失败即停，避免单请求大批量被判异常
        sr = speed_up_cards(page, planted)
        if not sr.get("ok"):
            core.log(f"立即成熟失败：加速卡分片催熟未完成"
                     f"（{sr.get('reason') or sr.get('err') or '未知原因'}）")
            return {"ok": False, "reason": sr.get("reason") or "card-failed"}
        core.note_rqst(True)
        sync_speed_state(page)
        after = read_lands(page).get("lands") or []
        mature_n = sum(1 for x in after if x["state"] == 3)
        core.log(f"立即成熟完成：当前可收 {mature_n} 块（加速卡分片）")
        return {"ok": True, "mature": mature_n}
    if not res.get("ok"):
        core.log(f"立即成熟失败：{res.get('reason') or '无法触发'}")
        return res
    # 接口回包经常比实际催熟晚很多，这里同时看回调和地块状态：
    # 目标地块全部不再是「缺水/生长」就算完成，避免误报超时
    targets = {x["name"] for x in planted}
    end = time.time() + 30
    start = time.time()
    st = {}
    done_by_state = False
    continue_clicked = False
    retried = False
    while time.time() < end and not core.STOP:
        st = page.evaluate(RIPEN_STATUS_JS) or {}
        if st.get("done"):
            break
        now = read_lands(page).get("lands") or []
        if not any(x["name"] in targets and x["state"] in (1, 2) for x in now):
            done_by_state = True
            break
        if mode == "all":
            elapsed = time.time() - start
            # 广告卡提示：点「继续观看」，让 share 流程继续
            if elapsed >= 1.2 and not continue_clicked:
                try:
                    from resident_orders import AD_CARD_CONTINUE_JS
                    cont = page.evaluate(AD_CARD_CONTINUE_JS) or {}
                except Exception:
                    cont = {}
                if cont.get("clicked"):
                    continue_clicked = True
                    core.log("立即成熟：广告卡提示已点「继续观看」")
            # 广告没回调（多为撞上游戏的 1 秒分享保护）：补发一次
            if elapsed >= 2.4 and not retried:
                retried = True
                again = page.evaluate(RIPEN_AD_JS) or {}
                if again.get("ok"):
                    core.log("立即成熟：广告未回调，重新发起一次")
        page.wait_for_timeout(500)
    if st.get("done") and not st.get("ok"):
        core.log(f"立即成熟失败：{st.get('err') or '广告未完成'}"
                 + ("（今日 6 次全部加速可能已用完）" if mode == "all" else ""))
        return {"ok": False, "err": st.get("err")}
    if not st.get("done") and not done_by_state and not core.STOP:
        core.log("立即成熟：等待催熟超时（地块状态没有变化）"
                 + ("；今日全部加速次数可能已用完" if mode == "all" else ""))
        return {"ok": False, "reason": "timeout"}
    core.note_rqst(True)
    if mode == "all":
        note_share_used()
    sync_speed_state(page)
    after = read_lands(page).get("lands") or []
    mature_n = sum(1 for x in after if x["state"] == 3)
    core.log(f"立即成熟完成：当前可收 {mature_n} 块")
    return {"ok": True, "mature": mature_n}


def take_flower_speed_request() -> int | None:
    """控制台点了某品种的「加速」：返回花 id，没有请求返回 None"""
    try:
        if not FLOWER_SPEED_REQUEST_FILE.exists():
            return None
        if time.time() - FLOWER_SPEED_REQUEST_FILE.stat().st_mtime > 600:
            FLOWER_SPEED_REQUEST_FILE.unlink()
            return None
        raw = FLOWER_SPEED_REQUEST_FILE.read_text(encoding="utf-8").strip()
        FLOWER_SPEED_REQUEST_FILE.unlink()
    except OSError as e:
        core.log(f"单独加速：读取请求失败：{e}")
        return None
    try:
        fid = int((json.loads(raw) or {}).get("flowerId") or 0)
    except (ValueError, TypeError, AttributeError):
        fid = 0
    return fid or None


def speedup_flower(page, flower_id: int) -> dict:
    """用加速卡催熟指定品种的全部未成熟地块（控制台每行「加速」按钮触发）"""
    try:
        flower_id = int(flower_id or 0)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "无效的花 id"}
    data = read_lands(page)
    if not data.get("ok"):
        core.log(f"单独加速：读取地块失败：{data.get('reason')}")
        return data
    targets = [x for x in (data.get("lands") or [])
               if int(x.get("flowerId") or 0) == flower_id
               and x.get("state") == 2 and x.get("landId")]
    name = (flower_meta().get(flower_id) or {}).get("name") or f"花 {flower_id}"
    if not targets:
        core.log(f"单独加速：{name} 没有生长中的地块（未浇水的先浇水再催熟）")
        return {"ok": True, "nothing": True}
    core.log(f"单独加速：{name} 共 {len(targets)} 块，分片使用加速卡催熟…")
    res = speed_up_cards(page, targets)
    if not res.get("ok"):
        core.log(f"单独加速失败：{res.get('reason') or res.get('err') or '催熟未完成'}")
        return {"ok": False, "reason": res.get("reason") or "card-failed"}
    core.note_rqst(True)
    sync_speed_state(page)
    core.log(f"单独加速完成：{name} 已催熟 {res.get('done', len(targets))} 块")
    return {"ok": True, "count": res.get("done", len(targets))}


def bulk_action(page, names, op: int, flower_id=None, gap: int = 350) -> tuple[bool, dict]:
    """批量提交：在页面里按 gap 毫秒间隔离散地连续发起多个地块操作（不逐个等回包）"""
    if not names:
        return False, {"reason": "没有目标地块"}
    res = page.evaluate(BULK_JS, [LAND_GROUP, names, op, flower_id, gap])
    if not res.get("ok"):
        return False, {"reason": res.get("reason")}
    end = time.time() + len(names) * gap / 1000 + 6
    st = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(500)
        st = page.evaluate(BULK_STATUS_JS) or {}
        if st.get("done"):
            break
    return True, st


def act(page, land: str, op: int, flower_id: int | None, wait: float = 1.8,
        mature_hint: bool = False) -> tuple[bool, dict]:
    """执行动作并按状态变化确认是否真的生效（遇场景瞬时切换会解锁并重试一次）

    mature_hint：收获时允许把「本地倒计时已到头、state 还没变成 3」的地块也提交，
    减少对服务端推送的依赖。
    """
    for attempt in range(2):
        before = page.evaluate(STATE_OF_JS, [LAND_GROUP, land]) or {}
        expect = {OP_PLANT: 0, OP_WATER: 1, OP_HARVEST: 3}.get(op)
        state_ok = is_mature(before) if (op == OP_HARVEST and mature_hint) else before.get("state") == expect
        if expect is not None and not state_ok:
            return False, {"reason": f"状态已变({before.get('state')})，跳过", "before": before, "after": before}
        res = page.evaluate(ACT_JS, [LAND_GROUP, land, op, flower_id])
        if res.get("ok"):
            page.wait_for_timeout(int(wait * 1000))
            after = page.evaluate(STATE_OF_JS, [LAND_GROUP, land]) or {}
            changed = (before.get("state") != after.get("state")
                       or before.get("flowerId") != after.get("flowerId"))
            if not changed:
                core.note_denied("地块操作状态未变化")
            return changed, {"before": before, "after": after,
                             "reason": None if changed else "状态未变化（可能被服务端拒绝）"}
        reason = res.get("reason") or ""
        if reason == "busy":
            # 先等一会儿看是不是真的在途；仍卡住说明后台挂起导致回调丢失，手动解锁
            page.wait_for_timeout(2000)
            res2 = page.evaluate(ACT_JS, [LAND_GROUP, land, op, flower_id])
            if res2.get("ok"):
                page.wait_for_timeout(int(wait * 1000))
                after = page.evaluate(STATE_OF_JS, [LAND_GROUP, land]) or {}
                changed = (before.get("state") != after.get("state")
                           or before.get("flowerId") != after.get("flowerId"))
                if not changed:
                    core.note_denied("地块操作状态未变化")
                return changed, {"before": before, "after": after,
                                 "reason": None if changed else "状态未变化（可能被服务端拒绝）"}
            if res2.get("reason") == "busy":
                page.evaluate(BUSY_RESET_JS, land)
                page.wait_for_timeout(300)
                continue
        transient = ("不在当前场景" in reason or "找不到地块" in reason
                     or "组件缺失" in reason)
        if attempt == 0 and transient:
            page.wait_for_timeout(900)
            page.evaluate(core.UNLOCK_JS)
            continue
        return False, {"reason": reason}
    return False, {"reason": "重试后仍失败"}


def _load_due() -> None:
    global _due_at
    try:
        d = json.loads(DUE_STATE_FILE.read_text(encoding="utf-8"))
        _due_at = float(d.get("due_at") or 0)
    except (OSError, ValueError):
        _due_at = 0.0


def _save_due() -> None:
    try:
        DUE_STATE_FILE.write_text(
            json.dumps({"due_at": _due_at, "updated_at": int(time.time())}),
            encoding="utf-8")
    except OSError as e:
        core.log(f"鲜花到期时间写入失败：{e}")


def _reset_away() -> None:
    global _away_since, _away_scene
    if _away_since:
        core.log("已回到花园主场景，恢复挂机")
    _away_since = 0.0
    _away_scene = ""


def away_now() -> bool:
    """当前是否因为用户停在其它页面而让路（上层据此跳过健康度判定）"""
    return bool(_away_since)


def compute_due(lands: list[dict], limit: int = FREE_SPEEDUP_SEC) -> float:
    """按地块状态推算下一次需要回主场景处理的时间

    - 有地块成熟：立刻（再等 AWAY_GRACE_SEC 宽限）
    - 生长中：到「剩余 ≤ limit」的免费加速窗口
    - 缺水/空地等非收获事项：让路期间最多等 AWAY_IDLE_SEC 再处理
    """
    now = time.time()
    due = now + AWAY_IDLE_SEC
    for x in lands:
        if x.get("busy"):
            continue
        st, left = x.get("state"), x.get("leftSec")
        if st == 3:
            return now
        if st == 2 and left is not None:
            due = min(due, now + max(0.0, float(left) - limit))
    return due


def should_return_home() -> bool:
    """让路期间是否该切回主场景：到期+宽限，或连续让路超过兜底时长"""
    now = time.time()
    if _away_since and now - _away_since >= AWAY_BACKOFF_SEC:
        return True
    return bool(_due_at) and now >= _due_at + AWAY_GRACE_SEC


def compute_harvest_due(lands: list[dict], limit: int = 0) -> float:
    """推算下一次需要回主场景处理鲜花的时间（unix 秒；没有待收/生长中的花返回 0）

    limit > 0 时把唤醒点提前到「进入免费加速窗口」的那一刻：
    花朵剩余时间 ≤ limit 就可以免费加速成熟，提前唤醒能立刻加速→收获，
    不用等下一个轮询 tick 碰运气。limit=0（关闭免费加速）时仍按成熟时间唤醒。
    """
    now = time.time()
    due = 0.0
    for x in lands:
        if x.get("busy"):
            continue
        st, left = x.get("state"), x.get("leftSec")
        if st == 3:
            return now
        if st == 2 and left is not None:
            left = max(0.0, float(left))
            if limit and limit > 0:
                left = max(0.0, left - float(limit))     # 提前到免费加速窗口开启
            t = now + left
            if not due or t < due:
                due = t
    return due


def harvest_wait_cap(wait: float) -> float:
    """把本轮等待上限收紧到下一块花的成熟时间，收获不再被轮询间隔延迟。

    - 还没到成熟时间：到点立即唤醒（不受 poll.interval 影响）
    - 已过成熟时间但上一轮没收成：按 HARVEST_RETRY_SEC 短间隔重试
    - 没有待收/生长中的花：保持原轮询间隔
    """
    if not _harvest_due_at:
        return wait
    left = _harvest_due_at - time.time()
    if left <= 0:
        left = HARVEST_RETRY_SEC
    return min(wait, max(0.0, left))


_load_due()


def read_lands(page) -> dict:
    global _away_since, _away_scene
    # 游戏弹出「网络已断开连接！」时，后面读到的都是死数据，直接抛给上层立刻重连
    down = core.network_down(page)
    if down:
        raise core.NetworkDown(down)
    data = page.evaluate(READ_LANDS_JS, LAND_GROUP)
    if data.get("ok"):
        _reset_away()
        return data
    # 1) 省电锁屏 → 滑动解锁
    un = page.evaluate(core.UNLOCK_JS)
    if un.get("ok"):
        core.log("检测到省电锁屏，已自动解锁")
        page.wait_for_timeout(1500)
        data = page.evaluate(READ_LANDS_JS, LAND_GROUP)
        if data.get("ok"):
            _reset_away()
            return data
    # 2) 用户停在图鉴/商店/竞赛等页面：让路，不抢回主场景
    info = page.evaluate(SCENE_JS) or {}
    if info.get("ok") and not info.get("atHome") and not info.get("loading") and info.get("scenes"):
        _away_scene = "/".join(info["scenes"])
        if not _away_since:
            _away_since = time.time()
            core.log(f"当前在「{_away_scene}」，先让路；鲜花到期后再回主场景")
        return {"ok": False, "away": True, "scenes": info["scenes"],
                "reason": f"用户正在「{_away_scene}」页面"}
    return data


def read_settled_lands(page, names=(), timeout: float = 5.0) -> dict:
    """读地块并等服务端把本轮收获结果推下来。

    收获回包和地块状态推送之间有 1~3 秒延迟：过早读到的低号地块还是「生长/可收」，
    会被当成非空地跳过，结果把后面的地块先种了 —— 这就是种植顺序错乱的根源。
    这里等到「没有在途请求」且「本轮收获的地块不再是生长/可收」再返回。

    超时后仍被 `_isRqsting` 卡住的地块（后台挂起/回调丢失会一直锁着）会被强制解锁
    并重读：否则这些地永远进不了空地图，低号空地会被跳过、后面的地先种。
    """
    end = time.time() + timeout
    watch = set(names)
    data = read_lands(page)
    while time.time() < end and not core.STOP:
        lands = data.get("lands") or []
        busy = any(x.get("busy") for x in lands)
        lag = any(x.get("name") in watch and x.get("state") in (2, 3) for x in lands)
        if not busy and not lag:
            break
        page.wait_for_timeout(300)
        data = read_lands(page)
    stuck = [x["name"] for x in (data.get("lands") or []) if x.get("busy")]
    if stuck and not core.STOP:
        for name in stuck:
            page.evaluate(BUSY_RESET_JS, name)
        core.log(f"解锁 {len(stuck)} 块残留请求锁的地块（{', '.join(stuck[:5])}"
                 f"{'…' if len(stuck) > 5 else ''}），按最新状态继续")
        page.wait_for_timeout(200)
        data = read_lands(page)
    return data


def free_speedup(page, lands, limit: int = FREE_SPEEDUP_SEC) -> list[str]:
    """剩余 ≤ limit 秒的地块触发一次免费加速（服务端一次加速所有窗口内地块）。

    返回本次触发的地块名列表；没有窗口内地块或调用失败时返回空列表。
    """
    global _FREE_SPLIT_LOGGED, _last_free_ts
    if limit <= 0:
        return []
    # 限流：两次免费加速至少间隔 FREE_GAP_SEC，避免每轮 30 秒都发一次写请求
    if time.time() - _last_free_ts < FREE_GAP_SEC:
        return []
    cand = [x["name"] for x in lands
            if x["state"] == 2 and x["leftSec"] is not None and 0 < x["leftSec"] <= limit]
    if not cand:
        _FREE_SPLIT_LOGGED = False
        return []
    # 防拆批：同一批（同一次种植、同一成熟时间）要么全部进免费窗口，要么都不动。
    # 否则先熟几块先收，同批的花被拆成两批收，地里就参差不齐了。
    groups: dict[int, list[dict]] = {}
    for x in lands:
        if x.get("state") == 2 and x.get("nextTime"):
            groups.setdefault(int(x["nextTime"]) // 3000, []).append(x)
    for g in groups.values():
        inside = [x for x in g if x["leftSec"] is not None and 0 < x["leftSec"] <= limit]
        outside = [x for x in g if x["leftSec"] is not None and x["leftSec"] > limit]
        if inside and outside:
            if not _FREE_SPLIT_LOGGED:
                _FREE_SPLIT_LOGGED = True
                core.log(f"免费加速暂缓：{len(inside)}/{len(g)} 块同批地块还没全部进入"
                         f" {limit}s 窗口，等整批一起加速，避免拆批收获")
            return []
    _FREE_SPLIT_LOGGED = False
    res = page.evaluate(SPEED_FREE_JS) or {}
    if not res.get("ok"):
        core.log(f"免费加速跳过：{res.get('reason')}")
        return []
    _last_free_ts = time.time()
    end = time.time() + 8
    st = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        st = page.evaluate(SPEED_FREE_STATUS_JS) or {}
        if st.get("done"):
            break
    names = "、".join(cand[:6]) + ("…" if len(cand) > 6 else "")
    if st.get("ok"):
        core.log(f"免费加速 {len(cand)} 块（剩余 ≤{limit}s：{names}）")
        return cand
    core.log(f"免费加速未生效（剩余 ≤{limit}s：{names}）")
    return []


def wait_matured(page, names, seconds: float = 10.0) -> list[dict]:
    """加速后等整批地块都变成成熟再返回，避免只熟了前面几块就抢先收。

    超时后仍返回最新地块列表，由调用方按实际成熟情况收获。
    """
    targets = set(names or [])
    if not targets:
        return []
    end = time.time() + seconds
    lands: list[dict] = []
    while not core.STOP:
        lands = read_lands(page).get("lands") or []
        left = {x["name"] for x in lands if x["name"] in targets and not is_mature(x)}
        if not left:
            return lands
        if time.time() >= end:
            return lands
        page.wait_for_timeout(500)
    return lands


def wait_watered(page, names, timeout: float = 1.5):
    """浇水提交后尽快进入收获：轮询地块状态，确认这批地已不再是缺水态就立即返回。

    最多等 timeout 秒；即使还有地块没刷新也直接返回——收获只会挑成熟地块，
    提前返回不会收错，只会把没来得及刷新的地留给下一轮。
    返回最后一次读到的地块列表（没传目标地块时返回 None），调用方可直接复用。
    """
    targets = set(names or [])
    if not targets:
        return None
    lands = None
    end = time.time() + timeout
    while time.time() < end and not core.STOP:
        lands = read_lands(page).get("lands") or []
        if not any(x["name"] in targets and x["state"] == 1 for x in lands):
            return lands
        page.wait_for_timeout(120)
    return lands


def harvest(page, lands, args) -> tuple[int, int, int]:
    """收获全部成熟地块：>=batch_min 走批量提交，零头逐块。

    收获数量不设上限（不受 --max-actions 限制），成熟多少收多少。
    返回 (动作数, 尝试数, 生效数)
    """
    acted = attempts = touched = 0
    global _HARVEST_NAMES
    _HARVEST_NAMES = []
    fails = 0                      # 连续被服务端拒绝的次数：达到 3 次立即收手，避免刷请求
    mature = [x for x in lands if is_mature(x) and not x["busy"]]
    if len(mature) >= args.batch_min:
        attempts += 1
        names = [x["name"] for x in mature]
        _HARVEST_NAMES.extend(names)
        hgap = int(getattr(args, "harvest_gap", 400) or 400)
        ok, st = bulk_action(page, names, OP_HARVEST, gap=hgap)
        if ok:
            core.log(f"批量收获提交 {len(names)} 块（间隔 {hgap}ms，发起 {st.get('fired')}）")
            time.sleep(2.5)
            after = read_lands(page).get("lands") or []
            left = [x["name"] for x in after if is_mature(x)]
            done_names = set(names) - set(left)
            done_n = len(done_names)
            acted += done_n
            if done_n:          # 只有真的收下来了才算有效动作
                touched += 1
                core.note_rqst(True)   # 请求层确实有回包，清掉连续无回包计数
            else:
                core.note_denied("批量收获未生效")
            core.log(f"批量收获生效 {done_n}/{len(names)}" + (f"，剩余 {len(left)} 块留待下轮" if left else ""))
            lands = [x for x in after if x["name"] not in done_names]
        else:
            core.log(f"批量收获提交失败（{st.get('reason')}），改为逐块")

    for x in lands:
        if core.STOP:
            break
        if not is_mature(x) or x["busy"]:
            continue
        # 长循环里也要能第一时间发现「数据异常」弹窗，而不是等整轮跑完
        ban = core.check_ban(page)
        if ban:
            core.log(f"[风控] 检测到异常提示：{ban}，停止收获", mod="风控")
            core.STOP = True
            break
        attempts += 1
        _HARVEST_NAMES.append(x["name"])
        ok, info = act(page, x["name"], OP_HARVEST, None, mature_hint=True)
        core.log(f"收获 {x['name']}（花 {x['flowerId']}）→ {'成功' if ok else info.get('reason')}"
                 f" {info.get('before', {}).get('state')}→{info.get('after', {}).get('state')}")
        if ok:
            fails = 0
            acted += 1
            touched += 1
            core.note_rqst(True)       # 单块收获成功 = 请求层有回包
        else:
            fails += 1
            if fails >= 3:
                core.log(f"连续 {fails} 块收获被服务端拒绝，停止本轮（可能已被限流），"
                         f"剩余留待下轮")
                break
        time.sleep(random.uniform(args.jitter, args.jitter * 2))
    return acted, attempts, touched


def harvest_one_key(page, lands, args) -> tuple[int, int, int] | None:
    """系统「一键收」：harvestOneKey 一次收完全部成熟地块。

    返回 None 表示接口不可用/回包失败，调用方退回逐块收获。
    """
    global _HARVEST_NAMES
    mature = [x for x in lands if is_mature(x) and not x["busy"]]
    _HARVEST_NAMES = [x["name"] for x in mature]
    if not mature:
        return 0, 0, 0
    res = page.evaluate(HARVEST_ONE_KEY_JS) or {}
    if not res.get("ok"):
        core.log(f"一键收获不可用（{res.get('reason')}），改为逐块")
        return None
    names = set(_HARVEST_NAMES)
    end = time.time() + 15
    st = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        st = page.evaluate(HARVEST_ONE_KEY_STATUS_JS) or {}
        now = read_lands(page).get("lands") or []
        if not any(x["name"] in names and is_mature(x) for x in now):
            break
        if st.get("done"):
            break
    if st.get("done") and not st.get("ok"):
        core.log(f"一键收获失败（{st.get('err') or '未知错误'}），改为逐块")
        return None
    after = read_lands(page).get("lands") or []
    left = {x["name"] for x in after if is_mature(x)}
    done_n = len(names - left)
    core.log(f"一键收获 {done_n}/{len(names)} 块")
    if done_n:
        core.note_rqst(True)
    return done_n, 1, (1 if done_n else 0)


def harvest_all(page, lands, args) -> tuple[int, int, int]:
    """收获入口：优先系统一键收，失败再退回逐块/批量收获"""
    res = harvest_one_key(page, lands, args)
    if res is None:
        res = harvest(page, lands, args)
    # 收获会改变鲜花库存：同步更新 flower_stats.json，保证统计文件与游戏一致
    if res[0] and not getattr(args, "dry_run", False):
        try:
            sync_live_stats(page, int(getattr(args, "plant_under", 0) or 0))
        except Exception as e:
            core.log(f"收获后同步鲜花统计失败：{e!r}", mod="我的鲜花")
    return res


# 竞赛独占主循环期间，成熟鲜花不能一直挂着：最多每隔这么久收一次
BUSY_HARVEST_GAP = 20.0
_last_busy_harvest = 0.0


def harvest_only(page, args, why: str = "竞赛独占期间") -> int:
    """只保留「收成熟鲜花」这一件事：不种、不浇、不加速。

    竞赛任务即将开出、以及夜间低写入时段都用它；没有成熟鲜花时立即返回。
    """
    global _last_busy_harvest
    now = time.time()
    if now - _last_busy_harvest < BUSY_HARVEST_GAP:
        return 0
    data = read_lands(page)
    if not data.get("ok"):
        return 0
    lands = data["lands"]
    _prune_race_lands(lands, _race_lands)
    # 同样以服务端推送的成熟状态为准：本地倒计时到点但还没推送时先短等，避免无效收获
    lands = wait_push(page, lands)
    mature = [x for x in lands if is_mature(x) and not x["busy"]]
    if not mature:
        return 0
    _last_busy_harvest = now
    core.log(f"{why}收获成熟鲜花 {len(mature)} 块",
             mod="公会竞赛" if why == "竞赛独占期间" else "鲜花种植")
    acted, _, _ = harvest_all(page, lands, args)
    return acted


def plant_batch(page, fid: int, lands: list[dict], args) -> tuple[bool, int, list[str]]:
    """系统「批量种」：plantBatch 一次种下整组连片地块。

    同一请求内的地块由服务端统一设置成熟时间，保证同批种、同批熟、同批收。
    返回 (接口是否可用, 已种成块数, 仍未种上的地块名)。
    接口不可用时调用方退回逐块 bulk_action。
    """
    ids = [x["landId"] for x in lands if x.get("landId")]
    names = [x["name"] for x in lands]
    if not ids:
        return False, 0, names
    res = page.evaluate(PLANT_BATCH_JS, [ids, int(fid)]) or {}
    if not res.get("ok"):
        core.log(f"批量种植不可用（{res.get('reason')}），改为逐块")
        return False, 0, names
    end = time.time() + 20
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        st = page.evaluate(PLANT_BATCH_STATUS_JS) or {}
        if st.get("done"):
            if not st.get("ok"):
                core.log(f"批量种植回包失败（{st.get('err') or '未知错误'}）")
            break
    page.wait_for_timeout(1200)
    after = read_lands(page).get("lands") or []
    empty = {x["name"] for x in after if x["state"] == 0}
    pending = [n for n in names if n in empty]
    done_n = len(names) - len(pending)
    core.log(f"批量种植提交 {len(names)} 块（花 {fid}）→ 生效 {done_n}")
    return True, done_n, pending


def water_batch(page, lands: list[dict], args) -> tuple[bool, int, list[str]]:
    """系统「批量浇水」：waterBatch 一次浇下本轮选中的地块（1 滴/块）。

    只传本轮按水滴预算挑出的地块，不用 waterOneKey，避免把水滴一次浇光。
    返回 (接口是否可用, 已浇成块数, 仍缺水的地块名)。
    """
    ids = [x["landId"] for x in lands if x.get("landId")]
    names = [x["name"] for x in lands]
    if not ids:
        return False, 0, names
    res = page.evaluate(WATER_BATCH_JS, ids) or {}
    if not res.get("ok"):
        core.log(f"批量浇水不可用（{res.get('reason')}），改为逐块")
        return False, 0, names
    end = time.time() + 15
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        st = page.evaluate(WATER_BATCH_STATUS_JS) or {}
        if st.get("done"):
            if not st.get("ok"):
                core.log(f"批量浇水回包失败（{st.get('err') or '未知错误'}）")
            break
    after = wait_watered(page, names, timeout=6.0) or (read_lands(page).get("lands") or [])
    dry_left = {x["name"] for x in after if x["state"] == 1}
    pending = [n for n in names if n in dry_left]
    done_n = len(names) - len(pending)
    core.log(f"批量浇水提交 {len(names)} 块 → 生效 {done_n}")
    return True, done_n, pending


def run(page, args) -> tuple[int, int, int, bool]:
    """跑一轮花园动作。返回 (动作数, 收获尝试数, 生效数, 场景是否可用)。

    「收获尝试数/生效数」用于上层判断游戏会话是否挂死；其它功能模块由入口统一调度。
    """
    global _RACE_DEMAND_SIG, _RACE_COVERED_SIG, _STOCK_PLAN_LOGGED, _RESERVE_EMPTY_LOGGED, _due_at
    global _LAYOUT_SHORTAGE_LOGGED, _harvest_due_at
    data = read_lands(page)
    if not data.get("ok") and data.get("away"):
        # 用户在别的页面浏览：安静让路；只有鲜花该处理时才切回主场景
        if not should_return_home():
            return 0, 0, 0, False
        core.log(f"鲜花已到处理时间，从「{_away_scene}」返回主场景")
        page.evaluate(core.RETURN_HOME_JS)
        page.wait_for_timeout(1800)
        data = read_lands(page)
    if not data.get("ok"):
        core.log(f"跳过本轮：{data.get('reason')}")
        return 0, 0, 0, False

    lands = data["lands"]
    limit = getattr(args, "free_speedup", FREE_SPEEDUP_SEC)
    if getattr(args, "night_now", False):
        # 夜间不做免费加速（省写请求），但按自然成熟时间准点唤醒收获
        limit = 0
    _due_at = compute_due(lands, limit)
    # 免费加速窗口也作为唤醒点：剩余 ≤limit 时立刻回来加速，不靠轮询碰运气
    _harvest_due_at = compute_harvest_due(lands, limit)
    _save_due()
    write_land_total(len(lands))
    sync_speed_state(page)
    _prune_race_lands(lands, _race_lands)

    # 0) 免费加速：倒计时进入免费窗口的地块直接加速成熟，紧接着本轮的收获就会收掉
    sped = [] if args.dry_run else free_speedup(page, lands, limit)
    if sped:
        lands = wait_matured(page, sped)
        _prune_race_lands(lands, _race_lands)
    # 收获前优先用服务端推送的成熟状态：本地倒计时到点但推送未到时先短等，
    # 避免凭本地估算发一次无效的收获写请求
    if not args.dry_run:
        lands = wait_push(page, lands)

    counts = {0: 0, 1: 0, 2: 0, 3: 0}
    unknown = 0
    for x in lands:
        s = x["state"]
        if s in counts:
            counts[s] += 1
        else:
            unknown += 1
    busy_n = sum(1 for x in lands if x["busy"])
    # 本地倒计时已到、但服务端还没推 state=3 的地块：按成熟处理，补偿推送延迟
    stale_mature = sum(1 for x in lands if x["state"] == 2 and is_mature(x))
    land_line = (f"地块 {len(lands)}：空 {counts[0]} / 缺水 {counts[1]} / 生长 {counts[2]} / 可收 {counts[3]}"
                 + (f" / 本地已到期 {stale_mature}" if stale_mature else "")
                 + (f" / 未知 {unknown}" if unknown else "")
                 + (f"（{busy_n} 块等待回包）" if busy_n else ""))
    # 状态分布没变化就不重复打印，避免每轮刷同样的日志
    global _last_land_key
    land_key = (len(lands), counts[0], counts[1], counts[2], counts[3], stale_mature, unknown, busy_n)
    if args.dry_run or land_key != _last_land_key:
        _last_land_key = land_key
        core.log(land_line)
    # 所有地块都卡在请求里：服务端长时间无回包，本轮什么都做不了 → 交给上层自愈（累计 4 次重启浏览器）
    if lands and busy_n == len(lands):
        core.log("全部地块都在等待回包，判定会话挂死")
        core.note_rqst(False)       # 计入连续无回包次数，累计到阈值会直接重启浏览器
        return 0, 0, 0, False

    if args.dry_run:
        for x in [x for x in lands if is_mature(x)][:5]:
            core.log(f"  [待收] {x['name']} 花={x['flowerId']} 已收次数={x['harvestCnt']}"
                     f"（state={x['state']}，剩余 {x['leftSec']}s）")
        for x in [x for x in lands if x["state"] == 0][:5]:
            core.log(f"  [待种] {x['name']}（有数据={x['hasData']}）")
        for x in sorted([x for x in lands if x["state"] == 2 and x["leftSec"] is not None],
                        key=lambda y: y["leftSec"])[:3]:
            core.log(f"  [生长] {x['name']} 还有 {x['leftSec']}s")
        return 0, 0, 0, True

    acted = 0
    attempts = 0
    touched = 0

    # 补种默认花：优先命令行指定，其次 --default-flower
    fallback_fid = args.flower or args.default_flower

    def bid(x):
        return random.uniform(args.jitter, args.jitter * 2)

    # 1) 收获：优先系统「一键收」，接口不可用时退回批量/逐块
    h_acted, h_attempts, h_touched = harvest_all(page, lands, args)
    acted += h_acted
    attempts += h_attempts
    touched += h_touched

    # 2) 补种空地：按花 id 分组后批量提交，零头逐块
    #    先等本轮收获的地块状态落定，否则低号地块会因推送延迟被跳过、后面的地先种（顺序错乱）
    data = read_settled_lands(page, _HARVEST_NAMES)
    if data.get("ok"):
        groups: dict[int, list[str]] = {}
        # 空地按地号升序分配：游戏节点顺序是 land31→land0→land63→land32，
        # 同一批会跨地图两端，种出来东一块西一块；按地号排则是连续的一片
        empty = sorted([x for x in data["lands"] if x["state"] == 0 and not x["busy"]],
                       key=land_no)
        # 竞赛、布局登记、缺省花补种共用这个顺序

        # 地里已有同品种的地块（缺水/生长/成熟都算），两处补种都要扣掉它们将来的产量
        growing: dict[int, int] = {}
        for x in data["lands"]:
            fid0 = x.get("flowerId")
            if fid0 and x["state"] in (1, 2, 3):
                growing[fid0] = growing.get(fid0, 0) + 1
        # 本轮已经分配出去的空地（竞赛优先种的那部分）
        planned: dict[int, int] = {}
        # 竞赛优先占用的地块 → 花 id；赛后按常规规则重新分配
        race_plan: dict[str, int] = {}
        demand = fml_race.plant_demand() if getattr(args, "race", False) else {}
        # 本轮实际提交过收获的花 id：只要收过竞赛鲜花，就要立刻重拉服务端进度，
        # 否则缓存的缺口还是收花前的旧值，会照着旧缺口多种一批（实测多种 12 块）
        harv_names = set(_HARVEST_NAMES)
        harv_fids = {x.get("flowerId") for x in lands
                     if x.get("name") in harv_names and x.get("flowerId")}
        if demand and (harv_fids & set(demand)):
            before = sum(demand.values())
            demand = fml_race.refresh_demand(page)
            core.log(f"竞赛收获后刷新进度：还差 {before} → {sum(demand.values())} 朵",
                     mod="公会竞赛")
        # 竞赛任务结束（demand 为空）时提示一次：地块按常规规则恢复种植
        _log_race_restore(demand, _race_lands)

        # a) 竞赛优先（最高优先级）：认领中的鲜花收获任务，先按缺口安排空地，
        #    剩下的空地才交给下面的布局登记与缺省花补种逻辑
        if demand:
            sig = tuple(sorted(demand.items()))
            meta = flower_meta()
            covered = []          # 地里剩余产量已经够、不需要补种的竞赛花
            todo = []             # 需要补种的竞赛花：(fid, need, existing, output, per, left_need)
            for fid, need in demand.items():
                if fid not in meta:
                    # 任务要求的鲜花自己还没有：不能按缺省 12 朵/块瞎估算，
                    # 也不安排空地；由公会竞赛模块提示「还未拥有该种鲜花，请再次确认该鲜花种植任务」
                    continue
                per = per_plot_harvest(fid, meta)
                # 一块一块地算地里还能产出多少：剩余收获次数 × 每茬朵数。
                # 已经收过几茬的地只能按剩余次数算（例如 freq=4、cropGets=3、已收 3 茬 →
                # 只剩 1×3=3 朵），不能整块按满产 12 朵算
                existing = 0
                existing_output = 0
                for x in data["lands"]:
                    if x.get("flowerId") != fid or x["state"] not in (1, 2, 3):
                        continue
                    existing += 1
                    rem = x.get("remainingHarvest")
                    gets = x.get("cropGets")
                    if rem is not None and gets:
                        existing_output += max(0, int(rem)) * int(gets)
                    else:
                        existing_output += per      # 读不到剩余次数时按整茬兜底
                left_need = need - existing_output
                if left_need <= 0:
                    covered.append((fid, existing, existing_output, need))
                else:
                    todo.append((fid, need, existing, existing_output, per, left_need))
            # 汇总只统计「地里产量不够、真需要补种」的任务：
            # 全部已被地里产量覆盖时不再提示「当前没有空地」，避免与「无需补种」自相矛盾
            if sig != _RACE_DEMAND_SIG:
                _RACE_DEMAND_SIG = sig
                if todo:
                    lack = sum(x[5] for x in todo)
                    extra = ("；当前没有空地，等收获后再补" if not empty
                             else "，优先安排空地补种")
                    core.log(f"竞赛优先：{len(demand)} 个鲜花种植任务（共需 {sum(demand.values())} 朵），"
                             f"{len(todo)} 个需补种（还缺 {lack} 朵）{extra}", mod="公会竞赛")
            for fid, need, existing, existing_output, per, left_need in todo:
                # 规则：补种地块数 = (竞赛要求数量 - 地里可产出数量) / 每块产量，向上取整；
                # 游戏必须 4 块一组种，所以再向上取 4 的倍数
                want = round4((left_need + per - 1) // per)
                take_n = min(len(empty), want)
                take_n -= take_n % 4
                take = empty[:take_n]
                del empty[:take_n]
                groups.setdefault(fid, []).extend(x["name"] for x in take)
                for x in take:
                    name = x["name"]
                    race_plan[name] = fid
                    _race_lands.setdefault(name, fid)
                planned[fid] = planned.get(fid, 0) + len(take)
                core.log(f"竞赛优先种植：花 {fid}（要求还差 {need} 朵，地里已有 {existing} 块"
                         f"剩余可产 {existing_output} 朵，还缺 {left_need} 朵，新种每块约 {per} 朵）"
                         f"→ 种 {len(take)}/{want} 块（预计新增 {len(take) * per} 朵）",
                         mod="公会竞赛")
                if len(take) < want:
                    core.log(f"竞赛种植：空地不足，还差 {want - len(take)} 块，等下一轮收获后再补",
                             mod="公会竞赛")
            # 不要每轮刷屏：同一组缺口只提示一次「为什么不种」
            if covered and sig != _RACE_COVERED_SIG:
                _RACE_COVERED_SIG = sig
                for fid, n, out, need in covered:
                    core.log(f"竞赛无需补种：花 {fid} 地里 {n} 块剩余可产 {out} 朵"
                             f"≥ 还差 {need} 朵，空地先留给补库存/布局登记", mod="公会竞赛")
        else:
            _RACE_DEMAND_SIG = None
            _RACE_COVERED_SIG = None

        # b1) 补库存：按（阈值 - 库存）/ 每块产量算补充地块数
        if getattr(args, "plant_under", 0) > 0 and not args.flower:
            meta = flower_meta()
            counts = flower_counts(page, list(meta))
            target = int(args.plant_under)
            # 同步「现有库存 / 补充地块数」到 flower_stats.json
            write_stats_plan(counts, target)
            cands = []
            for fid, c in counts.items():
                num = int(c.get("num") or 0)
                if num >= target:
                    continue
                # 库存和种子都为 0 的品种种不了（种植消耗的是花材本身）：
                # 只在空地上留下一堆种不上的洞，直接跳过
                if num <= 0 and int(c.get("seed") or 0) <= 0:
                    continue
                per = per_plot_harvest(fid, meta)
                it = meta.get(fid) or {}
                q = it.get("quality") or ""
                planted = growing.get(fid, 0) + planned.get(fid, 0)
                # 用户规则：(计划库存 - 现有库存) / 每块地产量，向上取整
                total_need = (max(0, target - num) + per - 1) // per
                need_plots = max(0, total_need - planted)
                if need_plots <= 0:
                    continue
                # 成熟时间（growSec）升序：先种短周期花，再种长周期花
                cands.append((int(it.get("growSec") or 0) or 10 ** 9, fid,
                              need_plots, per, planted, total_need, num, q,
                              it.get("name") or ""))
            # 按成熟时间升序逐个品种安排；顺序不随库存变化，
            # 保证一个品种补到目标数量后，才会轮到下一个品种。
            cands.sort()
            # 补库存计划：只在本次挂机运行第一次输出一次
            if cands and not _STOCK_PLAN_LOGGED:
                by_q = {}
                alloc_sum = 0
                for _g, _f, need_plots, _p, _pl, _t, _n, q, _fn in cands:
                    key = q or "未知品质"
                    by_q[key] = by_q.get(key, 0) + need_plots
                    alloc_sum += round4(need_plots)
                free_n = len(empty)
                txt = "、".join(f"{k} {v} 块" for k, v in by_q.items())
                gap = f"，空地还差 {alloc_sum - free_n} 块留待后续" if alloc_sum > free_n else ""
                core.log(f"补库存计划：{txt}（共需 {alloc_sum} 块，当前空地 {free_n} 块{gap}；"
                         f"按成熟时间从短到长依次补）")
                _STOCK_PLAN_LOGGED = True
            planted_by_q = {}   # 品质 → [本轮安排的块数, ["花名 N", ...]]
            for grow_sec, fid, need_plots, per, planted, total_need, num, q, fname in cands:
                alloc = round4(need_plots)        # 需 25 块按 28 块种（4 的倍数）
                if alloc <= 0:
                    continue                      # 不足 4 块的余数留到以后凑整
                take_n = min(len(empty), alloc)
                take_n -= take_n % 4
                take = empty[:take_n]
                del empty[:take_n]
                if not take_n:
                    continue
                groups.setdefault(fid, []).extend(x["name"] for x in take)
                planned[fid] = planned.get(fid, 0) + take_n
                arr = planted_by_q.setdefault(q or "未知品质", [0, []])
                arr[0] += take_n
                arr[1].append(f"{fname or ('花 ' + str(fid))} {take_n}")
            # 按品质汇总输出本轮补种安排
            for qn, (cnt, parts) in planted_by_q.items():
                more = f" 等 {len(parts)} 种" if len(parts) > 4 else ""
                core.log(f"安排补种 {qn} {cnt} 块：" + "、".join(parts[:4]) + more)

        # b2) 布局登记：按页面配置的鲜花与地块数安排空地
        #     [{"fid": 23632, "name": "水蓝球根海棠", "plots": 32}, ...]
        layout = getattr(args, "layout_plan", None) or []
        if layout and not args.flower:
            shortage = 0
            for item in layout:
                try:
                    fid = int(item.get("fid") or 0)
                    want = int(item.get("plots") or 0)
                except (AttributeError, TypeError, ValueError):
                    continue
                if fid <= 0 or want <= 0:
                    continue
                already = growing.get(fid, 0) + planned.get(fid, 0)
                need = round4(want) - already      # 目标也按 4 的倍数种
                if need <= 0:
                    continue
                take_n = min(len(empty), need)
                take_n -= take_n % 4
                take = empty[:take_n]
                del empty[:take_n]
                if take:
                    groups.setdefault(fid, []).extend(x["name"] for x in take)
                    planned[fid] = planned.get(fid, 0) + len(take)
                    label = item.get("name") or f"花 {fid}"
                    core.log(f"布局登记种植：{label}（花 {fid}）目标 {want} 块，"
                             f"已有 {already} 块 → 本轮种 {len(take)} 块")
                if len(take) < need:
                    shortage += need - len(take)
            # 缺地是所有品种共用的状态：整轮只提示一次，且同一段缺地期不重复刷
            if shortage:
                if not _LAYOUT_SHORTAGE_LOGGED:
                    _LAYOUT_SHORTAGE_LOGGED = True
                    if not empty:
                        core.log("布局登记：目前没有空地，等下一轮地块空出来再继续")
                    else:
                        core.log(f"布局登记：空地不足（还差 {shortage} 块），下一轮继续")
            else:
                _LAYOUT_SHORTAGE_LOGGED = False

        # c) 补库存补满后，剩余空地按「缺省鲜花设置」处理（一次批量提交，不设 16 块上限）
        plant_mode = (getattr(args, "plant_mode", "") or
                      ("stock" if getattr(args, "plant_under", 0) > 0 else "layout"))
        default_mode = getattr(args, "default_mode", "flower") or "flower"
        if empty and plant_mode == "stock":
            if default_mode == "flower" and fallback_fid:
                groups.setdefault(fallback_fid, []).extend(x["name"] for x in empty)
                core.log(f"缺省花：剩余 {len(empty)} 块空地一次补种（花 {fallback_fid}）")
            elif default_mode == "flower":
                core.log(f"剩余空地 {len(empty)} 块：未指定缺省花，跳过补种")
            elif not _RESERVE_EMPTY_LOGGED:
                _RESERVE_EMPTY_LOGGED = True
                core.log(f"缺省花设置：保留空地，本轮 {len(empty)} 块空地不种植")

        # 本轮每块空地的目标品种：批量失败或不足 batch_min 的地块逐块补种时必须沿用，
        # 不能用缺省花兜底，否则某个品种没补齐就先混进了缺省花
        plan_fid = {name: fid for fid, names in groups.items() for name in names}

        lands_by_name = {x["name"]: x for x in (data.get("lands") or [])}
        for fid, names in groups.items():
            if len(names) < args.batch_min:
                continue
            span = f"{names[0]}~{names[-1]}" if len(names) > 1 else names[0]
            targets = [lands_by_name[n] for n in names if n in lands_by_name]
            # 优先走系统「批量种」：同一请求内整组地块共用成熟时间，同批熟、同批收
            used, done_n, pending = (False, 0, list(names))
            if targets:
                used, done_n, pending = plant_batch(page, fid, targets, args)
            if not used:
                ok, st = bulk_action(page, names, OP_PLANT, fid, gap=args.batch_gap)
                if ok:
                    core.log(f"批量种植提交 {len(names)} 块（花 {fid}，地号 {span}，"
                             f"间隔 {args.batch_gap}ms，发起 {st.get('fired')}）")
                    time.sleep(5)
                    after = read_lands(page).get("lands") or []
                    empty_all = {x["name"] for x in after if x["state"] == 0}
                    # 只重试本组还没种上的地块：其它品种的空地要留给各自的分组，
                    # 混用当前组的 fid 会把整片地种成一个品种，布局就乱了
                    pending = [n for n in names if n in empty_all]
                    done_n = len(names) - len(pending)
                else:
                    core.log(f"批量种植提交失败（{st.get('reason')}），改为逐块")
            acted += done_n
            if done_n:
                core.note_rqst(True)   # 种植有回包，清掉连续无回包计数
            else:
                core.note_denied("批量种植未生效")
            core.log(f"批量种植生效 {done_n}/{len(names)}（花 {fid}，地号 {span}）"
                     + (f"，{len(pending)} 块留待逐块补种" if pending else ""))

        data = read_lands(page)
        planted = 0          # 单独的计数：不能因为本轮收获动作多就跳过补种
        plant_fails = 0      # 连续被服务端拒绝的次数：达到 3 次立即收手
        # 逐块补种保持游戏地块节点顺序（与收获顺序一致），保证动作顺序与分配顺序一致
        for x in (data.get("lands") or []):
            if planted >= args.max_actions or core.STOP:
                break
            if x["state"] != 0 or x["busy"]:
                continue
            if x["name"] in race_plan:
                fid = race_plan[x["name"]]      # 竞赛地块按竞赛花补种
            elif x["name"] in plan_fid:
                fid = plan_fid[x["name"]]
            else:
                # 本轮计划之外的空地（多为之前还在等回包、现在才变空闲）：
                # 单块不种，等下一轮凑成 4 块一组再统一安排
                continue
            if not fid:
                continue
            ok, info = act(page, x["name"], OP_PLANT, fid, wait=2.2)
            if ok:
                plant_fails = 0
                acted += 1
                planted += 1
            else:
                core.log(f"种植 {x['name']}（花 {fid}）失败：{info.get('reason')}")
                plant_fails += 1
                if plant_fails >= 3:
                    core.log(f"连续 {plant_fails} 块补种被服务端拒绝，停止本轮（可能已被限流）")
                    break
            time.sleep(bid(x))

        # 兜底校验：确认这轮真的没有漏种
        if groups:
            left_empty = [x["name"] for x in (read_lands(page).get("lands") or [])
                          if x["state"] == 0 and x["name"] not in race_plan]
            if left_empty:
                core.log(f"仍有 {len(left_empty)} 块空地未种上（{', '.join(left_empty[:5])}），下一轮继续")

    # 3) 可选浇水：1 滴/块，按当前水滴能浇多少浇多少（4 块一组只用于种植）
    if args.water:
        data = read_lands(page)
        dry_all = [x for x in (data.get("lands") or []) if x["state"] == 1 and not x["busy"]]
        dry_all.sort(key=land_no)
        # 缺水多于水滴时先收水桶补水（自然恢复上限 65 滴，收桶随机 +3~7，广告可 +30）
        water_budget = None
        if not args.dry_run:
            if getattr(args, "water_drops", True):
                wst = water_drops.ensure_water(page, len(dry_all), args)
            else:
                # 未开启自动收桶时也必须读当前水滴数：水滴不足时只浇能覆盖的地块，
                # 否则整批浇水请求会因水滴不足被服务端整体拒绝，一块也浇不上
                wst = water_drops.read_state(page)
            try:
                water_budget = max(0, int((wst or {}).get("water", 0)))
            except (TypeError, ValueError):
                water_budget = None
        # 本轮最多能浇多少块：水滴数与缺水数取小（1 滴/块），不足 4 块也照常浇
        batch_n = water_batch_count(len(dry_all), water_budget)
        dry = dry_all[:batch_n]
        if batch_n <= 0:
            if dry_all:
                core.log(f"浇水暂停：当前水滴 {water_budget if water_budget is not None else '未知'} 滴，"
                         f"本轮无可用水滴（缺水 {len(dry_all)} 块），等补水后再浇")
        elif batch_n < len(dry_all):
            core.log(f"浇水：水滴 {water_budget}/{len(dry_all)}，本轮浇 {batch_n} 块，"
                     f"剩余 {len(dry_all) - batch_n} 块等水滴恢复后再浇")
        if dry:
            names = [x["name"] for x in dry]
            # 优先走系统「批量浇水」：一次请求浇完本轮预算内地块
            used, done_n, pending = water_batch(page, dry, args)
            if used:
                acted += done_n
                if done_n:
                    core.note_rqst(True)   # 浇水有回包，清掉连续无回包计数
                else:
                    core.note_denied("批量浇水未生效")
                core.log(f"批量浇水生效 {done_n}/{len(names)}"
                         + (f"，{len(pending)} 块留待下轮" if pending else ""))
            else:
                ok, st = bulk_action(page, names, OP_WATER, gap=args.batch_gap)
                if ok:
                    core.log(f"批量浇水提交 {len(names)} 块（间隔 {args.batch_gap}ms，发起 {st.get('fired')}）")
                    now_lands = wait_watered(page, names)
                    after = now_lands if now_lands is not None else (read_lands(page).get("lands") or [])
                    left = [x["name"] for x in after if x["state"] == 1]
                    done_n = len(set(names) - set(left))
                    acted += done_n
                    if done_n:
                        core.note_rqst(True)   # 浇水有回包，清掉连续无回包计数
                    core.log(f"批量浇水生效 {done_n}/{len(names)}")
                    # 补提交只重试本批还没浇上的地块，不能把未选中的缺水地块一起浇了
                    pending = [n for n in names if n in set(left)]
                    if len(pending) >= args.batch_min:
                        ok2, st2 = bulk_action(page, pending, OP_WATER, gap=args.batch_gap)
                        if ok2:
                            core.log(f"批量浇水补提交 {len(pending)} 块（发起 {st2.get('fired')}）")
                            wait_watered(page, pending)
                else:
                    # 批量失败只补救本轮选中的这批地，不再顺手浇额外地块
                    core.log(f"批量浇水提交失败（{st.get('reason')}），改为逐块")
                    for x in dry:
                        if core.STOP:
                            break
                        ok2, info = act(page, x["name"], OP_WATER, None)
                        core.log(f"浇水 {x['name']} → {'成功' if ok2 else info.get('reason')}")
                        if ok2:
                            acted += 1
                        time.sleep(bid(x))
            # 浇水会让一部分地块直接进入成熟：等服务端推送后紧接着收一次，不等下一轮
            if not core.STOP:
                fresh = wait_push(page, read_lands(page).get("lands") or [])
                mature_now = [x for x in fresh if is_mature(x) and not x["busy"]]
                if mature_now:
                    core.log(f"浇水后立即收获：{len(mature_now)} 块已成熟")
                    h_acted, _h_att, _h_ok = harvest_all(page, mature_now, args)
                    acted += h_acted

    # 注：本轮进入免费加速窗口的地块统一放到下一轮开头处理（compute_harvest_due 会
    # 在窗口开启时提前唤醒），避免同一轮里反复「加速→收获」多发两次写请求。

    # 浇水/收获结束后再写一次水滴状态，页面上的「缺水」就能反映本轮结果
    if not args.dry_run and getattr(args, "water", False) and getattr(args, "water_drops", True):
        try:
            left = read_lands(page).get("lands") or []
            water_drops.write_snapshot(page, sum(1 for x in left if x["state"] == 1))
        except Exception:
            pass

    # 地块使用情况快照：按鲜花品种汇总，供控制台「鲜花种植」卡片展示；
    # 同时按本轮最终地块状态刷新下一次成熟时间，供上层提前唤醒收获
    if not args.dry_run:
        try:
            final_lands = read_lands(page).get("lands") or []
            write_land_usage(final_lands)
            _harvest_due_at = compute_harvest_due(final_lands)
        except Exception:
            pass

    return acted, attempts, touched, True
