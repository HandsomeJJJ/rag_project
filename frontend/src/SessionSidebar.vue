<script setup>
import { computed, nextTick, ref, watch } from 'vue';
import {
  BookOpenText, CloudUpload, Ellipsis, History, LoaderCircle, MessageSquare,
  PanelLeftClose, Pencil, Pin, PinOff, Plus, Scale, Search, Trash2, X,
} from 'lucide-vue-next';
import { sessionPath } from './api.js';
import Modal from './Modal.vue';

const props = defineProps({
  list: Object, api: Object, activeId: String, disabled: Boolean, mobile: Boolean,
});
const emit = defineEmits(['close', 'select', 'changed', 'removed', 'notice', 'retry']);
const { search, groups, fetching, hasMore, error } = props.list;
const { status, canUpload } = props.api;
const pending = defineModel('pending', { type: Boolean, default: false });
const shortcut = /Mac/.test(navigator.platform) ? '⌘ K' : 'Ctrl K';
const searchBox = ref();
const fileInput = ref();
const history = ref();
const menu = ref(null);
const menuStyle = ref({});
const editing = ref(null);
const title = ref('');
const formError = ref('');
const uploading = defineModel('uploading', { type: Boolean, default: false });
const disabled = computed(() => props.disabled || pending.value || status.value !== 'connected');

function closeMenu(restore = false) {
  if (restore) menu.value?.trigger.focus();
  menu.value = null;
}

function escapeMenu(event) {
  if (menu.value) {
    event.stopPropagation();
    closeMenu(true);
  }
}

function onOutside(e) {
  if (!e.target.closest('.session-menu, .session-menu-trigger')) closeMenu();
}
function toggleMenu(event, row) {
  if (menu.value?.row === row) return closeMenu();
  const trigger = event.currentTarget;
  const box = trigger.getBoundingClientRect();
  // 用视口坐标定位，使列表底部的菜单也可见。
  menuStyle.value = {
    left: Math.max(8, box.right - 150) + 'px',
    ...(box.bottom + 152 < window.innerHeight
      ? { top: box.bottom + 3 + 'px' } : { bottom: window.innerHeight - box.top + 3 + 'px' }),
  };
  menu.value = { trigger, row };
  nextTick(() => document.querySelector('.session-menu button')?.focus({ preventScroll: true }));
}
watch(menu, (value, _, cleanup) => {
  if (!value) return;
  const hide = () => closeMenu();
  document.addEventListener('pointerdown', onOutside);
  document.addEventListener('focusin', onOutside);
  window.addEventListener('resize', hide);
  cleanup(() => {
    document.removeEventListener('pointerdown', onOutside);
    document.removeEventListener('focusin', onOutside);
    window.removeEventListener('resize', hide);
  });
});

function edit(row, action) {
  closeMenu(true);
  formError.value = '';
  title.value = row.title;
  editing.value = { row, action };
  nextTick(() => document.getElementById('rename-title')?.select());
}

async function mutate({ row, action }) {
  if (disabled.value || (action === 'rename' && !title.value.trim())) return;
  closeMenu(true);
  if (action === 'rename' && title.value.trim() === row.title) {
    editing.value = null;
    return;
  }
  const options = {
    rename: { method: 'PATCH', json: { title: title.value.trim() } },
    pin: { method: 'POST', json: { pinned: !row.pinned } },
    delete: { method: 'DELETE' },
  };
  formError.value = '';
  pending.value = true;
  const id = row.session_id;
  try {
    const result = await props.api.request(sessionPath(id) + (action === 'pin' ? '/pin' : ''), options[action]);
    if (action === 'delete') {
      props.list.remove(id);
      emit('removed', id);
      emit('notice', '会话已删除');
    } else {
      props.list.update({ ...row, ...result });
      emit('changed', id, result);
      emit('notice', action === 'rename' ? '会话已重命名' : result.pinned ? '会话已置顶' : '已取消置顶');
    }
    editing.value = null;
  } catch (err) {
    if (err.name === 'AbortError') return;
    if (editing.value) formError.value = err.message;
    else emit('notice', err.message, 'error');
  } finally {
    pending.value = false;
  }
}

async function uploadFile(event) {
  const file = event.target.files?.[0];
  event.target.value = '';
  if (!file || uploading.value || !canUpload.value) return;
  if (!/\.txt$/i.test(file.name) || !file.size || file.size > 20 * 1024 * 1024) {
    emit('notice', '请选择非空的 UTF-8 TXT 文件，大小不超过 20 MB。', 'error');
    return;
  }
  const form = new FormData();
  form.append('file', file);
  uploading.value = true;
  try {
    const { result } = await props.api.request('/upload', { method: 'POST', body: form });
    if (result.startsWith('[Repeat]')) emit('notice', file.name + ' 已在知识库中，无需重复上传。');
    else if (result.startsWith('[Warn]')) emit('notice', '未识别出法条，请检查文件是否有“第一条”等条文标题。', 'error');
    else emit('notice', file.name + ' 已添加到共享知识库');
  } catch (err) {
    if (err.name !== 'AbortError') emit('notice', err.message, 'error');
  } finally {
    uploading.value = false;
  }
}

