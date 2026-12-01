"""阅读器核心模块：排版预占、下载配额、缓存版本校验、主题重算、LRU 淘汰、锚点进度。

六个领域修复点：
1. rdr_height_reserve —— 图片按占位高度预留，正文异步补齐后排版高度不跳变。
2. rdr_fetch_quota    —— 预下载按并发配额调度，正文请求优先，弱网不占满连接池。
3. rdr_cache_version  —— 缓存按 (文章标识, 版本) 校验，正文更新后旧版本立即失效。
4. rdr_theme_recalc   —— 夜间模式在页面可见时按当前时间重算，跨零点可见即重绘。
5. rdr_evict_recent   —— 离线包按最近访问（LRU）淘汰，不按体积，刚读完的长文保留。
6. rdr_progress_anchor—— 阅读进度按稳定锚点（块索引）计算，重排不回来回跳。

其余为组合入口：load/build/render/validate/metrics/audit/fallback/determinism/replay。
"""

from __future__ import annotations

import hashlib
import time

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_IMAGE_PLACEHOLDER_HEIGHT = 200  # 未声明尺寸的图片占位高度（px）
DEFAULT_LINE_HEIGHT = 24
DEFAULT_MAX_CONCURRENT = 2              # 弱网下的默认并发配额
DEFAULT_CACHE_CAPACITY = 8              # 离线包默认容量（按条目数）
NIGHT_START_HOUR = 22                   # 夜间模式起点（含）
NIGHT_END_HOUR = 6                      # 夜间模式终点（不含）
BODY_TASK_PRIORITY = 0                  # 正文接口优先级最高
IMAGE_TASK_PRIORITY = 10


# ---------------------------------------------------------------------------
# 1. 排版按占位高度预留
# ---------------------------------------------------------------------------

