(() => {
  const G = window.G;
  if (!G || !G.GameSpoolUT) return "no game";
  if (window.__sxBot) {
    window.__sxBot.stop();
    delete window.__sxBot;
  }

  const Bot = {
    version: 2,
    needRestart: false,
    goneSince: 0,
    running: false,
    log: [],
    rounds: 0,
    moves: 0,
    skills: 0,
    startScore: 0,
    totalStart: 0,
    last: null,
    maxMoves: 400,
    maxRounds: 1,
    useSkill: true,
    mode: null,
    stop() { this.running = false; this._set("已停止"); },
    status() {
      return { running: this.running, rounds: this.rounds, moves: this.moves, skills: this.skills,
               last: this.last, log: this.log.slice(-30) };
    },
    _set(s) { this.log.push({ t: Date.now(), s }); if (this.log.length > 300) this.log.shift(); },
  };
  window.__sxBot = Bot;

  function find(name) {
    let hit = null;
    (function w(n) { if (n.name === name) hit = n; (n.children || []).forEach(w); })(cc.director.getScene());
    return hit;
  }
  function proxyOf(node) {
    if (!node) return null;
    const w = node.components && node.components.find(c => c.__classname__ === "Wgt");
    return w ? w._proxy : null;
  }
  function layer() { return find("module_ActSpoolMainLayer"); }
  function panel() { return find("module_ActSpoolPanel"); }
  function clone(x) { return JSON.parse(JSON.stringify(x)); }

  function bagVit(px) {
    const bag = (px && px._actCtrl && px._actCtrl.d && px._actCtrl.d.bag) || {};
    return bag[G.ActSpoolUT.getVitId()] || 0;
  }

  function gainOf(md, comboRef) {
    let gain = 0, lines = 0, gold = 0, combos = 0;
    for (const evt of (md || [])) {
      if (evt.type === 2 && evt.data) {
        const linesNow = (evt.data.lines || []).length;
        lines += linesNow;
        combos = Math.max(combos, evt.data.combo || 0);
        gold += evt.data.goldClearCount || 0;
        const ld = evt.data.lineData || [];
        for (let k = 0; k < ld.length; k++) {
          try { gain += G.ActSpoolUT.calcClearLineGainByRow(ld[k], evt.data.combo || 0)[0]; } catch (e) {}
        }
      }
    }
    return { gain, lines, gold, combos };
  }

  function boardStats(map) {
    let cells = 0, top = 0, topFull = 0, rowsNear = 0;
    for (let r = 0; r <= G.GameSpoolUT.rowMax; r++) {
      let len = 0;
      for (let c = 0; c <= G.GameSpoolUT.colMax; c++) {
        const s = map[r] && map[r][c];
        if (s && s.length) { cells++; len += s.length; if (r === G.GameSpoolUT.rowMax) top++; }
      }
      if (len >= 7 && len < 9) rowsNear++;
    }
    if (top > 0) {
      let full = true;
      for (let c = 0; c <= G.GameSpoolUT.colMax; c++) {
        if (!(map[G.GameSpoolUT.rowMax] && map[G.GameSpoolUT.rowMax][c] && map[G.GameSpoolUT.rowMax][c].length)) { full = false; break; }
      }
      topFull = full ? 1 : 0;
    }
    return { cells, top, topFull, rowsNear };
  }

  function candMoves(map) {
    const out = [];
    for (let r = 0; r <= G.GameSpoolUT.rowMax; r++) {
      for (let c = 0; c <= G.GameSpoolUT.colMax; c++) {
        const s = map[r] && map[r][c];
        if (!s || !s.length) continue;
        const cm = G.GameSpoolUT.CheckMove(map, r, c);
        if (!cm || cm[0] < 0 || cm[1] < 0) continue;
        for (let t = cm[0]; t <= cm[1]; t++) {
          if (t !== c) out.push({ row: r, col: c, toCol: t });
        }
      }
    }
    return out;
  }

  let origCells = 0;
  function simMove(px, mv) {
    const map = clone(px._mapData), pre = clone(px._preData || []);
    let md;
    try { md = G.GameSpoolUT.MoveOneObj(map, pre, px.getTimes(), mv.row, mv.col, mv.toCol); }
    catch (e) { return null; }
    const g = gainOf(md);
    const st = boardStats(map);
    // 只走一步不落新行，用于判断是否发生合并（合并会少一个格子）
    let merged = false;
    try {
      const m2 = clone(px._mapData), p2 = clone(px._preData || []);
      G.GameSpoolUT.MoveOneObj(m2, p2, 1, mv.row, mv.col, mv.toCol);
      let c2 = 0;
      for (let r = 0; r <= G.GameSpoolUT.rowMax; r++) for (let c = 0; c <= G.GameSpoolUT.colMax; c++) {
        const s = m2[r] && m2[r][c]; if (s && s.length) c2++;
      }
      merged = c2 < origCells;
    } catch (e) {}
    return { mv, map, gain: g.gain, lines: g.lines, gold: g.gold, combos: g.combos, merged, ...st };
  }

  function scoreMove(r) {
    let s = r.gain * 10 + r.lines * 600 + r.gold * 300 + r.combos * 120 + r.rowsNear * 8 - r.cells * 1.5;
    if (r.top > 0) s -= 60 * r.top;
    if (r.topFull) s -= 1e6;
    if (r.top >= 6) s -= 2000;
    if (r.lines === 0) s += r.merged ? 30 : -400;
    return s;
  }

  function countCells(map) {
    let n = 0;
    for (let r = 0; r <= G.GameSpoolUT.rowMax; r++) for (let c = 0; c <= G.GameSpoolUT.colMax; c++) {
      const s = map[r] && map[r][c]; if (s && s.length) n++;
    }
    return n;
  }

  function planMove(px) {
    const map = px._mapData;
    origCells = countCells(map);
    const cands = candMoves(map);
    if (!cands.length) return null;
    let best = null, bestS = -Infinity;
    for (const mv of cands) {
      const r = simMove(px, mv);
      if (!r) continue;
      const s = scoreMove(r);
      if (s > bestS) { bestS = s; best = r; }
    }
    if (!best) return null;
    return { mv: best.mv, est: { gain: best.gain, lines: best.lines, gold: best.gold, top: best.top, merged: best.merged, score: bestS } };
  }

  function planSkill(px) {
    const map = px._mapData, pre = px._preData || [];
    const seen = new Set();
    let best = null, bestS = -Infinity;
    for (let r = 0; r <= G.GameSpoolUT.rowMax; r++) {
      for (let c = 0; c <= G.GameSpoolUT.colMax; c++) {
        const s = map[r] && map[r][c];
        if (!s || !s.length) continue;
        if (G.GameSpoolUT.IsGoldAxisData(s)) continue;
        const key = s.join(",");
        if (seen.has(key)) continue;
        seen.add(key);
        const cm = clone(map), cp = clone(pre);
        let md;
        try { md = G.GameSpoolUT.UseSkill(cm, cp, r, c); } catch (e) { continue; }
        const g = gainOf(md);
        const st = boardStats(cm);
        let sc = g.gain * 10 + g.lines * 800 + g.gold * 350 - st.cells * 1.5 - st.top * 50;
        if (sc > bestS) { bestS = sc; best = { row: r, col: c, gain: g.gain, lines: g.lines, gold: g.gold, top: st.top }; }
      }
    }
    if (!best) return null;
    if (best.lines <= 0 && best.gold <= 0) return null;
    return best;
  }

  function settleTip() {
    const tip = find("module_ActSpoolGameTipDlg");
    if (!tip || !tip.activeInHierarchy) return false;
    const lx = Bot._lastPx;
    if (lx) {
      try { Bot.finalScore = lx.getCurScore(); Bot.finalTotal = lx.getCurTotScore(); } catch (e) {}
    }
    const px = proxyOf(tip);
    if (px && px._tap_btn_settle) px._tap_btn_settle();
    return true;
  }
  function closeSettle() {
    const dlg = find("module_ActSpoolSettleDlg");
    if (!dlg || !dlg.activeInHierarchy) return false;
    const px = proxyOf(dlg);
    if (px && px._tap_maskNode) px._tap_maskNode();
    Bot.needRestart = true;
    if (Bot.rounds >= Bot.maxRounds) {
      Bot.running = false;
      Bot._set("本局结算完成，达到局数上限，停止。最终分=" + (Bot.finalScore || "?") + " 总分=" + (Bot.finalTotal || "?"));
    }
    return true;
  }
  function startGame() {
    const p = panel();
    if (!p) return false;
    const px = proxyOf(p);
    if (!px || !px._tap_btn_begin) return false;
    px._tap_btn_begin();
    return true;
  }
  function closeLayerNode() {
    try {
      const L = layer();
      const wg = L && L.components && L.components.find(c => c.__classname__ === "Wgt");
      if (wg && wg.close) { wg.close(); return true; }
    } catch (e) {}
    return false;
  }

  let timer = null;
  function tick() {
    timer = null;
    if (!Bot.running) return;

    if (closeSettle()) { Bot._set("关闭结算弹窗"); return schedule(900); }

    const L = layer();
    if (!L) {
      if (!Bot.goneSince) Bot.goneSince = Date.now();
      const goneMs = Date.now() - Bot.goneSince;
      if (Bot.needRestart) {
        if (Bot.rounds >= Bot.maxRounds) { Bot.running = false; return; }
        if (goneMs > 1200) {
          const p = panel();
          if (p) {
            Bot.rounds++;
            Bot.needRestart = false;
            Bot.settling = false;
            Bot.moves = 0;
            Bot._set("开始第 " + Bot.rounds + " 局");
            startGame();
            return schedule(2000);
          }
        }
      }
      if (goneMs > 300000) { Bot.running = false; Bot._set("游戏层消失超时，停止"); return; }
      const hasAct = !!find("PActScene");
      if (!hasAct && goneMs > 20000 && Date.now() - (Bot.lastPushAt || 0) > 60000) {
        Bot.lastPushAt = Date.now();
        try { G.uiStack.push("PActScene", { data: { id: 6024 } }); Bot._set("场景被切走，重新进入活动"); } catch (e) {}
        return schedule(5000);
      }
      if (hasAct && goneMs > 2500 && !Bot.needRestart && Date.now() - (Bot.lastBeginAt || 0) > 15000) {
        // 大消除后图层可能短暂重建，先观察，避免打断
        Bot._set("等待游戏层恢复 " + Math.round(goneMs / 1000) + "s");
        return schedule(800);
      }
      return schedule(700);
    }
    if (Bot.goneSince) {
      Bot._set("游戏层恢复，中断约" + Math.round((Date.now() - Bot.goneSince) / 1000) + "s");
      Bot.goneSince = 0;
    }

    const px = proxyOf(L);
    if (!px) return schedule(600);
    Bot._lastPx = px;

    if (!Bot.totalStart) {
      try { Bot.totalStart = px.getCurTotScore() || 0; } catch (e) {}
    }

    if (settleTip()) { Bot._set("游戏结束，点击结束游戏"); return schedule(1500); }
    if (px._isBusy) return schedule(220);

    const pi = px.getProgressInfo();
    Bot.last = { step: pi.step, score: pi.score, mp: pi.mp, vit: bagVit(px), mode: px.getMode(), isEnd: pi.isEnd };

    if (pi.isEnd) {
      try { Bot.finalScore = px.getCurScore(); Bot.finalTotal = px.getCurTotScore(); } catch (e) {}
      if (!Bot.settling) { Bot.settling = true; Bot.settleAt = Date.now(); if (px._settleGame) px._settleGame(); }
      if (Date.now() - (Bot.settleAt || 0) > 12000) {
        Bot._set("结算超时，停止");
        Bot.running = false;
        closeLayerNode();
        return;
      }
      return schedule(1500);
    }

    if (Bot.moves >= Bot.maxMoves) { Bot._set("达到步数上限，结束本局"); if (px._settleGame) px._settleGame(); return schedule(1500); }

    // 体力不足：有分就结算，没分直接退出，避免空局反复请求
    const cost = G.ActSpoolUT.getVitCostByMode(px.getMode());
    if (bagVit(px) < cost) {
      if (!Bot.settling) {
        Bot.settling = true;
        Bot.settleAt = Date.now();
        if ((px.getCurScore() || 0) > 0) {
          Bot._set("体力不足(" + bagVit(px) + "<" + cost + ")，结算");
          if (px._settleGame) px._settleGame();
        } else {
          Bot._set("体力不足(" + bagVit(px) + "<" + cost + ")，停止");
          Bot.running = false;
          closeLayerNode();
          return;
        }
      }
      if (Date.now() - (Bot.settleAt || 0) > 12000) {
        Bot._set("结算超时，停止");
        Bot.running = false;
        closeLayerNode();
        return;
      }
      return schedule(1200);
    }
    Bot.settling = false;

    // 技能：瞄之力足够且能带来收益
    if (Bot.useSkill) {
      const mpCost = G.ActSpoolUT.getCostMP(px._actCtrl, px.getMode());
      if (px.getMP() >= mpCost) {
        const sk = planSkill(px);
        if (sk) {
          try {
            px._tap_btn_skill();
            const item = px._cellItemMap[sk.row] && px._cellItemMap[sk.row][sk.col];
            if (item && px._isSkillMode) {
              px._curItem = item;
              px.useSkill();
              Bot.skills++;
              Bot._set("使用技能@" + sk.row + "," + sk.col + " 预计清除" + sk.lines + "行 分数+" + sk.gain);
              return schedule(400);
            }
            if (px._tap_btn_noSkill) px._tap_btn_noSkill();
          } catch (e) { Bot._set("技能失败:" + e); }
        }
      }
    }

    const plan = planMove(px);
    if (!plan) { Bot._set("无可走步，结算"); if (px._settleGame) px._settleGame(); return schedule(1500); }
    const item = px._cellItemMap[plan.mv.row] && px._cellItemMap[plan.mv.row][plan.mv.col];
    if (!item) {
      Bot.syncRetry = (Bot.syncRetry || 0) + 1;
      if (Bot.syncRetry <= 3) {
        Bot._set("线轴节点未就绪，重新同步地图");
        try {
          const pi2 = px.getProgressInfo();
          if (pi2 && pi2.cell && pi2.cell.length === G.GameSpoolUT.rowMax + 1) px._mapData = clone(pi2.cell);
          if (px._synMap) px._synMap();
        } catch (e) {}
      }
      return schedule(700);
    }
    Bot.syncRetry = 0;
    try {
      const before = px.getCurScore();
      px.moveOneObj(item, plan.mv.toCol);
      Bot.moves++;
      Bot._set("第" + pi.step + "步 移动(" + plan.mv.row + "," + plan.mv.col + "->" + plan.mv.toCol + ") 预计+" + plan.est.gain + " 清" + plan.est.lines + "行 金" + plan.est.gold + " 顶" + plan.est.top + " 当前分" + before);
    } catch (e) { Bot._set("移动异常：" + e); }
    return schedule(280);
  }

  function schedule(ms) {
    if (!Bot.running) return;
    timer = setTimeout(tick, ms);
  }

  Bot.start = function (opts) {
    Object.assign(Bot, opts || {});
    Bot.running = true;
    Bot.rounds = 1; Bot.moves = 0; Bot.skills = 0; Bot.totalStart = 0;
    Bot.needRestart = false; Bot.goneSince = 0;
    Bot.settling = false; Bot.settleAt = 0;
    Bot._set("自动游玩已启动");
    schedule(200);
  };
  return "ok";
})()
