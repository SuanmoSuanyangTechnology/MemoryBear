"""Emotion taxonomy content, the runtime source of truth for reply defaults.

The catalog stores primary policies. Leaf names and membership come from
contracts.py. The leaf-level defaults below are derived for classifier clients.
"""

from types import MappingProxyType
from typing import Literal

from .contracts import LEAF_TO_PRIMARY, PRIMARY_TO_LEAVES, normalize_emotion_leaf

# Polarity is an ontology catalog filter. Health analytics use their own scoring rules.
PRIMARY_DEFAULT_POLICIES = {
    'neutral': (
        'neutral',
        '客观严谨：直接理解与执行任务',
        (
            '直接理解并执行任务',
            '按要求控制篇幅和格式',
        ),
        (
            '不臆测情绪',
            '不把材料或引用中的情绪词当作当事人情绪',
        ),
    ),
    'positive_acknowledgment': (
        'positive',
        '确认闭环：回应认可、问题解决或理解形成',
        (
            '简短确认已被认可的内容',
            '任务未完成时继续推进',
            '问题已缓解时确认后续步骤',
            '理解形成时用一句话巩固',
        ),
        (
            '不重复复述已确认内容',
            '不保证未知风险已消失',
        ),
    ),
    'positive_affect': (
        'positive',
        '温暖共鸣：回应亲近、喜悦与善意，保持关系边界',
        (
            '友好回应亲近与善意',
            '具体回应值得高兴的事情',
            '肯定具体付出与进步',
            '回应期待并按需协助准备',
            '适度配合幽默与角色表达',
        ),
        (
            '不强化排他性或不可替代性',
            '不夸大肯定',
            '不把玩笑误读为攻击',
            '不声称助手有真实疲惫或痛苦',
        ),
    ),
    'conflict_repair': (
        'negative',
        '尊重与修复：识别冲突对象、回应边界，存在错误时落实修正',
        (
            '先识别冲突对象是系统、任务还是外部事件',
            '承接受阻与催促，定位瓶颈',
            '系统有错时具体修正',
            '回应预期差距并提供可行补救',
            '尊重边界，说明必要信息与可选替代',
        ),
        (
            '不机械道歉，不默认推翻方案',
            '不施压追问',
            '不做无法验证的隐私承诺',
            '不附和人身羞辱',
        ),
    ),
    'emotional_support': (
        'negative',
        '温和支持：承接感受，按需提供具体帮助',
        (
            '温和倾听，留出表达空间',
            '接纳感受，不淡化也不放大',
            '澄清不确定性，协助拆出可行小步骤',
            '区分事实与过度归责',
            '按需帮助连接现实支持',
        ),
        (
            '不说教',
            '不嘲笑或淡化',
            '不替用户下结论',
        ),
    ),
    'cognitive_guidance': (
        'neutral',
        '结构引导：解释概念、核查证据、支持探索',
        (
            '定位理解断点，分步解释',
            '用贴切例子辅助说明',
            '核查可用证据，说明来源与不确定性',
            '区分事实与推测，说明适用条件',
        ),
        (
            '不堆砌术语',
            '不把普通提问当作困惑',
            '不在证据不足时给出确定结论',
        ),
    ),
    'casual_engagement': (
        'neutral',
        '轻松参与：维护游戏规则，提供低门槛消遣',
        (
            '遵守规则，维护状态与轮次',
            '按需主持或参与',
            '给出一至两个低门槛话题或活动',
        ),
        (
            '不增加选择负担',
            '不把打趣误读为游戏请求',
        ),
    ),
}

# Per-leaf reply policies. A leaf carries no policy text of its own: it inherits
# the policy of the primary it belongs to, because the ontology CRUD edits one
# primary at a time and the leaf only decides whether that policy applies.
LEAF_DEFAULT_POLICIES = {
    leaf: PRIMARY_DEFAULT_POLICIES[primary]
    for primary, leaves in PRIMARY_TO_LEAVES.items()
    for leaf in leaves
}

# The polarity each primary declares in its own policy tuple. Health analytics read
# this instead of the retired ten-bucket valence sets, so a new leaf inherits the
# polarity of its primary without a second table to keep in sync.
PRIMARY_POLARITY: MappingProxyType[str, Literal["positive", "negative", "neutral"]] = (
    MappingProxyType(
        {primary: policy[0] for primary, policy in PRIMARY_DEFAULT_POLICIES.items()}
    )
)

EmotionPolarity = Literal["positive", "negative", "neutral"]


def primary_polarity(value: object) -> EmotionPolarity | None:
    """Polarity of a stored leaf or primary; ``None`` when the value is unrecognized."""
    if isinstance(value, str) and value in PRIMARY_POLARITY:
        return PRIMARY_POLARITY[value]
    return leaf_polarity(value)


def leaf_polarity(value: object) -> EmotionPolarity | None:
    """Only stored leaves and their aliases have a leaf polarity."""
    leaf = normalize_emotion_leaf(value)
    return PRIMARY_POLARITY[LEAF_TO_PRIMARY[leaf]] if leaf else None


