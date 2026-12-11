"""功能模块 6：公会鲜花种植 —— 每 2 小时调用游戏接口「全部收获」。

不再进入公会场景、不再点击 UI 面板：直接调用游戏的地块控制器接口
`G.fmlLandCtrl.harvestAll()`（对应协议 `gs.fmlLand.harvestAll`），
避免「公会场景 / 鲜花种植面板打开超时」以及和其它场景抢占的问题。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import core

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "guild_state.json"

# 默认收获间隔 2 小时，可由配置 modules.guild.interval 覆盖
_last_run = 0.0

GUILD_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G, mo = W.mo;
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
  if (!mbReady) return { ok: true, mbReady: false, hasFml: false, lands: [] };

  let mature = 0, lands = [];
  try {
    const map = ctrl.getLandMap();
    for (const k in map) {
      const d = map[k];
      if (!d) continue;
      const lvl = d.lvl || 0;
      let stock = 0, cycle = 0;
      try {
        const c = mo.D.get('c_fmlLandLvl', lvl);
        stock = (c && c.stock) || 0;
        cycle = (c && c.time) || 0;
      } catch (e) {}
      let name = '';
      try {
        const it = mo.D.get('c_item', d.flwId);
        name = (it && it.name) || '';
      } catch (e) {}
      let nextAt = 0;
      try {
        nextAt = d.lastCalcTime ? new Date(d.lastCalcTime).getTime() + cycle * 1000 : 0;
      } catch (e) {}
      const m = d.matureFlwCnt || 0;
      mature += m;
      lands.push({
        id: Number(k),
        lvl,
        flwId: d.flwId || 0,
        name,
        mature: m,
        stock,
        cycle,
        nextAt
      });
    }
    lands.sort((a, b) => a.id - b.id);
  } catch (e) {}
  return { ok: true, mbReady: true, hasFml, mature, lands, landCount: lands.length };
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


def write_state(st: dict, interval_min: int) -> None:
    """把公会地块的等级/状态写入 guild_state.json，供控制台公会页签展示"""
    data = {
        "has_fml": bool(st.get("hasFml")),
        "mb_ready": bool(st.get("mbReady")),
        "mature": int(st.get("mature") or 0),
        "land_count": len(st.get("lands") or []),
        "interval_min": int(interval_min),
        "lands": st.get("lands") or [],
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        core.log(f"公会收获：写地块状态失败：{e}", mod="公会种植")


def do_guild(page, args) -> int:
    """公会鲜花种植：按配置的间隔直接调用「全部收获」接口（默认 2 小时）"""
    global _last_run
    now = time.time()
    interval = max(60, int(getattr(args, "guild_interval", 120) or 120) * 60)

    # 每轮都读取一次地块状态（纯本地对象，不发请求），控制台才能实时展示等级与工作状态
    st = page.evaluate(GUILD_STATE_JS) or {}
    if st.get("ok"):
        write_state(st, int(getattr(args, "guild_interval", 120) or 120))

    if now - _last_run < interval:
        return 0
    if not st.get("ok"):
        core.log(f"公会收获跳过：{st.get('reason')}")
        return 0
    if not st.get("mbReady"):
        return 0          # 公会数据还没同步，下轮再看（不进入冷却）
    if not st.get("hasFml"):
        _last_run = now
        core.log("公会收获跳过：未加入公会", mod="公会种植")
        return 0

    land_count = len(st.get("lands") or [])
    if st.get("mature", 0) <= 0:
        _last_run = now
        core.log(f"  [公会] 鲜花种植：{land_count} 块地暂无可收获", mod="公会种植")
        return 0

    if args.dry_run:
        core.log(f"  [公会] 鲜花种植：{land_count} 块地，成熟 {st['mature']} 株待收获",
                 mod="公会种植")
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
