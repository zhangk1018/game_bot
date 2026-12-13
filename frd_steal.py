"""摘取好友鲜花：好友地块成熟（好友列表里出现「手」形图标）时摘取品质最好的若干块。

「手」形图标由 PFriendListPanel.sortList 的 canSteal 控制，数据来自
gs.frdSteal.getStealStateByUids 的 isSteal；地块成熟度来自 gs.frdHome.getFrdHomeInfo
的 landMap（state==3 为成熟，stealUids 里含自己表示这块今天已经被我偷过）。
所以这里不截图识别图标，直接查同一份数据，语义完全一致且不受界面遮挡影响。

限制：服务端每个好友每天有可偷次数上限（普通 10、同公会 20，以 getStealCntLeftNumByFrdUid 为准）。
"""

from __future__ import annotations

import json
import random
import time

import core

MOD = "摘花"
STATE_PATH = core.LOG_DIR / "frd_steal_state.json"

# 拉好友列表 + 逐个好友地块，按 (等级, 售价) 排序取前 N 块
PLAN_JS = """
async (opts) => {
  const LIMIT = opts.lands, MAXFRD = opts.friends, SKIP = opts.skip || [];
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const me = G.usrCtrl.d.id;
  let rel = G.frdCtrl.frdL || [];
  if (!rel.length) {
    try { await new Promise(function (r) { G.frdCtrl.enter(function () { r(true); }); }); } catch (e) {}
    rel = G.frdCtrl.frdL || [];
  }
  const frds = rel.map(function (x) { return x.uid0 === me ? x.uid1 : x.uid0; })
                  .filter(function (u) { return u && u !== me; });
  const plan = [];
  const empty = [];
  for (const uid of frds) {
    if (plan.length >= MAXFRD) break;
    if (SKIP.indexOf(uid) >= 0) continue;                 // 今日已摘够的好友不再查询
    let info;
    try { info = await new Promise(function (res) { G.frdHomeCtrl.getFrdHomeInfo(uid, res); }); }
    catch (e) { continue; }
    const lm = (((info.frdHomeTot || {}).frdUsrLand || {}).landMap) || {};
    let left = 0;
    try { left = Number(G.frdStealCtrl.getStealCntLeftNumByFrdUid(uid) || 0); } catch (e) { left = 0; }
    const cands = [];
    for (const k in lm) {
      const v = lm[k] || {};
      if (v.state !== 3) continue;                        // 未成熟
      const su = v.stealUids || [];
      if (su.indexOf(me) >= 0) continue;                   // 这块我已经偷过
      // 「手」形图标的真实条件（PFrdStealDlg._isLandCanSteal）：
      // 产出份数 - 已被偷人数 > 保底份数，否则摘不了
      let cfg = null;
      try { cfg = G.UT.getFlowerLvlCfg(v.flowerId, v.lvl); } catch (e) { continue; }
      if (!cfg || (cfg.cropGets - su.length) <= cfg.left) continue;
      let gld = 0;
      try { gld = Number(G.D.m_c_flower(v.flowerId).$sellGld || 0); } catch (e) {}
      cands.push({ landId: Number(k), flowerId: v.flowerId, lvl: Number(v.lvl || 0),
                   gld: gld, elves: !!v.elvesId });
    }
    if (!cands.length) { empty.push(uid); continue; }
    if (left <= 0) { empty.push(uid); continue; }          // 今日可偷次数已用完
    cands.sort(function (a, b) { return (b.lvl - a.lvl) || (b.gld - a.gld); });
    const take = cands.slice(0, Math.min(LIMIT, left));
    plan.push({ frdUid: uid, mature: cands.length, left: left, lands: take });
  }
  return JSON.stringify({ me: me, friends: frds.length, plan: plan, empty: empty });
}
"""

