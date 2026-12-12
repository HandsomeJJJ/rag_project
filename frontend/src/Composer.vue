<script setup>
import { onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { ArrowUp, LoaderCircle, ShieldCheck, Square } from 'lucide-vue-next';

const props = defineProps({ busy: Boolean, loading: Boolean, disabled: Boolean, welcome: Boolean });
const emit = defineEmits(['submit', 'stop']);
const question = defineModel({ type: String, required: true });
const input = ref();

function resize() {
  const field = input.value;
  field.style.height = 'auto';
  field.style.height = field.scrollHeight + 'px';
}
function focus() {
  const field = input.value;
  field.focus({ preventScroll: true });
  field.setSelectionRange(field.value.length, field.value.length);
}
function keySend(e) {
  // 输入法确认候选和手机键盘的回车都不应误发。
  if (e.isComposing || e.keyCode === 229 || matchMedia('(pointer: coarse)').matches) return;
  e.preventDefault();
  if (!e.repeat && !props.disabled && question.value.trim()) emit('submit');
}

watch(question, resize, { flush: 'post' });
onMounted(resize);
let previousWidth;
const observer = new ResizeObserver(([{ contentRect }]) => {
  if (!contentRect.width || previousWidth === contentRect.width) return;
  previousWidth = contentRect.width;
  resize();
});
onMounted(() => observer.observe(input.value.parentElement));
onBeforeUnmount(() => observer.disconnect());
defineExpose({ focus });
</script>

<template>
  <div class="composer">
    <textarea ref="input" v-model="question" rows="1" maxlength="20000" aria-label="输入法律问题"
      :placeholder="busy ? '正在回答…' : welcome ? '描述情况，或输入法名和条号…' : '继续提问，补充更多细节…'"
      :disabled="busy || loading" @keydown.enter.exact="keySend"></textarea>
    <div class="composer-actions">
      <span v-if="question.length >= 18000" class="counter" aria-live="polite">{{ question.length }} / 20000</span>
      <span v-else class="privacy"><ShieldCheck />请勿填写身份证号等敏感信息</span>
      <template v-if="busy">
        <button class="stop-btn" :disabled="loading" @click="$emit('stop')">
          <LoaderCircle v-if="loading" class="spin" /><Square v-else fill="currentColor" />
          {{ loading ? '保存中' : '停止生成' }}
        </button>
      </template>
      <template v-else>
        <span class="hint">Shift + Enter 换行</span>
        <button class="send-btn" :disabled="disabled || !question.trim()" aria-label="发送"
          title="发送问题" @click="$emit('submit')"><ArrowUp /></button>
      </template>
    </div>
  </div>
</template>
