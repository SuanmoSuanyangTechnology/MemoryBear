"""Cypher for the fast-write ``:Dialogue`` MERGE.

The API writes the Dialogue through ``DIALOGUE_NODE_SAVE`` and reads the ``prev_*``
columns from that same statement (inside the node write lock). This copy keeps the
statement shape so the fast/normal hand-shake sees a real "state before this
write".

One difference from the API's current statement is deliberate: the returned
identity is ``null`` when the overlap guard skipped every write. The API still
returns ``n.id`` unconditionally, which makes the producer publish an ``UPSERT``
for a node that did not change (the P0-3 defect in the migration checklist). The
writer only enqueues an outbox event when an identity comes back.
"""

from __future__ import annotations

DIALOGUE_NODE_SAVE = """
    UNWIND $dialogues AS dialogue
    MERGE (n:Dialogue {id: dialogue.id})
    SET n.uuid = coalesce(n.uuid, dialogue.id)
    // 握手补写依赖写入前状态 prev_*（新建节点时均为 null）：
    // SET n.uuid 已对节点加写锁；Neo4j read-committed 下读不加锁，prev_* 必须在拿锁之后、
    // 改写 write_mode / emotion 之前读取，才能看到并发对方已提交的状态。
    // 覆盖竞态守卫：只许 normal 覆盖 fast，不许 fast 反向降级 normal。
    // 当已存在节点为 normal 且本次写入为 fast 时跳过内容写入（canWrite=[]），
    // 保留正写的权威版本；其余情况（新建 / normal 覆盖 fast / 同模式重试）照常写入。
    WITH n, dialogue,
         n.write_mode AS prev_write_mode,
         n.emotion AS prev_emotion,
         n.emotion_score AS prev_emotion_score,
         CASE WHEN n.write_mode = 'normal' AND dialogue.write_mode = 'fast'
              THEN [] ELSE [1] END AS canWrite
    // 情绪独立于 canWrite 守卫，emotion / emotion_score 成对写入（入参两者都非空才写）：
    // - canWrite 生效（新建 / normal 覆盖 fast / 同模式重试）：本次带情绪则覆盖；
    // - 迟到 fast（canWrite=[]）：仅在 normal 节点尚无情绪时补写，已有情绪不覆盖；
    // - 本次未带情绪（如正写不算情绪）：不触碰情绪字段，保留原值。
    // writeEmotion 先算出“这一笔是否真的改了情绪”，供返回身份使用。
    WITH n, dialogue, canWrite, prev_write_mode, prev_emotion, prev_emotion_score,
         CASE WHEN dialogue.emotion IS NOT NULL
                   AND dialogue.emotion_score IS NOT NULL
                   AND (size(canWrite) > 0 OR n.emotion IS NULL)
              THEN true ELSE false END AS writeEmotion
    FOREACH (_ IN canWrite |
        SET n.end_user_id = dialogue.end_user_id,
            n.run_id = dialogue.run_id,
            n.ref_id = dialogue.ref_id,
            n.created_at = coalesce(n.created_at, dialogue.created_at),
            n.content = dialogue.content,
            n.name = dialogue.name,
            n.dialog_embedding = dialogue.dialog_embedding,
            n.config_id = dialogue.config_id,
            n.write_mode = coalesce(dialogue.write_mode, 'normal')
    )
    FOREACH (_ IN CASE WHEN writeEmotion THEN [1] ELSE [] END |
        SET n.emotion = dialogue.emotion,
            n.emotion_score = dialogue.emotion_score
    )
    // 已知遗留：id 无内容哈希，同一 conv_id + seq 内容变更后重处理时，prev_emotion 可能属于旧内容。
    // uuid 为 null 表示守卫跳过且未补写情绪：调用方不得发布 outbox 事件。
    // wrote_content 标明本次是否真正写入了正文/向量，迟到 fast 被 normal 挡下时为 false，
    // 告警链路据此区分“本次没有写入向量”和“本次尝试写入但向量缺失”。
    RETURN CASE WHEN size(canWrite) > 0 OR writeEmotion THEN n.id ELSE null END AS uuid,
           size(canWrite) > 0 AS wrote_content,
           prev_write_mode, prev_emotion, prev_emotion_score
"""

__all__ = ["DIALOGUE_NODE_SAVE"]
