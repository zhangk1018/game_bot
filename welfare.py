"""功能模块 9：福利宝箱 —— 主界面「福利」里的宝箱，只允许手动领取。

宝箱规则（游戏 c_benefitBox）：每 1 小时恢复 1 次，最多存 8 次（$boxCd=3600、
$boxMax=8）。脚本直接读 `G.benefitBoxCtrl.getBenefitBoxInfo()` 里可领次数，
再调 `draw()`（gs.benefitBox.draw）领取；不打开任何界面，也就不会挡屏。

挂机本身**不会自动领取**：控制台点「抽奖」→ 写请求文件 → 挂机下一轮领一次
（把当前攒下的次数一次领完），同时把 x/8 与下次恢复倒计时写进
welfare_state.json 供控制台展示。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import core

ROOT = Path(__file__).resolve().parent
REQUEST_FILE = ROOT / "welfare_draw.request"
STATE_FILE = ROOT / "welfare_state.json"
# 宝箱上限 8 次，避免异常情况下无限循环
BOX_MAX_PER_ROUND = 8

BOX_INFO_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  const c = G && G.benefitBoxCtrl;
  if (!c) return { ok: false };
  const cfg = (W.mo && W.mo.D && W.mo.D.getMCfg('c_benefitBox')) || {};
  const max = Number(cfg.$boxMax || 8);
  const cd = Number(cfg.$boxCd || 3600);
  const info = c.getBenefitBoxInfo();
  const cnt = Number(info.drawCnt || 0);
  let nextSec = 0;
  if (cnt < max) {
    const elapsed = (Date.now() - Date.parse(info.resetCntTime)) / 1000;
    nextSec = Math.max(0, Math.ceil(cd - elapsed));
  }
  return { ok: true, drawCnt: cnt, max, nextSec, resetCntTime: info.resetCntTime };
}
"""

BOX_DRAW_JS = """
() => new Promise((resolve) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G && W.G.benefitBoxCtrl;
  if (!c) { resolve({ ok: false, reason: 'benefitBoxCtrl 未就绪' }); return; }
  let settled = false;
  const done = (r) => { if (!settled) { settled = true; resolve(r); } };
  try {
    c.draw(function (r) {
      let cnt = null;
      try { cnt = r.benefitBoxTot.benefitBox.drawCnt; } catch (e) {}
      done({ ok: true, drawCnt: cnt === undefined ? null : Number(cnt) });
    }, function (e) {
      done({ ok: false, reason: String((e && (e.msg || e.code)) || e) });
    });
  } catch (e) {
    done({ ok: false, reason: String(e) });
  }
});
"""


def take_request() -> bool:
    """控制台点了「抽奖」：挂机下一轮读取并删除请求文件"""
    try:
        if not REQUEST_FILE.exists():
            return False
        if time.time() - REQUEST_FILE.stat().st_mtime > 600:
            REQUEST_FILE.unlink()
            return False
        REQUEST_FILE.unlink()
        return True
    except OSError as e:
        core.log(f"福利宝箱：读取请求失败：{e}")
        return False


def read_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(data: dict) -> None:
    merged = read_state()
    merged.update(data)
    merged["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        core.log(f"福利宝箱：写状态失败：{e}")


def box_info(page) -> dict:
    try:
        return page.evaluate(BOX_INFO_JS) or {}
    except Exception:
        return {}


def poll_state(page) -> dict:
    """每轮写一次宝箱状态（可领次数 + 下次恢复时间），供控制台倒计时"""
    st = box_info(page)
    if not st.get("ok"):
        return {}
    now = int(time.time())
    next_cd = int(st.get("nextSec") or 0)
    _write_state({
        "ok": True,
        "drawCnt": int(st.get("drawCnt") or 0),
        "max": int(st.get("max") or 8),
        "next_cd": next_cd,
        "next_at": now + next_cd if next_cd else 0,
    })
    return st


def do_box(page) -> int:
    """手动抽奖：把当前攒的次数一次领完；返回领取次数"""
    st = box_info(page)
    if not st.get("ok"):
        core.log("福利宝箱：游戏未就绪，稍后重试")
        return 0
    left = int(st.get("drawCnt") or 0)
    if left <= 0:
        core.log(f"福利宝箱：暂无可领次数（0/{int(st.get('max') or 8)}）")
        poll_state(page)
        return 0
    claimed = 0
    for _ in range(min(left, BOX_MAX_PER_ROUND)):
        if core.STOP:
            break
        try:
            r = page.evaluate(BOX_DRAW_JS) or {}
        except Exception as e:
            core.log(f"福利宝箱领取异常：{e!r}")
            _write_state({"last_error": repr(e)})
            break
        if not r.get("ok"):
            core.log(f"福利宝箱领取失败：{r.get('reason')}")
            _write_state({"last_error": str(r.get("reason"))})
            core.note_rqst(False)
            break
        core.note_rqst(True)
        claimed += 1
        page.wait_for_timeout(300)
    st2 = poll_state(page)
    left2 = int(st2.get("drawCnt") or 0) if st2 else max(0, left - claimed)
    if claimed:
        core.log(f"福利宝箱：领取 {claimed} 次（剩余 {left2}/{int(st2.get('max') or 8)}）")
        _write_state({"last_error": ""})
    return claimed
