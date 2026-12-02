# -*- coding: utf-8 -*-
"""账号轮转：榨干配额 或 强制 8 小时切号。

旧口径（soul_daemon 2026-10-05 拍板，这里原样复刻）：

  · 切号前提 = **三条同时成立**，且持续 `dry_hold_min`(30) 分钟：
      ① 无人可聊（真待回 = 0）
      ② 没人可唤醒（唤醒池 = 0，或池里有人但都还在冷却 —— 关键是「当下走不走得通」）
      ③ 没有匹配次数（今日剩余 = 0）
  · 连续在线 ≥ 8h → **强制切号**（不等三条件）
  · 切走后 4h 内不得切回该号；两次切号间隔 ≥ 30min
  · 只有 2 个号 → 目标即「另一个」；无号可切则原地不动（宁可等，绝不乱切）

用户 2026-11-02 补充：「除非无人可聊，不然不要出现空烧 / 长时间等待」。
  → 三条件评估是**每轮都做**（很便宜：待回/唤醒池都查本地库），
    只有第 ③ 条要开 UI 读星球页，限频 10 分钟。
"""
import os
import time

from core.log import get_logger
from core.paths import STATE, SOUL_PKG

log = get_logger("brain.acct")

QUOTA_CHECK_EVERY = 600      # 读匹配次数（要开星球页）最密 10 分钟一次
FORCE_SWITCH_H = 8.0         # 连续在线超过 8h 强制切号
FORCE_HARD_H = 10.0          # 硬顶：超过 10h 不管有没有红点都切（账号风控优先）
                             # 为什么要有：切号已下移到「回复之后」，而红点几乎永远清不完
                             # → 若以红点为唯一条件，账号会一直在线不切（实测 42h 未切）。
DRY_HOLD_MIN = 30            # 三条件持续 30 分钟才切
# ⚠️ 2026-11-08：SWITCH_COOL_H **没有实现**。全仓只有这里定义 + daemon.py:401 的
#   一句注释在引用它，没有任何代码读它来做「切走后 4h 内不切回该号」的判定。
#   保留符号是因为 daemon.py 的注释靠它说明设计意图；真要做冷却请显式实现并接线，
#   别以为改这个数字就会生效。
SWITCH_COOL_H = 4.0          # 设计值：切走后 4h 内不切回该号（未接线）
MIN_GAP_MIN = 10             # 两次切号至少间隔 10 分钟（用户 2026-11-02 拍板选 2：
                             # 一个号待 5 分钟→切→再待 5 分钟，轮转快但不至于高频切号撞车）
# 🔴 用户 2026-11-02：「整个流程走完之后 5 分钟没有新消息就切号吧」
#    这是"榨干"的另一种表达 —— 这个号已经没机会了，换一个继续找。
# 🔴🔴 2026-11-08：下面这行原来写 `IDLE_SWITCH_MIN = 5`，然后在文件第 220 行
#   又被 `IDLE_SWITCH_MIN = float(os.environ.get("SOUL_IDLE_SWITCH_MIN","30") or 30)`
#   整个覆盖掉 —— 模块级代码，import 完就是 30。也就是说这里的 5 **从来没有生效过**，
#   而改这一行的人会以为改了（陷阱）。现在删掉 5，唯一的定义留在第 220 行（可被
#   环境变量覆盖）。要调空闲切号阈值：设 SOUL_IDLE_SWITCH_MIN，别改这里。
# 🔴 2026-11-04（闭环）：**切号尝试失败要退避**。
#   实测 02:06~02:12 强制切号连续失败（点击后 uid 没变），因为成功才更新 last_switch，
#   失败不留痕 → 下一轮又重开账号面板、点行、重启 App，每次 30~60s 全白烧，
#   还把设备占着让回复更慢。现在失败也记时间，退避 30 分钟内不再试。
FORCE_RETRY_GAP_MIN = 30

# 🔴 2026-11-10（P0 修复）：一次切号最多点几个候选账号行。
#   原代码是硬编码 `for attempt in range(2)` —— 面板里有 3 个号时第 3 个**永远点不到**。
#   夜间实测（11-09 22:00~11-10 07:12）：06:27 / 07:01 两次强制切号，日志都是
#     「面板候选账号行 3 个」→「尝试切到第 1/2 个」→「切完 uid 没变」→ 退避 30 分钟。
#   一晚空转 4 次，同一账号硬扛 9.8h（越过 8h 强制阈值 4 次）。上限 6 只是防呆。
SWITCH_MAX_TRY = 6

SWITCH_FILE = STATE / "switch_book.json"


def _switch_backoff_left():
    """上次切号**尝试失败**后的剩余退避分钟（0 = 不在退避）。"""
    try:
        d = _load()
        t = float(d.get("last_switch_try") or 0)
        if not t:
            return 0.0
        # 2026-12-01 夜修（P1 切号失败风暴）：固定 30min 退避导致「回不到自己页」
        #   连续失败 12 次/6.5h，每次都重走 nav 8 次 + am start/重启 App。
        #   改为按连续失败次数指数退避（30→60→120→240 封顶），成功即清零。
        n = int(d.get("fail_n") or 0)
        gap = min(FORCE_RETRY_GAP_MIN * (2 ** max(0, n - 1)), 240)
        return max(0.0, gap - (time.time() - t) / 60.0)
    except Exception:
        return 0.0


# ---------------- 切号台账 ----------------
def _load():
    import json
    try:
        return json.loads(SWITCH_FILE.read_text("utf-8"))
    except Exception:
        return {}


def _save(d):
    import json
    try:
        SWITCH_FILE.parent.mkdir(parents=True, exist_ok=True)
        SWITCH_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
    except Exception as e:
        log.warning("保存切号台账失败: %r", e)


def online_hours():
    """本账号连续在线时长（从第一次见到它的时间算）。"""
    d = _load()
    return (time.time() - float(d.get("online_since") or time.time())) / 3600.0


def note_online(uid):
    """记录当前账号的在线起点（换号时清零重算）。"""
    d = _load()
    if str(d.get("cur_uid") or "") != str(uid):
        d["cur_uid"] = str(uid)
        d["online_since"] = time.time()
        _save(d)
        log.info("账号 %s 在线计时开始", uid)


def last_switch_ago_min():
    d = _load()
    ts = float(d.get("last_switch") or 0)
    return (time.time() - ts) / 60.0 if ts else 1e9


