"""The advert filter has to be right in both directions.

A false positive silently loses a post, so these tests pin the messages that must
survive (news with a link, a sponsor post that reads like content) next to the ones
that must not (casino mirrors, bare channel links, bot funnels).
"""
from __future__ import annotations

from app.pipeline import spam

CASINO = (
    "😀😀😀😀😂😂😂😂\n\n"
    "🤩🤩🤩🤩     1820848.com\n"
    "人民币平台 顶尖博彩平台  实力派·放心赢\n\n"
    "⭐🎰🤩🤩     8k3194.com\n"
    "USDT平台  信誉至上  财富相伴 返水无上限"
)


def test_a_casino_mirror_is_dropped():
    verdict = spam.classify(CASINO, entities=126, kind="document")
    assert verdict.blocked
    assert "博彩用语" in verdict.hits
    assert "多域名" in verdict.hits


def test_a_message_that_is_only_a_channel_link_is_dropped():
    assert spam.classify("https://t.me/YAdaohang", kind="link").blocked
    assert spam.classify("欢迎关注：https://t.me/JAVDMM", kind="link").blocked


def test_a_bot_funnel_is_dropped():
    text = (
        "🦄\n📱 点击开始使用  👈\n\n超级强大的资源搜索群\n\n"
        "对话框输入你的关键字即可搜索\n\n➡️绝密暗网点击即用想看什么自己搜👈"
    )
    verdict = spam.classify(text, kind="photo")
    assert verdict.blocked
    assert "引流话术" in verdict.hits


def test_a_news_post_with_one_link_is_kept():
    text = (
        "英伟达板卡合作伙伴爆料称 确实没接到RTX 5090停产通知，但实际上已经无法订货\n"
        "https://www.landian.news/archives/120466.html"
    )
    verdict = spam.classify(text, kind="link")
    assert not verdict.blocked
    assert verdict.score < spam.AD_SCORE


def test_a_sponsor_post_that_reads_like_content_is_kept():
    """A VPN advert with no funnel phrase and one brand name is not what this filters."""
    text = (
        "Murss\n\n全球加速节点，秒开 4K / 8K，GTM入口负载\n\n"
        "电信：CN2  联通：9929  移动：CMIN2\n不限速•超低延迟•极致优化\n"
        "全面解锁Netflix/Disney+/ChatGPT 等"
    )
    assert not spam.classify(text, kind="photo").blocked


def test_a_single_weak_signal_is_not_enough():
    """Gambling vocabulary in a news post must not drop it on its own."""
    verdict = spam.classify("澳门赌场今日新闻：新葡京公布季度业绩 https://www.example.com/news", kind="link")
    assert verdict.score == 3
    assert not verdict.blocked


def test_the_route_switch_overrides_the_deployment_default():
    assert spam.enabled(None, True) is True
    assert spam.enabled(None, False) is False
    assert spam.enabled({"block_ads": False}, True) is False
    assert spam.enabled({"block_ads": True}, False) is True


def test_the_labels_name_the_rules_that_fired():
    verdict = spam.classify(CASINO, entities=126, kind="document")
    assert verdict.label == " + ".join(verdict.hits)
    assert "博彩" in verdict.label

BETTERFORWARD = (
    "BetterForward: 基于 Telegram 话题的多管理员私聊转发机器人\n\n海量更新了\n\n"
    "• 新增用户来源标签：通过 /start <标签> 或 ?start=<标签> 链接记录，在用户话题置顶资料中显示为 #标签\n"
    "• 人机验证扩展为按钮、数学题、Emoji、自定义问答、贴纸和 TGuard 六种方式\n"
    "• 模板管理支持分页，长详情自动截断预览，长模板列表分条发送\n"
    "https://github.com/SideCloudGroup/BetterForward"
)


def test_a_technical_write_up_that_says_private_chat_is_kept():
    """Regression: "多管理员私聊转发机器人" is a bot's feature, not a sales pitch.

    The word 私聊 used to be worth as much as 资源搜索群, so this post scored 4 on
    two soft words and was dropped from a news route.
    """
    verdict = spam.classify(BETTERFORWARD, entities=26, kind="link")
    assert not verdict.blocked
    assert "引流话术" not in verdict.hits


def test_soft_words_alone_cannot_drop_a_post():
    verdict = spam.classify("有问题可以私聊客服，或者代理部署到自己服务器", entities=0, kind="text")
    assert verdict.score <= 2
    assert not verdict.blocked


def test_a_soft_word_still_counts_next_to_a_real_funnel():
    verdict = spam.classify("加微信私聊，资源搜索群里自己找", kind="text")
    assert verdict.blocked
    assert "引流话术" in verdict.hits
    assert "招揽话术" in verdict.hits


