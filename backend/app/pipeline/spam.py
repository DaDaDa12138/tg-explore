"""Tell channel advertising apart from content.

Every source folder carries a few channels that exist only to sell something: a
casino mirror with a list of domains, a one-liner pointing at another channel, a
bot funnel that promises to search the dark web for you. Dropping those before
they reach a destination is a filter, not a classifier — and a wrong "yes"
silently loses a post, while a wrong "no" only forwards one more advert.

So the rules look at *shape* first and topic second. Shape is what an advert
cannot avoid: the same message asking for four different domains, a caption that
is nothing but a t.me link, an emoji wall around a phone number. Topic words
(gambling vocabulary, income promises, funnel phrases) are the fallback, and no
single weak signal is ever enough on its own: each rule adds to a score and the
message is only dropped at AD_SCORE.

The rules are deliberately readable rather than clever — when a post is dropped
by mistake the operator has to be able to see which rule did it, which is why
Verdict carries the labels and stable rule ids that fired.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Sequence
from urllib.parse import urlparse

# A message needs this many points before it is treated as advertising.
AD_SCORE = 4
# Per-route override, stored in filter_json["ad_score"]. 3 is aggressive, 8 is
# almost off; anything outside the band is clamped rather than rejected at runtime
# (validate_filter rejects it on the API path).
AD_SCORE_MIN = 3
AD_SCORE_MAX = 8

# Soft evidence — a funnel phrase, a sales word, an emoji wall — only counts in a
# short message. In a long write-up the same words are ordinary prose: a credit
# card review that says 上车 once and a 62-character cosplay caption once both got
# dropped because two soft signals added up. Hard evidence (gambling words, brand
# names, income promises, several domains, a caption that is only a link) is not
# length-limited, because an advert cannot avoid it at any length.
AD_LONG_TEXT = 300

# Gambling vocabulary. One hit is already a strong hint (3 points), but on its
# own it is not enough: a news post about Macau can mention 赌场 legitimately.
GAMBLE = (
    "博彩",
    "赌博",
    "赌场",
    "娱乐城",
    "彩票",
    "时时彩",
    "六合彩",
    "百家乐",
    "老虎机",
    "电子游艺",
    "真人视讯",
    "棋牌",
    "投注",
    "下注",
    "盘口",
    "返水",
    "洗码",
    "首存",
    "庄闲",
    "和值",
    "炸金花",
    "捕鱼",
    "pg电子",
    "ag视讯",
    "bbin",
    "沙巴体育",
    "新葡京",
    "幸运飞艇",
    "北京赛车",
    "pk10",
    "11选5",
    "棋牌游戏",
    "提现秒到",
    "免佣",
)

# The phrases casino landing pages repeat. Rare in ordinary writing.
BRAND = (
    "信誉至上",
    "实力派",
    "老品牌",
    "全网最高",
    "返水无上限",
    "顶尖博彩",
    "人民币平台",
    "usdt平台",
    "值得信赖",
    "品牌的力量",
    "注册送",
    "首存送",
    "彩金",
    "优惠活动",
    "返点",
    "免费试玩",
    "真人荷官",
)

# Money promises: the part of the advert aimed at the reader, not the platform.
MONEY = (
    "日赚",
    "月入",
    "躺赚",
    "稳赚",
    "包赢",
    "暴富",
    "回血",
    "带单",
    "导师",
    "一对一指导",
    "内部消息",
    "日入",
    "月入过万",
    "零成本",
    "稳赚不赔",
)

# Funnel phrases: "join my other channel", "message the bot", "the real address
# is in my profile". Two of them are enough to drop a message on their own.
FUNNEL = (
    "资源搜索群",
    "搜索群",
    "暗网",
    "点击开始使用",
    "加微信",
    "加v",
    "加微",
    "进群",
    "加群",
    "关注频道",
    "欢迎关注",
    "频道置顶",
    "免费领取",
    "扫码",
    "下载app",
    "点击链接",
    "浏览器打开",
    "复制链接",
    "备用网址",
    "防失联",
    "永久地址",
    "获取资源",
    "资源群",
    "互推",
    "搜索关键词",
    "自行搜索",
    "点击参与",
)

# Funnel phrases nobody writes by accident: a review does not mention "备用网址"
# or "资源搜索群". They count at any length, two points each and capped at four,
# because the length limit above is what let a 300+ character caption through —
# "本频道专用搜索群 … 点我跳转加入搜索群" was forwarded to a destination even
# though two funnel words were sitting in it.
HARD_FUNNEL = (
    "资源搜索群",
    "搜索群",
    "暗网",
    "备用网址",
    "永久地址",
    "防失联",
    "点击开始使用",
    "获取资源",
)

# A shop front in a channel that is not a shop: contraband tobacco, "one piece,
# wholesale price", a tracking number promised the day you order. One of these
# is a coincidence; two of them are a sales pitch, whatever the length.
SALES = (
    "免税烟",
    "云霄烟",
    "外烟",
    "煊赫门",
    "一条起发",
    "当天下单",
    "物流单号",
    "现货秒发",
    "支持验货",
    "批发价",
    "一件代发",
    "招代理",
)

# Words a sales pitch and an ordinary post share: "私聊" in a bot's feature list,
# "代理" in a proxy tutorial, "招商" in 招商银行, "欢迎关注" in any channel's own
# announcement. They are worth half a funnel phrase and together cap at 2, so two
# of them cannot drop a post on their own — that is how a technical write-up about
# a Telegram bot was once mistaken for an advert.
SOFT_FUNNEL = (
    "私聊",
    "客服",
    "代理",
    "招商",
    "关注频道",
    "欢迎关注",
    "频道置顶",
    "上车",
)

# Tool/accelerator adverts. The words are ordinary in a VPN review, so the rule
# only counts them in a short message and only when a commercial signal (CTA,
# price, or a wall of tool words) is present.
TOOL = (
    "无需注册",
    "下载即用",
    "一键连接",
    "一键开启",
    "无限流量",
    "免费试用",
    "免费体验",
    "vpn",
    "梯子",
    "翻墙",
    "解锁netflix",
    "解锁 youtube",
    "流媒体",
    "专线",
    "节点",
    "机场",
    "加速器",
    "科学上网",
    "稳定高速",
    "全球节点",
)

# Paid-resource adverts: a group selling a catalogue, not a post about one.
PAID = (
    "立即开通",
    "解锁全部",
    "会员专享",
    "订阅",
    "资源",
    "写真",
    "福利图",
    "私密",
    "打赏",
    "付费",
    "合集",
    "原档",
)

# Paid adult/private group adverts: the post sells entry to a members-only group
# rather than a product. "会员群" alone is ordinary in a channel that runs one; the
# rule only counts it when the caption also has a door (自助入群/购买链接/赞助内容)
# or a price, which is why the whole family is one scored rule and not a hard veto.
PAID_GROUP = (
    "会员群",
    "预览群",
    "付费群",
    "赞助群",
    "vip群",
    "自助入群",
    "点击入群",
    "点我加入",
    "点击加入",
    "赞助内容",
    "赞助预览",
    "购买链接",
    "会员贩卖机",
    "自助会员",
    "购买更多",
    "进阶会员群",
    "入群",
)

# Mobile-game adverts: the app-store landing page in a channel post.
GAME = (
    "手游",
    "福利版",
    "满级vip",
    "无限元宝",
    "上线送",
    "点击下载",
    "安装包",
    "安卓版",
    "首充",
    "公益服",
    "变态版",
)

# A call to action only counts with a link: "点击下载" in a review is prose,
# "点击下载" next to a URL is a door.
CTA = (
    "点击下载",
    "立即下载",
    "下载地址",
    "下载链接",
    "点击进入",
    "立即进入",
    "立即开通",
    "下方链接",
    "戳链接",
    "自取",
    "需要的",
    "点我",
    "复制链接",
    "浏览器打开",
    "扫码",
    "长按识别",
    "立即体验",
    "点击参与",
)

BUY = ("开通", "购买", "订阅", "充值", "下单", "付款", "支付", "入手", "加入")

# Shorteners hide the destination; an advert uses them because the host would
# otherwise be recognisable. Kept short and explicit rather than every URL
# shortener in existence.
SHORTENERS = (
    "t.cn",
    "bit.ly",
    "dwz.cn",
    "url.cn",
    "is.gd",
    "0x3.me",
    "rebrand.ly",
    "cutt.ly",
    "tinyurl.com",
)

# A small seed list. The real value is the rule, not the list: operators can add
# their own domains here without touching the scoring code.
BAD_DOMAINS = (
    "hyljsq.com",
)

# Hosts an advert asks you to visit. Kept broad: the point is to count how many
# *different* places one message wants you to go.
_DOMAIN = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:com|net|org|vip|cc|io|top|xyz|me|tv|co|info|biz|app|club|live|site|online|shop|"
    r"fun|icu|buzz|win|bet|casino|link|pro|asia|ink|cn|ru|tw|hk|ai|dev|store|wang|ren|cloud)\b",
    re.IGNORECASE,
)
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_TELEGRAM = re.compile(r"(?:t\.me|telegram\.me|telegram\.dog)/", re.IGNORECASE)
# An invite link (t.me/+hash, t.me/joinchat/...) is how an advert hands out access
# to the channel it is selling. Ordinary posts link to a message, not to a door.
_INVITE = re.compile(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|joinchat)", re.IGNORECASE)
_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_MENTION = re.compile(r"@\w+")
_PRICE = re.compile(
    r"(?:[¥￥$]\s?\d{1,4})|(?:\d{1,4}\s?(?:元|块|rmb|usdt|刀))|(?:原价|现价|限时|仅需|折)",
    re.IGNORECASE,
)
_EMOJI = re.compile(
    "["
    "\U0001F000-\U0001FAFF"  # pictographs, emoticons, transport, symbols
    "\U00002190-\U000021FF"  # arrows
    "\U00002600-\U000027BF"  # misc symbols and dingbats
    "\U00002B00-\U00002BFF"  # more arrows and stars
    "\U0000FE0F"  # variation selector (keeps ⭐️ and friends together)
    "\U0000200D"  # zero width joiner
    "]"
)

# NFKC turns ① into 1 and fullwidth letters into ASCII; the zero-width strip
# handles the "合​约" trick; the CJK gap strip handles "想 赚 钱", which defeats
# every substring keyword list.
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
_CJK_GAP = re.compile(r"(?<=[\u4e00-\u9fff])[ \t\u3000]+(?=[\u4e00-\u9fff])")

# Media kinds that carry no file of their own: an advert made of text and links.
TEXT_KINDS = ("text", "link")


@dataclass(frozen=True, slots=True)
class Verdict:
    """What the rules saw, whether or not they were enough to drop the message."""

    score: int
    hits: tuple[str, ...]
    rules: tuple[str, ...] = ()

    @property
    def blocked(self) -> bool:
        return self.score >= AD_SCORE

    def blocked_at(self, threshold: int) -> bool:
        return self.score >= threshold

    @property
    def label(self) -> str:
        return " + ".join(self.hits)


def normalize(text: str) -> str:
    """Fold the obfuscation an advert uses to get past substring lists."""
    folded = unicodedata.normalize("NFKC", text or "")
    folded = _ZERO_WIDTH.sub("", folded)
    folded = _CJK_GAP.sub("", folded)
    return folded


def threshold(filter_json: dict[str, Any] | None) -> int:
    """The route's cut-off, clamped to the range validate_filter accepts."""
    raw = (filter_json or {}).get("ad_score")
    if isinstance(raw, bool):
        return AD_SCORE
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return AD_SCORE
    return min(AD_SCORE_MAX, max(AD_SCORE_MIN, value))


