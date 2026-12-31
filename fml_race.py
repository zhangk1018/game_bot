"""功能模块 8：公会竞赛 —— 自动认领高分鲜花任务。

主场景右侧菜单栏的「公会竞赛」入口对应任务面板，但本模块**不打开面板**：每个任务格
有自己的倒计时（任务数据里的 appearTime），倒计时结束后才会「开出」可认领的任务。
程序只在需要时调用 fmlRaceMgr.getTaskList 拉一次任务列表（服务端只在响应里返回列表，
不会主动推任务状态），然后按 appearTime 本地倒计时，到点才再拉一次并认领：

  1. 分值大于设定阈值（默认 20 分，可用 --race-score 调整）；
     所有任务类型（含升级鲜花、制作花艺品）一律严格执行，不再对低分任务放行；
  2. 还没有人认领（uid == 0）。isUpgrade == 1 表示「高级任务」，可以正常认领；
     但 upgradeUid 记录了用元宝升级该任务的玩家：如果 upgradeUid 是别人，
     说明对方已投入元宝锁定该任务（uid 可能已被服务端清成 0），不能抢；
     只有 upgradeUid == 自己的 uid 或者是系统高级任务时才可以认领；
  3. 任务类型属于：收获鲜花（3036）、顾客订单（3016）、居民订单（3006）、
     雇佣采集珍珠（3023）、升级任意鲜花（3035）；
  4. 收获鲜花类任务，要收获的鲜花需已拥有（登记在 flower_stats.json 的 owned 列表里）；
     订单/珍珠类任务对应的功能模块必须处于开启状态；升级类任务要有材料/金币
     足够的鲜花可升级，否则认领了也完不成，会卡住认领。

只在本周可执行时段运行：周二 09:00 起至周日 21:00 止连续开放（周三～周六全天，
周一不跑）。平时不做高频轮询：拉到列表后按最近一个 appearTime 睡眠等待，
主循环用 cap_wait 精确唤醒到开出点前，到点才拉列表并认领；
两次拉取之间最长 60 秒，用来发现其他成员放弃后回到可认领状态的任务
（客户端没有任务列表推送，官方任务面板自己也是每 5 秒拉一次）。

同一时间只保留一个自己认领的任务：已有认领中的任务时暂停认领，等它完成/消失后
再继续竞争新任务。开出前 2 秒内主循环只跑竞赛和收花，避免长任务把开窗拖过去。

「自动接取竞赛任务」开关（race.auto_take）关闭时，模块仍会读取任务列表、提交
已完成任务、推进升级/花艺制作类任务，但不会发认领请求（takeTask），也不进入
开窗前的快档轮询，方便只想做手上任务、不想抢新任务的场景。

认领、提交、鲜花升级、花艺制作全部通过游戏自带控制器接口完成（getTaskList /
takeTask / finishTask / cultivateMgr.upgrade / flowerArtCtrl.makeFlowerArt），
不点格子、不打开面板、也不切换场景，因此停在好友/活动等子场景时同样可以抢任务。
一次按分数顺序连试前几个候选，抢到即停。
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import core

# 任务列表读取失败后的重试间隔
RACE_INTERVAL = 60.0
# 竞赛开启 / 本周可接任务用完时放慢检查
IDLE_INTERVAL = 600.0
# 两次「全量拉取任务列表」之间的最长间隔。
# 已确认客户端没有任务列表推送：官方任务面板自己也是每 5 秒调一次 getTaskList
# （PFmlRaceTaskPanel._initData 里 setInterval(..., 5e3)）。服务端推送只覆盖
# 自己的参赛信息/战绩（fmlRaceUsrInfoMap、fmlRaceUsrRcdMap）和赛程批次。
# 这里用 60 秒兜底刷新一次，既能较快发现别人放弃后回到可认领状态的任务，
# 又只有官方面板轮询频率的 1/12，不会形成异常请求量。
RACE_LIST_REFRESH = 60.0
# 快档：发现任务列表有变化（别人认领/放弃、自己提交）后，短时间按官方面板的
# 5 秒频率刷新，及时接住被退回的任务；每次快档只持续 2 分钟。
FAST_POLL = 5.0
FAST_HOLD_SEC = 120.0
# 每小时快档额度：避免 24 小时一直 5 秒轮询，退化成高风险的高频请求
FAST_BUDGET_SEC = 900.0
# 到点后再给服务端一点延迟余量，避免卡在开出前几百毫秒反复请求
WAKE_MARGIN_SEC = 1.2
# 默认分值阈值（可被命令行 --race-score 覆盖）
SCORE_MIN = 20
# 「收获 X 朵 Y」类任务
FLOWER_TASK_TYPE = 3036
# 「完成 X 个顾客订单」
CUSTOMER_ORDER_TASK_TYPE = 3016
# 「完成 X 个居民订单」
RESIDENT_ORDER_TASK_TYPE = 3006
# 「雇佣 X 个玩家采集珍珠」
PEARL_TASK_TYPE = 3023
# 「升级任意鲜花 X 次」
UPGRADE_TASK_TYPE = 3035
# 「上架 X 个花艺品」（由花架模块完成，认领后靠 normal 上架推进）
ART_LIST_TASK_TYPE = 3030
# 「制作 X 个 Y 花艺品」（由花艺制作接口完成）
FLOWER_ART_TASK_TYPE = 3034

RACE_TASK_TYPES = (
    FLOWER_TASK_TYPE,
    CUSTOMER_ORDER_TASK_TYPE,
    RESIDENT_ORDER_TASK_TYPE,
    PEARL_TASK_TYPE,
    UPGRADE_TASK_TYPE,
    FLOWER_ART_TASK_TYPE,
    ART_LIST_TASK_TYPE,
)
TYPE_NAMES = {
    FLOWER_TASK_TYPE: "鲜花",
    CUSTOMER_ORDER_TASK_TYPE: "顾客单",
    RESIDENT_ORDER_TASK_TYPE: "居民单",
    PEARL_TASK_TYPE: "珍珠",
    UPGRADE_TASK_TYPE: "鲜花升级",
    FLOWER_ART_TASK_TYPE: "花艺制作",
    ART_LIST_TASK_TYPE: "上架花艺品",
}

# 执行时段：默认周二 09:00 开始，周日 21:00 结束（可在页面调整）
WINDOW_START_HOUR = 9
WINDOW_END_HOUR = 21
DEFAULT_WINDOW_TEXT = "周二 09:00 – 周日 21:00"
_window_text = DEFAULT_WINDOW_TEXT

STATS_FILE = Path(__file__).resolve().parent / "flower_stats.json"
# 认领中任务快照，供控制台「公会竞赛」卡片展示（类型/剩余时间/完成进度）
STATE_FILE = Path(__file__).resolve().parent / "race_state.json"
_last_mine: list[dict] = []


def _write_state(mine=None, quota: int = 0, status: int = 0, note: str = "") -> None:
    """写入当前认领任务快照；mine 传 None 表示沿用上一次读到的任务"""
    global _last_mine
    if mine is not None:
        _last_mine = list(mine)
    rows = []
    for t in _last_mine:
        rows.append({
            "gridId": t.get("gridId"),
            "type": t.get("type") or 0,
            "typeName": TYPE_NAMES.get(t.get("type"), "竞赛任务"),
            "label": t.get("label") or "",
            "score": t.get("score") or 0,
            "finish": t.get("finishCnt") or 0,
            "target": t.get("targetCnt") or 0,
            "expireAt": t.get("takeExpireTime") or 0,
            "isUpgrade": t.get("isUpgrade") or 0,
        })
    data = {
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "quota": int(quota or 0),
        "status": int(status or 0),
        "note": note,
        "mine": rows,
        # 本赛期“没有参赛资格”的暂停截止时间，重启后仍生效
        "noQualUntil": int(_no_qual_until),
    }
    try:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        core.log(f"  [公会竞赛] 写任务快照失败：{e}")

_next_at = 0.0
_no_stats_logged = False
_outside_logged = False
# 下一次需要唤醒主循环去拉任务列表的时刻（本地倒计时，不轮询服务器）
_race_wake_at = 0.0
_wake_target_ms = 0
_wake_log_at = 0.0
_fast_until = 0.0           # 快档截止时间
_fast_used = 0.0            # 本小时已使用的快档秒数
_fast_budget_start = 0.0    # 当前额度窗口起点
_fast_budget_logged = 0.0   # 额度用尽日志的窗口起点，避免重复刷屏
_last_list_sig = None       # 上一次任务列表指纹，用于发现「列表有变化」
# 已认领任务只在首次发现/变化时提示一次，轮询监测不重复刷屏
_paused_ms_id = 0
# 当前认领中的鲜花收获任务：{花 id: 还差多少朵}，供种花模块优先安排地块
_plant_demand: dict[int, int] = {}
# 无任务可认领时，任务列表摘要日志的最小间隔（避免每轮刷屏）
SUMMARY_LOG_SEC = 600.0
_last_summary_at = 0.0
# 页面勾选但程序尚未实现的类型，只提示一次
_UNSUPPORTED_LOGGED = set()
# 认领中的任务要求了自己没有的鲜花：每个任务只提示一次，避免每轮刷屏
_UNOWNED_WARNED = set()
# 认领失败的任务短暂冷却，避免某个不可认领的任务每轮都被排到第一、反复重试
_TAKE_FAIL_AT: dict[int, float] = {}
_TAKE_FAIL_TTL = 300.0
# 服务端提示「当前公会没有参赛资格」时，本赛期不再重试，直接等下一个赛期
_NO_QUAL_TEXT = "没有参赛资格"
_no_qual_until = 0.0
# 「自动接取任务」关闭的提示只打一次，避免每轮刷屏
_auto_take_off_logged = False
# 夜间只读监测：认领任务变化时才提示一次，避免每轮刷屏
_night_sig = None
NIGHT_POLL_SEC = 300.0


def _take_cooling(task: dict) -> bool:
    mid = task.get("msId") or 0
    return bool(mid) and time.time() < _TAKE_FAIL_AT.get(mid, 0.0)


def _disable_switch(args, reason: str) -> None:
    """本赛期没有参赛资格：自动关闭「公会竞赛」开关并写回 config.json"""
    global _next_at, _no_qual_until
    _no_qual_until = 0.0
    _next_at = time.time() + 7 * 86400
    if hasattr(args, "race"):
        args.race = False        # 本进程立即停止竞赛检查
    core.log(f"  [公会竞赛] {reason}，自动关闭「公会竞赛」开关")
    try:
        import config
        cfg = config.load()
        race = cfg.setdefault("modules", {}).setdefault("race", {})
        if race.get("enabled") is not False:
            race["enabled"] = False
            config.save(cfg)
    except Exception as e:
        core.log(f"  [公会竞赛] 写回配置失败：{e!r}（请在控制台手动关闭）")


RACE_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G, cc = W.cc;
  if (!G || !cc) return { ok: false, reason: '游戏未就绪' };
  const shell = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell');
  if (!shell) return { ok: false, reason: '场景未就绪' };
  const scenes = shell.children.filter(n => n.activeInHierarchy).map(n => n.name);
  const atHome = scenes.indexOf('PHomeScene') >= 0;

  let raceOpen = false, stage = null;
  try { raceOpen = !!G.gMgr.fmlRaceMgr.isFmlRaceOpen(); } catch (e) {}
  try { stage = G.gMgr.fmlRaceMgr.getFmlRaceStage(); } catch (e) {}

  let myUid = 0;
  try { myUid = (G.usrCtrl && G.usrCtrl.d) ? Number(G.usrCtrl.d.id || 0) : 0; } catch (e) {}
  // 参赛资格：
  // 1) 竞赛 enter 下发的本批次成员 uid 列表最权威；
  // 2) 其次看本赛期个人参赛记录；
  // 3) 数据缺失时保持 null（未知）——绝不能因为「查不到记录」就判定无资格，
  //    否则新赛期刚开始、客户端数据未同步时会被误关开关。
  let qual = null, quotaV = null;
  let mbUids = [];
  try {
    mbUids = (G.gMgr.fmlRaceMgr.getMbUidList
              ? G.gMgr.fmlRaceMgr.getMbUidList() : []) || [];
  } catch (e) {}
  if (myUid && mbUids.length) {
    qual = mbUids.map(Number).indexOf(myUid) >= 0;
  }
  try {
    const bid = stage && stage.batchId;
    const rcd = G.gMgr.fmlRaceUsrRcdMgr;
    const map = rcd && rcd.mbMap;
    if (bid && map) {
      const rec = map[String(bid)] || map[bid];
      if (rec && rec.d) {
        if (myUid && Number(rec.d.uid || 0) === myUid) {
          qual = true;               // 本赛期个人记录存在 = 已报名参赛
        }
        const lv = (G.fmlCtrl && G.fmlCtrl.d && G.fmlCtrl.d.raceLvl) || 1;
        const cfg = G.D.c_fmlRace(lv);
        if (cfg) {
          quotaV = Math.max(0, (rec.d.buyTaskNum || 0) + (cfg.taskNum || 0)
                              - (rec.d.fTaskNum || 0));
        }
      }
    }
  } catch (e) {}

  let dlgOpen = false;
  for (const sc of shell.children) {
    const d = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/' + sc.name
                      + '/tray_dlg/' + 'module_FmlRaceTaskDlg');
    if (d && d.activeInHierarchy) { dlgOpen = true; break; }
  }
  const inRace = scenes.indexOf('PFmlRaceScene') >= 0;
  return {
    ok: true, atHome, inRace, scenes, raceOpen, dlgOpen, qual,
    quota: quotaV,
    status: stage ? stage.status : 0,
    batchId: stage ? stage.batchId : 0,
  };
}
"""

