# -*- coding: utf-8 -*-
"""页面识别 + 红点读取。纯读屏，不点击。

判据一律用「UI 树里的文本/结构」，不用像素颜色、不用写死坐标。
"""
import re

# 各页面的特征文本（900x1600 实测，2026-11-02；2026-11-08 随 App 改版更新）
SIG = {
    # 2026-12-01 夜修（P0 自己页误判 unknown）：实测 00:12 的 UI 树，自己页已改版：
    #   旧文案「编辑昵称」「我的展示标识」全部消失，只剩「个性商城」1 个命中，
    #   于是 detect 判 unknown → 切号 13 次全报「回不到自己页(unknown)」、
    #   nav 反复 am start/重启 App。改版后稳定文案换成下面这组（实测均在页上）。
    "me": ["个性商城", "被关注", "看过我", "灵魂空间"],
    # 2026-12-02 实测：「发送」「长按说话」在会话页已不存在（只剩一个「语音」按钮），
    #   但 chat 的主判据是 res=et_sendmessage（输入框），不受影响；这里补当前实际文案兜底。
    "chat": ["文明聊天", "语音", "表情"],
    "square": ["推荐", "同城", "关注"],
    # 🔴 2026-11-08（P0 空烧根因）：App 改版把匹配入口从「开始匹配」改成
    #   「立即寻找懂你的人」，旧判据只剩「灵魂匹配」1 个命中 → 永远 < 2 →
    #   星球页被判 unknown → nav 每轮 back/am start/重启 App，实测 20:00-21:00
    #   连续 12 轮匹配全失败、整点小时零回复。这里补齐新文案并降到结构判据优先。
    # 2026-12-02 实测：「立即寻找懂你的人」「开始匹配」「群聊派对」已从星球页消失，
    #   只剩「灵魂匹配」「语音匹配」两个命中（刚好卡在 2 个阈值上）——结构判据必须补上。
    "planet": ["灵魂匹配", "语音匹配", "立即寻找懂你的人", "开始匹配", "群聊派对"],
}

_NUM_RE = re.compile(r"^\d{1,3}$")


