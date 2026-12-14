"""功能模块 5：居民订单（绸缎单 / 建材单 / 普通居民单）。

对应游戏里的 orderFlowerCtrl：
  * orderSatin：绸缎订单
  * orderDecorate：建材订单
  * orderMap：普通居民单（6 个格位，键 1-6）
直接调用控制器接口交付，不依赖弹窗 UI：
  * 绸缎单 finishSatinOrder / 建材单 finishDecorateOrder
  * 普通居民单 finishOrder(boxId)
订单带 isVideo=1 表示要先看广告解锁：三种单都会调用游戏自带的分享/广告接口
（普通居民单 share 5 + 槽位 id，绸缎单 19、建材单 34）。浏览器/PC 端没有可用的
激励视频（loadVideo 永不回调），因此程序会把 SDK 的 loadVideo/playVideo 模拟成
播放成功，让游戏自己发服务端分享领取请求，由服务端直接完成订单；失败时再尝试
直接交付，并关闭订单/广告卡弹窗，30 分钟内不重复触发广告。

检查节奏：固定约 1 分钟一次；需看广告的订单会自动解锁（含 flowers 为空的
未解锁单），不再为广告单放慢检查。交付/看广告后会自动关闭订单相关弹窗。
"""

from __future__ import annotations

import json
import os
import random
import time
from datetime import datetime, timedelta
from pathlib import Path

import core

# 控制台「看广告得加成」按钮：写请求文件，由挂机下一轮执行
REQUEST_FILE = Path(__file__).resolve().parent / "resident_bonus.request"
# 广告加成剩余时间快照，供控制台展示
BONUS_STATE_FILE = Path(__file__).resolve().parent / "resident_bonus_state.json"
# 普通居民单看广告获得的元宝统计（今日/累计），供控制台展示
AD_STATE_FILE = Path(__file__).resolve().parent / "resident_ad_state.json"
# 今日各类型完成数量快照（普通/绸缎/建材/团体），供控制台「居民订单」卡片展示
COUNTS_STATE_FILE = Path(__file__).resolve().parent / "resident_state.json"

RESIDENT_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const c = G && G.orderFlowerCtrl;
  if (!c || !c.d) return { ok: false, reason: '居民订单控制器不可用' };
  const d = c.d;
  const now = Date.now();
  const bag = (fid) => { try { return G.usrCtrl.getItemNum(fid) || 0; } catch (e) { return 0; } };
  const parse = (items) => (items || []).map(x => ({ id: x[0], need: x[1], have: bag(x[0]) }));
  const cdOf = (v) => {
    if (!v) return 0;
    try { return v.getTime ? v.getTime() : new Date(v).getTime(); } catch (e) { return 0; }
  };
  const pack = (o) => {
    const flowers = parse(o && o.flowers);
    const cd = cdOf(o && o.cdTime);
    return {
      npcId: (o && o.npcId) || 0,
      flowers,
      isVideo: !!(o && o.isVideo),
      cdTime: cd,
      ready: !cd || cd <= now,
      enough: flowers.every(f => f.have >= f.need)
    };
  };
  const normal = [];
  const om = d.orderMap || {};
  Object.keys(om).forEach(k => {
    const o = om[k];
    if (!o) return;
    const item = pack(o);
    item.boxId = Number(k);       // finishOrder(boxId) 用的就是 orderMap 的键
    item.placeIdx = o.placeIdx;
    normal.push(item);
  });
  return { ok: true, satin: pack(d.orderSatin), decorate: pack(d.orderDecorate), normal };
}
"""

RESIDENT_SPECIAL_JS = """
(kind) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G.orderFlowerCtrl;
  W.__resident = { done: false, ok: false, err: null };
  const errText = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.code !== undefined) return 'code=' + e.code + ' param=' + JSON.stringify(e.param || null).slice(0, 80);
    try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
  };
  const ok = () => { W.__resident.done = true; W.__resident.ok = true; };
  const bad = (e) => { W.__resident.done = true; W.__resident.err = errText(e); };
  if (kind === 'satin') c.finishSatinOrder(ok, bad);
  else c.finishDecorateOrder(ok, bad);
  return { ok: true };
}
"""

RESIDENT_STATUS_JS = "() => document.getElementById('game-iframe').contentWindow.__resident || null"

# 普通居民单：orderFlowerCtrl.finishOrder(boxId, ok, bad)，boxId 为 orderMap 的键
RESIDENT_ORDER_JS = """
(boxId) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G.orderFlowerCtrl;
  W.__resident = { done: false, ok: false, err: null };
  const errText = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.code !== undefined) return 'code=' + e.code + ' param=' + JSON.stringify(e.param || null).slice(0, 80);
    try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
  };
  if (typeof c.finishOrder !== 'function') return { ok: false, reason: 'finishOrder 接口不存在' };
  c.finishOrder(
    Number(boxId),
    () => { W.__resident.done = true; W.__resident.ok = true; },
    (e) => { W.__resident.done = true; W.__resident.err = errText(e); }
  );
  return { ok: true };
}
"""

# 解锁「需看广告」的订单：调用游戏自带的分享/广告接口（与弹窗「看广告」按钮同一逻辑）。
# 游戏 OrderFlowerDlg._tap_btn_ad 的映射：
#   普通居民单（1-6）→ UT.share(5, {opType:1, id: 槽位})
#   绸缎单（7）      → UT.share(19, {opType:1})
#   建材单（8）      → UT.share(34, {opType:1})
RESIDENT_AD_JS = """
(args) => {
  const kind = args[0], boxId = args[1] || 0;
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  W.__residentAd = { done: false, ok: false, err: null };
  const shareId = kind === 'satin' ? 19 : kind === 'decorate' ? 34 : 5;
  const opt = kind === 'normal' ? { opType: 1, id: boxId } : { opType: 1 };
  const ok = () => { W.__residentAd.done = true; W.__residentAd.ok = true; };
  const bad = (e) => {
    W.__residentAd.done = true;
    W.__residentAd.err = e && (e.msg || e.message) ? String(e.msg || e.message) : '广告未完成';
  };
  try {
    G.UT.share(shareId, opt, ok, bad);
  } catch (e) {
    return { ok: false, reason: String(e) };
  }
  return { ok: true };
}
"""

RESIDENT_AD_STATUS_JS = "() => document.getElementById('game-iframe').contentWindow.__residentAd || null"

# 广告卡提示（AdCardCheckDlg）：点「继续观看」，让原始 share 流程继续
AD_CARD_CONTINUE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_AdCardCheckDlg') : null;
  if (!mod || !mod.activeInHierarchy) return { found: false, clicked: false };
  const p = (mod._components || []).map(c => c._proxy).find(Boolean);
  if (p && typeof p._tap_btn_ad === 'function') {
    try { p._tap_btn_ad(); return { found: true, clicked: true }; } catch (e) {}
  }
  return { found: true, clicked: false };
}
"""