# 读取任务列表（只发一个只读请求，不点格子）
RACE_TASKS_JS = """
async (timeoutMs) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  if (!G) return { ok: false, reason: '游戏未就绪' };
  const m = G.gMgr && G.gMgr.fmlRaceMgr;
  if (!m || typeof m.getTaskList !== 'function') {
    return { ok: false, reason: '竞赛接口未就绪' };
  }
  const limit = Number(timeoutMs) || 8000;
  const res = await new Promise((resolve) => {
    let done = false, timer = null;
    const finish = (v) => {
      if (done) return;
      done = true;
      if (timer) clearTimeout(timer);
      resolve(v);
    };
    timer = setTimeout(() => finish({ kind: 'timeout' }), limit);
    try {
      m.getTaskList(
        (resp) => finish({
          kind: 'ok',
          list: (resp && resp.fmlTot && resp.fmlTot.fmlRaceTaskList) || [],
        }),
        (err) => finish({
          kind: 'error',
          err: (err && (err.msg || err.reason)) || '服务端返回失败',
        }));
    } catch (e) {
      finish({ kind: 'error', err: String((e && e.message) || e) });
    }
  });
  if (res.kind === 'timeout') {
    return { ok: false, timeout: true, reason: '任务列表读取超时' };
  }
  if (res.kind === 'error') {
    return { ok: false, reason: '任务列表读取失败：' + res.err };
  }
  const list = res.list;

  const itemName = (fid) => {
    try { const c = G.D.c_item(fid); return c && c.name ? c.name : ''; } catch (e) { return ''; }
  };
  const toMs = (v) => {
    if (!v) return 0;
    if (typeof v.getTime === 'function') return v.getTime();
    const t = new Date(v).getTime();
    return isNaN(t) ? 0 : t;
  };
  const now = Date.now();
  const myUid = (G.usrCtrl && G.usrCtrl.d) ? G.usrCtrl.d.id : 0;
  const tasks = list.map((t) => {
    let cfg = {};
    try { cfg = G.D.c_fmlRaceTask(t.taskId) || {}; } catch (e) {}
    const fid = (t.param && t.param.length) ? t.param[0] : 0;
    const fname = fid ? itemName(fid) : '';
    const desc = cfg.desc || '';
    const label = desc
      ? desc.replace('${number}', String(t.targetCnt || 0)).replace('${name}', fname)
      : '';
    return {
      msId: t.msId,
      gridId: t.gridId,
      taskId: t.taskId,
      score: t.score || 0,
      uid: t.uid || 0,
      isUpgrade: t.isUpgrade || 0,
      upgradeUid: t.upgradeUid || 0,
      appearTime: toMs(t.appearTime),
      takeExpireTime: toMs(t.takeExpireTime),
      targetCnt: t.targetCnt || 0,
      finishCnt: t.finishCnt || 0,
      type: cfg.type || 0,
      desc: desc,
      label: label,
      flowerId: fid || 0,
      flowerName: fname,
    };
  });
  return { ok: true, now, myUid, tasks };
}
"""

