<script setup>
import { onBeforeUnmount, ref } from 'vue';
import { Check, Copy, MessageSquarePlus } from 'lucide-vue-next';
import { articleTitle } from './library.js';
import SourceInfo from './SourceInfo.vue';

const props = defineProps({ item: { type: Object, required: true }, disabled: Boolean, hideSource: Boolean });
defineEmits(['quote']);
const copied = ref(false);
const failed = ref(false);
let timer;
async function copy() {
  try {
    await navigator.clipboard.writeText(articleTitle(props.item) + '\n' + props.item.text);
    failed.value = false;
    copied.value = true;
    clearTimeout(timer);
    timer = setTimeout(() => { copied.value = false; }, 1800);
  } catch {
    failed.value = true;
  }
}
onBeforeUnmount(() => clearTimeout(timer));
</script>

<template>
  <article class="article-view">
    <h3>{{ articleTitle(item) }}</h3>
    <div v-if="item.chapter || item.section" class="article-scope">{{ item.chapter }} {{ item.section }}</div>
    <p class="article-body">{{ item.text || item.preview }}</p>
    <SourceInfo v-if="!hideSource" :item="item" />
    <div v-if="item.text" class="article-tools">
      <button class="link-btn" @click="copy" aria-live="polite">
        <Check v-if="copied" /><Copy v-else />{{ copied ? '已复制' : '复制原文' }}
      </button>
      <button v-if="item.law_name" class="quote-btn" :disabled="disabled" @click="$emit('quote', item)"
        title="在输入框中插入这条法律的提问，不会自动发送"><MessageSquarePlus />带入提问</button>
    </div>
    <p v-if="failed" class="form-error" role="alert">无法访问剪贴板，请选中原文手动复制。</p>
  </article>
</template>
