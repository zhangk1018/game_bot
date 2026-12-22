"""功能模块 4：顾客订单 —— 逐个顾客「一键制作并交付」。"""

from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path

import core
import resident_orders

# 顾客订单每日完成数：游戏「营业报告」(statisticsMgr) 里按天记录
# orderCustomerFinishNum，含手动完成，是服务端权威数据。
# 系统每日上限 350 单（服务端限制，接口里不单独下发）。
STATE_FILE = Path(__file__).resolve().parent / "customer_orders_state.json"
CUSTOMER_DAILY_MAX = 350
_LIMIT_LOGGED_DAY = ""
_SNAP: dict = {}

CUSTOMER_COUNT_JS = """
() => {
  try {
    const W = document.getElementById('game-iframe').contentWindow;
    const G = W.G;
    const mgr = G.statisticsMgr;
    if (!mgr || !mgr.mbMap) return { ok: false, reason: 'statisticsMgr 不可用' };
    const d0 = new Date();
    d0.setHours(0, 0, 0, 0);
    const mb = mgr.mbMap[String(d0.getTime())];
    const d = mb && mb.$$data;
    if (!d) return { ok: false, reason: '今日营业报告未生成' };
    return {
      ok: true,
      dayId: Number(d.dayId || 0),
      customer: Number(d.orderCustomerFinishNum || 0),
      normal: Number(d.orderFlowerFinishNum || 0),
      satin: Number(d.orderSatinFinishNum || 0),
      decorate: Number(d.orderDecorateFinishNum || 0)
    };
  } catch (e) { return { ok: false, reason: String(e) }; }
}
"""


def read_done(page) -> dict:
    """读取游戏营业报告里的今日完成数"""
    try:
        st = page.evaluate(CUSTOMER_COUNT_JS) or {}
    except Exception:
        return {}
    return st if st.get("ok") else {}


def customer_limit(args) -> int:
    """顾客单每日上限：取页面设置与系统上限的较小值"""
    try:
        cfg = int(getattr(args, "order_max", 0) or 0)
    except (TypeError, ValueError):
        cfg = 0
    if cfg <= 0:
        return CUSTOMER_DAILY_MAX
    return min(cfg, CUSTOMER_DAILY_MAX)


