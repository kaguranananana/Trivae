"""真实回答质量 Review 使用的共享维度。"""

# 质量轴拆开 retrieval/evidence/claim/readability，避免压成一个没有归因能力的总分。
QUALITY_AXES = (
    "retrieval_recall",
    "evidence_coverage",
    "citation_validity",
    "claim_evidence_entailment",
    "enumeration_completeness",
    "overclaim_unsupported_inference",
    "user_facing_readability",
)