def rdr_height_reserve(blocks=None, *, line_height=DEFAULT_LINE_HEIGHT,
                       placeholder=DEFAULT_IMAGE_PLACEHOLDER_HEIGHT):
    """把内容块展开成排版槽位，图片一律按占位高度预留。

    图片块若带 ``height``（或 ``width``+``aspect_ratio``）则用声明值，
    否则用 ``placeholder``。图片异步加载完成后真实高度写回同一槽位，
    总高度不变，滑动到中段不会跳变。

    返回 ``{"slots": [...], "total_height": int}``。
    """
    blocks = _as_blocks(blocks)
    slots = []
    total = 0
    for index, block in enumerate(blocks):
        kind = block.get("type", "text")
        if kind == "image":
            height = int(block.get("height")
                         or block.get("reserved_height")
                         or placeholder)
            slot = {
                "index": index,
                "type": "image",
                "height": height,
                "reserved": True,  # 占位高度，图片到达后原地替换
                "src": block.get("src"),
            }
        else:
            lines = max(1, len(str(block.get("text", ""))) // 40 + 1)
            height = int(block.get("height") or lines * line_height)
            slot = {
                "index": index,
                "type": "text",
                "height": height,
                "reserved": False,
            }
        slot["offset"] = total
        total += height
        slots.append(slot)
    return {"slots": slots, "total_height": total}


def apply_image_height(layout, index, real_height):
    """图片加载完成：把真实高度写回已预留的槽位（高度以预留为准，不撑开）。"""
    slots = layout["slots"]
    for slot in slots:
        if slot["index"] == index and slot["type"] == "image":
            slot["loaded"] = True
            slot["real_height"] = real_height
            # 排版高度仍以预留值为准，避免中段跳变
            break
    return layout


# ---------------------------------------------------------------------------
# 2. 下载按并发配额
# ---------------------------------------------------------------------------

def rdr_fetch_quota(tasks=None, *, max_concurrent=DEFAULT_MAX_CONCURRENT):
    """按并发配额调度下载任务，正文请求永远优先。

    ``tasks`` 为 ``{"id", "kind"("body"|"image"|...), "priority"}`` 列表。
    返回 ``{"admitted": [...], "queued": [...], "max_concurrent": n}``：
    只有前 ``max_concurrent`` 个高优先级任务被放行，其余排队，
    保证正文接口不会被图片预下载挤占连接池。
    """
    tasks = _as_tasks(tasks)
    normalized = []
    for i, task in enumerate(tasks):
        kind = task.get("kind", "image")
        priority = task.get("priority")
        if priority is None:
            priority = BODY_TASK_PRIORITY if kind == "body" else IMAGE_TASK_PRIORITY
        normalized.append({
            "id": task.get("id", f"task-{i}"),
            "kind": kind,
            "priority": priority,
            "order": i,
        })
    # 优先级升序，同级按提交顺序，保证确定性
    normalized.sort(key=lambda t: (t["priority"], t["order"]))
    admitted = normalized[:max_concurrent]
    queued = normalized[max_concurrent:]
    return {
        "admitted": admitted,
        "queued": queued,
        "max_concurrent": max_concurrent,
    }


# ---------------------------------------------------------------------------
# 3. 缓存按版本校验
# ---------------------------------------------------------------------------

def rdr_cache_version(article_id=None, version=None, *, cache=None, payload=None):
    """按 (文章标识, 版本) 校验缓存。

    - 传入 ``payload`` 时写入缓存，键为 ``article_id``，值为
      ``{"version", "payload", "stored_at"}``；同标识的旧版本被覆盖。
    - 不传 ``payload`` 时读取：版本一致返回
      ``{"hit": True, "payload": ...}``；版本不一致（或不存在）视为失效，
      返回 ``{"hit": False, "stale": True/False}`` 并清除旧条目，
      保证正文更新后用户不会看到上一版。
    """
    store = cache if isinstance(cache, dict) else {}
    if article_id is None:
        return {"hit": False, "stale": False, "cache": store}

    if payload is not None:
        store[article_id] = {
            "version": version,
            "payload": payload,
            "stored_at": time.time(),
        }
        return {"hit": True, "written": True, "version": version, "cache": store}

    entry = store.get(article_id)
    if entry is None:
        return {"hit": False, "stale": False, "cache": store}
    if entry.get("version") == version:
        return {"hit": True, "payload": entry["payload"], "cache": store}
    # 版本不一致：旧缓存立即失效
    del store[article_id]
    return {"hit": False, "stale": True, "cache": store}


# ---------------------------------------------------------------------------
# 4. 主题按可见性重算
# ---------------------------------------------------------------------------

def _is_night(timestamp):
    hour = time.localtime(timestamp).tm_hour
    return hour >= NIGHT_START_HOUR or hour < NIGHT_END_HOUR


def rdr_theme_recalc(state=None, *, now=None, visible=True):
    """按可见性重算主题。

    ``state`` 为 ``{"theme", "computed_at"}``（首次可为 ``None``）。
    仅当页面可见（``visible=True``）时才按当前时间重算；不可见时保持
    原主题并标记 ``pending``，回到前台再重绘——跨零点后一旦可见即更新。

    返回 ``{"theme", "changed", "pending", "computed_at"}``。
    """
    now = time.time() if now is None else now
    state = state if isinstance(state, dict) else {}
    current = state.get("theme")
    if not visible:
        return {
            "theme": current or "day",
            "changed": False,
            "pending": True,  # 等下次可见时重算
            "computed_at": state.get("computed_at"),
        }
    target = "night" if _is_night(now) else "day"
    return {
        "theme": target,
        "changed": current is not None and current != target,
        "pending": False,
        "computed_at": now,
    }


# ---------------------------------------------------------------------------
# 5. 淘汰按最近访问（LRU）
# ---------------------------------------------------------------------------

def rdr_evict_recent(entries=None, *, capacity=DEFAULT_CACHE_CAPACITY, now=None):
    """离线包按最近访问时间淘汰，而不是按体积。

    ``entries`` 为 ``{"id", "size", "last_access"}`` 列表。超出
    ``capacity`` 时淘汰 ``last_access`` 最旧的条目——刚读完的长文
    因为最近被访问而保留，不会先被清掉。

    返回 ``{"kept": [...], "evicted": [...]}``。
    """
    entries = _as_entries(entries)
    now = time.time() if now is None else now
    normalized = []
    for i, entry in enumerate(entries):
        normalized.append({
            "id": entry.get("id", f"entry-{i}"),
            "size": entry.get("size", 0),
            "last_access": entry.get("last_access", now),
        })
    # 最近访问的排前面；访问时间相同按原顺序，保证确定性
    ordered = sorted(
        enumerate(normalized),
        key=lambda pair: (-pair[1]["last_access"], pair[0]),
    )
    kept = [item for _, item in ordered[:capacity]]
    evicted = [item for _, item in ordered[capacity:]]
    return {"kept": kept, "evicted": evicted}


# ---------------------------------------------------------------------------
# 6. 进度按稳定锚点
# ---------------------------------------------------------------------------

def rdr_progress_anchor(layout=None, *, anchor_index=None, total_blocks=None):
    """阅读进度按稳定锚点（当前可见的内容块索引）计算。

    不依赖像素偏移，因此图片补齐、字体变化导致重排时进度不会来回跳。
    进度 = ``anchor_index / (total_blocks - 1)``，钳制到 [0, 1]。

    返回 ``{"progress": float, "anchor_index": int, "total_blocks": int}``。
    """
    if isinstance(layout, dict) and "slots" in layout:
        slots = layout["slots"]
        total_blocks = total_blocks or len(slots)
        if anchor_index is None:
            anchor_index = slots[0]["index"] if slots else 0
    elif isinstance(layout, (list, tuple)):
        total_blocks = total_blocks or len(layout)
        anchor_index = 0 if anchor_index is None else anchor_index
    else:
        total_blocks = total_blocks or 1
        anchor_index = 0 if anchor_index is None else anchor_index

    total_blocks = max(1, int(total_blocks))
    anchor_index = min(max(0, int(anchor_index)), total_blocks - 1)
    if total_blocks == 1:
        progress = 1.0
    else:
        progress = anchor_index / (total_blocks - 1)
    return {
        "progress": round(min(1.0, max(0.0, progress)), 6),
        "anchor_index": anchor_index,
        "total_blocks": total_blocks,
    }


# ---------------------------------------------------------------------------
# 输入规整
# ---------------------------------------------------------------------------

def _as_blocks(blocks):
    if blocks is None or isinstance(blocks, (int, float, str)):
        # 标量输入：构造最小正文（一个文本块 + 一个待加载图片块）
        return [
            {"type": "text", "text": "正文预热首屏"},
            {"type": "image", "src": "p1.png"},
        ]
    return list(blocks)


def _as_tasks(tasks):
    if tasks is None or isinstance(tasks, (int, float, str)):
        return [
            {"id": "body", "kind": "body"},
            {"id": "img-1", "kind": "image"},
            {"id": "img-2", "kind": "image"},
        ]
    return list(tasks)


def _as_entries(entries):
    if entries is None or isinstance(entries, (int, float, str)):
        now = time.time()
        return [
            {"id": "long-read", "size": 4096, "last_access": now},          # 刚读完的长文
            {"id": "old-short", "size": 64, "last_access": now - 86400},     # 昨天的短文
        ]
    return list(entries)


# ---------------------------------------------------------------------------
# 组合入口
# ---------------------------------------------------------------------------

def load_reader(source=None):
    """加载文章数据并规整为统一的 reader 文档结构。"""
    if isinstance(source, dict):
        article = dict(source)
    else:
        article = {"id": "article-1", "version": 1}
    article.setdefault("id", "article-1")
    article.setdefault("version", 1)
    article.setdefault("blocks", _as_blocks(article.get("blocks")))
    article.setdefault("fetched_at", time.time())
    return article


def build_reader(article=None):
    """由文章构建阅读器状态：排版预占 + 下载调度 + 缓存写入。"""
    article = load_reader(article)
    layout = rdr_height_reserve(article["blocks"])
    tasks = [{"id": "body", "kind": "body"}] + [
        {"id": f"img-{slot['index']}", "kind": "image"}
        for slot in layout["slots"] if slot["type"] == "image"
    ]
    schedule = rdr_fetch_quota(tasks)
    cache = {}
    rdr_cache_version(article["id"], article["version"],
                      cache=cache, payload=article)
    theme = rdr_theme_recalc(None)
    return {
        "article": article,
        "layout": layout,
        "schedule": schedule,
        "cache": cache,
        "theme": theme,
        "anchor_index": 0,
    }


def render_reader(state=None):
    """渲染一帧：可见槽位 + 当前主题 + 锚点进度。"""
    state = state if isinstance(state, dict) and "layout" in state \
        else build_reader(state)
    progress = rdr_progress_anchor(
        state["layout"], anchor_index=state.get("anchor_index", 0))
    return {
        "slots": state["layout"]["slots"],
        "total_height": state["layout"]["total_height"],
        "theme": state["theme"]["theme"],
        "progress": progress["progress"],
    }


def validate_reader(state=None):
    """校验不变量：图片槽位全部预留、在途下载不超配额、缓存版本新鲜。"""
    state = state if isinstance(state, dict) and "layout" in state \
        else build_reader(state)
    problems = []
    for slot in state["layout"]["slots"]:
        if slot["type"] == "image" and not slot.get("reserved"):
            problems.append(f"image slot {slot['index']} not reserved")
    if len(state["schedule"]["admitted"]) > state["schedule"]["max_concurrent"]:
        problems.append("fetch quota exceeded")
    article = state["article"]
    cached = state["cache"].get(article["id"])
    if not cached or cached.get("version") != article["version"]:
        problems.append("cache version mismatch")
    return {"ok": not problems, "problems": problems}


def metrics_reader(state=None):
    """汇总指标：排版跳变次数、排队任务数、缓存命中、进度。"""
    state = state if isinstance(state, dict) and "layout" in state \
        else build_reader(state)
    layout = state["layout"]
    jumps = sum(1 for s in layout["slots"]
                if s.get("loaded") and s.get("real_height") != s["height"])
    article = state["article"]
    hit = rdr_cache_version(article["id"], article["version"],
                            cache=state["cache"])["hit"]
    progress = rdr_progress_anchor(
        layout, anchor_index=state.get("anchor_index", 0))
    return {
        "layout_jumps": jumps,          # 预留占位后应为 0
        "queued_tasks": len(state["schedule"]["queued"]),
        "in_flight": len(state["schedule"]["admitted"]),
        "cache_hit": hit,
        "progress": progress["progress"],
    }


def audit_reader(state=None):
    """输出审计记录：每个子系统的关键决策各一条。"""
    state = state if isinstance(state, dict) and "layout" in state \
        else build_reader(state)
    article = state["article"]
    return [
        {"subsystem": "layout", "decision": "reserve",
         "detail": f"{len(state['layout']['slots'])} slots, "
                   f"total {state['layout']['total_height']}px"},
        {"subsystem": "fetch", "decision": "quota",
         "detail": f"{len(state['schedule']['admitted'])}/"
                   f"{state['schedule']['max_concurrent']} admitted"},
        {"subsystem": "cache", "decision": "version",
         "detail": f"{article['id']}@v{article['version']}"},
        {"subsystem": "theme", "decision": "recalc",
         "detail": state["theme"]["theme"]},
        {"subsystem": "progress", "decision": "anchor",
         "detail": f"anchor={state.get('anchor_index', 0)}"},
    ]


def fallback_reader(state=None, *, reason="weak-network"):
    """降级策略：弱网时收紧并发配额、只放行正文，并尽量提供缓存内容。"""
    state = state if isinstance(state, dict) and "layout" in state \
        else build_reader(state)
    article = state["article"]
    cached = rdr_cache_version(article["id"], article["version"],
                               cache=state["cache"])
    tasks = [{"id": "body", "kind": "body"}] + [
        {"id": f"img-{s['index']}", "kind": "image"}
        for s in state["layout"]["slots"] if s["type"] == "image"
    ]
    schedule = rdr_fetch_quota(tasks, max_concurrent=1)  # 弱网只留一路给正文
    return {
        "reason": reason,
        "serve_cache": cached["hit"],
        "schedule": schedule,
        "degraded": True,
    }


def determinism_reader(state=None):
    """确定性指纹：同一输入的布局/调度/进度必须得到同一摘要。"""
    state = state if isinstance(state, dict) and "layout" in state \
        else build_reader(state)
    layout_sig = [(s["index"], s["type"], s["height"])
                  for s in state["layout"]["slots"]]
    schedule_sig = [t["id"] for t in state["schedule"]["admitted"]]
    progress = rdr_progress_anchor(
        state["layout"], anchor_index=state.get("anchor_index", 0))
    digest = hashlib.sha256(
        repr((layout_sig, schedule_sig, progress["progress"])).encode()
    ).hexdigest()
    return {"digest": digest, "layout": layout_sig, "schedule": schedule_sig}


def replay_reader(events=None):
    """按事件日志重放，重建阅读器状态（用于问题复现与回归）。"""
    if not isinstance(events, (list, tuple)) or not events:
        events = [
            {"op": "open", "article": {"id": "article-1", "version": 1}},
            {"op": "scroll", "anchor_index": 0},
        ]
    state = None
    for event in events:
        op = event.get("op")
        if op == "open":
            state = build_reader(event.get("article"))
        elif op == "scroll" and state is not None:
            state["anchor_index"] = event.get("anchor_index", 0)
        elif op == "image_loaded" and state is not None:
            apply_image_height(state["layout"],
                               event.get("index", 0),
                               event.get("height", 0))
        elif op == "tick" and state is not None:
            state["theme"] = rdr_theme_recalc(
                state["theme"], now=event.get("now"), visible=True)
    if state is None:
        state = build_reader(None)
    return state
