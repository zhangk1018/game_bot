"""功能模块 3：珍珠采集 —— 只在采集位空缺时从「世界」雇佣（不自动收取珍珠）。

雇佣不再打开游戏里的「珍珠雇佣」全屏面板：直接调 `gs.pearl.getRecommendList`
拿推荐玩家、`gs.oppt.getDetailOppts` 补详情，再调 `gs.pearlPlace.hire` 下单。
面板每轮打开/关闭很慢（prefab 异步加载），关闭失败还会在 `tray_dlg` 里叠出多个
全屏 mask，把整个主页面的拖动/点击全挡住（表现为“只有地块能动、背景不动”）。

另含「免费珍珠领取」：`c_share` id=10（tag=sharingPearl，每日 2 次，
hasVideo=1，奖励珍珠 1006×500），调用 `UT.share(10, {opType:1})` 看广告领取。
控制台按钮写请求文件，挂机下一轮在轮末执行，结果写入 `pearl_free_state.json`。

「每日领取雇佣书」：`gs.pearl.recvDailyFree`（`pearlCtrl.recvDailyFree`，无参数），
服务端每日只允许领一次，奖励 2 个雇佣书（道具 1003）。领取日期记录在
`pearlCtrl.d.recvDailyDate`（服务端时间），按本地日期判断今天是否已领。
控制台按钮同样写请求文件 `pearl_hire.request`，挂机下一轮执行，
结果写入 `pearl_hire_state.json`。

「珍珠抽奖」：`pearlCtrl.draw(count)`（`gs.pearl.draw`），100 珍珠/次。
奖池为固定权重（总权重 10000）：188 元宝、88 元宝、金币×80000、水滴×180、
加速卡×180、花坊币×180 各 0.6%，材料×15 共 8.4%，其余 88% 为普通奖；
无保底、10 连无额外加成。开关与每日预算在配置里，抽中 188 元宝或
花坊币×180 后当天停止，状态写入 `pearl_draw_state.json`。
"""

from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path

import core

ROOT = Path(__file__).resolve().parent
FREE_REQUEST_FILE = ROOT / "pearl_free.request"
FREE_STATE_FILE = ROOT / "pearl_free_state.json"
HIRE_REQUEST_FILE = ROOT / "pearl_hire.request"
HIRE_STATE_FILE = ROOT / "pearl_hire_state.json"
HIRE_DAILY_FREE = 2            # 每日免费领取的雇佣书数量（服务端下发）
PLACES_STATE_FILE = ROOT / "pearl_state.json"   # 各采集位雇佣状态（控制台展示）
# 所有采集位都在劳动中时的最长复查间隔；有劳动结束时间则以倒计时为准
PEARL_IDLE = 600.0
_due_at = 0.0


def due_at() -> float:
    """下一次需要处理珍珠采集的时刻（本地倒计时；0 表示立即）"""
    return _due_at


def cap_wait(wait: float) -> float:
    """把主循环等待截到采集位劳动结束时刻，空闲时不再反复轮询"""
    if _due_at <= 0:
        return wait
    left = _due_at - time.time() - 0.5
    if left <= 0:
        return min(wait, 15.0)
    return min(wait, left)


def _schedule(places, acted: int = 0, fail: bool = False) -> float:
    """按采集位劳动结束时间安排下一次处理；有空位则尽快补雇"""
    global _due_at
    now = time.time()
    if fail:
        _due_at = now + 120.0
        return _due_at
    ends = [(p.get("laborEndTime") or 0) / 1000.0 for p in places
            if (p.get("laborEndTime") or 0) / 1000.0 > now]
    if ends:
        _due_at = min(ends)
    elif any(p.get("empty") and not p.get("locked") for p in places):
        _due_at = now + 180.0       # 有空位但本轮没雇上（无候选/雇佣书不足）
    else:
        _due_at = now + PEARL_IDLE
    return _due_at
DRAW_STATE_FILE = ROOT / "pearl_draw_state.json"
DRAW_REQUEST_FILE = ROOT / "pearl_draw.request"
DRAW_LOG_FILE = ROOT / "pearl_draw_calls.jsonl"   # 每次抽奖接口的请求与完整回包

FREE_SHARE_ID = 10      # c_share：观看视频领珍珠（每日 2 次）
PEARL_ITEM_ID = 1006    # 珍珠道具 id
DRAW_COST = 100         # 单抽消耗珍珠
DRAW_TARGETS = {1: 188, 7: 180, 1002: 180}   # 188 元宝 / 水滴×180 / 花坊币×180
DRAW_NAMES = {1: "元宝", 11: "金币", 7: "水滴", 1001: "加速卡", 1002: "花坊币"}

