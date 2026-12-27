#!/usr/bin/env python3
"""我的花园世界 —— 自动挂机入口（Cocos 注入版）

原理：不截图、不做图像识别。用 CDP 连上已登录的 Chrome，在游戏 iframe 里
直接访问 Cocos 场景节点/控制器，调用游戏自带接口完成各项操作。

功能模块：
    garden.py           1. 种花、浇花、收花（含地块品种记忆）
    water_drops.py      1.1 我的水滴：缺水多于水滴时收水桶（含广告 +30 滴）
    flower_shop.py      2. 花卉上架售卖
    pearl.py            3. 珍珠采集位空缺时雇人（不自动收取珍珠）
    customer_orders.py  4. 顾客订单
    resident_orders.py  5. 居民订单（绸缎/建材/普通单，含广告解锁）
    team_orders.py      5.1 居民团体单（接单 → 等 50 秒 → 领奖 → 放弃再来一单）
    guild.py            6. 公会鲜花种植（每 2 小时「全部收获」）
    ad_close.py         7. 每日广告弹窗（勾选「今日不再提示」后关闭）
    fml_race.py         8. 公会竞赛（自动认领高分鲜花任务）
    welfare.py          9. 福利宝箱（有次数就领取随机福利）
    feast.py            10. 巧手烹糕（感恩活动里的小游戏，按控制台设置制作）
    core.py             公共基础设施：CDP 连接、日志、场景切换、看护

用法：
    ./run.sh start                 # 后台常驻（推荐，自带崩溃重启；Chrome 未开时自动拉起）
    ./run.sh stop                  # 停止
    ./run.sh status                # 查看状态
    ./run.sh log                   # 实时日志
    python3 game_auto.py --dry-run # 只看状态，不做任何操作
    python3 game_auto.py --once    # 前台跑一轮
    python3 game_auto.py           # 前台常驻（Ctrl+C 停）
    python3 game_auto.py --flower 23630   # 空地想种指定花 id（覆盖缺省花）
    python3 game_auto.py --default-flower 23632  # 登录时空地补种的缺省花（默认水蓝球根海棠）
    python3 game_auto.py --no-water       # 关掉自动浇水
    python3 game_auto.py --no-orders      # 关掉顾客订单
    python3 game_auto.py --no-residents   # 关掉居民订单
    python3 game_auto.py --no-team        # 关掉居民团体单
    python3 game_auto.py --no-guild       # 关掉公会鲜花收获
    python3 game_auto.py --no-race        # 关掉公会竞赛任务认领
    python3 game_auto.py --no-ads         # 关掉每日广告弹窗自动关闭
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sys
import threading
import time

import config
import core
import customer_orders
import feast
import fml_race
import flower_shop
import garden
import guild
import pearl
import resident_orders
import shop
import team_orders
import water_drops
import frd_steal
import share_rewards
import welfare
from ad_close import (do_close_ads, do_close_kick, do_close_page_tips,
                      do_close_tips, do_close_wish)


def _on_stop(signum, frame):
    core.STOP = True
    core.log(f"收到停止信号 {signum}，本轮结束后退出")


def add_bool_flag(ap: argparse.ArgumentParser, name: str, default: bool, help_: str) -> None:
    """加一对 --name / --no-name 开关。

    macOS 10.15 自带的 Python 3.8 没有 argparse.BooleanOptionalAction（3.9 才引入），
    用它会让程序启动即崩，所以这里手工实现等价行为。
    """
    # 统一成命令行连字符、属性下划线的写法，避免 --water-drops / args.water_drops 对不上
    flag = name.replace("_", "-")
    dest = flag.replace("-", "_")
    ap.add_argument(f"--{flag}", dest=dest, action="store_true", default=default, help=help_)
    ap.add_argument(f"--no-{flag}", dest=dest, action="store_false", help=f"关闭：{help_}")


def reconnect(sess, args):
    """断线后立刻重连：重载游戏页并回到主场景，成功返回新 page，失败返回 None"""
    try:
        page = sess.ensure()
        if not core.recover(page):
            core.log("断线重连未成功，下一轮继续尝试", mod="自愈")
            return None
        return page
    except Exception as e:
        core.log(f"断线重连异常：{e!r}", mod="自愈")
        sess.reset()
        return None


def wait_next_round(page, seconds: float, check_every: float = 5.0) -> str:
    """轮询间隔等待；期间每 check_every 秒查一次顶号/断线，命中则提前返回。

    返回："kick" 顶号、"down" 断线、"" 等待结束。顶号检测间隔与断线一致（5 秒），
    避免被踢后还要等完整一轮（30 秒）才发现。
    """
    end = time.time() + seconds
    while not core.STOP and time.time() < end:
        core.sleep(min(check_every, max(0.0, end - time.time())))
        if core.STOP:
            return ""
        do_close_page_tips(page)     # 等待期间平台「温馨提示」也要点掉，别等下一轮
        if do_close_kick(page):
            return "kick"
        if core.network_down(page):
            return "down"
    return ""


# 被顶下线后的恢复：手动实测「点启动看到界面重载 → 点停止 → 等界面加载完 → 再点启动」
# 比一直连着等主界面快。原因：加载期间客户端还在点「开始游戏」/读场景，会打断平台的包下载
# 和场景压栈（多点一下还会再压入一个贴图残缺的 PHomeScene），120s 的点击冷却又把卡顿放大。
KICK_DETACH_SEC = core.DETACH_WAIT_SEC     # 30s/次，最坏 3 次 = 90s
KICK_DETACH_TRIES = core.DETACH_WAIT_TRIES


def detach_reconnect(sess, page, wait_sec: float = KICK_DETACH_SEC,
                     tries: int = KICK_DETACH_TRIES):
    """断开等待法：重载游戏页 → 断开连接让页面自己加载 → 重连确认主场景。

    对应手动操作：点「启动」看到游戏界面重启 → 点「停止」→ 等加载完 → 再点「启动」。
    返回进入主场景的新 page，失败返回 None。
    """
    try:
        page.reload(wait_until="commit", timeout=20000)
    except Exception as e:
        core.log(f"重载触发失败（继续断开等待）：{e!r}", mod="自愈")
    sess.reset()                     # 相当于点「停止」：加载期间不去抢页面
    for i in range(1, tries + 1):
        core.log(f"已断开连接，等游戏界面自己加载 {wait_sec:.0f}s（第 {i}/{tries} 次）…",
                 mod="自愈")
        core.sleep(wait_sec)
        if core.STOP:
            return None
        try:
            new_page = sess.ensure()  # 相当于再点「启动」
        except Exception as e:
            core.log(f"第 {i} 次重连异常：{e!r}", mod="自愈")
            continue
        if core.wait_home(new_page, 20):
            return new_page
        core.log(f"第 {i} 次重连后仍未进主场景", mod="自愈")
    return None


def recover_kick(sess, page, args):
    """顶号恢复：先走断开等待法，失败才回退完整重启 Chrome。

    返回 (page, synced)；synced 表示是否需要重新做启动数据同步。
    """
    t0 = time.time()
    if args.dry_run:
        return page, False
    new_page = detach_reconnect(sess, page)
    if new_page is None:
        core.log("断开等待法未成功，回退为完整重启 Chrome", mod="自愈")
        new_page = core.restart_browser(sess)
    if new_page is None:
        try:
            new_page = sess.ensure()
        except Exception as e:
            core.log(f"重连失败，下一轮继续尝试：{e!r}", mod="自愈")
            return None, False
    core.note_rqst(True)
    core.log(f"顶号恢复完成，耗时 {time.time() - t0:.1f}s", mod="自愈")
    return new_page, True


# 平台下载游戏包 + 游戏预加载都可能比较慢：iframe 缺失先等 2.5 分钟再判定卡住，
# 避免每轮都重载把下载进度反复清零
IFRAME_GRACE_SEC = 150
# 夜间收获唤醒的最小间隔：到点就收，但失败时不至于 5 秒一次空转刷写请求
NIGHT_WAKE_MIN = 20.0
# 引擎（cc）已就绪但游戏逻辑 G 没初始化：界面永远不会出来，超过这个时间就重载页面
NO_GAME_GRACE_SEC = 90
# 同一加载阶段（等 cc / 预加载 / 开始游戏界面）停留超过 10 分钟视为卡死：
# 正常冷启动实测「预加载 ~3 分钟 + 点开始后加载 ~5 分钟」，留足余量
BOOT_STALL_SEC = 600


# 账户基础数据：金币(11)、元宝(1)、水滴(7)、加速卡(1001)、顾客单在栏数量
ACCOUNT_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  const u = G && G.usrCtrl;
  if (!u) return { ok: false };
  const n = (i) => { try { return Number(u.getItemNum(i) || 0); } catch (e) { return 0; } };
  let customer = 0;
  try {
    const om = G.orderCustomerCtrl && G.orderCustomerCtrl.d && G.orderCustomerCtrl.d.orderMap;
    customer = om ? Object.keys(om).length : 0;
  } catch (e) {}
  return { ok: true, water: n(7), coin: n(11), yuanbao: n(1), card: n(1001),
           customer: customer };
}
"""


