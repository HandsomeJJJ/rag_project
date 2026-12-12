<script setup>
import { computed, nextTick, onBeforeUnmount, ref } from 'vue';
import { BookOpenText, Check, ChevronDown, CircleAlert, Copy, RefreshCw, Scale } from 'lucide-vue-next';
import DOMPurify from 'dompurify';
import { marked } from 'marked';

const props = defineProps({ message: Object, disabled: Boolean });
const emit = defineEmits(['regenerate', 'error']);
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
const markdown = computed(() => DOMPurify.sanitize(marked.parse(props.message.content || ''), {
  ALLOWED_TAGS: ['p','a','em','strong','b','i','del','s','ul','ol','li','blockquote','code','pre',
    'table','thead','tbody','tr','td','th','hr','br','h1','h2','h3','h4','h5','h6','sup','sub'],
  ALLOWED_ATTR: ['href','title','start','align'],
}));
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
    <div v-else class="markdown-body" v-html="markdown"></div>
    <div v-if="citations.length || unresolved.length" ref="evidence" class="citations">
      <button class="citation-toggle" :aria-expanded="expanded" @click="toggleEvidence">
        <BookOpenText v-if="citations.length" /><CircleAlert v-else />
        <strong v-if="citations.length">引用条文 {{ citations.length }} 处</strong>
        <span v-if="unresolved.length" class="needs-review">待核实 {{ unresolved.length }} 处</span>
        <span v-if="citations.length && !expanded" class="citation-preview">
          {{ citations[0].law_name }} {{ citations[0].article }}
        </span>
        <ChevronDown class="chevron" />
      </button>
      <ul v-if="expanded" class="citation-list">
        <li v-for="item in citations" :key="[item.chunk_id || item.evidence_index, item.article].join(':')">
          <strong><span v-if="item.evidence_index">[{{ item.evidence_index }}]</span>
            {{ item.law_name ? '《' + item.law_name + '》' : '' }}{{ item.article }}</strong>
          <small v-if="item.expanded">相邻条文</small>
          <p>{{ item.preview }}</p>
          <div class="source-meta">
            <span>{{ item.source }}</span>
            <span v-if="item.version" :title="item.version">版本 {{ item.version.slice(0, 12) }}</span>
          </div>
        </li>
        <li v-for="(item, i) in unresolved" :key="'unresolved-' + i" class="unresolved">
          <strong>待核实 · {{ item.law_name }} {{ item.article }}</strong><p>{{ item.reason }}</p>
        </li>
      </ul>
    </div>
    <div v-if="message.content && !message.pending" class="message-actions">
      <button @click="copyAnswer" aria-live="polite"><Check v-if="copied" /><Copy v-else />
        {{ copied ? '已复制' : '复制' }}</button>
      <button :disabled="disabled" @click="$emit('regenerate', message.id)"><RefreshCw />重新生成</button>
    </div>
    <details v-if="isDev && message.trace" class="trace">
      <summary>检索详情</summary>
      证据 {{ message.trace.evidence_chunks }} · 扩展 {{ message.trace.expanded_chunks || 0 }}
      · 工具 {{ message.trace.tool_rounds }} · {{ message.trace.rewritten ? '已改写' : '未改写' }}
      · {{ message.trace.reranked ? '已精排' : '未精排' }} · {{ message.trace.latency_ms }} ms
    </details>
  </article>
</template>