PEARL_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G, mo = W.mo;
  const m = G && G.pearlPlaceMgr;
  if (!m || !m.mbMap) return { ok: false, reason: '珍珠采集管理器不可用' };
  const now = Date.now();
  let noble = false;
  try { noble = !!(W.UT && W.UT.isNoble && W.UT.isNoble()); } catch (e) {}
  const places = Object.keys(m.mbMap).map(k => {
    const mb = m.mbMap[k] || {};
    const d = mb.d || {};
    const placeId = d.placeId || Number(k);
    let end = 0;
    try { end = d.laborEndTime ? new Date(d.laborEndTime).getTime() : 0; } catch (e) {}
    let next = 0;
    try { next = mb.nextCollectEndTime ? new Date(mb.nextCollectEndTime).getTime() : 0; } catch (e) {}
    let cardUnlock = 0;
    try { const c = mo.D.get('c_pearl', placeId); cardUnlock = (c && c.mCardUnlock) || 0; } catch (e) {}
    // 雇佣人在 opptMgr 里可能有缓存，直接取昵称/等级用于控制台展示
    let name = '', lvl = 0;
    if (d.laborUid) {
      try {
        const o = W.G.opptMgr.getMb(d.laborUid);
        if (o && o.d) { name = o.d.name || ''; lvl = o.d.lvl || 0; }
      } catch (e) {}
    }
    let canRecv = 0, remain = 0, total = 0;
    try { canRecv = Number(mb.canRecvNum) || 0; } catch (e) {}
    try { remain = Number(mb.remainRecvNum) || 0; } catch (e) {}
    try { total = Number(mb.totalRecv) || 0; } catch (e) {}
    return {
      placeId,
      laborUid: d.laborUid || 0,
      laborName: name,
      laborLvl: lvl,
      laborEndTime: end,
      nextAt: next,
      empty: !end || end <= now,            // 与 _getCellState 一致：无到期时间或已过期 = 空缺
      locked: !!cardUnlock && !noble,       // c_pearl.mCardUnlock 需要贵族身份
      makeNum: d.everyMakeNum || 0,
      canRecv,
      remain,
      total
    };
  }).sort((a, b) => a.placeId - b.placeId);
  let hireItemCnt = 0;
  try { hireItemCnt = G.usrCtrl.getItemNum(1003); } catch (e) {}   // 1003 = 雇佣书
  return { ok: true, places, canRecvNum: m.canRecvNum || 0, hireItemCnt };
}
"""

PEARL_HIRE_JS = """
(args) => {
  const placeId = args[0], uid = args[1];
  const W = document.getElementById('game-iframe').contentWindow;
  const m = W.G && W.G.pearlPlaceMgr;
  const mb = m && m.mbMap[String(placeId)];
  if (!mb) return { ok: false, reason: '找不到采集位 ' + placeId };
  if (!uid) return { ok: false, reason: '没有可雇佣对象' };
  const errText = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.code !== undefined) return 'code=' + e.code + ' param=' + JSON.stringify(e.param || null).slice(0, 80);
    try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
  };
  window.__pearl = { done: false, ok: false, err: null };
  mb.hire(uid, function (r) {
    window.__pearl.done = true; window.__pearl.ok = true;
    try {
      // hireFailCnt > 0 表示服务端拒绝了这次雇佣（对方刚被别的玩家雇走等）
      const pm = r && r.pearlTot && r.pearlTot.placeMap && r.pearlTot.placeMap[placeId];
      window.__pearl.failCnt = pm ? (pm.hireFailCnt || 0) : 0;
    } catch (e) { window.__pearl.failCnt = 0; }
  }, function (e) { window.__pearl.done = true; window.__pearl.err = errText(e); });
  return { ok: true };
}
"""

PEARL_CANDS_JS = """
(src) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  window.__pearlRec = { done: false, stage: 'list', err: null };
  const now = Date.now();
  const finish = (rows, extra) => {
    window.__pearlRec = Object.assign({ done: true, rows: rows }, extra || {});
  };
  // 推荐 uid 只有基础字段，和面板一样先 getDetailOppts 补昵称/等级
  const details = (uids, other) => {
    if (!uids || !uids.length) { finish([], { total: 0 }); return; }
    try {
      G.opptMgr.getDetailOppts(uids, function () {
        const rows = [];
        for (const uid of uids) {
          let mb = null;
          try { mb = G.opptMgr.getMb(uid); } catch (e) {}
          const d = (mb && mb.d) || null;
          let otherEnd = 0;
          try { otherEnd = other && other[uid] ? new Date(other[uid]).getTime() : 0; } catch (e) {}
          rows.push({
            uid,
            name: (d && d.name) || '',
            lvl: (d && d.lvl) || 0,
            // 已被别人雇走且还没到期 → 现在不可雇
            busy: otherEnd > now,
          });
        }
        finish(rows, { total: uids.length });
      });
    } catch (e) {
      window.__pearlRec = { done: true, err: '详情请求失败: ' + e.message };
    }
  };
  if (src === 0) {
    // 好友页签：取好友列表里对方的 uid（与面板 _getUids(0) 一致）
    let myId = 0;
    try { myId = G.usrCtrl.d.id; } catch (e) {}
    const uids = [];
    for (const f of ((G.frdCtrl && G.frdCtrl.frdL) || [])) {
      const uid = f.uid0 === myId ? f.uid1 : f.uid0;
      if (uid) uids.push(uid);
    }
    // 好友是否被他人雇佣要单独查（面板也是 getHireStateByUids）
    if (!uids.length) { finish([], { total: 0 }); return { ok: true }; }
    try {
      G.pearlCtrl.getHireStateByUids(uids, function (r) {
        const tot = r && r.pearlTot;
        details(uids, (tot && tot.otherHireMap) || {});
      }, function (e) {
        window.__pearlRec = { done: true, err: '雇佣状态请求失败: ' + ((e && (e.msg || e.code)) || e) };
      });
    } catch (e) {
      window.__pearlRec = { done: true, err: '雇佣状态请求失败: ' + e.message };
    }
  } else {
    try {
      G.pearlCtrl.getRecommendList(function (r) {
        const tot = r && r.pearlTot;
        details((tot && tot.recommendList) || [], (tot && tot.otherHireMap) || {});
      }, function (e) {
        window.__pearlRec = { done: true, err: '推荐列表请求失败: ' + ((e && (e.msg || e.code)) || e) };
      });
    } catch (e) {
      window.__pearlRec = { done: true, err: '推荐列表请求失败: ' + e.message };
    }
  }
  return { ok: true };
}
"""

PEARL_CANDS_READ_JS = "() => window.__pearlRec || null"

PEARL_STATUS_JS = "() => window.__pearl || null"



def pearl_wait(page, timeout: float = 8.0) -> dict:
    end = time.time() + timeout
    st = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(300)
        st = page.evaluate(PEARL_STATUS_JS) or {}
        if st.get("done"):
            break
    return st


def do_pearls(page, args) -> int:
    """珍珠采集：采集位空缺时从「好友」或「世界」雇佣（不自动收取珍珠）"""
    if time.time() < _due_at - 1.0:
        return 0
    st = page.evaluate(PEARL_STATE_JS)
    if not st.get("ok"):
        core.log(f"珍珠采集跳过：{st.get('reason')}")
        _schedule([], fail=True)
        return 0

    places = st["places"]
    can_recv = st.get("canRecvNum") or 0
    source = getattr(args, "pearl_source", "world")
    source_idx = 0 if source == "friend" else 1
    source_label = "好友" if source_idx == 0 else "世界"
    hire_cap = max(1, int(getattr(args, "pearl_max_hire", 3) or 3))
    write_places_state(st, source_label, hire_cap)

    def brief(ps):
        return "，".join(
            f"位{p['placeId']}={'空缺' if p['empty'] else '劳动中'}{'(未解锁)' if p['locked'] else ''}"
            for p in ps)

    if args.dry_run:
        core.log(f"  [珍珠] {brief(places)}；待收珍珠={can_recv}，雇佣书={st.get('hireItemCnt')}，"
                 f"来源={source_label}，单轮上限={hire_cap}")
        _schedule(places)
        return 0

    acted = 0
    # 空缺采集位 → 从「好友」/「世界」雇佣
    empty = [p for p in places if p["empty"] and not p["locked"]]
    if not empty:
        _schedule(places)
        return acted
    if (st.get("hireItemCnt") or 0) <= 0:
        core.log("珍珠雇佣跳过：雇佣书不足（需要道具 1003）")
        _schedule(places)
        return acted

    cands: list[dict] = []
    # 直接走协议接口拿候选，不打开全屏「珍珠雇佣」面板：
    # 面板 prefab 加载慢、关闭还常失败，会在 tray_dlg 里叠出多个全屏 mask，
    # 把主页面的拖动/点击全部挡住（用户看到的就是“只有地块能拖动”）。
    try:
        page.evaluate(PEARL_CANDS_JS, source_idx)
    except Exception as e:
        core.log(f"珍珠雇佣跳过：候选列表请求失败（{e!r}）")
        _schedule(places, fail=True)
        return acted
    end = time.time() + 12.0
    rec = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        rec = page.evaluate(PEARL_CANDS_READ_JS) or {}
        if rec.get("done"):
            break
    core.note_rqst(bool(rec.get("done")))
    if not rec.get("done"):
        core.log("珍珠雇佣跳过：候选列表响应超时")
        _schedule(places, fail=True)
        return acted
    if rec.get("err"):
        core.log(f"珍珠雇佣跳过：{source_label}候选列表读取失败（{rec['err']}）")
        core.note_denied("珍珠候选列表读取失败")
        _schedule(places, fail=True)
        return acted
    cands = [{"uid": r["uid"], "name": r.get("name") or f"uid{r['uid']}", "lvl": r.get("lvl") or 0}
             for r in (rec.get("rows") or []) if r.get("uid") and not r.get("busy")]

    if not cands:
        core.log(f"珍珠雇佣跳过：{brief(empty)}「{source_label}」列表没有可雇佣玩家")
        _schedule(places)
        return acted

    for p in empty:
        if core.STOP or not cands or acted >= hire_cap:
            break
        hired = False
        # 对方可能刚被别的玩家雇走，服务端会拒绝；换下一个候选重试
        for _ in range(min(2, len(cands))):
            c = cands.pop(0)
            page.evaluate(PEARL_HIRE_JS, [p["placeId"], c["uid"]])
            res = pearl_wait(page)
            core.note_rqst(bool(res.get("done")))
            # 服务端推送有延迟，轮询确认采集位是否真的填上，避免误判后重复雇佣
            filled = False
            for _ in range(10):
                page.wait_for_timeout(500)
                after = page.evaluate(PEARL_STATE_JS)
                cur = next((x for x in ((after.get("places") or [])) if x["placeId"] == p["placeId"]), None)
                if cur and not cur["empty"]:
                    filled = True
                    break
            if filled:
                hired = True
                acted += 1
                core.log(f"珍珠雇佣 位{p['placeId']}：{c['name']}（Lv{c.get('lvl')}，uid {c['uid']}）→ 成功")
                break
            why = res.get("err") or ("服务端拒绝该玩家" if res.get("failCnt") else "采集位仍为空")
            core.log(f"珍珠雇佣 位{p['placeId']}：{c['name']} 未成功（{why}），换下一个候选")
            page.wait_for_timeout(int(random.uniform(args.jitter, args.jitter * 2) * 1000))
        if not hired:
            core.log(f"珍珠雇佣 位{p['placeId']} 放弃：没有可用候选")
    _schedule(places, acted)
    return acted


# ==================== 免费珍珠领取（看广告，每日 2 次） ====================

FREE_READ_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G, mo = W.mo;
  if (!G) return { ok: false, reason: '游戏未就绪' };
  const cfg = (mo && mo.D && mo.D.get('c_share', 10)) || {};
  const limit = Number(cfg.limit) || 0;
  let used = 0;
  try { used = Number(G.shareMgr.getMb(10).shareCnt) || 0; } catch (e) {}
  let pearl = 0;
  try { pearl = Number(G.usrCtrl.getItemNum(1006)) || 0; } catch (e) {}
  return { ok: true, limit, used, remain: Math.max(0, limit - used),
           pearl, name: cfg.name || '观看视频领珍珠' };
}
"""