RACE_TAKE_JS = """
async (msIds) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const m = G.gMgr.fmlRaceMgr;
  const myUid = G.usrCtrl && G.usrCtrl.d ? G.usrCtrl.d.id : 0;
  const errText = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.code !== undefined) return 'code=' + e.code;
    try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
  };
  const out = [];
  for (const id of msIds) {
    const r = await new Promise((resolve) => {
      let done = false;
      const timer = setTimeout(() => {
        if (!done) { done = true; resolve({ ok: false, err: '超时' }); }
      }, 8000);
      try {
        m.takeTask(id, (resp) => {
          if (done) return;
          done = true;
          clearTimeout(timer);
          const list = (resp && resp.fmlTot && resp.fmlTot.fmlRaceTaskList) || [];
          const t = list[0];
          resolve({ ok: !!(t && t.uid === myUid), uid: t ? t.uid : 0,
                    err: t ? null : '回包没有任务数据' });
        }, (err) => {
          if (done) return;
          done = true;
          clearTimeout(timer);
          resolve({ ok: false, err: errText(err) });
        });
      } catch (e) {
        if (!done) { done = true; clearTimeout(timer); resolve({ ok: false, err: '异常: ' + e.message }); }
      }
    });
    out.push({ msId: id, ok: r.ok, uid: r.uid, err: r.err });
    // 抢到就停：一次只占一个任务；失败则继续试下一个候选项
    if (r.ok) break;
    // 次数/配额问题才停止，任务被抢走这类失败继续试下一个
    if (/次数|上限|不足|用完/.test(String(r.err || ''))) break;
  }
  return out;
}
"""

RACE_FINISH_JS = """
async (msId) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const m = G.gMgr.fmlRaceMgr;
  const errText = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.code !== undefined) return 'code=' + e.code;
    try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
  };
  return await new Promise((resolve) => {
    let done = false;
    const timer = setTimeout(() => { if (!done) { done = true; resolve({ ok: false, err: '提交超时' }); } }, 8000);
    try {
      m.finishTask(Number(msId), (resp) => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        resolve({ ok: true });
      }, (err) => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        resolve({ ok: false, err: errText(err) });
      });
    } catch (e) {
      if (!done) { done = true; clearTimeout(timer); resolve({ ok: false, err: '异常: ' + e.message }); }
    }
  });
}
"""

# 鲜花升级：挑一种材料/金币都够的鲜花（最便宜的）连升 N 次
RACE_UPGRADE_JS = """
async (times) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const mgr = G.gMgr && G.gMgr.cultivateMgr;
  const map = mgr && mgr.mbMap;
  if (!map) return { ok: false, reason: '培育管理器不可用' };
  const errText = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.code !== undefined) return 'code=' + e.code;
    try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
  };
  const num = (iid) => { try { return G.usrCtrl.getItemNum(iid) || 0; } catch (e) { return 0; } };
  // 选出「升级材料 + 金币都够」里最便宜的一种花；已满级（无 lvlUpCost）的跳过
  const pick = () => {
    let best = null;
    for (const k of Object.keys(map)) {
      const mb = map[k];
      if (!mb || !mb.d) continue;
      const lvl = mb.d.lvl || 1;
      let cfg = null;
      try { cfg = G.UT.getFlowerLvlCfg(Number(k), lvl); } catch (e) {}
      const need = cfg && cfg.lvlUpCost;
      if (!need || !need.length) continue;
      let cost = 0;
      try { cost = G.c_formula.calFlowerUpgradeGldCost(Number(k), lvl) || 0; } catch (e) {}
      if (num(need[0]) < (need[1] || 0) || num(11) < cost) continue;
      if (!best || cost < best.cost) best = { id: Number(k), lvl, cost, mb };
    }
    return best;
  };
  const results = [];
  for (let i = 0; i < times; i++) {
    const p = pick();
    if (!p) { results.push({ ok: false, err: '没有材料/金币足够的鲜花可升级' }); break; }
    const r = await new Promise((resolve) => {
      let done = false;
      const timer = setTimeout(() => { if (!done) { done = true; resolve({ ok: false, err: '升级超时' }); } }, 8000);
      try {
        p.mb.upgrade(() => {
          if (done) return;
          done = true;
          clearTimeout(timer);
          resolve({ ok: true });
        }, (e) => {
          if (done) return;
          done = true;
          clearTimeout(timer);
          resolve({ ok: false, err: errText(e) });
        });
      } catch (e) {
        if (!done) { done = true; clearTimeout(timer); resolve({ ok: false, err: String(e) }); }
      }
    });
    results.push({ id: p.id, lvl: p.lvl, cost: p.cost, ok: r.ok, err: r.err });
    if (!r.ok) break;
    await new Promise((r2) => setTimeout(r2, 400));
  }
  return { ok: true, results };
}
"""

RACE_ART_CHECK_JS = """
(vaseId) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const ctrl = G && G.flowerArtCtrl;
  if (!ctrl || !ctrl.d) return { ok: false, reason: '花艺控制器不可用' };
  const num = (iid) => { try { return G.usrCtrl.getItemNum(iid) || 0; } catch (e) { return 0; } };
  const ids = ctrl.d.makeList || [];
  for (const id of ids) {
    let a = null;
    try { a = G.D.c_flowerArt(id); } catch (e) {}
    if (!a || Number(a.vase) !== Number(vaseId)) continue;
    const fl = (a.flowers || []).map(Number);
    if (fl.length && fl.every(f => num(f) > 0)) return { ok: true, artId: Number(id) };
  }
  return { ok: false, reason: '没有可用配方或花材不足' };
}
"""