def _update_snapshot(done: int, limit: int) -> dict:
    global _SNAP
    data = {
        "date": time.strftime("%Y-%m-%d"),
        "done": int(done),
        "limit": int(limit),
        # 达到每日上限后控制台把「顾客订单」开关显示为关闭，次日零点自动恢复
        "paused": bool(limit > 0 and done >= limit),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _SNAP = data
    try:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        core.log(f"顾客单：写完成数失败：{e}")
    return data


def write_snapshot(page, args) -> dict:
    """每轮把今日已完成数/上限写入 customer_orders_state.json，供控制台展示"""
    st = read_done(page)
    if not st:
        return {}
    return _update_snapshot(int(st.get("customer") or 0), customer_limit(args))


def last_snapshot() -> dict:
    return dict(_SNAP)


def _note_limit(done: int, limit: int) -> None:
    global _LIMIT_LOGGED_DAY
    day = time.strftime("%Y-%m-%d")
    if _LIMIT_LOGGED_DAY == day:
        return
    _LIMIT_LOGGED_DAY = day
    core.log(f"顾客单：今日已完成 {done} 单，达到上限 {limit}，暂停至次日 00:00")


CUSTOMER_ORDERS_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G, D = W.mo && W.mo.D;
  if (!G || !G.orderCustomerCtrl) return { ok: false, reason: '订单控制器不可用' };
  const d = G.orderCustomerCtrl.d;
  if (!d) return { ok: true, orders: [] };
  const map = d.orderMap || {};
  const orders = Object.keys(map).map(k => {
    const o = map[k] || {};
    let recipe = null;
    try { recipe = D && D.get('c_flowerArt', Number(o.artId)); } catch (e) {}
    return {
      npcId: Number(k),
      artId: Number(o.artId) || 0,
      num: Number(o.num) || 1,
      vase: recipe ? Number(recipe.vase) || 0 : 0,
      flowers: recipe && recipe.flowers ? recipe.flowers.map(Number) : []
    };
  });
  return { ok: true, orders };
}
"""

# 纯接口完成一单：花艺库存不足时先 makeFlowerArt 制作，再 finishOrder 交付。
# 不打开 OrderCustomerDlg，不点「一键制作」，不依赖快速交付开关。
CUSTOMER_REJECT_JS = """
(npcId) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G && W.G.orderCustomerCtrl;
  if (!c || typeof c.rejectOrder !== 'function') return { ok: false, reason: 'rejectOrder 接口不存在' };
  W.__reject = { done: false, ok: false, err: null };
  try {
    // 与客户端弹窗「拒绝」同一接口：gs.orderCustomer.rejectOrder {npcId, guestNpcIdList}
    c.rejectOrder(Number(npcId), [],
      () => { W.__reject = { done: true, ok: true, err: null }; },
      (e) => { W.__reject = { done: true, ok: false,
               err: (e && (e.msg || e.code)) ? String(e.msg || ('code=' + e.code)) : String(e) }; });
  } catch (e) {
    return { ok: false, reason: '调用异常：' + e.message };
  }
  return { ok: true };
}
"""

CUSTOMER_REJECT_STATUS_JS = "() => window.__reject || null"

# 花艺数量为 1 的订单：拒绝后 NPC 会离开，避免一直占着订单位
_reject_at: dict[int, float] = {}
REJECT_RETRY_SEC = 600.0

# 纯接口完成一单：花艺库存不足时先 makeFlowerArt 制作，再 finishOrder 交付。
# 不打开 OrderCustomerDlg，不点「一键制作」，不依赖快速交付开关。
CUSTOMER_FINISH_JS = """
async (args) => {
  const npcId = args[0], artId = args[1], need = args[2], vase = args[3], flowers = args[4];
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  if (!G || !G.orderCustomerCtrl || !G.flowerArtCtrl) {
    return { ok: false, reason: '订单接口未就绪' };
  }
  const ctrl = G.orderCustomerCtrl, art = G.flowerArtCtrl;
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const sink = (v) => { try { return JSON.stringify(v); } catch (e) { return String(v); } };

  let stock = Number(G.usrCtrl.getItemNum(artId)) || 0;
  let crafted = 0;
  if (stock < need) {
    if (!vase || !(flowers || []).length) return { ok: false, reason: '缺少花艺配方' };
    // 只提交客户端「可制作列表」里的配方：未解锁/等级不足的配方服务端会直接回 5000，
    // 而这种被拒的写请求实测会在数秒内触发角色数据锁定，绝对不能在客户端盲目制作。
    let craftable = null;
    try { craftable = (art.d && art.d.makeList) ? art.d.makeList.map(Number) : null; } catch (e) {}
    if (craftable && craftable.length && craftable.indexOf(Number(args[1])) < 0) {
      return { ok: false, reason: '配方未解锁（不在可制作列表）' };
    }
    const lack = need - stock;
    for (const fid of flowers) {
      if ((Number(G.usrCtrl.getItemNum(fid)) || 0) < lack) {
        return { ok: false, reason: `花材不足（花 ${fid}）` };
      }
    }
    const made = await new Promise((resolve) => {
      let done = false;
      const fin = (v) => { if (!done) { done = true; clearTimeout(t); resolve(v); } };
      const t = setTimeout(() => fin({ ok: false, reason: '制作超时' }), 20000);
      try {
        art.makeFlowerArt(vase, flowers, lack,
          () => fin({ ok: true }),
          (err) => fin({ ok: false, reason: '制作失败：' + sink(err) }));
      } catch (e) { fin({ ok: false, reason: '制作异常：' + e }); }
    });
    if (!made.ok) return made;
    crafted = lack;
    for (let i = 0; i < 25; i++) {
      stock = Number(G.usrCtrl.getItemNum(artId)) || 0;
      if (stock >= need) break;
      await sleep(100);
    }
  }

  const res = await new Promise((resolve) => {
    let done = false;
    const fin = (v) => { if (!done) { done = true; clearTimeout(t); resolve(v); } };
    const t = setTimeout(() => fin({ ok: false, reason: '交付超时' }), 15000);
    try {
      ctrl.finishOrder(npcId, [],
        () => fin({ ok: true }),
        (err) => fin({ ok: false, reason: '交付失败：' + sink(err) }));
    } catch (e) { fin({ ok: false, reason: '交付异常：' + e }); }
  });
  if (!res.ok) return res;
  // 接口交付不会触发客户端的「完成订单」事件，手动清掉这个 NPC。
  // 否则残留 NPC 会让 orderNpcMgr 误以为还有订单（getCount 不降），再也不生成新单
  try { G.orderNpcMgr && G.orderNpcMgr._rmOrderNpcOnly(npcId); } catch (e) {}
  return { ok: true, artId: artId, num: need, crafted: crafted };
}
"""

# 没有订单时主动触发客户端生成新订单。
# 客户端 orderNpcMgr 用 _npcDataMap 里的 NPC 数量判断还能不能生成（getCount），
# 而接口交付不会走客户端的完成事件，残留 NPC 会让它一直以为还有 3 单、永远不再盖单。
# 这里先清掉 orderMap 里已不存在的残留 NPC，再调客户端自己的生成判定
# （内部会发 gs.orderCustomer.genOrder，并按 nextGenTime / 每日上限决定节奏）。
CUSTOMER_GEN_JS = """
async () => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  if (!G || !G.orderCustomerCtrl) return { ok: false, reason: '订单控制器未就绪' };
  const ctrl = G.orderCustomerCtrl, mgr = G.orderNpcMgr;
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const count = () => Object.keys((ctrl.d && ctrl.d.orderMap) || {}).length;
  if (count() > 0) return { ok: true, count: count(), skip: true };

  // 1) 清理已交付但没被客户端移除的残留 NPC（orderMap 里已没有这个 npcId）
  let cleaned = 0;
  try {
    const dm = (mgr && mgr._npcDataMap) || {};
    for (const uid of Object.keys(dm)) {
      const d = dm[uid];
      if (!d || d.isVisit) continue;
      if (ctrl.d.orderMap && ctrl.d.orderMap[uid]) continue;
      try { mgr._rmOrderNpcOnly(Number(uid)); cleaned++; } catch (e) {}
    }
  } catch (e) {}

  // 2) 还没到生成时间就等（客户端按 nextGenTime 控制节奏）
  let nextMs = 0;
  try {
    const t = ctrl.d && ctrl.d.nextGenTime;
    nextMs = t ? (t.getTime ? t.getTime() : new Date(t).getTime()) : 0;
  } catch (e) {}
  if (nextMs && Date.now() + 500 < nextMs) {
    return { ok: true, count: 0, cleaned, wait: Math.round((nextMs - Date.now()) / 1000) };
  }

  // 3) 调客户端自己的生成判定（内部会发 genOrder 请求）
  if (mgr && typeof mgr._checkGenOrderNpc === 'function') {
    try { mgr._checkGenOrderNpc(); }
    catch (e) { return { ok: false, reason: '触发生成失败：' + e, cleaned }; }
  } else if (typeof ctrl.genOrder === 'function') {
    const visits = (mgr && typeof mgr.getVisitNpcIds === 'function') ? mgr.getVisitNpcIds() : [];
    try { ctrl.genOrder(visits, () => {}, () => {}); }
    catch (e) { return { ok: false, reason: 'genOrder 失败：' + e, cleaned }; }
  } else {
    return { ok: false, reason: '游戏没有生成订单的接口', cleaned };
  }

  // 4) 等新订单落到 orderMap（服务端回包 + 推送）
  for (let i = 0; i < 40; i++) {
    await sleep(100);
    if (count() > 0) return { ok: true, count: count(), cleaned };
  }
  return { ok: true, count: 0, cleaned };
}
"""

# 触发新订单的节流：没有订单时最多这么久试一次，避免每轮都发请求
GEN_RETRY_SEC = 60.0
_last_gen_try = 0.0

# 花材不足/无配方的订单短暂冷却，避免每轮重复尝试和刷屏
_craft_cooldown: dict[int, float] = {}
CRAFT_COOLDOWN_SEC = 600.0


def _reject_one(page, npc: int) -> tuple[bool, str]:
    """拒绝一单，让顾客离开（与游戏弹窗「拒绝」同一接口）

    实测该接口经常不回包，所以回包超时后再看订单列表：
    该 npc 消失或花艺数量变成 ≥2，都说明拒绝已生效。
    """
    res = page.evaluate(CUSTOMER_REJECT_JS, npc) or {}
    if not res.get("ok"):
        return False, res.get("reason") or "无法调用"
    end = time.time() + 4
    while time.time() < end:
        page.wait_for_timeout(300)
        st = page.evaluate(CUSTOMER_REJECT_STATUS_JS) or {}
        if st.get("done"):
            return bool(st.get("ok")), st.get("err") or ""
    try:
        orders = (page.evaluate(CUSTOMER_ORDERS_JS) or {}).get("orders") or []
        now = {int(o["npcId"]): int(o.get("num") or 1) for o in orders}
        if npc not in now:
            return True, "顾客已离开"
        if now[npc] >= 2:
            return True, "已刷新为更大的订单"
    except Exception:
        pass
    return False, "4 秒无回包且订单未变化"


def do_orders(page, args) -> int:
    """遍历当前所有顾客订单，走接口直接「制作交付」，全程不弹窗"""
    global _last_gen_try
    # 今日完成数以游戏营业报告为准；主循环每轮已刷新，读不到时现取一次
    snap = last_snapshot() or write_snapshot(page, args)
    if not snap:
        snap = {"done": 0, "limit": customer_limit(args)}
    limit = int(snap.get("limit") or customer_limit(args))
    done_today = int(snap.get("done") or 0)
    if done_today >= limit:
        _note_limit(done_today, limit)
        return 0

    state = page.evaluate(CUSTOMER_ORDERS_JS)
    if not state.get("ok"):
        core.log(f"顾客单跳过：{state.get('reason')}")
        return 0

    orders = state.get("orders") or []
    if args.dry_run:
        for o in orders[:5]:
            core.log(f"  [顾客单] npc={o['npcId']} 需要花艺={o['artId']} × {o['num']} "
                     f"（花瓶={o.get('vase')} 花材={o.get('flowers')}）")
        return 0
    if not orders:
        # 订单为空：主动触发客户端生成新订单（并清掉接口交付留下的残留 NPC），
        # 否则不点主界面小人图标就永远不会盖新单
        now = time.time()
        if now - _last_gen_try >= GEN_RETRY_SEC:
            _last_gen_try = now
            g = page.evaluate(CUSTOMER_GEN_JS) or {}
            if not g.get("ok"):
                core.log(f"顾客单：触发新订单失败：{g.get('reason')}")
            elif g.get("count"):
                state = page.evaluate(CUSTOMER_ORDERS_JS)
                orders = state.get("orders") or []
                core.log(f"顾客单：已生成新订单 {len(orders)} 单"
                         + (f"（清理残留 NPC {g['cleaned']} 个）" if g.get("cleaned") else ""))
            elif g.get("cleaned"):
                core.log(f"顾客单：清理残留 NPC {g['cleaned']} 个，暂未生成新单")
        if not orders:
            return 0

    # 花艺数量偏小的订单收益低：不高于阈值就拒绝（顾客离开），0 表示不限制
    num_min = max(0, int(getattr(args, "customer_num_min", 0) or 0))
    single = [o for o in orders if int(o.get("num") or 1) <= num_min]
    if single:
        now0 = time.time()
        for o in single:
            npc = int(o["npcId"])
            if _reject_at.get(npc, 0) > now0:
                continue
            _reject_at[npc] = now0 + REJECT_RETRY_SEC
            ok, err = _reject_one(page, npc)
            if ok:
                core.log(f"顾客单：已拒绝花艺数量 ≤{num_min} 的订单 npc={npc}"
                         f"（{o.get('num')} 个），顾客已离开")
            else:
                core.log(f"顾客单：拒绝 npc={npc} 未成功（{err}），本单暂不处理")
        orders = [o for o in orders if int(o.get("num") or 1) > num_min]
        if not orders:
            return 0

    # 处理顾客单前先确保「广告加成（双倍金币）」有效：无效则先看广告领取；
    # 加成未恢复前暂停处理顾客单，避免少拿双倍金币
    bonus = resident_orders.ensure_ad_bonus(
        page, reason="顾客订单", force=getattr(args, "ad_mode", "auto") != "no")
    if not bonus.get("active"):
        core.log(f"顾客订单暂停：广告加成未生效（{bonus.get('reason') or '未知原因'}），"
                 f"等加成恢复后再处理 {len(orders)} 单")
        return 0

    core.log(f"顾客单：待处理 {len(orders)} 单（npc {[o['npcId'] for o in orders]}）")
    done = 0
    remaining = max(0, limit - done_today)
    now = time.time()
    for o in orders[:remaining]:
        npc = int(o["npcId"])
        if _craft_cooldown.get(npc, 0) > now:
            continue
        res = page.evaluate(
            CUSTOMER_FINISH_JS,
            [npc, int(o["artId"]), int(o["num"]), int(o.get("vase") or 0),
             list(o.get("flowers") or [])],
        )
        if not res.get("ok"):
            reason = res.get("reason") or "未知原因"
            core.log(f"  顾客单 npc={npc} 跳过：{reason}")
            if "5000" in reason:
                # 写请求被服务端拒绝：实测 0~5 秒内就会锁角色数据，立即停机
                core.note_denied("顾客单交付/制作 code=5000")
                core.risk_stop("顾客单制作/交付")
                _craft_cooldown[npc] = time.time() + 1800
            if ("花材不足" in reason or "缺少花艺配方" in reason
                    or "配方未解锁" in reason):
                # 缺花材/无配方短期内不会恢复，冷却 10 分钟避免反复尝试
                _craft_cooldown[npc] = time.time() + CRAFT_COOLDOWN_SEC
            continue

        # 交付请求已回包：稍等订单列表刷新，确认该 npc 从 orderMap 消失
        page.wait_for_timeout(400)
        left = page.evaluate(CUSTOMER_ORDERS_JS)
        still = any(int(x["npcId"]) == npc for x in (left.get("orders") or []))
        if still:
            core.log(f"  顾客单 npc={npc} 接口回包但订单仍在，下一轮重试")
            continue

        _craft_cooldown.pop(npc, None)
        done += 1
        done_today += 1
        core.log(f"  顾客单 npc={npc} 已交付（花艺={int(o['artId'])} × {int(o['num'])}）")
        _update_snapshot(done_today, limit)
        if done_today >= limit:
            _note_limit(done_today, limit)
            break
        page.wait_for_timeout(int(random.uniform(0.3, 0.6) * 1000))

    if done:
        core.log(f"顾客单完成 {done} 单（接口直连，无弹窗）")
    return done