# ---------------- 切号冷却（P1-B7，SWITCH_COOL_H 接线） ----------------
# 🔴 2026-11-15（P1-B7）：SWITCH_COOL_H=4 原来只在定义处被引用，无任何代码读它
#   做「切走后 4h 内不切回该号」判定。这里显式实现：
#     · _note_switch(before, after)：切号成功时记 switch_from / switch_to / switch_ts
#     · _target_cool_left(uid)：查「目标号 uid 是否在冷却期」，返回剩余分钟（0=不在冷却）
def _note_switch(before, after):
    """切号成功后记录「从 before 切到 after」。"""
    try:
        d = _load()
        d["switch_from"] = str(before or "")
        d["switch_to"] = str(after or "")
        d["switch_ts"] = time.time()
        _save(d)
        log.info("切号冷却记录：%s -> %s（%.0fh 内不切回）",
                 before, after, SWITCH_COOL_H)
    except Exception as e:
        log.debug("记切号冷却异常（不影响切号）: %r", e)


def _target_cool_left(uid):
    """目标号 uid 是否还在「切走后 SWITCH_COOL_H 内不切回」冷却期。

    返回剩余冷却分钟；0 表示不在冷却。冷却对象 = **刚离开的号**（switch_from）：
    只有目标 uid == 刚离开的号才命中，4h 内阻止切回它（防高频来回切）。
    """
    try:
        d = _load()
        sf = str(d.get("switch_from") or "")
        ts = float(d.get("switch_ts") or 0)
        if not sf or not ts:
            return 0.0
        if str(uid) != sf:
            return 0.0                     # 目标不是刚离开的号 → 不受冷却
        return max(0.0, SWITCH_COOL_H * 60.0 - (time.time() - ts) / 60.0)
    except Exception:
        return 0.0


def _switch_cool_blocked(db):
    """切号入口冷却检查：当前号是否在「刚切走那个号」的 4h 冷却里。

    只有 2 个号时，切号目标 = 刚离开的号（switch_from）。当当前号 == switch_to
    （刚切到的号）且 switch_from 冷却未到 → 想切回它 → 阻止。
    返回 (blocked, left_min)。
    """
    try:
        d = _load()
        sf = str(d.get("switch_from") or "")
        st_to = str(d.get("switch_to") or "")
        ts = float(d.get("switch_ts") or 0)
        if not sf or not ts or not st_to:
            return False, 0.0
        # 当前号（db.uid 或台账 cur_uid）
        _cur = ""
        try:
            _cur = str(db.uid)
        except Exception:
            _cur = str(d.get("cur_uid") or "")
        if not _cur:
            return False, 0.0
        # 只有当前号 == 刚切到的号，才会想切回刚离开的号
        if _cur != st_to:
            return False, 0.0
        left = max(0.0, SWITCH_COOL_H * 60.0 - (time.time() - ts) / 60.0)
        return (left > 0), left
    except Exception:
        return False, 0.0


# ---------------- 三条件评估 ----------------
def read_quota(actor):
    """读星球页**灵魂匹配**卡片的「今日剩余 N 次」。返回 (剩余, 是否读到)。

    🔴 2026-11-08 21:3x（切号被卡死的真根因，实测截图 + UI 树）：
      星球页现在是**两张卡并排**：
        左：灵魂匹配 / 「立即寻找懂你的人」（App 改版后**不再显示次数**）
        右：语音匹配 / 「今日剩余3次」
      旧实现把整页文本拼起来找「剩余 N 次」，抓到的是**语音匹配**的 3，
      于是 preflight 一直报「今日还剩 3 次匹配」→ 永不切号；
      而 daemon 侧的记录是「今日匹配额度已用完」。两边打架，人卡在同一个号上。
      修法：只在**左半边（灵魂匹配卡片）**里找次数；找不到就老实返回「读不到」。
    """
    from brain import nav

    snap, pg = nav.to_tab(actor, "星球")
    if pg != "planet":
        return None, False
    import re

    # 灵魂匹配卡片的右边界：用标题节点的几何定，定不到就取屏幕左半
    left_max = 450.0
    for n in snap.nodes:
        if n.visible and (n.text or "").strip() == "灵魂匹配":
            left_max = (n.bounds[0] + n.bounds[2]) / 2.0 + 60
            break

    for n in snap.nodes:
        if not n.visible:
            continue
        t = (n.text or "").strip()
        if not t or n.bounds[0] >= left_max:
            continue
        m = re.search(r"剩余\s*(\d+)\s*次", t)
        if m:
            return int(m.group(1)), True
    for n in snap.nodes:
        if not n.visible or n.bounds[0] >= left_max:
            continue
        t = (n.text or "").strip()
        if "次数已用完" in t or "次数用完" in t:
            return 0, True
    return None, False


def evaluate(actor, db, st, force_quota=False):
    """三条件评估。返回 (should, why)。

    只读，不做任何写操作；读不到的一律当「未知 -> 不切」（旧代码踩过：
    读库失败被当成"池空了"→ 误切号）。
    """
    now = time.time()

    # ① 无人可聊
    try:
        pend = db.pending()
        real = [p for p in pend if not p[0].is_official]
        if real:
            return False, "有人可聊(%d)" % len(real)
    except Exception as e:
        return False, "pending 探测失败（未知）: %r" % e

    # ② 没人可唤醒（池空 或 都在冷却）
    try:
        from brain import wake as W
        cands = W.candidates(db, limit=6)
        if cands:
            gap = W.WAKE_EVERY if hasattr(W, "WAKE_EVERY") else 60
            last = float(st.get("last_wake", 0) or 0)
            if last and (now - last) < gap:
                pass                      # 冷却中 -> 这条路也算堵
            else:
                return False, "唤醒池 %d 人（可唤）" % len(cands)
    except Exception as e:
        return False, "唤醒池未知 -> 不切号: %r" % e

    # ③ 没有匹配次数（限频读 UI）
    rec = _load().setdefault("quota", {})
    q, ok = None, False
    if not force_quota and rec.get("q") is not None and (now - float(rec.get("t") or 0)) < QUOTA_CHECK_EVERY:
        q, ok = rec["q"], True
        log.info("匹配次数（缓存 %.0fs 前）: %s", now - float(rec.get("t") or 0), q)
    else:
        q, ok = read_quota(actor)
        if ok:
            d = _load()
            d["quota"] = {"q": q, "t": now}
            _save(d)
            log.info("匹配次数（现读）: %s", q)
    if not ok:
        # 🔴 2026-11-08 21:3x（用户口径「脚本切号」+ App 改版）：
        #   左卡（灵魂匹配）改版后不再显示剩余次数 → 读不到是**常态**，不是异常。
        #   旧策略「读不到就不切」会让号永远卡在同一个账号（实测 18:07~18:57 连续 9 次）。
        #   新策略：读不到时用**空闲时长**兜底 —— 已经空闲 ≥30 分钟且没有可处理的人，
        #   就允许切号（用户要的是"这个号没活干了就换"，不是"读不到就死等"）。
        if _idle_minutes(st) >= IDLE_SWITCH_MIN:
            log.warning("匹配次数读不到，但已空闲 %.0f 分钟（≥%.0f）→ 允许切号兜底",
                        _idle_minutes(st), IDLE_SWITCH_MIN)
            return True, "次数未知 + 空闲 %.0f 分钟" % _idle_minutes(st)
        return False, "匹配次数读不到（未知）-> 不切号（空闲 %.0f 分钟）" % _idle_minutes(st)
    if q and q > 0:
        return False, "还有 %d 次匹配" % q

    return True, "三条件成立（无人可聊 / 无人可唤醒 / 匹配次数 0）"


