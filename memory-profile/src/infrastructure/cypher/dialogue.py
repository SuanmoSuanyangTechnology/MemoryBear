"""Queries centered on dialogue records."""

# 回填对话情绪：查询指定用户在 [$start_dt, $end_dt) 时间范围内带情绪标签且已记录创建时间的 Dialogue
# 。
DIALOGUE_EMOTION_BACKFILL_QUERY = """
            MATCH (d:Dialogue)
            WHERE d.end_user_id = $end_user_id
              AND d.id IS NOT NULL AND d.emotion IS NOT NULL AND d.created_at IS NOT NULL
              AND d.created_at >= $start_dt AND d.created_at < $end_dt
            RETURN d.id AS id, d.created_at AS created_at, d.emotion AS emotion
            """
