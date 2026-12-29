import uuid
from typing import Optional, List, Tuple

from sqlalchemy.orm import Session

from app.core.error_codes import BizCode
from app.core.exceptions import BusinessException
from app.core.logging_config import get_business_logger
from app.core.models.embedding import RedBearEmbeddings
from app.integrations.model.invoke_backend import RemoteInvokeRef
from app.models.annotation_model import AppAnnotation, AppAnnotationSetting
from app.repositories.annotation_repository import AnnotationRepository
from app.schemas import annotation_schema

logger = get_business_logger()


class AnnotationService:
    """标注服务"""

    def __init__(self, db: Session):
        self.db = db
        self.repo = AnnotationRepository(db)

    # ==================== Annotation CRUD ====================

    def create_annotation(self, app_id: uuid.UUID, workspace_id: uuid.UUID, created_by: uuid.UUID,
                         question: str, answer: str, embedding: Optional[List[float]] = None) -> AppAnnotation:
        """创建标注"""
        return self.repo.create(app_id, workspace_id, created_by, question, answer, embedding)

    def get_annotation(self, app_id: uuid.UUID, annotation_id: uuid.UUID) -> Optional[AppAnnotation]:
        """获取标注详情"""
        return self.repo.get_by_id(app_id, annotation_id)

    def list_annotations(self, app_id: uuid.UUID, search: Optional[str] = None,
                        page: int = 1, pagesize: int = 20) -> Tuple[List[AppAnnotation], int]:
        """获取标注列表"""
        return self.repo.list_by_app(app_id, search, page, pagesize)

    def update_annotation(self, app_id: uuid.UUID, annotation_id: uuid.UUID, question: Optional[str] = None,
                         answer: Optional[str] = None, embedding: Optional[List[float]] = None) -> Optional[AppAnnotation]:
        """更新标注"""
        return self.repo.update(app_id, annotation_id, question, answer, embedding)

    def delete_annotation(self, app_id: uuid.UUID, annotation_id: uuid.UUID) -> bool:
        """删除标注"""
        return self.repo.delete(app_id, annotation_id)

    def batch_import(self, app_id: uuid.UUID, workspace_id: uuid.UUID, created_by: uuid.UUID,
                     items: List[dict]) -> dict:
        """批量导入标注"""
        return {"count": self.repo.batch_create(app_id, workspace_id, created_by, items)}

    def delete_all(self, app_id: uuid.UUID) -> dict:
        """删除应用的所有标注"""
        return {"count": self.repo.delete_all_by_app(app_id)}

    def export_all(self, app_id: uuid.UUID) -> List[AppAnnotation]:
        """导出应用的所有活跃标注"""
        return self.repo.get_all_active_by_app(app_id)

    # ==================== Hit Log ====================

    def list_hit_logs(self, app_id: uuid.UUID, annotation_id: uuid.UUID,
                      page: int = 1, pagesize: int = 20) -> Tuple[list, int]:
        return self.repo.list_hit_logs_by_annotation(app_id, annotation_id, page, pagesize)

    # ==================== Annotation Setting ====================

    def get_setting(self, app_id: uuid.UUID) -> Optional[AppAnnotationSetting]:
        """获取标注设置"""
        return self.repo.get_setting_by_app(app_id)

    def update_setting(self, app_id: uuid.UUID, workspace_id: uuid.UUID,
                      similarity_threshold: Optional[float] = None,
                      model_config_id: Optional[uuid.UUID] = None,
                      enabled: Optional[int] = None) -> AppAnnotationSetting:
        """更新标注设置"""
        return self.repo.create_or_update_setting(app_id, workspace_id, similarity_threshold, model_config_id, enabled)

    # ==================== Embedding & Similarity ====================

    @staticmethod
    def generate_embedding(text: str, embedding_ref: RemoteInvokeRef) -> List[float]:
        """生成文本的Embedding向量（远端模式：凭据解密与选路在模型服务）"""
        try:
            embedder = RedBearEmbeddings.for_invoke(embedding_ref)
            return embedder.embed_query(text)
        except Exception as e:
            logger.error(f"生成Embedding失败: {e}")
            raise BusinessException(f"生成Embedding失败: {str(e)}", BizCode.EMBEDDING_ERROR)

    @staticmethod
    def cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
        """计算两个向量的余弦相似度，返回值在 [-1, 1] 范围内"""
        import math
        if not vec_a or not vec_b:
            return 0.0
        dot_product = sum(a * b for a, b in zip(vec_a, vec_b))
        magnitude_a = math.sqrt(sum(a * a for a in vec_a))
        magnitude_b = math.sqrt(sum(b * b for b in vec_b))
        if magnitude_a == 0 or magnitude_b == 0:
            return 0.0
        similarity = dot_product / (magnitude_a * magnitude_b)
        return max(-1.0, min(1.0, similarity))

    @staticmethod
    def record_hit(
        db: Session,
        *,
        app_id: uuid.UUID,
        annotation_id: uuid.UUID,
        query: str,
        similarity: float,
        source: str,
    ) -> dict | None:
        """Commit the counter and log together only for a still-active match."""
        repo = AnnotationRepository(db)
        match = repo.increment_hit_count(app_id, annotation_id)
        if match is None:
            return None
        matched_question, answer = match
        repo.create_hit_log(
            annotation_id=annotation_id,
            app_id=app_id,
            query=query,
            matched_question=matched_question,
            answer=answer,
            similarity=similarity,
            source=source,
        )
        return {
            "annotation_id": str(annotation_id),
            "question": matched_question,
            "answer": answer,
            "similarity": similarity,
        }

    def find_best_match(self, query: str, annotations: List[AppAnnotation],
                       threshold: float = 0.85, embedding_ref: Optional[RemoteInvokeRef] = None,
                       app_id: Optional[uuid.UUID] = None,
                       source: str = "") -> Optional[dict]:
        """
        查找最佳匹配的标注

        Args:
            query: 用户查询
            annotations: 标注列表
            threshold: 相似度阈值
            embedding_ref: Embedding模型非解密引用
            app_id: 应用ID
            source: 来源（用于记录命中来源）

        Returns:
            最佳匹配的标注信息，如果没有匹配的则返回None
        """
        if not annotations:
            return None

        if not embedding_ref:
            return None

        try:
            # 生成查询的Embedding
            query_embedding = self.generate_embedding(query, embedding_ref)

            best_match = None
            best_similarity = 0.0

            for annotation in annotations:
                if not annotation.embedding:
                    continue

                similarity = self.cosine_similarity(query_embedding, annotation.embedding)

                if similarity > best_similarity:
                    best_similarity = similarity
                    best_match = annotation

            if best_match and best_similarity >= threshold:
                return self.record_hit(
                    self.db,
                    app_id=app_id or best_match.app_id,
                    annotation_id=best_match.id,
                    query=query,
                    similarity=best_similarity,
                    source=source,
                )

            return None

        except Exception as e:
            logger.error(f"标注匹配失败: {e}")
            return None

    @staticmethod
    def find_context_candidates(query: str, annotations: List[AppAnnotation],
                                embedding_ref: Optional[RemoteInvokeRef] = None,
                                threshold: float = 0.6, top_k: int = 3) -> List[dict]:
        """查找可作为外部上下文的标注，不记录直接命中。"""
        if not annotations or not embedding_ref or top_k <= 0:
            return []
        try:
            query_embedding = AnnotationService.generate_embedding(query, embedding_ref)
            candidates = []
            for annotation in annotations:
                if not annotation.embedding:
                    continue
                similarity = AnnotationService.cosine_similarity(query_embedding, annotation.embedding)
                if similarity >= threshold:
                    candidates.append({
                        "annotation_id": str(annotation.id),
                        "question": annotation.question,
                        "answer": annotation.answer,
                        "similarity": similarity,
                        "created_at": annotation.created_at.isoformat() if annotation.created_at else None,
                        "updated_at": annotation.updated_at.isoformat() if annotation.updated_at else None,
                    })
            candidates.sort(key=lambda item: item["similarity"], reverse=True)
            return candidates[:top_k]
        except Exception as e:
            logger.error(f"标注上下文候选查询失败: {e}")
            return []