def _quota_cached(actor, force=False):
    """读匹配额度（带缓存，10 分钟内不重复开星球页）。返回 (次数, 是否读到)。"""
    now = time.time()
    rec = _load().get("quota") or {}
    if (not force and rec.get("q") is not None
            and (now - float(rec.get("t") or 0)) < QUOTA_CHECK_EVERY):
        return rec["q"], True
    q, ok = read_quota(actor)
    if ok:
        d = _load()
        d["quota"] = {"q": q, "t": now}
        _save(d)
    return q, ok


IDLE_SWITCH_MIN = float(os.environ.get("SOUL_IDLE_SWITCH_MIN", "30") or 30)
_LAST_ACTIVE = {"t": 0.0}


def mark_active():
    """主循环每处理一件事（回消息/匹配/唤醒）就调一次，用来算「空闲多久」。"""
    _LAST_ACTIVE["t"] = time.time()


def _idle_minutes(st):
    """空闲分钟数：优先用最近一次业务活动时间，退回首轮时间。"""
    t = max(_LAST_ACTIVE["t"], float(st.get("round0", 0) or 0))
    if not t:
        return 0.0
    return max(0.0, (time.time() - t) / 60.0)


def preflight(actor, db, st):
    """切号前体检：确认这个号真的没活干了。

    🔴 用户 2026-11-02：「切号之前一定要确认当前账号是否还有未回的消息、
       匹配额度是否归零、唤醒好友是否完成等等一系列问题」。
    原实现里「空闲 5 分钟切号」那条路**直接切**，跳过了三条件检查 ——
    哪怕还有 9 条未读、还有 20 次匹配额度，也会被切走。这个函数就是补这个洞。

    返回 (ok, [未完成项])。读不到的一律当作「未完成」（保守，宁可不切）。
    """
    blockers = []

    # ① 库里未读 —— 只算**真人待回**（设备还在 + 末条是她 + 不在冷却）
    #
    # 🔴 2026-11-08 21:3x（用户口径「脚本切号」切不动的真根因）：
    #   旧实现直接 `SELECT COUNT(*) ... unReadCount>0`，把**僵尸会话**也算进去：
    #   Soul 清过历史的库里，镜像仍有 1300 个会话，其中 211 个在 App 里早就不存在，
    #   它们的 unReadCount 永远 >0 → 切号闸一直报「库里 12 个会话未读」→ 永不切号。
    #   实测 18:07~18:57 连续 9 次「空闲 130~180 分钟，但还有 3 项没做完 → 先不切号」，
    #   匹配额度早就用完，号一直卡在同一个账号上。
    #   现在口径和「红点闸 / candidates()」统一：只有真能去回的人才算未完成。
    try:
        from brain import pendingq as PQ
        from data import imdb as _IM
        _devref = getattr(db, "dev", None)
        _live = _IM.device_live_uids(_devref, db.uid) if _devref is not None else None
        _rows = db.con.execute(
            "SELECT sessionId, toUserId FROM session WHERE unReadCount > 0").fetchall()
        _real = []
        for _sid, _to in _rows:
            _sid = str(_sid)
            if _live is not None and str(_to or "") not in _live:
                continue                      # App 里已经没有这个会话（僵尸）
            _last, _src = db.latest(_sid)
            if _last is None or str(_last.sender) == str(db.uid):
                continue                      # 末条是我发的 / 没有消息
            if PQ.should_skip(_sid, getattr(_last, "text", "") or ""):
                continue                      # 冷却中（刚找过没找到）
            _real.append(_sid)
        if _real:
            blockers.append("库里 %d 个会话未读（真人待回）" % len(_real))
    except Exception as e:
        blockers.append("读未读数失败（未知）: %r" % e)

    # ② 待回（末条是她发的，含已读未回）
    try:
        from brain import pendingq as PQ
        cands = PQ.candidates(db, limit=3)
        if cands:
            blockers.append("%d 个待回未处理" % len(cands))
    except Exception as e:
        blockers.append("待回探测失败（未知）: %r" % e)

    # ③ UI 上还有没有红点
    try:
        from brain import clear as CL
        # 🔴 2026-11-08（库直读 P0）：传 db 走库判定 —— 屏幕行内红点
        #   `unread_msg_number` 实测 4/4 轮 0 个节点，旧判据恒 False，
        #   会让切号闸误以为「已清干净」。
        has_dot, badge, ndots = CL.has_dot_now(actor, db=db)
        if has_dot:
            blockers.append("聊天角标 %s（当前屏红点 %d）" % (badge, ndots))
    except Exception as e:
        log.debug("红点探测失败: %r", e)

    # ④ 匹配额度没榨干
    try:
        q, qok = _quota_cached(actor)
        if not qok:
            blockers.append("匹配额度读不到（未知）")
        elif q and q > 0:
            blockers.append("今日还剩 %d 次匹配" % q)
    except Exception as e:
        blockers.append("匹配额度异常（未知）: %r" % e)

    # ⑤ 唤醒还没跑（刚跑过就不算阻塞，否则人多的时候永远切不了）
    try:
        from brain import wake as W
        last_wake = float(st.get("last_wake", 0) or 0)
        recently = (time.time() - last_wake) < 600      # 10 分钟内唤过 = 本轮已做
        if not recently and W.candidates(db, limit=1):
            blockers.append("还有可唤醒的老友没唤（上次唤醒在 %.0f 分钟前）"
                            % ((time.time() - last_wake) / 60 if last_wake else -1))
    except Exception as e:
        log.debug("唤醒探测失败: %r", e)

    return (len(blockers) == 0), blockers


