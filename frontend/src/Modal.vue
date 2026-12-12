<script setup>
import { onMounted, onBeforeUnmount, ref } from 'vue';
import { X } from 'lucide-vue-next';

defineProps({ title: String, locked: Boolean });
defineEmits(['dismiss']);
const modal = ref();
onMounted(() => modal.value.showModal());
onBeforeUnmount(() => modal.value.close());
</script>

<template>
  <dialog ref="modal" :aria-label="title" @cancel.prevent="!locked && $emit('dismiss')"
    @click.self="!locked && $emit('dismiss')">
    <div class="modal-body">
      <header>
        <h2>{{ title }}</h2>
        <button type="button" class="icon-btn" aria-label="关闭" :disabled="locked" @click="$emit('dismiss')">
          <X />
        </button>
      </header>
      <slot />
    </div>
  </dialog>
</template>