# 发请求：回调结果写入顶层 window.__frdSteal（POLL_JS 读的是同一个 window）。
# 注意不能写到 iframe 的 contentWindow —— 那和 evaluate 的 window 不是同一个对象，
# 会造成"请求成功但轮询永远读不到结果"的假超时。
# 也不要用 evaluate 里 await Promise —— 实测会报 "Resulting promise was garbage collected"。
STEAL_JS = """
(a) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  window.__frdSteal = { state: 'pending' };
  try {
    G.frdStealCtrl.steal(a[0], a[1], !!a[2], function (r) {
      window.__frdSteal = { state: 'done', iv: !!(r && r.$ext && r.$ext.iv) };
    });
    return 'sent';
  } catch (e) {
    window.__frdSteal = { state: 'throw', err: String(e) };
    return 'throw';
  }
}
"""

POLL_JS = "() => JSON.stringify(window.__frdSteal || {})"

# 单个好友的实时可摘列表（重新查服务端，不用过期快照）
LANDS_JS = """
async (uid) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const me = G.usrCtrl.d.id;
  const info = await new Promise(function (res) { G.frdHomeCtrl.getFrdHomeInfo(uid, res); });
  const lm = (((info.frdHomeTot || {}).frdUsrLand || {}).landMap) || {};
  let left = 0;
  try { left = Number(G.frdStealCtrl.getStealCntLeftNumByFrdUid(uid) || 0); } catch (e) {}
  const cands = [];
  for (const k in lm) {
    const v = lm[k] || {};
    if (v.state !== 3) continue;
    const su = v.stealUids || [];
    if (su.indexOf(me) >= 0) continue;
    let cfg = null;
    try { cfg = G.UT.getFlowerLvlCfg(v.flowerId, v.lvl); } catch (e) { continue; }
    if (!cfg || (cfg.cropGets - su.length) <= cfg.left) continue;
    let gld = 0;
    try { gld = Number(G.D.m_c_flower(v.flowerId).$sellGld || 0); } catch (e) {}
    cands.push({ landId: Number(k), flowerId: v.flowerId, lvl: Number(v.lvl || 0),
                 gld: gld, elves: !!v.elvesId });
  }
  cands.sort(function (a, b) { return (b.lvl - a.lvl) || (b.gld - a.gld); });
  return JSON.stringify({ left: left, total: cands.length, lands: cands });
}
"""


def _steal_one(page, uid: int, land_id: int, elves: bool, timeout: float = 15.0) -> dict:
    """摘一块，返回 {state, iv}；state=timeout 表示服务端没回包"""
    try:
        page.evaluate(STEAL_JS, [uid, land_id, bool(elves)])
    except Exception as e:
        return {"state": "throw", "err": repr(e)}
    end = time.time() + timeout
    while time.time() < end and not core.STOP:
        core.sleep(0.5)
        try:
            r = json.loads(page.evaluate(POLL_JS) or "{}")
        except Exception:
            continue
        if r.get("state") and r.get("state") != "pending":
            return r
    return {"state": "timeout"}


def _load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text("utf-8"))
    except Exception:
        return {}


def _save_state(d: dict) -> None:
    try:
        STATE_PATH.parent.mkdir(exist_ok=True)
        STATE_PATH.write_text(json.dumps(d, ensure_ascii=False), "utf-8")
    except Exception:
        pass


def build_plan(page, lands: int, friends: int, skip=None) -> dict:
    """只读查询：返回 {plan: [{frdUid, mature, left, lands:[...]}], empty: [uid...]}

    skip：本次不查询的好友（今日已摘够 / 刚查过没花），直接跳过。
    """
    try:
        raw = page.evaluate(PLAN_JS, {"lands": lands, "friends": friends, "skip": skip or []})
        d = json.loads(raw) or {}
        return {"plan": d.get("plan") or [], "empty": d.get("empty") or []}
    except Exception as e:
        core.log(f"读取好友地块失败：{e!r}", mod=MOD)
        return {"plan": [], "empty": []}


