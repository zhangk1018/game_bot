"""分享奖励：等级提升、新花艺、培育成功三条「纯分享」奖励的自动领取。

游戏里这三个弹窗各有一个「分享」按钮，点一下就能领奖（不需要看广告）：
    PUsrLvlUpDlg._tap_btn_share        → UT.share(4, {opType:2, id:当前等级})
    PFlowerArtFinishDlg._tap_btn_share → UT.share(6, {opType:2, id:artId})
    PCultivateRewardDlg._tap_btn_share → UT.share(7, {opType:2, id:flowerId})

c_share 里 4/6/7 的 hasVideo 为空，走的是 UT.share 的纯分享分支：成功回调里直接
`shareMgr.netShare(shareId, ext)`，ext 不带任何密文/广告回执。所以这里直接发同一个
请求即可（已实测：等级 +5 元宝 +5 水滴 +1000 金币；培育 +5 元宝 +1000 金币 +专属道具；
花艺 +5 元宝 +5 水滴 +1000 金币）。

幂等不靠本地状态，靠服务端记录：
    等级  usrCtrl.d.sLvlRwd 里已有当前等级
    花艺  flowerArtCtrl.d.sRecvList 里有该 artId
    培育  cultivateMgr.mbMap[id].d.isRecvShareRwd = 1
本地状态只用来做失败节流，丢了也不会重复领。
"""

from __future__ import annotations

import json
import random
import time

import core

MOD = "分享奖励"
STATE_PATH = core.LOG_DIR / "share_reward_state.json"

SHARE_LVL = 4        # 等级提升分享
SHARE_ART = 6        # 首次制作花艺品分享
SHARE_CUL = 7        # 培育成功分享
MAX_ARTS = 5         # 单轮最多处理的未分享花艺件数（避免一次性发太多请求）
FAIL_TTL = 600.0     # 失败后 10 分钟内不再重试同一条

# 只读：从游戏状态里找出「已完成但未领分享奖励」的项
CAND_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow, G = W.G;
  const out = { ok: true, lvl: 0, lvlPending: 0, lvlRecv: false,
                arts: [], culs: [], artMade: 0, artRecv: 0, culDone: 0, culRecv: 0 };
  if (!G || !G.usrCtrl) { out.ok = false; return out; }
  try {
    const d = G.usrCtrl.d || {};
    const lvl = Number(d.lvl || 0);
    const recv = (d.sLvlRwd || []).map(Number);
    out.lvl = lvl;
    if (lvl && recv.indexOf(lvl) < 0) out.lvlPending = lvl;
    out.lvlRecv = !!(lvl && recv.indexOf(lvl) >= 0);
  } catch (e) {}
  try {
    const a = (G.flowerArtCtrl && G.flowerArtCtrl.d) || {};
    const made = (a.makeList || []).map(Number);
    const recv = (a.sRecvList || []).map(Number);
    out.artMade = made.length;
    out.artRecv = made.filter(id => recv.indexOf(id) >= 0).length;
    out.arts = made.filter(id => recv.indexOf(id) < 0);
  } catch (e) {}
  try {
    const m = (G.cultivateMgr && G.cultivateMgr.mbMap) || {};
    for (const k in m) {
      const d = (m[k] || {}).d || {};
      if (Number(d.status) !== 2) continue;       // 2 = 培育完成
      out.culDone += 1;
      if (d.isRecvShareRwd) { out.culRecv += 1; continue; }
      out.culs.push(Number(d.flowerId || k));
    }
  } catch (e) {}
  return out;
}
"""

BAL_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow, G = W.G;
  const n = (id) => { try { return Number(G.usrCtrl.getItemNum(id) || 0); } catch (e) { return 0; } };
  return { yb: n(1), water: n(7), gld: n(11) };
}
"""

SHARE_JS = """
([shareId, ext]) => new Promise((resolve) => {
  const W = document.getElementById('game-iframe').contentWindow, G = W.G;
  const sm = G && G.shareMgr;
  if (!sm) return resolve(JSON.stringify({ ok: false, reason: 'shareMgr 不可用' }));
  const em = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.message) return String(e.message);
    try { return Object.keys(e).map(k => k + '=' + String(e[k])).join(','); } catch (_) { return String(e); }
  };
  let done = false;
  const finish = (v) => { if (!done) { done = true; resolve(JSON.stringify(v)); } };
  setTimeout(() => finish({ ok: false, reason: '超时' }), 12000);
  try {
    sm.netShare(shareId, ext,
      () => finish({ ok: true }),
      (e) => finish({ ok: false, reason: em(e) }));
  } catch (e) { finish({ ok: false, reason: String(e) }); }
})
"""


