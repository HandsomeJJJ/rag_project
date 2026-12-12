import { ref } from 'vue';

export const sessionPath = (id) => '/sessions/' + encodeURIComponent(id);

function abort() {
  throw new DOMException('请求已取消', 'AbortError');
}

export function createApi({ base = import.meta.env?.VITE_API_BASE_URL || '/api', fetcher = fetch } = {}) {
  const status = ref('connecting');
  const canUpload = ref(false);
  // 令牌只留在当前页面内存里。重新连接后丢弃上一身份的所有迟到响应。
  let token = '';
  let identity = 0;
  function connect(value = '') {
    identity++;
    canUpload.value = false;
    token = value.trim();
    status.value = 'connecting';
  }

  async function request(path, { json, stream, ...options } = {}) {
    const owner = identity;
    const headers = new Headers();
    if (token) {
      try {
        headers.set('Authorization', 'Bearer ' + token);
      } catch {
        status.value = 'unauthorized';
        throw new Error('令牌格式无效，请检查是否包含多余字符');
      }
    }
    if (json !== undefined) {
      headers.set('Content-Type', 'application/json');
      options.body = JSON.stringify(json);
    }
    const checkCurrent = () => {
      if (owner !== identity || options.signal?.aborted) abort();
    };
    let response;
    try {
      response = await fetcher(base.replace(/\/$/, '') + path, {
        ...options, headers, cache: 'no-store',
      });
    } catch (err) {
      checkCurrent();
      if (err.name === 'AbortError') throw err;
      status.value = 'offline';
      throw new Error('无法连接服务，请检查网络和后端地址');
    }
    checkCurrent();
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      checkCurrent();
      const code = response.status;
      if (code === 401) {
        canUpload.value = false;
        status.value = 'unauthorized';
      }
      else if (status.value === 'connecting' || code === 502 || code === 503) status.value = 'offline';
      const detail = typeof body.detail === 'string' && body.detail;
      const message = code === 401 ? '需要有效的访问令牌，请点击右上角设置' :
        detail || (code === 413 ? '文件超过大小上限' : '请求失败 (' + code + ')');
      throw Object.assign(new Error(message), { status: code });
    }

    const result = stream || response.status === 204 ? response : await response.json().catch(() => {
      checkCurrent();
      status.value = 'offline';
      throw new Error('接口未返回有效数据，请检查 API 代理或地址');
    });
    checkCurrent();
    if (path.split('?')[0] === '/sessions') {
      canUpload.value = response.headers.get('X-Can-Upload') === '1';
    }
    status.value = 'connected';
    return result;
  }

  return { status, canUpload, connect, request };
}

// SSE 事件和 UTF-8 字符均可能跨任意网络块，只有 done 才表示服务端已完成提交。
export async function* receiveChat(response) {
  if (!response.body) throw new Error('服务未返回数据流');
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let pending = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) throw Object.assign(new Error('回答流意外中断，请刷新会话确认保存状态'), { truncated: true });
      pending += decoder.decode(value, { stream: true });
      const blocks = pending.split(/\r?\n\r?\n/);
      pending = blocks.pop();
      for (const block of blocks) {
        const event = block.match(/^event: *(.*)$/m)?.[1] || 'message';
        const data = Array.from(block.matchAll(/^data: ?(.*)$/gm), m => m[1]).join('\n');
        if (event === 'done') return;
        if (!data) continue;
        const payload = JSON.parse(data);
        if (event === 'error') {
          throw Object.assign(new Error(payload.detail || '回答生成失败'), { status: payload.status });
        }
        yield { event, payload };
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}