def maybe_switch(actor, dev, db, st, force_quota=False):
    """决定并执行切号。返回 (switched, why)。"""
    from brain import nav

    # 冷却与间隔
    if last_switch_ago_min() < MIN_GAP_MIN:
        return False, "距上次切号 %.0f 分钟（< %d）" % (last_switch_ago_min(), MIN_GAP_MIN)
    _bo = _switch_backoff_left()
    if _bo > 0:
        return False, "上次切号失败，退避中（剩 %.0f 分钟）" % _bo
    # 🔴 2026-11-15（P1-B7）：切走后 4h 内不切回该号（SWITCH_COOL_H 接线）。
    #   只有 2 个号时目标 = 刚离开的号，冷却期内阻止切回，防高频来回切。
    _cbl, _cmin = _switch_cool_blocked(db)
    if _cbl:
        return False, "刚切走那个号还在 %.0f 分钟冷却（SWITCH_COOL_H=%.0fh 内不切回）" % (
            _cmin, SWITCH_COOL_H)

    # 空闲切号的时间基准 + 当前在线时长
    idle_min = (time.time() - float(st.get("last_msg_ts") or 0)) / 60.0
    oh = online_hours()

    # ⏰ 8h 强制切号：最高优先，**不等任何条件**（用户 2026-11-04 拍板：强制就是强制）
    #    原来这里也走 preflight，被「库里未读/匹配额度」拦住 → 一个号连续在线 40h+
    #    都不切（实测 online_since=11-02 07:52，acct.log 每轮都报「暂缓强制切号」）。
    if oh >= FORCE_SWITCH_H:
        log.warning("⏰ 已连续在线 %.1fh（≥%.0fh）→ 强制切号（不等三条件/体检）",
                    oh, FORCE_SWITCH_H)

    # 💤 空闲切号：整轮流程都走完 + 5 分钟没新消息
    #    必须先体检（用户 2026-11-02）—— 不体检的话哪怕还有未读/额度/可唤醒也照样切。
    elif idle_min >= IDLE_SWITCH_MIN:
        ok, blockers = preflight(actor, db, st)
        if not ok:
            log.info("💤 空闲 %.1f 分钟，但还有 %d 项没做完 → 先不切号：%s",
                     idle_min, len(blockers), "；".join(blockers))
            return False, "未完成 %d 项: %s" % (len(blockers), blockers[0])
        log.warning("💤 空闲 %.1f 分钟且确认没活干（无未读/无待回/额度 0/已唤醒）→ 切号",
                    idle_min)

    # 🔥 榨干：三条件成立并持续 30 分钟
    else:
        should, why = evaluate(actor, db, st, force_quota=force_quota)
        if not should:
            st["dry_since"] = 0
            return False, why
        since = float(st.get("dry_since") or 0)
        if not since:
            st["dry_since"] = time.time()
            return False, "三条件成立，开始计时（需持续 %d 分钟）" % DRY_HOLD_MIN
        held = (time.time() - since) / 60.0
        if held < DRY_HOLD_MIN:
            return False, "三条件已成立 %.0f 分钟（需 %d）" % (held, DRY_HOLD_MIN)
        log.warning("🔥 账号已榨干（三条件持续 %.0f 分钟）→ 切号", held)

    # 执行（三个分支都汇合到这里，统一更新台账；修掉了原「空闲切号直接 return
    #       不记 last_switch」的隐患）
    ok, why = switch_account(actor, dev)
    if ok:
        d = _load()
        _prev_uid_sw = str(d.get("cur_uid") or "")
        _target_uid_sw = str(d.get("last_switch_to_uid") or "")
        d["last_switch"] = time.time()
        d["prev_uid"] = _prev_uid_sw
        d["online_since"] = time.time()     # 新号重新计时
        d["dry_since"] = 0
        d["last_switch_try"] = 0            # 成功 → 清掉失败退避
        d["fail_n"] = 0                     # 成功 → 清零连续失败计数
        _save(d)
        # 2026-11-19 修复 FLOW-17：切号成功后补调 note_online(新uid)，确保
        #   cur_uid/online_since 重算。原来只手写 online_since，若某轮漏写，
        #   online_hours() 仍按旧号起点算 → 新号一上线就被误判「已在线 8h」
        #   → 立刻再触发强制切号（切号风暴/退避）。note_online 内部只在
        #   cur_uid 变化时重置，与上面手写不冲突（幂等）。
        try:
            note_online(_target_uid_sw or _prev_uid_sw)
        except Exception as _e:
            log.debug("切号后重置在线计时异常（不影响切号）: %r", _e)
        # 🔴 2026-11-15（P1-B7）：切号成功记录 switch_from/switch_to/switch_ts，
        #   供 _target_cool_left 做「切走后 4h 不切回该号」判定（maybe/force 同接）。
        try:
            # 2026-12-01 夜修（P1 切号冷却记错目标）：switch_from 必须是切号前的
            #   旧号，switch_to 必须是切到的目标号。原实现两个都从切号前的 d 里取，
            #   实测 switch_book: switch_from=402857053, switch_to=402857053 →
            #   _switch_cool_blocked 永远不命中（当前 966 != switch_to 402）→
            #   「4h 内不切回刚离开的号」保护完全失效。
            _note_switch(_prev_uid_sw, _target_uid_sw or _load().get("cur_uid"))
        except Exception as _e:
            log.debug("记切号冷却异常（不影响切号）: %r", _e)
        st["dry_since"] = 0
        st["last_match"] = 0
        st["last_wake"] = 0
    else:
        # 🔴 2026-11-04（闭环）：失败也留痕，否则下一轮又重开面板空烧 30~60s
        #   （实测 02:06~02:12 连续 3 次尝试全失败，每轮白烧）。
        d = _load()
        d["last_switch_try"] = time.time()
        d["fail_n"] = int(d.get("fail_n") or 0) + 1
        _save(d)
        _n = int(d.get("fail_n") or 0)
        _gap = min(FORCE_RETRY_GAP_MIN * (2 ** max(0, _n - 1)), 240)
        log.warning("切号失败（%s）→ 退避 %d 分钟内不再试（连续失败 %d 次）",
                    why, _gap, _n)
    return ok, why