def _load_state() -> dict:
    try:
        d = json.loads(STATE_PATH.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(d: dict) -> None:
    try:
        STATE_PATH.parent.mkdir(exist_ok=True)
        STATE_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass


def read_candidates(page) -> dict:
    """只读：返回 {lvl, lvlPending, arts, culs}"""
    try:
        return page.evaluate(CAND_JS) or {"ok": False}
    except Exception as e:
        return {"ok": False, "reason": repr(e)}


def _claim(page, share_id, ext) -> dict:
    try:
        raw = page.evaluate(SHARE_JS, [share_id, ext])
        return json.loads(raw or "{}")
    except Exception as e:
        return {"ok": False, "reason": repr(e)}


def _today_state(st: dict) -> dict:
    today = time.strftime("%Y-%m-%d")
    if st.get("date") != today:
        return {"date": today, "done": {"lvl": [], "art": [], "cul": []},
                "fail": {}, "today_gain": {"yb": 0, "water": 0, "gld": 0}}
    st.setdefault("done", {}).setdefault("lvl", [])
    st.setdefault("done", {}).setdefault("art", [])
    st.setdefault("done", {}).setdefault("cul", [])
    st.setdefault("fail", {})
    st.setdefault("today_gain", {"yb": 0, "water": 0, "gld": 0})
    return st


def do_share(page, args) -> int:
    """单轮领取分享奖励：有未领的才发请求，每条之间等 15~20 秒。返回请求次数。"""
    max_per = max(1, int(getattr(args, "share_reward_max", 2) or 2))
    gap_min = float(getattr(args, "share_reward_gap_min", 15) or 15)
    gap_max = float(getattr(args, "share_reward_gap_max", 20) or 20)

    cand = read_candidates(page)
    if not cand.get("ok"):
        return 0

    st = _today_state(_load_state())
    now = time.time()
    fail = st["fail"]

    # 每轮记录一次统计快照，供控制台展示「已分享/总数/待补」
    st["status"] = {
        "lvl": int(cand.get("lvl") or 0),
        "lvlRecv": bool(cand.get("lvlRecv")),
        "artMade": int(cand.get("artMade") or 0),
        "artRecv": int(cand.get("artRecv") or 0),
        "culDone": int(cand.get("culDone") or 0),
        "culRecv": int(cand.get("culRecv") or 0),
        "artPending": len(cand.get("arts") or []),
        "culPending": len(cand.get("culs") or []),
        "at": time.strftime("%H:%M:%S"),
    }

    def fresh(key: str) -> bool:
        t = float(fail.get(key) or 0)
        return now - t < FAIL_TTL

    tasks = []
    lvl = int(cand.get("lvlPending") or 0)
    if lvl and lvl not in st["done"]["lvl"] and not fresh(f"lvl:{lvl}"):
        tasks.append((f"等级 {lvl}", f"lvl:{lvl}", SHARE_LVL, {"opType": 2, "id": lvl}, "lvl", lvl))
    for aid in (cand.get("arts") or [])[:MAX_ARTS]:
        aid = int(aid)
        if aid in st["done"]["art"] or fresh(f"art:{aid}"):
            continue
        tasks.append((f"花艺 {aid}", f"art:{aid}", SHARE_ART, {"opType": 2, "id": aid}, "art", aid))
    for cid in (cand.get("culs") or [])[:MAX_ARTS]:
        cid = int(cid)
        if cid in st["done"]["cul"] or fresh(f"cul:{cid}"):
            continue
        tasks.append((f"培育 {cid}", f"cul:{cid}", SHARE_CUL, {"opType": 2, "id": cid}, "cul", cid))

    # 心跳：无论有没有待领项都记录一次，便于确认模块每轮都在跑
    st["last_check"] = time.strftime("%Y-%m-%d %H:%M:%S")
    st["pending"] = {"lvl": 1 if lvl else 0,
                     "art": len(cand.get("arts") or []),
                     "cul": len(cand.get("culs") or [])}
    if not tasks:
        _save_state(st)
        return 0
    tasks = tasks[:max_per]

    acted = 0
    for idx, (label, key, sid, ext, kind, val) in enumerate(tasks):
        if core.STOP:
            break
        before = page.evaluate(BAL_JS) or {}
        r = _claim(page, sid, ext)
        acted += 1
        if r.get("ok"):
            page.wait_for_timeout(800)
            after = page.evaluate(BAL_JS) or {}
            gain = {k: max(0, int(after.get(k, 0)) - int(before.get(k, 0))) for k in ("yb", "water", "gld")}
            parts = []
            if gain["yb"]:
                parts.append(f"元宝 +{gain['yb']}")
            if gain["water"]:
                parts.append(f"水滴 +{gain['water']}")
            if gain["gld"]:
                parts.append(f"金币 +{gain['gld']}")
            if not parts:
                parts.append("奖励已入账（余额未变，可能是道具）")
            st["done"][kind].append(val)
            for k in gain:
                st["today_gain"][k] = int(st["today_gain"].get(k, 0)) + gain[k]
            fail.pop(key, None)
            core.log(f"{label} 分享领取成功：" + "、".join(parts), mod=MOD)
            _save_state(st)
        else:
            reason = r.get("reason") or "未知原因"
            # 服务端说「已领过」这类情况直接记为完成，避免每轮重试
            if any(w in str(reason) for w in ("已领", "已分享", "已领取", "重复")):
                st["done"][kind].append(val)
                fail.pop(key, None)
                core.log(f"{label} 分享奖励此前已领取（{reason}）", mod=MOD)
            else:
                fail[key] = time.time()
                core.log(f"{label} 分享领取失败：{reason}", mod=MOD)
            _save_state(st)
        if idx < len(tasks) - 1 and not core.STOP:
            core.sleep(random.uniform(gap_min, gap_max))

    st["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
    st["last_result"] = {"today": len(tasks), "requests": acted}
    _save_state(st)
    return acted
