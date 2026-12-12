import { computed, ref } from 'vue';

const PAGE_SIZE = 30;
const byRecent = (a, b) => Number(b.pinned) - Number(a.pinned)
  || Date.parse(b.updated_at) - Date.parse(a.updated_at)
  || a.session_id.localeCompare(b.session_id);

export function groupSessions(rows, query, now = new Date()) {
  if (!rows.length) return [];
  if (query.trim()) return [{ label: '搜索结果', rows }];
  const day = new Date(now);
  day.setHours(0, 0, 0, 0);
  const today = day.getTime();
  const yesterday = day.setDate(day.getDate() - 1);
  const week = day.setDate(day.getDate() - 5);
  const groups = new Map();
  for (const row of rows) {
    const date = Date.parse(row.updated_at);
    const label = row.pinned ? '置顶' : date >= today ? '今天' : date >= yesterday ? '昨天'
      : date >= week ? '最近 7 天' : '更早';
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(row);
  }
  return [...groups].map(([label, rows]) => ({ label, rows }));
}

export function useSessions(api, error = ref('')) {
  const sessions = ref([]);
  const hasMore = ref(false);
  const fetching = ref(false);
  const search = ref('');
  const groups = computed(() => groupSessions(sessions.value, search.value));
  // 刷新时可能单独载入较旧的会话。它仍显示在侧栏，但不占已翻过的页数。
  const outsidePage = new Set();
  let request;
  let timer;

  function reset() {
    clearTimeout(timer);
    request?.abort();
    outsidePage.clear();
    sessions.value = [];
    fetching.value = false;
    hasMore.value = false;
    error.value = '';
  }

  async function load(more = false) {
    if (!more) reset();
    if (fetching.value) return;
    request = new AbortController();
    const { signal } = request;
    const params = new URLSearchParams({
      limit: PAGE_SIZE, offset: sessions.value.length - outsidePage.size, q: search.value.trim(),
    });
    fetching.value = true;
    error.value = '';
    try {
      const rows = await api.request('/sessions?' + params, { signal });
      if (signal.aborted) return;
      const ids = new Set(sessions.value.map(row => row.session_id));
      for (const row of rows) outsidePage.delete(row.session_id);
      sessions.value.push(...rows.filter(row => !ids.has(row.session_id)));
      sessions.value.sort(byRecent);
      hasMore.value = rows.length === PAGE_SIZE;
      return rows;
    } catch (err) {
      if (!signal.aborted && err.name !== 'AbortError') error.value = err.message;
    } finally {
      if (!signal.aborted) fetching.value = false;
    }
  }

  function filter(value) {
    search.value = value;
    reset();
    if (!value) return load();
    fetching.value = true;
    timer = setTimeout(() => load(), 220);
  }

  function remove(id) {
    outsidePage.delete(id);
    sessions.value = sessions.value.filter(row => row.session_id !== id);
  }

  function update(metadata) {
    const last = sessions.value.findLast(row => !outsidePage.has(row.session_id));
    remove(metadata.session_id);
    if (metadata.title.toLowerCase().includes(search.value.trim().toLowerCase())) {
      if (hasMore.value && last && byRecent(metadata, last) > 0) outsidePage.add(metadata.session_id);
      sessions.value.push(metadata);
      sessions.value.sort(byRecent);
    }
  }

  return { sessions, groups, hasMore, fetching, search, error, reset, load, filter, update, remove };
}