def _friend_lands(page, uid) -> dict:
    """实时拉某个好友的可摘地块（每次重新查，避免用过期快照导致「鲜花尚未成熟」）"""
    try:
        raw = page.evaluate(LANDS_JS, uid)
        return json.loads(raw) or {}
    except Exception as e:
        core.log(f"读取好友 {uid} 地块失败：{e!r}", mod=MOD)
        return {}


def _steal_friend(page, uid, target: int) -> tuple:
    """按目标块数摘取：单块失败就换下一块，没摘够就重新拉状态补一轮。

    返回 (成功块数, 请求次数)。
    """
    got = 0
    req = 0
    for rnd in range(2):
        if got >= target or core.STOP:
            break
        if rnd:
            core.log(f"  未摘够 {target} 块，重新拉状态补摘", mod=MOD)
        info = _friend_lands(page, uid)
        if int(info.get("left") or 0) <= 0:
            break
        for land in info.get("lands") or []:
            if got >= target or core.STOP:
                break
            req += 1
            r = _steal_one(page, uid, land["landId"], land.get("elves"))
            if r.get("state") == "done" and not r.get("iv"):
                got += 1
                core.sleep(random.uniform(3.0, 5.0))
            else:
                core.log(f"  地块 {land['landId']} 未摘到（{r.get('state')}），换下一块", mod=MOD)
    return got, req


def do_steal(page, args) -> int:
    """单轮摘取：每个好友按等级挑最好的 N 块。返回执行的请求数。"""
    lands = int(getattr(args, "frd_steal_lands", 10))
    friends = int(getattr(args, "frd_steal_friends", 5))
    gap_min = float(getattr(args, "frd_steal_gap_min", 8))
    gap_max = float(getattr(args, "frd_steal_gap_max", 12))

    # 当日进度：已经摘够「每个好友摘取块数」的好友不再查询，省请求也避免重复偷
    st = _load_state()
    today = time.strftime("%Y-%m-%d")
    if st.get("date") != today:
        st = {"date": today, "stolen": {}}
    stolen = st.setdefault("stolen", {})
    full = [int(u) for u, n in stolen.items() if int(n) >= lands]
    # 刚查过且没有可摘的好友，5 分钟内不再重复查询（每轮全量查会白压服务端）
    noflower = st.setdefault("noflower", {})
    now = time.time()
    skip = full + [int(u) for u, t in noflower.items() if now - float(t) < 300]

    res = build_plan(page, lands, friends, skip=skip)
    plan = res["plan"]
    for u in res["empty"]:
        noflower[str(u)] = now
    for item in plan:
        noflower.pop(str(item["frdUid"]), None)
    if not plan:
        _save_state(st)
        return 0

    core.log(f"发现 {len(plan)} 个好友有可摘鲜花，开始摘取", mod=MOD)
    done = 0
    total = 0
    for idx, item in enumerate(plan):
        if core.STOP:
            break
        uid = item["frdUid"]
        key = str(uid)
        remain = lands - int(stolen.get(key, 0))
        if remain <= 0:
            continue
        target = min(remain, max(item["left"], 0))
        if target <= 0:
            continue
        got, req = _steal_friend(page, uid, target)
        total += req
        done += got
        if got:
            stolen[key] = int(stolen.get(key, 0)) + got
            core.log(f"好友 {uid} 摘到 {got} 块（今日 {stolen[key]}/{lands}，剩余次数 {item['left']}）",
                     mod=MOD)
            _save_state(st)          # 增量落盘，进程重启不丢进度
        if idx < len(plan) - 1:
            core.sleep(random.uniform(gap_min, gap_max))

    st["last_run"] = time.time()
    st["last_result"] = {"friends": len(plan), "requests": total, "stolen": done}
    _save_state(st)
    if done:
        core.log(f"本轮摘取完成：{len(plan)} 个好友，成功 {done} 块", mod=MOD)
    return total
