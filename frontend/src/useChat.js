import { computed, ref, shallowRef } from 'vue';
import { receiveChat, sessionPath } from './api.js';

// 快照仅由单会话详情接口整体替换，生成期间的草稿不写回历史。
export function useChat(api, onCommit) {
  const active = shallowRef(null);
  const question = ref('');
  const error = ref('');
  const loading = ref(false);
  const refreshRequired = ref(false);
  const draft = ref(null);
  // 仅保存当前页面内各会话未发送的输入。null 对应尚未创建的新会话。
  const inputs = new Map();
  let interruptedFirst = null;
  const busy = computed(() => Boolean(draft.value) && !refreshRequired.value);
  const messages = computed(() => {
    const saved = active.value?.messages || [];
    const turn = draft.value;
    if (!turn) return saved;
    if (turn.replaceId) {
      return saved.map(m => m.id === turn.replaceId ? turn.answer : m);
    }
    return [...saved, turn.user, turn.answer];
  });
  let current;
  function cancelRequest() {
    current?.abort();
    current = null;
    loading.value = false;
  }

  function stop() {
    if (!busy.value || loading.value) return;
    cancelRequest();
    if (!draft.value.replaceId) question.value = draft.value.input;
    draft.value = null;
  }

  function enter(metadata, save = true) {
    if (save) {
      stop();
      // 首轮断流的临时 ID 还可能不存在于列表中，草稿仍归新会话。
      const previous = interruptedFirst === null ? active.value?.session_id ?? null : null;
      if (question.value) inputs.set(previous, question.value);
    }
    cancelRequest();
    interruptedFirst = null;
    active.value = metadata;
    draft.value = null;
    refreshRequired.value = false;
    const key = metadata?.session_id ?? null;
    question.value = inputs.get(key) ?? '';
    inputs.delete(key);
    error.value = '';
  }

  function newChat() {
    enter(null);
  }

  function forget(id) {
    inputs.delete(id);
    if (active.value?.session_id === id) enter(null, false);
  }

  function reset() {
    inputs.clear();
    enter(null, false);
  }

  async function readSession(id, signal, trace) {
    loading.value = true;
    try {
      const session = await api.request(sessionPath(id), { signal });
      if (signal.aborted) return;
      if (session.session_id !== id) throw new Error('会话信息不匹配');
      const { messages, ...metadata } = session;
      if (trace?.message_id && trace.revision === session.revision) {
        const message = messages.find(m => m.id === trace.message_id);
        if (message) message.trace = trace;
      }
      if (interruptedFirst !== null) {
        // 只有服务器确认首轮保存后才撤下恢复的原始输入，保留用户后续编辑。
        if (question.value === interruptedFirst && messages[0]?.content === interruptedFirst.trim()) {
          question.value = '';
        }
        interruptedFirst = null;
        error.value = '';
      }
      active.value = session;
      draft.value = null;
      refreshRequired.value = false;
      onCommit(metadata);
    } catch (err) {
      if (signal.aborted || err.name === 'AbortError') return;
      if (interruptedFirst !== null && err.status === 404) {
        interruptedFirst = null;
        active.value = null;
        refreshRequired.value = false;
        error.value = '回答中断，未找到已保存的会话。问题已保留，可以重新发送。';
        return;
      }
      refreshRequired.value = true;
      error.value = (draft.value ? '回答已提交，刷新会话失败。' : '') + err.message;
    } finally {
      if (!signal.aborted) loading.value = false;
    }
  }

  async function select(metadata) {
    enter(metadata);
    current = new AbortController();
    await readSession(metadata.session_id, current.signal);
  }

  async function refresh() {
    if (!active.value || loading.value || busy.value) return;
    cancelRequest();
    current = new AbortController();
    error.value = '';
    await readSession(active.value.session_id, current.signal, draft.value?.answer.trace);
  }

  async function rate(id, rating, note = '') {
    const session = active.value;
    const target = session?.messages?.find(message => message.id === id && message.role === 'assistant');
    if (!target || busy.value || loading.value || refreshRequired.value) {
      throw new Error('请在当前会话加载完成后再反馈');
    }
    const endpoint = sessionPath(session.session_id) + '/messages/' + encodeURIComponent(id) + '/feedback';
    const visible = () => active.value?.session_id === session.session_id && active.value.messages?.includes(target);
    let result;
    try {
      result = await api.request(endpoint, {
        method: 'POST', json: { rating, note: rating ? note.trim() : '', expected_revision: session.revision },
      });
    } catch (err) {
      if (!visible()) return false;
      if (err.status === 409 && !busy.value && !loading.value) {
        refreshRequired.value = true;
        error.value = '会话有更新，请刷新后核对回答并重新提交反馈。';
      }
      throw err;
    }
    // 用户可在等待期间切换会话，或重新生成同一问题。此时不再修改界面快照。
    if (!visible()) return false;
    active.value = {
      ...active.value,
      messages: active.value.messages.map(message => message === target ? { ...message, feedback: result.feedback } : message),
    };
    return true;
  }

  async function send(replaceId = null) {
    if (busy.value || loading.value || refreshRequired.value) return;
    const session = active.value;
    const input = question.value;
    let text = input.trim();
    if (replaceId) {
      const index = session?.messages?.findIndex(m => m.id === replaceId && m.role === 'assistant');
      const previous = session?.messages?.[index - 1];
      if (previous?.role !== 'user') {
        error.value = '找不到该回答对应的问题，请刷新会话';
        return;
      }
      text = previous.content;
    }
    if (!text) return;
    if (!replaceId) question.value = '';
    error.value = '';
    cancelRequest();
    current = new AbortController();
    const { signal } = current;
    let sessionId = session?.session_id || null;
    draft.value = {
      replaceId,
      input,
      user: { id: 'draft-user', role: 'user', content: text },
      answer: { id: 'draft-answer', role: 'assistant', content: '', pending: true },
    };

    try {
      const response = await api.request('/chat', {
        method: 'POST', signal, stream: true,
        json: {
          question: text,
          session_id: sessionId,
          expected_revision: session?.revision,
          regenerate_message_id: replaceId || undefined,
        },
      });
      const answer = draft.value?.answer;
      if (signal.aborted) return;
      for await (const { event, payload } of receiveChat(response)) {
        if (signal.aborted) return;
        if (event === 'session') {
          if (!payload.session_id || (sessionId && payload.session_id !== sessionId)) {
            throw new Error('会话信息不匹配，请刷新后重试');
          }
          sessionId = payload.session_id;
        } else if (event === 'sources') answer.sources = payload;
        else if (event === 'trace') answer.trace = payload;
        else if (event === 'message' || event === 'content') answer.content += payload.content || '';
      }
      if (signal.aborted) return;
      if (!sessionId || !answer.content.trim()) throw new Error('未收到有效回答，请重试');
      if (!session) active.value = { session_id: sessionId, title: text.slice(0, 28) };
      await readSession(sessionId, signal, answer.trace);
    } catch (err) {
      if (signal.aborted) return;
      draft.value = null;
      if (!replaceId) question.value = input;
      if (err.name !== 'AbortError') error.value = err.message;
      const interrupted = err.truncated || err instanceof TypeError || err instanceof SyntaxError;
      if (session && (err.status === 409 || interrupted)) refreshRequired.value = true;
      if (!session && sessionId && interrupted) {
        // 首轮拿到 ID 后断流，核对是否已落库，绝不自动重发 POST。
        interruptedFirst = input;
        active.value = { session_id: sessionId, title: text.slice(0, 28) };
        error.value = '';
        await readSession(sessionId, signal);
      }
    }
  }

  return {
    active, busy, loading, messages, question, error, refreshRequired,
    select, newChat, forget, reset, send, stop, refresh, rate,
  };
}