def sync_startup(page, args) -> bool:
    """挂机启动后同步一次基础数据（读取失败时返回 False，下一轮再试）。

    覆盖：金币/元宝/水滴/加速卡、地块概况、鲜花等级与库存、今日全部加速次数、
    广告加成剩余时间、免费元宝礼包、居民单今日完成数、顾客单在栏数量。
    """
    try:
        acc = page.evaluate(ACCOUNT_JS) or {}
    except Exception:
        acc = {}
    if not acc.get("ok"):
        return False

    lands = (garden.read_lands(page).get("lands") or [])
    total = len(lands)
    if not total:
        return False        # 主场景/地块数据未就绪，下一轮再试，避免写入空的缺水数
    empty = sum(1 for x in lands if x["state"] == 0)
    dry = sum(1 for x in lands if x["state"] == 1)
    growing = sum(1 for x in lands if x["state"] == 2)
    mature = sum(1 for x in lands if garden.is_mature(x))
    garden.write_land_total(total)
    try:
        garden.write_land_usage(lands)
    except Exception as e:
        core.log(f"启动同步：地块使用情况刷新失败：{e!r}", mod="鲜花种植")

    water = {}
    try:
        water = water_drops.write_snapshot(page, dry) or {}
    except Exception as e:
        core.log(f"启动同步：水滴状态刷新失败：{e!r}", mod="我的水滴")
    try:
        garden.sync_speed_state(page)
    except Exception as e:
        core.log(f"启动同步：加速状态刷新失败：{e!r}", mod="鲜花种植")
    gift = {}
    try:
        shop.poll_state(page)
        gift = shop.read_state()
    except Exception as e:
        core.log(f"启动同步：元宝礼包状态刷新失败：{e!r}", mod="我的商城")
    bonus = {}
    try:
        bonus = resident_orders.write_bonus_snapshot(page)
    except Exception as e:
        core.log(f"启动同步：加成状态刷新失败：{e!r}", mod="居民订单")
    flower = {}
    try:
        flower = garden.sync_flower_stats(page, int(getattr(args, "plant_under", 0) or 0))
    except Exception as e:
        core.log(f"启动同步：鲜花数据刷新失败：{e!r}", mod="我的鲜花")
    orders = {}
    try:
        orders = resident_orders.today_finished(page)
        resident_orders.write_counts_snapshot(page, args)
    except Exception:
        pass

    sp = garden.read_speed_state()
    used = int(sp.get("share_used") or 0)
    limit = int(sp.get("share_limit") or garden.SPEED_SHARE_LIMIT)
    cap = int(water.get("cap") or 65)
    core.log(f"启动同步：金币 {acc.get('coin', 0):,} · 元宝 {acc.get('yuanbao', 0):,}"
             f" · 水滴 {water.get('water', acc.get('water', 0))}/{cap}"
             f" · 加速卡 {acc.get('card', 0):,} 张（全部加速剩 {max(0, limit - used)}/{limit}）")
    need_txt = f"，待补 {flower['need']} 种" if int(flower.get("need") or 0) else ""
    core.log(f"启动同步：地块 {total}：空 {empty} / 缺水 {dry} / 生长 {growing} / 可收 {mature}"
             f" · 鲜花 {flower.get('total', 0)} 种"
             f"（成熟时间刷新 {flower.get('updated', 0)} 种{need_txt}）")
    if bonus.get("active"):
        btxt = f"剩余 {core.fmt_secs(int(bonus.get('remainSec') or 0))}"
    else:
        btxt = "未生效"
    core.log(f"启动同步：加成 {btxt}"
             f" · 免费元宝礼包 {gift.get('hasBuy', 0)}/{gift.get('buyLimit', 4)}"
             f"（今日 +{int(gift.get('today_gain') or 0)}）"
             f" · 居民单今日 普通 {orders.get('normal', 0)}"
             f" / 绸缎 {orders.get('satin', 0)} / 建材 {orders.get('decorate', 0)}"
             f" / 团体 {orders.get('team', 0)}"
             f" · 顾客单在栏 {acc.get('customer', 0)}")
    return True


def _cfg_mtime(path: str) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def night_active(args) -> bool:
    """当前是否处于夜间低写入时段（支持跨零点，例如 23:00-07:00）"""
    if not getattr(args, "night", False):
        return False
    start = config.parse_hhmm(getattr(args, "night_start", "00:00"))
    end = config.parse_hhmm(getattr(args, "night_end", "07:00"))
    if start is None or end is None or start == end:
        return False
    local = time.localtime()
    cur = local.tm_hour * 60 + local.tm_min
    return start <= cur < end if start < end else (cur >= start or cur < end)


