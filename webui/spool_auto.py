#!/usr/bin/env python3
"""《梳丝引线》自动游玩 —— 通过 CDP 注入页面内托管控件

由 Web 控制台「游戏」页签调用，也可直接命令行：
    .venv/bin/python webui/spool_auto.py start
    .venv/bin/python webui/spool_auto.py stop
    .venv/bin/python webui/spool_auto.py status

依赖：Chrome 以 --remote-debugging-port=9222 运行，且已打开游戏页
（挂机 game_auto.py 用的就是同一个浏览器）。
输出：最后一行 JSON，供 server.py 解析。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENGINE = ROOT / "spool_engine.js"
CDP = "http://127.0.0.1:9222"

ENTER_JS = r"""(() => {
  const G = window.G;
  if (!G || !G.GameSpoolUT) return { ok: false, error: "游戏未加载完成" };
  let has = false;
  (function w(n) { if (n.name === "PActScene") has = true; (n.children || []).forEach(w); })(cc.director.getScene());
  if (!has) {
    try { G.uiStack.push("PActScene", { data: { id: 6024 } }); } catch (e) { return { ok: false, error: "进入活动失败：" + e }; }
    return { ok: true, entered: true };
  }
  return { ok: true, entered: false };
})()"""

CHECK_JS = r"""(() => {
  let layer = null, panel = null;
  (function w(n) {
    if (n.name === "module_ActSpoolMainLayer") layer = n;
    if (n.name === "module_ActSpoolPanel") panel = n;
    (n.children || []).forEach(w);
  })(cc.director.getScene());
  return { ok: true, layer: !!layer, panel: !!panel };
})()"""

BEGIN_JS = r"""(() => {
  let layer = null, panel = null;
  (function w(n) {
    if (n.name === "module_ActSpoolMainLayer") layer = n;
    if (n.name === "module_ActSpoolPanel") panel = n;
    (n.children || []).forEach(w);
  })(cc.director.getScene());
  if (layer) return { ok: true, layer: true };
  if (!panel) return { ok: false, error: "未找到活动面板" };
  const wg = panel.components && panel.components.find(c => c.__classname__ === "Wgt");
  const px = wg && wg._proxy;
  if (!px || !px._tap_btn_begin) return { ok: false, error: "活动面板未就绪" };
  try { px._tap_btn_begin(); } catch (e) { return { ok: false, error: "开始失败：" + e }; }
  return { ok: true, layer: false };
})()"""

STATUS_JS = r"""(() => {
  const b = window.__sxBot;
  let scene = "";
  try { scene = cc.director.getScene() ? cc.director.getScene().name : ""; } catch (e) {}
  if (!b) return { ok: true, running: false, scene };
  const s = b.status();
  s.ok = true;
  s.scene = scene;
  return s;
})()"""

STOP_JS = r"""(() => {
  if (window.__sxBot) { window.__sxBot.stop(); return { ok: true, running: false }; }
  return { ok: true, running: false, note: "未在运行" };
})()"""


def _connect():
    from playwright.sync_api import sync_playwright

    p = sync_playwright().start()
    b = p.chromium.connect_over_cdp(CDP)
    pages = [pg for c in b.contexts for pg in c.pages]
    pg = next((x for x in pages if "wanyiwan" in x.url), None)
    if pg is None:
        p.stop()
        raise RuntimeError("未找到游戏页面，请先在浏览器打开游戏")
    sess = pg.context.new_cdp_session(pg)
    ctxs = {}
    sess.on("Runtime.executionContextCreated",
            lambda ev: ctxs.__setitem__(ev["context"]["id"], ev["context"]))
    sess.send("Runtime.enable")
    tree = sess.send("Page.getFrameTree")
    fid = [None]

    def walk(t):
        f = t["frame"]
        if "gameIframe" in f["url"]:
            fid[0] = f["id"]
        for c in t.get("childFrames", []):
            walk(c)

    walk(tree["frameTree"])
    time.sleep(0.4)
    ctx = None
    for c in ctxs.values():
        if not c.get("name") and c.get("auxData", {}).get("frameId") == fid[0]:
            ctx = c["id"]
            break
    if ctx is None:
        p.stop()
        raise RuntimeError("游戏帧未就绪，请等游戏加载完再试")
    return p, sess, ctx


def _ev(sess, ctx, js):
    r = sess.send("Runtime.evaluate", {
        "expression": js, "contextId": ctx,
        "returnByValue": True, "awaitPromise": True,
    })
    res = r.get("result", {})
    if res.get("subtype") == "error":
        raise RuntimeError(res.get("description") or "页面脚本执行失败")
    return res.get("value")


def cmd_status() -> dict:
    p, sess, ctx = _connect()
    try:
        return _ev(sess, ctx, STATUS_JS) or {"ok": True, "running": False}
    finally:
        p.stop()


def cmd_stop() -> dict:
    p, sess, ctx = _connect()
    try:
        return _ev(sess, ctx, STOP_JS) or {"ok": True}
    finally:
        p.stop()


def cmd_start() -> dict:
    p, sess, ctx = _connect()
    try:
        r = _ev(sess, ctx, ENTER_JS)
        if not r or not r.get("ok"):
            return r or {"ok": False, "error": "进入活动失败"}
        time.sleep(2.0)

        # 等活动面板加载出来（最多约 12 秒）
        panel = False
        for _ in range(8):
            st = _ev(sess, ctx, CHECK_JS) or {}
            if st.get("layer"):
                break
            if st.get("panel"):
                panel = True
                break
            time.sleep(1.5)
        if not panel:
            st = _ev(sess, ctx, CHECK_JS) or {}
            if not st.get("layer"):
                return {"ok": False, "error": "活动面板未加载，请稍后重试"}

        # 打开游戏层（最多点两次「开始」）
        for _ in range(2):
            st = _ev(sess, ctx, CHECK_JS) or {}
            if st.get("layer"):
                break
            if not st.get("panel"):
                time.sleep(1.5)
                continue
            _ev(sess, ctx, BEGIN_JS)
            for _ in range(8):
                time.sleep(1.2)
                st = _ev(sess, ctx, CHECK_JS) or {}
                if st.get("layer"):
                    break
        st = _ev(sess, ctx, CHECK_JS) or {}
        if not st.get("layer"):
            return {"ok": False, "error": "游戏层未打开，请确认体力/活动状态"}

        engine = ENGINE.read_text("utf-8")
        _ev(sess, ctx, engine)
        _ev(sess, ctx, "window.__sxBot.start({maxRounds:1,maxMoves:400,useSkill:true})")
        time.sleep(1.0)
        out = _ev(sess, ctx, STATUS_JS) or {"ok": True, "running": True}
        out["msg"] = "已开始自动游玩"
        return out
    finally:
        p.stop()


def main() -> int:
    action = (sys.argv[1] if len(sys.argv) > 1 else "status").strip()
    try:
        if action == "start":
            out = cmd_start()
        elif action == "stop":
            out = cmd_stop()
        else:
            out = cmd_status()
    except Exception as e:
        out = {"ok": False, "error": str(e)}
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
