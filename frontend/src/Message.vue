<script setup>
import { computed, nextTick, onBeforeUnmount, ref } from 'vue';
import { BookOpenText, Check, ChevronDown, CircleAlert, Copy, ExternalLink, RefreshCw, Scale } from 'lucide-vue-next';
import DOMPurify from 'dompurify';
import { marked } from 'marked';
import Feedback from './Feedback.vue';
import SourceInfo from './SourceInfo.vue';
import { articleTitle, sourceLinks } from './library.js';

const props = defineProps({ message: Object, disabled: Boolean, rate: Function });
const emit = defineEmits(['regenerate', 'error', 'notice', 'inspect']);
const isDev = import.meta.env.DEV;
const expanded = ref(false);
const evidence = ref();
function toggleEvidence() {
  expanded.value = !expanded.value;
  nextTick(() => evidence.value?.scrollIntoView({ block: 'nearest' }));
}
const copied = ref(false);
const citations = computed(() => props.message.sources?.cited || []);
const unresolved = computed(() => props.message.sources?.unresolved || []);
const warnings = computed(() => props.message.sources?.warnings || []);
const links = computed(() => sourceLinks(props.message.sources?.links));
const sanitizeOptions = {
  ALLOWED_TAGS: ['p','a','em','strong','b','i','del','s','ul','ol','li','blockquote','code','pre',
    'table','thead','tbody','tr','td','th','hr','br','h1','h2','h3','h4','h5','h6','sup','sub'],
  ALLOWED_ATTR: ['href','title','start','align'],
  ALLOW_DATA_ATTR: false,
};
// 只对已保存、能在本轮定位的编号提供按钮。跳过代码和链接，避免改动原意。
const markdown = computed(() => {
  const raw = marked.parse(props.message.content || '');
  const refs = citations.value;
  if (props.message.pending || !refs.length) return DOMPurify.sanitize(raw, sanitizeOptions);
  const body = DOMPurify.sanitize(raw, { ...sanitizeOptions, RETURN_DOM: true });
  const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (node.data.includes('[') && !node.parentElement.closest('a,pre,code')) nodes.push(node);
  }
  for (const node of nodes) {
    const parts = node.data.split(/(\[\d{1,6}\])/g);
    if (parts.length < 3) continue;
    node.replaceWith(...parts.map((part, i) => {
      if (i % 2 === 0) return part;
      const number = Number(part.slice(1, -1));
      const matches = refs.filter(item => item.evidence_index === number);
      if (!matches.length) return part;
      const btn = document.createElement('button');
      btn.className = 'inline-source';
      btn.type = 'button';
      btn.dataset.evidence = number;
      btn.textContent = part;
      btn.title = matches.length === 1 ? '查看原文 ' + articleTitle(matches[0]) : '展开引用条文';
      btn.setAttribute('aria-label', btn.title);
      return btn;
    }));
  }
  return body.innerHTML;
});
function inspectInline(event) {
  const node = event.target.closest('button.inline-source');
  if (!node) return;
  const matches = citations.value.filter(item => item.evidence_index === Number(node.dataset.evidence));
  if (matches.length === 1) emit('inspect', matches[0]);
  else {
    expanded.value = true;
    nextTick(() => evidence.value?.scrollIntoView({ block: 'nearest' }));
  }
}
let copyTimer;
async function copyAnswer() {
  try {
    await navigator.clipboard.writeText(props.message.content);
    copied.value = true;
    clearTimeout(copyTimer);
    copyTimer = setTimeout(() => { copied.value = false; }, 1800);
  } catch {
    emit('error', '复制失败，请检查浏览器剪贴板权限');
  }
}
onBeforeUnmount(() => clearTimeout(copyTimer));
</script>

<template>
  <article v-if="message.role === 'user'" class="user-message" aria-label="你的问题">
    <div>{{ message.content }}</div>
  </article>
  <article v-else class="answer" aria-label="法律助手的回答">
    <header class="answer-label"><span><Scale /></span>法律助手</header>
    <div v-if="!message.content && message.pending" role="status" class="thinking">
      正在整理回答<i></i><i></i><i></i>
    </div>
    <div v-else class="markdown-body" v-html="markdown" @click="inspectInline"></div>
    <div v-if="warnings.length" class="review-hints" role="status">
      <CircleAlert />
      <div><strong>核验提示</strong><p v-for="warning in warnings" :key="warning">{{ warning }}</p></div>
    </div>
    <div v-if="citations.length || unresolved.length || links.length" ref="evidence" class="citations">
      <button class="citation-toggle" :aria-expanded="expanded" @click="toggleEvidence">
        <BookOpenText v-if="citations.length || links.length" /><CircleAlert v-else />
        <strong v-if="citations.length">引用条文 {{ citations.length }} 处</strong>
        <strong v-if="links.length">网页 {{ links.length }} 处</strong>
        <span v-if="unresolved.length" class="needs-review">待核实 {{ unresolved.length }} 处</span>
        <span v-if="citations.length && !expanded" class="citation-preview">
          {{ citations[0].law_name }} {{ citations[0].article }}
        </span>
        <ChevronDown class="chevron" />
      </button>
      <ul v-if="expanded" class="citation-list">
        <li v-for="item in citations" :key="[item.chunk_id || item.evidence_index, item.article].join(':')">
          <strong><span v-if="item.evidence_index">[{{ item.evidence_index }}]</span>
            {{ articleTitle(item) }}</strong>
          <small v-if="item.expanded">相邻条文</small>
          <p>{{ item.preview }} <button v-if="item.text || (item.source && item.version)" class="link-btn"
              @click="$emit('inspect', item)">查看原文</button></p>
          <SourceInfo :item="item" />
        </li>
        <li v-for="(item, i) in unresolved" :key="'unresolved-' + i" class="unresolved">
          <strong>待核实 · {{ item.law_name }} {{ item.article }}</strong><p>{{ item.reason }}</p>
        </li>
        <li v-for="link in links" :key="link.url">
          <a class="web-link" :href="link.url" target="_blank" rel="noopener noreferrer">{{ link.title }} <ExternalLink /></a>
        </li>
      </ul>
    </div>
    <div v-if="message.content && !message.pending" class="message-actions">
      <button @click="copyAnswer" aria-live="polite"><Check v-if="copied" /><Copy v-else />
        {{ copied ? '已复制' : '复制' }}</button>
      <button :disabled="disabled" @click="$emit('regenerate', message.id)"><RefreshCw />重新生成</button>
      <Feedback :message="message" :rate="rate" :disabled="disabled"
        @notice="$emit('notice', $event)" @error="$emit('error', $event)" />
    </div>
    <details v-if="isDev && message.trace" class="trace">
      <summary>检索详情</summary>
      证据 {{ message.trace.evidence_chunks }} · 扩展 {{ message.trace.expanded_chunks || 0 }}
      · 工具 {{ message.trace.tool_rounds }} · {{ message.trace.rewritten ? '已改写' : '未改写' }}
      · {{ message.trace.reranked ? '已精排' : '未精排' }} · {{ message.trace.latency_ms }} ms
    </details>
  </article>
</template>
