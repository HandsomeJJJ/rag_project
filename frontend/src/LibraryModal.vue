<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  ArrowLeft, BookOpenText, ChevronLeft, ChevronRight, CircleAlert, LoaderCircle, Search, X,
} from 'lucide-vue-next';
import Modal from './Modal.vue';
import ArticleView from './ArticleView.vue';
import SourceInfo from './SourceInfo.vue';
import { ARTICLE_PAGE_SIZE, resolveCitation, useLibrary } from './library.js';

const props = defineProps({ api: Object, disabled: Boolean, citation: Object });
defineEmits(['dismiss', 'quote']);
const library = useLibrary(props.api);
const { laws, selected, matches, query, loading, error, catalog, rows, offset, total } = library;
const article = ref(null);
const results = ref();
const searchBox = ref();
const touchInput = matchMedia('(pointer: coarse)').matches;
const request = new AbortController();
const count = computed(() => laws.value.reduce((sum, item) => sum + item.article_count, 0));

async function open() {
  if (!props.citation) return library.load(offset.value);
  loading.value = true;
  error.value = '';
  try {
    article.value = await resolveCitation(props.api, props.citation, request.signal);
  } catch (err) {
    if (err.name !== 'AbortError') error.value = err.message;
    article.value = props.citation;
  } finally {
    loading.value = false;
  }
}
function clear() {
  library.filter('');
  searchBox.value.focus();
}
function escapeQuery(event) {
  if (!query.value || event.isComposing) return;
  event.preventDefault();
  clear();
}
function selectLaw(law) {
  library.browse(law);
  if (!touchInput) searchBox.value.focus({ preventScroll: true });
}
watch([rows, matches], () => {
  if (results.value) results.value.scrollTop = 0;
}, { flush: 'post' });
onMounted(open);
onBeforeUnmount(() => {
  library.cancel();
  request.abort();
});
</script>

<template>
  <Modal class="library-modal" :class="{ 'single-article': citation }"
    :title="citation ? '引用原文' : '查法条'" @dismiss="$emit('dismiss')">
    <template v-if="!citation">
      <form class="article-search" role="search" @submit.prevent="library.load()">
        <Search />
        <input ref="searchBox" :autofocus="!touchInput" type="search" maxlength="100" :value="query"
          :placeholder="selected ? '搜索本法的条号或关键词' : '搜索法名、条号或关键词，如 劳动法第44条'"
          aria-label="搜索法条" @input="!$event.isComposing && library.filter($event.target.value)"
          @keydown.esc="escapeQuery" />
        <button v-if="query" type="button" class="icon-btn" aria-label="清空法条搜索" @click="clear"><X /></button>
      </form>
      <div v-if="selected" class="law-heading">
        <button class="link-btn" @click="selectLaw(null)"><ArrowLeft />全部法规</button>
        <strong>{{ selected.law_name }}</strong>
        <SourceInfo :item="selected" />
      </div>
    </template>
    <div class="article-results" :aria-busy="loading" ref="results" tabindex="0" aria-label="法条内容">
      <p v-if="loading" class="article-state" role="status"><LoaderCircle class="spin" />正在查找法条…</p>
      <template v-else>
        <div v-if="error" class="alert" role="alert">
          <CircleAlert /><span>{{ error }}</span>
          <button class="link-btn" @click="open">重试</button>
        </div>
        <ArticleView v-if="citation && article" :item="article" :disabled="disabled" @quote="$emit('quote', $event)" />
        <template v-else-if="!error">
          <p v-if="!laws.length" class="article-state" role="status">知识库暂无可查法条</p>
          <template v-if="matches.length && !offset">
            <p class="collection-title">{{ catalog ? '全部法规' : '匹配的法规' }} · {{ matches.length }} 份
              <span v-if="catalog">共 {{ count }} 条</span>
            </p>
            <button v-for="law in matches" :key="law.version" class="law-row" @click="selectLaw(law)">
              <BookOpenText />
              <span class="law-info">
                <strong>{{ law.law_name }}</strong>
                <small>{{ law.source }} · {{ law.revision_date ? law.revision_date + ' 修订或通过' : '版本 ' + law.version.slice(0, 12) }}</small>
              </span>
              <span class="source-state" :class="{ checked: law.status === '已核对来源' }">{{ law.status || '时效待核实' }}</span>
              <span class="law-count">{{ law.article_count }} 条</span>
              <ChevronRight />
            </button>
          </template>
          <p v-if="!catalog && total" class="collection-title" role="status">
            {{ query.trim() ? '匹配的条文' : '条文目录' }} · {{ total }} 条
            <span>第 {{ offset + 1 }}–{{ offset + rows.length }} 条结果</span>
          </p>
          <p v-if="laws.length && !catalog && !matches.length && !total" class="article-state" role="status">
            未找到匹配的条文
            <button v-if="query" class="link-btn" @click="clear">清空搜索</button>
            <button v-if="selected" class="link-btn" @click="selectLaw(null)">查看全部法规</button>
          </p>
          <ArticleView v-for="item in rows" :key="item.version + item.article" :item="item" :hide-source="Boolean(selected)"
            :disabled="disabled" @quote="$emit('quote', $event)" />
        </template>
      </template>
    </div>
    <nav v-if="total > ARTICLE_PAGE_SIZE" class="article-pager" aria-label="法条翻页">
      <button :disabled="!offset" @click="library.load(offset - ARTICLE_PAGE_SIZE)"><ChevronLeft />上一页</button>
      <span>{{ offset / ARTICLE_PAGE_SIZE + 1 }} / {{ Math.ceil(total / ARTICLE_PAGE_SIZE) }}</span>
      <button :disabled="offset + rows.length >= total" @click="library.load(offset + ARTICLE_PAGE_SIZE)">下一页<ChevronRight /></button>
    </nav>
    <p v-else class="library-note">资料来自共享知识库。引用前请核对来源和适用日期。</p>
  </Modal>
</template>