RACE_MAKE_ART_JS = """
async (args) => {
  const vaseId = Number(args[0]) || 0, need = Number(args[1]) || 0;
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const ctrl = G && G.flowerArtCtrl;
  if (!ctrl || typeof ctrl.makeFlowerArt !== 'function') return { ok: false, reason: '花艺控制器不可用' };
  const num = (iid) => { try { return G.usrCtrl.getItemNum(iid) || 0; } catch (e) { return 0; } };
  const recipes = [];
  for (const id of (ctrl.d.makeList || [])) {
    let a = null;
    try { a = G.D.c_flowerArt(id); } catch (e) {}
    if (!a || Number(a.vase) !== Number(vaseId)) continue;
    const fl = (a.flowers || []).map(Number);
    if (!fl.length) continue;
    const min = Math.min.apply(null, fl.map(num));
    if (min > 0) recipes.push({ id: Number(id), flowers: fl, min });
  }
  if (!recipes.length) return { ok: false, reason: '没有可用配方或花材不足' };
  // 选花材最充足的一种配方
  recipes.sort((a, b) => b.min - a.min);
  const r = recipes[0];
  const n = Math.min(Math.max(1, need), r.min);
  const res = await new Promise((resolve) => {
    let done = false;
    const timer = setTimeout(() => { if (!done) { done = true; resolve({ ok: false, err: '制作超时' }); } }, 25000);
    const errText = (e) => {
      if (!e) return '未知错误';
      if (typeof e === 'string') return e;
      if (e.msg) return String(e.msg);
      if (e.code !== undefined) return 'code=' + e.code;
      try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
    };
    try {
      ctrl.makeFlowerArt(vaseId, r.flowers, n,
        () => { if (done) return; done = true; clearTimeout(timer); resolve({ ok: true }); },
        (e) => { if (done) return; done = true; clearTimeout(timer); resolve({ ok: false, err: errText(e) }); });
    } catch (e) {
      if (!done) { done = true; clearTimeout(timer); resolve({ ok: false, err: String(e) }); }
    }
  });
  return { ok: res.ok, artId: r.id, flowers: r.flowers, num: n, err: res.err };
}
"""

# 退回花园主场景：任务面板/竞赛场景残留时，认领完要回到主场景
RACE_EXIT_JS = """
async () => {
  const W = document.getElementById('game-iframe').contentWindow;
  const cc = W.cc, G = W.G;
  const atHome = () => !!cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/PHomeScene');
  let pops = 0;
  while (!atHome() && pops < 4) {
    try { G.uiMgr.pop(); } catch (e) {}
    await new Promise(r => setTimeout(r, 1200));
    pops++;
  }
  return { pops, atHome: atHome() };
}
"""


def set_window(text: str) -> None:
    """更新执行时段文本（来自页面配置），格式解析失败时沿用默认时段"""
    global _window_text
    if text and text != _window_text:
        _window_text = text


