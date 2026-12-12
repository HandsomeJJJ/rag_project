"""独立演示入口。复用后端服务和会话存储，不依赖 FastAPI 进程。"""

import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.common import current_owner, get_rag, upload_form
from memory import history_store as store

st.set_page_config(page_title="智能法律问答系统", page_icon="⚖️", layout="centered")
owner = current_owner()
state = st.session_state
PAGE_SIZE = 20


def select_session(sid=None):
    state.sid = sid or f"chat_{uuid4().hex[:12]}"
    state.pop("pending_delete", None)
    state.pop("draft", None)


def display_sources(sources):
    if not sources:
        return
    for issue in sources.get("warnings", []):
        st.warning(issue)
    if sources.get("cited"):
        with st.expander("引用条文"):
            for ref in sources["cited"]:
                st.write(f"《{ref['law_name']}》{ref['article']} · {ref['source']}")
                st.text(ref.get("text") or ref["preview"])
                st.caption(
                    " · ".join(
                        filter(
                            None, (ref.get("status"), ref.get("revision_date"), ref.get("source"))
                        )
                    )
                )
                if ref.get("source_url"):
                    st.link_button("查看来源", ref["source_url"])
    for ref in sources.get("unresolved", []):
        st.caption(f"待核实 · {ref['law_name']}{ref['article']} · {ref['reason']}")


with st.sidebar:
    st.title("⚖️ 智能法律问答")
    st.button("＋ 新建会话", on_click=select_session, use_container_width=True)
    search = st.text_input("搜索会话", on_change=lambda: state.update(page=0))
    page = state.get("page", 0)
    rows = store.list_sessions(owner=owner, q=search, limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE)
    if not rows and page:
        state.page = page - 1
        st.rerun()
    if "sid" not in state:
        select_session(rows[0]["session_id"] if rows else None)
    for row in rows[:PAGE_SIZE]:
        sid = row["session_id"]
        left, pin, remove = st.columns([6, 1, 1])
        left.button(
            row["title"],
            key="open" + sid,
            type="primary" if state.sid == sid else "secondary",
            on_click=select_session,
            args=(sid,),
            use_container_width=True,
        )
        if pin.button("★" if row["pinned"] else "☆", key="pin" + sid, help="切换置顶"):
            store.update_session(sid, owner=owner, pinned=not row["pinned"])
            st.rerun()
        if remove.button("×", key="delete" + sid, help="删除会话"):
            state.pending_delete = sid
        if state.get("pending_delete") == sid:
            st.warning("确定删除这个会话及全部消息？")
            yes, no = st.columns(2)
            if yes.button("确定删除", key="confirm" + sid):
                store.delete_history(sid, owner=owner)
                state.pop("pending_delete", None)
                if state.sid == sid:
                    select_session()
                st.rerun()
            if no.button("取消", key="cancel" + sid):
                state.pop("pending_delete", None)
                st.rerun()
    prev, nxt = st.columns(2)
    if prev.button("上一页", disabled=not page):
        state.page = page - 1
        st.rerun()
    if nxt.button("下一页", disabled=len(rows) <= PAGE_SIZE):
        state.page = page + 1
        st.rerun()
    if owner == "local":
        with st.expander("更新知识库"):
            upload_form()

session = store.get_session(state.sid, owner=owner)
if session:
    for item in session["messages"]:
        with st.chat_message(item["role"]):
            st.markdown(item["content"])
            display_sources(item.get("sources"))
else:
    with st.chat_message("assistant"):
        st.write("你好，我是法律问答助手，有什么可以帮助你？")

prompt = st.chat_input("请输入你的问题", max_chars=20000)
if prompt and prompt.strip():
    with st.chat_message("user"):
        st.write(prompt)
    with st.chat_message("assistant"):
        try:
            with closing(get_rag().stream_sync(prompt.strip(), state.sid, owner=owner)) as stream:
                st.write_stream(stream)
        except store.Conflict:
            st.warning("会话已发生变化，请刷新后重试。")
        except Exception:
            st.error("回答未完成，请刷新后重试。")
        else:
            st.rerun()
