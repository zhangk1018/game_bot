"""功能模块 7：每日广告弹窗 —— 勾选「今日不再提示」后关闭。

零点 / 每日首次进入游戏时会弹出热卖类广告框（module_ActHotSalePopDlg 等），
框底部有「今日不再提示」勾选框。勾选后关闭，游戏会把它记进
timeStorage 的 hotSalePop_<uid>，之后不再弹。

另外负责检测「您的账号已在其他设备登录！」这类顶号提示框
（在 infoScene 层，不在游戏的 tray_dlg 里）。检测到顶号后主循环会直接重启
浏览器，不再尝试页面恢复。
"""

from __future__ import annotations

import core

# 顶号提示：文案里带「其他设备登录」，点头「确定」即可
KICK_DLG_JS = """
() => {
  const f = document.getElementById('game-iframe');
  const W = f && f.contentWindow;
  const cc = W && W.cc;
  // 游戏还在预加载时 cc 不存在：直接返回未就绪，不能每轮抛异常，
  // 否则主循环连续 3 次异常会触发整页重载，把游戏包加载打断（启动慢/死循环的根因）
  if (!cc) return { ok: false, reason: 'cc 未就绪' };
  const root = cc.director && cc.director.getScene();
  if (!root) return { ok: false, reason: '场景未就绪' };

  const mods = [];
  const walk = (n, d) => {
    if (!n || d > 16) return;
    if (/^module_ConfirmDlg/.test(n.name) && n.activeInHierarchy) mods.push(n);
    try { n.children.forEach(c => walk(c, d + 1)); } catch (e) {}
  };
  walk(root, 0);
  if (!mods.length) return { ok: true, hit: false };

  for (const mod of mods) {
    let text = '';
    const read = (n, d) => {
      if (!n || d > 10) return;
      for (const c of (n._components || [])) {
        try { if (c.string && typeof c.string === 'string') text += c.string; } catch (e) {}
      }
      try { n.children.forEach(c => read(c, d + 1)); } catch (e) {}
    };
    read(mod, 0);
    if (text.indexOf('其他设备') < 0) continue;

    const comp = (mod._components || []).find(c => c._proxy);
    const p = comp && comp._proxy;
    let clicked = false;
    try {
      if (p && typeof p._tap_btn_confirm === 'function') { p._tap_btn_confirm(); clicked = true; }
      else if (p && typeof p.close === 'function') { p.close(); clicked = true; }
    } catch (e) {}
    return { ok: true, hit: true, clicked, text: text.replace(/<[^>]+>/g, '').slice(0, 60) };
  }
  return { ok: true, hit: false };
}
"""

# 顶号弹窗只在出现/消失时各提示一次，避免每轮刷屏
_kick_active = False