def force_switch_if_due(actor, dev, db, st):
    """8h 强制切号（用户 2026-11-04 拍板）：每轮 cycle 早期调用，到点就切。

    为什么单独拆出来：maybe_switch 在 cycle 第⑥步，前面只要有回复/唤醒/匹配
    就 return，永远走不到 —— 实测一个号连续在线 41h+ 都不切。强制切号必须在
    每轮早期检查，不做 preflight/evaluate（强制就是强制，不等任何条件）。
    返回 (switched, why)。
    """
    if last_switch_ago_min() < MIN_GAP_MIN:
        return False, "距上次切号 %.0f 分钟（< %d）" % (last_switch_ago_min(), MIN_GAP_MIN)
    _bo = _switch_backoff_left()
    if _bo > 0:
        return False, "上次切号失败，退避中（剩 %.0f 分钟）" % _bo
    # 🔴 2026-11-15（P1-B7）：强制切号也受 4h 冷却约束（切走后 4h 内不切回该号）。
    _cbl, _cmin = _switch_cool_blocked(db)
    if _cbl:
        return False, "刚切走那个号还在 %.0f 分钟冷却（SWITCH_COOL_H=%.0fh 内不切回）" % (
            _cmin, SWITCH_COOL_H)
    oh = online_hours()
    if oh < FORCE_SWITCH_H:
        return False, "在线 %.1fh（<%.0fh）" % (oh, FORCE_SWITCH_H)
    log.warning("⏰ 已连续在线 %.1fh（≥%.0fh）→ 强制切号（不等三条件/体检）",
                oh, FORCE_SWITCH_H)
    ok, why = switch_account(actor, dev)
    if ok:
        d = _load()
        _prev_uid_sw = str(d.get("cur_uid") or "")
        _target_uid_sw = str(d.get("last_switch_to_uid") or "")
        d["last_switch"] = time.time()
        d["prev_uid"] = _prev_uid_sw
        d["online_since"] = time.time()     # 新号重新计时
        d["dry_since"] = 0
        d["last_switch_try"] = 0            # 成功 → 清掉失败退避
        d["fail_n"] = 0                     # 成功 → 清零连续失败计数
        _save(d)
        # 2026-11-19 修复 FLOW-17：同 maybe_switch，补调 note_online(新uid)
        #   确保 force 分支切号成功后 online_since 也被重算（防切号风暴）。
        try:
            note_online(_target_uid_sw or _prev_uid_sw)
        except Exception as _e:
            log.debug("切号后重置在线计时异常（不影响切号）: %r", _e)
        # 🔴 2026-11-15（P1-B7）：切号成功记录 switch_from/switch_to/switch_ts，
        #   供 _target_cool_left 做「切走后 4h 不切回该号」判定（maybe/force 同接）。
        try:
            # 2026-12-01 夜修（P1 切号冷却记错目标）：switch_from 必须是切号前的
            #   旧号，switch_to 必须是切到的目标号。原实现两个都从切号前的 d 里取，
            #   实测 switch_book: switch_from=402857053, switch_to=402857053 →
            #   _switch_cool_blocked 永远不命中（当前 966 != switch_to 402）→
            #   「4h 内不切回刚离开的号」保护完全失效。
            _note_switch(_prev_uid_sw, _target_uid_sw or _load().get("cur_uid"))
        except Exception as _e:
            log.debug("记切号冷却异常（不影响切号）: %r", _e)
        st["dry_since"] = 0
        st["last_match"] = 0
        st["last_wake"] = 0
    else:
        # 🔴 2026-11-04（闭环）：失败也留痕，否则下一轮又重开面板空烧 30~60s
        #   （实测 02:06~02:12 连续 3 次尝试全失败，每轮白烧）。
        d = _load()
        d["last_switch_try"] = time.time()
        d["fail_n"] = int(d.get("fail_n") or 0) + 1
        _save(d)
        _n = int(d.get("fail_n") or 0)
        _gap = min(FORCE_RETRY_GAP_MIN * (2 ** max(0, _n - 1)), 240)
        log.warning("切号失败（%s）→ 退避 %d 分钟内不再试（连续失败 %d 次）",
                    why, _gap, _n)
    return ok, why


# ════════════════════════════════════════════════════════════════════
# 切号 UI 适配（2026-12-02 实测新版客户端）
#
# 旧路径（≤2026-11）：自己页左上「切换用户」图标 → 半屏弹窗面板
# 新路径（2026-12-02）：自己页左上「侧边栏」→ 抽屉 → 「切换账号」→ 整页列表
#
# 实测证据（19:00 往返切号两次，uid 均正确变化）：
#   抬头仰望星空 = 96691646
#   离殇描绘未来时光 = 402857053
#   「自己」页左上图标 desc='侧边栏' bounds=[24,62][84,122]
#   抽屉「切换账号」TextView [120,955][240,996]，可点父 ViewGroup [32,925][740,1025]
#   切号页：标题「切换账号」+ 账号行 LinearLayout[32,149][900,278] +
#           添加账号行 LinearLayout[32,407][900,536]
#   back 栈：切号页 → 抽屉 → 自己页（不会退出 App）
# ════════════════════════════════════════════════════════════════════

# 账号行几何特征（新旧 UI 通用）：宽 > 700、行高 100~200
ROW_MIN_W = 700
ROW_MIN_H = 100
ROW_MAX_H = 200


def _switch_page_texts(snap):
    try:
        return "\n".join(snap.texts())
    except Exception:
        return ""


def _in_switch_page(snap):
    """是否在「切换账号」整页。

    必须「切换账号」+「添加账号」同时出现：抽屉里也有「切换账号」字样，
    但抽屉没有「添加账号」→ 用后者区分，避免把抽屉误判成切号页。
    """
    t = _switch_page_texts(snap)
    return ("切换账号" in t) and ("添加账号" in t)


def _drawer_open(snap):
    """抽屉（侧边栏）是否开着。"""
    t = _switch_page_texts(snap)
    if "添加账号" in t:
        return False
    return ("切换账号" in t) and ("消息中心" in t or "设置" in t)


