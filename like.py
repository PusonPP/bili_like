import httpx
import random
import time
import sqlite3
from utils.cookie_loader import load_cookies_from_json
import time, sqlite3, random, httpx

GLOBAL_COOLDOWN_KEY = "global_api_cooldown"
SHORT_COOLDOWN_RANGE = (10 * 60, 30 * 60)
LONG_COOLDOWN_SECONDS = 2 * 60 * 60  
SOFT_RETRIES = 3               
SOFT_RETRY_SLEEP = (5, 12)

def _ensure_cooldown_table():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cooldowns (
            key TEXT PRIMARY KEY,
            until_ts INTEGER,
            reason TEXT
        )
    """)
    conn.commit(); conn.close()

def set_global_cooldown(seconds: int, reason: str):
    _ensure_cooldown_table()
    until_ts = int(time.time()) + int(seconds)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT OR REPLACE INTO cooldowns (key, until_ts, reason) VALUES (?, ?, ?)",
        (GLOBAL_COOLDOWN_KEY, until_ts, reason)
    )
    conn.commit(); conn.close()
    mins = int(seconds // 60)
    print(f"[⏸] 进入全局冷却 {mins} 分钟，原因：{reason}")

def get_global_cooldown_remaining() -> int:
    _ensure_cooldown_table()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute("SELECT until_ts FROM cooldowns WHERE key=?", (GLOBAL_COOLDOWN_KEY,))
    row = cur.fetchone(); conn.close()
    if not row: return 0
    remain = row[0] - int(time.time())
    return remain if remain > 0 else 0

def respect_global_cooldown():
    remain = get_global_cooldown_remaining()
    if remain > 0:
        print(f"[…] 命中全局冷却，剩余 {remain//60} 分钟；本视频跳过")
        # 不 sleep，直接让上层逻辑跳过当前视频，避免阻塞整个循环
        return True
    return False

def _looks_like_captcha_or_block(html_snippet: str) -> bool:
    # 简单启发式：命中这些词基本就是风控/验证码页
    keywords = ["验证码", "安全验证", "验证通过", "风控", "拦截", "gee", "gt", "captcha"]
    snip = (html_snippet or "")[:500]
    return any(k in snip for k in keywords)

def fetch_json_with_backoff(client: httpx.Client, method: str, url: str,
                            *, params=None, data=None, purpose: str = ""):
    """
    统一请求入口：先进行 SOFT_RETRIES 次短重试；仍非 JSON/被限流则设置全局冷却并返回 (False, None)。
    返回: (ok: bool, payload: dict|None)
    """
    for attempt in range(1, SOFT_RETRIES + 1):
        r = client.request(method.upper(), url, params=params, data=data)
        ctype = r.headers.get("Content-Type", "")

        # 直接命中 HTTP 风控码
        if r.status_code in (412, 403, 429):
            reason = f"{purpose} HTTP {r.status_code}"
            set_global_cooldown(LONG_COOLDOWN_SECONDS, reason)
            return False, None

        # JSON 正常
        if ctype.startswith("application/json"):
            try:
                jd = r.json()
            except Exception:
                print(f"[-] {purpose} JSON 解析失败：{r.text[:200]}")
                time.sleep(random.uniform(*SOFT_RETRY_SLEEP))
                continue

            code = jd.get("code", 0)
            if code in (0, ):
                return True, jd
            if code in (-412, 12061):
                # 逻辑风控码：-412 大冷却、12061 中冷却
                if code == -412:
                    set_global_cooldown(LONG_COOLDOWN_SECONDS, f"{purpose} code=-412")
                else:
                    set_global_cooldown(random.randint(*SHORT_COOLDOWN_RANGE),
                                        f"{purpose} code=12061")
                return False, None
            if code == -400:
                # 参数/排序不适配；交由上层降级
                return True, jd

            # 其它错误轻微退避后再试
            print(f"[-] {purpose} 返回异常 code={code}，重试 {attempt}/{SOFT_RETRIES}")
            time.sleep(random.uniform(*SOFT_RETRY_SLEEP))
            continue

        # 非JSON很可能是 HTML 验证/跳转页或临时错误页
        snippet = r.text[:300]
        if _looks_like_captcha_or_block(snippet):
            set_global_cooldown(LONG_COOLDOWN_SECONDS, f"{purpose} captcha/block page")
            return False, None

        # 临时异常页/网关页，走软重试
        print(f"[!] {purpose} 非 JSON（{ctype or 'no ctype'}），软重试 {attempt}/{SOFT_RETRIES}")
        time.sleep(random.uniform(*SOFT_RETRY_SLEEP))

    # 软重试耗尽：给一个短冷却并失败返回
    set_global_cooldown(random.randint(*SHORT_COOLDOWN_RANGE),
                        f"{purpose} non-json after retries")
    return False, None

LIKE_DELAY_RANGE = (2, 5)
BATCH_SIZE = 15
BATCH_SLEEP_RANGE = (30, 60)

DB_PATH = "liked.db"

def get_default_headers() -> dict:
    """
    更贴近浏览器的请求头，降低 -412/-400 概率
    """
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Connection": "keep-alive",
        "Origin": "https://www.bilibili.com",
        "Referer": "https://www.bilibili.com/",
        "Sec-Fetch-Site": "same-site",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS liked (rpid TEXT PRIMARY KEY)")
    # 记录“无法获取评论/被风控/参数错误”的视频，避免反复踩坑
    conn.execute("""
        CREATE TABLE IF NOT EXISTS blocked_videos (
            aid INTEGER PRIMARY KEY,
            reason TEXT,
            ts INTEGER
        )
    """)
    conn.close()

def is_video_blocked(aid: int) -> bool:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute("SELECT 1 FROM blocked_videos WHERE aid=?", (aid,))
    ok = cur.fetchone() is not None
    conn.close()
    return ok

def mark_video_blocked(aid: int, reason: str):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT OR REPLACE INTO blocked_videos (aid, reason, ts) VALUES (?, ?, strftime('%s','now'))",
        (aid, reason)
    )
    conn.commit()
    conn.close()

def is_liked(rpid: str) -> bool:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute("SELECT 1 FROM liked WHERE rpid=?", (rpid,))
    exists = cur.fetchone() is not None
    conn.close()
    return exists

def mark_liked(rpid: str):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT OR IGNORE INTO liked (rpid) VALUES (?)", (rpid,))
    conn.commit()
    conn.close()

def check_login_status(cookies):
    url = "https://api.bilibili.com/x/web-interface/nav"
    headers = get_default_headers()
    with httpx.Client(cookies=cookies, headers=headers, timeout=10) as client:
        r = client.get(url)
        try:
            jd = r.json()
        except Exception:
            raise RuntimeError("登录检测返回非 JSON")
        if jd.get("code") != 0 or not jd.get("data"):
            raise RuntimeError(f"登录失效或返回异常：{jd}")
        return jd["data"].get("uname") or f"mid={jd['data'].get('mid')}"

def get_recommend_video(cookies):
    url = "https://api.bilibili.com/x/web-interface/index/top/feed/rcmd"
    params = {"ps": "20", "feed_version": "V4"}
    headers = get_default_headers()
    with httpx.Client(cookies=cookies, headers=headers, timeout=10) as client:
        r = client.get(url, params=params)
        if r.status_code != 200:
            print(f"[-] 推荐 API HTTP {r.status_code}")
            return None, None
        try:
            jd = r.json()
        except Exception:
            print("[-] 推荐 API 非 JSON：", r.text[:200])
            return None, None
        if jd.get("code") != 0 or not jd.get("data") or not jd["data"].get("item"):
            print(f"[-] 推荐 API 返回异常：{jd}")
            return None, None
        # 过滤出包含 bvid 的条目
        items = [(it.get("bvid"), it.get("title", "无标题")) for it in jd["data"]["item"] if it.get("bvid")]
        if not items:
            print("[-] 推荐结果为空")
            return None, None
        return random.choice(items)

def get_aid_from_bvid(bvid: str, cookies: dict) -> int:
    url = f"https://api.bilibili.com/x/web-interface/view"
    params = {"bvid": bvid}
    headers = get_default_headers()
    with httpx.Client(cookies=cookies, headers=headers, timeout=10) as client:
        r = client.get(url, params=params)
        try:
            json_data = r.json()
            if json_data["code"] == 0:
                return json_data["data"]["aid"]
            else:
                raise ValueError(f"获取aid失败：{json_data}")
        except Exception as e:
            print("[-] 获取 aid 失败，响应内容非 JSON：", r.text[:200])
            raise e

def get_comments(aid: int, cookies) -> list:
    """
    获取一级评论 + 所有子评论（带风控分级与降级）：
    - 遇到非 JSON/风控：设置全局冷却并返回 []；由上层跳过当前视频
    - -400：自动切换 sort (2→1→0)
    - 子评论支持翻页
    """
    if respect_global_cooldown():
        return []

    headers = get_default_headers()
    all_rpids = []

    with httpx.Client(cookies=cookies, headers=headers, timeout=10) as client:
        for sort_val in (2, 1, 0):
            print(f"[i] 拉取评论，sort={sort_val}")
            page = 1
            all_rpids.clear()

            while True:
                ok, jd = fetch_json_with_backoff(
                    client, "GET",
                    "https://api.bilibili.com/x/v2/reply",
                    params={"type": "1", "oid": aid, "pn": page, "ps": "20", "sort": str(sort_val)},
                    purpose=f"评论列表 sort={sort_val} pn={page}"
                )
                if not ok:
                    return []  # 已设置全局冷却；上层跳过视频

                code = jd.get("code", -1)
                if code == -400:
                    print("[!] 评论 API -400（参数/排序不适配），切换下一个 sort")
                    break  # 换下一个 sort

                data = jd.get("data") or {}
                replies = data.get("replies") or []
                if not replies:
                    break

                for reply in replies:
                    all_rpids.append(str(reply["rpid"]))
                    # 子评论翻页
                    if reply.get("rcount", 0) > 0:
                        child_pn = 1
                        while True:
                            ok2, child_jd = fetch_json_with_backoff(
                                client, "GET",
                                "https://api.bilibili.com/x/v2/reply/reply",
                                params={"oid": aid, "type": "1", "root": reply["rpid"], "ps": "20", "pn": child_pn},
                                purpose=f"子评论 root={reply['rpid']} pn={child_pn}"
                            )
                            if not ok2:
                                return []

                            childs = (child_jd.get("data") or {}).get("replies") or []
                            if not childs:
                                break
                            for ch in childs:
                                all_rpids.append(str(ch["rpid"]))
                            child_pn += 1
                            time.sleep(random.uniform(1.5, 3.0))

                page += 1
                time.sleep(random.uniform(2, 4))

            if all_rpids:
                return all_rpids

    return all_rpids

def like_comment(rpid: str, aid: int, bvid: str, cookies, csrf: str) -> bool:
    url = "https://api.bilibili.com/x/v2/reply/action"
    data = {"oid": aid, "type": 1, "rpid": rpid, "action": 1, "csrf": csrf}
    headers = get_default_headers()
    # 动态 Referer，更像真实来源
    headers["Referer"] = f"https://www.bilibili.com/video/{bvid}/"

    try:
        with httpx.Client(cookies=cookies, headers=headers, timeout=10) as client:
            r = client.post(url, data=data)
    except httpx.RequestError as e:
        print(f"[×] 点赞请求错误：{e}")
        return False

    if r.status_code == 412:
        print("[⚠] 点赞风控（HTTP 412），休眠 2h")
        time.sleep(2 * 60 * 60)
        return False
    if r.status_code == 403:
        print("[⚠] 点赞被禁止（HTTP 403），可能登录失效或封禁")
        return False

    try:
        result = r.json()
    except Exception:
        print(f"[-] 点赞 {rpid} 响应非 JSON，状态码 {r.status_code}；片段：{r.text[:200]}")
        return False

    code = result.get("code", -1)
    if code == 0:
        print(f"[♥] 点赞评论 {rpid} 成功")
        return True
    if code == -412:
        print("[⚠] 点赞风控（code=-412），休眠 2h")
        time.sleep(2 * 60 * 60)
        return False
    if code == 12061:
        print("[⚠] 点赞限流（code=12061），休眠 30min")
        time.sleep(30 * 60)
        return False
    if code == -400:
        print(f"[!] 点赞 -400（参数/已赞/评论无效），跳过 rpid={rpid}")
        return False

    print(f"[×] 点赞失败：{result}")
    return False

def main():
    init_db()
    cookies = load_cookies_from_json("cookies.json")
    csrf = cookies.get("bili_jct")
    uname = check_login_status(cookies)
    print(f"[+] 登录成功，欢迎 {uname}")

    while True:
        bvid, title = get_recommend_video(cookies)
        if not bvid:
            print("[-] 无推荐视频")
            break
        print(f"\n🎥 正在处理视频：{title} (BV: {bvid})")

        aid = get_aid_from_bvid(bvid, cookies)
        time.sleep(random.uniform(2, 5))
        if is_video_blocked(aid):
            print(f"[跳过] 视频 aid={aid} 在黑名单中")
            time.sleep(random.uniform(5, 10))
            continue
        rpids = get_comments(aid, cookies)
        print(f"[+] 收集到 {len(rpids)} 条评论（含子评论）")

        liked_count = 0
        for rpid in rpids:
            if is_liked(rpid):
                continue
            if like_comment(rpid, aid, bvid, cookies, csrf):
                mark_liked(rpid)
                liked_count += 1
                time.sleep(random.uniform(*LIKE_DELAY_RANGE))
                if liked_count % BATCH_SIZE == 0:
                    delay = random.uniform(*BATCH_SLEEP_RANGE)
                    print(f"[!] 已点赞 {liked_count} 条，休息 {int(delay)} 秒")
                    time.sleep(delay)
        print("[✓] 当前视频评论点赞完成，准备进入下一个视频...\n")
        time.sleep(random.uniform(10, 20))

if __name__ == "__main__":
    main()
