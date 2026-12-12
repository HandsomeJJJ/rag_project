import assert from 'node:assert/strict';
import test from 'node:test';
import { ref } from 'vue';
import { createApi, receiveChat } from '../src/api.js';
import { useChat } from '../src/useChat.js';
import { useSessions } from '../src/useSessions.js';

const apiWith = fetcher => createApi({ fetcher });
const event = (name, data) => (name ? 'event: ' + name + '\n' : '') + 'data: ' + JSON.stringify(data) + '\n\n';
const end = 'event: done\ndata: [DONE]\n\n';
const row = id => ({ session_id: id, revision: 1, title: id, pinned: false, updated_at: '2026-12-12T10:00:00Z' });
const turn = i => [
  { id: 'u' + i, role: 'user', content: 'Q' + i },
  { id: 'a' + i, role: 'assistant', content: 'A' + i, sources: { cited: [{ article: 'S' + i }] } },
];
const history = (id, ...numbers) => ({
  ...row(id), revision: numbers.at(-1), messages: numbers.flatMap(turn),
});
const success = (id, i) => new Response(event('session', { session_id: id })
  + event('', { content: 'A' + i }) + event('sources', { cited: [{ article: 'S' + i }] })
  + event('trace', { revision: i, message_id: 'a' + i, latency_ms: 100 }) + end);
function deferred() {
  let resolve;
  const promise = new Promise(r => { resolve = r; });
  return { promise, resolve };
}
function setup(fetcher) {
  const metadata = [];
  const chat = useChat(apiWith(fetcher), row => metadata.push(row));
  return { chat, metadata };
}

test('UTF-8 字符和 CRLF 事件跨网络块仍可完整读取', async () => {
  const bytes = new TextEncoder().encode((event('', { content: '法条' }) + end).replaceAll('\n', '\r\n'));
  const body = new ReadableStream({ start(controller) {
    bytes.forEach(byte => controller.enqueue(Uint8Array.of(byte)));
    controller.close();
  } });
  const events = [];
  for await (const item of receiveChat(new Response(body))) events.push(item);
  assert.deepEqual(events, [{ event: 'message', payload: { content: '法条' } }]);
});

test('第 4 轮后单独刷新目标会话，只使用服务器持久化的引用与稳定 ID', async () => {
  let n = 0;
  const { chat, metadata } = setup((url, opts) => {
    if (url === '/api/chat') {
      assert.deepEqual(JSON.parse(opts.body), { session_id: 'chat_1', question: 'Q4', expected_revision: 3 });
      return success('chat_1', 4);
    }
    assert.equal(url, '/api/sessions/chat_1');
    return Response.json(n++ === 0 ? history('chat_1',1,2,3) : history('chat_1',2,3,4));
  });
  await chat.select(row('chat_1'));
  chat.question.value = 'Q4';
  await chat.send();
  const answers = chat.messages.value.filter(m => m.role === 'assistant');
  assert.deepEqual(answers.map(m => [m.id,m.sources.cited[0].article]), [['a2','S2'],['a3','S3'],['a4','S4']]);
  assert.equal(answers[2].trace.latency_ms, 100);
  assert.equal(answers[0].trace, undefined);
  assert.ok(metadata.every(m => !('messages' in m)));
});

test('切换会话后忽略前一个会话的迟到详情和引用', async () => {
  const arrived = deferred();
  const reply = deferred();
  const { chat, metadata } = setup(url => {
    if (url.endsWith('/chat')) return success('chat_A', 1);
    if (url.endsWith('/chat_A')) {
      arrived.resolve();
      return reply.promise;
    }
    return Response.json(history('chat_B', 7));
  });
  chat.question.value = 'Q1';
  const first = chat.send();
  await arrived.promise;
  await chat.select(row('chat_B'));
  reply.resolve(Response.json(history('chat_A', 1)));
  await first;
  assert.equal(chat.active.value.session_id, 'chat_B');
  assert.deepEqual(chat.messages.value, turn(7));
  assert.equal(chat.busy.value, false);
  assert.equal(metadata.length, 1);
});

test('中止重新生成时恢复旧答、引用和输入，后续生成仍能成功', async () => {
  let generation = 0;
  const { chat } = setup((url, opts) => {
    if (!url.endsWith('/chat')) return Response.json(history('chat_1',1));
    assert.deepEqual(JSON.parse(opts.body), {
      question: 'Q1', session_id: 'chat_1', regenerate_message_id: 'a1', expected_revision: 1,
    });
    if (generation++) return success('chat_1', 1);
    return new Response(new ReadableStream({ start(ctrl) {
      ctrl.enqueue(new TextEncoder().encode(event('', { content: '中途' })));
      opts.signal.addEventListener('abort', () => ctrl.error(new DOMException('aborted','AbortError')));
    } }));
  });
  await chat.select(row('chat_1'));
  chat.question.value = '草稿';
  const pending = chat.send('a1');
  await new Promise(r => setImmediate(r));
  assert.equal(chat.messages.value[1].content, '中途');
  assert.equal(chat.messages.value[1].sources, undefined);
  chat.stop();
  await pending;
  assert.deepEqual(chat.messages.value, turn(1));
  assert.equal(chat.question.value, '草稿');
  await chat.send('a1');
  assert.equal(chat.messages.value[1].trace.latency_ms, 100);
});