def _row_texts(snap, row):
    """把行容器内的全部文字拼出来，作为该行的真实标签。

    🔴 2026-12-02 关键修复：新 UI 的账号行是裸 LinearLayout，自身
       text/desc 都是空串 → Node.label == ""，旧写法
           "添加账号" not in (r.label or "")
       **永远成立**，过滤完全失效 → 「添加账号」会被当成候选账号点进去，
       跳转登录页、整轮切号白费。这里按几何包含把子节点文字聚起来。
    """
    x1, y1, x2, y2 = row.bounds
    out = []
    for n in snap.nodes:
        t = (n.text or n.desc or "").strip()
        if not t:
            continue
        cx, cy = n.center
        if x1 <= cx <= x2 and y1 <= cy <= y2:
            out.append(t)
    return " ".join(out)


def _collect_rows(snap):
    """收集切号页上的候选行，返回 (账号行, 被排除的非账号行)。"""
    allrows = [x for x in snap.nodes
               if x.clickable and x.visible
               and (x.bounds[2] - x.bounds[0]) > ROW_MIN_W
               and ROW_MIN_H <= (x.bounds[3] - x.bounds[1]) <= ROW_MAX_H]
    allrows.sort(key=lambda x: x.bounds[1])
    keep, skip = [], []
    for r in allrows:
        txt = _row_texts(snap, r)
        if "添加账号" in txt or "管理" == txt.strip():
            skip.append((r.bounds, txt))
            continue
        keep.append(r)
    return keep, skip


def _drawer_nick(snap):
    """从抽屉顶部「HI {昵称}」取当前账号昵称。

    🔴 2026-12-02：切号页的账号行 label 为空、也没有 checked/selected 标记
       （对勾是纯图片，a11y 拿不到），所以没法用 uid 定位「自己所在行」
       —— 旧逻辑 `before in r.label` 在新 UI 上永远不命中。
       唯一稳定的线索是抽屉顶部那行「HI xxx」。
    """
    for n in snap.nodes:
        t = (n.text or "").strip()
        if t.startswith("HI ") and len(t) > 3:
            return t[3:].strip()
    return ""


def _current_row_index(snap, rows):
    """用 iv_selected 对勾定位「当前账号」所在行的下标，找不到返回 -1。

    🔴 2026-12-02 实测（最可靠的一条线索）：切号页里**只有当前账号那行**
       有 iv_selected 这个 ImageView（[840,195][868,215]）。
       checked / selected 属性全是 false —— 对勾是纯图片，只能认 resource-id。
       比「抽屉昵称」稳（昵称偶尔因抽屉动画没渲染出来）也比 uid 稳
       （新 UI 行 label 为空，uid 根本匹配不上）。
    """
    for n in snap.nodes:
        if "iv_selected" not in (n.res_id or ""):
            continue
        cy = n.center[1]
        for i, r in enumerate(rows):
            if r.bounds[1] <= cy <= r.bounds[3]:
                return i
    return -1


def _open_switch_page(actor, tries=3, ctx=None):
    """从「自己」页打开「切换账号」整页。返回 (snap, ok, why)。

    ctx 若给出 dict，抽屉里读到的当前昵称会写入 ctx["nick"]，
    供调用方在切号页排除「自己所在行」。
    """
    for _ in range(tries):
        snap = actor.snap(force=True)

        if _in_switch_page(snap):
            return snap, True, "已在切号页"

        # 抽屉误留（上一轮失败退出）→ 先 back 收起，避免状态错乱
        if _drawer_open(snap):
            log.info("检测到抽屉仍开着 → back 收起")
            try:
                actor.hand.back(settle=1.0, force=True)
            except Exception:
                pass
            snap = actor.snap(force=True)

        # ① 侧边栏入口：先认 desc，再退左上角可点节点
        n = snap.hit(desc="侧边栏")
        if n is None:
            cands = [x for x in snap.nodes
                     if x.clickable and x.visible
                     and x.center[1] < 160 and x.center[0] < 160]
            if cands:
                cands.sort(key=lambda x: x.center[1] * 1000 + x.center[0])
                n = cands[0]
        if n is None:
            return snap, False, "找不到侧边栏入口(desc=侧边栏)"

        log.info("点侧边栏入口 %s", n.bounds)
        actor.hand.tap_node(n, settle=1.8)

        # ② 抽屉里点「切换账号」（文字节点不可点，hit() 会拿到可点父容器）
        tapped = False
        for _w in range(4):
            s = actor.snap(force=True)
            if _in_switch_page(s):
                return s, True, "已进切号页"
            if ctx is not None and not ctx.get("nick"):
                _nk = _drawer_nick(s)
                if _nk:
                    ctx["nick"] = _nk
                    log.info("抽屉读到当前昵称 %r", _nk)
            t = s.hit(text="切换账号") or s.hit(desc="切换账号")
            if t is not None:
                log.info("点抽屉「切换账号」%s", t.bounds)
                actor.hand.tap_node(t, settle=2.0)
                tapped = True
                break
            time.sleep(1.0)

        if not tapped:
            # 抽屉没出来（多半是广告弹窗盖住）→ 清一轮再重试
            log.warning("抽屉里没找到「切换账号」→ 尝试清弹窗后重试")
            try:
                from brain.search import dismiss_popups
                dismiss_popups(actor, tries=1)
            except Exception:
                pass
            time.sleep(0.8)
            continue

        # ③ 等整页出现
        for _w in range(4):
            s = actor.snap(force=True)
            if _in_switch_page(s):
                return s, True, "已进切号页"
            time.sleep(1.2)
        log.warning("点了「切换账号」但没进切号页（标题/添加账号都看不到）")

    return actor.snap(force=True), False, "切号页打不开"


def _dismiss_after_switch(actor, tries=2):
    """切号落地后清掉新号引导弹窗。

    🔴 2026-12-02 实测：第一次切到某个号会弹整屏「Soul未成年模式」引导
       （底部按钮「我知道了」），另有「奇遇铃」广告弹窗随机出现。
       不清掉的话后续 snap 全是弹窗文字 → 「自己」页判断失败 →
       to_tab 反复重试，整轮空烧。
    """
    closed = 0
    for _ in range(tries):
        try:
            s = actor.snap(force=True)
        except Exception:
            break
        t = _switch_page_texts(s)
        hit = None
        if "未成年模式" in t:
            hit = s.hit(text="我知道了") or s.hit(desc="我知道了")
            if hit is not None:
                log.info("[切号] 关闭「未成年模式」引导 %s", hit.bounds)
        try:
            from brain.search import dismiss_popups
            _c = dismiss_popups(actor, tries=1)
            closed += int(_c or 0)
        except Exception:
            pass
        if hit is None:
            break
        try:
            actor.hand.tap_node(hit, settle=1.5)
            closed += 1
        except Exception as e:
            log.warning("[切号] 点「我知道了」异常: %r", e)
            break
    return closed