X_MONEY = (
    "#XMoney #实体卡 #美卡 #ApplePay\n\nX Money 实体卡到手，聊聊真实用卡体验。"
    "开卡流程比想象中简单，绑定 Apple Pay 之后线下消费直接走 Visa 通道，"
    "返现按季度结算，境外消费有货币转换费，额度给的比较保守。"
    "年费方面首年免，之后要看消费达标情况，客服说政策还可能调整。"
    "另外这张卡没有实体店取现优惠，ATM 取现手续费偏高，跨境汇款也要走专门通道，"
    "账单日和还款日的设置建议提前规划，避免因为时差导致逾期。"
    "整体适合已经有美卡的人当补充卡，不适合当主卡。"
    "如果只是偶尔海淘，建议先用无年费的卡过渡，等消费稳定之后再考虑升级，"
    "毕竟每一张卡都要占用征信查询次数，开卡前最好把自己的需求列清楚。"
    "想上车的朋友可以先看看条款，别只看返现比例。"
)


def test_a_long_write_up_that_says_board_the_bus_is_kept():
    """Regression: a card review over 200 characters was dropped for saying 上车.

    Soft evidence (funnel words, sales words, an emoji wall) only counts in a short
    message; in a long write-up the same words are ordinary prose.
    """
    assert len(X_MONEY) > spam.AD_LONG_TEXT
    verdict = spam.classify(X_MONEY, entities=20, kind="photo")
    assert not verdict.blocked
    assert verdict.score < spam.AD_SCORE
    assert "表情刷屏" not in verdict.hits


def test_a_short_caption_with_a_tag_list_is_kept():
    """Regression: a 62-character cosplay caption was dropped as an advert."""
    text = "#Natsuko_夏夏子  No.112 绝区零 雷米尔 [89P-157MB] 标签🏷️:#Cosplay #肉臀 #白虎 上车"
    verdict = spam.classify(text, entities=14, kind="photo")
    assert not verdict.blocked


def test_a_long_casino_page_is_still_dropped():
    """Hard evidence is not length-limited: a long advert still goes."""
    text = CASINO + "\n" + "本平台成立于2019年，持牌经营，支持多种充值方式，客服二十四小时在线。" * 12
    assert len(text) > spam.AD_LONG_TEXT
    verdict = spam.classify(text, entities=126, kind="document")
    assert verdict.blocked
    assert "博彩用语" in verdict.hits


SEARCH_GROUP_AD = (
    "✨✨ 本频道专用搜索群  https://t.me/+gW09o9nTB8c1NzBl 搜索群！！！可以加入一下！！"
    " 有想要找的资源都可以进群发送关键词搜索     点我跳转加入搜索群  —————————"
    " 近期网络波动严重，如果看视频经常卡顿的话，给各位推荐一个优质机场，速度挺好的。"
    "有需要的兄弟可以点下方购买。 星轨StarTrail📱针对性的加密隧道路线，全线中转加速。"
    "📱Netflix丨📱Disney丨📱YouTube 4K 秒开，解锁全部流媒体，支持多设备同时在线。"
    "套餐灵活，月付季付年付都可以，注册即送试用流量，不满意随时退款，客服全天在线。"
    "如果你也想稳定看视频，不妨试试这个，点击下方链接购买，记得填写邀请码可以打折。"
)


def test_a_long_search_group_caption_is_dropped():
    """Regression: a 300+ character caption slipped through because funnel words
    only counted in short messages.

    The delivered copy carried 搜索群, 进群 and a t.me/+ invite link; the old rule
    scored it zero because the caption was longer than AD_LONG_TEXT.
    """
    assert len(SEARCH_GROUP_AD) > spam.AD_LONG_TEXT
    verdict = spam.classify(SEARCH_GROUP_AD, kind="photo")
    assert verdict.blocked
    assert "引流话术" in verdict.hits
    assert "频道邀请链接" in verdict.hits


def test_a_tobacco_shop_front_is_dropped():
    text = (
        "免税烟、云霄烟、煊赫门125元一条，一条起发，5年高品质，当天下单物流单号，"
        "口感还原程度高，造用于摆席送礼招待工程婚庆店铺零售，赌场KTV，酒吧，台球厅"
    )
    verdict = spam.classify(text, kind="photo")
    assert verdict.blocked
    assert "售卖话术" in verdict.hits


def test_a_list_of_invite_links_is_dropped():
    text = "淫女集中营：https://t.me/+Me4ZN9dpV502ODY8 肥臀骚妻：https://telegram.me/+SLs-PfgLXg1mZDA0"
    verdict = spam.classify(text, kind="photo")
    assert verdict.blocked
    assert "频道邀请链接" in verdict.hits