def _hot_reload_config(args) -> None:
    """控制台保存配置后不重启进程，下一轮直接热更新。

    重启进程会断掉 CDP，重连时 Chrome 的 ws 握手偶尔会卡死，最后只能重启浏览器，
    游戏页要重载 30~60 秒——所以配置改成热更新。
    """
    path = getattr(args, "config", None)
    if not path:
        return
    mt = _cfg_mtime(path)
    if not mt or mt == getattr(args, "_cfg_mtime", 0):
        return
    args._cfg_mtime = mt
    try:
        cfg, cfg_errors = config.validate(config.load(path))
    except Exception as e:
        core.log(f"热更新配置失败，继续用旧配置：{e!r}", mod="系统")
        return
    for k, v in (cfg_errors or {}).items():
        core.log(f"配置项 {k} 不合法（{v}），已按默认值运行", mod="系统")
    config.apply(args, cfg, sys.argv[1:])
    core.log(f"配置已热更新：轮询 {args.interval:g}s，"
             f"种植={'开' if args.garden else '关'}，"
             f"顾客单={args.order_max}，居民单={args.resident_order_max}，"
             f"竞赛阈值>{args.race_score}"
             + (f"，夜间 {args.night_start}-{args.night_end}"
                f"（夜间轮询 {args.night_interval:g}s，限制非必要写请求）" if args.night else ""), mod="系统")