# Rules an operator can switch off per route. The short names are what the UI
# writes; "ad.tool" is accepted too so a copied rule id works unchanged.
OFF_RULES = frozenset(
    {
        "gamble",
        "brand",
        "money",
        "funnel",
        "funnel_hard",
        "sales",
        "invite",
        "invite_multi",
        "soft",
        "domains",
        "domains_many",
        "bare_link",
        "emoji",
        "entities",
        "cta_link",
        "price",
        "tool",
        "paid",
        "paid_group",
        "game",
        "shortener",
        "anchor_mismatch",
        "shape",
        "bad_domain",
    }
)


def off_rules(filter_json: dict[str, Any] | None) -> set[str]:
    """Rule short names this route has switched off."""
    raw = (filter_json or {}).get("ad_off")
    if not isinstance(raw, (list, tuple, set)):
        return set()
    found: set[str] = set()
    for item in raw:
        name = str(item).strip().lower()
        if name.startswith("ad."):
            name = name[3:]
        if name in OFF_RULES:
            found.add(name)
    return found


def allow_domains(filter_json: dict[str, Any] | None) -> set[str]:
    """Hosts this route treats as ordinary, even when the domain rules fire."""
    raw = (filter_json or {}).get("ad_allow_domains")
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {
        str(item).strip().lower().lstrip(".")
        for item in raw
        if str(item).strip()
    }