def detect(snap):
    """返回页面类型：chatlist / chat / greeting / square / me / planet / unknown。

    chatlist 必须是**强判据**（真的存在会话列表 RecyclerView 且有 >=2 行），
    不能用「底栏在 + 没别的特征」兜底 —— 那样任何带底栏的页面都会被误判，
    等于没判断。
    """
    texts = set(t for t in snap.texts() if t)

    # 新招呼详情页（NewGreetingDetailActivity）：
    # 标题「收到的新招呼」+ 详情页特征文本「发消息后对话框将会被放出哦」/「暂无更多未读消息」。
    # 🔴 2026-11-06 事故（121 轮 blocked，08:47~11:12，33 条未读无人回）：
    #   会话列表里的系统聚合行「收到的新招呼 · 有 N 个新招呼」也带这五个字，
    #   旧判据只要屏上出现这五个字就判 greeting → 整张列表被误判成详情页，
    #   nav 点聊天原地打转（列表本来就是聊天 tab）、全轮 blocked。
    #   修复：必须同时带详情页特征文本才算 greeting；列表行场景落回 chatlist 判据。
    if "收到的新招呼" in texts and (
        "发消息后对话框将会被放出哦" in texts or "暂无更多未读消息" in texts
    ):
        return "greeting"

    # chat 页最强判据：输入框 resource-id 或「发送」
    if snap.find(res="et_sendmessage", limit=1) or snap.find(res="sendmessage", limit=1):
        return "chat"
    # 2026-11-19 修复 FLOW-09：原「发送」单文本判 chat 过宽（广场发帖/招呼详情等页也带「发送」
    # 按钮 → 误判成 chat）。收紧为「发送」文本 + 输入框 resource-id 同时存在才算 chat。
    if (
        "发送" in texts
        and (snap.find(res="et_sendmessage", limit=1) or snap.find(res="sendmessage", limit=1))
        and not (("聊天" in texts) and ("广场" in texts))
    ):
        return "chat"

    # 🔴 2026-11-08（结构判据优先，文案只做兜底）：
    #   星球页独有的 resource-id 是 `currentOnlineNumTv`（「当前 N 人在线」）。
    # 🔴 2026-12-02 实测：`currentOnlineNumTv` 在四个 tab 页**全部不可见**（已失效），
    #   星球页只剩文本判据「灵魂匹配 + 语音匹配」勉强凑够 2 个。
    #   改用当前实测「只在星球页可见」的一组 res（四个 tab 交叉验证过）：
    #     planetSelect / soulMatchCard / matchCardPanel / functionCardPanel
    #   `currentOnlineNumTv` 保留在列表末尾，万一旧版回滚还能命中。
    for _res in ("planetSelect", "soulMatchCard", "matchCardPanel",
                 "functionCardPanel", "currentOnlineNumTv"):
        if snap.find(res=_res, limit=1):
            return "planet"

    # 🔴 2026-12-02：广场页原来**只有文本判据**（推荐/同城/关注），三个词全是通用词，
    #   任何改版都可能失效。补上实测「只在广场页可见」的结构判据（四页交叉验证）。
    for _res in ("pager_square", "squareSelect", "tabs_square", "llSquare"):
        if snap.find(res=_res, limit=1):
            return "square"

    # 🔴 2026-12-01 夜修（P0）：自己页的结构判据优先于文案 ——
    #   实测 res-id `meAvatar` 只在自己页出现（头像控件），改版也不变；
    #   命中即 me，彻底摆脱「文案改名 → 整页 unknown」。
    #   2026-12-02 复核：`meAvatar` 仍在，且只在「自己」页可见（四页交叉验证）。
    for _res in ("meAvatar", "ivSideBar", "avatarShopEntranceView"):
        if snap.find(res=_res, limit=1):
            return "me"

    for page, keys in SIG.items():
        if page == "chat":
            continue
        hit = sum(1 for k in keys if k in texts)
        if hit >= 2:
            return page

    # 🔴 2026-12-01 夜修（P2 页面误判）：原判据要求 rows>=2。实测转场首帧
    #   常把整张列表解析成 1 行（00:01~08:51 共 405 次「列表解析：1 行」），
    #   于是 chatlist 被判 unknown → nav/flow/clear 反复重试/重取树。
    #   list_view() 本身已用 conversation_list 稳定 res-id + 高度/结构三重校验，
    #   只要它成立，1 行也是真列表；放宽到 >=1 可显著减少转场期 unknown。
    try:
        from .chatlist import list_view, rows
        if list_view(snap) is not None and len(rows(snap)) >= 1:
            return "chatlist"
    except Exception:
        pass

    return "unknown"


def badges(snap, tab_y_min=1500):
    """读底栏红点数字：返回 {tab上方的文本: 数字}。

    实测：广场 tab 的红点是 TextView '6' at (299,1510,333,1544)，
    聊天 tab 是 TextView '12' at (626,1510,660,1544)，都在图标右上角、
    且 y 都在 1500~1560 区间（比 tab 文字 y=1571 更靠上）。

    🔴 2026-11-19 修复 FLOW-10：原实现把 900x1600 的 bounds / y 阈值 / x 分档
    直接硬编码，换分辨率（如 1080x1920）后红点全部落空。现用 Device.wm_size()
    拿真实分辨率，按 sx=width/900、sy=height/1600 归一化所有阈值后再判。
    """
    # 2026-11-19 修复 FLOW-10：按真实分辨率归一化；拿不到 wm_size 时退回 900x1600 基准
    try:
        from ..core.device import Device
        w, h = Device.get().wm_size()
        sx, sy = w / 900.0, h / 1600.0
    except Exception:
        sx, sy = 1.0, 1.0

    y_min = tab_y_min * sy          # 基准 1500 归一化
    y_max = 1570 * sy               # 基准 tab 文字上沿
    out = {}
    for n in snap.nodes:
        if not n.visible:
            continue
        t = n.text.strip()
        if not _NUM_RE.match(t):
            continue
        x1, y1, x2, y2 = n.bounds
        if y1 < y_min or y1 > y_max:
            continue
        # 按 x 归到对应的 tab 区间（基准 900 宽四等分 → 201/402/699 归一化）
        nx1 = x1 / sx
        if nx1 < 201:
            out["星球"] = int(t)
        elif nx1 < 402:
            out["广场"] = int(t)
        elif nx1 < 699:
            out["聊天"] = int(t)
        else:
            out["自己"] = int(t)
    return out