# 浏览器/PC 端没有可用的激励视频：SDK 的 loadVideo 永远不回调，订单会一直卡在
# 「需看广告」。这里把 loadVideo/playVideo 模拟成播放成功，游戏随后会自己调用
# 服务端分享领取接口（tag=sharingOrderSatins / sharingOrderDecorate /
# sharingOrder<槽位>），由服务端直接把订单完成。同时标记「免广告卡」提示今天已
# 展示过，避免每日一次的购买弹窗打断解锁流程。
AD_SDK_MOCK_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const sdk = G && G.sdk;
  if (!sdk || typeof sdk.run !== 'function') return { ok: false, reason: 'SDK 不可用' };
  if (!W.__sdkRunOrig) W.__sdkRunOrig = sdk.run;
  if (!W.__sdkRunMockFn) {
    W.__sdkRunMockFn = function (name, opt, cb, ctx) {
      if (name === 'loadVideo' || name === 'playVideo') {
        setTimeout(function () { try { cb && cb(null, {}); } catch (e) {} }, 300);
        return;
      }
      return W.__sdkRunOrig.apply(this, arguments);
    };
  }
  // 页面/调试脚本可能把 sdk.run 还原过，这里每次都确保挂上模拟实现
  if (sdk.run !== W.__sdkRunMockFn) sdk.run = W.__sdkRunMockFn;
  try {
    G.gsStorage.set('adCardCheck', { day: W.mo.DATE.getTime(W.mo.DATE.today()) });
  } catch (e) {}
  return { ok: true };
}
"""

# 居民订单 → 加成 → 看广告免费获得 4 小时双倍金币：读 videoDoubleCtrl.d.eTime
BONUS_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G && W.G.videoDoubleCtrl;
  if (!c || !c.d) return { ok: false, reason: 'videoDoubleCtrl 不可用' };
  const e = c.d.eTime;
  let end = 0;
  if (e && typeof e.getTime === 'function') end = e.getTime();
  else if (typeof e === 'number') end = e;
  else if (typeof e === 'string') end = new Date(e).getTime() || 0;
  const now = Date.now();
  let exist = null;
  try { exist = c.isExist(); } catch (err) {}
  let canAd = null;
  try { canAd = W.G.UT.isCanAd(11); } catch (err) {}
  return { ok: true, active: exist !== false && end > now, canAd,
           remainSec: Math.max(0, Math.round((end - now) / 1000)), endTime: end };
}
"""

# 打开居民订单弹窗（已有打开的不重复 show）
BONUS_OPEN_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  if (!tray || !tray.node) return { ok: false, reason: '弹窗层不可用' };
  const mod = tray.node.getChildByName('module_OrderFlowerDlg');
  if (mod && mod.activeInHierarchy) return { ok: true, already: true };
  try { G.uiMgr.show('home/orderFlower/OrderFlowerDlg'); } catch (e) { return { ok: false, reason: String(e) }; }
  return { ok: true, already: false };
}
"""

# 点居民订单弹窗里的「加成」按钮，打开 AdditionDlg
BONUS_TAP_ADD_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_OrderFlowerDlg') : null;
  if (!mod || !mod.activeInHierarchy) return { ok: false, reason: '居民订单弹窗未打开' };
  const p = (mod._components || []).map(c => c._proxy).find(Boolean);
  if (!p || typeof p._tap_btn_add !== 'function') return { ok: false, reason: '找不到加成按钮' };
  try { p._tap_btn_add(); return { ok: true }; } catch (e) { return { ok: false, reason: String(e) }; }
}
"""

# 直接调分享接口领取双倍金币加成（分享 11），不打开居民订单/加成弹窗。
# 与加成弹窗里「看广告」按钮走的是同一个 UT.share(11)。
BONUS_SHARE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  W.__bonusShare = { done: false, ok: false, err: null };
  try {
    G.UT.share(11, { opType: 1 },
      () => { W.__bonusShare = { done: true, ok: true, err: null }; },
      (e) => { W.__bonusShare = { done: true, ok: false,
                                  err: (e && (e.msg || e.message)) || String(e) }; });
  } catch (e) { return { ok: false, reason: String(e) }; }
  return { ok: true };
}
"""

BONUS_SHARE_STATUS_JS = "() => document.getElementById('game-iframe').contentWindow.__bonusShare || null"

# 点加成弹窗里的「看广告」按钮：UT.share(11) 由服务端发放 4 小时双倍金币
BONUS_TAP_AD_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_AdditionDlg') : null;
  if (!mod || !mod.activeInHierarchy) return { ok: false, reason: '加成弹窗未打开' };
  const p = (mod._components || []).map(c => c._proxy).find(Boolean);
  if (!p || typeof p._tap_btn_ad !== 'function') return { ok: false, reason: '找不到看广告按钮' };
  try { p._tap_btn_ad(); return { ok: true }; } catch (e) { return { ok: false, reason: String(e) }; }
}
"""

# 当前打开的弹窗列表（只含激活节点），用于等待弹窗出现
RESIDENT_ACTIVE_DLGS_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  return tray && tray.node
    ? tray.node.children.filter(n => n.activeInHierarchy).map(n => n.name)
    : [];
}
"""

# 居民订单相关弹窗：交付后/广告失败后统一关掉，避免遮住主界面
RESIDENT_DLG_CLEAN_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  if (!tray || !tray.node) return { closed: [] };
  const names = ['OrderFlowerDlg', 'AdCardCheckDlg', 'OrderCustomerFinishDlg', 'AdditionDlg'];
  const closed = [];
  for (const name of names) {
    const mod = tray.node.getChildByName('module_' + name);
    if (!mod || !mod.activeInHierarchy) continue;
    const p = (mod._components || []).map(c => c._proxy).find(Boolean);
    let ok = false;
    if (p && typeof p.close === 'function') {
      try { p.close(); ok = true; } catch (e) {}
    }
    if (!ok) {
      try { G.uiMgr.close(name); ok = true; } catch (e) {}
    }
    if (ok) closed.push(name);
  }
  return { closed };
}
"""