def switch_account(actor, dev):
    """切到另一个账号（UI）。返回 (ok, why)。

    实测路径（2026-12-02 新版客户端，往返切号两次 uid 均正确变化）：
      「自己」页 → 左上「侧边栏」(desc='侧边栏'，中心 54,92) → 抽屉
                → 抽屉里「切换账号」行 → 「切换账号」整页 → 点目标账号行
                → 落回「自己」页（toast「已切换至账号XXX」）
    🔴 旧版（≤2026-11）是左上「切换用户」图标直接弹半屏面板；2026-12-02 实测
       该 desc 与入口都已不存在，排障别再照旧路径找。
    ⚠️ 必须**先滑到顶部**再点：页面滚动时节点坐标会偏 40+ px，会点到「装扮中心」。
    """
    from brain import nav

    try:
        snap, pg = nav.to_tab(actor, "自己")
        if pg != "me":
            log.warning("回不到「自己」页（%s）", pg)
            return False, "回不到自己页(%s)" % pg

        # 滑到顶（关键）
        for _ in range(3):
            actor.hand.swipe(450, 400, 450, 1300, duration=0.18, settle=0.5)

        # 🔴 2026-12-02 新版 UI：入口改成「侧边栏 → 切换账号」两跳整页。
        #   旧 desc「切换用户」在新版已不存在，见文件上方 HELPERS 区的实测记录。
        #   _ctx 收集抽屉里读到的当前昵称，用于在切号页排除「自己所在行」。
        _ctx = {"nick": ""}
        s, _ok, _why = _open_switch_page(actor, ctx=_ctx)
        if not _ok:
            log.warning("打不开切号页：%s", _why)
            return False, _why

        rows, _skipped = _collect_rows(s)
        if _skipped:
            log.info("排除非账号行 %d 个（添加账号/管理）", len(_skipped))
        if len(rows) < 2:
            log.warning("切号页只有 %d 个账号行（含当前号）→ 没号可切", len(rows))
            return False, "切号页里只有一个账号（没号可切）"

        # 🔴 不能靠「当前账号在第一行」这种硬假设 —— 切错号代价太大。
        #    做法：先记下当前 uid，切完再读一次 uid 对比；没变就换另一个账号行再试。
        from data.imdb import open_account

        # 2026-11-19 修复 FLOW-16：把「读当前 uid」抽成局部函数，每次 attempt
        #   重开面板后都要重读一次作 before（不再只在 attempt==0 前读一次）。
        #   原因：attempt>=1 重开面板后行顺序可能变化（最近使用置顶等），且
        #   重启 App 后库可能已刷新，旧 before 会失效 → 每轮基于当前真实 uid
        #   来排除「自己所在行」并做切号前后对比。
        def _read_uid():
            try:
                return str(open_account(dev).uid or "")
            except Exception as e:
                log.warning("读当前 uid 失败: %r", e)
                return ""

        before = _read_uid()

        # 2026-12-01 夜修：切号成功只记「目标 uid」，**不在这里改 cur_uid**。
        #   上层要用切号前的 cur_uid 当 switch_from；若此处先改，switch_from 也会
        #   变成新号 → 4h「不切回刚离开的号」保护失效（实测两值都被记成 402）。
        def _note_target(uid):
            try:
                _b = _load()
                _b["last_switch_to_uid"] = str(uid or "")
                _save(_b)
            except Exception as _e:
                log.debug("记切号目标异常（不影响切号）: %r", _e)

        # 候选账号行（排除「添加账号」）
        # 🔴 2026-12-02：新 UI 行容器 label 为空，必须用行内文字判断，
        #   旧的 `"添加账号" not in r.label` 对空 label 恒成立 = 没过滤。
        def _cand_rows(sn):
            _rows, _sk = _collect_rows(sn)
            if _sk:
                log.info("  行过滤排除 %d 个（%s）",
                         len(_sk), " / ".join(t[:10] for _b, t in _sk[:3]))
            return _rows

        # 🔴 2026-11-10（P0 修复）：原来 range(2) —— 面板里有 3 个账号时，
        #   第 3 个候选**永远点不到**（见 SWITCH_MAX_TRY 注释里的夜间实测）。
        tried_rows = 0
        # 2026-11-19 修复 FLOW-16：记录本轮已点过的行（按几何 bounds 标识）。
        #   order 每轮基于新面板重算，单靠 attempt 索引可能重复点同一行或跳过
        #   真目标；改为跳过所有已点过的行，保证每轮点一个「新」候选。
        _tapped_bounds = set()

        def _row_key(r):
            return tuple(r.bounds)

        for attempt in range(SWITCH_MAX_TRY):
            if attempt == 0:
                s = actor.snap(force=True)
            else:
                # 🔴 2026-12-02：新版点账号行后是**整页跳转**，失败后可能还停在
                #   切号页 → 先 back 退出（back 一次回抽屉、再 back 回自己页），
                #   再由 to_tab 兜底，避免 to_tab 在切号页上拿不到底栏而空转。
                try:
                    if _in_switch_page(actor.snap(force=True)):
                        actor.hand.back(settle=1.2, force=True)
                except Exception:
                    pass
                snap, pg = nav.to_tab(actor, "自己")
                if pg != "me":
                    return False, "回不到自己页(%s)" % pg
                for _ in range(3):
                    actor.hand.swipe(450, 400, 450, 1300, duration=0.18, settle=0.5)
                s, _ok2, _why2 = _open_switch_page(actor, ctx=_ctx)
                if not _ok2:
                    return False, _why2
                # 2026-11-19 修复 FLOW-16：重开面板后重读当前 uid 作 before，
                #   保证本轮排除与前后对比都基于最新 uid（attempt>=1 原来不刷新）。
                _cur = _read_uid()
                if _cur:
                    before = _cur

            cand = _cand_rows(s)
            log.info("面板候选账号行 %d 个", len(cand))
            # 🔴 2026-11-10（补证据）：原来失败只留一句「uid 没变」，完全看不出
            #   点的是哪一行、面板上到底几个号、识别到的昵称对不对。夜间排障时
            #   只能靠猜。现在把每行的 bounds / 昵称 / 描述都打出来，
            #   下次失败能直接判断「点错行」还是「点了没反应」。
            for _i, _r in enumerate(cand):
                try:
                    log.info("   面板行%d bounds=%s nick=%r desc=%r",
                             _i, _r.bounds, (_r.label or "")[:16], (_r.desc or "")[:24])
                except Exception:
                    log.info("   面板行%d bounds=%s（读标签失败）", _i, getattr(_r, "bounds", "?"))
            # 2026-11-19 修复 FLOW-16：不再固定 `cand[1:]+cand[:1]`（假定第一行
            #   恒为当前号）。每轮按重读到的 before uid 构造 order —— 面板行顺序
            #   可能变化（最近使用置顶等），固定偏移会重复点同一行/跳过真目标。
            #   规则：能定位到当前号所在行（cand_idx>=0）就排除该行，其余按原序；
            #   定位不到（uid 缺失/面板无匹配）就退回旧行为（第一行视为当前号），
            #   与旧逻辑兼容。
            cand_idx = -1
            # ① 最可靠：当前号那行有 iv_selected 对勾（纯图片，只能认 resource-id）
            cand_idx = _current_row_index(s, cand)
            if cand_idx >= 0:
                log.info("对勾(iv_selected)定位当前号在第 %d 行 → 排除该行",
                         cand_idx + 1)
            # ② 兜底：抽屉里读到的昵称，匹配行内文字
            #   （🔴 新 UI 行 label 为空 → uid 永远匹配不上，旧逻辑只能「跳过第 1 行」，
            #     当前号恰在第 2 行时会先点自己白烧一轮，实测 41.2s vs 25.0s）
            if cand_idx < 0:
                _nick = (_ctx.get("nick") or "").strip()
                if _nick:
                    for _i, _r in enumerate(cand):
                        if _nick in _row_texts(s, _r):
                            cand_idx = _i
                            break
                    if cand_idx >= 0:
                        log.info("昵称「%s」定位当前号在第 %d 行 → 排除该行",
                                 _nick, cand_idx + 1)
            # ③ 退路：旧版面板（行 label 里带 uid）
            if cand_idx < 0 and before:
                for _i, _r in enumerate(cand):
                    _lbl = ((_r.label or "") + " " + (_r.desc or ""))
                    if before in _lbl:
                        cand_idx = _i
                        break
            if cand_idx >= 0:
                order = cand[:cand_idx] + cand[cand_idx + 1:]
                log.info("当前号在面板第 %d 行（uid 命中）→ 排除后剩 %d 个候选",
                         cand_idx + 1, len(order))
            else:
                order = (cand[1:] + cand[:1]) if len(cand) > 1 else cand
                log.info("未能用 uid 定位当前号行 → 按旧行为跳过第一行（候选 %d 个）",
                         len(order))
            # 2026-11-19 修复 FLOW-16：order 每轮基于新面板重算，单靠 attempt 索引
            #   会重复点同一行/跳过真目标。改为剔除本轮已点过的行（按 bounds 标识），
            #   取第一个未试过的候选作目标；全部试过就停止（防死循环）。
            _untapped = [r for r in order if _row_key(r) not in _tapped_bounds]
            if not _untapped:
                log.info("候选行都已试过（本轮已点 %d 行）→ 停止重试", len(_tapped_bounds))
                break
            target = _untapped[0]
            _tapped_bounds.add(_row_key(target))
            tried_rows += 1
            log.info("尝试切到第 %d 个账号 %s", tried_rows, target.bounds)
            actor.hand.tap_node(target, settle=1.5)

            t0 = time.time()
            while time.time() - t0 < 40:
                time.sleep(2.5)
                try:
                    dev.u2().app_start(SOUL_PKG, wait=True)
                    from core.device import note_action
                    note_action()
                except Exception:
                    pass
                s2, pg2 = nav.to_tab(actor, "自己")
                if pg2 != "me":
                    continue
                # 🔴 2026-11-10（P0 误判修复）：原来只读一次 uid 就下结论。
                #   库是 pull 缓存（REFRESH_S=300），切号后 App 刚重启、库还没同步，
                #   第一次读到的还是旧 uid → 判「没变」→ break → 换下一个号白点。
                #   现在读 3 次（间隔 1.5s），并把「读不到」与「真的没变」分开报。
                after = ""
                for _k in range(3):
                    try:
                        after = str(open_account(dev).uid or "")
                    except Exception as _e:
                        log.warning("   切号后读 uid 失败(%d/3): %r", _k + 1, _e)
                        after = ""
                    if after and after != before:
                        break
                    if _k < 2:
                        time.sleep(1.5)
                if before and after and after != before:
                    log.info("✓ 切号成功：%s -> %s", before, after)
                    _note_target(after)
                    # 新号首次切到会弹「未成年模式」引导，必须清掉再返回
                    _dismiss_after_switch(actor)
                    return True, "已切号 %s -> %s" % (before, after)
                if not before and pg2 == "me":
                    # 🔴 2026-11-14（F08）：切号前就读不到 uid（before 空）时，
                    #    原来只要回到「自己」页就无条件判成功，若 uid 读不到是因
                    #    设备/库异常（不是真没切），会误报切号成功 → 停留错误账号
                    #    继续发消息（串号风险）。改为 fail-closed：仅当切号后
                    #    也读到非空 uid（after != ""）才放行，否则判失败走退避。
                    if after:
                        log.info("✓ 切号后回到自己页（uid 校验: %s -> %s）", before, after)
                        _note_target(after)
                        _dismiss_after_switch(actor)
                        return True, "已切号 %s -> %s" % (before, after)
                    log.warning("   切号前 uid 读不到且切号后仍读不到 → 无法校验，"
                                "判失败（fail-closed）")
                    break
                if not after:
                    log.warning("   切号后 3 次都读不到 uid（库未刷新）→ 本次判失败，"
                                "但**不确定**是否真没切过去")
                else:
                    log.info("   切完 uid 没变（仍是 %s）→ 这一行不是目标号，换下一行", after)
                break
        return False, "已试 %d 个候选账号，uid 都没变" % tried_rows
    except Exception as e:
        log.warning("切号异常: %r", e)
        return False, repr(e)
