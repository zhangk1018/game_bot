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
# 服务端没有 350 的硬上限（实测当天已到 351 仍可继续），
# 日上限完全按控制台「订单上限」配置执行，不再钳到 350。
STATE_FILE = Path(__file__).resolve().parent / "customer_orders_state.json"
DEFAULT_DAILY_MAX = 350      # 配置为空时的默认日上限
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
    """顾客单每日上限：按控制台「订单上限」配置执行（未配置时用默认 350）"""
    try:
        cfg = int(getattr(args, "order_max", 0) or 0)
    except (TypeError, ValueError):
        cfg = 0
    return cfg if cfg > 0 else DEFAULT_DAILY_MAX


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

# 到访 NPC / 订单 NPC 对账：orders 是服务端认的订单，visits 是客户端认领的到访 NPC，
# nodes 是地图上真实挂着的节点（key 才是节点键，visits 里的 id 是 npcId，两者不等！）
CUSTOMER_NPC_SYNC_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  const mgr = G && G.orderNpcMgr, ctrl = G && G.orderCustomerCtrl;
  if (!mgr || !ctrl) return { ok: false, reason: '订单接口未就绪' };
  if (typeof mgr.getVisitNpcIds !== 'function') return { ok: false, reason: '缺少到访 NPC 接口' };
  let visits = [], orders = [], nodes = [];
  try { visits = (mgr.getVisitNpcIds() || []).map(Number).filter(n => n > 0); }
  catch (e) { return { ok: false, reason: '读取到访 NPC 异常' }; }
  try {
    const map = (ctrl.d && ctrl.d.orderMap) || {};
    orders = Object.keys(map).map(Number);
  } catch (e) { return { ok: false, reason: '读取订单列表异常' }; }
  try {
    // key：npcMap/_npcDataMap 的键；npcId：配置里的 NPC 编号
    // 订单 NPC 的 key 通常等于 npcId，到访 NPC 的 key 是 10044 这类内部编号
    const dm = mgr._npcDataMap || {};
    nodes = Object.keys(dm).map(k => {
      const d = dm[k] || {};
      return { key: Number(k) || 0, npcId: Number(d.npcId) || 0, isVisit: !!d.isVisit };
    }).filter(n => n.key > 0);
  } catch (e) { return { ok: false, reason: '读取 NPC 节点异常' }; }
  return { ok: true, visits, orders, nodes };
}
"""

# 移除残留节点：订单 NPC 走 _rmOrderNpcOnly（只删节点，不动 _visitNpcIds）；
# 无主到访 NPC 走 removeNpc(key, false)（节点键不是 npcId，必须按键删）。
CUSTOMER_NPC_RM_JS = """
(items) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  const mgr = G && G.orderNpcMgr;
  if (!mgr) return { ok: false, removed: [] };
  const removed = [];
  for (const it of (items || [])) {
    const key = String(Number(it[0]) || 0), npcId = Number(it[1]) || 0;
    const isVisit = !!it[2];
    if (key === '0') continue;
    try {
      if (isVisit) {
        if (typeof mgr.removeNpc === 'function') mgr.removeNpc(key, false);
      } else {
        if (typeof mgr._rmOrderNpcOnly === 'function') mgr._rmOrderNpcOnly(npcId || Number(key));
      }
      removed.push(key);
    } catch (e) {}
  }
  return { ok: true, removed };
}
"""

# 残留判定宽限：刚弹出、订单/到访数据还没推进到本地的 NPC 先不动
NPC_STALE_GRACE_SEC = 30.0
_npc_node_stale_since: dict[int, float] = {}


def clean_stale_npcs(page) -> list:
    """清理地图上已经没有归属的顾客 NPC 节点（残留小人）

    两类残留：
      1) 订单 NPC：orderMap 里已经没有这一单（交付/拒绝/服务端回收后客户端没销毁节点）
      2) 无主到访 NPC：npcId 不在 _visitNpcIds 里，客户端已经不认领这个小人
    每轮对账，连续 30 秒都没归属的才移除，避免误删刚弹出、数据还没同步的 NPC。
    """
    try:
        st = page.evaluate(CUSTOMER_NPC_SYNC_JS) or {}
    except Exception:
        return []
    if not st.get("ok"):
        return []
    orders = {int(n) for n in (st.get("orders") or [])}
    visits = {int(n) for n in (st.get("visits") or [])}
    nodes = st.get("nodes") or []
    now = time.time()
    live_keys = {int(n.get("key") or 0) for n in nodes}
    for key in list(_npc_node_stale_since):
        if key not in live_keys:
            _npc_node_stale_since.pop(key, None)

    stale = []
    for n in nodes:
        key = int(n.get("key") or 0)
        npc = int(n.get("npcId") or 0)
        if not key:
            continue
        if n.get("isVisit"):
            orphan = npc not in visits      # 客户端已不认领这个到访 NPC
        else:
            orphan = npc not in orders      # 订单表已经没这一单
        if not orphan:
            _npc_node_stale_since.pop(key, None)
            continue
        since = _npc_node_stale_since.setdefault(key, now)
        if now - since >= NPC_STALE_GRACE_SEC:
            stale.append([key, npc, bool(n.get("isVisit"))])
    if not stale:
        return []

    try:
        res = page.evaluate(CUSTOMER_NPC_RM_JS, stale) or {}
    except Exception:
        return []
    removed_keys = {int(k) for k in (res.get("removed") or [])}
    for key in removed_keys:
        _npc_node_stale_since.pop(key, None)
    removed_order = [npc for key, npc, is_visit in stale if not is_visit and key in removed_keys]
    removed_visit = [npc for key, npc, is_visit in stale if is_visit and key in removed_keys]
    if removed_order:
        core.log(f"顾客单：清理残留订单 NPC {removed_order}（订单已不存在）")
    if removed_visit:
        core.log(f"顾客单：清理无主到访 NPC {removed_visit}（客户端已不认领）")
    return sorted(removed_keys)

# 花艺数量为 1 的订单：拒绝后 NPC 会离开，避免一直占着订单位
_reject_at: dict[int, float] = {}
REJECT_RETRY_SEC = 600.0

# 纯接口完成一单：花艺库存不足时先 makeFlowerArt 制作，再 finishOrder 交付。
# 不打开 OrderCustomerDlg，不点「一键制作」，不依赖快速交付开关。
# 交付前后都以服务端推送的 orderMap 为准：订单不在/已变化就直接放弃，
# 库存不够也绝不发 finishOrder——这两类请求正是服务端回 code=5000 的主要来源。
CUSTOMER_FINISH_JS = """
async (args) => {
  const npcId = Number(args[0]) || 0, artId = Number(args[1]) || 0;
  const need = Number(args[2]) || 0, vase = Number(args[3]) || 0;
  const flowers = (args[4] || []).map(Number);
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  if (!G || !G.orderCustomerCtrl || !G.flowerArtCtrl) {
    return { ok: false, reason: '订单接口未就绪' };
  }
  const ctrl = G.orderCustomerCtrl, art = G.flowerArtCtrl;
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const sink = (v) => { try { return JSON.stringify(v); } catch (e) { return String(v); } };
  const num = (iid) => { try { return Number(G.usrCtrl.getItemNum(iid)) || 0; } catch (e) { return 0; } };
  const entry = () => {
    const map = (ctrl.d && ctrl.d.orderMap) || {};
    const o = map[String(npcId)] || map[npcId];
    if (!o) return null;
    return { artId: Number(o.artId) || 0, num: Number(o.num) || 0 };
  };
  const diag = (extra) => Object.assign({
    npcId: npcId, artId: artId, num: need, vase: vase, flowers: flowers,
    stock: num(artId),
    orderMap: Object.keys((ctrl.d && ctrl.d.orderMap) || {}),
  }, extra || {});

  // 交付前用服务端推送的 orderMap 再核对一次：订单已经不在或被替换就放弃，
  // 不拿过期 npcId / 旧花艺数量去发 finishOrder
  const now = entry();
  if (!now) return { ok: false, reason: '订单已不在列表中', stale: true, diag: diag() };
  if (now.artId && now.artId !== artId) {
    return { ok: false, reason: '订单花艺已变化', stale: true, diag: diag() };
  }
  if (now.num && now.num !== need) {
    return { ok: false, reason: '订单数量已变化', stale: true, diag: diag() };
  }

  const stockBefore = num(artId);
  let stock = stockBefore;
  let crafted = 0;
  if (stock < need) {
    if (!vase || !flowers.length) return { ok: false, reason: '缺少花艺配方', diag: diag() };
    // 只提交客户端「可制作列表」里的配方：未解锁/等级不足的配方服务端会直接回 5000，
    // 而这种被拒的写请求实测会在数秒内触发角色数据锁定，绝对不能在客户端盲目制作。
    let craftable = null;
    try { craftable = (art.d && art.d.makeList) ? art.d.makeList.map(Number) : null; } catch (e) {}
    if (craftable && craftable.length && craftable.indexOf(artId) < 0) {
      return { ok: false, reason: '配方未解锁（不在可制作列表）', diag: diag() };
    }
    const lack = need - stock;
    for (const fid of flowers) {
      if (num(fid) < lack) {
        return { ok: false, reason: `花材不足（花 ${fid}）`, diag: diag() };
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
    if (!made.ok) return { ok: false, reason: made.reason, diag: diag({ stockBefore: stockBefore }) };
    crafted = lack;
    for (let i = 0; i < 25; i++) {
      stock = num(artId);
      if (stock >= need) break;
      await sleep(100);
    }
  }
  // 交付前再确认库存：客户端缓存可能比服务端多，库存不够就等下一轮，不发请求
  if (stock < need) {
    return { ok: false, reason: `花艺库存不足（${stock}/${need}）`,
             diag: diag({ stockBefore: stockBefore }) };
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
  if (!res.ok) {
    return { ok: false, reason: res.reason,
             diag: diag({ stockBefore: stockBefore, crafted: crafted }) };
  }

  // 只有服务端推送把这一单从 orderMap 移除后，才清理对应 NPC 节点；
  // 订单还在说明服务端没认这笔交付，保留 NPC 让客户端继续按真实状态走
  let gone = false;
  for (let i = 0; i < 50; i++) {
    if (!entry()) { gone = true; break; }
    await sleep(100);
  }
  if (gone) {
    // removeNpc(…, false) 会把 id 一并从 _visitNpcIds 里删掉；
    // 只用 _rmOrderNpcOnly 的话节点消失了但 id 还留着，会变成「隐形残留」
    try { G.orderNpcMgr && G.orderNpcMgr.removeNpc(npcId, false); } catch (e) {}
  }
  return { ok: true, artId: artId, num: need, crafted: crafted, gone: gone,
           diag: diag({ stockBefore: stockBefore }) };
}
"""

# 没有订单时主动触发生成新订单。
# 只认服务端推送进 orderMap 的订单：不再拿本地 NPC 计数去猜「还有几单」，
# 也不在生成前手动清理 NPC 节点（那会让客户端以为有空位，而服务端并没有）。
# 生成接口的错误必须带出来——旧实现用空回调把失败吞了，看不出被拒原因。
CUSTOMER_GEN_JS = """
async () => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  if (!G || !G.orderCustomerCtrl) return { ok: false, reason: '订单控制器未就绪' };
  const ctrl = G.orderCustomerCtrl, mgr = G.orderNpcMgr;
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const keys = () => Object.keys((ctrl.d && ctrl.d.orderMap) || {});
  if (keys().length) return { ok: true, count: keys().length, skip: true };

  // 1) 按服务端下发的 nextGenTime 控制节奏（客户端自己也是按这个时间生成）
  let nextMs = 0;
  try {
    const t = ctrl.d && ctrl.d.nextGenTime;
    nextMs = t ? (t.getTime ? t.getTime() : new Date(t).getTime()) : 0;
  } catch (e) {}
  if (nextMs && Date.now() + 500 < nextMs) {
    return { ok: true, count: 0, wait: Math.round((nextMs - Date.now()) / 1000) };
  }

  // 2) 走服务端生成接口，把 ok/err 回调结果带回去
  const visits = (mgr && typeof mgr.getVisitNpcIds === 'function') ? mgr.getVisitNpcIds() : [];
  const gen = { sent: false, ok: false, err: null };
  if (typeof ctrl.genOrder === 'function') {
    try {
      ctrl.genOrder(visits,
        () => { gen.ok = true; },
        (e) => {
          gen.err = (e && (e.msg || e.code)) ? String(e.msg || ('code=' + e.code)) : String(e);
        });
      gen.sent = true;
    } catch (e) {
      gen.sent = true;
      gen.err = '调用异常：' + e;
    }
  }
  if (!gen.sent) {
    // 不再走 _checkGenOrderNpc：它按本地 NPC 数量判断还能不能生成，
    // 客户端状态一旦和服务端不一致就会白跑甚至触发非法请求
    return { ok: false, reason: '游戏没有生成订单的接口（genOrder）' };
  }

  // 3) 等服务端把新订单推进 orderMap（本地不造订单）
  for (let i = 0; i < 40; i++) {
    await sleep(100);
    if (keys().length) return { ok: true, count: keys().length, gen: gen };
  }
  return { ok: true, count: 0, gen: gen };
}
"""

# 触发新订单的节流：没有订单时最多这么久试一次，避免每轮都发请求
GEN_RETRY_SEC = 60.0
_last_gen_try = 0.0
_BONUS_OFF_AT = 0.0        # 加成无效提示节流：30 分钟一次

# 无配方/库存不足的订单短暂冷却，避免每轮重复尝试和刷屏（缺花材的直接拒绝，不进冷却）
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
    global _last_gen_try, _BONUS_OFF_AT
    # 广告加成无效时整个顾客订单业务停止：不清理、不生成、不交付
    bonus = resident_orders.read_bonus(page)
    if not bonus.get("active"):
        now = time.time()
        if now - _BONUS_OFF_AT >= 1800:
            _BONUS_OFF_AT = now
            core.log(f"顾客订单暂停：广告加成未生效（{bonus.get('reason') or '未知原因'}），"
                     f"不再自动看广告，等加成恢复后再处理")
        return 0
    # 先清掉没有订单的残留 NPC：小人会挡着新订单生成，达到每日上限后也要继续清
    if not getattr(args, "dry_run", False) and not core.STOP:
        clean_stale_npcs(page)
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
        # 订单为空：按服务端 nextGenTime 触发一次生成，等它把订单推进 orderMap
        now = time.time()
        if now - _last_gen_try >= GEN_RETRY_SEC:
            _last_gen_try = now
            core.log("顾客单：订单为空，请求生成新订单")
            g = page.evaluate(CUSTOMER_GEN_JS) or {}
            if not g.get("ok"):
                core.log(f"顾客单：触发新订单失败：{g.get('reason')}")
            else:
                gen = g.get("gen") or {}
                gen_err = str(gen.get("err") or "")
                if gen_err:
                    # 生成接口的错误不能再吞：出现 5000 说明角色数据已被服务端判不一致
                    core.log(f"顾客单：生成订单返回失败：{gen_err}")
                    if "5000" in gen_err:
                        core.log_denied_call("customer_gen", {"err": gen_err,
                                                             "count": g.get("count")})
                        core.risk_stop("顾客单生成订单")
                        return 0
                if g.get("count"):
                    state = page.evaluate(CUSTOMER_ORDERS_JS)
                    orders = state.get("orders") or []
                    core.log(f"顾客单：已生成新订单 {len(orders)} 单")
                elif g.get("wait"):
                    core.log(f"顾客单：未到服务端生成时间，约 {int(g.get('wait') or 0)} 秒后可再生成")
                elif not gen_err:
                    core.log("顾客单：生成请求已发出，本次未收到新单"
                             f"（回包 ok={'是' if gen.get('ok') else '否'}）")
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
                if "5000" in str(err):
                    core.log_denied_call("customer_reject", {"npc": npc, "err": err})
                    core.risk_stop("顾客单拒绝订单")
                    return 0
        orders = [o for o in orders if int(o.get("num") or 1) > num_min]
        if not orders:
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
            if res.get("stale"):
                # 订单在服务端已变化/消失：不下发写请求，按最新列表下一轮处理
                continue
            if "5000" in reason:
                # 写请求被服务端拒绝：一次就停手，绝不在锁号边缘继续发订单请求
                core.log_denied_call("customer", {
                    "npc": npc, "art": o.get("artId"), "num": o.get("num"),
                    "vase": o.get("vase"), "flowers": o.get("flowers"),
                    "reason": reason, "diag": res.get("diag"),
                })
                core.note_denied("顾客单交付/制作 code=5000")
                core.risk_stop("顾客单制作/交付")
                _craft_cooldown[npc] = time.time() + 1800
                break
            if "花材不足" in reason:
                # 缺少花材的订单做不出来：直接拒绝让顾客离开，腾出订单位给能做的单；
                # 原逻辑只做 10 分钟冷却，做不出的订单会一直占着位置
                if _reject_at.get(npc, 0) > time.time():
                    continue
                _reject_at[npc] = time.time() + REJECT_RETRY_SEC
                ok, err = _reject_one(page, npc)
                if ok:
                    core.log(f"  顾客单 npc={npc} 缺少花材，已拒绝（{reason}），顾客离开")
                else:
                    core.log(f"  顾客单 npc={npc} 缺少花材，拒绝未成功（{err}），下一轮重试")
                    if "5000" in str(err):
                        core.log_denied_call("customer_reject", {"npc": npc, "err": err})
                        core.risk_stop("顾客单拒绝订单")
                        break
                continue
            if ("缺少花艺配方" in reason or "配方未解锁" in reason
                    or "花艺库存不足" in reason):
                # 无配方/库存不足短期内不会恢复，冷却 10 分钟避免反复尝试
                _craft_cooldown[npc] = time.time() + CRAFT_COOLDOWN_SEC
            continue

        # 只有服务端推送把订单从 orderMap 移除，才算这单真的交付成功
        if not res.get("gone"):
            core.log(f"  顾客单 npc={npc} 接口回包但服务端订单仍在，下一轮重试")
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