# 检查间隔：需看广告的订单现在会自动解锁，不再放慢检查
_INTERVAL_NORMAL = 60.0
_next_at = 0.0

# 特殊订单失败后（如「操作频繁」）先冷处理 5 分钟，避免每轮重复请求
_SPECIAL_RETRY: dict[str, float] = {}
# 需看广告的订单只提示一次，避免每轮刷屏
_AD_SKIP_LOGGED: set[str] = set()
# 三类居民单各自的每日上限：key -> 次日零点时间戳，0 表示还没到上限
# 只有所有启用的类型都达到上限时，整个居民单模块才暂停到次日 00:00
_KIND_LABEL = {"satin": "绸缎单", "decorate": "建材单", "normal": "普通居民单"}
_DEFAULT_TYPES = ["satin", "decorate", "normal"]
_LIMIT_UNTIL: dict[str, float] = {}


def _next_midnight_ts() -> float:
    return (datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            + timedelta(days=1)).timestamp()


def _skip_ad(key: str, label: str) -> None:
    if key in _AD_SKIP_LOGGED:
        return
    _AD_SKIP_LOGGED.add(key)
    core.log(f"  {label} 跳过：需看广告")


# 广告解锁尝试：失败后 30 分钟内不再重复触发，避免反复弹广告
_AD_TRY: dict[str, float] = {}
_AD_RETRY_SEC = 1800.0
# 模拟广告回调通常 1 秒内返回，留 30 秒余量即可
_AD_WAIT_SEC = 30.0
# 游戏内 UT.share 有 1 秒并发保护，两次分享间隔太近会直接丢弃
_LAST_SHARE_AT = 0.0

# 元宝余额（道具 1）：用来统计普通居民单看广告得到的元宝
YB_JS = """
() => {
  try { return document.getElementById('game-iframe').contentWindow.G.usrCtrl.getItemNum(1) || 0; }
  catch (e) { return 0; }
}
"""


def read_ad_state() -> dict:
    try:
        data = json.loads(AD_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_ad_state(update: dict) -> None:
    data = read_ad_state()
    data.update(update)
    data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        tmp = AD_STATE_FILE.with_name(AD_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, AD_STATE_FILE)
    except OSError as e:
        core.log(f"居民单广告元宝：写状态失败：{e}")


def _record_ad_gain(page, before: int, label: str) -> None:
    """普通居民单广告完成后结算元宝：记录今日/累计数量"""
    yuanbao = int(page.evaluate(YB_JS) or 0)
    if yuanbao <= before:
        # 奖励到账可能比广告回调稍晚，再读一次
        page.wait_for_timeout(800)
        yuanbao = int(page.evaluate(YB_JS) or 0)
    gain = max(0, yuanbao - before)
    if gain <= 0:
        return
    prev = read_ad_state()
    today = time.strftime("%Y-%m-%d")
    same_day = prev.get("today_date") == today
    today_gain = (int(prev.get("today_gain") or 0) if same_day else 0) + gain
    total_gain = int(prev.get("total_gain") or 0) + gain
    claims = list(prev.get("claims") or [])
    claims.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "gain": gain, "kind": label})
    _write_ad_state({"today_date": today, "today_gain": today_gain,
                     "total_gain": total_gain, "last_gain": gain,
                     "claims": claims[-50:]})
    core.log(f"  {label} 看广告 +{gain} 元宝（今日 +{today_gain}）")


def _sig(o: dict):
    """订单指纹：npc / 是否需广告 / 花材需求，用来判断广告后订单是否已被完成替换"""
    if not o:
        return None
    return (o.get("npcId"), bool(o.get("isVideo")),
            tuple((f["id"], f["need"]) for f in (o.get("flowers") or [])))


def _try_ad(page, key: str, box_id=None):
    """让游戏完成「看广告解锁」流程。

    返回：
      True  → 广告流程成功，订单已由服务端完成
      False → 失败/超时（仍可尝试直接交付）
      None  → 冷却中，本次不发起
    """
    global _LAST_SHARE_AT
    now = time.time()
    ck = f"{key}:{box_id}" if key == "normal" and box_id else key
    if now < _AD_TRY.get(ck, 0.0):
        return None
    label = _KIND_LABEL.get(key, key)
    mock = page.evaluate(AD_SDK_MOCK_JS) or {}
    if not mock.get("ok"):
        core.log(f"  {label} 看广告跳过：{mock.get('reason') or '广告接口不可用'}")
        _AD_TRY[ck] = now + _AD_RETRY_SEC
        return False
    # 连续处理绸缎/建材/普通单时，保证两次分享间隔超过游戏内的 1 秒保护
    gap = 1.2 - (time.time() - _LAST_SHARE_AT)
    if gap > 0:
        page.wait_for_timeout(int(gap * 1000))
    _LAST_SHARE_AT = time.time()
    # 普通居民单广告可能同时发放元宝，记下领取前的余额
    yb_before = int(page.evaluate(YB_JS) or 0) if key == "normal" else 0
    r = page.evaluate(RESIDENT_AD_JS, [key, box_id or 0]) or {}
    if not r.get("ok"):
        core.log(f"  {label} 看广告失败：{r.get('reason') or '无法触发'}")
        _AD_TRY[ck] = now + _AD_RETRY_SEC
        return False
    core.log(f"  {label} 需看广告：已发起广告解锁，等待服务端确认…")
    core.ad_delay(page)              # 模拟真实广告时长
    end = time.time() + _AD_WAIT_SEC
    start = time.time()
    st = {}
    continue_clicked = False
    retried = False
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        st = page.evaluate(RESIDENT_AD_STATUS_JS) or {}
        if st.get("done"):
            break
        elapsed = time.time() - start
        if elapsed >= 1.2 and not continue_clicked:
            cont = page.evaluate(AD_CARD_CONTINUE_JS) or {}
            if cont.get("clicked"):
                continue_clicked = True
                core.log(f"  {label} 广告卡提示：已点击「继续观看」")
        # 广告始终没有回调（多为撞上 1 秒并发保护被丢弃）：补发一次
        if elapsed >= 2.4 and not retried:
            retried = True
            again = page.evaluate(RESIDENT_AD_JS, [key, box_id or 0]) or {}
            if again.get("ok"):
                core.log(f"  {label} 广告未回调，重新发起一次")
    if not st.get("done"):
        page.evaluate(RESIDENT_DLG_CLEAN_JS)
        core.log(f"  {label} 看广告超时（{int(_AD_WAIT_SEC)} 秒），已关闭广告/订单弹窗，稍后再试")
        _AD_TRY[ck] = time.time() + _AD_RETRY_SEC
        return False
    if not st.get("ok"):
        page.evaluate(RESIDENT_DLG_CLEAN_JS)
        core.log(f"  {label} 看广告未完成：{st.get('err') or '未知原因'}，已关闭广告弹窗")
        _AD_TRY[ck] = time.time() + _AD_RETRY_SEC
        return False
    core.log(f"  {label} 广告已完成")
    if key == "normal":
        _record_ad_gain(page, yb_before, label)
    return True


