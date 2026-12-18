"""Emotion read calculations and daily display formatting; no model execution.

Two surfaces read the same stored leaf codes. The admin surface (``/api``) reports
the hierarchical taxonomy: seven primaries with their twenty-nine children and
``neutral``. The V1 surface (``/v1``) keeps the legacy ten buckets and drops every
leaf the old enum never had, so new leaves never appear in a V1 response or its
denominator. Both projections come from ``redbear_model.emotion`` so the two
readers cannot drift apart.
"""

from __future__ import annotations

import logging
import statistics
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from redbear_model.emotion.contracts import (
    LEAF_NAMES,
    PRIMARY_TO_LEAVES,
    normalize_emotion_leaf,
    primary_display_name,
    primary_of,
    v1_code,
)
from redbear_model.emotion.taxonomy import primary_polarity

from src.common.vocabulary import (
    EMOTION_CODES,
    EMOTION_NAMES_EN,
    EMOTION_NAMES_ZH,
    NEGATIVE_EMOTIONS,
    POSITIVE_EMOTIONS,
    emotion_valence,
    normalize_emotion_type,
)

logger = logging.getLogger(__name__)

Surface = Literal["admin", "v1"]

# Taxonomy declaration order, used as the deterministic tie-break for equal counts.
_PRIMARY_ORDER = {code: index for index, code in enumerate(PRIMARY_TO_LEAVES)}
_V1_ORDER = {code: index for index, code in enumerate(EMOTION_CODES)}
_LEAF_ORDER = {
    leaf: index for index, leaf in enumerate(
        [leaf for leaves in PRIMARY_TO_LEAVES.values() for leaf in leaves]
    )
}
_CENT = Decimal("0.01")


def _percent_half_up(numerator: int, denominator: int) -> float:
    """Percentage rounded half-up to two decimals; a zero denominator gives 0.0."""
    if denominator <= 0:
        return 0.0
    value = Decimal(numerator) * 100 / Decimal(denominator)
    return float(value.quantize(_CENT, rounding=ROUND_HALF_UP))


def _project(value: object, surface: Surface) -> str | None:
    """Stored value to the code this surface reports; ``None`` means unrecognized."""
    if surface == "admin":
        return primary_of(value)
    return v1_code(value)


def _keyword_projection(value: object, surface: Surface) -> str | None:
    """Keyword rows keep the leaf on the admin surface and the bucket on V1."""
    if surface == "admin":
        return normalize_emotion_leaf(value)
    return v1_code(value)


def _project_polarity(value: object, surface: Surface) -> str | None:
    """Polarity of a stored value in this surface's own vocabulary."""
    if surface == "admin":
        return primary_polarity(value)
    code = normalize_emotion_type(value)
    return emotion_valence(code) if code is not None else None


