import assert from 'node:assert/strict';
import test from 'node:test';
import { createApi } from '../src/api.js';
import { useChat } from '../src/useChat.js';

const session = id => ({
  session_id: id,
  title: id,
  revision: 1,
  messages: [
    { id: 'u', role: 'user', content: '问题' },
    { id: 'a', role: 'assistant', content: '完整回答', sources: { cited: ['原引用'] } },
  ],
});
const first = 'event: session\ndata: {"session_id":"chat_A"}\n\ndata: {"content":"部分"}\n\n';
const setup = (post, lookup = id => Response.json(session(id))) => useChat(createApi({
  fetcher: (url, options) => url.endsWith('/chat') ? post(options) : lookup(url.split('/').at(-1)),
}), () => {});
const open = (chat, id) => chat.select({ session_id: id, title: id });

test('切换会话分别恢复输入，发送成功清掉对应草稿', async () => {
  const chat = setup(() => new Response(first + 'event: done\ndata: [DONE]\n\n'));
  chat.question.value = '未发新问题';
  await open(chat, 'chat_A');
  assert.equal(chat.question.value, '');
  chat.question.value = '  多行\n提问  ';
  await open(chat, 'chat_B');
  chat.question.value = '另一会话';
  await open(chat, 'chat_A');
  assert.equal(chat.question.value, '  多行\n提问  ');
  await chat.send();
  chat.newChat();
  assert.equal(chat.question.value, '未发新问题');
  await open(chat, 'chat_A');
  assert.equal(chat.question.value, '');
  await open(chat, 'chat_B');
  assert.equal(chat.question.value, '另一会话');
});

test('删除会话或切换身份不留下对应草稿', async () => {
  const chat = setup();
  chat.question.value = '新会话';
  await open(chat, 'chat_A');
  chat.question.value = 'A 输入';
  await open(chat, 'chat_B');
  chat.question.value = 'B 输入';
  chat.forget('chat_A');
  assert.equal(chat.question.value, 'B 输入');
  chat.forget('chat_B');
  assert.equal(chat.active.value, null);
  assert.equal(chat.question.value, '新会话');
  await open(chat, 'chat_A');
  assert.equal(chat.question.value, '');
  chat.question.value = '隐私内容';
  await open(chat, 'chat_B');
  assert.equal(chat.question.value, '');
  chat.question.value = '当前身份';
  chat.reset();
  assert.equal(chat.question.value, '');
  await open(chat, 'chat_A');
  assert.equal(chat.question.value, '');
  await open(chat, 'chat_B');
  assert.equal(chat.question.value, '');
});

test('切走时中止普通提问、首轮提问或重生成，迟到回答不能覆盖输入和引用', async () => {
  for (const mode of ['new', 'append', 'replace']) {
    let finish;
    const chat = setup(() => new Promise(resolve => { finish = resolve; }));
    if (mode !== 'new') await open(chat, 'chat_A');
    chat.question.value = '  待提交原文\n';
    const pending = chat.send(mode === 'replace' ? 'a' : null);
    await open(chat, 'chat_B');
    chat.question.value = 'B 的草稿';
    finish(new Response(first + 'event: done\ndata: [DONE]\n\n'));
    await pending;
    assert.equal(chat.question.value, 'B 的草稿');
    if (mode === 'new') chat.newChat();
    else await open(chat, 'chat_A');
    assert.equal(chat.question.value, '  待提交原文\n');
    assert.deepEqual(chat.messages.value, mode === 'new' ? [] : session('chat_A').messages);
  }
});

test('首轮断流后只查询一次保存结果，已保存时不遗留重复输入', async () => {
  for (const stored of [true, false]) {
    const calls = [];
    const chat = setup(() => {
      calls.push('POST');
      return new Response(first);
    }, id => {
      calls.push('GET ' + id);
      return stored ? Response.json(session(id)) : Response.json({}, { status: 404 });
    });
    chat.question.value = ' 问题 ';
    await chat.send();
    assert.deepEqual(calls, ['POST', 'GET chat_A']);
    assert.equal(chat.question.value, stored ? '' : ' 问题 ');
    assert.equal(chat.active.value?.session_id, stored ? 'chat_A' : undefined);
    assert.equal(chat.refreshRequired.value, false);
    assert.deepEqual(chat.messages.value, stored ? session('chat_A').messages : []);
    if (!stored) assert.match(chat.error.value, /已保留/);
  }
});

test('断流核对失败时阻止误重发，手动刷新后保留改写过的输入', async () => {
  let reads = 0;
  let posts = 0;
  const chat = setup(() => {
    posts++;
    return new Response(first);
  }, id => reads++ ? Response.json(session(id)) : Response.json({}, { status: 503 }));
  chat.question.value = '问题';
  await chat.send();
  assert.equal(chat.refreshRequired.value, true);
  chat.question.value = '改过的问题';
  await chat.send();
  assert.equal(posts, 1);
  await chat.refresh();
  assert.equal(chat.refreshRequired.value, false);
  assert.equal(chat.question.value, '改过的问题');
  assert.equal(chat.messages.value[1].content, '完整回答');
});
