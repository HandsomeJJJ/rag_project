import assert from 'node:assert/strict';
import test from 'node:test';
import { groupSessions, useSessions } from '../src/useSessions.js';

const now = new Date(2026, 11, 12, 15);
function row(day, pinned = false) {
  const date = new Date(now);
  date.setDate(date.getDate() - day);
  return { session_id: 'chat_' + day, title: '问题 ' + day, updated_at: date.toISOString(), pinned };
}

test('按本地自然日分组，搜索时只列匹配项，置顶不重复', () => {
  const rows = [row(30, true), row(0), row(1), row(2), row(6), row(7)];
  const groups = groupSessions(rows, '', now);
  assert.deepEqual(groups.map(g => g.label), ['置顶', '今天', '昨天', '最近 7 天', '更早']);
  assert.deepEqual(groups.flatMap(g => g.rows), rows);
  assert.deepEqual(groupSessions(rows, '问题', now), [{ label: '搜索结果', rows }]);
  assert.deepEqual(groupSessions([], '', now), []);
});

test('单独恢复第三页中的会话不跳过第二页首项，翻页后同一会话只出现一次', async () => {
  const history = Array.from({ length: 71 }, (_, i) => row(i));
  const offsets = [];
  const list = useSessions({ request: async path => {
    const offset = Number(new URL(path, 'http://localhost').searchParams.get('offset'));
    offsets.push(offset);
    return history.slice(offset, offset + 30);
  } });
  await list.load();
  list.update(history[65]);
  list.update(history[29]);
  await list.load(true);
  await list.load(true);
  assert.deepEqual(offsets, [0, 30, 60]);
  assert.deepEqual(list.sessions.value, history);
  assert.equal(list.hasMore.value, false);
});

test('搜索期间可以原地置顶、重命名或移除会话，无需重载整页', async () => {
  const list = useSessions({ request: async () => [row(0), row(1)] });
  list.search.value = '问题';
  await list.load();
  list.update(row(1, true));
  assert.equal(list.sessions.value[0].session_id, 'chat_1');
  list.update({ ...row(1), title: '已重命名' });
  assert.deepEqual(list.sessions.value, [row(0)]);
  list.remove('chat_0');
  assert.deepEqual(list.sessions.value, []);
});

test('清除搜索后迟到的请求失败不会覆盖新结果', async () => {
  let fail;
  const list = useSessions({ request: path => path.endsWith('q=')
    ? Promise.resolve([row(0)]) : new Promise((_, reject) => { fail = reject; }) });
  list.search.value = '旧';
  const first = list.load();
  await list.filter('');
  fail(new Error('上一次加载失败'));
  await first;
  assert.equal(list.error.value, '');
  assert.equal(list.fetching.value, false);
  assert.deepEqual(list.sessions.value, [row(0)]);
});
