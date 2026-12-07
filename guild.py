"""功能模块 6：公会鲜花种植 —— 每 2 小时调用游戏接口「全部收获」。

不再进入公会场景、不再点击 UI 面板：直接调用游戏的地块控制器接口
`G.fmlLandCtrl.harvestAll()`（对应协议 `gs.fmlLand.harvestAll`），
避免「公会场景 / 鲜花种植面板打开超时」以及和其它场景抢占的问题。
"""

from __future__ import annotations

import time

import core

# 默认收获间隔 2 小时，可由配置 modules.guild.interval 覆盖
_last_run = 0.0

GUILD_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  if (!G) return { ok: false, reason: '游戏未就绪' };
  const ctrl = G.fmlLandCtrl;
  if (!ctrl || typeof ctrl.harvestAll !== 'function') {
    return { ok: false, reason: '公会地块接口未就绪' };
  }
  // hasFml() = !!this.d.fid；d 还没同步时不能当成「未加入公会」，否则会误冷却 2 小时
  let mbReady = false, hasFml = false;
  try {
    mbReady = !!G.fmlMbCtrl.d;
    hasFml = !!G.fmlMbCtrl.hasFml();
  } catch (e) {}
  if (!mbReady) return { ok: true, mbReady: false, hasFml: false };

  let mature = 0, lands = 0;
  try {
    const map = ctrl.getLandMap();
    for (const k in map) {
      const d = map[k];
      if (!d) continue;
      lands++;
      mature += d.matureFlwCnt || 0;
    }
  } catch (e) {}
  return { ok: true, mbReady: true, hasFml, mature, lands };
}
"""

GUILD_HARVEST_JS = """
async () => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const ctrl = G && G.fmlLandCtrl;
  if (!ctrl || typeof ctrl.harvestAll !== 'function') {
    return { ok: false, reason: '公会地块接口未就绪' };
  }
  if (!(G.fmlMbCtrl && G.fmlMbCtrl.hasFml())) return { ok: true, hasFml: false };

  const count = () => {
    let tot = 0;
    try {
      const map = ctrl.getLandMap();
      for (const k in map) tot += ((map[k] && map[k].matureFlwCnt) || 0);
    } catch (e) {}
    return tot;
  };

  const before = count();
  if (before <= 0) return { ok: true, before: 0, after: 0, lands: 0 };

  // harvestAll(cb, errCb) → gs.fmlLand.harvestAll；回调 $ext.il 是本次收获的地块 id
  const res = await new Promise((resolve) => {
    let settled = false;
    const timer = setTimeout(() => {
      if (!settled) { settled = true; resolve({ timeout: true }); }
    }, 15000);
    try {
      ctrl.harvestAll((resp) => {
        if (settled) return;
        settled = true; clearTimeout(timer);
        let lands = 0;
        try { lands = ((resp && resp.$ext && resp.$ext.il) || []).length; } catch (e) {}
        resolve({ ok: true, lands });
      }, (err) => {
        if (settled) return;
        settled = true; clearTimeout(timer);
        resolve({ ok: false, reason: '服务端拒绝',
                  err: String((err && (err.code || err.msg || err)) || err || '') });
      });
    } catch (e) {
      if (!settled) { settled = true; clearTimeout(timer); resolve({ ok: false, reason: String(e) }); }
    }
  });

  await new Promise(r => setTimeout(r, 1200));   // 等服务端把地块数量推下来
  return { ok: true, before, after: count(), ...res };
}
"""


def do_guild(page, args) -> int:
    """公会鲜花种植：按配置的间隔直接调用「全部收获」接口（默认 2 小时）"""
    global _last_run
    now = time.time()
    interval = max(60, int(getattr(args, "guild_interval", 120) or 120) * 60)
    if now - _last_run < interval:
        return 0

    st = page.evaluate(GUILD_STATE_JS) or {}
    if not st.get("ok"):
        core.log(f"公会收获跳过：{st.get('reason')}")
        return 0
    if not st.get("mbReady"):
        return 0          # 公会数据还没同步，下轮再看（不进入冷却）
    if not st.get("hasFml"):
        _last_run = now
        core.log("公会收获跳过：未加入公会")
        return 0

    if st.get("mature", 0) <= 0:
        _last_run = now
        core.log(f"  [公会] 鲜花种植：{st.get('lands', 0)} 块地暂无可收获")
        return 0

    if args.dry_run:
        core.log(f"  [公会] 鲜花种植：{st.get('lands', 0)} 块地，成熟 {st['mature']} 株待收获")
        return 0

    res = page.evaluate(GUILD_HARVEST_JS) or {}
    core.note_rqst(bool(res.get("ok")))
    if not res.get("ok"):
        core.log(f"公会鲜花收获失败：{res.get('reason')}")
        return 0

    got = max(0, (res.get("before") or 0) - (res.get("after") or 0))
    if got or res.get("lands"):
        core.log(f"公会鲜花收获：{got} 株（{res.get('lands', 0)} 块地）")
        _last_run = time.time()
        return 1
    # 服务端没返回收获地块：不进入冷却，下一轮再查一次
    core.log("公会鲜花收获：无变化（可能已被收取或数据未同步）")
    return 0
