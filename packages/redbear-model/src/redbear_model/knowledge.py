"""知识库选择、保存和解析共用的模型用途约束。"""

from .contracts import Modality, ModelProfile, ModelProvider, ModelType

KNOWLEDGE_MODEL_FIELDS = {
    "llm_id": "llm",
    "embedding_id": "embedding",
    "reranker_id": "rerank",
    "image2text_id": "vision",
    "audio2text_id": "asr",
    "video2text_id": "video",
}

_REQUIREMENTS = {
    "llm": (ModelType.LLM, Modality.TEXT),
    "embedding": (ModelType.EMBEDDING, Modality.TEXT),
    "rerank": (ModelType.RERANK, Modality.TEXT),
    "vision": (ModelType.LLM, Modality.IMAGE),
    "asr": (ModelType.ASR, Modality.AUDIO),
    "video": (ModelType.LLM, Modality.VIDEO),
}


def matches_knowledge_model_field(
    field_name: str, profile: ModelProfile, provider: ModelProvider | str,
) -> bool:
    slot = KNOWLEDGE_MODEL_FIELDS[field_name]
    model_type, modality = _REQUIREMENTS[slot]
    if profile.type != model_type or modality not in profile.input_modalities:
        return False
    if slot in {"asr", "video"} and provider != ModelProvider.DASHSCOPE:
        return False
    return Modality.TEXT in profile.output_modalities
