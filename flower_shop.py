"""功能模块 2：花卉上架售卖（3 个花架，每架 2 台）。

收金币和上架前都会先确认「广告加成（2 倍金币）」有效；无效时先打开
居民订单 → 加成 → 看广告领取，再继续操作。加成有效时按策略上架高价/低价花艺。
"""

from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path

import core
import resident_orders

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "racks_state.json"

# 花架没有待收/可上架时的最长复查间隔；有倒计时则以台位结束时间为准
RACK_IDLE = 600.0
# 台位等着处理（倒计时已到但状态没刷新 / 有空台没补上）时的短复查间隔。
# 原来这些情况会落到 RACK_IDLE（10 分钟），金币收晚、上架也跟着晚。
RACK_RETRY = 30.0
RACK_EMPTY_RETRY = 120.0
# 与控制台倒计时同口径：end_at 到点即视为售完，再留 2 秒余量防服务端秒差
RACK_READY_GRACE = 2.0
_due_at = 0.0
_lag_note_at = 0.0


def _rack_ready(r, now: float) -> bool:
    """台位是否可收：state==2 或倒计时（end_at）已到

    控制台「花艺售卖」的倒计时就是 end_at，和游戏 getRackState 的公式同源
    （sellStartTime + num×sellTime）。切换场景/挂机暂停时客户端 getRackState
    可能还停在 1，不能拿它当唯一依据，否则已售完的台位要等下一轮才收。
    """
    if r.get("state") == 2:
        return True
    end = float(r.get("end_at") or 0)
    return bool(end) and end + RACK_READY_GRACE <= now


def due_at() -> float:
    """下一次需要处理花架的时刻（本地倒计时；0 表示立即）"""
    return _due_at


def cap_wait(wait: float) -> float:
    """把主循环等待截到花架下一次处理时刻，避免空闲时反复轮询"""
    if _due_at <= 0:
        return wait
    left = _due_at - time.time() - 0.5
    if left <= 0:
        return min(wait, 15.0)      # 到点：最多 15 秒内处理，失败也不会空转
    return min(wait, left)


def _schedule(racks, acted: int = 0, fail: bool = False) -> float:
    """按台位倒计时安排下一次处理：售卖结束就收金币，空台则尽快补货"""
    global _due_at
    now = time.time()
    if fail:
        _due_at = now + 120.0
        return _due_at
    selling = [r.get("end_at") or 0 for r in racks
               if (r.get("end_at") or 0) > now]
    # 倒计时已过（或没有倒计时）却还没变成可收：客户端状态刷新滞后，
    # 不能只按其它台位的结束时间排期，否则这批金币要等到最后一台卖完才收
    lagging = [r for r in racks
               if r.get("state") == 1 and (r.get("end_at") or 0) <= now]
    retry = []
    if any(r.get("state") == 0 for r in racks):
        retry.append(RACK_EMPTY_RETRY)      # 有空台：尽快补货，不能等其它台卖完
    if lagging:
        retry.append(RACK_RETRY)            # 该收了但状态没刷新：30 秒后复查
    if retry:
        _due_at = now + min(retry)
    elif selling:
        _due_at = min(selling)
    elif acted:
        _due_at = now + 300.0       # 本轮刚上架，等售卖进度推进
    elif racks:
        _due_at = now + RACK_RETRY
    else:
        _due_at = now + RACK_IDLE
    return _due_at


def _note_countdown_ready(racks) -> None:
    """按倒计时判定可收、但客户端状态还没刷新：打一条日志，说明口径以控制台倒计时为准"""
    global _lag_note_at
    now = time.time()
    if now - _lag_note_at < 300:
        return
    _lag_note_at = now
    core.log("花架：台" + "、".join(str(r.get("id")) for r in racks)
             + " 倒计时已到、客户端仍显示在售，按 end_at 口径直接收金币")