FREE_AD_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  if (!G || !G.UT || typeof G.UT.share !== 'function') {
    return { ok: false, reason: '广告接口不可用' };
  }
  W.__pearlFree = { done: false, ok: false, err: null };
  const ok = () => { W.__pearlFree = { done: true, ok: true, err: null }; };
  const bad = (e) => {
    W.__pearlFree = { done: true, ok: false,
                      err: (e && (e.msg || e.message)) ? String(e.msg || e.message) : '广告未完成' };
  };
  try {
    // UT.share(id, opt, 成功回调, this, 失败回调)
    G.UT.share(10, { opType: 1 }, ok, null, bad);
  } catch (e) {
    return { ok: false, reason: '异常: ' + ((e && e.message) || e) };
  }
  return { ok: true };
}
"""

FREE_STATUS_JS = "() => document.getElementById('game-iframe').contentWindow.__pearlFree || null"


def read_state() -> dict:
    try:
        data = json.loads(FREE_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(data: dict) -> None:
    merged = read_state()
    merged.update(data)
    merged["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        tmp = FREE_STATE_FILE.with_name(FREE_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, FREE_STATE_FILE)
    except OSError as e:
        core.log(f"免费珍珠：写状态失败：{e}")


def write_places_state(st: dict, source_label: str, hire_cap: int) -> None:
    """把各采集位的雇佣状态写入 pearl_state.json，供控制台经营页签展示"""
    now = time.time()
    places = []
    for p in st.get("places") or []:
        if p.get("locked"):
            state = "未解锁"
        elif p.get("empty"):
            state = "空缺"
        else:
            state = "劳动中"
        places.append({
            "place_id": p.get("placeId"),
            "state": state,
            "labor_uid": p.get("laborUid") or 0,
            "name": p.get("laborName") or "",
            "lvl": p.get("laborLvl") or 0,
            "labor_end_at": p.get("laborEndTime") or 0,
            "labor_left": max(0, int(((p.get("laborEndTime") or 0) / 1000) - now)),
            "next_at": p.get("nextAt") or 0,
            "can_recv": p.get("canRecv") or 0,
            "remain": p.get("remain") or 0,
            "total": p.get("total") or 0,
            "make_num": p.get("makeNum") or 0,
        })
    data = {
        "source": source_label,
        "hire_cap": hire_cap,
        "hire_item": st.get("hireItemCnt") or 0,
        "can_recv": st.get("canRecvNum") or 0,
        "places": places,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        tmp = PLACES_STATE_FILE.with_name(PLACES_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, PLACES_STATE_FILE)
    except OSError as e:
        core.log(f"珍珠采集：写采集位状态失败：{e}")


def take_request() -> bool:
    """控制台点了「免费珍珠领取」：挂机下一轮读取并删除请求文件"""
    try:
        if not FREE_REQUEST_FILE.exists():
            return False
        if time.time() - FREE_REQUEST_FILE.stat().st_mtime > 600:
            FREE_REQUEST_FILE.unlink()
            return False
        FREE_REQUEST_FILE.unlink()
        return True
    except OSError as e:
        core.log(f"免费珍珠：读取请求失败：{e}")
        return False


def read_free(page) -> dict:
    try:
        return page.evaluate(FREE_READ_JS) or {}
    except Exception as e:
        return {"ok": False, "reason": f"读取失败：{e!r}"}


def _snapshot(info: dict, **extra) -> dict:
    return {"used": int(info.get("used") or 0),
            "limit": int(info.get("limit") or 0),
            "remain": int(info.get("remain") or 0),
            "pearl": int(info.get("pearl") or 0), **extra}


def poll_free_state(page) -> None:
    """每轮同步一次领取进度：手机端领过也能按珍珠余额变化补记今日/累计"""
    info = read_free(page)
    if not info.get("ok"):
        return
    used, limit, pearl = int(info.get("used") or 0), int(info.get("limit") or 0), int(info.get("pearl") or 0)
    prev = read_state()
    today = time.strftime("%Y-%m-%d")
    same_day = prev.get("today_date") == today
    today_gain = int(prev.get("today_gain") or 0) if same_day else 0
    total_gain = int(prev.get("total_gain") or 0)
    prev_used = int(prev.get("used") or 0) if same_day else 0
    prev_pearl = int(prev.get("pearl") or 0)
    if same_day and used > prev_used:
        gain = max(0, pearl - prev_pearl)
        if gain:
            today_gain += gain
            total_gain += gain
            claims = list(prev.get("claims") or [])
            claims.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "gain": gain, "kind": "manual", "count": used - prev_used})
            _write_state({**_snapshot(info), "today_date": today,
                          "today_gain": today_gain, "total_gain": total_gain,
                          "last_gain": gain, "claims": claims[-50:]})
            core.log(f"免费珍珠：补记看广告珍珠 +{gain}（今日 +{today_gain}）")
            return
    _write_state({**_snapshot(info), "today_date": today,
                  "today_gain": today_gain, "total_gain": total_gain})


def _claim_once(page) -> dict:
    """看一次广告领珍珠；返回 {ok, gain, err}"""
    before = int((read_free(page) or {}).get("pearl") or 0)
    # 走「建单 → 广告时长 → 领取」协议：UT.share 的内部标记卡死后会永久静默无操作
    ar = core.ad_share(page, 10)
    if not ar.get("ok"):
        return {"ok": False, "err": ar.get("reason") or "广告未完成"}
    core.note_rqst(True)
    # 奖励由服务端下发，余额可能晚一点到账：最多等 5 秒
    deadline = time.time() + 5
    after = read_free(page)
    while time.time() < deadline and int(after.get("pearl") or 0) <= before:
        page.wait_for_timeout(500)
        after = read_free(page)
    gain = max(0, int(after.get("pearl") or 0) - before)
    return {"ok": True, "gain": gain, "info": after}


def claim_free(page, max_times: int = 2) -> dict:
    """看广告领取免费珍珠，一次最多领到当日剩余次数；返回结果字典"""
    if core.ad_blocked():
        core.log("免费珍珠：广告领取冷却中（服务端 5201），跳过")
        return {"ok": False, "error": "广告领取冷却中"}
    info = read_free(page)
    if not info.get("ok"):
        msg = info.get("reason") or "读取珍珠状态失败"
        core.log(f"免费珍珠：{msg}")
        _write_state({"ok": False, "last_error": msg})
        return {"ok": False, "error": msg}

    used, limit, remain = int(info.get("used") or 0), int(info.get("limit") or 0), int(info.get("remain") or 0)
    if limit and remain <= 0:
        core.log(f"免费珍珠：今日已领满 {used}/{limit}")
        _write_state({**_snapshot(info), "ok": True, "last_error": ""})
        return {"ok": True, "done": True, "used": used, "limit": limit}

    # 浏览器没有激励视频：把 SDK 的 loadVideo/playVideo 模拟成功
    try:
        from resident_orders import AD_SDK_MOCK_JS
        mock = page.evaluate(AD_SDK_MOCK_JS) or {}
    except Exception as e:
        core.log(f"免费珍珠：广告接口不可用：{e!r}")
        return {"ok": False, "reason": "ad-unavailable"}
    if not mock.get("ok"):
        msg = mock.get("reason") or "广告接口不可用"
        core.log(f"免费珍珠：{msg}")
        _write_state({"ok": False, "last_error": msg})
        return {"ok": False, "error": msg}

    times = max(1, min(int(max_times), remain or 1))
    done = 0
    gained = 0
    last_err = ""
    for _ in range(times):
        if core.STOP:
            break
        core.log(f"免费珍珠：发起看广告领取（今日 {used + done}/{limit or '?'}）…")
        core.ad_delay(page)          # 模拟真实广告时长
        r = _claim_once(page)
        if not r.get("ok"):
            last_err = r.get("err") or "领取失败"
            core.log(f"免费珍珠：{last_err}")
            break
        done += 1
        gained += int(r.get("gain") or 0)
        info = r.get("info") or info
        core.log(f"免费珍珠：领取成功，珍珠 +{int(r.get('gain') or 0)}"
                 f"（今日 {used + done}/{limit or '?'}）")
        if int(info.get("remain") or 0) <= 0:
            break
        page.wait_for_timeout(800)

    prev = read_state()
    today = time.strftime("%Y-%m-%d")
    same_day = prev.get("today_date") == today
    today_gain = (int(prev.get("today_gain") or 0) if same_day else 0) + gained
    total_gain = int(prev.get("total_gain") or 0) + gained
    claims = list(prev.get("claims") or [])
    if done:
        claims.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "gain": gained, "count": done})
    _write_state({**_snapshot(info),
                  "ok": bool(done) or not last_err,
                  "last_gain": gained,
                  "last_ok_at": time.time() if done else prev.get("last_ok_at"),
                  "last_error": last_err,
                  "today_date": today, "today_gain": today_gain,
                  "total_gain": total_gain, "claims": claims[-50:]})
    return {"ok": bool(done), "count": done, "gain": gained,
            "error": last_err, "today_gain": today_gain, "total_gain": total_gain}


# --------------------------------------------------------------------------
# 每日领取雇佣书（gs.pearl.recvDailyFree，每天 1 次，奖励 2 个雇佣书）
# --------------------------------------------------------------------------

HIRE_DAILY_STATE_JS = """
() => {
  const f = document.getElementById('game-iframe');
  if (!f) return { ok: false, reason: '游戏窗口不可用' };
  const W = f.contentWindow, G = W.G;
  if (!G || !G.pearlCtrl) return { ok: false, reason: '珍珠接口不可用' };
  const pad = (n) => String(n).padStart(2, '0');
  const fmt = (d) => d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
  const today = fmt(new Date());
  let claimedAt = '', claimedDate = '';
  try {
    // recvDailyDate 是服务端记录的上次领取时间（UTC ISO），按浏览器本地时区换算成日期
    const raw = G.pearlCtrl.d && G.pearlCtrl.d.recvDailyDate;
    if (raw) { claimedAt = new Date(raw).toISOString(); claimedDate = fmt(new Date(raw)); }
  } catch (e) {}
  let hire = 0;
  try { hire = Number(G.usrCtrl.getItemNum(1003)) || 0; } catch (e) {}
  return { ok: true, today, claimed_date: claimedDate, claimed_at: claimedAt,
           claimed: claimedDate === today, hire };
}
"""

HIRE_DAILY_CLAIM_JS = """
() => new Promise((resolve) => {
  const f = document.getElementById('game-iframe');
  if (!f) return resolve({ ok: false, err: '游戏窗口不可用' });
  const G = f.contentWindow.G;
  if (!G || !G.pearlCtrl || typeof G.pearlCtrl.recvDailyFree !== 'function') {
    return resolve({ ok: false, err: '珍珠每日领取接口不可用' });
  }
  let done = false;
  const finish = (v) => { if (!done) { done = true; resolve(v); } };
  setTimeout(() => finish({ ok: false, err: '领取超时' }), 15000);
  try {
    // recvDailyFree(成功回调, 失败回调)：服务端每日只放行一次
    G.pearlCtrl.recvDailyFree(
      () => finish({ ok: true }),
      (e) => finish({ ok: false,
                      err: (e && (e.msg || e.reason || e.message)) || '领取失败' }));
  } catch (e) {
    finish({ ok: false, err: String((e && e.message) || e) });
  }
})
"""


def read_hire_state() -> dict:
    try:
        data = json.loads(HIRE_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_hire_state(data: dict) -> None:
    merged = read_hire_state()
    merged.update(data)
    merged["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        tmp = HIRE_STATE_FILE.with_name(HIRE_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, HIRE_STATE_FILE)
    except OSError as e:
        core.log(f"领取雇佣书：写状态失败：{e}")


def read_hire_daily(page) -> dict:
    """读取今日雇佣书领取状态；接口异常返回 {ok: False, reason}"""
    try:
        return page.evaluate(HIRE_DAILY_STATE_JS) or {}
    except Exception as e:
        return {"ok": False, "reason": f"读取失败：{e!r}"}


def take_hire_request() -> bool:
    """控制台点了「领取雇佣书」：挂机下一轮读取并删除请求文件"""
    try:
        if not HIRE_REQUEST_FILE.exists():
            return False
        if time.time() - HIRE_REQUEST_FILE.stat().st_mtime > 600:
            HIRE_REQUEST_FILE.unlink()
            return False
        HIRE_REQUEST_FILE.unlink()
        return True
    except OSError as e:
        core.log(f"领取雇佣书：读取请求失败：{e}")
        return False


def poll_hire_state(page) -> None:
    """每轮同步一次每日雇佣书状态：手机端领过也能补记今日/累计"""
    info = read_hire_daily(page)
    if not info.get("ok"):
        return
    today = info.get("today") or ""
    hire = int(info.get("hire") or 0)
    claimed = bool(info.get("claimed"))
    prev = read_hire_state()
    same_day = prev.get("today_date") == today
    today_gain = int(prev.get("today_gain") or 0) if same_day else 0
    total_gain = int(prev.get("total_gain") or 0)
    claims = list(prev.get("claims") or [])
    # 今天第一次变成「已领取」且有历史基线：补记奖励数量（手动端领取也能统计到）
    if claimed and not (same_day and prev.get("claimed")):
        gain = max(0, hire - int(prev.get("hire_item") or 0)) if same_day else HIRE_DAILY_FREE
        if gain:
            today_gain += gain
            total_gain += gain
            claims.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "gain": gain, "kind": "manual"})
            core.log(f"领取雇佣书：补记今日领取 +{gain} 本（今日 +{today_gain}）")
    _write_hire_state({"ok": True, "today_date": today, "claimed": claimed,
                       "claimed_at": info.get("claimed_at") or "",
                       "hire_item": hire, "today_gain": today_gain,
                       "total_gain": total_gain, "claims": claims[-50:],
                       "last_error": ""})


def claim_daily_hire(page) -> dict:
    """领取每日免费雇佣书；今天已领过则直接返回（不重复发请求）"""
    info = read_hire_daily(page)
    if not info.get("ok"):
        msg = info.get("reason") or "读取每日领取状态失败"
        core.log(f"领取雇佣书：{msg}")
        _write_hire_state({"ok": False, "last_error": msg})
        return {"ok": False, "error": msg}
    if info.get("claimed"):
        core.log(f"领取雇佣书：今日已领取（{info.get('claimed_at') or '—'}），无需重复领取")
        poll_hire_state(page)
        return {"ok": True, "done": True, "claimed": True}

    before = int(info.get("hire") or 0)
    core.log(f"领取雇佣书：发起 gs.pearl.recvDailyFree（现有 {before} 本）…")
    r = page.evaluate(HIRE_DAILY_CLAIM_JS) or {}
    after = read_hire_daily(page)
    # 失败回调也可能是「今日已领」：以服务端记录的领取日期为准再确认一次
    if not r.get("ok") and not after.get("claimed"):
        err = r.get("err") or "领取失败"
        core.log(f"领取雇佣书：{err}")
        _write_hire_state({"ok": False, "last_error": err, "hire_item": before})
        return {"ok": False, "error": err}
    core.note_rqst(True)

    # 奖励与领取日期由服务端下发，最多等 5 秒
    deadline = time.time() + 5
    while time.time() < deadline and not after.get("claimed"):
        page.wait_for_timeout(500)
        after = read_hire_daily(page)
    hire = int(after.get("hire") or before)
    gained = max(0, hire - before)
    prev = read_hire_state()
    today = after.get("today") or time.strftime("%Y-%m-%d")
    same_day = prev.get("today_date") == today
    today_gain = (int(prev.get("today_gain") or 0) if same_day else 0) + gained
    total_gain = int(prev.get("total_gain") or 0) + gained
    claims = list(prev.get("claims") or [])
    claims.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "gain": gained, "kind": "bot"})
    _write_hire_state({"ok": True, "today_date": today, "claimed": bool(after.get("claimed")),
                       "claimed_at": after.get("claimed_at") or "",
                       "hire_item": hire, "today_gain": today_gain,
                       "total_gain": total_gain, "claims": claims[-50:],
                       "last_gain": gained, "last_ok_at": time.time(), "last_error": ""})
    core.log(f"领取雇佣书：成功 +{gained} 本（现有 {hire} 本，今日 +{today_gain}）")
    return {"ok": True, "done": True, "gain": gained, "hire_item": hire,
            "today_gain": today_gain, "total_gain": total_gain}


# --------------------------------------------------------------------------
# 珍珠抽奖（100 珍珠/次，中 188 元宝或花坊币×180 后当天停止）
# --------------------------------------------------------------------------

DRAW_JS = """
async (count) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  if (!G || !G.pearlCtrl || typeof G.pearlCtrl.draw !== 'function') {
    return { ok: false, err: '珍珠抽奖接口不可用' };
  }
  const c = G.pearlCtrl;
  let beforeSmall = 0;
  try { beforeSmall = Number(c.d.smallDrawCnt) || 0; } catch (e) {}
  const res = await new Promise((resolve) => {
    let done = false;
    const timer = setTimeout(() => {
      if (!done) { done = true; resolve({ ok: false, err: '抽奖超时' }); }
    }, 30000);
    const bad = (e) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      resolve({ ok: false, err: (e && (e.msg || e.reason || e.message)) || '抽奖失败' });
    };
    try {
      c.draw(count, (r) => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        const pick = (o) => { try { return o ? JSON.parse(JSON.stringify(o)) : null; } catch (e) { return null; } };
        let small = null;
        try { small = Number(r.pearlTot.pearl.smallDrawCnt); } catch (e) {}
        resolve({ ok: true,
                  bi: pick(r && r.$usrTot && r.$usrTot.oi && r.$usrTot.oi.bi),
                  bo: pick(r && r.$usrTot && r.$usrTot.oi && r.$usrTot.oi.bo),
                  smallDrawCnt: small,
                  raw: (() => { try { return JSON.stringify(r); } catch (e) { return null; } })() });
      }, bad);
    } catch (e) {
      bad(e);
    }
  });
  res.beforeSmall = beforeSmall;
  return res;
}
"""


def read_draw_state() -> dict:
    try:
        data = json.loads(DRAW_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_draw_state(data: dict) -> None:
    merged = read_draw_state()
    merged.update(data)
    merged["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        tmp = DRAW_STATE_FILE.with_name(DRAW_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, DRAW_STATE_FILE)
    except OSError as e:
        core.log(f"珍珠抽奖：写状态失败：{e}")


def _append_draw_log(record: dict) -> None:
    """把每次 gs.pearl.draw 的请求与完整回包追加到 JSONL，便于以后分析规律"""
    try:
        with open(DRAW_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as e:
        core.log(f"珍珠抽奖：写调用记录失败：{e}")


def _draw_label(gains: dict) -> str:
    """只挑稀有/大奖展示，普通奖汇总成「普通奖励」"""
    rare_need = {1: 88, 11: 80000, 1001: 180, 1002: 180, 7: 180}
    parts = []
    for iid, cnt in gains.items():
        if iid == PEARL_ITEM_ID or cnt <= 0:
            continue
        need = rare_need.get(iid)
        if (need is not None and cnt >= need) or (need is None and cnt >= 15):
            name = DRAW_NAMES.get(iid, f"材料{iid}")
            parts.append(f"{name}×{cnt}")
    return "、".join(parts) or "普通奖励"


def draw_lottery(page, budget: int = 10000, start: bool = False) -> dict:
    """手动抽奖会话：一次性把预算抽完，抽中 188 元宝 / 180 水滴 / 180 花坊币
    或预算用完即停；再次点击「抽奖」开启新的会话。"""
    st = read_draw_state()
    if start:
        st = {"active": True, "budget": max(0, int(budget or 0)), "spent": 0,
              "drawn": 0, "hits": [], "stop_reason": "", "last_gains": {},
              "last_error": "", "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        _write_draw_state(st)
    if not st.get("active"):
        return {"ok": True, "skipped": True, "budget": int(st.get("budget") or 0)}
    budget = max(0, int(st.get("budget") or 0))
    spent = int(st.get("spent") or 0)
    drawn = int(st.get("drawn") or 0)
    hits = list(st.get("hits") or [])
    if budget - spent < DRAW_COST:
        _write_draw_state({"active": False, "stop_reason": "budget"})
        return {"ok": True, "spent": spent, "budget": budget, "drawn": drawn}

    core.log(f"珍珠抽奖：开始抽取，预算 {budget} 珍珠，已用 {spent}")
    last_err = ""
    last_gains = {}
    done = False
    reason = ""
    while budget - spent >= DRAW_COST and not core.STOP:
        # 一次性把预算抽完可能持续十几分钟，必须每抽一次就刷新进度，
        # 否则 stall_watch 会把长时间抽奖误判成「请求挂死」并强制退出
        core.PROGRESS[0] = time.time()
        count = 10 if budget - spent >= 10 * DRAW_COST else 1
        at = time.strftime("%Y-%m-%d %H:%M:%S")
        r = page.evaluate(DRAW_JS, count) or {}
        raw = r.get("raw")
        raw_obj = raw
        if raw:
            try:
                raw_obj = json.loads(raw)
            except Exception:
                pass
        if not r.get("ok"):
            last_err = r.get("err") or "抽奖失败"
            _append_draw_log({"at": at, "cmd": "gs.pearl.draw",
                              "request": {"count": count}, "ok": False,
                              "error": last_err,
                              "smallDrawCnt": {"before": r.get("beforeSmall")},
                              "response": raw_obj})
            core.log(f"珍珠抽奖：{last_err}")
            reason = "no_pearl" if ("不足" in last_err or "不够" in last_err) else "error"
            done = True
            break
        core.note_rqst(True)
        bo = r.get("bo") or {}
        cost = int(bo.get(str(PEARL_ITEM_ID)) or bo.get(PEARL_ITEM_ID) or count * DRAW_COST)
        gains = {int(k): int(v) for k, v in (r.get("bi") or {}).items() if int(v) > 0}
        last_gains = gains
        spent += cost
        drawn += count
        _append_draw_log({"at": at, "cmd": "gs.pearl.draw",
                          "request": {"count": count}, "ok": True,
                          "cost": cost, "gains": gains,
                          "smallDrawCnt": {"before": r.get("beforeSmall"),
                                           "after": r.get("smallDrawCnt")},
                          "response": raw_obj})

        got = [iid for iid, need in DRAW_TARGETS.items() if gains.get(iid, 0) >= need]
        if got:
            done = True
            reason = "hit"
            names = "、".join(f"{DRAW_NAMES.get(i, i)}×{gains[i]}" for i in got)
            for iid in got:
                hits.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "item": iid, "name": DRAW_NAMES.get(iid, str(iid)),
                             "count": gains[iid], "draws": count})
            core.log(f"珍珠抽奖：抽中 {names}！停止抽奖（本次 {spent}/{budget} 珍珠）")
        else:
            core.log(f"珍珠抽奖：{'10连' if count == 10 else '单抽'}，"
                     f"获得 {_draw_label(gains)}（本次 {spent}/{budget}）")

        _write_draw_state({"active": True, "spent": spent, "budget": budget,
                           "drawn": drawn, "hits": hits[-50:], "stop_reason": reason,
                           "last_gains": gains, "last_error": last_err,
                           "smallDrawCnt": r.get("smallDrawCnt")})
        if done:
            break
        page.wait_for_timeout(600)

    if not done:
        if budget - spent < DRAW_COST:
            done = True
            reason = "budget"
            core.log(f"珍珠抽奖：预算 {budget} 珍珠已用完，抽奖结束")
    _write_draw_state({"active": not done, "spent": spent, "budget": budget,
                       "drawn": drawn, "hits": hits[-50:], "stop_reason": reason,
                       "last_gains": last_gains, "last_error": last_err})
    return {"ok": not last_err, "spent": spent, "budget": budget,
            "done": done, "drawn": drawn, "reason": reason, "error": last_err}


def poll_draw(page, budget: int) -> int:
    """处理控制台「珍珠抽奖」按钮：有新请求就开新会话，否则继续未完成的会话"""
    start = False
    try:
        if DRAW_REQUEST_FILE.exists():
            DRAW_REQUEST_FILE.unlink()
            start = True
    except OSError:
        pass
    st = read_draw_state()
    if not start and not st.get("active"):
        return 0
    r = draw_lottery(page, budget, start=start)
    return 1 if r.get("drawn") else 0