# 广告加成：失败后 10 分钟内不再自动重试，避免每轮反复弹窗
_BONUS_TRY_AT = 0.0
_BONUS_RETRY_SEC = 600.0


def _wait_dlg(page, name: str, timeout: float = 20.0) -> bool:
    """等弹窗真正出现（首次加载 prefab 可能要好几秒）"""
    end = time.time() + timeout
    while time.time() < end and not core.STOP:
        cur = page.evaluate(RESIDENT_ACTIVE_DLGS_JS) or []
        if f"module_{name}" in cur:
            return True
        page.wait_for_timeout(400)
    return False


def take_bonus_request() -> bool:
    """控制台点了「看广告得加成」：挂机下一轮读取并删除请求文件"""
    try:
        if not REQUEST_FILE.exists():
            return False
        if time.time() - REQUEST_FILE.stat().st_mtime > 600:
            REQUEST_FILE.unlink()
            return False
        REQUEST_FILE.unlink()
        return True
    except OSError as e:
        core.log(f"广告加成：读取手动请求失败：{e}")
        return False


def write_bonus_snapshot(page) -> dict:
    """把广告加成剩余时间写入 resident_bonus_state.json，供控制台展示"""
    st = page.evaluate(BONUS_STATE_JS) or {}
    data = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ok": bool(st.get("ok")),
        "active": bool(st.get("active")),
        "remainSec": int(st.get("remainSec") or 0),
        "endTime": int(st.get("endTime") or 0),
        "canAd": st.get("canAd"),
    }
    try:
        tmp = BONUS_STATE_FILE.with_name(BONUS_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, BONUS_STATE_FILE)
    except OSError as e:
        core.log(f"广告加成状态写入失败：{e}")
    return data