RACK_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G, mo = W.mo;
  const c = G && G.flowerRackMgr;
  if (!c || !c.mbMap) return { ok: false, reason: '花架管理器不可用' };
  const cfg = c._mCfg || {};
  const sellTime = Number(cfg.$sellTime || 240);
  const now = Date.now();
  const racks = Object.keys(c.mbMap).map(k => {
    const r = c.mbMap[k];
    const d = r && r.d ? r.d : {};
    let money = 0, name = '';
    try { if (d.iid) money = c.getSellMoney(d.iid, d.num); } catch (e) {}
    try { if (d.iid) name = mo.D.get('c_item', d.iid).name || ''; } catch (e) {}
    let endAt = 0;
    try {
      // 和游戏 getRackState 同源：sellStartTime + num × sellTime
      if (d.sellStartTime) {
        const st = (d.sellStartTime.getTime) ? d.sellStartTime.getTime()
                                             : new Date(d.sellStartTime).getTime();
        endAt = st + Number(d.num || 0) * sellTime * 1000;
      }
    } catch (e) {}
    return { id: Number(k), state: c.getRackState(r), iid: d.iid || 0, name,
             num: d.num || 0, money, endAt };
  }).sort((a, b) => a.id - b.id);
  const bag = (G.usrCtrl && G.usrCtrl.getBagItemArr) ? G.usrCtrl.getBagItemArr() : [];
  const sellNum = cfg.$sellNum || 12;
  const prices = [];
  for (const row of bag) {
    const iid = row[0], count = row[1];
    let bType = null;
    try { bType = mo.D.get('c_item', iid).bType; } catch (e) {}
    if (bType !== 3) continue;          // bType=3 才是花艺成品
    let unit = 0;
    try { unit = c.getSellMoney(iid, 1); } catch (e) {}
    if (unit <= 0 || count <= 0) continue;
    prices.push({ iid, count, unit });
  }
  return { ok: true, racks, prices, sellNum, sellTime, now };
}
"""

RACK_AD_JS = """
() => {
  // 广告特权（2倍金币）剩余时间：来自「居民订单 → 加成」弹窗同源的 videoDoubleCtrl
  const G = document.getElementById('game-iframe').contentWindow.G;
  const c = G && G.videoDoubleCtrl;
  if (!c || !c.d) return { ok: false, active: false, remainSec: 0, source: 'videoDoubleCtrl 不可用' };
  const e = c.d.eTime;
  let end = 0;
  if (e && typeof e.getTime === 'function') end = e.getTime();
  else if (typeof e === 'number') end = e;
  else if (typeof e === 'string') end = new Date(e).getTime() || 0;
  const now = Date.now();
  let exist = null;
  try { exist = c.isExist(); } catch (err) {}
  return {
    ok: true,
    active: (exist !== false) && end > now,
    remainSec: Math.max(0, Math.round((end - now) / 1000)),
    source: 'videoDoubleCtrl.d.eTime',
    endTime: end,
    videoCnt: c.d.videoCnt
  };
}
"""

RACK_COLLECT_JS = """
() => {
  const c = document.getElementById('game-iframe').contentWindow.G.flowerRackMgr;
  const errText = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.code !== undefined) return 'code=' + e.code + ' param=' + JSON.stringify(e.param || null).slice(0, 80);
    try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
  };
  window.__rack = { done: false, ok: false, err: null };
  c.recvAll(function () { window.__rack.done = true; window.__rack.ok = true; },
            function (e) { window.__rack.done = true; window.__rack.err = errText(e); });
  return { ok: true };
}
"""

RACK_SELL_JS = """
(args) => {
  const rackId = args[0], iid = args[1], num = args[2];
  const c = document.getElementById('game-iframe').contentWindow.G.flowerRackMgr;
  const r = c && c.mbMap[String(rackId)];
  if (!r) return { ok: false, reason: '找不到花台 ' + rackId };
  const errText = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.code !== undefined) return 'code=' + e.code + ' param=' + JSON.stringify(e.param || null).slice(0, 80);
    try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
  };
  window.__rack = { done: false, ok: false, err: null };
  r.sell(iid, num, function () { window.__rack.done = true; window.__rack.ok = true; },
                 function (e) { window.__rack.done = true; window.__rack.err = errText(e); });
  return { ok: true };
}
"""

RACK_STATUS_JS = "() => window.__rack || null"


def read_racks(page) -> dict:
    return page.evaluate(RACK_STATE_JS)


def poll_state(page) -> dict:
    """每轮把花架售卖状态写进 racks_state.json（台位、花艺、数量、剩余时间）"""
    try:
        st = read_racks(page) or {}
    except Exception:
        return {}
    if not st.get("ok"):
        return {}
    racks = []
    now = time.time()
    for r in st.get("racks") or []:
        end_at = int(r.get("endAt") or 0)
        state = r.get("state")
        # 控制台也用 end_at 倒计时判断「待收」：倒计时归零后不再显示「在售」
        if state == 1 and end_at and end_at / 1000 + RACK_READY_GRACE <= now:
            state = 2
        racks.append({
            "id": r.get("id"),
            "state": state,
            "iid": r.get("iid") or 0,
            "name": r.get("name") or "",
            "num": r.get("num") or 0,
            "money": r.get("money") or 0,
            "end_at": round(end_at / 1000) if end_at else 0,
        })
    data = {
        "ok": True,
        "racks": racks,
        "sell_num": st.get("sellNum"),
        "sell_time": st.get("sellTime"),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        core.log(f"花架状态写入失败：{e}")
    return data


def rack_wait(page, timeout: float = 8.0) -> dict:
    end = time.time() + timeout
    st = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        st = page.evaluate(RACK_STATUS_JS) or {}
        if st.get("done"):
            break
    return st


def read_ad_privilege(page, args) -> dict:
    """广告特权（2倍金币）：读 videoDoubleCtrl.d.eTime，与「居民订单→加成」弹窗同源"""
    if getattr(args, "ad_minutes", 0):
        return {"active": True, "remainSec": args.ad_minutes * 60, "source": "命令行 --ad-minutes"}
    if getattr(args, "ad_mode", "auto") == "yes":
        return {"active": True, "remainSec": 10 ** 6, "source": "命令行 --ad-mode yes"}
    if getattr(args, "ad_mode", "auto") == "no":
        return {"active": False, "remainSec": 0, "source": "命令行 --ad-mode no"}
    try:
        return page.evaluate(RACK_AD_JS)
    except Exception as e:
        return {"active": False, "remainSec": 0, "source": f"检测异常 {e!r}"}


def _ensure_bonus(page, args, reason: str) -> dict:
    """确保广告加成有效：无效时先看广告领取，返回最新状态

    返回 dict 带 active；未生效时附 reason，供上层暂停花艺售卖。
    auto 模式下自动领取；--ad-mode no 是测试用强制无效，不主动看广告。
    """
    ad = read_ad_privilege(page, args)
    if ad.get("active"):
        return ad
    if getattr(args, "ad_mode", "auto") == "no":
        ad = dict(ad)
        ad["reason"] = "测试模式强制无效"
        return ad
    got = resident_orders.watch_ad_bonus(page, reason=reason)
    if got.get("ok"):
        return read_ad_privilege(page, args)
    ad = dict(ad)
    ad["reason"] = got.get("reason") or "未知原因"
    return ad


def _rack_plan(args, ad: dict, sell_dur: int) -> dict:
    """广告加成有效后，决定本轮上架高价还是低价

    on_mode=auto：剩余时间覆盖整个售卖周期走高价，否则走低价；
    high/low 强制走高/低价。
    """
    on_mode = getattr(args, "rack_ad_on", "auto")
    covers = bool(ad.get("active")) and (ad.get("remainSec") or 0) >= sell_dur
    if on_mode == "high":
        high = True
    elif on_mode == "low":
        high = False
    else:
        high = covers
    return {"high": high,
            "why": f"广告加成有效 → {'高价' if high else '低价'}"}


def do_racks(page, args) -> int:
    """3 个花架（每架 2 台）：一键收金币 + 批量上架

    收金币和上架前都会先确保广告加成有效：无效则先看广告领取，再继续。
    """
    # 倒计时未到就不用读界面、更不用发写请求
    if time.time() < _due_at - 1.0:
        return 0
    st = read_racks(page)
    if not st.get("ok"):
        core.log(f"花架跳过：{st.get('reason')}")
        _schedule([], fail=True)
        return 0

    racks = st["racks"]

    if args.dry_run:
        for r in racks:
            core.log(f"  [花架] 台{r['id']} 状态={r['state']} 花艺={r['iid']}×{r['num']} 待收金币={r['money']}")
        empty = [r for r in racks if r["state"] == 0]
        if not empty:
            core.log("  [花架] 没有空台，无需判断上架")
            return 0
        sell_num = args.rack_num or st["sellNum"]
        sell_dur = sell_num * st["sellTime"]
        ad = read_ad_privilege(page, args)
        plan = _rack_plan(args, ad, sell_dur)
        core.log(f"  [花架] 空台 {len(empty)} 个；售卖周期 {sell_num}×{st['sellTime']}s="
                 f"{core.fmt_secs(sell_dur)}；广告加成={ad.get('active')}"
                 f"（剩余 {core.fmt_secs(ad.get('remainSec') or 0)}，来源 {ad.get('source')}）"
                 f"→ {plan['why']}")
        top = sorted([p for p in (st.get("prices") or []) if p.get("count", 0) > 0],
                     key=lambda x: x.get("unit", 0), reverse=plan["high"])
        if top:
            core.log(f"  [花架] 背包可售花艺（id, 单价, 数量）：{[(x['iid'], x['unit'], x['count']) for x in top[:5]]}")
        if not top:
            core.log("  [花架] 背包里没有可售花艺")
        _schedule(racks)
        return 0

    acted = 0
    now_ts = time.time()
    ready = [r for r in racks if _rack_ready(r, now_ts)]
    empty = [r for r in racks if r["state"] == 0]
    if not ready and not empty:
        _schedule(racks)
        return 0
    by_countdown = [r for r in ready if r.get("state") != 2]
    if by_countdown:
        _note_countdown_ready(by_countdown)

    # 收金币和上架都依赖「广告加成（双倍金币）」：未恢复前暂停整个花艺售卖
    ad = _ensure_bonus(page, args, "花艺售卖")
    if not ad.get("active"):
        if ad.get("reason") == "stopped":
            _schedule(racks, fail=True)
            return 0        # 正在停止，加成结果留待下轮确认，不算失败
        core.log(f"花艺售卖暂停：广告加成未生效（{ad.get('reason') or '未知原因'}），"
                 f"等加成恢复后再收金币/上架（待收 {len(ready)} 台，空台 {len(empty)} 个）")
        _schedule(racks, fail=True)
        return 0

    if ready:
        page.evaluate(RACK_COLLECT_JS)
        res = rack_wait(page)
        core.note_rqst(bool(res.get("done")))
        if res.get("ok"):
            acted += len(ready)
            core.log(f"花架一键收取金币：{len(ready)} 台，合计约 {sum(r['money'] for r in ready)}")
        else:
            core.log(f"花架收金币失败：{res.get('err') or '超时'}")
            if "5000" in str(res.get("err") or ""):
                core.log_denied_call("rack_collect", {
                    "racks": [r["id"] for r in ready], "err": res.get("err") or "超时"})
                core.note_denied("花架收金币 code=5000")
                core.risk_stop("花架收金币")
        page.wait_for_timeout(800)
        # 收取后满台会变成空台，重新读一次状态，避免用旧快照漏掉可上架的台
        fresh = read_racks(page)
        if fresh.get("ok"):
            st, racks = fresh, fresh["racks"]

    empty = [r for r in racks if r["state"] == 0]
    if not empty:
        _schedule(racks, acted)
        return acted

    sell_num = args.rack_num or st["sellNum"]
    sell_dur = sell_num * st["sellTime"]
    plan = _rack_plan(args, ad, sell_dur)

    # 花艺库存与单价来自背包（等价于打开花架弹窗看到的「数量 / 售价」）
    prices = [p for p in (st.get("prices") or []) if p.get("count", 0) > 0]
    prices.sort(key=lambda x: x.get("unit", 0), reverse=plan["high"])
    if args.rack_art:
        prices = [p for p in prices if p["iid"] == args.rack_art] or prices
    core.log(f"花架上架策略：{plan['why']}（空台 {len(empty)} 个，"
             f"加成剩余 {core.fmt_secs(ad.get('remainSec') or 0)} / 售卖需 {core.fmt_secs(sell_dur)}）"
             f"，可用花艺 {[(p['iid'], p['unit'], p['count']) for p in prices[:4]]}")
    if not prices:
        core.log("花架上架跳过：背包没有可售花艺")
        # 没货不是短时间能恢复的，别拿「有空台」当成 2 分钟后就能补上
        _schedule([r for r in racks if r.get("state") != 0], acted)
        return acted

    for r in empty:
        if acted >= args.max_actions or core.STOP:
            break
        done = False
        for p in prices[:4]:
            num = min(sell_num, p["count"])
            if num <= 0:
                continue
            page.evaluate(RACK_SELL_JS, [r["id"], p["iid"], num])
            res = rack_wait(page)
            core.note_rqst(bool(res.get("done")))
            if res.get("ok"):
                p["count"] -= num
                core.log(f"花架上架 台{r['id']}：花艺 {p['iid']} × {num}（单价 {p['unit']}，余 {p['count']}）→ 成功")
                acted += 1
                done = True
                break
            err = res.get("err") or "超时"
            core.log(f"花架上架 台{r['id']} 花艺 {p['iid']} 失败：{err}")
            if "5000" in str(err):
                # 写请求被拒：花架状态可能已变（客户端快照过期），立即停，别重试
                core.log_denied_call("rack_sell", {
                    "rack": r["id"], "art": p["iid"], "num": num,
                    "count": p["count"], "unit": p["unit"], "err": err})
                core.note_denied("花架上架 code=5000")
                core.risk_stop("花架上架")
            # 库存不足（code=301）就把这种花艺从候选剔除，换下一种
            if "301" in err or "不足" in err or "没有" in err:
                p["count"] = 0
                continue
            break
        if not done:
            core.log(f"花架上架 台{r['id']} 跳过（没有可用花艺）")
        page.wait_for_timeout(int(random.uniform(args.jitter, args.jitter * 2) * 1000))
    _schedule(racks, acted)
    return acted