def _window_span(now_dt: datetime):
    """返回本周执行区间 [start, end]（结束早于开始时跨到下周）"""
    import config
    spec = config.parse_window(_window_text) or (
        (1, WINDOW_START_HOUR * 60), (6, WINDOW_END_HOUR * 60))
    (s_day, s_min), (e_day, e_min) = spec
    monday = (now_dt - timedelta(days=now_dt.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)
    start = monday + timedelta(days=s_day, minutes=s_min)
    end = monday + timedelta(days=e_day, minutes=e_min)
    if end <= start:
        end += timedelta(days=7)
    return start, end


def _window_allowed(now_dt: datetime) -> tuple:
    """返回 (当前是否在可执行时段, 下一次开始时间)

    区间由页面配置的 _window_text 决定，默认周二 09:00 ～ 周日 21:00。
    """
    start, end = _window_span(now_dt)
    if now_dt < start:
        return False, start
    if now_dt <= end:
        return True, None
    return False, start + timedelta(days=7)         # 本周已结束，等下一周


def _next_season_start(now_dt: datetime | None = None) -> float:
    """下一个赛季开始时间：执行时段的开始时刻（默认下周二 09:00）"""
    now_dt = now_dt or datetime.now()
    start, _ = _window_span(now_dt)
    if start <= now_dt:
        start += timedelta(days=7)
    return start.timestamp()


def _gate_window() -> bool:
    """不在配置的执行时段时直接跳过，并排到下一个开始时间"""
    global _next_at, _outside_logged
    allowed, start = _window_allowed(datetime.now())
    if allowed:
        _outside_logged = False
        return True
    if not _outside_logged:
        core.log(f"  [公会竞赛] 当前不在执行时段（{_window_text}），"
                 f"{start:%m-%d %H:%M} 再开始")
        _outside_logged = True
    _next_at = start.timestamp()
    return False


def _next_appear_ms(tasks: list) -> int:
    """任务列表里最早一个「尚未开出」任务的 appearTime（毫秒），没有则 0"""
    now_ms = time.time() * 1000
    future = [(t.get("appearTime") or 0) for t in tasks
              if (t.get("appearTime") or 0) > now_ms]
    return min(future) if future else 0


def cap_wait(wait: float) -> float:
    """把主循环的等待时间截到竞赛下一次唤醒时刻；没安排唤醒则原样返回"""
    if _race_wake_at <= 0:
        return wait
    left = _race_wake_at - time.time() - 0.3
    return max(0.0, min(wait, left))


def is_imminent() -> bool:
    """下一次竞赛唤醒已进入 2 秒内：主循环只跑竞赛+收花，避免被长任务拖过开窗"""
    return _race_wake_at > 0 and 0 <= _race_wake_at - time.time() <= 2.0


def _fast_budget_left(now: float) -> float:
    """本小时还能用多少秒快档；跨小时后自动重置"""
    global _fast_used, _fast_budget_start
    if now - _fast_budget_start >= 3600:
        _fast_budget_start = now
        _fast_used = 0.0
    return FAST_BUDGET_SEC - _fast_used


def _start_fast(reason: str) -> None:
    """任务列表出现变化时进入 5 秒快档（每次 2 分钟，每小时有总额度）"""
    global _fast_until
    now = time.time()
    if _fast_budget_left(now) <= 0:
        return
    already = now < _fast_until
    _fast_until = max(_fast_until, now + FAST_HOLD_SEC)
    if not already:
        core.log(f"  [公会竞赛] {reason}，切 {int(FAST_POLL)} 秒快档 "
                 f"{int(FAST_HOLD_SEC)} 秒（本小时剩余额度 "
                 f"{int(_fast_budget_left(now))} 秒）")


def _list_sig(tasks: list) -> tuple:
    """任务列表指纹：msId + 认领人 + 进度 + 开出时间，用来判断列表是否有变化"""
    return tuple(sorted((t.get("msId"), t.get("uid"), t.get("finishCnt"),
                         t.get("targetCnt"), t.get("appearTime")) for t in tasks))


def _schedule_by_appear(next_ms: int, now_ms: int) -> float:
    """按任务 appearTime 安排下一次唤醒：到点才拉列表，快档期间 5 秒一拉"""
    global _next_at, _race_wake_at, _fast_used, _fast_budget_logged
    now = time.time()
    if next_ms and next_ms > now_ms:
        base = (next_ms - now_ms) / 1000.0
        # 局距太远时中途拉一次列表，用于发现别人认领/放弃后变化的任务
        delay = base + WAKE_MARGIN_SEC if base <= RACE_LIST_REFRESH else RACE_LIST_REFRESH
    else:
        delay = RACE_LIST_REFRESH
    # 快档：只缩短等待，不超过快档截止时间；按实际使用的秒数扣额度
    if now < _fast_until:
        left_budget = _fast_budget_left(now)
        if left_budget > 0:
            fast = min(FAST_POLL, max(1.0, _fast_until - now))
            if delay > fast:
                _fast_used += fast
                delay = fast
        elif now - _fast_budget_logged >= 3600:
            _fast_budget_logged = now
            core.log(f"  [公会竞赛] 本小时快档额度已用完，回到 {int(RACE_LIST_REFRESH)} 秒基线")
    _race_wake_at = now + max(1.0, delay)
    _next_at = _race_wake_at
    return _race_wake_at


def _load_owned_flowers() -> dict:
    """读取 flower_stats.json 里已拥有的鲜花：{iid: 名称}"""
    global _no_stats_logged
    try:
        data = json.loads(STATS_FILE.read_text("utf-8"))
    except FileNotFoundError:
        if not _no_stats_logged:
            core.log("  [公会竞赛] 找不到 flower_stats.json，暂不认领任务")
            _no_stats_logged = True
        return {}
    except Exception as e:
        if not _no_stats_logged:
            core.log(f"  [公会竞赛] 读取 flower_stats.json 失败：{e!r}")
            _no_stats_logged = True
        return {}
    _no_stats_logged = False
    owned = {}
    for items in (data.get("owned") or {}).values():
        for it in items or []:
            try:
                owned[int(it.get("iid"))] = it.get("name") or ""
            except (TypeError, ValueError):
                continue
    return owned


def _skip_reason(task: dict, owned: dict, min_score: int,
                 off_types: frozenset = frozenset(), my_uid: int = 0) -> str | None:
    """不满足认领条件时返回原因，满足时返回 None

    分值规则：必须严格大于 min_score（命令行 --race-score N → 只接 >N 分的任务）。
    所有任务类型一视同仁：升级鲜花、制作花艺品等低分任务也不再放行，
    避免用户设了 >21 却接到 16 分的制作花艺任务。
    off_types：对应功能模块未开启的任务类型，认领了也完不成，直接跳过。
    """
    score = task.get("score") or 0
    ttype = task.get("type") or 0
    if score <= min_score:
        return f"分值 {score} ≤ {min_score}"
    if task.get("uid"):
        return "已被认领"
    # 字段含义：
    #   isUpgrade=1    → 高级任务（系统生成的高价值任务），可以正常认领；
    #   upgradeUid!=0  → 用元宝升级过该任务的玩家。若这个 uid 不是自己，说明任务
    #                    已经被他人用元宝锁定（即使 uid 被清成 0），抢过来会被服务端
    #                    拒绝或结算异常，必须跳过；只有自己升级过的任务可以认领。
    up_uid = int(task.get("upgradeUid") or 0)
    if up_uid and up_uid != int(my_uid or 0):
        return "他人元宝升级"
    if ttype not in RACE_TASK_TYPES:
        return "不是目标任务类型"
    if ttype in off_types:
        if ttype == UPGRADE_TASK_TYPE:
            return "没有材料/金币足够的鲜花可升级"
        return f"{TYPE_NAMES.get(ttype, '该')}功能未开启"
    if ttype == FLOWER_TASK_TYPE:
        fid = task.get("flowerId") or 0
        if not fid:
            return "任务没有指定鲜花"
        if fid not in owned:
            return f"鲜花 {fid} 未拥有"
    if ttype == FLOWER_ART_TASK_TYPE and not (task.get("flowerId") or 0):
        return "任务没有指定花瓶"
    if (task.get("finishCnt") or 0) >= (task.get("targetCnt") or 0):
        return "任务已完成"
    return None


def _task_label(task: dict) -> str:
    label = task.get("label") or ""
    if not label:
        flower = task.get("flowerName") or (f"花 {task['flowerId']}" if task.get("flowerId") else "无鲜花")
        label = f"{flower} ×{task.get('targetCnt')}"
    tags = []
    if task.get("isUpgrade"):
        tags.append("高级")
    if task.get("upgradeUid"):
        tags.append("玩家元宝升级")
    extra = f"，{'·'.join(tags)}" if tags else ""
    return f"#{task.get('gridId')} {label}（{task.get('score')} 分{extra}）"


def plant_demand() -> dict[int, int]:
    """当前认领中的鲜花收获任务还差多少朵：{花 id: 数量}；没有则为空"""
    return dict(_plant_demand)


def refresh_demand(page) -> dict:
    """收获竞赛花后立刻向服务端拉一次任务进度，重算还差多少朵

    主循环里竞赛模块先跑、种花后跑，收完花时缓存的需求还是收花前的旧值，
    会照着旧缺口继续补种竞赛花。这里在收花后立即刷新，避免多补。
    """
    global _plant_demand
    data = page.evaluate(RACE_TASKS_JS, 4000) or {}
    if not data.get("ok"):
        if data.get("timeout"):
            core.note_rqst(False)
        core.log(f"  [公会竞赛] 刷新任务进度失败：{data.get('reason') or '无响应'}")
        return dict(_plant_demand)
    core.note_rqst(True)
    my_uid = data.get("myUid") or 0
    demand: dict[int, int] = {}
    for t in data.get("tasks") or []:
        if not my_uid or t.get("uid") != my_uid:
            continue
        if t.get("type") != FLOWER_TASK_TYPE:
            continue
        left = (t.get("targetCnt") or 0) - (t.get("finishCnt") or 0)
        fid = t.get("flowerId") or 0
        if fid > 0 and left > 0:
            demand[fid] = demand.get(fid, 0) + left
    _plant_demand = demand
    return dict(demand)


UPGRADE_CHECK_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const map = G.gMgr && G.gMgr.cultivateMgr && G.gMgr.cultivateMgr.mbMap;
  if (!map) return false;
  const num = (iid) => { try { return G.usrCtrl.getItemNum(iid) || 0; } catch (e) { return 0; } };
  for (const k of Object.keys(map)) {
    const mb = map[k];
    if (!mb || !mb.d) continue;
    const lvl = mb.d.lvl || 1;
    let cfg = null;
    try { cfg = G.UT.getFlowerLvlCfg(Number(k), lvl); } catch (e) {}
    const need = cfg && cfg.lvlUpCost;
    if (!need || !need.length) continue;            // 已满级
    let cost = 0;
    try { cost = G.c_formula.calFlowerUpgradeGldCost(Number(k), lvl) || 0; } catch (e) {}
    if (num(need[0]) >= (need[1] || 0) && num(11) >= cost) return true;
  }
  return false;
}
"""


def _upgrade_available(page) -> bool:
    """当前是否有材料/金币足够的鲜花可以升级（没有就不接升级任务，免得卡住认领）"""
    try:
        return bool(page.evaluate(UPGRADE_CHECK_JS))
    except Exception:
        return True


def _do_upgrades(page, need: int) -> int:
    """执行鲜花升级（单轮最多 5 次），返回成功次数"""
    r = page.evaluate(RACE_UPGRADE_JS, max(1, min(need, 5))) or {}
    if not r.get("ok"):
        core.log(f"  [公会竞赛] 鲜花升级跳过：{r.get('reason') or '无响应'}")
        return 0
    results = r.get("results") or []
    core.note_rqst(not any(x.get("err") == "升级超时" for x in results))
    ok = 0
    for x in results:
        if x.get("ok"):
            ok += 1
            core.log(f"  [公会竞赛] 鲜花升级 {x.get('id')} Lv{x.get('lvl')} → 成功"
                     f"（金币 {x.get('cost')}）")
        else:
            core.log(f"  [公会竞赛] 鲜花升级失败：{x.get('err') or '未知错误'}")
            break
    if ok:
        core.log(f"  [公会竞赛] 本轮升级 {ok} 次，任务还差 {max(0, need - ok)} 次")
        # 升级会改变鲜花等级/成熟时间/每块产量：立即同步到 flower_stats.json
        try:
            import garden as _garden      # 局部导入，避免与 garden 的顶层导入形成循环依赖
            _garden.sync_live_stats(page)
        except Exception as e:
            core.log(f"  [公会竞赛] 升级后同步鲜花统计失败：{e!r}")
    return ok


def _art_available(page, vase_id: int) -> bool:
    """指定花瓶是否有花材足够的配方可以制作（没有就不认领制作任务）"""
    if not vase_id:
        return False
    try:
        return bool((page.evaluate(RACE_ART_CHECK_JS, vase_id) or {}).get("ok"))
    except Exception:
        return True


def _do_flower_art(page, vase_id: int, need: int) -> int:
    """制作花艺品，返回本轮实际制作数量"""
    r = page.evaluate(RACE_MAKE_ART_JS, [vase_id, max(1, int(need or 0))]) or {}
    if not r.get("ok"):
        core.log(f"  [公会竞赛] 花艺制作跳过：{r.get('err') or r.get('reason') or '无响应'}")
        return 0
    n = int(r.get("num") or 0)
    flowers = "、".join(str(x) for x in (r.get("flowers") or []))
    core.log(f"  [公会竞赛] 花艺制作 {r.get('artId')} × {n} 成功（花瓶 {vase_id}，花材 {flowers}）")
    return n


def poll_only(page, args) -> int:
    """夜间监测：同步认领中的任务与种花需求，不认领新任务；已完成的任务会提交。

    夜间低写入默认暂停整个竞赛模块，会导致在游戏里手动换掉任务后程序一直不知道。
    这里每 NIGHT_POLL_SEC 读一次任务列表：
      * 更新控制台「公会竞赛」卡片与 _plant_demand（种花模块夜间也能优先种竞赛鲜花）；
      * 只放行「提交已完成任务」这一种写请求（避免任务过期白做），
        认领新任务/升级/制作仍留到白天（或打开「夜间继续公会竞赛」）。
    """
    global _next_at, _plant_demand, _night_sig
    now = time.time()
    if now < _next_at:
        return 0
    if not _gate_window():
        _next_at = now + NIGHT_POLL_SEC
        return 0
    st = page.evaluate(RACE_STATE_JS) or {}
    if not st.get("ok") or not st.get("raceOpen") or st.get("status") != 2:
        _next_at = now + NIGHT_POLL_SEC
        return 0
    ban = core.check_ban(page)
    if ban:
        core.note_ban(ban, "公会竞赛夜间监测")
        return 0
    data = page.evaluate(RACE_TASKS_JS, 8000) or {}
    if not data.get("ok"):
        _next_at = now + NIGHT_POLL_SEC
        return 0
    tasks = data.get("tasks") or []
    my_uid = data.get("myUid") or 0
    all_mine = [t for t in tasks if my_uid and t.get("uid") == my_uid]
    mine = [t for t in all_mine
            if (t.get("finishCnt") or 0) < (t.get("targetCnt") or 0)]
    # 已完成的自己任务必须提交，否则任务过期（expireAt）会白做；
    # 提交是单次写请求，夜间也只对「已完成」的任务放行，不认领新任务
    for t in all_mine:
        target = t.get("targetCnt") or 0
        if target <= 0 or (t.get("finishCnt") or 0) < target:
            continue
        if getattr(args, "dry_run", False):
            core.log(f"  [公会竞赛] 夜间监测：{_task_label(t)} 已完成，dry-run 不提交",
                     mod="公会竞赛")
            continue
        r = page.evaluate(RACE_FINISH_JS, t.get("msId")) or {}
        if r.get("ok"):
            core.log(f"  [公会竞赛] 夜间监测：已提交任务 {_task_label(t)}", mod="公会竞赛")
        else:
            core.log(f"  [公会竞赛] 夜间监测：提交 {_task_label(t)} 失败："
                     f"{r.get('err') or '未知错误'}", mod="公会竞赛")
    demand: dict[int, int] = {}
    for t in mine:
        if t.get("type") != FLOWER_TASK_TYPE:
            continue
        fid = t.get("flowerId") or 0
        left = (t.get("targetCnt") or 0) - (t.get("finishCnt") or 0)
        if fid > 0 and left > 0:
            demand[fid] = demand.get(fid, 0) + left
    _plant_demand = demand
    _write_state(mine=mine, quota=st.get("quota"), status=st.get("status"),
                 note="夜间监测（仅提交已完成任务，不认领新任务）")
    sig = tuple(sorted((t.get("msId"), t.get("finishCnt") or 0) for t in mine))
    if sig != _night_sig:
        _night_sig = sig
        if mine:
            t = mine[0]
            core.log(f"  [公会竞赛] 夜间监测：认领中的任务 {_task_label(t)}"
                     f"（{t.get('finishCnt') or 0}/{t.get('targetCnt') or 0}），"
                     f"已同步种花需求；仅提交已完成任务，不认领新任务", mod="公会竞赛")
        else:
            core.log("  [公会竞赛] 夜间监测：当前没有认领中的任务"
                     "（不认领新任务，白天继续）", mod="公会竞赛")
    _next_at = now + NIGHT_POLL_SEC
    return 0


def do_race(page, args) -> int:
    """公会竞赛：任务倒计时结束后，自动认领满足条件的鲜花/订单/珍珠任务"""
    global _next_at, _race_wake_at, _wake_target_ms, _wake_log_at, _paused_ms_id, _plant_demand
    global _last_list_sig
    global _last_summary_at
    global _auto_take_off_logged
    # 命令行 --race-score N 就是严格执行的阈值：只接 > N 分的任务，不再回落默认值
    min_score = int(getattr(args, "race_score", SCORE_MIN))
    # 自动接取任务开关：关闭后只完成/提交已认领的任务，不认领新任务
    auto_take = bool(getattr(args, "race_auto_take", True))
    if auto_take:
        _auto_take_off_logged = False
    # 执行时段可被页面配置覆盖
    set_window(getattr(args, "race_window", "") or DEFAULT_WINDOW_TEXT)
    # 页面勾选的类型 → 可认领集合；未勾选的类型即使系统里有也不接
    selected = {int(x) for x in (getattr(args, "race_types", None) or RACE_TASK_TYPES)}
    off = set(RACE_TASK_TYPES) - selected
    unsupported = selected - set(RACE_TASK_TYPES)
    for ttype in sorted(unsupported):
        if ttype not in _UNSUPPORTED_LOGGED:
            _UNSUPPORTED_LOGGED.add(ttype)
            core.log(f"  [公会竞赛] 任务类型 {ttype} 已列入开发计划，当前不认领")
    # 对应模块没开启的任务认领了也完不成，会一直卡住认领，直接跳过
    if not getattr(args, "orders", True):
        off.add(CUSTOMER_ORDER_TASK_TYPE)
    if not getattr(args, "residents", True):
        off.add(RESIDENT_ORDER_TASK_TYPE)
    if not getattr(args, "pearls", True):
        off.add(PEARL_TASK_TYPE)
    if not getattr(args, "racks", True):
        off.add(ART_LIST_TASK_TYPE)      # 上架花艺品依赖花架模块
    off_types = frozenset(off)
    now = time.time()
    if now < _next_at:
        return 0
    _race_wake_at = 0.0     # 本轮会重新决定下一次唤醒时间
    if not _gate_window():
        _write_state(note="当前不在执行时段")
        return 0

    st = page.evaluate(RACE_STATE_JS) or {}
    if not st.get("ok"):
        core.log(f"  [公会竞赛] 跳过：{st.get('reason')}")
        _write_state(note=st.get("reason") or "竞赛状态读取失败")
        _next_at = now + RACE_INTERVAL
        return 0
    # 认领/提交/升级/制作都是控制器接口，与当前场景无关：
    # 即使停在好友/活动等子场景，也能正常读任务列表和认领，不再跳过。
    if not st.get("raceOpen"):
        _next_at = now + IDLE_INTERVAL
        core.log("  [公会竞赛] 当前没有进行中的竞赛，稍后再看")
        _write_state(mine=[], quota=st.get("quota"), status=st.get("status"),
                     note="当前没有进行中的竞赛")
        if st.get("inRace") and not args.dry_run:
            page.evaluate(RACE_EXIT_JS)
        return 0
    if st.get("status") != 2:
        _next_at = now + IDLE_INTERVAL
        core.log(f"  [公会竞赛] 竞赛不在进行阶段（status={st.get('status')}），稍后再看")
        _write_state(mine=[], quota=st.get("quota"), status=st.get("status"),
                     note="竞赛不在进行阶段")
        if st.get("inRace") and not args.dry_run:
            page.evaluate(RACE_EXIT_JS)
        return 0

    # 参赛资格：本地数据只做参考，查不到记录时保持等待，绝不自动关闭开关；
    # 真正的「无资格」以服务端返回「没有参赛资格」为准（见下方任务列表分支）。
    if st.get("qual") is False:
        _next_at = now + 600.0
        _write_state(quota=st.get("quota"), status=st.get("status"),
                     note="暂未查到本赛期参赛记录，10 分钟后再确认")
        core.log("  [公会竞赛] 暂未查到本赛期参赛记录，10 分钟后再确认（不自动关闭开关）")
        return 0

    owned = _load_owned_flowers()
    # 没有材料/金币足够的鲜花可升级时，升级任务认领了也完不成，直接排除
    if not _upgrade_available(page):
        off.add(UPGRADE_TASK_TYPE)
        off_types = frozenset(off)

    ban = core.check_ban(page)
    if ban:
        core.note_ban(ban, "公会竞赛")
        return 0
    data = page.evaluate(RACE_TASKS_JS, 8000) or {}
    if not data.get("ok"):
        reason = data.get("reason") or "任务列表读取失败"
        core.log(f"  [公会竞赛] {reason}")
        _write_state(note=reason)
        if _NO_QUAL_TEXT in reason:
            # 服务端直接告知没有参赛资格：关闭开关，不再反复尝试
            _disable_switch(args, f"服务端提示「{reason}」")
            _write_state(mine=[], quota=st.get("quota"), status=st.get("status"),
                         note="本赛期没有参赛资格，已关闭公会竞赛开关")
            return 0
        if data.get("timeout"):
            core.note_rqst(False)   # 请求层挂死时交给主循环重载自愈
            _next_at = now + 30.0
        elif reason.startswith("任务列表读取失败"):
            core.note_denied("竞赛任务列表读取失败")
            _next_at = now + 60.0   # 服务端明确报错，稍后重试
        else:
            _next_at = now + 5.0    # 接口/场景未就绪，快速重试
        return 0

    tasks = data.get("tasks") or []
    core.note_rqst(True)        # 任务列表成功拿到回包，说明请求层正常，清掉无回包计数
    # 列表有变化（别人认领/放弃、自己提交后消失）时切 5 秒快档，及时抢退回的任务；
    # 自动接任务关闭时不抢新任务，不需要快档轮询
    sig = _list_sig(tasks)
    if auto_take and _last_list_sig is not None and sig != _last_list_sig:
        _start_fast("任务列表有变化")
    _last_list_sig = sig
    now_ms = data.get("now") or int(time.time() * 1000)
    my_uid = data.get("myUid") or 0
    mine_tasks = [t for t in tasks if my_uid and t.get("uid") == my_uid]
    # 认领中的任务写入快照，控制台「公会竞赛」卡片展示类型/剩余时间/进度
    _write_state(mine=mine_tasks, quota=st.get("quota"), status=st.get("status"), note="")
    ready, pending, picks, skipped = [], 0, [], {}

    # 本周可接任务已用完（剩余 0）：没有自己名下的任务时，整个竞赛模块直接停到
    # 下个赛季开始，不再刷新任务列表，也不再独占主循环
    if st.get("quota") == 0 and not mine_tasks:
        until = _next_season_start()
        _next_at = until
        _paused_ms_id = 0
        _plant_demand = {}
        core.log(f"  [公会竞赛] 本周可接任务已用完（剩余 0），竞赛任务暂停至 "
                 f"{datetime.fromtimestamp(until):%m-%d %H:%M}（下赛季开始）")
        _write_state(mine=[], quota=0, status=st.get("status"),
                     note="本周可接任务已用完")
        return 0

    # 已完成的任务立刻提交：不调用 finishTask 不会结算竞赛分，任务会一直挂着
    done_tasks = [t for t in tasks
                  if my_uid and t.get("uid") == my_uid
                  and (t.get("targetCnt") or 0) > 0
                  and (t.get("finishCnt") or 0) >= (t.get("targetCnt") or 0)]
    submitted = 0
    for t in done_tasks:
        if args.dry_run:
            core.log(f"  [公会竞赛] {_task_label(t)} 已完成，待提交（dry-run 不提交）")
            continue
        r = page.evaluate(RACE_FINISH_JS, t.get("msId")) or {}
        if r.get("ok"):
            submitted += 1
            core.log(f"  [公会竞赛] 已提交任务 {_task_label(t)}")
        else:
            core.log(f"  [公会竞赛] 提交 {_task_label(t)} 失败：{r.get('err') or '未知错误'}")
    if submitted and auto_take:
        _start_fast(f"已提交 {submitted} 个任务")

    if args.dry_run:
        ready = [t for t in tasks if (t.get("appearTime") or 0) <= now_ms]
        for t in ready:
            why = _skip_reason(t, owned, min_score, off_types, my_uid)
            if not why and _take_cooling(t):
                why = "认领失败冷却中"
            if not why and t.get("type") == FLOWER_ART_TASK_TYPE \
                    and not _art_available(page, t.get("flowerId") or 0):
                why = "花材不足，无法制作"
            core.log(f"  [公会竞赛] {_task_label(t)} → "
                     f"{'可认领' if not why else '跳过：' + why}")
            if not why:
                picks.append(t)
        core.log(f"  [公会竞赛] 任务 {len(tasks)} 个（已开出 {len(ready)}），"
                 f"满足条件 {len(picks)}，本周剩余 {st.get('quota')}"
                 + ("；自动接取任务已关闭，不认领" if not auto_take else ""))
        _next_at = 0.0
        return 0

    # 已有自己认领、还没完成的任务：暂停认领，等它完成/消失
    mine = [t for t in tasks
            if my_uid and t.get("uid") == my_uid
            and (t.get("finishCnt") or 0) < (t.get("targetCnt") or 0)]
    # 记录鲜花收获缺口，种花模块会优先把空地安排给这些花
    demand: dict[int, int] = {}
    for t in mine:
        if t.get("type") == FLOWER_TASK_TYPE:
            fid = t.get("flowerId") or 0
            left_cnt = (t.get("targetCnt") or 0) - (t.get("finishCnt") or 0)
            if fid > 0 and left_cnt > 0:
                demand[fid] = demand.get(fid, 0) + left_cnt
    _plant_demand = demand
    if mine:
        _next_at = time.time() + RACE_INTERVAL   # 60 秒后刷新进度，等它完成/消失
        _race_wake_at = _next_at
        # 认领中的鲜花任务如果是自己还没有的品种（例如在游戏里手动接的任务），
        # 明确提示用户确认，不要按缺省产量去猜着安排种植
        for t in mine:
            if t.get("type") != FLOWER_TASK_TYPE:
                continue
            fid = t.get("flowerId") or 0
            key = (t.get("msId"), fid)
            if fid and owned and fid not in owned and key not in _UNOWNED_WARNED:
                _UNOWNED_WARNED.add(key)
                core.log(f"  [公会竞赛] {_task_label(t)} 的鲜花 {fid} 还未拥有，"
                         f"请再次确认该鲜花种植任务，本轮不安排种植")
        upgraded = 0
        made = 0
        for t in mine:
            left_cnt = (t.get("targetCnt") or 0) - (t.get("finishCnt") or 0)
            if left_cnt <= 0:
                continue
            if t.get("type") == UPGRADE_TASK_TYPE:
                upgraded += _do_upgrades(page, left_cnt)
            elif t.get("type") == FLOWER_ART_TASK_TYPE:
                made += _do_flower_art(page, t.get("flowerId") or 0, left_cnt)
        mid = mine[0].get("msId")
        if mid != _paused_ms_id:      # 只在首次发现/切换任务时提示
            _paused_ms_id = mid
            core.log(f"  [公会竞赛] 已有认领中的任务 {_task_label(mine[0])}"
                     f"（{mine[0].get('finishCnt') or 0}/"
                     f"{mine[0].get('targetCnt') or 0}），暂停认领，继续轮询监测")
        return upgraded + made

    if _paused_ms_id:
        if auto_take:
            core.log("  [公会竞赛] 认领中的任务已完成或消失，恢复竞争新任务")
        _paused_ms_id = 0

    # 自动接取任务关闭：手上没有进行中的任务时，只保持低频刷新，等用户手动接的任务
    # 或服务端下发的任务出现，方便继续完成/提交，但绝不发认领请求
    if not auto_take:
        if not _auto_take_off_logged:
            _auto_take_off_logged = True
            core.log("  [公会竞赛] 自动接取任务已关闭：只完成/提交已认领的任务，不认领新任务")
        _plant_demand = {}
        _race_wake_at = now + RACE_INTERVAL
        _next_at = _race_wake_at
        _write_state(mine=[], quota=st.get("quota"), status=st.get("status"),
                     note="自动接取任务已关闭，不认领新任务")
        return submitted

    ready = [t for t in tasks if (t.get("appearTime") or 0) <= now_ms]
    pending = len(tasks) - len(ready)
    picks, skipped = [], {}
    for t in ready:
        why = _skip_reason(t, owned, min_score, off_types, my_uid)
        if not why and _take_cooling(t):
            why = "认领失败冷却中"
        if not why and t.get("type") == FLOWER_ART_TASK_TYPE \
                and not _art_available(page, t.get("flowerId") or 0):
            why = "花材不足，无法制作"
        if why:
            key = "鲜花未拥有" if (why.startswith("鲜花") and why.endswith("未拥有")) else why
            skipped[key] = skipped.get(key, 0) + 1
        else:
            picks.append(t)
    picks.sort(key=lambda x: -(x.get("score") or 0))

    next_ms = _next_appear_ms(tasks)
    left = (next_ms - now_ms) / 1000.0 if next_ms else None

    # 任务列表自带 appearTime（服务端下发），不需要在倒计时期间反复拉列表：
    # 按本地倒计时睡到开出点，到点才拉一次任务列表并立即认领。
    if not picks and next_ms:
        _schedule_by_appear(next_ms, now_ms)
        if next_ms != _wake_target_ms or time.time() - _wake_log_at >= SUMMARY_LOG_SEC:
            _wake_target_ms = next_ms
            _wake_log_at = time.time()
            mode = (f"{int(FAST_POLL)} 秒快档" if time.time() < _fast_until
                    else f"{int(RACE_LIST_REFRESH)} 秒基线")
            core.log(f"  [公会竞赛] 最近任务 {core.fmt_secs(int(max(0, left)))} 后开出，"
                     f"本地倒计时等待（{mode}刷新）")
        return submitted

    if not picks:
        # 没有待开出的任务：5 分钟拉一次，等别人提交后刷出的新任务
        _schedule_by_appear(0, now_ms)
    else:
        _race_wake_at = 0.0
    quota = st.get("quota")
    # 有可认领任务时必打；否则最多 10 分钟打一次摘要，避免每轮刷屏
    if picks or time.time() - _last_summary_at >= SUMMARY_LOG_SEC:
        _last_summary_at = time.time()
        core.log(f"  [公会竞赛] 刷新任务列表（阈值 >{min_score} 分）：任务 {len(tasks)} 个，已开出 {len(ready)}，"
                 f"倒计时 {pending}，满足条件 {len(picks)}"
                 + (f"，本周剩余 {quota}" if quota is not None else "")
                 + (f"，最近 {core.fmt_secs(int(max(0, left)))} 后开出" if left is not None else "")
                 + ("；跳过：" + "，".join(f"{k} {v}" for k, v in skipped.items()) if skipped else ""))

    if not picks:
        return submitted
    if quota is not None and quota <= 0:
        core.log("  [公会竞赛] 本周可接任务已用完，跳过认领")
        _next_at = now + IDLE_INTERVAL
        return submitted

    # 纯接口认领：不打开任务面板、不点格子、不切场景。
    # 按分数顺序一次连试前几个候选，抢到即停（一次只占一个任务）。
    ids = [p["msId"] for p in picks[:3]]
    results = page.evaluate(RACE_TAKE_JS, ids) or []
    core.note_rqst(not any(r.get("err") == "超时" for r in results))
    by_id = {t["msId"]: t for t in picks}
    acted = 0
    for r in results:
        t = by_id.get(r.get("msId"))
        if r.get("ok"):
            acted += 1
            _paused_ms_id = r.get("msId")   # 下一轮不再重复提示已认领
            _TAKE_FAIL_AT.pop(r.get("msId"), None)
            # 刚认领成功时先按任务本身记录缺口，下一轮刷新会以服务端数据为准
            if t and t.get("type") == FLOWER_TASK_TYPE:
                fid = t.get("flowerId") or 0
                left_cnt = (t.get("targetCnt") or 0) - (t.get("finishCnt") or 0)
                if fid > 0 and left_cnt > 0:
                    _plant_demand = {fid: left_cnt}
            core.log(f"  [公会竞赛] 已认领 {_task_label(t) if t else r.get('msId')}")
            if t:
                # 认领成功立刻刷新快照，控制台马上能看到任务类型/剩余时间/进度
                _write_state(mine=[t], quota=st.get("quota"),
                             status=st.get("status"), note="")
        else:
            mid = r.get("msId")
            err = str(r.get("err") or "")
            if _NO_QUAL_TEXT in err:
                # 服务端明确判定本赛期没有参赛资格（例如公会未报名）：
                # 关闭「公会竞赛」开关，等玩家重新获得资格后再手动打开
                _disable_switch(args, f"认领失败：{err}")
                _write_state(mine=[], quota=st.get("quota"),
                             status=st.get("status"),
                             note="本赛期没有参赛资格，已关闭公会竞赛开关")
                break
            if mid:
                _TAKE_FAIL_AT[mid] = time.time() + _TAKE_FAIL_TTL
            core.log(f"  [公会竞赛] 认领失败 {_task_label(t) if t else r.get('msId')}："
                     f"{r.get('err') or '未知错误'}（{int(_TAKE_FAIL_TTL)} 秒内不再重试）")
    # 认领成功后 60 秒再拉一次列表，既能看到任务进度，也不会高频请求
    if acted:
        core.log("  [公会竞赛] 认领成功，暂停竞赛任务直到该任务完成")
        _start_fast("认领任务后")
    _race_wake_at = time.time() + RACE_INTERVAL
    _next_at = _race_wake_at

    return acted + submitted