def watch_ad_bonus(page, reason: str = "") -> dict:
    """居民订单 → 加成 → 看广告，免费获得 4 小时双倍金币加成。

    花架收金币/上架、顾客订单处理前若加成无效会自动调用；控制台按钮也走这里。
    已有加成时不再重复观看（服务端不接受重复领取）。
    """
    global _BONUS_TRY_AT
    st = page.evaluate(BONUS_STATE_JS) or {}
    if not st.get("ok"):
        core.log(f"广告加成跳过：{st.get('reason') or '加成状态不可用'}")
        return {"ok": False, "reason": st.get("reason") or "加成状态不可用"}
    remain = int(st.get("remainSec") or 0)
    if st.get("active"):
        if reason == "手动":
            core.log(f"广告加成：已生效，剩余 {core.fmt_secs(remain)}，无需重复观看")
        write_bonus_snapshot(page)
        return {"ok": True, "cached": True, "remainSec": remain}
    now = time.time()
    if st.get("canAd") is False:
        if now >= _BONUS_TRY_AT:
            core.log("广告加成跳过：当前没有可用的激励视频")
            _BONUS_TRY_AT = now + _BONUS_RETRY_SEC
        return {"ok": False, "reason": "没有可用的激励视频"}
    if now < _BONUS_TRY_AT:
        return {"ok": False, "reason": "冷却中"}
    mock = page.evaluate(AD_SDK_MOCK_JS) or {}
    if not mock.get("ok"):
        core.log(f"广告加成跳过：{mock.get('reason') or '广告接口不可用'}")
        _BONUS_TRY_AT = now + _BONUS_RETRY_SEC
        return {"ok": False, "reason": mock.get("reason") or "广告接口不可用"}

    label = f"广告加成（{reason}）" if reason else "广告加成"

    # 1) 先直接调接口（UT.share 11），不弹居民订单/加成窗口
    before = int(st.get("endTime") or 0)
    r = page.evaluate(BONUS_SHARE_JS) or {}
    if r.get("ok"):
        core.ad_delay(page)          # 模拟真实广告时长
        cur = {}
        end = time.time() + 25
        while True:
            # 先读状态再判断停止：停止信号可能正好落在广告刚看完的时刻，
            # 此时服务端已经加成成功，不能因为 STOP 抢先退出就误判失败
            cur = page.evaluate(BONUS_STATE_JS) or {}
            if cur.get("active") and int(cur.get("endTime") or 0) > before:
                break
            if core.STOP or time.time() >= end:
                break
            a = page.evaluate(BONUS_SHARE_STATUS_JS) or {}
            if a.get("done") and not a.get("ok"):
                break
            page.wait_for_timeout(500)
        if cur.get("active") and int(cur.get("endTime") or 0) > before:
            page.evaluate(RESIDENT_DLG_CLEAN_JS)
            write_bonus_snapshot(page)
            remain = int(cur.get("remainSec") or 0)
            core.log(f"{label}：已获得双倍金币加成（接口直领），剩余 {core.fmt_secs(remain)}")
            return {"ok": True, "cached": False, "remainSec": remain}
        if core.STOP:
            core.log(f"{label}：收到停止信号，加成结果留待下轮确认（不记冷却）")
            return {"ok": False, "reason": "stopped"}
        a = page.evaluate(BONUS_SHARE_STATUS_JS) or {}
        core.log(f"{label}：接口直领未生效（{a.get('err') or '超时'}），回退弹窗流程")

    core.log(f"{label}：打开居民订单 → 加成 → 看广告领取双倍金币…")
    opened = page.evaluate(BONUS_OPEN_JS) or {}
    if not opened.get("ok"):
        core.log(f"{label}：打开居民订单失败：{opened.get('reason')}")
        _BONUS_TRY_AT = now + _BONUS_RETRY_SEC
        return {"ok": False, "reason": opened.get("reason") or "打开失败"}
    if not _wait_dlg(page, "OrderFlowerDlg", 30.0):
        page.evaluate(RESIDENT_DLG_CLEAN_JS)
        core.log(f"{label}：居民订单弹窗未出现")
        _BONUS_TRY_AT = now + _BONUS_RETRY_SEC
        return {"ok": False, "reason": "居民订单弹窗未出现"}

    r = page.evaluate(BONUS_TAP_ADD_JS) or {}
    if not r.get("ok"):
        page.evaluate(RESIDENT_DLG_CLEAN_JS)
        core.log(f"{label}：点击「加成」失败：{r.get('reason')}")
        _BONUS_TRY_AT = now + _BONUS_RETRY_SEC
        return {"ok": False, "reason": r.get("reason") or "点击加成失败"}
    # 首次加载 AdditionDlg 的 prefab 可能比较慢，留足 40 秒
    if not _wait_dlg(page, "AdditionDlg", 40.0):
        page.evaluate(RESIDENT_DLG_CLEAN_JS)
        page.wait_for_timeout(3000)
        page.evaluate(RESIDENT_DLG_CLEAN_JS)   # 超时后才出现的弹窗再清一次
        core.log(f"{label}：加成弹窗未出现")
        _BONUS_TRY_AT = now + _BONUS_RETRY_SEC
        return {"ok": False, "reason": "加成弹窗未出现"}

    before = int(st.get("endTime") or 0)
    r = page.evaluate(BONUS_TAP_AD_JS) or {}
    if not r.get("ok"):
        page.evaluate(RESIDENT_DLG_CLEAN_JS)
        core.log(f"{label}：点击看广告失败：{r.get('reason')}")
        _BONUS_TRY_AT = now + _BONUS_RETRY_SEC
        return {"ok": False, "reason": r.get("reason") or "点击广告失败"}

    core.ad_delay(page)              # 模拟真实广告时长
    cur = {}
    end = time.time() + 30
    while True:
        # 同上：先读状态再判断停止，避免广告刚看完就被 STOP 误判成失败
        cur = page.evaluate(BONUS_STATE_JS) or {}
        if cur.get("active") and int(cur.get("endTime") or 0) > before:
            break
        if core.STOP or time.time() >= end:
            break
        page.wait_for_timeout(500)
    page.evaluate(RESIDENT_DLG_CLEAN_JS)
    write_bonus_snapshot(page)
    if cur.get("active") and int(cur.get("endTime") or 0) > before:
        remain = int(cur.get("remainSec") or 0)
        core.log(f"{label}：已获得双倍金币加成，剩余 {core.fmt_secs(remain)}")
        return {"ok": True, "cached": False, "remainSec": remain}
    if core.STOP:
        core.log(f"{label}：收到停止信号，加成结果留待下轮确认（不记冷却）")
        return {"ok": False, "reason": "stopped"}
    core.log(f"{label}：看广告后加成未生效或超时")
    _BONUS_TRY_AT = time.time() + _BONUS_RETRY_SEC
    return {"ok": False, "reason": "加成未生效"}


def ensure_ad_bonus(page, reason: str = "", force: bool = True) -> dict:
    """确保广告加成（双倍金币）有效；无效时先看广告领取，返回最新状态。

    返回 dict：active 表示加成是否生效；未生效时额外带 reason，
    调用方可据此暂停业务（顾客订单/花艺售卖在加成恢复前不执行）。
    """
    st = page.evaluate(BONUS_STATE_JS) or {}
    if not st.get("ok"):
        return st
    if st.get("active"):
        return st
    if not force:
        st = dict(st)
        st["reason"] = st.get("reason") or "测试模式强制无效"
        return st
    res = watch_ad_bonus(page, reason=reason)
    st2 = page.evaluate(BONUS_STATE_JS) or {}
    if not st2.get("ok"):
        st2 = st
    st2 = dict(st2)
    if not st2.get("active"):
        st2["reason"] = res.get("reason") or "未知原因"
    return st2


def keep_bonus(page) -> dict:
    """每轮检查「加成（4 小时双倍金币）」剩余时间，到期后立刻看广告续上。

    生效期间只静默刷新控制台快照，不写日志；到期续期复用 watch_ad_bonus，
    失败后有 10 分钟重试冷却，避免每轮反复弹窗。
    """
    st = page.evaluate(BONUS_STATE_JS) or {}
    if not st.get("ok"):
        return {"ok": False, "reason": st.get("reason") or "加成状态不可用"}
    write_bonus_snapshot(page)
    if st.get("active"):
        return {"ok": True, "active": True, "remainSec": int(st.get("remainSec") or 0)}
    if st.get("canAd") is False:
        return {"ok": False, "reason": "没有可用的激励视频"}
    return watch_ad_bonus(page, reason="到期续期")