def test_one_invite_link_on_its_own_is_not_enough():
    """A channel announcing its own discussion group is not an advert."""
    verdict = spam.classify(
        "这是我们频道的讨论群，平时会在里面聊天和发一些花絮，感兴趣的话可以点下面的链接加入进来 https://t.me/+abcdefghijklmn",
        kind="text",
    )
    assert verdict.score == 3
    assert not verdict.blocked


def test_a_long_write_up_with_one_sales_word_is_kept():
    text = "记录一次海淘经历。" + "转运公司说可以包邮，但实际还是要看重量。" * 20
    assert len(text) > spam.AD_LONG_TEXT
    assert not spam.classify(text, kind="photo").blocked


# The four families the 2026-11-05 production log still delivered. Each one is a
# different failure: a tool advert with no gambling words, a paid group with a
# price, a game landing page, and a search-group funnel.
VPN_AD = (
    "👅👅还在找稳定的加速器？翻墙？梯子?\n\n"
    "Hi快加速器，一键开启全球数字生活\n\n"
    "4K高清解锁 YouTube/Telegram\n跨境电商 直播 游戏 稳定高速\n\n"
    "下载地址：https://cf166.hyljsq.com"
)
PAID_GROUP_AD = (
    "🔥🔥立即开通 · 解锁全部资源🔥🔥\n\n"
    "原价98RMB，活动价18元RMB\n群内资源系列标签归类整齐\nhttps://t.me/example"
)
GAME_AD = (
    "🏴‍☠️《海贼王》成人手游 福利版\n满级VIP 无限元宝 上线送\n"
    "点击下载 安装包 安卓版\nhttps://example.com/game"
)


def test_a_vpn_accelerator_ad_is_dropped():
    verdict = spam.classify(VPN_AD, kind="photo")
    assert verdict.blocked
    assert "加速器广告" in verdict.hits


def test_a_paid_resource_group_ad_is_dropped():
    verdict = spam.classify(PAID_GROUP_AD, kind="text")
    assert verdict.blocked
    assert "付费资源广告" in verdict.hits
    assert "价格促销" in verdict.hits


def test_a_game_landing_page_is_dropped():
    verdict = spam.classify(GAME_AD, kind="photo")
    assert verdict.blocked
    assert "游戏广告" in verdict.hits


def test_a_search_group_funnel_with_one_invite_is_dropped():
    verdict = spam.classify(
        "本频道专用搜索群 https://t.me/+abcdef 搜索群！！！资源搜索群 点我跳转加入搜索群",
        kind="text",
    )
    assert verdict.blocked
    assert "引流话术" in verdict.hits


def test_the_route_threshold_moves_the_cut_off():
    text = "澳门赌场今日新闻：新葡京公布季度业绩 https://www.example.com/news"
    assert spam.threshold({"ad_score": 3}) == 3
    assert spam.threshold({"ad_score": 99}) == spam.AD_SCORE_MAX
    assert spam.threshold({"ad_score": "x"}) == spam.AD_SCORE
    verdict = spam.classify(text, kind="link")
    assert not verdict.blocked_at(4)
    assert verdict.blocked_at(3)


def test_normalize_folds_the_obfuscation_that_defeats_keyword_lists():
    assert spam.normalize("想 赚 钱") == "想赚钱"
    assert spam.normalize("合\u200b约") == "合约"
    assert spam.normalize("①②③") == "123"
    assert spam.classify("想 赚 钱 加 微 信", kind="text").score > 0


LIVE_VPN = (
    "【Hi快VPN 】不限速不限量🚀 流量不限量 | 速度不封顶 | 极致稳定｜便宜实惠！ "
    "【快连模式】-永远快人一步，下载即用。推荐1人送7天免费体验 👇👇👇👇 "
    "👉立即体验 没事多备几个，防止用的时候找不到！"
)


def test_the_vpn_ad_that_slipped_through_r20_is_dropped():
    """Live delivery 6632: VPN + download-now + free trial, no casino words."""
    verdict = spam.classify(LIVE_VPN, kind="photo")
    assert verdict.blocked
    assert "加速器广告" in verdict.hits
    assert "ad.tool" in verdict.rules


