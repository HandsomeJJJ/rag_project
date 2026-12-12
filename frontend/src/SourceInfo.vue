<script setup>
import { computed } from 'vue';
import { ExternalLink } from 'lucide-vue-next';
import { webUrl } from './library.js';

const props = defineProps({ item: { type: Object, required: true } });
const url = computed(() => webUrl(props.item.source_url));
</script>

<template>
  <div class="source-meta">
    <span class="source-state" :class="{ checked: item.status === '已核对来源' }">{{ item.status || '时效待核实' }}</span>
    <span v-if="item.revision_date">{{ item.revision_date }} 修订或通过</span>
    <span v-if="item.effective_date">{{ item.effective_date }} 施行</span>
    <span v-if="item.source">{{ item.source }}</span>
    <span v-if="item.version" :title="item.version">版本 {{ item.version.slice(0, 12) }}</span>
    <a v-if="url" target="_blank" rel="noopener noreferrer" :href="url">查看来源<ExternalLink /></a>
  </div>
</template>