# 今日各类型完成数量：优先取营业报告（statisticsMgr）的当日数据，读不到时退回
# orderFlowerCtrl.tdyFinishOrderMap（1-6 普通、7 绸缎、8 建材）；团体单用 activeCnt。
# 同时读取绸缎/建材的每日上限（c_orderFlower.$dailyMax2 / $dailyMax3）
TDY_FINISH_JS = """
() => {
  try {
    const W = document.getElementById('game-iframe').contentWindow;
    const G = W.G;
    let normal = 0, satin = 0, decorate = 0;
    // 优先用营业报告（statisticsMgr）的当日数据，包含所有渠道完成的订单
    let fromReport = false;
    try {
      const mgr = G.statisticsMgr;
      if (mgr && mgr.mbMap) {
        const d0 = new Date(); d0.setHours(0, 0, 0, 0);
        const mb = mgr.mbMap[String(d0.getTime())];
        const d = mb && mb.$$data;
        if (d) {
          normal = Number(d.orderFlowerFinishNum || 0);
          satin = Number(d.orderSatinFinishNum || 0);
          decorate = Number(d.orderDecorateFinishNum || 0);
          fromReport = true;
        }
      }
    } catch (e) {}
    if (!fromReport) {
      const d = G.orderFlowerCtrl && G.orderFlowerCtrl.d;
      const m = (d && d.tdyFinishOrderMap) || {};
      const v = (k) => Number(m[k] || m[String(k)] || 0);
      normal = 0;
      for (let i = 1; i <= 6; i++) normal += v(i);
      satin = v(7);
      decorate = v(8);
    }
    let cfg = {};
    try { cfg = W.mo.D.getMCfg('c_orderFlower') || {}; } catch (e) {}
    const t = G.orderTeamCtrl && G.orderTeamCtrl.d;
    return {
      ok: true,
      normal: normal,
      satin: satin,
      decorate: decorate,
      team: t ? Number(t.activeCnt || 0) : 0,
      satinLimit: Number(cfg.$dailyMax2) || 120,
      decorateLimit: Number(cfg.$dailyMax3) || 120
    };
  } catch (e) { return { ok: false }; }
}
"""

# 居民团体单每日上限 2 次（服务端在 orderTeamCtrl.d.activeCnt 里累计当天次数）
TEAM_DAILY_MAX = 2
# 最近一次读到的今日完成数（主循环每轮刷新，居民订单模块直接复用）
_COUNTS: dict = {}


def today_finished(page) -> dict:
    """今日已完成的居民单数量（普通 / 绸缎 / 建材 / 团体），读不到时返回空字典"""
    try:
        st = page.evaluate(TDY_FINISH_JS) or {}
    except Exception:
        return {}
    return st if st.get("ok") else {}


def write_counts_snapshot(page, args=None) -> dict:
    """每轮把各类型今日完成数与上限写入 resident_state.json，供控制台展示"""
    global _COUNTS
    st = today_finished(page)
    if not st:
        return {}
    counts = {
        "normal": int(st.get("normal") or 0),
        "satin": int(st.get("satin") or 0),
        "decorate": int(st.get("decorate") or 0),
        "team": int(st.get("team") or 0),
    }
    limits = {
        "satin": int(st.get("satinLimit") or 120),
        "decorate": int(st.get("decorateLimit") or 120),
        "team": TEAM_DAILY_MAX,
    }
    data = {
        "date": time.strftime("%Y-%m-%d"),
        "counts": counts,
        "limits": limits,
        "paused": _day_paused(args, {"counts": counts, "limits": limits}),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _COUNTS = data
    try:
        tmp = COUNTS_STATE_FILE.with_name(COUNTS_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, COUNTS_STATE_FILE)
    except OSError as e:
        core.log(f"居民单：写完成数快照失败：{e}")
    return data


def last_counts() -> dict:
    """最近一次读到的今日完成数快照（主循环每轮刷新）"""
    return dict(_COUNTS)


_TOTAL_LIMIT_LOGGED_DAY = ""


def daily_total(counts: dict | None = None) -> int:
    """今日居民单（普通/绸缎/建材/团体）合计完成数"""
    c = (counts if counts is not None else last_counts()).get("counts") or {}
    return sum(int(c.get(k) or 0) for k in ("normal", "satin", "decorate", "team"))


def total_limit(args) -> int:
    """页面「订单上限」：居民单每日合计最多处理多少单"""
    return max(0, int(getattr(args, "resident_order_max", 0) or 0))


def total_limit_reached(args, counts: dict | None = None) -> bool:
    limit = total_limit(args)
    return bool(limit) and daily_total(counts) >= limit


def note_total_limit(limit: int) -> None:
    """达到每日合计上限时只提示一次"""
    global _TOTAL_LIMIT_LOGGED_DAY
    day = time.strftime("%Y-%m-%d")
    if _TOTAL_LIMIT_LOGGED_DAY == day:
        return
    _TOTAL_LIMIT_LOGGED_DAY = day
    core.log(f"居民单：今日已完成 {daily_total()} 单，达到上限 {limit}，暂停至次日 00:00")


def _day_paused(args, data: dict) -> bool:
    """居民单是否已达到当日全部上限。

    控制台据此把「居民订单」开关显示为关闭，次日零点自动恢复。
    这里按完成数快照判定（而非内存里的 _LIMIT_UNTIL），程序重启后也能正确显示。
    """
    if not args:
        return False
    if total_limit_reached(args, data):
        return True
    enabled = _enabled_types(args)
    if not enabled:
        return False
    counts = data.get("counts") or {}
    limits = data.get("limits") or {}
    for key in enabled:
        limit = int(limits.get(key) or 0)
        # 普通居民单没有游戏内每日上限，只能被页面「订单上限」限制
        if limit <= 0 or int(counts.get(key) or 0) < limit:
            return False
    # 居民团体单属于居民订单的一种：启用时也需要做满才算整体暂停
    if "team" in (getattr(args, "resident_types", None) or []):
        if int(counts.get("team") or 0) < int(limits.get("team") or TEAM_DAILY_MAX):
            return False
    return True


def reached_limit_kinds(args, counts: dict | None = None) -> list[str]:
    """按最近完成数快照，返回已启用且已达到每日上限的居民单类型。

    普通居民单没有游戏内每日上限，只能受页面「订单上限」约束，因此不参与判断。
    """
    data = counts if counts is not None else last_counts()
    c = data.get("counts") or {}
    lim = data.get("limits") or {}
    enabled = list(_enabled_types(args))
    # 团体单不在 _KIND_LABEL 中，需要单独补上
    if "team" in (getattr(args, "resident_types", None) or []):
        enabled.append("team")
    out = []
    for key in enabled:
        if key == "normal":
            continue
        limit = int(lim.get(key) or 0)
        if key == "team" and limit <= 0:
            limit = TEAM_DAILY_MAX
        if limit > 0 and int(c.get(key) or 0) >= limit:
            out.append(key)
    return out


def resident_wait(page, timeout: float = 6.0) -> dict:
    end = time.time() + timeout
    st = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(300)
        st = page.evaluate(RESIDENT_STATUS_JS) or {}
        if st.get("done"):
            break
    return st


def _brief(flowers: list[dict]) -> str:
    return "，".join(f"{f['id']}×{f['need']}(有{f['have']})" for f in flowers)


def _state_text(o: dict) -> str:
    if o.get("isVideo"):
        return "需看广告（跳过）"
    if not o["ready"]:
        return "冷却中"
    if not o["enough"]:
        return "花材不足"
    return "可交付"


def _enabled_types(args) -> list:
    """从配置/命令行取出启用的订单类型，保持 绸缎→建材→普通 的稳定顺序"""
    raw = getattr(args, "resident_types", None)
    if raw is None:
        raw = _DEFAULT_TYPES
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.split(",") if x.strip()]
    return [k for k in _KIND_LABEL if k in (raw or [])]


