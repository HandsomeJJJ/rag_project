import { computed, ref } from 'vue';

export const ARTICLE_PAGE_SIZE = 20;

export function articlePath(law, query, offset = 0) {
  const params = new URLSearchParams({
    q: query.trim(), offset, limit: ARTICLE_PAGE_SIZE,
  });
  if (law) {
    params.set('source', law.source);
    params.set('version', law.version);
  }
  return '/library/articles?' + params;
}

export function articleTitle(item) {
  return (item.law_name ? '《' + item.law_name + '》' : '') + item.article;
}

export function articleQuestion(item, draft) {
  const title = articleTitle(item);
  const year = item.revision_date?.match(/^\d{4}/)?.[0];
  const date = year ? '（' + year + '年版）' : '';
  return draft.trim() ? draft.trimEnd() + '\n请结合' + title + date + '回答。'
    : '如何理解' + title + date + '？';
}

// 外部资料可能来自上传元数据或检索工具，只允许普通网页链接。
export function webUrl(value) {
  try {
    const url = new URL(value);
    if (['https:', 'http:'].includes(url.protocol) && !url.username && !url.password) return url.href;
  } catch { /* 缺少有效来源时只显示文件名 */ }
  return '';
}

export function sourceLinks(links = []) {
  const seen = new Set();
  const result = [];
  for (const link of links) {
    const url = webUrl(link.url);
    if (url && !seen.has(url)) {
      seen.add(url);
      result.push({ url, title: link.title || new URL(url).hostname });
    }
  }
  return result;
}

// 旧会话可能只有预览。只查引用当时的版本，不能把同名的新文件当成原始证据。
export async function resolveCitation(api, item, signal) {
  if (item.text) return item;
  if (!item.source || !item.version) throw new Error('旧引用缺少版本信息，仅能查看保存的片段。');
  const result = await api.request(articlePath(item, item.article), { signal });
  const row = result.items[0];
  if (result.total !== 1 || !row?.text || row.source !== item.source || row.version !== item.version) {
    throw new Error('未找到引用时的完整版本，仅显示保存的片段。');
  }
  return { ...item, ...row };
}

export function useLibrary(api) {
  const laws = ref([]);
  const selected = ref(null);
  const query = ref('');
  const rows = ref([]);
  const offset = ref(0);
  const total = ref(0);
  const loading = ref(false);
  const error = ref('');
  const catalog = computed(() => !selected.value && !query.value.trim());
  const matches = computed(() => {
    if (selected.value) return [];
    const text = query.value.trim().replace(/[《》]/g, '').toLowerCase();
    return laws.value.filter(law => [law.law_name, law.source, law.revision_date, law.version]
      .some(value => value?.toLowerCase().includes(text)));
  });

  let request;
  let timer;
  let loaded = false;
  function cancel() {
    clearTimeout(timer);
    request?.abort();
    loading.value = false;
  }

  async function load(start = 0) {
    cancel();
    request = new AbortController();
    const { signal } = request;
    loading.value = true;
    error.value = '';
    rows.value = [];
    total.value = 0;
    offset.value = start;
    try {
      if (!loaded) {
        const data = await api.request('/library', { signal });
        if (signal.aborted) return;
        laws.value = data.laws;
        loaded = true;
      }
      if (catalog.value || !laws.value.length) return;
      const result = await api.request(articlePath(selected.value, query.value, start), { signal });
      if (signal.aborted) return;
      // 只有来源和版本同时匹配，才补入目录中的修订信息。
      const metadata = new Map(laws.value.map(law => [law.version, law]));
      rows.value = result.items.map(row => {
        const law = metadata.get(row.version);
        return law?.source === row.source ? { ...law, ...row } : row;
      });
      total.value = result.total;
    } catch (err) {
      if (!signal.aborted && err.name !== 'AbortError') error.value = err.message;
    } finally {
      if (!signal.aborted) loading.value = false;
    }
  }

  function filter(value) {
    query.value = value;
    cancel();
    if (!value.trim()) return load();
    loading.value = true;
    error.value = '';
    timer = setTimeout(load, 260);
  }

  function browse(law) {
    selected.value = law;
    query.value = '';
    return load();
  }

  return {
    laws, selected, query, catalog, matches, rows, offset, total, loading, error,
    browse, load, filter, cancel,
  };
}
