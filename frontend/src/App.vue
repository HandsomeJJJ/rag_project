<script setup>
import { computed, nextTick, onMounted, onBeforeUnmount, ref, watch } from 'vue';
import {
  ArrowDown, ArrowUpRight, BookOpen, BookOpenText, BriefcaseBusiness, Check, CircleAlert,
  Download, GraduationCap, LoaderCircle, Menu, PanelLeftOpen, RefreshCw, Settings, SquarePen, X,
} from 'lucide-vue-next';
import { createApi } from './api.js';
import { useChat } from './useChat.js';
import { useSessions } from './useSessions.js';
import SessionSidebar from './SessionSidebar.vue';
import Message from './Message.vue';
import Composer from './Composer.vue';
import Modal from './Modal.vue';
import LibraryModal from './LibraryModal.vue';
import { articleQuestion } from './library.js';
import { downloadTranscript } from './export.js';
import justice from './justice.svg';

const examples = [
  { icon: BriefcaseBusiness, label: '劳动权益', text: '试用期被辞退，有补偿吗？' },
  { icon: GraduationCap, label: '教育权益', text: '不服学校处分，如何申诉？' },
  { icon: BookOpen, label: '法条查询', text: '如何理解《刑法》第二十条？' },
  { icon: BriefcaseBusiness, label: '工资支付', text: '单位能用实物代替工资吗？' },
  { icon: GraduationCap, label: '学生资助', text: '家里经济困难，学费怎么办？' },
  { icon: BookOpen, label: '条文对照', text: '对比《劳动法》第36条至第38条。' },
  { icon: BriefcaseBusiness, label: '劳动争议', text: '发生劳动争议，可以直接仲裁吗？' },
  { icon: GraduationCap, label: '教育制度', text: '义务教育需要读几年？' },
  { icon: BookOpen, label: '法条查询', text: '《教育法》第43条有哪些规定？' },
];
const exampleStart = ref(0);
const suggestions = computed(() => examples.slice(exampleStart.value, exampleStart.value + 3));
const api = createApi();
const { status } = api;
const labels = { connecting: '连接中', connected: '已连接', unauthorized: '设置令牌', offline: '未连接' };
const list = useSessions(api);
const chat = useChat(api, list.update);
const { active, busy, loading, error, question, messages, refreshRequired } = chat;
const pending = ref(false);
const uploading = ref(false);
const canSend = computed(() => !loading.value && !busy.value && !refreshRequired.value
  && !pending.value && status.value === 'connected');
const welcome = computed(() => !active.value && !messages.value.length);
const composer = ref();
const pane = ref();
const sidebar = ref();
const sidebarButton = ref();
const smallScreen = matchMedia('(max-width: 800px)');
const mobile = ref(smallScreen.matches);
const collapsed = ref(false);
const drawer = ref(false);
const showingSidebar = computed(() => mobile.value ? drawer.value : !collapsed.value);
const settings = ref(false);
const library = ref(false);
const citation = ref(null);
const token = ref('');
const credentialError = ref('');
const connecting = ref(false);
const toast = ref();
let noticeTimer;

function notice(text, type = 'success') {
  clearTimeout(noticeTimer);
  toast.value = { text, type };
  noticeTimer = setTimeout(() => { toast.value = null; }, type === 'error' ? 7000 : 3200);
}

function openSidebar(search = false) {
  if (mobile.value) drawer.value = true;
  else collapsed.value = false;
  if (search || mobile.value) nextTick(() => {
    if (search) sidebar.value.focusSearch();
    else document.querySelector('.sidebar .new-chat')?.focus();
  });
}
function closeSidebar() {
  sidebar.value.closeMenu();
  if (mobile.value) drawer.value = false;
  else collapsed.value = true;
  nextTick(() => sidebarButton.value?.focus());
}
function onResize() {
  mobile.value = smallScreen.matches;
  drawer.value = false;
  sidebar.value.closeMenu();
}
function shortcuts(e) {
  if (document.querySelector('dialog[open]') || e.isComposing) return;
  if (e.key === 'Escape' && drawer.value) closeSidebar();
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    openSidebar(true);
  }
  if ((e.ctrlKey || e.metaKey) && e.key === '/' && status.value === 'connected') {
    e.preventDefault();
    showLibrary();
  }
}

// 刷新时只使用当前浏览器历史项中的会话 ID，正文和令牌不写入浏览器存储。
let resumeId = window.history.state?.chatId;
function remember(id) {
  window.history.replaceState({ ...window.history.state, chatId: id || null }, '');
}
watch(() => active.value?.session_id, remember);

const away = ref(false);
function trackScroll() {
  const el = pane.value;
  away.value = Boolean(el && el.scrollHeight - el.scrollTop - el.clientHeight > 84);
}
function bottom() {
  away.value = false;
  nextTick(() => {
    const el = pane.value;
    if (el) el.scrollTop = el.scrollHeight;
  });
}
watch(() => messages.value.at(-1)?.content, () => {
  if (!away.value) bottom();
});
watch(busy, value => { if (!value && !away.value) bottom(); });