def _note_limit(key: str, kind: str, enabled: list) -> None:
    """某一类到达每日上限后，提示整体/局部暂停情况"""
    limited = [k for k in enabled if _LIMIT_UNTIL.get(k, 0.0) > time.time()]
    if len(limited) >= len(enabled):
        core.log(f"居民单：{'、'.join(_KIND_LABEL[k] for k in enabled)}今日次数均已达上限，"
                 f"暂停至次日 00:00")
    else:
        rest = [k for k in enabled if k not in limited]
        core.log(f"居民单：{kind}今日次数已达上限，暂停至次日 00:00，"
                 f"继续处理{'、'.join(_KIND_LABEL[k] for k in rest)}")


def _do_normal(page, items: list, budget: int) -> int:
    """交付普通居民单（orderMap 1-6）。需看广告的单会自动尝试解锁，单轮最多 budget 个"""
    done = 0
    for o in sorted(items, key=lambda x: x.get("boxId") or 0):
        if done >= budget or core.STOP:
            break
        if _LIMIT_UNTIL.get("normal", 0.0) > time.time():
            break
        box = o.get("boxId")
        if time.time() < _SPECIAL_RETRY.get(f"normal:{box}", 0):
            continue
        if o.get("isVideo"):
            # 普通居民单对应 share 5，id 传订单槽位 1-6；
            # 广告完成后服务端会直接把该槽位的订单完成并换新单
            sig_before = _sig(o)
            ad_res = _try_ad(page, "normal", box)
            st2 = page.evaluate(RESIDENT_STATE_JS) or {}
            fresh = [x for x in (st2.get("normal") or [])
                     if x.get("boxId") == box]
            o = fresh[0] if fresh else None
            if ad_res:
                if _sig(o) != sig_before:
                    done += 1
                    core.log(f"  普通居民单 广告已完成，订单已自动交付（订单 {box}）")
                    continue
                core.log(f"  普通居民单 广告完成但订单未变化，尝试直接交付（订单 {box}）")
            if not o or not o.get("flowers"):
                continue
            if o.get("isVideo"):
                if ad_res is False:
                    core.log(f"  普通居民单 广告未确认，尝试直接交付（订单 {box}）")
                elif ad_res is None:
                    core.log(f"  普通居民单 广告冷却中，尝试直接交付（订单 {box}）")
                else:
                    core.log(f"  普通居民单 广告已完成但订单仍标记需看广告，尝试直接交付（订单 {box}）")
            if ad_res is False:
                page.wait_for_timeout(2500)
        # 广告未解锁成功时 flowers 仍为空；普通空单也在这里跳过
        if not o or not o.get("flowers"):
            continue
        if not o.get("ready"):
            continue
        if not o.get("enough"):
            lack = "，".join(f"{f['id']} 需{f['need']}有{f['have']}"
                            for f in o["flowers"] if f["have"] < f["need"])
            core.log(f"  普通居民单 跳过：花材不足（{lack}）")
            continue
        r = page.evaluate(RESIDENT_ORDER_JS, box) or {}
        if not r.get("ok"):
            core.log(f"  普通居民单 跳过：{r.get('reason') or '接口不可用'}")
            continue
        res = resident_wait(page)
        core.note_rqst(bool(res.get("done")))
        if res.get("ok"):
            done += 1
            core.log(f"  普通居民单 交付成功（订单 {box}）")
        else:
            why = res.get("err") or "超时"
            core.log(f"  普通居民单 交付失败（订单 {box}）：{why}")
            if "今日完成订单次数已达上限" in why:
                _LIMIT_UNTIL["normal"] = _next_midnight_ts()
                break
            if "广告" in why or "解锁" in why or "视频" in why:
                _skip_ad("normal", "普通居民单")
                continue
            if "频繁" in why:
                _SPECIAL_RETRY[f"normal:{box}"] = time.time() + 300
        page.wait_for_timeout(int(random.uniform(8, 12) * 1000))
    return done


