"""混合召回效果预览脚本。

运行：
    .\\.venv\\Scripts\\python.exe test/preview_hybrid_recall.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import config
from generation.rag_service import RagService

if __name__ == "__main__":
    query = "抢劫和盗窃有什么区别"
    rag = RagService()
    try:
        docs, metrics = rag.hybrid_retriever.retrieve_with_metrics(query)
        print("=== 本次检索 ===", metrics)
    finally:
        rag.shutdown()

    print("=== hybrid config ===")
    print(
        {
            "vector_k": config.hybrid_vector_k,
            "bm25_k": config.hybrid_bm25_k,
            "final_k": config.hybrid_final_k,
            "rrf_k": config.hybrid_rrf_k,
        }
    )
    print("=== query ===")
    print(query)
    print("=== docs ===", len(docs))

    for i, doc in enumerate(docs, start=1):
        meta = doc.metadata or {}
        print(
            f"\n[{i}] source={meta.get('source', '')} chapter={meta.get('chapter', '')} article={meta.get('article_no', '')}"
        )
        print(doc.page_content[:220].replace("\n", " "))