async function select(row) {
  drawer.value = false;
  toast.value = null;
  sidebar.value.closeMenu();
  if (row && row.session_id === active.value?.session_id && !refreshRequired.value) return;
  if (busy.value && !loading.value) notice('已停止生成，原会话的输入已保留。');
  if (row) {
    await chat.select(row);
    if (active.value?.session_id === row.session_id) bottom();
  } else {
    if (list.search.value) list.filter('');
    chat.newChat();
    away.value = false;
    await nextTick();
    composer.value.focus();
  }
}
function onChanged(id, updates) {
  if (active.value?.session_id === id) active.value = { ...active.value, ...updates };
}
function chooseExample(example) {
  const draft = question.value.trimEnd();
  const next = draft && !examples.some(item => item.text === draft)
    ? draft + '\n' + example.text : example.text;
  if (next.length > 20000) return notice('问题太长，请精简后再添加示例。', 'error');
  question.value = next;
  nextTick(() => composer.value.focus());
}
function showLibrary(item = null) {
  drawer.value = false;
  sidebar.value.closeMenu();
  citation.value = item;
  library.value = true;
}
function askAbout(item) {
  if (!canSend.value) return;
  const next = articleQuestion(item, question.value);
  library.value = false;
  citation.value = null;
  if (next.length > 20000) return notice('问题太长，请精简后再添加法条。', 'error');
  question.value = next;
  nextTick(() => composer.value.focus());
}
function exportChat() {
  try {
    downloadTranscript(active.value);
    notice('已生成会话 TXT，包含引用与核验提示。');
  } catch {
    notice('无法导出会话，请检查浏览器下载设置。', 'error');
  }
}
async function submit(replaceId) {
  if (!canSend.value) return;
  toast.value = null;
  if (!replaceId) bottom();
  await chat.send(replaceId);
  if (!mobile.value && !busy.value && !loading.value && !drawer.value && !settings.value
    && !replaceId && document.activeElement === document.body) composer.value?.focus();
}
function stop() {
  chat.stop();
  nextTick(() => composer.value.focus());
}

function showSettings() {
  token.value = '';
  credentialError.value = '';
  settings.value = true;
  drawer.value = false;
}
async function connect(value = '') {
  if (connecting.value) return;
  connecting.value = true;
  chat.reset();
  list.search.value = '';
  api.connect(value);
  token.value = '';
  toast.value = null;
  credentialError.value = '';
  const rows = await list.load();
  connecting.value = false;
  if (!rows) {
    if (settings.value) credentialError.value = status.value === 'unauthorized'
      ? '访问令牌无效，请核对后重试。' : list.error.value;
    else if (status.value === 'unauthorized') showSettings();
    return;
  }
  settings.value = false;
  const id = resumeId;
  resumeId = null;
  const match = rows.find(row => row.session_id === id);
  if (match) return select(match);
  // 从第二页以后打开的会话也能在刷新后继续，无需依次加载所有历史。
  if (list.hasMore.value && /^chat_[A-Za-z0-9_-]{1,120}$/.test(id)) {
    return select({ session_id: id, title: '历史会话' });
  }
  remember(null);
}
async function retry() {
  if (status.value === 'unauthorized') return showSettings();
  if (list.fetching.value) return;
  if (refreshRequired.value && active.value) {
    await chat.refresh();
    if (!refreshRequired.value) bottom();
    if (!list.error.value) return;
  }
  const rows = await list.load(list.hasMore.value && Boolean(list.error.value));
  if (rows && !refreshRequired.value) error.value = '';
}

onMounted(() => {
  smallScreen.addEventListener('change', onResize);
  window.addEventListener('keydown', shortcuts);
  connect();
});
onBeforeUnmount(() => {
  smallScreen.removeEventListener('change', onResize);
  window.removeEventListener('keydown', shortcuts);
  clearTimeout(noticeTimer);
  list.reset();
  chat.reset();
});
</script>