def do_orders(page, args) -> int:
    """交付启用的居民单类型（绸缎单 / 建材单 / 普通居民单）。

    每种类型各自有每日次数上限：一类到上限只暂停这一类，其它类型继续做；
    启用的类型全部到上限才整体暂停到次日 00:00。单轮交付数量由
    resident_order_max 限制，避免一次把花材用光。
    """
    global _next_at
    # 控制台「看广告得加成」按钮：不等轮询间隔，立刻执行
    if take_bonus_request():
        if args.dry_run:
            core.log("广告加成：dry-run 跳过执行")
        else:
            watch_ad_bonus(page, reason="手动")
    # 每轮刷新一次加成剩余时间，供控制台展示（不受检查间隔限制）
    try:
        write_bonus_snapshot(page)
    except Exception:
        pass
    # 今日完成数由主循环每轮刷新；这里拿不到时兜底读一次
    counts = last_counts()
    if not counts:
        try:
            counts = write_counts_snapshot(page, args)
        except Exception:
            counts = {}
    now = time.time()
    enabled = _enabled_types(args)
    if not enabled:
        return 0
    # 绸缎/建材今日完成数达到游戏上限（默认 120）时直接暂停，避免每轮无效请求
    if counts:
        limits = counts.get("limits") or {}
        done_map = counts.get("counts") or {}
        for key in enabled:
            if key not in ("satin", "decorate"):
                continue
            limit = int(limits.get(key) or 0)
            done = int(done_map.get(key) or 0)
            if limit > 0 and done >= limit and not _LIMIT_UNTIL.get(key):
                _LIMIT_UNTIL[key] = _next_midnight_ts()
                _note_limit(key, _KIND_LABEL[key], enabled)
    # 页面「订单上限」：今日居民单合计（普通/绸缎/建材/团体）达到后停止接单
    if total_limit_reached(args, counts):
        note_total_limit(total_limit(args))
        return 0
    if now < _next_at:
        return 0
    # 跨零点后按订单类型分别恢复
    for key in enabled:
        until = _LIMIT_UNTIL.get(key, 0.0)
        if until and now >= until:
            _LIMIT_UNTIL[key] = 0.0
            core.log(f"居民单：已跨零点，恢复处理{_KIND_LABEL[key]}")
    if all(_LIMIT_UNTIL.get(k, 0.0) > now for k in enabled):
        return 0

    st = page.evaluate(RESIDENT_STATE_JS)
    if not st.get("ok"):
        core.log(f"居民单跳过：{st.get('reason')}")
        _next_at = now + _INTERVAL_NORMAL
        return 0

    # 需看广告的订单现在会自动解锁，检查间隔固定 1 分钟即可
    _next_at = now + _INTERVAL_NORMAL

    order_max = max(1, int(getattr(args, "resident_order_max", 3) or 3))
    if args.dry_run:
        for key in enabled:
            kind = _KIND_LABEL[key]
            if _LIMIT_UNTIL.get(key, 0.0) > time.time():
                core.log(f"  [{kind}] 今日已达上限，跳过（其它类型继续）")
                continue
            if key == "normal":
                for o in st.get("normal") or []:
                    core.log(f"  [{kind}] 订单 {o.get('boxId')} npc={o.get('npcId')} "
                             + ("[需看广告，跳过] " if o.get("isVideo") else "")
                             + f"需要 {_brief(o.get('flowers') or [])} → {_state_text(o)}")
            else:
                o = st.get(key) or {}
                core.log(f"  [{kind}] npc={o.get('npcId')} "
                         + ("[需看广告，跳过] " if o.get("isVideo") else "")
                         + f"需要 {_brief(o.get('flowers') or [])} → {_state_text(o)}")
        return 0

    done = 0
    for key in enabled:
        if done >= order_max:
            break
        kind = _KIND_LABEL[key]
        if _LIMIT_UNTIL.get(key, 0.0) > time.time():
            continue          # 这一类今天已到上限，其它类型照常处理
        if key == "normal":
            done += _do_normal(page, st.get("normal") or [], order_max - done)
            continue
        o = st.get(key) or {}
        if not o or not o.get("flowers"):
            continue
        if time.time() < _SPECIAL_RETRY.get(key, 0):
            continue
        ad_res = None
        if o.get("isVideo"):
            # 浏览器端没有激励视频：模拟广告回调，让游戏自己发服务端领取请求完成订单
            sig_before = _sig(o)
            ad_res = _try_ad(page, key)
            st2 = page.evaluate(RESIDENT_STATE_JS) or {}
            if st2.get("ok"):
                o = st2.get(key) or {}
            if ad_res:
                if _sig(o) != sig_before:
                    done += 1
                    core.log(f"  {kind} 广告已完成，订单已自动交付")
                    continue
                core.log(f"  {kind} 广告完成但订单未变化，尝试直接交付")
            if not o or not o.get("flowers"):
                continue
            if o.get("isVideo"):
                if ad_res is False:
                    core.log(f"  {kind} 广告未确认，尝试直接交付（若服务端未解锁会返回错误）")
                elif ad_res is None:
                    core.log(f"  {kind} 广告冷却中，尝试直接交付（若服务端未解锁会返回错误）")
                else:
                    core.log(f"  {kind} 广告已完成但订单仍标记需看广告，尝试直接交付")
            if ad_res is False:
                page.wait_for_timeout(2500)
        if not o["ready"]:
            continue
        if not o["enough"]:
            lack = "，".join(f"{f['id']} 需{f['need']}有{f['have']}"
                            for f in o["flowers"] if f["have"] < f["need"])
            core.log(f"  {kind} 跳过：花材不足（{lack}）")
            continue
        page.evaluate(RESIDENT_SPECIAL_JS, key)
        res = resident_wait(page)
        core.note_rqst(bool(res.get("done")))
        if res.get("ok"):
            done += 1
            core.log(f"  {kind} 交付成功")
        else:
            why = res.get("err") or "超时"
            core.log(f"  {kind} 交付失败：{why}")
            if "今日完成订单次数已达上限" in why:
                _LIMIT_UNTIL[key] = _next_midnight_ts()
                _note_limit(key, kind, enabled)
                continue
            if "广告" in why or "解锁" in why or "视频" in why:
                _skip_ad(key, kind)
                continue
            if "频繁" in why:
                if ad_res is not None:
                    core.log(f"  {kind} 操作频繁，5 秒后重试交付")
                    page.wait_for_timeout(5000)
                    page.evaluate(RESIDENT_SPECIAL_JS, key)
                    res2 = resident_wait(page)
                    core.note_rqst(bool(res2.get("done")))
                    if res2.get("ok"):
                        done += 1
                        core.log(f"  {kind} 交付成功（重试）")
                        continue
                    core.log(f"  {kind} 重试仍失败：{res2.get('err') or '超时'}")
                _SPECIAL_RETRY[key] = time.time() + 300
        page.wait_for_timeout(int(random.uniform(10, 14) * 1000))

    if done:
        core.log(f"居民单完成 {done} 单")
    # 交付/看广告后可能留下订单弹窗或广告卡提示，统一关掉，避免挡住主界面
    closed = page.evaluate(RESIDENT_DLG_CLEAN_JS) or {}
    if closed.get("closed"):
        core.log(f"居民单：已关闭弹窗 {'、'.join(closed['closed'])}")
    return done
