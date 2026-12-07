"""推广主编排。

流程（以知乎为例）：
  1. 用本机登录态打开平台搜索页，按关键词找有需求的问题/帖子
  2. 为每条生成一条自然的推广评论（突出体积小/不占空间/耗电低 + 下载方式）
  3. 可选：保存到知乎草稿箱（--draft）或用本人账号发出评论（--post）
  4. 把每一条推广记录写入飞书「推广数据库」多维表格，方便人工查看

安全：
  - 仅在本机、有登录态时运行；云端无登录态会直接搜不到。
  - 默认 dry-run。保存草稿需显式 --draft；真正发评论需显式 --post，且受 config 频控限制。
  - 自动发评论有平台风控风险，请把 --max 调小、间隔调大。

    python -m fc_promotion.promote --dry-run
    python -m fc_promotion.promote --platform zhihu --post --max 2
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field

from . import config, copywriter
from .common.feishu_bitable import FeishuBitable
from .common.logging_utils import get_logger
from .common.login import get_login

log = get_logger("promote")


def _headless_mode() -> bool:
    """仅在明确设置时启用无头模式，默认保留已验证的有头流程。"""
    return os.getenv("FC_PROMOTION_HEADLESS", "").lower() in {"1", "true", "yes"}


@dataclass
class Lead:
    platform: str
    title: str
    url: str
    comment: str = ""
    status: str = "待发布"
    extra: dict = field(default_factory=dict)


def is_android_relevant(title: str) -> bool:
    """判断一条线索标题是否与"安卓悬浮时钟"相关。

    规则：
      1. 命中任一排除词（苹果/iOS/桌面/电脑端等）→ 判为不相关。
      2. 若 config.REQUIRE_ANDROID_HINT 为真，则还要求标题含安卓/手机等正向信号。
    标题为空时按不相关处理。
    """
    if not title:
        return False
    low = _normalize_match_text(title)

    def hit(words) -> bool:
        return any(_normalize_match_text(w) in low for w in words)

    if hit(config.EXCLUDE_KEYWORDS):
        return False
    # 主题相关性：必须命中"悬浮/带秒/看时间"等真实需求词，否则是答非所问的泛问题（剔除）
    if getattr(config, "REQUIRE_TOPIC", False):
        topic_hit = hit(config.TOPIC_KEYWORDS)
        # App/软件推荐类问题（如"有哪些爱不释手的手机应用"）同样对口，但要排除换机/游戏等噪声
        app_rec_hit = (
            hit(getattr(config, "APP_REC_KEYWORDS", []))
            and not hit(getattr(config, "EXCLUDE_APP_REC_KEYWORDS", []))
        )
        if not (topic_hit or app_rec_hit):
            return False
    if config.REQUIRE_ANDROID_HINT:
        return hit(config.ANDROID_HINT_KEYWORDS)
    return True


def _normalize_match_text(text: str) -> str:
    """关键词匹配前统一格式：转小写并去掉所有空白，避免"安卓 APP"对不上"安卓app"。"""
    return re.sub(r"\s+", "", text or "").lower()


def _canonical_zhihu_question_url(href: str) -> str:
    """把回答链接归一到问题主页，避免同一问题的多个回答重复占候选名额。"""
    return href.split("/answer/", 1)[0].rstrip("/")


def search_zhihu_leads(
    keywords: list[str],
    limit: int,
    *,
    exclude_urls: set[str] | None = None,
    search_round: int = 0,
    skip_answered: bool = False,
) -> list[Lead]:
    """用持久化 profile（拟人化）打开知乎搜索页，抓取问题链接作为推广线索。

    用 is_android_relevant 过滤苹果版/桌面版等非安卓线索。
    必须用持久化 profile，否则知乎返回 40362 风控页。
    """
    from .common import humanized_browser as hb

    leads: list[Lead] = []
    exclude_urls = {_canonical_zhihu_question_url(url) for url in (exclude_urls or set())}
    skipped = 0
    tmpl = config.SEARCH_TARGETS["zhihu"]["search_url"]
    with hb.persistent_context(config.ZHIHU_PROFILE, headless=_headless_mode()) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        # 先过首页，拿到正常会话再搜，降低风控
        page.goto("https://www.zhihu.com/", wait_until="domcontentloaded", timeout=40000)
        hb.human_pause(2, 4)
        if not any(c.get("name") == "z_c0" for c in ctx.cookies()):
            raise RuntimeError(
                "知乎未登录（持久化 profile 内无登录态）。请先在本机扫码：\n"
                "  python -m fc_promotion.login_cli zhihu"
            )
        if skip_answered:
            # 本账号已回答过的问题不能再答，提前排除，避免写进待审核表后发布时才发现
            published = _zhihu_published_qids(page)
            if published is None:
                raise RuntimeError("读取本账号已发布回答失败，无法排除已回答问题，停止收集")
            exclude_urls |= {f"https://www.zhihu.com/question/{q}" for q in published}
            log.info("已排除本账号已回答的问题 %d 个", len(published))
        scroll_rounds = min(2 + search_round, 8)
        for kw in keywords:
            if len(leads) >= limit:
                break
            page.goto(tmpl.format(kw=kw), wait_until="domcontentloaded", timeout=40000)
            hb.human_pause(2, 4)
            for _ in range(scroll_rounds):
                anchors = page.locator("a[href*='/question/']")
                count = min(anchors.count(), 30)
                for i in range(count):
                    if len(leads) >= limit:
                        break
                    try:
                        a = anchors.nth(i)
                        href = a.get_attribute("href") or ""
                        title = (a.inner_text() or "").strip()
                        if not href or not title:
                            continue
                        if href.startswith("//"):
                            href = "https:" + href
                        elif href.startswith("/"):
                            href = "https://www.zhihu.com" + href
                        href = _canonical_zhihu_question_url(href)
                        if href in exclude_urls or any(l.url == href for l in leads):
                            continue
                        if not is_android_relevant(title):
                            skipped += 1
                            log.info("跳过不相关线索：%s", title[:40])
                            continue
                        leads.append(Lead(platform="zhihu", title=title, url=href))
                    except Exception:  # noqa: BLE001
                        continue
                if len(leads) >= limit:
                    break
                hb.human_scroll(page, times=1)
                hb.human_pause(1, 2)
    log.info("知乎收集到 %d 条相关线索（过滤掉 %d 条不相关）", len(leads), skipped)
    return leads


SEARCHERS = {
    "zhihu": search_zhihu_leads,
    # 酷安/头条/小红书用通用搜索器（见下方 generic_search / make_searcher）
}


def _abs_url(href: str, platform: str) -> str:
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("/"):
        base = config.PLATFORM_HOME.get(platform, "/").rstrip("/")
        return base + href
    return href


def generic_search_leads(platform: str, keywords: list[str], limit: int) -> list[Lead]:
    """通用搜索器：持久化 profile + 拟人化，按平台配置的 URL/选择器抓线索。

    用于酷安/头条/小红书。选择器在 config.PLATFORM_LINK_SELECTOR，随改版需本机核对。
    """
    from .common import humanized_browser as hb

    unavailable = config.PLATFORM_SEARCH_UNAVAILABLE.get(platform)
    if unavailable:
        raise RuntimeError(unavailable)

    profile = config.PLATFORM_PROFILE[platform]
    home = config.PLATFORM_HOME[platform]
    tmpl = config.SEARCH_TARGETS[platform]["search_url"]
    link_sel = config.PLATFORM_LINK_SELECTOR[platform]
    login_cookies = set(config.PLATFORM_LOGIN_COOKIES.get(platform, []))

    leads: list[Lead] = []
    skipped = 0
    with hb.persistent_context(profile, headless=False) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(home, wait_until="domcontentloaded", timeout=40000)
        hb.human_pause(2, 4)
        if login_cookies and not any(c.get("name") in login_cookies for c in ctx.cookies()):
            raise RuntimeError(
                f"{platform} 未登录（持久化 profile 内无登录态）。先在本机扫码：\n"
                f"  python -m fc_promotion.login_cli {platform}"
            )
        for kw in keywords:
            if len(leads) >= limit:
                break
            page.goto(tmpl.format(kw=kw), wait_until="domcontentloaded", timeout=40000)
            hb.human_pause(2, 4)
            hb.human_scroll(page, times=random.randint(2, 4))
            anchors = page.locator(link_sel)
            count = min(anchors.count(), 15)
            for i in range(count):
                if len(leads) >= limit:
                    break
                try:
                    a = anchors.nth(i)
                    href = a.get_attribute("href") or ""
                    title = (a.inner_text() or "").strip()
                    if not href or not title:
                        continue
                    url = _abs_url(href, platform)
                    if any(l.url == url for l in leads):
                        continue
                    if not is_android_relevant(title):
                        skipped += 1
                        log.info("[%s] 跳过不相关线索：%s", platform, title[:40])
                        continue
                    leads.append(Lead(platform=platform, title=title, url=url))
                except Exception:  # noqa: BLE001
                    continue
    log.info("[%s] 收集到 %d 条相关线索（过滤掉 %d 条不相关）", platform, len(leads), skipped)
    return leads


def generic_post_comment(platform: str, lead: Lead) -> bool:
    """通用发布器：持久化 profile + 拟人化，在帖子下发评论。

    用于酷安/头条/小红书。选择器在 config.PLATFORM_POST_SELECTORS，多候选兜底，
    任一环节找不到即返回 False（不误发）。首次务必本机 headful 盯一遍确认选择器。
    """
    from .common import humanized_browser as hb

    profile = config.PLATFORM_PROFILE[platform]
    sels = config.PLATFORM_POST_SELECTORS[platform]
    login_cookies = set(config.PLATFORM_LOGIN_COOKIES.get(platform, []))
    text = lead.comment

    def _find(page, candidates):
        for sel in candidates:
            loc = page.locator(sel).first
            try:
                if loc.count() > 0:
                    return loc
            except Exception:  # noqa: BLE001
                continue
        return None

    try:
        with hb.persistent_context(profile, headless=False) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(config.PLATFORM_HOME[platform], wait_until="domcontentloaded", timeout=40000)
            hb.human_pause(2, 4)
            if login_cookies and not any(c.get("name") in login_cookies for c in ctx.cookies()):
                log.error("[%s] 未登录，无法发布。先 python -m fc_promotion.login_cli %s", platform, platform)
                return False
            page.goto(lead.url, wait_until="domcontentloaded", timeout=40000)
            hb.human_pause(2, 4)
            hb.human_scroll(page, times=random.randint(2, 4))

            opener = _find(page, sels["open"])
            if opener is None:
                log.error("[%s] 未找到评论/回答入口，跳过：%s", platform, lead.url)
                return False
            try:
                opener.click()
            except Exception:  # noqa: BLE001
                pass
            hb.human_pause(1.5, 3)

            editor = _find(page, sels["editor"])
            if editor is None:
                log.error("[%s] 未找到编辑器，跳过：%s", platform, lead.url)
                return False
            hb.human_type(page, editor, text)
            hb.human_pause(1.5, 3)

            submit = _find(page, sels["submit"])
            if submit is None:
                log.error("[%s] 未找到发送按钮，跳过（内容未提交）：%s", platform, lead.url)
                return False
            submit.click()
            hb.human_pause(2, 4)
            log.info("[%s] 已提交评论：%s", platform, lead.url)
            return True
    except Exception as exc:  # noqa: BLE001
        log.error("[%s] 发布失败：%s", platform, exc)
        return False


def _make_generic_searcher(platform: str):
    def _s(keywords: list[str], limit: int) -> list[Lead]:
        return generic_search_leads(platform, keywords, limit)
    return _s


# 注册通用平台（酷安/头条/小红书）
for _p in ("coolapk", "toutiao", "xiaohongshu"):
    SEARCHERS[_p] = _make_generic_searcher(_p)


def post_for_platform(platform: str, lead: Lead, *, draft: bool = False) -> bool:
    """按平台分派草稿或发布动作：知乎用专用实现，其余用通用实现。"""
    if platform == "zhihu":
        return post_comment_zhihu(lead, draft=draft)
    if draft:
        log.error("[%s] 暂不支持草稿模式，跳过：%s", platform, lead.url)
        return False
    return generic_post_comment(platform, lead)


def write_to_feishu(leads: list[Lead]) -> None:
    """把推广记录写入飞书推广数据库多维表格。"""
    if not leads:
        return
    bitable = FeishuBitable()
    app_token = bitable.resolve_app_token(config.FEISHU_PROMO_URL)
    # 首次运行先核对字段名，避免字段不匹配写入失败
    try:
        names = bitable.list_field_names(app_token=app_token, table_id=config.FEISHU_PROMO_TABLE_ID)
        log.info("推广数据库字段：%s", names)
    except Exception as exc:  # noqa: BLE001
        log.warning("读取飞书字段失败（继续尝试写入）：%s", exc)
    today = int(
        dt.datetime.combine(
            dt.date.today(),
            dt.time.min,
            tzinfo=dt.timezone(dt.timedelta(hours=8)),
        ).timestamp()
        * 1000
    )
    platform_names = {
        "zhihu": "知乎",
        "xiaohongshu": "小红书",
        "coolapk": "酷安",
        "toutiao": "头条",
        "wechat": "公众号",
    }
    for lead in leads:
        fields = {
            config.FIELD_DATE: today,
            config.FIELD_PLATFORM: [platform_names.get(lead.platform, lead.platform)],
            config.FIELD_TARGET_URL: {"link": lead.url, "text": lead.url},
            config.FIELD_REVIEW: "否",
            config.FIELD_PUBLISHED: "否",
            config.FIELD_COMMENT: re.sub(r"!\[[^\]]*\]\([^)]*\)", "", lead.comment).strip(),
        }
        try:
            rec = bitable.append_record(
                app_token=app_token,
                table_id=config.FEISHU_PROMO_TABLE_ID,
                fields=fields,
            )
            log.info("写入飞书成功 record=%s %s", rec, lead.title[:30])
        except Exception as exc:  # noqa: BLE001
            log.error("写入飞书失败：%s | %s", exc, lead.title[:30])


def _upload_zhihu_images(page, editor) -> None:
    """把文案中的三张本地图片逐张上传到知乎编辑器。

    知乎不会解析 Markdown 本地路径；set_input_files 后需等待图片节点
    从 blob URL 变成知乎图片 CDN URL，才能继续发布。
    """
    from pathlib import Path

    image_inputs = page.locator("input[type='file']")
    if image_inputs.count() == 0:
        raise RuntimeError("知乎回答编辑器中未找到图片上传 input")
    for _, ref in config.PROMO_IMAGE_REFS:
        path = config.PROMO_ASSET_DIR / Path(ref).name
        if not path.exists():
            raise FileNotFoundError(f"知乎推广图片不存在：{path}")
        remote = False
        for attempt in range(1, 4):
            before = editor.locator("img").count()
            image_input = image_inputs.last
            image_input.set_input_files(str(path), timeout=15000)
            deadline = time.time() + 45
            while time.time() < deadline:
                images = editor.locator("img")
                for index in range(before, images.count()):
                    src = images.nth(index).get_attribute("src") or ""
                    if src.startswith(("https://", "http://")) and not src.startswith(("blob:", "data:")):
                        remote = True
                        break
                if remote:
                    break
                page.wait_for_timeout(700)
            if remote:
                break
            log.warning("知乎图片上传等待超时，准备重试(%d/3)：%s", attempt, path.name)
        if not remote:
            raise RuntimeError(f"知乎图片上传未完成：{path.name}")
        log.info("知乎推广图片已上传：%s", path.name)


def _norm_answer_text(value: str) -> str:
    """去掉 URL 与所有空白，用于比较审核文案与知乎正文（知乎会把链接改写成卡片/短链）。"""
    value = re.sub(r"https?://\S*", "", value)
    return re.sub(r"\s+", "", value)


def _zhihu_answer_ok(page, qid: str, expected_text: str | None = None) -> tuple[bool, str]:
    """读取本账号在该问题下的回答正文并校验。

    有 expected_text（审核通过的推荐文案）时：文案里每段非空文字都必须在正文中出现且仅出现 1 次，
    邀请码 1 次，图片数等于素材数。审核时改了措辞（如去掉"强烈"）也能正确判断。
    没有 expected_text 时退回旧规则：邀请码、保活提醒各 1 次。
    """
    import html as _html
    try:
        me = page.evaluate("fetch('/api/v4/me',{credentials:'include'}).then(r=>r.json())")
        token = me.get("url_token")
        url = f"/api/v4/members/{token}/answers?limit=20&offset=0&sort_by=created&include=data[*].content"
        resp = page.evaluate("(u)=>fetch(u,{credentials:'include'}).then(r=>r.json())", url)
        for item in resp.get("data") or []:
            if str((item.get("question") or {}).get("id")) != qid:
                continue
            c = item.get("content") or ""
            inv, figs = c.count(config.INVITE_CODE), c.count("<figure")
            need = len(config.PROMO_IMAGE_REFS)
            if not expected_text:
                keep = c.count(config.KEEP_ALIVE_REMINDER)
                return (inv == 1 and keep == 1 and figs == need,
                        f"邀请码{inv}次 保活{keep}次 图片{figs}/{need}")
            paragraphs = [_html.unescape(re.sub(r"<[^>]+>", "", p)) for p in re.findall(r"<p[^>]*>.*?</p>", c, re.S)]
            published = "\n".join(_norm_answer_text(p) for p in paragraphs)
            body = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", expected_text)
            lines = [_norm_answer_text(x) for x in body.splitlines()]
            lines = [x for x in lines if x]
            bad = [x for x in lines if published.count(x) != 1]
            ok = inv == 1 and figs == need and not bad
            detail = f"文案{len(lines) - len(bad)}/{len(lines)}段一致 邀请码{inv}次 图片{figs}/{need}"
            if bad:
                detail += f" 不一致：{bad[0][:20]}…"
            return ok, detail
        return False, "未找到该问题的回答"
    except Exception as exc:  # noqa: BLE001
        return False, f"读取失败：{exc}"


_PUBLISHED_QIDS: set[str] | None = None


def _zhihu_published_qids(page) -> set[str] | None:
    """读取当前账号已发布回答所属的问题 ID 集合（只读，进程内缓存）。

    用来区分"问题已被本账号回答"与"只有自动保存的草稿"：两者页面上都显示"编辑回答"。
    接口失败返回 None，调用方应保守按已回答处理，避免重复回答。
    """
    global _PUBLISHED_QIDS
    if _PUBLISHED_QIDS is not None:
        return _PUBLISHED_QIDS
    try:
        me = page.evaluate("fetch('/api/v4/me',{credentials:'include'}).then(r=>r.json())")
        token = (me or {}).get("url_token")
        if not token:
            return None
        qids: set[str] = set()
        offset = 0
        while offset < 3000:
            url = f"/api/v4/members/{token}/answers?limit=20&offset={offset}&include=data[*].question.title"
            resp = page.evaluate("(u)=>fetch(u,{credentials:'include'}).then(r=>r.json())", url)
            data = (resp or {}).get("data") or []
            for item in data:
                qid = str((item.get("question") or {}).get("id") or "")
                if qid:
                    qids.add(qid)
            if not data or (resp.get("paging") or {}).get("is_end"):
                break
            offset += 20
        _PUBLISHED_QIDS = qids
        return qids
    except Exception as exc:  # noqa: BLE001
        log.warning("读取已发布回答列表失败，按已回答处理：%s", exc)
        return None


def post_comment_zhihu(lead: Lead, *, draft: bool = False, force_edit: bool = False) -> bool:
    """用持久化 profile 在知乎问题下填写回答并保存或发布。

    草稿动作：打开问题页 → 点"写回答" → 输入文案并上传图片 → 等待知乎自动保存，绝不点击发布。
    发布动作在草稿动作之后额外点击"发布回答"。
    知乎 DOM 会改版，关键节点用多候选选择器兜底；任一环节失败则返回 False（不误发）。
    """
    from .common import humanized_browser as hb

    text = lead.comment
    try:
        with hb.persistent_context(config.ZHIHU_PROFILE, headless=_headless_mode()) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://www.zhihu.com/", wait_until="domcontentloaded", timeout=40000)
            hb.human_pause(2, 4)
            if not any(c.get("name") == "z_c0" for c in ctx.cookies()):
                log.error("知乎未登录，无法发布。先 python -m fc_promotion.login_cli zhihu")
                return False

            # 规范到问题主页（去掉 /answer/xxx 尾巴，回答入口在问题页）
            qurl = lead.url.split("/answer/")[0]
            page.goto(qurl, wait_until="domcontentloaded", timeout=40000)
            hb.human_pause(2, 4)
            if "40362" in (page.title() or "") or page.locator("text=请求存在异常").count() > 0:
                log.error("打开问题页仍触发风控，跳过：%s", qurl)
                return False
            hb.human_scroll(page, times=random.randint(2, 4))

            # 0) 已回答过的问题：只会显示"我的回答/编辑回答"，没有"写回答"，直接跳过换下一条
            has_write = any(
                page.locator(s).first.count() > 0
                for s in ("button:has-text('写回答')", "a:has-text('写回答')")
            )
            answered = any(
                page.locator(s).first.count() > 0
                for s in ("a:has-text('我的回答')", "button:has-text('编辑回答')",
                          "button:has-text('编辑我的回答')", "button:has-text('继续编辑')")
            )
            reuse_draft = False
            if not has_write and answered:
                qid = qurl.rstrip("/").split("/")[-1]
                published = _zhihu_published_qids(page)
                if (published is None or qid in published) and not force_edit:
                    log.info("该问题已回答过，跳过换下一条：%s", qurl)
                    return False
                # 不在已发布回答里：页面上的"编辑回答"是残留的自动保存草稿。
                # 知乎 Draft.js 编辑器无法可靠清空（实测会新旧混排、丢字），宁可跳过交人工处理。
                log.error("该问题存在未发布的残留草稿，自动清空不可靠，跳过需人工处理：%s", qurl)
                return False

            # 1) 点"写回答"（草稿则点"编辑回答/继续编辑"）
            write_btn = None
            open_candidates = (
                ("button:has-text('编辑回答')", "button:has-text('继续编辑')",
                 "button:has-text('编辑我的回答')", "a:has-text('继续编辑')")
                if reuse_draft else
                ("button:has-text('写回答')", "a:has-text('写回答')", ".QuestionHeaderActions button:has-text('回答')")
            )
            for sel in open_candidates:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    write_btn = loc
                    break
            if write_btn is None:
                log.error("未找到'写回答/编辑草稿'入口（可能未登录/页面改版），跳过：%s", qurl)
                return False
            # 知乎固定顶栏偶尔会拦截常规点击；按钮已通过可见性检查后强制点击，
            # 避免把真实可写的问题误判为发布失败。
            # 点击后最多等 15 秒让编辑器出现；仍未出现则重新定位入口再点一次，仍失败才放弃。
            editor = None
            for attempt in (1, 2):
                if write_btn is not None:
                    write_btn.click(force=True)
                    hb.human_pause(1.5, 3)
                for _ in range(30):
                    for sel in (".public-DraftEditor-content", "div[contenteditable='true']", ".Editable-content"):
                        loc = page.locator(sel).first
                        if loc.count() > 0:
                            editor = loc
                            break
                    if editor is not None:
                        break
                    page.wait_for_timeout(500)
                if editor is not None:
                    break
                log.warning("第 %d 次点击后 15 秒内未出现回答编辑器：%s", attempt, qurl)
                write_btn = None
                for sel in open_candidates:
                    loc = page.locator(sel).first
                    if loc.count() > 0:
                        write_btn = loc
                        break
            if editor is None:
                log.error("未找到回答编辑器，跳过：%s", qurl)
                return False
            # Markdown 图片引用仅用于飞书记录；知乎编辑器必须通过文件 input 上传。
            text_only = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text).strip()
            hb.human_type(page, editor, text_only)
            _upload_zhihu_images(page, editor)
            # 知乎回答编辑器没有稳定的公开“保存草稿”按钮，输入后会自动保存。
            # 留出请求完成时间后关闭上下文，草稿仍保留在当前账号的草稿箱。
            hb.human_pause(5, 8)

            if draft:
                log.info("已保存知乎草稿（未点击发布）：%s", qurl)
                return True

            # 3) 点"发布回答"
            pub = None
            for sel in ("button:has-text('发布回答')", "button:has-text('发布')", ".AnswerAdd button:has-text('发布')"):
                loc = page.locator(sel).first
                if loc.count() > 0:
                    pub = loc
                    break
            if pub is None:
                log.error("未找到'发布'按钮，跳过（内容未提交）：%s", qurl)
                return False
            pub.click()
            hb.human_pause(2, 4)
            # 发布后用接口核实：问题确实出现在本账号已发布回答里才算成功
            global _PUBLISHED_QIDS
            qid = qurl.rstrip("/").split("/")[-1]
            found, detail = False, ""
            for _ in range(8):
                hb.human_pause(2.5, 3.5)
                _PUBLISHED_QIDS = None
                published = _zhihu_published_qids(page)
                if published and qid in published:
                    found = True
                    ok, detail = _zhihu_answer_ok(page, qid, expected_text=text)
                    if ok:
                        log.info("已提交回答并核实发布成功（%s）：%s", detail, qurl)
                        return True
                    log.warning("回答已发布但正文校验未通过（%s），继续等待：%s", detail, qurl)
            if found:
                # 回答已经公开，必须如实记为已发布，避免表里与知乎不一致；正文问题单独报错供人工检查
                lead.status = "已发布（正文与审核文案不一致）"
                log.error("回答已发布，但正文与审核文案不一致（%s），请人工检查：%s", detail, qurl)
                return True
            log.error("已点击发布，但接口未查到该回答，按失败处理：%s", qurl)
            return False
    except Exception as exc:  # noqa: BLE001
        log.error("发布失败：%s", exc)
        return False


def _my_answer_url(page, qid: str) -> str | None:
    """返回本账号在该问题下的已发布回答 URL。"""
    me = page.evaluate("fetch('/api/v4/me',{credentials:'include'}).then(r=>r.json())")
    token = me.get("url_token")
    offset = 0
    while offset < 3000:
        url = f"/api/v4/members/{token}/answers?limit=20&offset={offset}"
        resp = page.evaluate("(u)=>fetch(u,{credentials:'include'}).then(r=>r.json())", url)
        data = resp.get("data") or []
        for item in data:
            if str((item.get("question") or {}).get("id")) == qid:
                return f"https://www.zhihu.com/question/{qid}/answer/{item['id']}"
        if not data or (resp.get("paging") or {}).get("is_end"):
            return None
        offset += 20
    return None


def publish_saved_zhihu_draft(lead: Lead) -> bool:
    """打开问题页中已自动保存的草稿，校验内容后点击发布。

    此流程不会生成或覆盖正文，也不会搜索其他问题；数据库链接必须对应
    当前账号已有的草稿。若草稿内容或三张远端图片不完整，则安全停止。
    """
    from .common import humanized_browser as hb

    qurl = _canonical_zhihu_question_url(lead.url)
    try:
        with hb.persistent_context(config.ZHIHU_PROFILE, headless=_headless_mode()) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://www.zhihu.com/", wait_until="domcontentloaded", timeout=40000)
            hb.human_pause(2, 4)
            if not any(c.get("name") == "z_c0" for c in ctx.cookies()):
                log.error("知乎未登录，无法发布草稿。先 python -m fc_promotion.login_cli zhihu")
                return False

            page.goto(qurl, wait_until="domcontentloaded", timeout=40000)
            hb.human_pause(2, 4)
            if "40362" in (page.title() or "") or page.locator("text=请求存在异常").count() > 0:
                log.error("打开问题页触发风控，停止发布草稿：%s", qurl)
                return False

            already_answered = any(
                page.locator(selector).first.count() > 0
                for selector in (
                    "a:has-text('我的回答')",
                    "button:has-text('编辑回答')",
                    "button:has-text('编辑我的回答')",
                )
            )
            if already_answered:
                lead.status = "已发布（页面已有回答）"
                log.info("问题已有回答，无需重复发布：%s", qurl)
                return True

            editor = None
            for selector in (".public-DraftEditor-content", "div[contenteditable='true']", ".Editable-content"):
                locator = page.locator(selector).first
                if locator.count() > 0:
                    editor = locator
                    break
            if editor is None:
                entry = None
                for selector in (
                    "button:has-text('继续编辑')",
                    "a:has-text('继续编辑')",
                    "button:has-text('写回答')",
                    "a:has-text('写回答')",
                ):
                    locator = page.locator(selector).first
                    if locator.count() > 0:
                        entry = locator
                        break
                if entry is None:
                    log.error("未找到该问题的草稿入口，停止：%s", qurl)
                    return False
                entry.click()
                hb.human_pause(1.5, 3)
                for selector in (".public-DraftEditor-content", "div[contenteditable='true']", ".Editable-content"):
                    locator = page.locator(selector).first
                    if locator.count() > 0:
                        editor = locator
                        break
            if editor is None:
                log.error("打开草稿后未找到回答编辑器，停止：%s", qurl)
                return False

            text = (editor.inner_text() or "").strip()
            required_text = (config.INVITE_CODE, config.KEEP_ALIVE_REMINDER)
            missing = [marker for marker in required_text if marker not in text]
            if missing:
                log.error("草稿缺少必要内容 %s，停止发布：%s", missing, qurl)
                return False
            image_count = editor.locator("img[src^='http']").count()
            if image_count < len(config.PROMO_IMAGE_REFS):
                log.error(
                    "草稿远端图片不完整（%d/%d），停止发布：%s",
                    image_count,
                    len(config.PROMO_IMAGE_REFS),
                    qurl,
                )
                return False

            publish_button = None
            for selector in (
                "button:has-text('发布回答')",
                "button:has-text('发布')",
                ".AnswerAdd button:has-text('发布')",
            ):
                locator = page.locator(selector).first
                if locator.count() > 0:
                    publish_button = locator
                    break
            if publish_button is None:
                log.error("草稿完整，但未找到发布按钮，未提交：%s", qurl)
                return False
            publish_button.click()
            hb.human_pause(2, 4)
            lead.status = "已发布"
            log.info("已发布数据库草稿：%s", qurl)
            return True
    except Exception as exc:  # noqa: BLE001
        log.error("发布数据库草稿失败：%s | %s", qurl, exc)
        return False


def run(platform: str, *, max_leads: int, post: bool, draft: bool = False, to_feishu: bool) -> list[Lead]:
    searcher = SEARCHERS.get(platform)
    if searcher is None:
        raise SystemExit(f"平台 {platform} 的搜索器尚未接入；已接入：{list(SEARCHERS)}")

    # dry-run 保持单次搜索；知乎发布/草稿模式在候选耗尽后会继续搜索下一轮。
    if not post and not draft:
        leads = searcher(config.SEARCH_KEYWORDS, max_leads)
        for lead in leads:
            lead.comment = copywriter.generate_comment(question_title=lead.title, platform=platform)
        for lead in leads:
            lead.status = "待人工发布（dry-run）"
    else:
        # B1：本次运行随机发 1~3 条，发一条停 60 秒再发下一条。
        # 只有"成功发布"才计入配额；遇到已回答/失败则换下一条继续尝试，直到满配额或线索用尽。
        quota = random.randint(config.DAILY_MIN_COMMENTS, config.DAILY_MAX_COMMENTS)
        quota = min(quota, max_leads)
        leads: list[Lead] = []
        posted = 0
        search_round = 0
        attempted_urls: set[str] = set()
        log.info(
            "本次计划%s %d 条（每天随机 1~3，间隔 %d 秒）；知乎最多搜索 %d 轮",
            "保存草稿" if draft else "发布",
            quota,
            config.MIN_SECONDS_BETWEEN,
            config.MAX_ZHIHU_SEARCH_ROUNDS if platform == "zhihu" else 1,
        )
        while posted < quota:
            if platform == "zhihu":
                batch = search_zhihu_leads(
                    config.SEARCH_KEYWORDS,
                    max(config.CANDIDATE_POOL, quota * 2),
                    exclude_urls=attempted_urls,
                    search_round=search_round,
                )
            else:
                if search_round > 0:
                    break
                batch = searcher(config.SEARCH_KEYWORDS, max(config.CANDIDATE_POOL, quota * 2))
            if not batch:
                break
            search_round += 1
            for lead in batch:
                attempted_urls.add(_canonical_zhihu_question_url(lead.url) if platform == "zhihu" else lead.url)
                lead.comment = copywriter.generate_comment(question_title=lead.title, platform=platform)
                leads.append(lead)
                ok = post_for_platform(platform, lead, draft=draft)
                if ok:
                    lead.status = "已保存草稿" if draft else "已发布"
                    posted += 1
                    if posted >= quota:
                        break
                    time.sleep(config.MIN_SECONDS_BETWEEN)
                else:
                    lead.status = "跳过（已回答/失败）"
            if platform != "zhihu" or search_round >= config.MAX_ZHIHU_SEARCH_ROUNDS:
                break
            log.info("本轮候选均不可发布，继续搜索第 %d 轮（已尝试 %d 条）", search_round + 1, len(attempted_urls))
        if posted < quota:
            log.warning(
                "仅%s %d/%d 条：已达到搜索轮数上限或没有新的可处理问题",
                "保存草稿" if draft else "发布",
                posted,
                quota,
            )
        for lead in leads:
            if not lead.status or lead.status == "待发布":
                lead.status = "未安排（已达今日配额）"

    if to_feishu:
        # 草稿审核流只登记真正保存成功的草稿，避免“已回答/失败”的候选被发布脚本误取。
        records = [lead for lead in leads if lead.status == "已保存草稿"] if draft else leads
        write_to_feishu(records)
    return leads


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="悬浮时钟跨平台推广")
    parser.add_argument("--platform", default="zhihu", help="平台（默认 zhihu）")
    parser.add_argument("--max", type=int, default=config.MAX_COMMENTS_PER_RUN, help="最多处理线索数")
    parser.add_argument("--post", action="store_true", help="真正用本人账号发评论（默认只预览）")
    parser.add_argument(
        "--draft",
        action="store_true",
        help="填写并保存知乎草稿，不点击发布（目前仅支持 zhihu）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只预览，不发布、不写飞书")
    parser.add_argument("--no-feishu", action="store_true", help="不写飞书")
    parser.add_argument(
        "--require-android-hint",
        action="store_true",
        help="更严：标题必须含安卓/手机等正向信号才保留（召回更少但更准）",
    )
    args = parser.parse_args(argv)

    if args.require_android_hint:
        config.REQUIRE_ANDROID_HINT = True

    if args.post and args.draft:
        parser.error("--post 与 --draft 不能同时使用")
    if args.draft and args.platform != "zhihu":
        parser.error("--draft 目前仅支持 --platform zhihu")

    to_feishu = not (args.dry_run or args.no_feishu)
    post = args.post and not args.dry_run
    draft = args.draft and not args.dry_run

    try:
        leads = run(args.platform, max_leads=args.max, post=post, draft=draft, to_feishu=to_feishu)
    except RuntimeError as exc:
        # 平台入口失效、未登录等可预期运行错误不应打印整段 traceback；把可操作原因直接交给用户。
        log.error("%s", exc)
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    print(f"\n==== 共 {len(leads)} 条推广线索（platform={args.platform}）====")
    for i, lead in enumerate(leads, 1):
        print(f"\n[{i}] {lead.title}\n  {lead.url}\n  状态：{lead.status}\n  文案：{lead.comment}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
