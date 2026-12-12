import assert from 'node:assert/strict';
import test from 'node:test';
import {
  articleQuestion, resolveCitation, sourceLinks, useLibrary, webUrl,
} from '../src/library.js';
import { transcript } from '../src/export.js';
import { useChat } from '../src/useChat.js';

const law = {
  law_name: '劳动法', source: '法律 A&B.txt', version: 'hash', article_count: 107,
  status: '时效待核实', revision_date: '2018-12-29',
};
const item = {
  law_name: law.law_name, source: law.source, version: law.version, article: '第十条', text: '第十条 原文',
};
const params = path => new URL(path, 'http://localhost').searchParams;
const message = { role: 'assistant', id: 'a1', content: '回答' };
const history = id => ({
  title: '测试', session_id: id, revision: 3, messages: [{ role: 'user', id: 'u1', content: '问题' }, { ...message }],
});

test('法条库支持跨法规搜索、打开具体文件版本、翻页并补全来源信息', async () => {
  const requests = [];
  const library = useLibrary({ request: async path => {
    requests.push(path);
    return path === '/library' ? { laws: [law] } : { total: 107, items: [item] };
  } });
  await library.load();
  assert.equal(library.catalog.value, true);
  assert.equal(requests.length, 1);
  library.filter('《劳动法》第10条 ');
  await library.load();
  assert.equal(params(requests[1]).get('q'), '《劳动法》第10条');
  assert.equal(params(requests[1]).has('source'), false);
  assert.equal(library.rows.value[0].revision_date, law.revision_date);
  await library.browse(law);
  assert.equal(library.query.value, '');
  await library.load(20);
  assert.deepEqual(Object.fromEntries(params(requests.at(-1))), {
    source: law.source, version: law.version, offset: '20', limit: '20', q: '',
  });
  await library.browse(null);
  assert.equal(library.catalog.value, true);
  assert.equal(library.rows.value.length, 0);
});

test('清空搜索和关闭法条库会丢弃之前的迟到结果', async () => {
  let resolve;
  const library = useLibrary({ request: path => path === '/library'
    ? { laws: [law] } : new Promise(r => { resolve = r; }) });
  await library.load();
  for (const action of [() => library.filter(''), () => library.cancel()]) {
    library.filter('工资');
    const pending = library.load();
    await action();
    resolve({ total: 1, items: [item] });
    await pending;
    assert.deepEqual(library.rows.value, []);
    assert.equal(library.loading.value, false);
  }
});

test('历史引用优先使用当时的原文，缺少正文时只按原版本核查', async () => {
  const api = { request: path => {
    assert.equal(params(path).get('version'), law.version);
    assert.equal(params(path).get('q'), '第10条');
    return { total: 1, items: [item] };
  } };
  assert.equal(await resolveCitation(null, item), item);
  const citation = { ...law, article: '第10条' };
  const found = await resolveCitation(api, citation);
  assert.equal(found.text, item.text);
  assert.equal(found.article, item.article);
  await assert.rejects(resolveCitation(api, { ...citation, version: '' }), /缺少版本/);
  for (const other of [{ ...item, version: 'other' }, { ...item, source: 'other' }]) {
    await assert.rejects(resolveCitation({ request: () => ({ total: 1, items: [other] }) }, citation), /完整版本/);
  }
});

test('带入提问保留已有草稿，版本年份可供检索器识别', () => {
  assert.equal(articleQuestion(item, ''), '如何理解《劳动法》第十条？');
  assert.equal(articleQuestion({ ...law, ...item }, '草稿'), '草稿\n请结合《劳动法》第十条（2018年版）回答。');
});

test('外部来源只保留去重后的 HTTP 或 HTTPS 网页地址', () => {
  for (const value of ['javascript:alert(1)', 'data:text/plain,word', '', '//bad', 'https://user:pass@example.com']) {
    assert.equal(webUrl(value), '');
  }
  assert.deepEqual(sourceLinks([
    { url: 'https://example.com' }, { url: 'https://example.com/' }, { url: 'file:///local' },
  ]), [{ url: 'https://example.com/', title: 'example.com' }]);
});

test('会话纯文本包含出处与核验提示，排除追踪信息、草稿、反馈和内部摘要', () => {
  const session = history('chat_export');
  session.messages.push({ role: 'system', content: '内部摘要' });
  session.messages.push({ ...message, pending: true, content: '未发送草稿' });
  const answer = session.messages[1];
  answer.trace = { message_id: 'trace' };
  answer.feedback = { rating: 'down', note: '反馈内容' };
  answer.sources = {
    warnings: ['信息不足'], cited: [{ ...law, ...item, source_url: 'https://example.test' }],
    unresolved: [{ article: '第8条', reason: '证据不足' }], links: [{ url: 'javascript:alert(1)' }],
  };
  const text = transcript(session);
  for (const value of ['问题', '回答', '信息不足', '《劳动法》第十条', '原文', 'https://example.test', '证据不足']) {
    assert.ok(text.includes(value));
  }
  assert.doesNotMatch(text, /内部摘要|未发送草稿|trace|反馈内容|javascript:/);
});

test('反馈按消息和会话版本写入，可更正、撤回，不影响草稿或版本', async () => {
  const requests = [];
  const chat = useChat({ request: (path, options) => {
    if (!options.json) return history('chat_1');
    requests.push([path, options.method, options.json]);
    const { rating, note } = options.json;
    return { feedback: rating ? { rating, note } : null };
  } }, () => {});
  await chat.select(history('chat_1'));
  chat.question.value = '未发送';
  await assert.rejects(chat.rate('u1', 'up'), /加载完成/);
  await chat.rate('a1', 'down', '  内容有误  ');
  assert.deepEqual(requests[0], [
    '/sessions/chat_1/messages/a1/feedback', 'POST', { rating: 'down', note: '内容有误', expected_revision: 3 },
  ]);
  assert.equal(chat.messages.value[1].feedback.note, '内容有误');
  await chat.rate('a1', 'up');
  assert.equal(chat.messages.value[1].feedback.rating, 'up');
  await chat.rate('a1', null, '旧备注');
  assert.equal(requests.at(-1)[2].note, '');
  assert.equal(chat.messages.value[1].feedback, null);
  assert.equal(chat.question.value, '未发送');
  assert.equal(chat.active.value.revision, 3);
});

test('迟到的反馈不覆盖切换后的会话，过期版本提示刷新后重试', async () => {
  let resolve;
  const chat = useChat({ request: (path, options) => {
    if (!options.json) return history(path.split('/').at(-1));
    if (path.includes('chat_2')) throw Object.assign(new Error('版本冲突'), { status: 409 });
    return new Promise(r => { resolve = r; });
  } }, () => {});
  await chat.select(history('chat_1'));
  const pending = chat.rate('a1', 'up');
  await chat.select(history('chat_2'));
  resolve({ feedback: { rating: 'up' } });
  assert.equal(await pending, false);
  assert.equal(chat.messages.value[1].feedback, undefined);
  await assert.rejects(chat.rate('a1', 'up'), /版本冲突/);
  assert.equal(chat.refreshRequired.value, true);
  await chat.refresh();
  assert.equal(chat.refreshRequired.value, false);
});
