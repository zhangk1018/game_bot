"""模块注册表：页面与主程序共用的一份「能力清单」。

每个模块描述自己的分组、启停方式、参数 schema 和实现状态。页面按 schema
自动渲染开关与表单，config.py 按 schema 做默认值与校验，game_auto.py 按
schema 把配置翻译成运行参数。

字段约定：
    id          模块唯一标识（配置里的键名）
    name        页面显示名
    tag         卡片右上角的短标签
    group       页签分组：base / order / biz / guild / other
    priority    调度顺序（数字越大越先跑），仅用于文档与排查
    no_switch   True 表示不提供启停开关（如「我的鲜花」统计、轮询设置）
    custom      页面特殊渲染：quality（我的鲜花品质卡）
    params      参数列表，见下方 PARAM_TYPES

参数类型（前端渲染用）：
    radio / select / number / text / switch / chips / flower_rows
    visible_when  {"key": "value"} 条件显示
    chips 的 items 里 supported=False 表示「类型已在系统里、程序开发中」，
    页面会带「开发中」标记，保存后由运行端跳过并提示。
"""

from __future__ import annotations

# 鲜花品质（与 flower_stats.json 的 counts/owned 键一致）
QUALITIES = ["凡品", "普品", "珍品", "华品", "仙品"]

# 页签顺序
GROUPS = [
    ["home", "首页"],
    ["base", "基础"],
    ["order", "订单"],
    ["biz", "经营"],
    ["guild", "公会"],
    ["game", "游戏"],
    ["other", "其他"],
]

# 日志分类（与控制台日志筛选、core._MODULE_BY_FILE、docs/开发说明书「日志分类规则」一致）
# 每条运行日志都必须带 [模块] 前缀，模块名只能取以下值；新增业务文件时需同时登记到
# core._MODULE_BY_FILE，避免出现无法归属的日志。
LOG_MODULES = [
    "鲜花种植", "我的鲜花", "我的水滴", "顾客订单", "居民订单",
    "花艺售卖", "采集珍珠", "公会种植", "公会竞赛", "福利宝箱",
    "我的商城", "巧手烹糕", "梳丝引线", "喵铺消消", "巧理花庭", "弹窗清理", "分享奖励",
    "自愈", "系统", "未分类",
]

# 竞赛任务类型：来自游戏 c_fmlRaceTask，分值与名称见 fml_race.TYPE_NAMES
RACE_TYPE_ITEMS = [
    {"value": 3036, "label": "收获鲜花", "supported": True},
    {"value": 3016, "label": "顾客订单", "supported": True},
    {"value": 3006, "label": "居民订单", "supported": True},
    {"value": 3023, "label": "采集珍珠", "supported": True},
    {"value": 3035, "label": "升级鲜花", "supported": True},
    {"value": 3030, "label": "上架花艺品", "supported": True},
    {"value": 3034, "label": "制作花艺品", "supported": True},
    {"value": 3044, "label": "培育鲜花", "supported": False, "note": "待接入培育接口（M2）"},
    {"value": 3018, "label": "宫廷订单", "supported": False, "note": "待接入宫廷订单（M3）"},
    {"value": 2004, "label": "VIP商店购买", "supported": False, "note": "待接入商店购买（M3）"},
    {"value": 3017, "label": "材料商店购买", "supported": False, "note": "待接入商店购买（M3）"},
    {"value": 3024, "label": "摘取好友花", "supported": False, "note": "需好友场景（M3）"},
    {"value": 3052, "label": "小动物互动", "supported": False, "note": "需动物场景（M3）"},
]

# 居民订单类型：orderSatin / orderDecorate / orderMap（普通居民单）/ orderTeam（团体单）
RESIDENT_TYPE_ITEMS = [
    {"value": "satin", "label": "绸缎单", "supported": True},
    {"value": "decorate", "label": "建材单", "supported": True},
    {"value": "normal", "label": "普通居民单", "supported": True},
    {"value": "team", "label": "居民团体单", "supported": True},
]