<template>
  <div class="layout" :class="{ 'sidebar-visible': showingSidebar }">
    <div v-if="drawer" class="backdrop" aria-hidden="true" @click="closeSidebar"></div>
    <SessionSidebar ref="sidebar" :inert="!showingSidebar" :api="api" :list="list"
      :mobile="mobile" :active-id="active?.session_id" :disabled="busy || loading"
      v-model:pending="pending" v-model:uploading="uploading"
      @select="select" @close="closeSidebar" @notice="notice"
      @retry="retry" @changed="onChanged" @removed="chat.forget" />
    <main :inert="drawer">
      <header class="topbar">
        <button v-if="!showingSidebar || mobile" class="icon-btn sidebar-toggle" ref="sidebarButton"
          aria-label="打开会话列表" aria-controls="sidebar" :aria-expanded="showingSidebar"
          title="打开会话列表" @click="openSidebar()">
          <Menu v-if="mobile" /><PanelLeftOpen v-else />
        </button>
        <h1 :title="active?.title">{{ active?.title || '新会话' }}</h1>
        <button class="find-law" title="查法条（Ctrl / 或 ⌘ /）" aria-haspopup="dialog"
          :disabled="status !== 'connected'" @click="showLibrary()"><BookOpenText />查法条</button>
        <button v-if="active?.messages?.length" class="icon-btn export-btn" title="导出会话（TXT）"
          aria-label="导出会话" :disabled="busy || loading || refreshRequired" @click="exportChat"><Download /></button>
        <button v-if="!showingSidebar || mobile" class="icon-btn" title="新建会话"
          aria-label="新建会话" @click="select()"><SquarePen /></button>
        <button class="settings-btn" :class="status" :disabled="busy || pending || uploading || connecting"
          title="连接设置" :aria-label="labels[status] + '，连接设置'" @click="showSettings">
          <span class="dot"></span><span class="status-label">{{ labels[status] }}</span><Settings />
        </button>
      </header>

      <div class="conversation" :class="{ welcome }">
        <div v-if="welcome" class="greeting">
          <img :src="justice" width="256" height="133" alt="" />
          <h2>今天想咨询什么法律问题？</h2>
        </div>
        <section v-else ref="pane" class="chat-pane" aria-label="对话内容" :aria-busy="busy || loading"
          tabindex="0" @scroll="trackScroll">
          <div v-if="loading && !messages.length" class="state-message" role="status">
            <LoaderCircle class="spin" />正在载入会话…
          </div>
          <div v-else-if="!messages.length" class="state-message">
            {{ refreshRequired ? '暂时无法显示会话内容' : '这个会话还没有消息' }}
          </div>
          <div v-else class="messages content-width">
            <Message v-for="message in messages" :key="[active?.session_id, message.id].join(':')"
              :message="message" :rate="chat.rate" :disabled="!canSend" @regenerate="submit"
              @notice="notice" @inspect="showLibrary" @error="notice($event, 'error')" />
          </div>
        </section>

        <div class="compose-wrap content-width">
          <button v-if="!welcome && away" class="jump-btn" @click="bottom"><ArrowDown />回到最新</button>
          <div v-if="error || refreshRequired || ['unauthorized','offline'].includes(status)"
            class="alert" role="alert">
            <CircleAlert />
            <span>{{ error || (status === 'unauthorized' ? '请先设置访问令牌' :
              refreshRequired ? '会话有更新，请刷新后继续。' : '暂时无法连接服务，请检查网络后重试。') }}</span>
            <button v-if="refreshRequired || status !== 'connected'" class="link-btn"
              :disabled="loading || connecting" @click="retry">
              {{ status === 'unauthorized' ? '设置令牌' : refreshRequired ? '刷新会话' : '重新连接' }}
            </button>
            <button v-else class="icon-btn" aria-label="关闭提示" @click="error = ''"><X /></button>
          </div>
          <Composer ref="composer" v-model="question" :busy="busy" :welcome="welcome"
            :loading="loading" :disabled="!canSend" @submit="submit()" @stop="stop" />
          <div v-if="welcome" class="suggestion-header">
            <span>试试这样问</span>
            <button @click="exampleStart = (exampleStart + 3) % examples.length"><RefreshCw />换一组</button>
          </div>
          <div v-if="welcome" class="suggestions" aria-label="提问示例" aria-live="polite">
            <button v-for="example in suggestions" :key="example.text" @click="chooseExample(example)">
              <component :is="example.icon" /><strong>{{ example.label }}</strong>
              <span>{{ example.text }}</span><ArrowUpRight class="example-arrow" />
            </button>
          </div>
        </div>
      </div>
      <footer>AI 生成的内容仅供参考，不构成法律意见</footer>
    </main>
    <LibraryModal v-if="library" :api="api" :citation="citation" :disabled="!canSend"
      @dismiss="library = false; citation = null" @quote="askAbout" />
    <Modal v-if="settings" title="连接设置" :locked="connecting" @dismiss="settings = false; token = ''">
      <form @submit.prevent="connect(token)">
        <label>访问令牌<input v-model="token" type="password" autocomplete="off" autofocus
          placeholder="未开启身份验证时可留空" /></label>
        <p>令牌仅在当前页面生效。刷新后需要重新输入。</p>
        <p v-if="credentialError" class="form-error" role="alert">{{ credentialError }}</p>
        <div class="dialog-actions">
          <button type="button" class="secondary" :disabled="connecting" @click="settings = false; token = ''">取消</button>
          <button class="primary" :disabled="connecting">{{ connecting ? '连接中…' : '连接' }}</button>
        </div>
      </form>
    </Modal>
    <div v-if="toast" class="toast" :class="toast.type" :role="toast.type === 'error' ? 'alert' : 'status'">
      <CircleAlert v-if="toast.type === 'error'" /><Check v-else />{{ toast.text }}
      <button class="icon-btn" aria-label="关闭提示" @click="toast = null"><X /></button>
    </div>
  </div>
</template>