def main() -> int:
    ap = argparse.ArgumentParser(description="我的花园世界 自动挂机")
    ap.add_argument("--config", default="config.json",
                    help="读取页面保存的 config.json（命令行显式参数优先）")
    ap.add_argument("--dry-run", action="store_true", help="只读状态，不做操作")
    ap.add_argument("--once", action="store_true", help="只跑一轮")
    ap.add_argument("--interval", type=float, default=30, help="轮询间隔秒，默认 30")
    ap.add_argument("--flower", type=int, default=None, help="空地想种的花 id（覆盖缺省花）")
    ap.add_argument("--default-flower", type=int, default=garden.DEFAULT_FLOWER_ID,
                    help=f"登录时空地补种的缺省花 id，默认 {garden.DEFAULT_FLOWER_ID}"
                         f"（{garden.DEFAULT_FLOWER_NAME}）")
    add_bool_flag(ap, "garden", True, "基础种植（收获 / 补种 / 浇水）")
    add_bool_flag(ap, "water", True, "自动浇水")
    add_bool_flag(ap, "water_drops", True,
                  "我的水滴：缺水多于水滴时自动收水桶（随机 3~7 滴）")
    add_bool_flag(ap, "water_ad", True, "收水桶触发广告时自动看广告拿 30 滴")
    add_bool_flag(ap, "water_free", True, "河运送水人：11-14、17-21 点自动领 30 滴")
    ap.add_argument("--order-max", type=int, default=3, help="单轮最多处理几个顾客单")
    add_bool_flag(ap, "orders", True, "自动制作顾客单")
    add_bool_flag(ap, "racks", True, "自动花架收金币/上架")
    ap.add_argument("--rack-num", type=int, default=0, help="每台上架数量，0 = 用游戏配置")
    ap.add_argument("--rack-art", type=int, default=0, help="指定上架的花艺 id，0 = 自动选")
    ap.add_argument("--rack-ad-on", choices=["auto", "high", "low"], default="auto",
                    help="广告加成有效时的上架策略")
    ap.add_argument("--ad-mode", choices=["auto", "yes", "no"], default="auto",
                    help="广告特权判定：auto=自动检测，yes/no=强制有效/无效")
    ap.add_argument("--ad-minutes", type=int, default=0, help="手动指定广告特权剩余分钟数（>0 时优先）")
    add_bool_flag(ap, "pearls", True, "珍珠采集位空缺时雇人，不自动收取珍珠")
    ap.add_argument("--pearl-source", choices=["friend", "world"], default="world",
                    help="珍珠雇佣来源：friend=好友，world=世界")
    ap.add_argument("--pearl-max-hire", type=int, default=3, help="单轮最多雇佣几个玩家")
    ap.add_argument("--pearl-draw-budget", type=int, default=10000,
                    help="每次点击「珍珠抽奖」的预算（珍珠）")
    add_bool_flag(ap, "frd_steal", False,
                  "摘取好友鲜花：好友地块成熟（出现「手」形图标）时摘取品质最好的若干块")
    ap.add_argument("--frd-steal-lands", type=int, default=10, help="每个好友摘取块数")
    ap.add_argument("--frd-steal-friends", type=int, default=5, help="单次最多好友数")
    ap.add_argument("--frd-steal-gap-min", type=float, default=8.0, help="好友间隔下限秒")
    ap.add_argument("--frd-steal-gap-max", type=float, default=12.0, help="好友间隔上限秒")
    add_bool_flag(ap, "share_reward", True,
                  "分享奖励：等级提升/新花艺/培育成功的纯分享奖励自动领取（元宝+5 水滴+5 金币+1000）")
    ap.add_argument("--share-reward-max", type=int, default=2, help="单轮最多领取几条分享奖励")
    ap.add_argument("--share-reward-gap-min", type=float, default=15.0, help="分享奖励间隔下限秒")
    ap.add_argument("--share-reward-gap-max", type=float, default=20.0, help="分享奖励间隔上限秒")
    add_bool_flag(ap, "feast", True, "巧手烹糕：控制台点「开始制作」后进活动完成小游戏")
    ap.add_argument("--feast-times", type=int, default=3,
                    help="巧手烹糕本次制作次数，0=材料用完为止")
    ap.add_argument("--feast-reserve", type=int, default=0,
                    help="巧手烹糕保留的材料份数（低于该数就停止）")
    add_bool_flag(ap, "residents", True, "自动交付居民订单")
    ap.add_argument("--resident-order-max", type=int, default=3, help="居民单单轮最多交付几个")
    ap.add_argument("--resident-types", default="satin,decorate,normal,team",
                    help="启用的居民单类型，逗号分隔：satin/decorate/normal/team")
    add_bool_flag(ap, "team", True,
                  "居民团体单：开始接单 → 等待到期 → 领取奖励 → 放弃「再来一单」")
    add_bool_flag(ap, "guild", True, "公会鲜花种植：定时进公会点「全部收获」")
    ap.add_argument("--guild-interval", type=int, default=120, help="公会收获间隔分钟，默认 120")
    add_bool_flag(ap, "race", True,
                  "公会竞赛：按执行时段自动认领高分、无人认领/升级且鲜花已拥有的任务")
    add_bool_flag(ap, "race_auto_take", True,
                  "公会竞赛：自动接取竞赛任务；关闭后照常完成/提交已接任务，但不认领新任务")
    ap.add_argument("--race-score", type=int, default=fml_race.SCORE_MIN,
                    help=f"公会竞赛只认领分值大于该值的任务，默认 {fml_race.SCORE_MIN}")
    ap.add_argument("--race-types", default="3036,3016,3006,3023,3035,3030,3034",
                    help="允许认领的竞赛任务类型（逗号分隔的系统类型 id）")
    ap.add_argument("--race-window", default="周二 09:00 – 周日 21:00",
                    help="竞赛执行时段，格式：周二 09:00 – 周日 21:00")
    add_bool_flag(ap, "ads", True, "自动勾选「今日不再提示」并关闭每日广告弹窗")
    add_bool_flag(ap, "ads-daily", True, "处理每日广告弹窗")
    add_bool_flag(ap, "ads-notice", True, "处理活动/公告弹窗")
    add_bool_flag(ap, "ads-wish", True, "处理每日祈愿")
    add_bool_flag(ap, "map-lock", False,
                  "锁定主界面地块拖动（防止鼠标拖动地图；默认关闭）")
    ap.add_argument("--max-actions", type=int, default=40, help="单轮最多动作数")
    ap.add_argument("--batch-min", type=int, default=2, help="目标数达到多少块时走批量操作，默认 2")
    ap.add_argument("--batch-gap", type=int, default=400,
                    help="批量种植/浇水时每块之间的间隔毫秒，默认 400（20ms 连发会触发服务端限流）")
    ap.add_argument("--harvest-gap", type=int, default=400,
                    help="批量收花时每块之间的间隔毫秒，默认 400")
    ap.add_argument("--free-speedup", type=int, default=garden.FREE_SPEEDUP_SEC,
                    help=f"剩余时间 ≤N 秒时自动免费加速，0=关闭（默认 {garden.FREE_SPEEDUP_SEC}）")
    ap.add_argument("--plant-under", type=int, default=0,
                    help="补库存模式：仓库数量低于该值的鲜花优先补种，0=关闭")
    ap.add_argument("--plant-layout", default="",
                    help='布局登记 JSON：[{"fid":23632,"plots":32}, ...]')
    ap.add_argument("--plant-mode", choices=["layout", "stock"], default="layout",
                    help="种植模式：layout=布局登记，stock=补库存")
    ap.add_argument("--default-mode", choices=["flower", "empty"], default="flower",
                    help="补库存补满后剩余空地：flower=种缺省花，empty=保留空地")
    ap.add_argument("--jitter", type=float, default=0.8, help="动作间隔随机抖动下限秒")
    args = ap.parse_args()

    # 列表类参数先规范化，再由配置文件覆盖（页面保存的配置优先于 argparse 默认值）
    args.resident_types = [x for x in str(args.resident_types).split(",") if x]
    args.race_types = [int(x) for x in str(args.race_types).split(",") if x.strip().isdigit()]
    args.layout_plan = []
    # 夜间低写入默认值：配置文件缺失或未带 --config 时也要有确定行为
    args.night = True
    args.night_start = "00:00"
    args.night_end = "07:00"
    args.night_interval = 240.0
    args.night_plant = args.night_orders = True
    args.night_guild = True      # 公会种植是 2 小时一次的纯接口收获，夜间照常跑
    args.night_race = False      # 公会竞赛夜间仍暂停，写操作推迟到白天
    args.night_rack = args.night_daily = True
    args.night_biz = args.night_ads = True
    args.night_game = False
    if args.plant_layout:
        try:
            args.layout_plan = json.loads(args.plant_layout)
        except Exception as e:
            core.log(f"布局登记参数解析失败，已忽略：{e!r}")
    if args.config:
        cfg, cfg_errors = config.validate(config.load(args.config))
        if cfg_errors:
            for k, v in cfg_errors.items():
                core.log(f"配置项 {k} 不合法（{v}），已按默认值运行")
        config.apply(args, cfg, sys.argv[1:])
        core.log(f"已载入配置 {args.config}：轮询 {args.interval:g}s，"
                 f"种植={'开' if args.garden else '关'}，"
                 f"顾客单={args.order_max}，居民单={args.resident_order_max}，"
                 f"竞赛阈值>{args.race_score}"
                 + (f"，夜间 {args.night_start}-{args.night_end}"
                    f"（夜间轮询 {args.night_interval:g}s，限制非必要写请求）" if args.night else ""))
        args._cfg_mtime = _cfg_mtime(args.config)

    # 单实例锁：多开会让同一个 Chrome 里的操作互相抢状态
    core.LOG_DIR.mkdir(exist_ok=True)
    lock_file = open(core.LOG_DIR / "game_auto.lock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("已有 game_auto.py 实例在运行，本次退出", file=sys.stderr)
        return 1

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)

    sess = core.Session()
    threading.Thread(target=core.stall_watch, daemon=True).start()
    fails = 0
    miss = 0          # 连续无效轮数
    stuck_rounds = 0  # 连续「收获有尝试但一块都没成功」的轮数（请求层挂死的直接信号）
    away_since = 0.0  # 开始离开花园主场景的时间（用于超时兜底）
    iframe_missing_since = 0.0   # game-iframe 开始缺失的时间（平台下载游戏包需要时间）
    no_game_since = 0.0          # 引擎在但 G 缺失的开始时间（游戏逻辑没初始化）
    boot_phase = ""   # 当前加载阶段：preload / enter / scene / home
    boot_since = 0.0  # 进入当前加载阶段的时间（阶段推进就重置）
    boot_reloads = 0  # 本次卡死已重载页面的次数
    startup_synced = bool(args.dry_run)   # 启动后基础数据只同步一次（dry-run 不写状态）
    risk_marker_cleared = False           # 本次进程是否已确认账号恢复并清掉风控标记
    midnight_day = time.strftime("%Y-%m-%d")   # 零点后重启一次 Chrome，记录已处理的日期
    late_day_done = ""                          # 23:58 日终检查（福利宝箱/收水桶）已处理的日期
    night_state = None                          # 夜间低写入开关的上一次状态（用于只在切换时打日志）
    try:
        page = core.connect_with_retry(sess)
        if core.STOP:
            return 0
        try:
            title = page.title()
        except Exception:
            # 停止信号恰好落在连接/取标题之间时，驱动可能已被回收
            title = "（页面已关闭）"
            if core.STOP:
                return 0
        core.log(f"已连接 CDP，页面：{title}" + ("（dry-run）" if args.dry_run else ""))
        if not args.dry_run:
            # 开机冷启动：先等游戏自己进主界面（断开等待，不打扰加载），再开始检测
            boot_page = core.boot_wait_home(sess, page)
            if boot_page is not None:
                page = boot_page
            else:
                try:
                    page = sess.ensure()
                    core.wait_home(page, 30, verbose=True)
                except Exception as e:
                    core.log(f"启动等待主界面异常：{e!r}，交由主循环自愈", mod="启动")
            if args.plant_mode == "stock":
                core.log(f"种植=补库存（库存阈值 {args.plant_under}），"
                         f"补满后剩余空地{'种植缺省花' if args.default_mode == 'flower' else '保留'}")
            else:
                rows = [f"{p['name']}×{p['plots']}块"
                        for p in (getattr(args, "layout_plan", None) or [])]
                core.log("种植=布局登记（" + ("、".join(rows) if rows else "无有效布局行") + "）")

        while not core.STOP:
            core.PROGRESS[0] = time.time()
            _hot_reload_config(args)
            round_start = time.time()
            # 夜间低写入：0:00-7:00 只收成熟鲜花 + 放慢轮询，其余写操作推迟到白天
            night = night_active(args)
            if night != night_state:
                night_state = night
                if night:
                    core.log(f"进入夜间低写入（{args.night_start}-{args.night_end}，"
                             f"轮询 {min(args.night_interval, 60.0) if args.night_orders else args.night_interval:g}s，保留"
                             f"{'种植/浇水/' if args.night_plant else ''}收获"
                             f"{'/订单' if args.night_orders else ''}"
                             f"{'/花架' if args.night_rack else ''}"
                             f"{'/珍珠' if args.night_biz else ''}"
                             f"{'/每日领取' if args.night_daily else ''}"
                             f"{'/广告加成' if args.night_ads else ''}"
                             f"{'/公会种植' if args.night_guild else ''}"
                             f"{'/公会竞赛' if args.night_race else ''}"
                             f"，控制台手动加速随时执行，其余写操作推迟到白天）", mod="系统")
                else:
                    core.log("退出夜间低写入，恢复正常节奏", mod="系统")
            race_on = bool(args.race) and (not night or args.night_race)
            guild_on = bool(args.guild) and (not night or args.night_guild)
            # 传给鲜花模块：夜间不做免费加速，但收获仍按自然成熟时间准点唤醒
            args.night_now = night
            try:
                page = sess.ensure()
                try:
                    play = page.evaluate(core.PLAY_STATE_JS) or {}
                except Exception:
                    play = {}
                if not play.get("iframe"):
                    if not iframe_missing_since:
                        iframe_missing_since = time.time()
                        core.log("游戏页 game-iframe 尚未出现（平台下载游戏包中），先等待",
                                 mod="自愈")
                    if time.time() - iframe_missing_since < IFRAME_GRACE_SEC:
                        if args.dry_run or args.once:
                            break
                        core.sleep(5)
                        continue
                    core.log(f"game-iframe 缺失超过 {IFRAME_GRACE_SEC // 60} 分钟，重载页面自愈",
                             mod="自愈")
                    iframe_missing_since = 0.0
                    boot_phase, boot_since, boot_reloads = "", 0.0, 0
                    away_since = 0.0
                    if args.dry_run or args.once:
                        break
                    if not core.recover(page):
                        core.sleep(15)
                    continue
                iframe_missing_since = 0.0
                # 风控自检：出现「数据异常 / 第三方工具」提示立即停机，避免继续撞接口
                ban = core.check_ban(page)
                if ban:
                    core.note_ban(ban, "主循环")
                    break
                # iframe 和引擎都在、但没有 G：游戏主逻辑没初始化（开机冷启动常见）。
                # 这种状态界面永远出不来，只能重载页面，所以给它一个独立的超时。
                if play.get("cc") and not play.get("g"):
                    if not no_game_since:
                        no_game_since = time.time()
                        core.log("游戏引擎已加载但游戏逻辑未初始化（G 缺失），先等待", mod="自愈")
                    elif time.time() - no_game_since > NO_GAME_GRACE_SEC:
                        core.log(f"G 缺失超过 {NO_GAME_GRACE_SEC} 秒，重载游戏页自愈", mod="自愈")
                        no_game_since = 0.0
                        boot_phase, boot_since, boot_reloads = "", 0.0, 0
                        away_since = 0.0
                        if args.dry_run or args.once:
                            break
                        if not core.recover(page):
                            core.sleep(15)
                        continue
                else:
                    no_game_since = 0.0
                # 健康监控（内存/CPU）请求重启浏览器：主线程执行，避免监控线程碰 Playwright
                health_req = core.take_restart_request()
                if health_req:
                    core.log(f"健康监控请求重启浏览器：{health_req}", mod="自愈")
                    new_page = core.restart_browser(sess)
                    if new_page:
                        page = new_page
                    fails = miss = 0
                    boot_phase, boot_since, boot_reloads = "", 0.0, 0
                    away_since = 0.0
                    core.note_rqst(True)
                    if args.dry_run or args.once:
                        break
                    continue
                # 顶号优先：被踢时嵌套页会先弹出“你的账号在其他设备登录！”，
                # 越早发现越能缩短掉线时间；后续模块执行期间由 wait_next_round 每 5 秒复查
                if do_close_kick(page):
                    core.log("检测到顶号提示，改用断开等待法恢复（重载→断开→等→重连）", mod="自愈")
                    if args.dry_run:
                        break
                    page, resynced = recover_kick(sess, page, args)
                    if resynced:
                        startup_synced = False
                    if page is None:
                        continue
                    fails = miss = 0
                    iframe_missing_since = 0.0
                    boot_phase, boot_since, boot_reloads = "", 0.0, 0
                    away_since = 0.0
                    continue
                # 加载阶段判定：阶段推进（等 cc → 预加载 → 开始游戏 → 主场景）就重置计时。
                # 顶号后实测会卡在预加载画面 20+ 分钟（进度不动、也没报错），
                # 只靠「离开主场景 20 分钟」重启浏览器太晚，先把页面重载一次。
                if play.get("home"):
                    phase = "home"
                elif not play.get("cc"):
                    phase = "wait-cc"
                elif not play.get("shell"):
                    phase = "preload"
                elif play.get("enter") or play.get("loading"):
                    phase = "enter"
                else:
                    phase = "scene"
                if phase != boot_phase:
                    boot_phase, boot_since = phase, time.time()
                    if phase in ("wait-cc", "preload", "enter", "home"):
                        core.log(f"加载阶段：{phase}")
                # 停在「开始游戏」界面时主动点一次（120s 冷却），
                # 否则启动后没人点，会一直卡在进入界面直到自愈重载
                if phase == "enter" and not play.get("loading"):
                    if core.tap_enter(page):
                        core.log("已点击「开始游戏」，等待进入主场景")
                if phase == "home" or phase == "scene" or garden.away_now():
                    # scene = 正常的其他玩法场景（活动/公会等），不是加载卡死，不能重载
                    boot_reloads = 0
                elif phase in ("wait-cc", "preload", "enter") \
                        and time.time() - boot_since > BOOT_STALL_SEC:
                    if boot_reloads < 2:
                        boot_reloads += 1
                        core.log(f"游戏在「{phase}」阶段超过 {BOOT_STALL_SEC // 60} 分钟没有进展，"
                                 f"重载页面自愈（第 {boot_reloads} 次）", mod="自愈")
                        boot_phase, boot_since, away_since = "", 0.0, 0.0
                        if args.dry_run or args.once:
                            break
                        if not core.recover(page):
                            core.sleep(15)
                        continue
                    core.log("重载多次仍未进入花园主场景，直接重启浏览器", mod="自愈")
                    new_page = core.restart_browser(sess)
                    if new_page:
                        page = new_page
                    boot_phase, boot_since, boot_reloads = "", 0.0, 0
                    away_since = 0.0
                    fails = miss = 0
                    core.note_rqst(True)
                    if args.dry_run or args.once:
                        break
                    continue
                # 断线提示一出现就重连，别等后面的请求全部超时才自愈
                down = core.network_down(page)
                if down:
                    core.log(f"检测到游戏断线提示（{down}），立即重连", mod="自愈")
                    miss = 0
                    core.note_rqst(True)
                    if args.dry_run:
                        break
                    page = reconnect(sess, args) or page
                    iframe_missing_since = 0.0
                    boot_phase, boot_since, boot_reloads = "", 0.0, 0
                    continue
                # 重登后游戏会再推一个 PHomeScene，旧副本留着会让 cc.find 全部命中它，
                # 公会/顾客单就会点空；每轮顺手清理一次
                core.dedupe_home(page)
                # 启动后先把账户/地块/鲜花/加速/礼包/加成等基础数据同步一次，
                # 避免控制台在首轮各模块刷新前显示昨天的旧数据
                if not startup_synced:
                    startup_synced = sync_startup(page, args)
                # 控制台「收取水桶」按钮：挂机下一轮立即收一次，广告框照常领 +30 滴
                if (getattr(args, "water_drops", True) and not night
                        and water_drops.take_request()):
                    try:
                        water_drops.collect_buckets(page, args)
                    except Exception as e:
                        core.log(f"手动收桶失败：{e!r}", mod="我的水滴")
                if do_close_kick(page):      # 顶号：会话已被挤掉，重载/回主场景都救不回来
                    core.log("检测到顶号提示，改用断开等待法恢复（重载→断开→等→重连）", mod="自愈")
                    if args.dry_run:
                        break
                    page, resynced = recover_kick(sess, page, args)
                    if resynced:
                        startup_synced = False
                    if page is None:
                        continue
                    fails = miss = 0
                    iframe_missing_since = 0.0
                    boot_phase, boot_since, boot_reloads = "", 0.0, 0
                    away_since = 0.0
                    continue
                # 零点后重启一次 Chrome，释放内存与磁盘占用（每天一次）
                today = time.strftime("%Y-%m-%d")
                if today != midnight_day:
                    midnight_day = today
                    core.log(f"已过零点（{today}），重启 Chrome 释放内存/磁盘占用", mod="自愈")
                    if not args.dry_run:
                        new_page = core.restart_browser(sess)
                        if new_page:
                            page = new_page
                        fails = miss = 0
                        iframe_missing_since = 0.0
                        boot_phase, boot_since, boot_reloads = "", 0.0, 0
                        away_since = 0.0
                        core.note_rqst(True)
                        if args.once:
                            break
                        continue
                # 广告/活动弹窗会挡住画面，先清掉；竞赛认领走接口，不依赖点击弹窗
                if args.ads:
                    if args.ads_daily or args.ads_notice:
                        do_close_ads(page, args)     # 先清掉挡屏的每日广告/活动/加成弹窗
                    if args.ads_wish:
                        do_close_wish(page)          # 每日祈愿：点祈愿 + 关闭
                # 温馨提示：按广告处理，及时点「我知道了」，避免挡住主界面点击
                if not args.dry_run:
                    do_close_tips(page)          # 游戏 iframe 内的温馨提示
                    do_close_page_tips(page)     # 平台页面（AntD）的温馨提示
                # 竞赛任务优先级最高：先认领，再跑其他功能
                race_acted = core.run_module("公会竞赛", fml_race.do_race, page, args) \
                    if race_on else 0
                if race_on and fml_race.is_imminent():
                    # 距下一次竞赛任务开出不足 2 秒：其它功能暂停，但成熟鲜花仍允许收获
                    acted = race_acted
                    if args.garden and not args.dry_run:
                        acted += core.run_module("鲜花种植", garden.harvest_only, page, args)
                    attempts = touched = 0
                    in_scene = True
                else:
                    # 公会收获放在前面：此时通常没有其它弹窗抢占点击
                    guild_acted = core.run_module("公会种植", guild.do_guild, page, args) \
                        if guild_on else 0
                    acted = 0
                    if args.garden:
                        # 控制台「立即成熟」：先用加速卡/广告催熟，再走正常种植/收获。
                        # 手动请求优先执行，夜间低写入也照常（不受夜间开关限制）
                        ripen_mode = garden.take_ripen_request() \
                            if not args.dry_run and not core.STOP else None
                        if ripen_mode:
                            try:
                                res = garden.ripen_all(page, ripen_mode)
                                # 催熟完成后立刻收花，不等下一轮（否则花已熟还停在原地）
                                if not args.dry_run and not (res or {}).get("nothing"):
                                    lands_now = garden.read_lands(page).get("lands") or []
                                    h_acted, h_att, h_touch = garden.harvest_all(page, lands_now, args)
                                    if h_acted:
                                        acted += h_acted
                                        core.log(f"催熟后立即收花 {h_acted} 块", mod="鲜花种植")
                            except Exception as e:
                                core.log(f"立即成熟失败：{e!r}", mod="鲜花种植")
                        # 控制台「地块使用-加速」：用加速卡催熟指定品种
                        speed_fid = garden.take_flower_speed_request() \
                            if not args.dry_run and not core.STOP else None
                        if speed_fid:
                            try:
                                garden.speedup_flower(page, speed_fid)
                            except Exception as e:
                                core.log(f"单独加速失败：{e!r}", mod="鲜花种植")
                    if args.garden and night and not args.night_plant and not args.dry_run:
                        # 夜间只收成熟鲜花：不种、不浇、不加速，把写请求压到最低
                        acted += core.run_module("鲜花种植", garden.harvest_only,
                                                 page, args, "夜间低写入") or 0
                        attempts = touched = 0
                        in_scene = True
                    elif args.garden:
                        r_acted, attempts, touched, in_scene = core.run_module(
                            "鲜花种植", garden.run, page, args)
                        acted += r_acted
                    else:
                        attempts = touched = 0
                        in_scene = True
                    acted += race_acted + guild_acted
                    if in_scene:
                        # 加成（4 小时双倍金币）到期监控：每轮检查，到期立刻看广告续上
                        if not args.dry_run:
                            try:
                                if not core.STOP and (not night or args.night_ads):
                                    resident_orders.keep_bonus(page)
                            except Exception as e:
                                core.log(f"加成续期失败：{e!r}", mod="居民订单")
                            # 每轮刷新各类型今日完成数，控制台居民订单卡片实时展示
                            try:
                                resident_orders.write_counts_snapshot(page, args)
                            except Exception:
                                pass
                            # 每轮刷新顾客单今日完成数（取游戏营业报告），供控制台展示
                            try:
                                customer_orders.write_snapshot(page, args)
                            except Exception:
                                pass
                            # 每轮实时同步鲜花库存/等级（种植消耗、收获、升级都会改变库存）
                            try:
                                garden.sync_live_stats(page, int(getattr(args, "plant_under", 0) or 0))
                            except Exception as e:
                                core.log(f"鲜花统计实时同步失败：{e!r}", mod="我的鲜花")
                        if args.orders and (not night or args.night_orders):
                            acted += core.run_module("顾客订单", customer_orders.do_orders, page, args)
                        if args.racks and (not night or args.night_rack or args.night_biz):
                            acted += core.run_module("花架售卖", flower_shop.do_racks, page, args)
                        # 每轮刷新花架售卖状态（台位、花艺、剩余时间），供控制台展示
                        if not args.dry_run:
                            try:
                                flower_shop.poll_state(page)
                            except Exception:
                                pass
                        if args.pearls and (not night or args.night_biz):
                            acted += core.run_module("采集珍珠", pearl.do_pearls, page, args)
                        if args.frd_steal and (not night or args.night_biz):
                            acted += core.run_module("摘取好友鲜花", frd_steal.do_steal, page, args)
                        # 分享奖励：等级提升/新花艺/培育成功有未领的才发请求，放在轮末避免打断其它模块
                        if (getattr(args, "share_reward", True) and not args.dry_run
                                and (not night or args.night_daily or args.night_ads)):
                            acted += core.run_module("分享奖励", share_rewards.do_share, page, args)
                        if args.residents and (not night or args.night_orders):
                            acted += core.run_module("居民订单", resident_orders.do_orders, page, args)
                        if args.team and (not night or args.night_orders):
                            acted += core.run_module("居民团体单", team_orders.do_team, page, args)
                        # 控制台「免费元宝礼包」：本轮末看广告领取，避免广告弹窗干扰其它模块
                        if (not args.dry_run and not core.STOP
                                and (not night or args.night_daily or args.night_ads)
                                and shop.take_request()):
                            try:
                                shop.claim(page)
                            except Exception as e:
                                core.log(f"免费元宝礼包失败：{e!r}", mod="我的商城")
                        # 每轮同步礼包状态：手机端手动领的元宝也能补记进今日/累计
                        if not args.dry_run:
                            try:
                                shop.poll_state(page)
                            except Exception:
                                pass
                        # 控制台「免费珍珠领取」：同样放在轮末，避免广告弹窗干扰其它模块
                        if (not args.dry_run and not core.STOP
                                and (not night or args.night_daily or args.night_ads)
                                and pearl.take_request()):
                            try:
                                pearl.claim_free(page)
                            except Exception as e:
                                core.log(f"免费珍珠领取失败：{e!r}", mod="采集珍珠")
                        if not args.dry_run:
                            try:
                                pearl.poll_free_state(page)
                            except Exception:
                                pass
                        # 控制台「领取雇佣书」（gs.pearl.recvDailyFree，每天 1 次）：
                        # 同样放在轮末，且每轮同步今日是否已领，供首页展示
                        if (not args.dry_run and not core.STOP
                                and (not night or args.night_daily or args.night_ads)
                                and pearl.take_hire_request()):
                            try:
                                pearl.claim_daily_hire(page)
                            except Exception as e:
                                core.log(f"领取雇佣书失败：{e!r}", mod="采集珍珠")
                        if not args.dry_run:
                            try:
                                pearl.poll_hire_state(page)
                            except Exception:
                                pass
                        # 福利宝箱：只手动领（控制台「抽奖」写请求文件），并每轮刷新 x/8 与倒计时
                        if not args.dry_run:
                            try:
                                if (not core.STOP
                                        and (not night or args.night_daily or args.night_ads)
                                        and welfare.take_request()):
                                    acted += welfare.do_box(page)
                                else:
                                    welfare.poll_state(page)
                            except Exception as e:
                                core.log(f"福利宝箱领取失败：{e!r}", mod="福利宝箱")
                        # 每天 23:58 日终检查：福利宝箱还有次数未抽、地图还有水桶未收时自动补齐，
                        # 避免跨零点后清零/浪费（宝箱每小时恢复、水桶每日上限 60 个）
                        if not args.dry_run:
                            local = time.localtime()
                            late_day = time.strftime("%Y-%m-%d", local)
                            if local.tm_hour == 23 and local.tm_min >= 58 and late_day_done != late_day:
                                late_day_done = late_day
                                try:
                                    info = welfare.box_info(page)
                                    if info.get("ok"):
                                        left = int(info.get("drawCnt") or 0)
                                        if left > 0 and not core.STOP:
                                            core.log(f"23:58 日终检查：福利宝箱还有 {left} 次未抽，自动领取",
                                                     mod="福利宝箱")
                                            acted += welfare.do_box(page)
                                        else:
                                            welfare.poll_state(page)
                                except Exception as e:
                                    core.log(f"23:58 福利宝箱检查失败：{e!r}", mod="福利宝箱")
                                if getattr(args, "water_drops", True) and not core.STOP:
                                    try:
                                        st = water_drops.pending_buckets(page)
                                        if st:
                                            core.log(f"23:58 日终检查：地图还有 {st.get('buckets')} 个水桶未收，自动收取",
                                                     mod="我的水滴")
                                            water_drops.collect_buckets(page, args)
                                    except Exception as e:
                                        core.log(f"23:58 收水桶检查失败：{e!r}", mod="我的水滴")
                        # 珍珠抽奖：控制台点「抽奖」后按预算抽，抽中目标或预算用完即停
                        if (not args.dry_run and args.pearls and not core.STOP
                                and (not night or args.night_biz)):
                            try:
                                acted += pearl.poll_draw(page, args.pearl_draw_budget)
                            except Exception as e:
                                core.log(f"珍珠抽奖失败：{e!r}", mod="采集珍珠")
                        # 巧手烹糕：控制台点「开始制作」后进活动打小游戏，完成后回主界面
                        if (not args.dry_run and args.feast
                                and (not night or args.night_game)):
                            try:
                                acted += core.run_module("巧手烹糕", feast.poll, page,
                                                         args.feast_times, args.feast_reserve)
                            except Exception as e:
                                core.log(f"巧手烹糕失败：{e!r}", mod="巧手烹糕")
                if acted:
                    core.log(f"本轮执行 {acted} 个动作")
                # 基础数据同步成功且完整跑完一轮：说明账号已恢复，清掉风控标记，
                # 让守护脚本恢复正常自动拉起（自动重试也靠这个判断「重试成功」）
                if (not risk_marker_cleared and startup_synced
                        and not core.STOP and not core.RISK_LOCKED):
                    risk_marker_cleared = True
                    removed = False
                    for _name in ("ban_state.json", "risk_retry.state", "risk_retry.done"):
                        try:
                            (core.LOG_DIR / _name).unlink()
                            removed = True
                        except OSError:
                            pass
                    if removed:
                        core.log("账号运行正常，已清除风控标记（守护脚本恢复自动拉起）", mod="风控")
                fails = 0
                # 记录离开主场景的起点：游戏重新加载往往要十几分钟，频繁重载只会
                # 把加载进度反复清零，所以场景缺失时优先等待，不轻易整页重载
                if in_scene:
                    away_since = 0.0
                elif garden.away_now():
                    # 用户在看图鉴/商店等页面：让路是正常状态，不计健康度失败
                    away_since = 0.0
                elif not away_since:
                    away_since = time.time()
                # 取「仍有效」的无回包次数：长时间没有新失败会自动作废，避免陈旧计数误判
                rqst_fails = core.rqst_fails()
                # 「收获有尝试但一块都没成功」连续多轮：请求层已挂死。
                # 不能只依赖各模块主动上报超时——收获失败本身不会上报，
                # 只要别的模块偶尔有回包，无回包计数就会被清零，浏览器永远等不到重启。
                if in_scene and attempts >= 3 and touched == 0:
                    stuck_rounds += 1
                else:
                    stuck_rounds = 0
                if stuck_rounds >= 3:
                    core.log(f"连续 {stuck_rounds} 轮收获无一生效，判定游戏请求层挂死，直接重启浏览器",
                             mod="自愈")
                    new_page = core.restart_browser(sess)
                    if new_page:
                        page = new_page
                    fails = miss = stuck_rounds = 0
                    iframe_missing_since = 0.0
                    boot_phase, boot_since, boot_reloads = "", 0.0, 0
                    away_since = 0.0
                    core.note_rqst(True)
                    continue
                healthy = ((in_scene or garden.away_now())
                           and not (attempts >= 3 and touched == 0)
                           and rqst_fails < 2)
                if healthy:
                    miss = 0
                else:
                    # 连续 4 次请求无回包：游戏请求层已挂死，重载页面往往救不回来，
                    # 直接杀掉 Chrome 重开（保留登录态的专用配置目录）
                    if rqst_fails >= core.RQST_RESTART:
                        core.log(f"连续 {rqst_fails} 次请求无回包，直接重启浏览器", mod="自愈")
                        new_page = core.restart_browser(sess)
                        if new_page:
                            page = new_page
                        fails = miss = 0
                        iframe_missing_since = 0.0
                        boot_phase, boot_since, boot_reloads = "", 0.0, 0
                        away_since = 0.0
                        core.note_rqst(True)
                        continue
                    # 离开主场景超过 20 分钟（加载卡死/登录卡住）：放弃等待，换浏览器重开
                    if away_since and time.time() - away_since > 1200:
                        core.log("超过 20 分钟未进入花园主场景，直接重启浏览器", mod="自愈")
                        new_page = core.restart_browser(sess)
                        if new_page:
                            page = new_page
                        fails = miss = 0
                        iframe_missing_since = 0.0
                        boot_phase, boot_since, boot_reloads = "", 0.0, 0
                        away_since = time.time() if not new_page else 0.0
                        core.note_rqst(True)
                        continue
                    if rqst_fails >= 2:
                        core.log(f"连续 {rqst_fails} 次请求无回包，游戏请求层疑似挂死", mod="自愈")
                    elif attempts >= 3 and touched == 0:
                        core.log("连续多次收获无响应，疑似游戏会话挂死", mod="自愈")
                    miss += 1
                    if miss >= 2:          # 连续两轮读不到 → 只尝试点「开始游戏」回主场景
                        miss = 0
                        # 这里不再整页重载：顶号由上面的顶号检测直接重启浏览器，
                        # 游戏慢加载/登录场景只需等待或点一次「开始游戏」
                        if core.iframe_ready(page):
                            if core.wait_home(page, 20):
                                core.log("已自动回到花园主场景（未重载页面）", mod="自愈")
                                away_since = 0.0
                        # 这里不能把无回包计数清零：回主场景并不代表请求层恢复，
                        # 清零会让计数永远到不了 RQST_RESTART；成功收到回包时各模块会清零
            except core.NetworkDown as e:   # 读地块时撞到「网络已断开连接！」：立刻重连
                core.log(f"检测到游戏断线提示（{e}），立即重连", mod="自愈")
                fails = miss = 0
                core.note_rqst(True)
                if args.dry_run:
                    break
                page = reconnect(sess, args) or page
                iframe_missing_since = 0.0
                boot_phase, boot_since, boot_reloads = "", 0.0, 0
                continue
            except Exception as e:  # 页面刷新 / 连接断开 / 场景切换，一律不退出
                if core.STOP:           # 停止信号打断，属正常退出
                    break
                fails += 1
                core.log(f"本轮异常（连续第 {fails} 次）：{e!r}", mod="自愈")
                sess.reset()
                if fails >= 3:             # 连续异常也走一次重载自愈
                    fails = 0
                    recovered = False
                    try:
                        p = sess.ensure()
                        recovered = core.recover(p)
                    except core.NetworkDown as e:
                        core.log(f"恢复后仍提示断线（{e}），下一轮继续重连", mod="自愈")
                    except Exception as e2:
                        core.log(f"恢复失败：{e2!r}", mod="自愈")
                    # 只有页面真的恢复才清无回包计数；恢复失败还清零的话，
                    # 请求层一直挂死也永远累计不到重启阈值
                    if recovered:
                        core.note_rqst(True)
                        iframe_missing_since = 0.0
                        boot_phase, boot_since, boot_reloads = "", 0.0, 0
                        away_since = 0.0
                    else:
                        core.note_rqst(False)
                core.sleep(min(60, 5 * max(1, fails)))
                if args.dry_run or args.once:
                    break
                continue

            if args.dry_run or args.once:
                break
            # 竞赛不再高频轮询：按任务 appearTime 本地倒计时，cap_wait 精确唤醒到开出点
            interval = args.interval
            if night:
                # 夜间把轮询放慢，写请求随之下降；订单一开就最多放到 60 秒，保证及时接单/交付
                iv = float(getattr(args, "night_interval", 240) or 240)
                if getattr(args, "night_orders", False):
                    iv = min(iv, 60.0)
                interval = max(interval, iv)
            wait = max(0.0, interval - (time.time() - round_start))
            if race_on:
                wait = fml_race.cap_wait(wait)
            # 花架/珍珠按服务端下发的倒计时到点唤醒，空闲时不再反复轮询
            if args.racks:
                wait = flower_shop.cap_wait(wait)
            if args.pearls:
                wait = pearl.cap_wait(wait)
            # 收获节奏与轮询间隔解耦：鲜花一成熟就提前结束等待，立即进入下一轮收获。
            # 其它页签调整轮询时间不会影响收获时机与数量（只有回到主场景时才提前唤醒）。
            # 夜间同样到点唤醒收获，但给一个最小间隔，避免收获失败时 5 秒空转刷写请求。
            if args.garden and in_scene:
                wait = garden.harvest_wait_cap(wait)
                if night:
                    wait = max(NIGHT_WAKE_MIN, wait)
            # 轮询间隔里也定时查顶号/断线，命中就提前结束等待、马上恢复
            sig = wait_next_round(page, wait)
            if sig == "kick":
                core.log("等待期间检测到顶号提示，立即快速重登", mod="自愈")
                if args.dry_run:
                    break
                page, resynced = recover_kick(sess, page, args)
                if resynced:
                    startup_synced = False
                fails = miss = 0
                iframe_missing_since = 0.0
                boot_phase, boot_since, boot_reloads = "", 0.0, 0
                away_since = 0.0
                continue
            if sig == "down":
                core.log("检测到游戏断线提示（网络已断开连接），立即重连", mod="自愈")
                miss = 0
                core.note_rqst(True)
                page = reconnect(sess, args) or page
    except Exception as e:  # 兜底：任何意外都不让进程静默退出
        if core.STOP:
            # 停止时 Playwright 驱动/浏览器可能先被回收，此时的连接关闭属正常收尾
            core.log(f"停止中，忽略连接中断：{e!r}")
            return 0
        core.log(f"未捕获异常：{e!r}")
        return 2
    finally:
        # 跑完释放页面：把运行期间残留的多余游戏页/控制台页关掉，只留当前这一个
        try:
            for _ctx in sess.browser.contexts:
                core.prune_pages(_ctx, keep=sess.page)
        except Exception:
            pass
        # connect_over_cdp 下 browser.close() 会连带关掉用户的 Chrome，这里只停 playwright
        sess.reset()
        if core.RISK_LOCKED:
            # 锁号后必须关掉浏览器：残留页面会自己重试登录/请求，把服务端锁定时间越刷越长
            core.kill_chrome()
            core.log("风控停机：已关闭游戏浏览器；人工确认账号可正常登录后删除 "
                     "logs/ban_state.json 再启动", mod="风控")
        core.log("已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