function focusSearch() {
  searchBox.value?.focus();
  searchBox.value?.select();
}
function clearSearch() {
  props.list.filter('');
  focusSearch();
}
watch(search, () => { history.value.scrollTop = 0; });
defineExpose({ focusSearch, closeMenu });
</script>

<template>
  <aside id="sidebar" class="sidebar" aria-label="会话导航"
    @keydown.esc="escapeMenu">
    <div class="brand">
      <span class="brand-mark"><Scale /></span>
      <strong>打工人</strong><span>法律助手</span>
      <button class="icon-btn" title="收起侧栏" aria-label="收起侧栏" @click="$emit('close')">
        <X v-if="mobile" /><PanelLeftClose v-else />
      </button>
    </div>
    <button class="new-chat primary" @click="$emit('select')"><Plus />新建会话</button>
    <div class="session-search">
      <Search />
      <input ref="searchBox" :value="search" type="search" placeholder="搜索会话" aria-label="搜索会话"
        maxlength="80" @input="list.filter($event.target.value)" @keydown.esc.stop="search ? clearSearch() : $emit('close')" />
      <button v-if="search" class="icon-btn" aria-label="清空搜索" @click="clearSearch"><X /></button>
      <kbd v-else-if="!mobile">{{ shortcut }}</kbd>
    </div>
    <nav class="session-list" aria-label="历史会话" ref="history" @scroll="closeMenu()">
      <section v-for="group of groups" :key="group.label">
        <h2>{{ group.label }}</h2>
        <div v-for="row in group.rows" class="session-entry" :key="row.session_id"
          :class="{ active: activeId === row.session_id, opened: menu?.row === row }">
          <button class="session-name" :aria-current="activeId === row.session_id ? 'page' : undefined"
            :title="row.title" @click="$emit('select', row)">
            <Pin v-if="row.pinned" /><MessageSquare v-else /><span>{{ row.title }}</span>
          </button>
          <button class="icon-btn session-menu-trigger" :disabled="disabled" :aria-expanded="menu?.row === row"
            :aria-label="'会话操作，' + row.title" title="会话操作" @click="toggleMenu($event, row)"><Ellipsis /></button>
        </div>
      </section>
      <p v-if="fetching" role="status" class="list-feedback">正在加载…</p>
      <div v-else-if="error" class="list-feedback">
        <p>{{ status === 'unauthorized' ? '连接后可查看历史会话' : '会话列表加载失败' }}</p>
        <button class="link-btn" @click="$emit('retry')">{{ status === 'unauthorized' ? '设置令牌' : '重新加载' }}</button>
      </div>
      <div v-else-if="!groups.length" class="list-feedback">
        <template v-if="search">没有找到匹配的会话<br /><button class="link-btn" @click="clearSearch">清空搜索</button></template>
        <template v-else><History /><p>暂无历史会话</p><small>提问后，会话将保存在这里</small></template>
      </div>
      <button v-else-if="hasMore" class="more link-btn" @click="list.load(true)">加载更多</button>
    </nav>
    <div v-if="menu" class="session-menu" :style="menuStyle" role="group" aria-label="会话操作">
      <button @click="mutate({row: menu.row, action: 'pin'})">
        <PinOff v-if="menu.row.pinned" /><Pin v-else />{{ menu.row.pinned ? '取消置顶' : '置顶' }}
      </button>
      <button @click="edit(menu.row, 'rename')"><Pencil />重命名</button>
      <button class="danger-action" @click="edit(menu.row, 'delete')"><Trash2 />删除</button>
    </div>
    <div v-if="canUpload || status === 'connected'" class="library">
      <template v-if="canUpload">
        <input ref="fileInput" type="file" accept=".txt,text/plain" hidden @change="uploadFile" />
        <button class="upload-btn" title="上传 UTF-8 TXT 文件到共享知识库"
          :disabled="disabled || uploading" @click="fileInput.click()">
          <LoaderCircle v-if="uploading" class="spin" /><CloudUpload v-else />
          <span>{{ uploading ? '正在更新知识库…' : '上传知识文件' }}
            <small>共享知识库 · TXT ≤ 20 MB</small>
          </span>
        </button>
      </template>
      <div v-else class="read-only"><BookOpenText />共享知识库<small>只读</small></div>
    </div>
    <Modal v-if="editing" :title="editing.action === 'delete' ? '删除会话？' : '重命名会话'"
      :locked="pending" @dismiss="editing = null">
      <form @submit.prevent="mutate(editing)">
        <p v-if="editing.action === 'delete'">将永久删除「{{ editing.row.title }}」及其全部消息，删除后无法恢复。</p>
        <label v-else>会话标题
          <input v-model="title" id="rename-title" autofocus maxlength="80" required />
        </label>
        <p v-if="formError" class="form-error" role="alert">{{ formError }}</p>
        <div class="dialog-actions">
          <button class="secondary" type="button" :disabled="pending" @click="editing = null">取消</button>
          <button v-if="editing.action === 'delete'" class="destructive" :disabled="pending">{{ pending ? '删除中…' : '确认删除' }}</button>
          <button v-else class="primary" :disabled="pending || !title.trim()">{{ pending ? '保存中…' : '保存' }}</button>
        </div>
      </form>
    </Modal>
  </aside>
</template>