class EmotionCalculations:
    TOO_FEW_THRESHOLD = 5
    EMOTION_DISPLAY_NAMES = {"zh": dict(EMOTION_NAMES_ZH), "en": dict(EMOTION_NAMES_EN)}
    POSITIVE_EMOTIONS = POSITIVE_EMOTIONS
    NEGATIVE_EMOTIONS = NEGATIVE_EMOTIONS

    def __init__(self, repository) -> None:
        self.emotion_repo = repository

    async def get_emotion_tags(
        self,
        end_user_id: str,
        emotion_type: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int = 10,
        language: str = "zh",
    ) -> dict[str, Any]:
        """V1 情绪标签统计：沿用旧十类、平铺 tags。"""
        try:
            logger.info(
                "获取情绪标签统计 user=%s type=%s start=%s end=%s limit=%s language=%s",
                end_user_id,
                emotion_type,
                start_date,
                end_date,
                limit,
                language,
            )
            rows = await self.emotion_repo.get_emotion_tags(
                end_user_id=end_user_id,
                emotion_type=emotion_type,
                start_date=start_date,
                end_date=end_date,
            )
            buckets: dict[str, dict[str, float]] = {
                code: {"count": 0, "intensity_sum": 0.0, "intensity_count": 0}
                for code in EMOTION_CODES
            }
            for row in rows:
                code = normalize_emotion_type(row.get("emotion_type"))
                if code is None:
                    continue
                bucket = buckets[code]
                bucket["count"] += row.get("count") or 0
                bucket["intensity_sum"] += row.get("intensity_sum") or 0.0
                bucket["intensity_count"] += row.get("intensity_count") or 0
            total_count = sum(bucket["count"] for bucket in buckets.values())
            selected_codes = set(
                sorted(EMOTION_CODES, key=lambda c: buckets[c]["count"], reverse=True)[
                    : max(limit, 0)
                ]
            )
            complete_tags = []
            for code in (c for c in EMOTION_CODES if c in selected_codes):
                bucket = buckets[code]
                count = bucket["count"]
                intensity_count = bucket["intensity_count"]
                complete_tags.append(
                    {
                        "emotion_type": code,
                        "count": count,
                        "percentage": round(count / total_count * 100, 2)
                        if total_count > 0
                        else 0.0,
                        "avg_intensity": round(bucket["intensity_sum"] / intensity_count, 3)
                        if intensity_count > 0
                        else 0.0,
                    }
                )
            response = {
                "tags": complete_tags,
                "total_count": total_count,
                "time_range": self._time_range(start_date, end_date),
            }
            logger.info(
                f"情绪标签统计完成: total_count={total_count}, tags_count={len(complete_tags)}"
            )
            return response
        except Exception as e:
            logger.error(f"获取情绪标签统计失败: {str(e)}", exc_info=True)
            raise

    async def get_emotion_tags_admin(
        self,
        end_user_id: str,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int | None = None,
        language: str = "zh",
    ) -> dict[str, Any]:
        """管理端情绪分布：一级分组 + 二级明细，各自按自己的分母算占比（附录 D.1）。

        ``total_count`` 是展示截取前的已分类记忆条数，含客观中性；空值、未知编码按
        未识别排除在分母外。一级占比 = count / total_count，二级占比 =
        children[].count / 所属一级 count，四舍五入两位小数，分母为 0 时 0.0。
        一级和二级均保留计数为 0 的情绪。``limit`` 只截一级分组。
        """
        rows = await self.emotion_repo.get_emotion_tags(
            end_user_id=end_user_id,
            emotion_type=None,
            start_date=start_date,
            end_date=end_date,
        )
        counts: dict[str, int] = {}
        for row in rows:
            leaf = normalize_emotion_leaf(row.get("emotion_type"))
            if leaf is None:
                continue
            counts[leaf] = counts.get(leaf, 0) + int(row.get("count") or 0)
        total_count = sum(counts.values())
        groups = []
        for primary, leaves in PRIMARY_TO_LEAVES.items():
            children = [
                {
                    "emotion_type": leaf,
                    "display_name": self._leaf_name(leaf, language),
                    "count": counts.get(leaf, 0),
                }
                for leaf in leaves
            ]
            children.sort(key=lambda item: (-item["count"], _LEAF_ORDER[item["emotion_type"]]))
            group_count = sum(item["count"] for item in children)
            for child in children:
                child["percentage"] = _percent_half_up(child["count"], group_count)
            groups.append(
                {
                    "emotion_type": primary,
                    "display_name": self._primary_name(primary, language),
                    "count": group_count,
                    "percentage": _percent_half_up(group_count, total_count),
                    # ``neutral`` keeps an empty list: its only leaf is the primary.
                    "children": [] if primary == "neutral" else children,
                }
            )
        groups.sort(key=lambda item: (-item["count"], _PRIMARY_ORDER[item["emotion_type"]]))
        if limit is not None:
            groups = groups[: max(limit, 0)]
        return {
            "total_count": total_count,
            "time_range": self._time_range(start_date, end_date),
            "tags": groups,
        }

    @staticmethod
    def _time_range(start_date: str | None, end_date: str | None) -> dict[str, str] | None:
        time_range = {}
        if start_date:
            time_range["start_date"] = start_date
        if end_date:
            time_range["end_date"] = end_date
        return time_range or None

    @staticmethod
    def _primary_name(primary: str, language: str) -> str:
        # Accepts a leaf as well: a leaf resolves through its primary.
        return primary_display_name(primary, language) or primary

    @staticmethod
    def _leaf_name(leaf: str, language: str) -> str:
        names = LEAF_NAMES[leaf]
        return names[1] if language == "en" else names[0]

    async def get_emotion_wordcloud(
        self,
        end_user_id: str,
        emotion_type: str | None = None,
        limit: int = 50,
        surface: Surface = "v1",
    ) -> dict[str, Any]:
        """获取情绪词云数据。

        归一化后再合并同类关键词：同一关键词在旧别名、一级展开或多条原始编码下
        出现的频次相加，强度按频次加权。V1 只保留能映射到旧十类的记录，新增叶子
        既不展示也不计入。
        """
        try:
            logger.info(
                "获取情绪词云数据 user=%s type=%s limit=%s surface=%s",
                end_user_id,
                emotion_type,
                limit,
                surface,
            )
            rows = await self.emotion_repo.get_emotion_wordcloud(
                end_user_id=end_user_id, emotion_type=emotion_type
            )
            merged: dict[tuple[str, str], dict[str, float]] = {}
            for row in rows:
                code = _keyword_projection(row.get("emotion_type"), surface)
                keyword = row.get("keyword")
                if code is None or not keyword:
                    continue
                frequency = int(row.get("frequency") or 0)
                bucket = merged.setdefault((keyword, code), {"frequency": 0, "intensity": 0.0})
                bucket["frequency"] += frequency
                bucket["intensity"] += float(row.get("avg_intensity") or 0) * frequency
            keywords = [
                {
                    "keyword": keyword,
                    "frequency": int(bucket["frequency"]),
                    "emotion_type": code,
                    "avg_intensity": round(bucket["intensity"] / bucket["frequency"], 3)
                    if bucket["frequency"]
                    else 0.0,
                }
                for (keyword, code), bucket in merged.items()
            ]
            keywords.sort(
                key=lambda item: (-item["frequency"], item["keyword"], item["emotion_type"])
            )
            keywords = keywords[: max(limit, 0)]
            response = {"keywords": keywords, "total_keywords": len(keywords)}
            logger.info(f"情绪词云数据获取完成: total_keywords={len(keywords)}")
            return response
        except Exception as e:
            logger.error(f"获取情绪词云数据失败: {str(e)}", exc_info=True)
            raise

    def _calculate_positivity_rate(
        self, emotions: list[dict[str, Any]], surface: Surface = "v1"
    ) -> dict[str, Any]:
        """计算积极率：分母只算能识别出效价的记录，未识别不进任何一边。"""
        polarities = [_project_polarity(e.get("emotion_type"), surface) for e in emotions]
        positive_count = sum(1 for polarity in polarities if polarity == "positive")
        negative_count = sum(1 for polarity in polarities if polarity == "negative")
        neutral_count = sum(1 for polarity in polarities if polarity == "neutral")
        total_non_neutral = positive_count + negative_count
        if total_non_neutral > 0:
            score = positive_count / total_non_neutral * 100
        elif neutral_count > 0:
            score = 50.0
        else:
            score = None
        score_display = f"{score:.2f}" if score is not None else "N/A"
        logger.debug(
            "积极率计算 positive=%s negative=%s neutral=%s score=%s",
            positive_count,
            negative_count,
            neutral_count,
            score_display,
        )
        return {
            "score": round(score, 2) if score is not None else None,
            "positive_count": positive_count,
            "negative_count": negative_count,
            "neutral_count": neutral_count,
        }

    def _calculate_stability(self, emotions: list[dict[str, Any]]) -> dict[str, Any]:
        """计算稳定性"""
        intensities = [
            e.get("emotion_intensity", 0.0)
            for e in emotions
            if e.get("emotion_intensity") is not None
        ]
        if len(intensities) >= 2:
            std_deviation = statistics.stdev(intensities)
        elif len(intensities) == 1:
            std_deviation = 0.0
        else:
            std_deviation = 0.0
        score = (1 - min(std_deviation, 1.0)) * 100
        logger.debug(
            "稳定性计算 intensities_count=%s std_deviation=%.3f score=%.2f",
            len(intensities),
            std_deviation,
            score,
        )
        return {"score": round(score, 2), "std_deviation": round(std_deviation, 3)}

    def _calculate_resilience(
        self, emotions: list[dict[str, Any]], surface: Surface = "v1"
    ) -> dict[str, Any]:
        """计算恢复力：负向记录紧跟一条正向记录即视为一次恢复。"""
        recovery_count = 0
        negative_count = 0
        polarities = [_project_polarity(e.get("emotion_type"), surface) for e in emotions]
        for i, polarity in enumerate(polarities):
            if polarity != "negative":
                continue
            negative_count += 1
            if i + 1 < len(polarities) and polarities[i + 1] == "positive":
                recovery_count += 1
        if negative_count > 0:
            recovery_rate = recovery_count / negative_count
            score = recovery_rate * 100
        else:
            recovery_rate = 1.0
            score = 100.0
        logger.debug(
            "恢复力计算 negative_count=%s recovery_count=%s score=%.2f",
            negative_count,
            recovery_count,
            score,
        )
        return {"score": round(score, 2), "recovery_rate": round(recovery_rate, 3)}

    async def calculate_emotion_health_index(
        self, end_user_id: str, time_range: str = "30d", surface: Surface = "v1"
    ) -> dict[str, Any]:
        """计算情绪健康指数。

        公式不变：积极率 0.4 + 稳定性 0.3 + 恢复力 0.3。管理端按一级情绪及其
        分类字典声明的极性分类，V1 沿用旧十类的正负集合；未识别记录两种口径都不参与。
        """
        try:
            logger.info(
                "计算情绪健康指数 user=%s time_range=%s surface=%s",
                end_user_id,
                time_range,
                surface,
            )
            emotions = []
            for window in dict.fromkeys((time_range, "90d")):
                rows = await self.emotion_repo.get_emotions_in_range(
                    end_user_id=end_user_id, time_range=window
                )
                emotions = [row for row in rows if _project(row.get("emotion_type"), surface)]
                if emotions:
                    time_range = window
                    break
            if not emotions:
                logger.warning(f"用户 {end_user_id} 在时间范围 {time_range} 内没有情绪数据")
                return {
                    "health_score": None,
                    "level": "无数据",
                    "dimensions": {
                        "positivity_rate": {
                            "score": None,
                            "positive_count": 0,
                            "negative_count": 0,
                            "neutral_count": 0,
                        },
                        "stability": {"score": None, "std_deviation": 0.0},
                        "resilience": {"score": None, "recovery_rate": 0.0},
                    },
                    "emotion_distribution": {},
                    "time_range": time_range,
                }
            positivity_rate = self._calculate_positivity_rate(emotions, surface)
            stability = self._calculate_stability(emotions)
            resilience = self._calculate_resilience(emotions, surface)
            positivity_score = (
                positivity_rate["score"] if positivity_rate["score"] is not None else 0.0
            )
            health_score = (
                positivity_score * 0.4 + stability["score"] * 0.3 + resilience["score"] * 0.3
            )
            if health_score >= 80:
                level = "优秀"
            elif health_score >= 60:
                level = "良好"
            elif health_score >= 40:
                level = "一般"
            else:
                level = "较差"
            # Distribution keys follow the surface: seven primaries for admin, the
            # legacy ten buckets for V1. Unrecognized values are counted in neither.
            distribution_codes = (
                tuple(PRIMARY_TO_LEAVES) if surface == "admin" else EMOTION_CODES
            )
            projected = [_project(e.get("emotion_type"), surface) for e in emotions]
            emotion_distribution = {
                code: sum(1 for value in projected if value == code)
                for code in distribution_codes
            }
            response = {
                "health_score": round(health_score, 2),
                "level": level,
                "dimensions": {
                    "positivity_rate": positivity_rate,
                    "stability": stability,
                    "resilience": resilience,
                },
                "emotion_distribution": emotion_distribution,
                "time_range": time_range,
            }
            logger.info(f"情绪健康指数计算完成: score={health_score:.2f}, level={level}")
            return response
        except Exception as e:
            logger.error(f"计算情绪健康指数失败: {str(e)}", exc_info=True)
            raise

    def _format_daily_row(
        self,
        row: dict[str, Any],
        language: str,
        include_summary: bool = False,
        surface: Surface = "v1",
    ) -> dict[str, Any]:
        """将聚合行 {stat_date, dialogue_count, emotions} 格式化为接口 item。

        ``dialogue_count`` 保持当日全部 Dialogue 条数；占比以当日已分类 Dialogue
        为分母，未识别不进入分布。
        """
        merged: dict[str, int] = {}
        order = _PRIMARY_ORDER if surface == "admin" else _V1_ORDER
        for item in row.get("emotions") or []:
            code = _project(item.get("type"), surface)
            if code is None:
                continue
            merged[code] = merged.get(code, 0) + int(item.get("count", 0))
        classified = sum(merged.values())
        emotions = [
            {
                "type": code,
                "display_name": self._display_name(code, language, surface),
                "count": count,
                "percentage": self._daily_percentage(count, classified, surface),
            }
            for code, count in sorted(
                merged.items(), key=lambda item: (-item[1], order[item[0]])
            )
        ]
        result = {
            "date": row["stat_date"].isoformat(),
            "dialogue_count": row["dialogue_count"],
            "emotions": emotions,
        }
        if include_summary:
            result["summary"] = self._build_daily_summary(row, surface)
        return result

    @staticmethod
    def _daily_percentage(count: int, classified: int, surface: Surface) -> float:
        """Admin rows follow Appendix D.1 half-up rounding; V1 keeps its existing rule."""
        if surface == "admin":
            return _percent_half_up(count, classified)
        return round(count / classified * 100, 2) if classified > 0 else 0.0

    def _build_daily_summary(self, row: dict[str, Any], surface: Surface = "v1") -> str:
        """日级结论文案（时间轴每个活跃日一条）。

        Names come from the projected codes, so an admin summary never prints a
        leaf where the rest of the page shows a primary, and V1 never prints a
        leaf the legacy enum does not have.
        """
        counts: dict[str, int] = {}
        order = _PRIMARY_ORDER if surface == "admin" else _V1_ORDER
        for item in row.get("emotions") or []:
            code = _project(item.get("type"), surface)
            if code is None:
                continue
            counts[code] = counts.get(code, 0) + int(item.get("count", 0))
        names = [
            self._display_name(code, "zh", surface)
            for code in sorted(counts, key=lambda code: (-counts[code], order[code]))
        ]
        if not names:
            return "当日情绪数据缺失，暂无法判断情绪结构"
        classified = sum(counts.values())
        if classified < self.TOO_FEW_THRESHOLD:
            return f"样本仅 {classified} 条，暂不足以判断稳定的情绪结构"
        if len(names) == 1:
            return f"情绪类型较为单一，以{names[0]}为主"
        if len(names) == 2:
            return f"以{names[0]}和{names[1]}为主"
        if len(names) == 3:
            return f"以{names[0]}、{names[1]}和{names[2]}为主"
        return f"情绪类型较分散，以{names[0]}、{names[1]}和{names[2]}为主"

    def _build_summary(
        self, rows: list[dict[str, Any]], surface: Surface = "v1"
    ) -> dict[str, Any]:
        """头部统计：最近 N 个活跃日口径（dialogue_count 总和、情绪种类并集）"""
        dialogue_count = sum(r["dialogue_count"] for r in rows)
        emotion_types = set()
        for r in rows:
            for item in r.get("emotions") or []:
                code = _project(item.get("type"), surface)
                if code:
                    emotion_types.add(code)
        return {"dialogue_count": dialogue_count, "emotion_type_count": len(emotion_types)}

    def _build_conclusion(
        self,
        prev_day: dict[str, Any],
        latest_day: dict[str, Any],
        language: str,
        surface: Surface = "v1",
    ) -> dict[str, Any]:
        """核心结论（仅 normal 模式调用：两天均 ≥ 阈值）"""
        prev_top = self._dominant_emotion(prev_day, surface)
        latest_top = self._dominant_emotion(latest_day, surface)
        if prev_top and latest_top and (prev_top != latest_top):
            from_name = self._display_name(prev_top, "zh", surface)
            to_name = self._display_name(latest_top, "zh", surface)
            suffix = self._shift_valence_suffix(prev_top, latest_top, surface)
            return {
                "type": "dominant_shift",
                "title": "主导情绪迁移",
                "message": f"从{from_name}主导转向{to_name}主导{suffix}",
                "from_emotion": prev_top,
                "to_emotion": latest_top,
            }
        top3_ratio = self._combined_top3_ratio(prev_day, latest_day, surface)
        if top3_ratio is not None:
            if top3_ratio >= 0.7:
                return {
                    "type": "concentrated",
                    "title": "情绪集中",
                    "message": (
                        f"最近两个活跃日 TOP3 情绪占比达 {round(top3_ratio * 100, 2)}%，"
                        "情绪结构较为集中"
                    ),
                }
            if top3_ratio < 0.4:
                return {
                    "type": "scattered",
                    "title": "情绪分散",
                    "message": (
                        f"最近两个活跃日 TOP3 情绪占比仅 {round(top3_ratio * 100, 2)}%，"
                        "情绪结构较为分散"
                    ),
                }
        dominant_name = self._display_name(latest_top, "zh", surface) if latest_top else ""
        return {
            "type": "stable",
            "title": "情绪稳定",
            "message": f"连续两个活跃日均以{dominant_name}为主导，情绪状态保持稳定",
        }

    @staticmethod
    def _dominant_emotion(row: dict[str, Any], surface: Surface = "v1") -> str | None:
        """取主导情绪 type（按投影后的条数降序，并列取分类字典顺序前者）"""
        counts: dict[str, int] = {}
        order = _PRIMARY_ORDER if surface == "admin" else _V1_ORDER
        for item in row.get("emotions") or []:
            code = _project(item.get("type"), surface)
            if code is None:
                continue
            counts[code] = counts.get(code, 0) + int(item.get("count", 0))
        if not counts:
            return None
        return min(counts, key=lambda code: (-counts[code], order[code]))

    @staticmethod
    def _combined_top3_ratio(
        prev_day: dict[str, Any], latest_day: dict[str, Any], surface: Surface = "v1"
    ) -> float | None:
        """两天合并后的 TOP3 情绪占比（0~1），无数据返回 None"""
        merged: dict[str, int] = {}
        for row in (prev_day, latest_day):
            for item in row.get("emotions") or []:
                code = _project(item.get("type"), surface)
                if code:
                    merged[code] = merged.get(code, 0) + int(item.get("count", 0))
        total = sum(merged.values())
        if total <= 0:
            return None
        top3 = sorted(merged.values(), reverse=True)[:3]
        return sum(top3) / total

    @classmethod
    def _shift_valence_suffix(
        cls, from_emotion: str, to_emotion: str, surface: Surface = "v1"
    ) -> str:
        """迁移文案的情绪效价后缀"""
        to_polarity = _project_polarity(to_emotion, surface)
        from_polarity = _project_polarity(from_emotion, surface)
        if to_polarity == "positive" and from_polarity != "positive":
            return "，情绪状态明显改善"
        if to_polarity == "negative" and from_polarity != "negative":
            return "，情绪状态有所回落"
        return ""

    @classmethod
    def get_display_name(cls, emotion_type: str | None, language: str) -> str:
        """V1 情绪枚举 → 指定语言的展示名（未知类型回退英文枚举本身）"""
        if not emotion_type:
            return ""
        names = cls.EMOTION_DISPLAY_NAMES.get(language) or cls.EMOTION_DISPLAY_NAMES["zh"]
        return names.get(emotion_type, emotion_type)

    @classmethod
    def _display_name(cls, code: str, language: str, surface: Surface) -> str:
        """本口径下的展示名：管理端取一级名称，V1 沿用旧十类名称。"""
        if surface == "admin":
            return cls._primary_name(code, language)
        return cls.get_display_name(code, language)


__all__ = ["EmotionCalculations", "Surface"]