def _rule_on(rule: str, off: set[str]) -> bool:
    return rule not in off and rule.split(".", 1)[1] not in off


def enabled(filter_json: dict[str, Any] | None, default: bool = True) -> bool:
    """Route override first, deployment default second."""
    data = filter_json or {}
    value = data.get("block_ads")
    if value is None:
        return default
    return bool(value)


def classify(
    text: str,
    *,
    entities: Sequence[Any] | int = 0,
    kind: str = "text",
    off: Sequence[str] | None = None,
    allow: Sequence[str] | None = None,
) -> Verdict:
    """Score one message. Cheap enough to run on every post.

    `entities` accepts either the old integer count or the message's entity list.
    The list form is what lets the anchor-text rule see a link whose visible text
    says "点我" while the href points somewhere else.
    """
    raw = text or ""
    low = normalize(raw).lower()
    if entities is None:
        entity_list: list[Any] = []
        entity_count = 0
    elif isinstance(entities, int):
        entity_list = []
        entity_count = entities
    else:
        entity_list = list(entities)
        entity_count = len(entity_list)
    disabled = {
        str(item).strip().lower().removeprefix("ad.")
        for item in (off or ())
        if str(item).strip()
    }
    allowed = {
        str(item).strip().lower().lstrip(".")
        for item in (allow or ())
        if str(item).strip()
    }

    def permitted(host: str) -> bool:
        return any(host == item or host.endswith("." + item) for item in allowed)

    score = 0
    hits: list[str] = []
    rules: list[str] = []

    def add(points: int, label: str, rule: str) -> None:
        nonlocal score
        if not _rule_on(rule, disabled):
            return
        score += points
        if label not in hits:
            hits.append(label)
        if rule not in rules:
            rules.append(rule)

    if any(word in low for word in GAMBLE):
        add(3, "博彩用语", "ad.gamble")
    if any(word in low for word in BRAND):
        add(2, "博彩品牌话术", "ad.brand")
    if any(word in low for word in MONEY):
        add(3, "收益承诺", "ad.money")

    short = len(low) <= AD_LONG_TEXT
    funnel = sum(1 for word in FUNNEL if word in low) if short else 0
    if funnel:
        add(min(2 * funnel, 4), "引流话术", "ad.funnel")
    elif not short:
        # A long caption keeps only the phrases that are never ordinary prose.
        hard = sum(1 for word in HARD_FUNNEL if word in low)
        if hard:
            add(min(2 * hard, 4), "引流话术", "ad.funnel_hard")

    sales = sum(1 for word in SALES if word in low)
    if sales >= 2:
        add(min(2 * sales, 4), "售卖话术", "ad.sales")

    invites = len(set(_INVITE.findall(raw)))
    if invites >= 2:
        add(4, "频道邀请链接", "ad.invite_multi")
    elif invites == 1:
        add(3, "频道邀请链接", "ad.invite")

    soft = sum(1 for word in SOFT_FUNNEL if word in low) if short else 0
    if soft:
        add(min(soft, 2), "招揽话术", "ad.soft")

    domains = {host for host in _domains(raw) if not permitted(host)}
    if len(domains) >= 3:
        add(4, "多域名", "ad.domains_many")
    elif len(domains) == 2:
        add(2, "多域名", "ad.domains")

    bare = _bare(raw)
    if bare < 15 and _TELEGRAM.search(raw):
        # Nothing but "join that channel": the whole message is the funnel.
        add(4, "只有频道链接", "ad.bare_link")
    elif bare < 15 and domains and kind in TEXT_KINDS:
        add(2, "只有链接", "ad.bare_link")

    if short and len(raw) >= 40 and _emoji_ratio(raw) >= 0.25:
        add(2, "表情刷屏", "ad.emoji")
    elif short and entity_count >= 15:
        add(1, "自定义表情刷屏", "ad.entities")

    has_link = bool(_URL.search(raw) or _TELEGRAM.search(raw))
    if not has_link:
        has_link = any(getattr(entity, "url", None) for entity in entity_list)
    cta = any(word in low for word in CTA)
    if cta and has_link:
        add(2, "引导下载", "ad.cta_link")

    price = bool(_PRICE.search(low))
    if price and any(word in low for word in BUY):
        add(2, "价格促销", "ad.price")

    tool_hits = sum(1 for word in TOOL if word in low)
    if short and tool_hits >= 2 and (cta or price or tool_hits >= 3):
        add(min(2 * tool_hits, 4), "加速器广告", "ad.tool")

    paid_hits = sum(1 for word in PAID if word in low)
    if short and paid_hits >= 2 and (cta or price):
        add(min(2 * paid_hits, 4), "付费资源广告", "ad.paid")

    group_hits = sum(1 for word in PAID_GROUP if word in low)
    if short and group_hits:
        # One "会员群" is a mention; two phrases or a phrase plus a price/door is
        # a paid-group advert. The cap keeps a keyword-stuffed caption at 4 points.
        add(min(2 * group_hits, 4), "会员群广告", "ad.paid_group")

    game_hits = sum(1 for word in GAME if word in low)
    if short and game_hits >= 2 and (cta or price or "下载" in low):
        add(min(2 * game_hits, 4), "游戏广告", "ad.game")

    if any(host in low for host in SHORTENERS) and not any(host in allowed for host in SHORTENERS):
        add(2, "短链跳转", "ad.shortener")

    if _anchor_mismatch(entity_list, raw):
        add(2, "锚文本与链接不符", "ad.anchor_mismatch")

    if _line_shape(raw):
        add(1, "排版像广告", "ad.shape")

    if domains & set(BAD_DOMAINS):
        add(6, "已知广告域名", "ad.bad_domain")

    return Verdict(score=score, hits=tuple(hits), rules=tuple(rules))


