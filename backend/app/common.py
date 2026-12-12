"""两个本机演示页共用认证和上传逻辑。"""

import atexit

import streamlit as st

from core import config
from core.access import authenticate, read_upload
from generation.rag_service import RagService
from ingestion.ingest_service import KnowledgeBaseService


@st.cache_resource
def get_rag():
    service = RagService()
    atexit.register(service.shutdown)
    return service


@st.cache_resource
def get_knowledge_base():
    return KnowledgeBaseService()


def current_owner():
    owner = authenticate()
    if owner is None:
        token = st.sidebar.text_input("访问令牌", type="password")
        owner = authenticate(token)
        if not owner:
            st.info("请在侧边栏输入有效的访问令牌")
            st.stop()
    if st.session_state.get("owner") != owner:
        for key in ("sid", "pending_delete", "draft", "page"):
            st.session_state.pop(key, None)
        st.session_state.owner = owner
    return owner


def upload_form():
    with st.form("upload", clear_on_submit=True):
        file = st.file_uploader("上传 UTF-8 TXT，最大 20 MB", type=["txt"])
        submit = st.form_submit_button("更新知识库")
    if not submit or not file:
        return
    try:
        text = read_upload(file.name, file.read(config.upload_max_bytes + 1))
    except ValueError as exc:
        st.error(str(exc))
        return
    try:
        with st.spinner("正在更新知识库…"):
            result = get_knowledge_base().upload_by_str(text, file.name)
        st.info(result)
    except Exception:
        st.error("入库未完成，请检查服务后重试")
