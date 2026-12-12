import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.common import current_owner, upload_form

st.set_page_config(page_title="知识库更新服务", page_icon="📚")
st.title("知识库更新服务")
if current_owner() == "local":
    upload_form()
else:
    st.info("仅管理员可更新共享知识库")
