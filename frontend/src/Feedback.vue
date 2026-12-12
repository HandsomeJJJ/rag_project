<script setup>
import { ref } from 'vue';
import { ThumbsDown, ThumbsUp } from 'lucide-vue-next';
import Modal from './Modal.vue';

const props = defineProps({ message: Object, rate: Function, disabled: Boolean });
const emit = defineEmits(['notice', 'error']);
const editing = ref(false);
const pending = ref(false);
const note = ref('');
const error = ref('');

function edit() {
  note.value = props.message.feedback?.note || '';
  error.value = '';
  editing.value = true;
}
async function submit(rating) {
  if (pending.value || props.disabled) return;
  pending.value = true;
  error.value = '';
  try {
    const updated = await props.rate(props.message.id, rating, rating === 'down' ? note.value : '');
    if (updated) emit('notice', rating ? '反馈已保存' : '反馈已撤回');
    editing.value = false;
  } catch (err) {
    if (err.name === 'AbortError') return;
    if (editing.value) error.value = err.message;
    else emit('error', err.message);
  } finally {
    pending.value = false;
  }
}
</script>

<template>
  <div class="feedback" role="group" aria-label="评价回答">
    <button :disabled="disabled || pending" :aria-pressed="message.feedback?.rating === 'up'"
      aria-label="有帮助" :title="message.feedback?.rating === 'up' ? '撤回好评' : '有帮助'"
      @click="submit(message.feedback?.rating === 'up' ? null : 'up')"><ThumbsUp /></button>
    <button :disabled="disabled || pending" :aria-pressed="message.feedback?.rating === 'down'"
      aria-label="反馈问题" :title="message.feedback?.rating === 'down' ? '修改反馈' : '反馈问题'"
      @click="edit"><ThumbsDown /></button>
  </div>
  <Modal v-if="editing" class="feedback-modal" :locked="pending" @dismiss="editing = false"
    :title="message.feedback?.rating === 'down' ? '修改反馈' : '反馈问题'">
    <form @submit.prevent="submit('down')">
      <label>问题描述或更正建议（选填）
        <textarea v-model="note" autofocus rows="4" maxlength="500"
          placeholder="如引用的法条不符、结论有误，或遗漏了重要情况"></textarea>
      </label>
      <div class="feedback-hint"><span>请勿填写个人敏感信息</span><span>{{ note.length }} / 500</span></div>
      <p v-if="error" class="form-error" role="alert">{{ error }}</p>
      <div class="dialog-actions">
        <button v-if="message.feedback" type="button" class="link-btn" :disabled="pending" @click="submit(null)">撤回反馈</button>
        <button type="button" class="secondary" :disabled="pending" @click="editing = false">取消</button>
        <button class="primary" :disabled="pending || disabled">{{ pending ? '提交中…' : '提交反馈' }}</button>
      </div>
    </form>
  </Modal>
</template>