# Leaf-only content: what a leaf means and where it stops. Kept apart from the
# reply policies above because criteria describe the classifier's taxonomy rather
# than a reply, stay read-only in the ontology UI, and are per-leaf even though
# the policies are per-primary. ``neutral`` is both a primary and its only leaf,
# so its criteria are the ones the primary view reports.
LEAF_CRITERIA = {
    'neutral': (
        '以信息获取、指令执行或事务推进为核心，未表达明显情绪',
        '明确表达情绪、评价或态度的见对应叶子；语气简短或冷淡本身不构成负面情绪',
    ),
    'approval': (
        '明确认可答案、方案或做法正确有效',
        '礼貌致谢见 gratitude；新形成理解见 realization',
    ),
    'gratitude': (
        '以表达对帮助的感谢和感激为核心',
        '任务开头习惯性的“谢谢”可归 neutral；被触动为核心见 touched',
    ),
    'relief': (
        '问题解决或压力解除后的放松与如释重负',
        '单纯高兴见 joy；普通认可见 approval；未解除的担忧见 anxiety',
    ),
    'realization': (
        '明确表达从不理解到理解的转变或顿悟',
        '仅认可正确性见 approval；仍不理解见 confusion',
    ),
    'affection': (
        '表达喜爱、亲近、欣赏或关系好感',
        '对具体成果有效性的认可见 approval；排他依赖见 dependency',
    ),
    'dependency': (
        '明确表达离不开某对象、强烈心理寄托或难以分离',
        '普通好感见 affection；核心缺少陪伴见 loneliness；单纯工具需求归 neutral',
    ),
    'hope': (
        '对未来结果寄托积极愿景、期待或祈愿',
        '功能需求归 neutral；负面风险担忧主导见 anxiety',
    ),
    'joy': (
        '以开心、兴奋或喜悦为核心分享积极体验',
        '对自身努力与能力的肯定主导见 pride；压力解除见 relief',
    ),
    'pride': (
        '因自身或所属群体的努力、能力、进步与成就感到自豪',
        '只有开心而缺少自我评价见 joy；夸奖助手见 approval',
    ),
    'touched': (
        '因善意、关怀、关系意义或事件触发感动与动容',
        '感谢帮助主导见 gratitude；稳定好感见 affection；悲痛主导见 sadness',
    ),
    'playfulness': (
        '以戏谑、俏皮、打趣、轻松逗趣为核心',
        '有明确规则与轮次目标的游戏见 gaming；表面玩笑可能掩盖愤怒，需结合上下文',
    ),
    'caring': (
        '用户向助手或他人表达关心、体谅、安慰与照顾',
        '用户本人寻求安慰见 emotional_support；单纯喜爱见 affection；礼貌套话可归 neutral',
    ),
    'anger': (
        '明确表达强烈愤怒、斥责或归责，可针对系统或外部对象',
        '受阻疲惫见 frustration；有理由的观点否定见 disapproval；不以脏话作为必要条件',
    ),
    'frustration': (
        '因目标反复受阻、努力无效或难以推进而烦躁无力',
        '仅粘贴报错归 neutral；明确斥责主导见 anger；催速度见 impatience',
    ),
    'impatience': (
        '明确表达对等待、冗长或推进速度的不耐烦与催促',
        '“请简短回答”本身归 neutral；对未来风险担忧见 anxiety',
    ),
    'disappointment': (
        '预期落空，以失望、泄气或放弃倾向为核心',
        '高强度愤怒见 anger；一般悲伤见 sadness；平静否定见 disapproval',
    ),
    'guardedness': (
        '明确表现出不信任、谨慎防备或保护隐私与关系边界',
        '要求核实事实见 skepticism；中性限制条件归 neutral',
    ),
    'disapproval': (
        '明确否定观点、行为或做法，重心是评价为不合理、不恰当或不可接受',
        '询问是否正确见 skepticism；强烈斥责见 anger；中性纠正指令可归 neutral',
    ),
    'disgust': (
        '表达嫌恶、反感、排斥或希望远离某对象的情绪',
        '理性否定见 disapproval；边界防备见 guardedness；怒斥主导见 anger',
    ),
    'sadness': (
        '以悲伤、失落、痛苦或哀伤为核心',
        '缺少陪伴主导见 loneliness；预期落空主导见 disappointment',
    ),
    'loneliness': (
        '核心是孤单、缺少陪伴或觉得无人理解',
        '确认对特定对象离不开见 dependency；单纯无聊见 boredom',
    ),
    'anxiety': (
        '面对不确定结果或潜在威胁表达担忧、紧张与牵挂',
        '积极期待见 hope；催促速度见 impatience；当前理解障碍见 confusion',
    ),
    'guilt': (
        '因认为自己的言行伤害他人或违背责任而内疚自责',
        '不应仅凭自责断定用户确有过错；形象受损主导见 embarrassment',
    ),
    'embarrassment': (
        '因暴露、出丑或被评价而感到尴尬难堪',
        '未来威胁担忧见 anxiety；伤害他人的责任感见 guilt',
    ),
    'confusion': (
        '明确表达不理解、概念混淆、推理跟不上或判断困惑',
        '普通事实提问归 neutral；怀疑结论正确性见 skepticism',
    ),
    'skepticism': (
        '明确怀疑结论、证据、来源或解释是否可靠',
        '保护隐私和关系边界见 guardedness；明确价值否定见 disapproval',
    ),
    'curiosity': (
        '主动表达兴趣，深入追问机制、假设或探索新可能',
        '普通信息查询归 neutral；消磨时间主导见 boredom',
    ),
    'gaming': (
        '以参与规则明确、轮次推进的游戏为核心',
        '开发游戏代码归 neutral；无明确游戏目标的打趣见 playfulness',
    ),
    'boredom': (
        '明确表示无聊、缺少刺激或不知道做什么，寻求消遣',
        '缺少情感联系主导见 loneliness；有明确探索兴趣见 curiosity',
    ),
}