test('异常断流、错误事件或空答案都不能替换已经保存的答案', async () => {
  for (const body of [event('',{content:'部分'}),event('error',{detail:'错误'}),end]) {
    const { chat } = setup(url => url.endsWith('/chat') ? new Response(body) : Response.json(history('chat_1',1)));
    await chat.select(row('chat_1'));
    await chat.send('a1');
    assert.deepEqual(chat.messages.value, turn(1));
    assert.ok(chat.error.value);
  }
});

test('401 撤回临时问答并保留输入，切换令牌后所有请求统一鉴权', async () => {
  const headers = [];
  const api = apiWith((url, opts) => {
    const auth = opts.headers.get('Authorization');
    headers.push(auth);
    return auth ? Response.json({}) : Response.json({}, { status: 401 });
  });
  const chat = useChat(api, () => {});
  chat.question.value = '待重试';
  await chat.send();
  assert.equal(api.status.value, 'unauthorized');
  assert.equal(chat.question.value, '待重试');
  assert.deepEqual(chat.messages.value, []);
  api.connect('token');
  await api.request('/sessions');
  await api.request('/upload', { method: 'POST', body: new FormData() });
  assert.deepEqual(headers, [null,'Bearer token','Bearer token']);
  assert.equal(api.status.value, 'connected');
});

test('切换令牌后废弃未完成的上一个用户响应', async () => {
  const later = deferred();
  const api = apiWith(() => later.promise);
  api.connect('first');
  const pending = api.request('/sessions');
  api.connect('second');
  later.resolve(Response.json([row('chat_old')]));
  await assert.rejects(pending, { name: 'AbortError' });
  assert.equal(api.status.value, 'connecting');
});

test('会话列表返回上传权限，切换身份后立即清除', async () => {
  const api = apiWith((url, {headers}) => Response.json([], {
    headers: { 'X-Can-Upload': headers.get('Authorization') === 'Bearer admin' ? '1' : '0' },
  }));
  api.connect('admin');
  await api.request('/sessions?limit=30');
  assert.equal(api.canUpload.value, true);
  api.connect('reader');
  assert.equal(api.canUpload.value, false);
  await api.request('/sessions');
  assert.equal(api.canUpload.value, false);
});

test('已提交但详情加载失败时阻止重复提交，刷新后读取服务端快照', async () => {
  let count = 0;
  const { chat } = setup(url => {
    if (url.endsWith('/chat')) return success('chat_new', 1);
    return ++count === 1 ? new Response('', { status: 503 }) : Response.json(history('chat_new', 1));
  });
  chat.question.value = 'Q1';
  await chat.send();
  assert.equal(chat.refreshRequired.value, true);
  assert.equal(chat.messages.value[1].content, 'A1');
  await chat.refresh();
  assert.equal(chat.refreshRequired.value, false);
  assert.equal(chat.messages.value[1].id, 'a1');
});

test('会话版本冲突后保留输入，必须先刷新才能重新提交', async () => {
  const { chat } = setup(url => url.endsWith('/chat')
    ? Response.json({detail:'请刷新会话'}, { status:409 }) : Response.json(history('chat_1',1)));
  await chat.select(row('chat_1'));
  chat.question.value = '新问题';
  await chat.send();
  assert.equal(chat.refreshRequired.value, true);
  await chat.refresh();
  assert.equal(chat.refreshRequired.value, false);
  assert.equal(chat.question.value, '新问题');
});

test('会话按标题分页搜索，置顶和去重保持正确', async () => {
  const offsets = [];
  const api = apiWith(url => {
    const q = new URL(url,'http://localhost').searchParams;
    assert.equal(q.get('q'),'问题');
    offsets.push(q.get('offset'));
    return Response.json(offsets.length === 1 ? Array.from({ length:30 },(_,i) => row('问题'+i))
      : [row('问题29'), row('问题30')]);
  });
  const list = useSessions(api,ref(''));
  list.search.value = '问题';
  await list.load();
  assert.equal(list.hasMore.value,true);
  await list.load(true);
  assert.equal(list.sessions.value.length,31);
  assert.deepEqual(offsets,['0','30']);
  assert.equal(list.hasMore.value,false);
  list.update({...row('问题30'),pinned:true});
  assert.equal(list.sessions.value[0].session_id,'问题30');
});

test('SSE 中途会话版本冲突也要求刷新，避免覆盖目标', async () => {
  const { chat } = setup(url => url.endsWith('/chat')
    ? new Response(event('', {content: '草稿'}) + event('error', {status: 409, detail: '冲突'}))
    : Response.json(history('chat_1', 1)));
  await chat.select(row('chat_1'));
  await chat.send('a1');
  assert.equal(chat.refreshRequired.value, true);
  assert.equal(chat.error.value, '冲突');
  assert.deepEqual(chat.messages.value, turn(1));
});

test('代理返回静态页面时明确提示连接错误，允许重新连接', async () => {
  const api = apiWith(() => new Response('<html></html>'));
  await assert.rejects(api.request('/sessions'), /API 代理/);
  assert.equal(api.status.value, 'offline');
});

test('令牌含换行时提示重新输入，不把令牌写进错误信息', async () => {
  const api = apiWith(() => { throw new Error('unexpected request'); });
  api.connect('not-a-token\nno-header');
  await assert.rejects(api.request('/sessions'), /令牌格式无效/);
  assert.equal(api.status.value, 'unauthorized');
});