# Live paid-group adverts delivered after r21 (route 6, 2026-11-05/06). They sell
# entry to a members-only group; the content words (AV, 偷拍, cos) are ordinary in
# these channels, so the rule keys on the door (会员群/自助入群/购买链接/赞助内容).
PAID_GROUP_LIVE = (
    "本群已与隔壁无码美颜群合作 https://t.me/shaonvliulan 会员群支持定制美颜视频 🫶 加入 防失联聊天群 到11.6晚 上广告联系 @MEIOO1",
    "万水千山总是情，赞助一下行不行🥰 拒绝堆垃圾，部部都是群主原创制作精品😋 👉点击赞助👈限时6️⃣8️⃣解锁全部赞助内容 感谢支持🫡 👉点击查看赞助预览 ✈️联系群主👉@fckkoo65bot",
    "日本AV美颜会员群 [ 群主专属 ]🥲 好消息降价啦,大家都很喜欢看美颜，而因价格太高头痛,所以从即日起开始降价,只限这一段时间哈 原价98 现在只需[ 1️⃣5️⃣ ] 点我立即加入会员群 没进会员群的抓紧啦，过一段时间就恢复原价了,里面有700部+美颜完整版视频,另外再赠送10个学生类,各种类型的资源什么都有。",
    "独家精品女厕偷拍 各种超高颜值小姐姐上厕所尿尿视频 浴室洗澡更衣 酒店偷拍 大学生泄密 情侣自拍 强迷系列 ai短剧 校外高中生 点击下方预览看更多 熙熙总预览1号频道 熙熙总预览2号频道 点击24小时自助会员贩卖机 下单后保存好单号封群包补 稳定购入热门资源更新 到期11.9晚 上广告联系 @MEIO",
    "👑 精品AV无码中文字幕原片群 - 持续更新 ☺️ 没看过瘾？推荐加入会员群哦 潼沐甄选联合色情网，前列腺高潮，童话王国等多位博主联合打造情色盛宴. ⬇️ 自助入群点击 🥳【日本AV高清无码中文字幕】 每日发布精彩AV原片，全部都是高清无码并且带中文字幕的",
    "🥰无码中文字幕会员群 上新🥰🥰 自助入群点击 预览群链接：https://t.me/tmzxwmz 购买链接：https://t.me/pdpang_bot?start=Mud6EBwzwlx1c 🥳 点击此链接自助入会 🥰",
    "🌸欢迎加入预览群 ✨每日更新优质资源 本群为预览群：预览群以内容片段为主，完整内容请加入会员群观看点这里加入会员群",
    "小伙伴们你们好呀 截止目前，频道已经2万多人了感谢大家的订阅，更新到现在也更新了几百个博主的资源 也是听从了建议做了个进阶的会员群，用来购买更多的资源满足大家",
)


def test_live_paid_group_adverts_are_dropped():
    for text in PAID_GROUP_LIVE:
        verdict = spam.classify(text, kind="photo")
        assert verdict.blocked, text
        assert "ad.paid_group" in verdict.rules, text


def test_the_paid_group_rule_can_be_switched_off():
    verdict = spam.classify(PAID_GROUP_LIVE[0], kind="photo")
    assert verdict.blocked
    relaxed = spam.classify(PAID_GROUP_LIVE[0], kind="photo", off=["paid_group"])
    assert not relaxed.blocked
    assert "ad.paid_group" not in relaxed.rules


def test_a_route_can_switch_one_ad_rule_off():
    verdict = spam.classify(LIVE_VPN, kind="photo")
    assert verdict.blocked
    relaxed = spam.classify(LIVE_VPN, kind="photo", off=["tool"])
    assert not relaxed.blocked
    assert "ad.tool" not in relaxed.rules


def test_a_route_can_allow_a_domain():
    text = "1221838.com 8k3194.com hyljsq.com"
    blocked = spam.classify(text, kind="text")
    assert blocked.blocked
    assert "ad.bad_domain" in blocked.rules
    allowed = spam.classify(text, kind="text", allow=["hyljsq.com"])
    assert not allowed.blocked
    assert "ad.bad_domain" not in allowed.rules


def test_a_cross_promotion_fleet_is_dropped():
    text = (
        "| 次元色色◆A0◆精品互推车队 | ●向晚严选【Cosplay涩涩】 "
        "●高清AV精选|母子乱伦|黑丝巨乳|中文字幕 ●猎奇综合资源🔞动漫 "
        "------------------------ ❤点击参与互推 https://t.me/example"
    )
    verdict = spam.classify(text, kind="link")
    assert verdict.blocked
    assert "引流话术" in verdict.hits


def test_a_search_group_pointer_without_media_is_still_an_ad():
    text = "部分资源发不了，大家可以进搜索群自行搜索关键词查看 @jianpiansou"
    verdict = spam.classify(text, kind="text")
    assert verdict.blocked
    assert "引流话术" in verdict.hits