# 默认布局登记：32 块水蓝球根海棠 + 32 块云蓝音符花
DEFAULT_LAYOUT = [
    {"quality": "珍品", "name": "水蓝球根海棠", "plots": 32},
    {"quality": "珍品", "name": "云蓝音符花", "plots": 32},
    {"quality": "", "name": "", "plots": 0},
    {"quality": "", "name": "", "plots": 0},
    {"quality": "", "name": "", "plots": 0},
    {"quality": "", "name": "", "plots": 0},
    {"quality": "", "name": "", "plots": 0},
    {"quality": "", "name": "", "plots": 0},
]

MODULES = [
    {
        "id": "myflowers",
        "name": "我的鲜花",
        "tag": "基础",
        "group": "base",
        "priority": 5,
        "no_switch": True,
        "custom": "quality",
        "params": [],
    },
    {
        "id": "water",
        "name": "我的水滴",
        "tag": "基础",
        "group": "base",
        "priority": 6,
        "custom": "water",
        "params": [
            {"key": "ad", "label": "收桶广告拿30滴", "type": "switch", "default": True},
            {"key": "keep_ad", "label": "30滴广告桶留给人工领取", "type": "switch", "default": True},
            {"key": "free", "label": "河运送水人免费水", "type": "switch", "default": True},
        ],
    },
    {
        "id": "garden",
        "name": "鲜花种植",
        "tag": "基础",
        "group": "base",
        "priority": 20,
        "params": [
            {"key": "mode", "label": "种植模式", "type": "radio", "full": True,
             "options": [["layout", "布局登记"], ["stock", "补库存"]],
             "default": "layout"},
            {"key": "plant_under", "label": "库存补足阈值", "type": "number",
             "min": 0, "max": 99999, "default": 600,
             "visible_when": {"mode": "stock"}},
            {"key": "layout", "label": "布局登记（8 行）", "type": "flower_rows", "full": True,
             "rows": 8, "default": DEFAULT_LAYOUT,
             "visible_when": {"mode": "layout"}},
            {"key": "default_mode", "label": "补满后剩余空地", "type": "radio",
             "group": "缺省鲜花设置", "full": True,
             "options": [["flower", "种植缺省鲜花"], ["empty", "保留空地"]],
             "default": "flower", "visible_when": {"mode": "stock"}},
            {"key": "default_quality", "label": "鲜花品质", "type": "select",
             "group": "缺省鲜花设置",
             "options": [[q, q] for q in QUALITIES], "default": "珍品",
             "visible_when": {"mode": "stock", "default_mode": "flower"}},
            {"key": "default_name", "label": "鲜花名称", "type": "flower_name",
             "group": "缺省鲜花设置",
             "depends_on": "default_quality", "default": "水蓝球根海棠",
             "visible_when": {"mode": "stock", "default_mode": "flower"}},
            {"key": "water", "label": "自动浇水", "type": "switch", "default": True, "inline": True},
            {"key": "free_speedup", "label": "免费加速", "type": "switch", "default": True, "inline": True},
        ],
    },
    {
        "id": "orders",
        "name": "顾客订单",
        "tag": "订单",
        "group": "order",
        "priority": 40,
        "params": [
            {"key": "order_max", "label": "订单上限", "type": "number",
             "min": 1, "max": 9999, "default": 350},
            {"key": "num_min", "label": "订单花艺数量", "type": "number",
             "min": 0, "max": 9, "default": 0},
        ],
    },
    {
        "id": "residents",
        "name": "居民订单",
        "tag": "订单",
        "group": "order",
        "priority": 50,
        "custom": "residents",
        "params": [
            {"key": "order_max", "label": "订单上限", "type": "number",
             "min": 1, "max": 9999, "default": 1320},
            {"key": "types", "label": "订单类型（系统类型，多选）", "type": "chips", "full": True,
             "items": RESIDENT_TYPE_ITEMS, "show_counts": True,
             "default": ["satin", "decorate", "normal", "team"]},
        ],
    },
    {
        "id": "racks",
        "name": "花艺售卖",
        "tag": "经营",
        "group": "biz",
        "priority": 30,
        "custom": "racks",
        "params": [
            {"key": "rack_num", "label": "每台上架数量", "type": "number",
             "min": 0, "max": 99, "default": 12},
            {"key": "ad_on_mode", "label": "广告有效时策略", "type": "select",
             "options": [["auto", "自动"], ["high", "高价"], ["low", "低价"]],
             "default": "auto"},
        ],
    },
    {
        "id": "pearls",
        "name": "采集珍珠",
        "tag": "经营",
        "group": "biz",
        "priority": 45,
        "custom": "pearls",
        "params": [
            {"key": "source", "label": "雇佣来源", "type": "radio", "inline": True,
             "options": [["friend", "好友"], ["world", "世界"]], "default": "world"},
            {"key": "max_hire", "label": "单轮最多雇佣", "type": "number",
             "min": 1, "max": 10, "default": 3},
            {"key": "draw_budget", "label": "每次抽奖预算(珍珠)", "type": "number",
             "min": 0, "max": 1000000, "default": 10000, "inline": True},
        ],
    },
    {
        "id": "guild",
        "name": "公会种植",
        "tag": "公会",
        "group": "guild",
        "priority": 25,
        "custom": "guild",
        "params": [
            {"key": "interval", "label": "收获间隔(分钟)", "type": "number",
             "min": 10, "max": 1440, "default": 120},
        ],
    },
    {
        "id": "race",
        "name": "公会竞赛",
        "tag": "公会",
        "group": "guild",
        "priority": 10,
        "params": [
            {"key": "auto_take", "label": "自动接取竞赛任务", "type": "switch", "default": True,
             "hidden": True},
            {"key": "score_min", "label": "分数阈值（>）", "type": "number",
             "min": 0, "max": 999, "default": 21},
            {"key": "window", "label": "执行时段", "type": "text",
             "default": "周二 09:00 – 周日 21:00"},
            {"key": "types", "label": "任务类型（系统类型，多选）", "type": "chips", "full": True,
             "items": RACE_TYPE_ITEMS,
             "default": [3036, 3016, 3006, 3023, 3035, 3030, 3034]},
        ],
    },
    {
        "id": "feast",
        "name": "巧手烹糕",
        "tag": "游戏",
        "group": "game",
        "priority": 15,
        "custom": "feast",
        "params": [
            {"key": "times", "label": "本次制作次数（0=材料用完）", "type": "number",
             "min": 0, "max": 999, "default": 3},
            {"key": "reserve", "label": "保留材料份数", "type": "number",
             "min": 0, "max": 999, "default": 0},
        ],
    },
    {
        "id": "spool",
        "name": "梳丝引线",
        "tag": "游戏",
        "group": "game",
        "priority": 14,
        "custom": "spool",
        "no_switch": True,
        "params": [],
    },
    {
        "id": "meow",
        "name": "喵铺消消",
        "tag": "游戏",
        "group": "game",
        "priority": 13,
        "custom": "meow",
        "no_switch": True,
        "params": [
            {"key": "games", "label": "本次自动游玩局数", "type": "number",
             "min": 1, "max": 50, "default": 1},
        ],
    },
    {
        "id": "antmoving",
        "name": "行蚁搬画",
        "tag": "游戏",
        "group": "game",
        "priority": 12,
        "custom": "antmoving",
        "no_switch": True,
        "params": [
            {"key": "games", "label": "本次自动游玩局数", "type": "number",
             "min": 1, "max": 50, "default": 1},
        ],
    },
    {
        "id": "tidyroom",
        "name": "巧理花庭",
        "tag": "游戏",
        "group": "game",
        "priority": 11,
        "custom": "tidyroom",
        "no_switch": True,
        "params": [
            {"key": "games", "label": "本次自动游玩局数（0=体力用完为止）", "type": "number",
             "min": 0, "max": 99, "default": 0},
        ],
    },
    {
        "id": "ads",
        "name": "弹窗清理",
        "tag": "其他",
        "group": "other",
        "priority": 1,
        "params": [
            {"key": "daily_ad", "label": "每日广告", "type": "switch", "default": True},
            {"key": "notice", "label": "活动公告", "type": "switch", "default": True},
            {"key": "wish", "label": "每日祈愿", "type": "switch", "default": True},
        ],
    },
    {
        "id": "poll",
        "name": "轮询设置",
        "tag": "系统",
        "group": "other",
        "priority": 0,
        "no_switch": True,
        "open_params": True,
        "params": [
            {"key": "interval", "label": "每次轮询时间(秒)", "type": "number",
             "min": 5, "max": 600, "default": 30},
        ],
    },
    {
        "id": "night",
        "name": "夜间低写入",
        "tag": "系统",
        "group": "other",
        "priority": 0,
        "desc": "这段时间放大轮询间隔；种植/订单/花架/珍珠/每日领取类可单独放行，其余写操作推迟到白天",
        "params": [
            {"key": "start", "label": "开始时间", "type": "text", "default": "00:00", "inline": True},
            {"key": "end", "label": "结束时间", "type": "text", "default": "07:00", "inline": True},
            {"key": "interval", "label": "夜间轮询(秒)", "type": "number",
             "min": 60, "max": 3600, "default": 240},
            {"key": "plant", "label": "夜间照常种植/浇水", "type": "switch", "default": True},
            {"key": "orders", "label": "夜间继续跑订单", "type": "switch", "default": True},
            {"key": "guild", "label": "夜间继续公会种植（收获）", "type": "switch", "default": True},
            {"key": "race", "label": "夜间继续公会竞赛", "type": "switch", "default": False},
            {"key": "rack", "label": "夜间继续花艺上架/收金币", "type": "switch", "default": True},
            {"key": "daily", "label": "夜间继续每日领取（雇佣书/福利宝箱/分享奖励）", "type": "switch", "default": True},
            {"key": "pearl", "label": "夜间继续采集珍珠（含珍珠抽奖）", "type": "switch", "default": True},
            {"key": "frd_steal", "label": "夜间继续摘取好友鲜花", "type": "switch", "default": True},
            {"key": "game", "label": "夜间继续跑小游戏活动", "type": "switch", "default": False},
        ],
    },
    {
        "id": "frdSteal",
        "name": "摘取好友鲜花",
        "tag": "好友",
        "group": "other",
        "priority": 55,
        "desc": "好友地块成熟（好友列表出现「手」形图标）时，摘取品质等级最高的若干块",
        "params": [
            {"key": "landsPerFriend", "label": "每个好友摘取块数", "type": "number",
             "min": 1, "max": 20, "default": 10},
            {"key": "maxFriends", "label": "单次最多好友数", "type": "number",
             "min": 1, "max": 20, "default": 5},
            {"key": "gapMin", "label": "好友间隔下限(秒)", "type": "number",
             "min": 3, "max": 120, "default": 8},
            {"key": "gapMax", "label": "好友间隔上限(秒)", "type": "number",
             "min": 3, "max": 180, "default": 12},
        ],
    },
    {
        "id": "shareReward",
        "name": "分享奖励",
        "tag": "其他",
        "group": "other",
        "priority": 56,
        "desc": "等级提升(4)、新花艺(6)、培育成功(7) 三条纯分享奖励自动领取："
                "元宝+5、水滴+5、金币+1000，不需要看广告",
        "params": [
            {"key": "maxPerRound", "label": "单轮最多领取(条)", "type": "number",
             "min": 1, "max": 6, "default": 2},
            {"key": "gapMin", "label": "每条间隔下限(秒)", "type": "number",
             "min": 5, "max": 120, "default": 15},
            {"key": "gapMax", "label": "每条间隔上限(秒)", "type": "number",
             "min": 5, "max": 180, "default": 20},
        ],
    },
    {
        "id": "package",
        "name": "代码打包",
        "tag": "其他",
        "group": "other",
        "priority": 0,
        "no_switch": True,
        "custom": "package",
        "params": [],
    },
    {
        "id": "cleanup",
        "name": "系统清理",
        "tag": "系统",
        "group": "other",
        "priority": 2,
        "no_switch": True,
        "custom": "cleanup",
        "params": [],
    },
]

MODULE_MAP = {m["id"]: m for m in MODULES}


def module_ids() -> list:
    return [m["id"] for m in MODULES]


def supported_race_types() -> list:
    return [it["value"] for it in RACE_TYPE_ITEMS if it.get("supported")]


def supported_resident_types() -> list:
    return [it["value"] for it in RESIDENT_TYPE_ITEMS if it.get("supported")]


def default_config() -> dict:
    """按 schema 生成一份完整默认配置"""
    mods = {}
    for m in MODULES:
        item = {"enabled": True}
        if m.get("no_switch"):
            item["enabled"] = True
        for p in m.get("params", []):
            item[p["key"]] = p.get("default")
        mods[m["id"]] = item
    return {"version": 1, "config_version": 2, "modules": mods}