# 零点后的「每日祈愿」窗口：先点「祈愿」，再关闭窗口
# 弹窗按 children 顺序叠放，排在前面的会被后面的盖住
WISH_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G && G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  if (!tray || !tray.node) return { ok: true, list: [] };
  const kids = Array.from(tray.node.children);
  const list = [];
  kids.forEach((c, idx) => {
    if (!/^module_SignDailyDlg/.test(c.name) || !c.activeInHierarchy) return;
    let sign = false;
    const walk = (n, d) => {
      if (!n || d > 10) return;
      if (n.name === 'btn_sign' && n.activeInHierarchy) sign = true;
      try { n.children.forEach(x => walk(x, d + 1)); } catch (e) {}
    };
    walk(c, 0);
    const above = kids.slice(idx + 1)
      .filter(x => x.activeInHierarchy)
      .map(x => x.name.replace(/^module_/, ''));
    list.push({ name: c.name.replace(/^module_/, ''), sign, above });
  });
  return { ok: true, list };
}
"""

# 取指定弹窗里某个按钮的屏幕坐标（CSS 像素）
WISH_POS_JS = """
(args) => {
  const modName = args[0], btnName = args[1];
  const f = document.getElementById('game-iframe');
  const W = f.contentWindow, cc = W.cc, G = W.G;
  const tray = G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_' + modName) : null;
  if (!mod || !mod.activeInHierarchy) return { ok: false, reason: '弹窗未打开' };
  let hit = null;
  const walk = (n, d) => {
    if (!n || d > 10 || hit) return;
    if (n.name === btnName && n.activeInHierarchy) { hit = n; return; }
    try { n.children.forEach(c => walk(c, d + 1)); } catch (e) {}
  };
  walk(mod, 0);
  if (!hit) return { ok: false, reason: '找不到按钮 ' + btnName };
  const ut = hit.getComponent(cc.UITransform);
  const box = ut.getBoundingBoxToWorld();
  const cx = box.x + box.width / 2, cy = box.y + box.height / 2;
  // 世界坐标 → 可见区域内的比例 → iframe 实际显示区域（页面 CSS 像素）。
  // 注意：cc.game.canvas 是 Cocos 的包装对象，没有 getBoundingClientRect；
  // 且 iframe 可能被整体缩放（rect 尺寸 ≠ offset 尺寸），必须按比例换算
  const vs = cc.view.getVisibleSize();
  const fx = vs.width ? cx / vs.width : 0;
  const fy = vs.height ? (vs.height - cy) / vs.height : 0;
  const ifr = f.getBoundingClientRect();
  const cvs = W.document && W.document.querySelector ? W.document.querySelector('canvas') : null;
  const cr = (cvs && typeof cvs.getBoundingClientRect === 'function') ? cvs.getBoundingClientRect() : null;
  const iw = W.innerWidth || (cr ? cr.width : ifr.width);
  const ih = W.innerHeight || (cr ? cr.height : ifr.height);
  const sx = iw ? ifr.width / iw : 1;
  const sy = ih ? ifr.height / ih : 1;
  const x = ifr.left + ((cr ? cr.left : 0) + fx * (cr ? cr.width : iw)) * sx;
  const y = ifr.top + ((cr ? cr.top : 0) + fy * (cr ? cr.height : ih)) * sy;
  return { ok: true, x, y };
}
"""

# 调弹窗自身的 close() 关窗（不受叠放层级影响）
WISH_CLOSE_JS = """
(name) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_' + name) : null;
  if (!mod || !mod.activeInHierarchy) return { ok: false, reason: '弹窗未打开' };
  const comp = (mod._components || []).find(c => c._proxy);
  const p = comp && comp._proxy;
  if (!p || typeof p.close !== 'function') return { ok: false, reason: '无 close 方法' };
  try { p.close(); return { ok: true }; } catch (e) { return { ok: false, reason: String(e) }; }
}
"""

# 祈愿被遮挡时只提示一次
_wish_blocked_logged = set()


def _tap_in_dlg(page, mod_name: str, btn: str) -> bool:
    pos = page.evaluate(WISH_POS_JS, [mod_name, btn])
    if not pos.get("ok"):
        return False
    core.touch_tap(page, pos["x"], pos["y"])
    return True


def do_close_wish(page) -> int:
    """每日祈愿窗口：点「祈愿」，再关闭窗口"""
    global _wish_blocked_logged
    st = page.evaluate(WISH_STATE_JS)
    if not st.get("ok"):
        return 0

    acted = 0
    keep = set()
    for d in st.get("list") or []:
        name = d.get("name")
        if d.get("sign"):
            if d.get("above"):
                # 上面还有别的弹窗，点了会打偏；留到下一轮
                if name not in _wish_blocked_logged:
                    _wish_blocked_logged.add(name)
                    core.log(f"祈愿：被 {'、'.join(d['above'])} 遮挡，下轮再点")
                keep.add(name)
                continue
            if _tap_in_dlg(page, name, "btn_sign"):
                acted += 1
                core.log(f"祈愿：已点击「祈愿」（{name}）")
                page.wait_for_timeout(1200)
        res = page.evaluate(WISH_CLOSE_JS, name)
        if res.get("ok"):
            acted += 1
            core.log(f"祈愿：已关闭窗口（{name}）")
            page.wait_for_timeout(600)
        else:
            core.log(f"祈愿：关闭失败（{res.get('reason')}）")
    _wish_blocked_logged &= keep
    return acted


AD_POPUP_JS = """
async () => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G, cc = W.cc;
  if (!G || !cc) return { ok: false, reason: '游戏未就绪' };
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  if (!tray || !tray.node) return { ok: true, closed: [] };

  const closed = [];
  for (const mod of Array.from(tray.node.children)) {
    if (!mod || !mod.activeInHierarchy) continue;

    // 找「不再提示」勾选框
    let chk = null;
    const walk = (n, d) => {
      if (!n || d > 10 || chk) return;
      if (/noAgain/i.test(n.name)) { chk = n; return; }
      try { n.children.forEach(c => walk(c, d + 1)); } catch (e) {}
    };
    walk(mod, 0);
    if (!chk) continue;

    const comp = (mod._components || []).find(c => c._proxy);
    const p = comp && comp._proxy;
    if (!p) continue;

    const name = mod.name;
    let before = null;
    try { before = p.d ? p.d.$$noAgain : null; } catch (e) {}

    // 勾选「今日不再提示」：写入弹窗数据，关窗时游戏自己会持久化
    try { if (p.d) p.setDataOnly({ $$noAgain: 1 }); } catch (e) {}
    // 顺带把勾选图标点亮，视觉上确实是「已选中」
    const mark = (n, d) => {
      if (!n || d > 4) return;
      if (/ico_common_dh|checkmark|^check$/i.test(n.name)) { try { n.active = true; } catch (e) {} return; }
      try { n.children.forEach(c => mark(c, d + 1)); } catch (e) {}
    };
    mark(chk, 0);

    let ok = false;
    try {
      if (typeof p.close === 'function') { p.close(); ok = true; }
    } catch (e) {}
    if (!ok) {
      try { G.uiMgr.close(name.replace(/^module_/, '')); ok = true; } catch (e) {}
    }
    closed.push({ name: name.replace(/^module_/, ''), ok, before });
  }

  if (closed.length) await new Promise(r => setTimeout(r, 1500));
  return { ok: true, closed };
}
"""


# 活动/公告/广告加成类弹窗：没有「不再提示」勾选框，但会排队连开并把首页底栏顶出画面，
# 直接关掉。AdditionDlg 是「广告特权/未解锁加成」弹窗，带遮罩，长时间不关会挡住主界面。
NOTICE_POPUPS_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G && G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  if (!tray || !tray.node) return { closed: [] };
  const re = /^module_(ActNotice|ActHotSale|AppNotice|CommonNotice|AdditionDlg)/i;
  const closed = [];
  for (const mod of Array.from(tray.node.children)) {
    if (!mod || !mod.activeInHierarchy) continue;
    if (!re.test(mod.name)) continue;
    const comp = (mod._components || []).find(c => c._proxy);
    const p = comp && comp._proxy;
    let ok = false;
    if (p && typeof p.close === 'function') {
      try { p.close(); ok = true; } catch (e) {}
    }
    if (!ok) {
      try { G.uiMgr.close(mod.name.replace(/^module_/, '')); ok = true; } catch (e) {}
    }
    if (ok) closed.push(mod.name.replace(/^module_/, ''));
  }
  return { closed };
}
"""