def _domains(text: str) -> set[str]:
    """Distinct non-Telegram hosts mentioned in the message."""
    found: set[str] = set()
    for match in _DOMAIN.finditer(text):
        host = match.group(0).lower().rstrip(".")
        if host.endswith(("t.me", "telegram.me", "telegram.dog")):
            continue
        found.add(host)
    for match in _IP.finditer(text):
        found.add(match.group(0))
    return found


def _bare(text: str) -> int:
    """Length of the text once links, mentions and whitespace are removed."""
    stripped = _URL.sub(" ", text)
    stripped = _TELEGRAM.sub(" ", stripped)
    stripped = _MENTION.sub(" ", stripped)
    return len("".join(stripped.split()))


def _emoji_ratio(text: str) -> float:
    if not text:
        return 0.0
    return len(_EMOJI.findall(text)) / len(text)


def _utf16_slice(text: str, offset: int, length: int) -> str:
    """Telegram entity offsets count UTF-16 code units, not Python characters."""
    data = text.encode("utf-16-le")
    return data[offset * 2 : (offset + length) * 2].decode("utf-16-le", "ignore")


def _anchor_mismatch(entities: Sequence[Any], text: str) -> bool:
    """A link whose visible text is not its destination.

    Telegram's text_link entity carries the URL separately from the anchor text.
    An advert writes "点我领取" over a domain the reader would not click. Telegram
    links themselves are skipped: "点击加入" over t.me/+hash is the normal shape.
    """
    for entity in entities:
        url = getattr(entity, "url", None)
        if not url:
            continue
        host = urlparse(str(url)).hostname or ""
        if not host or host.endswith(("t.me", "telegram.me", "telegram.dog")):
            continue
        anchor = _utf16_slice(
            text,
            int(getattr(entity, "offset", 0) or 0),
            int(getattr(entity, "length", 0) or 0),
        ).strip()
        if not anchor:
            continue
        if _URL.search(anchor) or _TELEGRAM.search(anchor):
            continue
        if host.lower() not in anchor.lower():
            return True
    return False


def _line_shape(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 3:
        return False
    short = sum(1 for line in lines if len(line) <= 20)
    emoji = sum(1 for line in lines if line and _EMOJI.match(line))
    return short >= 2 and emoji >= 2


def describe(verdict: Verdict, text: str = "", threshold_value: int = AD_SCORE) -> dict[str, Any]:
    """Shape a verdict for the diagnostic endpoint."""
    return {
        "score": verdict.score,
        "threshold": threshold_value,
        "blocked": verdict.blocked_at(threshold_value),
        "hits": list(verdict.hits),
        "rules": list(verdict.rules),
        "label": verdict.label,
        "text": text[:200],
    }
