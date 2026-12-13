"""我的商城：领取「免费元宝礼包」（看广告）

游戏里的入口：主界面右下角 → 商城 → 免费元宝礼包。
礼包配置 `c_shop_giftbag` id=1：每天 4 次、冷却 2 小时，奖励为若干元宝；
广告按钮实际调用 `UT.share(8, {opType:1, id:1})`（`c_share` id=8，
tag=sharingShopFreeDmd，hasVideo=1）。

浏览器端没有激励视频：这里把 SDK 的 loadVideo/playVideo 模拟成功，
游戏自己会带着登录态去服务端领取元宝，不需要点开商城界面。

控制台点「免费元宝礼包」写请求文件，挂机下一轮执行；结果写入
`shop_gift_state.json` 供页面展示。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import core

ROOT = Path(__file__).resolve().parent
REQUEST_FILE = ROOT / "shop_gift.request"
STATE_FILE = ROOT / "shop_gift_state.json"

SHOP_ID = 1      # c_shop_giftbag：免费元宝礼包
SHARE_ID = 8     # c_share：商城礼包看视频免费领元宝
CD_SEC = 7200    # 礼包冷却 2 小时（c_shop_giftbag.cd）
_refresh_at = 0.0  # 上次向服务端刷新礼包数据的时间（避免每轮都发请求）

READ_JS = """
(args) => {
  const shopId = args[0], force = !!args[1];
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const ctrl = G && G.shopGiftbagCtrl;
  if (!ctrl || typeof ctrl.getContentList !== 'function') {
    return { ok: false, reason: '商城礼包控制器不可用' };
  }

  const readInfo = () => {
    let list = [];
    try { list = ctrl.getContentList() || []; } catch (e) { return { ok: false, reason: String(e) }; }
    const it = list.find(x => Number(x.shopId) === Number(shopId));
    if (!it) return { ok: false, reason: '礼包里没有「免费元宝礼包」' };
    const t = it.shopTmp || {};
    return {
      ok: true,
      name: t.name || '免费元宝礼包',
      hasBuy: Number(it.hasBuy) || 0,
      buyLimit: Number(it.buyLimit) || 0,
      status: Number(it.status) || 0,
      shareId: Number(t.shareId) || 8,
      cd: Number(t.cd) || 0,
      items: t.items || [],
      yuanbao: (() => { try { return G.usrCtrl.getItemNum(1) || 0; } catch (e) { return 0; } })(),
    };
  };

  // 客户端会缓存礼包列表，跨天后可能仍是昨天的 x/4；需要时先向服务端拉一次最新数据
  if (force && typeof ctrl.enter === 'function') {
    return new Promise((resolve) => {
      let done = false;
      const fin = () => { if (!done) { done = true; resolve(); } };
      const timer = setTimeout(fin, 4000);
      try {
        const p = ctrl.enter(() => { clearTimeout(timer); fin(); },
                             () => { clearTimeout(timer); fin(); });
        if (p && typeof p.then === 'function') p.then(fin, fin);
      } catch (e) { clearTimeout(timer); fin(); }
    }).then(readInfo);
  }
  return readInfo();
}
"""

AD_JS = """
(args) => {
  const shareId = args[0], shopId = args[1];
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  W.__shopGift = { done: false, ok: false, err: null };
  const ok = () => { W.__shopGift = { done: true, ok: true, err: null }; };
  const bad = (e) => {
    W.__shopGift = { done: true, ok: false,
                     err: (e && (e.msg || e.message)) ? String(e.msg || e.message) : '广告未完成' };
  };
  try {
    G.UT.share(shareId, { opType: 1, id: shopId }, ok, bad);
  } catch (e) {
    return { ok: false, reason: '异常: ' + e.message };
  }
  return { ok: true };
}
"""

STATUS_JS = "() => document.getElementById('game-iframe').contentWindow.__shopGift || null"


def take_request() -> bool:
    """控制台点了「免费元宝礼包」：挂机下一轮读取并删除请求文件"""
    try:
        if not REQUEST_FILE.exists():
            return False
        if time.time() - REQUEST_FILE.stat().st_mtime > 600:
            REQUEST_FILE.unlink()
            return False
        REQUEST_FILE.unlink()
        return True
    except OSError as e:
        core.log(f"免费元宝礼包：读取请求失败：{e}")
        return False


def read_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(data: dict) -> None:
    # 合并写入：错误/冷却分支只更新部分字段，不能把今日/累计元宝统计冲掉
    merged = read_state()
    merged.update(data)
    merged["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        core.log(f"免费元宝礼包：写状态失败：{e}")


def _read(page, force: bool = False) -> dict:
    return page.evaluate(READ_JS, [SHOP_ID, bool(force)]) or {}


def poll_state(page) -> None:
    """每轮读一次礼包状态：手机端领取也能按元宝余额变化补记到今日/累计"""
    global _refresh_at
    today = time.strftime("%Y-%m-%d")
    prev = read_state()
    same_day = prev.get("today_date") == today
    # 跨天（或超过 10 分钟）先向服务端刷新一次，避免客户端缓存仍是昨天的 x/4
    force = (not same_day) or (time.time() - _refresh_at > 600)
    try:
        info = _read(page, force)
    except Exception:
        return
    if force:
        _refresh_at = time.time()
    if not info.get("ok"):
        return
    has_buy = int(info.get("hasBuy") or 0)
    limit = int(info.get("buyLimit") or 0)
    yuanbao = int(info.get("yuanbao") or 0)
    today_gain = int(prev.get("today_gain") or 0) if same_day else 0
    total_gain = int(prev.get("total_gain") or 0)
    prev_buy = int(prev.get("hasBuy") or 0) if same_day else 0
    prev_yb = int(prev.get("yuanbao") or 0)
    if same_day and has_buy > prev_buy:
        # 两次轮询之间新增的领取（多为手机端），用元宝余额差补记
        gain = max(0, yuanbao - prev_yb)
        if gain:
            today_gain += gain
            total_gain += gain
            claims = list(prev.get("claims") or [])
            claims.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "gain": gain,
                           "kind": "manual", "count": has_buy - prev_buy})
            _write_state({"today_date": today, "today_gain": today_gain,
                          "total_gain": total_gain, "last_gain": gain,
                          "claims": claims[-50:], "hasBuy": has_buy,
                          "buyLimit": limit, "yuanbao": yuanbao})
            core.log(f"免费元宝礼包：补记看广告元宝 +{gain}（今日 +{today_gain}）")
            return
    # 跨天时清零今日统计与本地冷却，礼包次数从 0 重新开始
    patch = {"hasBuy": has_buy, "buyLimit": limit, "yuanbao": yuanbao,
             "today_date": today, "today_gain": today_gain,
             "total_gain": total_gain}
    if not same_day:
        patch["last_ok_at"] = 0
    _write_state(patch)


def claim(page) -> dict:
    """领取一次免费元宝礼包（看广告）；返回结果字典"""
    info = _read(page, True)    # 手动领取前先拉一次服务端最新状态
    if not info.get("ok"):
        core.log(f"免费元宝礼包：{info.get('reason') or '读取礼包失败'}")
        _write_state({"ok": False, "last_error": info.get("reason") or "读取礼包失败"})
        return info
    has_buy, limit = int(info.get("hasBuy") or 0), int(info.get("buyLimit") or 0)
    if limit and has_buy >= limit:
        core.log(f"免费元宝礼包：今日已领满 {has_buy}/{limit}")
        _write_state({"ok": True, "name": info.get("name"), "hasBuy": has_buy,
                      "buyLimit": limit, "yuanbao": info.get("yuanbao")})
        return {"ok": True, "done": True, "hasBuy": has_buy, "buyLimit": limit}

    # 本地冷却：同一自然日内刚成功领过 2 小时内不再尝试；
    # 跨天后礼包次数重置，昨天的 last_ok_at 不再拦截今天的领取。
    today = time.strftime("%Y-%m-%d")
    last_ok = float(read_state().get("last_ok_at") or 0)
    last_ok_today = bool(last_ok) and time.strftime(
        "%Y-%m-%d", time.localtime(last_ok)) == today
    if last_ok_today and time.time() - last_ok < CD_SEC:
        remain = int(CD_SEC - (time.time() - last_ok))
        core.log(f"免费元宝礼包：冷却中，约 {max(1, remain // 60)} 分钟后可再领"
                 f"（若刚在手机端领过，以游戏为准）")
        return {"ok": True, "cooldown": remain}

    # 浏览器没有激励视频：把 SDK 的 loadVideo/playVideo 模拟成功
    try:
        from resident_orders import AD_SDK_MOCK_JS, AD_CARD_CONTINUE_JS
        mock = page.evaluate(AD_SDK_MOCK_JS) or {}
    except Exception as e:
        core.log(f"免费元宝礼包：广告接口不可用：{e!r}")
        return {"ok": False, "reason": "ad-unavailable"}
    if not mock.get("ok"):
        core.log(f"免费元宝礼包：广告接口不可用（{mock.get('reason') or '未知原因'}）")
        return {"ok": False, "reason": "ad-unavailable"}

    share_id = int(info.get("shareId") or SHARE_ID)
    before = int(info.get("yuanbao") or 0)
    core.log(f"免费元宝礼包：发起看广告领取（今日 {has_buy}/{limit or '?'}）…")
    res = page.evaluate(AD_JS, [share_id, SHOP_ID]) or {}
    if not res.get("ok"):
        msg = res.get("reason") or "无法触发广告"
        core.log(f"免费元宝礼包：领取失败：{msg}")
        _write_state({"ok": False, "last_error": msg, "hasBuy": has_buy,
                      "buyLimit": limit, "yuanbao": before})
        return {"ok": False, "error": msg}

    core.ad_delay(page)              # 模拟真实广告时长
    end = time.time() + 30
    start = time.time()
    st = {}
    continue_clicked = False
    retried = False
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        st = page.evaluate(STATUS_JS) or {}
        if st.get("done"):
            break
        elapsed = time.time() - start
        if elapsed >= 1.2 and not continue_clicked:
            cont = page.evaluate(AD_CARD_CONTINUE_JS) or {}
            if cont.get("clicked"):
                continue_clicked = True
                core.log("免费元宝礼包：广告卡提示已点「继续观看」")
        # 游戏内 UT.share 有 1 秒并发保护，没回调时补发一次
        if elapsed >= 2.4 and not retried:
            retried = True
            again = page.evaluate(AD_JS, [share_id, SHOP_ID]) or {}
            if again.get("ok"):
                core.log("免费元宝礼包：广告未回调，重新发起一次")

    if not st.get("done"):
        msg = "等待广告回包超时"
        core.log(f"免费元宝礼包：{msg}")
        _write_state({"ok": False, "last_error": msg, "hasBuy": has_buy,
                      "buyLimit": limit, "yuanbao": before})
        return {"ok": False, "error": msg}
    if not st.get("ok"):
        msg = st.get("err") or "广告未完成"
        core.log(f"免费元宝礼包：领取失败：{msg}")
        _write_state({"ok": False, "last_error": msg, "hasBuy": has_buy,
                      "buyLimit": limit, "yuanbao": before})
        return {"ok": False, "error": msg}

    core.note_rqst(True)
    after = _read(page)
    yb_after = int((after or {}).get("yuanbao") or page.evaluate(
        "() => document.getElementById('game-iframe').contentWindow.G.usrCtrl.getItemNum(1)") or 0)
    gain = max(0, yb_after - before)
    new_has = int((after or {}).get("hasBuy") or (has_buy + 1))
    new_limit = int((after or {}).get("buyLimit") or limit)
    core.log(f"免费元宝礼包：领取成功，元宝 +{gain}"
             f"（今日 {new_has}/{new_limit or '?'}）")
    # 累计看广告领到的元宝：按自然日统计今日 + 历史累计
    prev = read_state()
    today = time.strftime("%Y-%m-%d")
    same_day = prev.get("today_date") == today
    today_gain = (int(prev.get("today_gain") or 0) if same_day else 0) + gain
    total_gain = int(prev.get("total_gain") or 0) + gain
    claims = list(prev.get("claims") or [])
    claims.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "gain": gain})
    _write_state({"ok": True, "name": info.get("name"), "hasBuy": new_has,
                  "buyLimit": new_limit, "yuanbao": yb_after,
                  "last_gain": gain, "last_ok_at": time.time(),
                  "last_error": "", "today_date": today,
                  "today_gain": today_gain, "total_gain": total_gain,
                  "claims": claims[-50:]})
    return {"ok": True, "gain": gain, "hasBuy": new_has, "buyLimit": new_limit,
            "today_gain": today_gain, "total_gain": total_gain}