def do_close_ads(page, args) -> int:
    """把弹出的每日广告框勾选「今日不再提示」并关闭；活动公告可单独关闭。

    活动/公告类弹窗常常排队连开（ActNoticeUnionDlg → ActNoticeRealUnionDlg → …），
    它们会把首页底栏顶出画面，导致公会/顾客单点不到，所以这里一次把队列清空。
    args.ads_daily / args.ads_notice 控制两类弹窗是否处理。
    """
    acted = 0
    idle = 0
    daily = getattr(args, "ads_daily", True)
    notice = getattr(args, "ads_notice", True)
    for _ in range(6):
        res = page.evaluate(AD_POPUP_JS) if daily else {"ok": True, "closed": []}
        if not res.get("ok"):
            core.log(f"广告框处理跳过：{res.get('reason')}")
            break
        closed = res.get("closed") or []
        for c in closed:
            if c.get("ok"):
                acted += 1
                core.log(f"广告弹窗：已勾选「今日不再提示」并关闭 {c['name']}")
            else:
                core.log(f"广告弹窗：{c['name']} 关闭失败")

        extra = (page.evaluate(NOTICE_POPUPS_JS) or {}) if notice else {}
        for name in extra.get("closed") or []:
            acted += 1
            core.log(f"广告/活动弹窗：已关闭 {name}")

        if closed or (extra.get("closed") or []):
            idle = 0
            page.wait_for_timeout(2000)   # 活动弹窗是排队弹出的，等下一个冒头
        else:
            idle += 1
            if idle >= 2:
                break
            page.wait_for_timeout(1500)
    return acted


# 「温馨提示」弹窗：按广告处理，及时点「我知道了」。
# 提示内容涉及风控（数据异常/第三方工具等）时不点，留给停机检测。
TIP_FIND_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G, cc = W.cc;
  if (!G || !cc) return { ok: false, reason: '游戏未就绪' };
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  if (!tray || !tray.node) return { ok: true, hit: false };
  const bad = (s) => s.indexOf('数据异常') >= 0 || s.indexOf('第三方') >= 0
      || s.indexOf('加急修复') >= 0 || s.indexOf('非官方') >= 0
      || s.indexOf('无法正常登录') >= 0;
  for (const mod of Array.from(tray.node.children)) {
    if (!mod || !mod.activeInHierarchy) continue;
    let text = '';
    const read = (n, d) => {
      if (!n || d > 12) return;
      for (const c of (n._components || [])) {
        try {
          const s = (c.string !== undefined ? c.string : c._string);
          if (typeof s === 'string') text += s;
        } catch (e) {}
      }
      try { n.children.forEach(x => read(x, d + 1)); } catch (e) {}
    };
    read(mod, 0);
    if (text.indexOf('温馨提示') < 0) continue;
    if (bad(text)) return { ok: true, hit: false, ban: true };
    let btn = '';
    const find = (n, d) => {
      if (!n || d > 12 || btn) return;
      let lbl = '';
      for (const c of (n._components || [])) {
        try {
          const s = (c.string !== undefined ? c.string : c._string);
          if (typeof s === 'string') lbl += s;
        } catch (e) {}
      }
      if (lbl.indexOf('我知道了') >= 0 || lbl.indexOf('知道了') >= 0) { btn = n.name; return; }
      try { n.children.forEach(x => find(x, d + 1)); } catch (e) {}
    };
    find(mod, 0);
    if (!btn) {
      const fallback = (n, d) => {
        if (!n || d > 12 || btn) return;
        if (/^btn_(confirm|ok|sure|know|gotit)$/i.test(n.name)) { btn = n.name; return; }
        try { n.children.forEach(x => fallback(x, d + 1)); } catch (e) {}
      };
      fallback(mod, 0);
    }
    return { ok: true, hit: true, mod: mod.name.replace(/^module_/, ''),
             btn: btn || '', text: text.replace(/<[^>]+>/g, '').slice(0, 80) };
  }
  return { ok: true, hit: false };
}
"""


def do_close_tips(page) -> int:
    """「温馨提示」当广告处理：及时点「我知道了」关掉，避免挡住主界面

    风控类提示（数据异常/第三方工具）不点，交给 core.check_ban 停机逻辑。
    """
    try:
        res = page.evaluate(TIP_FIND_JS) or {}
    except Exception:
        return 0
    if not res.get("ok") or not res.get("hit"):
        return 0
    name = res.get("mod") or ""
    btn = res.get("btn") or ""
    done = False
    if btn and _tap_in_dlg(page, name, btn):
        done = True
    else:
        done = bool((page.evaluate(WISH_CLOSE_JS, name) or {}).get("ok"))
    if done:
        core.log(f"温馨提示：已点「我知道了」关闭（{res.get('text') or name}）", mod="广告")
        page.wait_for_timeout(600)
        return 1
    core.log(f"温馨提示：未点上按钮（{res.get('text') or name}）", mod="广告")
    return 0


# 平台页面（React/AntD）自己弹的「温馨提示」，例如「您已连续游玩长达 2 小时，请适当休息～」。
# 它不在游戏 iframe 里，而是盖在游戏上方的 ant-modal，必须在外层页面点掉，否则一直挡操作。
PAGE_TIP_JS = """
() => {
  const ban = (s) => s.indexOf('数据异常') >= 0 || s.indexOf('第三方') >= 0
      || s.indexOf('加急修复') >= 0 || s.indexOf('非官方') >= 0
      || s.indexOf('无法正常登录') >= 0;
  const wraps = Array.from(document.querySelectorAll('.ant-modal-wrap, .ant-modal-root'))
    .filter(w => {
      const text = (w.innerText || '');
      if (text.indexOf('温馨提示') < 0) return false;
      const st = getComputedStyle(w);
      if (st.display === 'none' || st.visibility === 'hidden') return false;
      const r = w.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    });
  for (const w of wraps) {
    const text = (w.innerText || '').replace(/\\s+/g, ' ').trim();
    if (ban(text)) return { hit: true, ban: true, text: text.slice(0, 80) };
    const btn = Array.from(w.querySelectorAll('button'))
      .find(b => (b.innerText || '').trim() === '我知道了');
    if (!btn) continue;
    try {
      btn.click();
      return { hit: true, clicked: true, text: text.slice(0, 80) };
    } catch (e) {
      return { hit: true, clicked: false, err: String(e), text: text.slice(0, 80) };
    }
  }
  return { hit: false };
}
"""


def do_close_page_tips(page) -> int:
    """关闭平台页面（游戏 iframe 外层）的「温馨提示」弹窗，避免遮罩挡住游戏点击"""
    try:
        res = page.evaluate(PAGE_TIP_JS) or {}
    except Exception:
        return 0
    if not res.get("hit"):
        return 0
    if res.get("ban"):
        return 0        # 风控类提示不点，交给停机检测
    if res.get("clicked"):
        core.log(f"平台温馨提示：已点「我知道了」关闭（{res.get('text') or ''}）", mod="广告")
        page.wait_for_timeout(500)
        return 1
    core.log(f"平台温馨提示：找到了但没点上（{res.get('err') or ''}）", mod="广告")
    return 0


def do_close_kick(page) -> int:
    """检测「账号已在其他设备登录」提示框：点「确定」，并返回 1 让主循环快速重登"""
    global _kick_active
    try:
        res = page.evaluate(KICK_DLG_JS)
    except Exception:
        return 0
    if not res.get("ok"):
        return 0
    if not res.get("hit"):
        if _kick_active:
            _kick_active = False
            core.log("顶号提示已消失", mod="自愈")
        return 0

    _kick_active = True
    if res.get("clicked"):
        core.log(f"顶号提示：已自动点击「确定」（{res.get('text')}）", mod="自愈")
    else:
        core.log(f"顶号提示：找到弹窗但没点上确定（{res.get('text')}）", mod="自愈")
    return 1
