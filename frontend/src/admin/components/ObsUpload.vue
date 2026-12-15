<script setup>
import { computed, ref } from 'vue';
import UiIcon from '../../shared/UiIcon.vue';
import UiModal from '../../shared/UiModal.vue';
import { useAdminI18n } from '../../shared/adminI18n.js';
import { bytes } from '../../shared/api.js';
import { copyText } from '../../shared/clipboard.js';
import { api } from '../state.js';

const props = defineProps({
  folder: String,
  configured: Boolean,
  enabled: Boolean,
  compact: Boolean,
  disabled: Boolean,
});
const emit = defineEmits(['uploaded']);
const { tr } = useAdminI18n();
const open = ref(false);
const picker = ref(null);
const selected = ref(null);
const path = ref('');
const dragging = ref(false);
const busy = ref(false);
const sent = ref(0);
const error = ref('');
const receipt = ref(null);
const copied = ref('');
const writable = computed(() => props.configured && props.enabled);

function show() {
  selected.value = null;
  path.value = '';
  error.value = '';
  receipt.value = null;
  copied.value = '';
  dragging.value = false;
  open.value = true;
}

function choose(files) {
  dragging.value = false;
  if (busy.value || !files?.length) return;
  selected.value = null;
  path.value = '';
  const [file, extra] = files;
  picker.value.value = '';
  if (extra) {
    error.value = tr('请一次选择一个文件');
  } else if (!file.size || file.size > 500 * 1024 * 1024) {
    error.value = tr('请选择非空且不超过 500 MiB 的文件');
  } else {
    selected.value = file;
    path.value = [props.folder, file.name].filter(Boolean).join('/');
    error.value = '';
  }
}

async function upload() {
  if (!writable.value || !selected.value || busy.value) return;
  const parts = path.value.split('/');
  if (
    parts.some((part) => !part || part === '.' || part === '..' || /[%\\:<>|"*?]|[ .]$/.test(part))
  ) {
    error.value = tr('文件床对象路径无效');
    return;
  }
  busy.value = true;
  sent.value = 0;
  error.value = '';
  try {
    const target = '/admin/v1/server-files/obs/' + parts.map(encodeURIComponent).join('/');
    receipt.value = await api('PUT', target, selected.value, (loaded) => {
      sent.value = loaded;
    });
    emit('uploaded', receipt.value);
  } catch (exception) {
    error.value = exception.message;
  } finally {
    busy.value = false;
  }
}

async function copyDigest() {
  try {
    await copyText(receipt.value.sha256);
    copied.value = tr('已复制');
  } catch {
    copied.value = tr('复制失败');
  }
}
</script>

<template>
  <button
    type="button"
    class="upload-trigger"
    :disabled="disabled || busy"
    :aria-label="tr('上传到文件床')"
    @click="show"
  >
    <UiIcon name="upload" :size="16" />
    {{ compact ? tr('上传') : tr('上传到文件床') }}
  </button>
  <Teleport to="body">
    <UiModal
      v-model="open"
      :title="tr('上传到文件床')"
      :aria-label="tr('上传到文件床')"
      :busy="busy"
      initial-focus=".drop-zone"
      @closed="selected = null"
      @dragover.prevent
      @drop.prevent
    >
      <div v-if="!writable" class="stack upload-info">
        <strong>{{ configured ? tr('文件床上传未开启') : tr('文件床未配置') }}</strong>
        <span v-if="!configured">{{ tr('请先配置 OBS 存储桶、运维前缀和访问凭据。') }}</span>
        <span>{{ tr('请部署方授予运维目录写入权限，并按部署方式开启上传。') }}</span>
        <div>{{ tr('独立部署') }} <code>UMEKO_ADMIN_FILES_OBS_UPLOAD=true</code></div>
        <div>{{ tr('嵌入部署') }} <code>AdminFilebed(allow_upload=True)</code></div>
      </div>
      <div v-else-if="receipt" class="stack upload-info" role="status">
        <strong class="row"
          ><UiIcon name="check" :size="18" />{{ tr('已上传') }} · {{ bytes(receipt.size) }}</strong
        >
        <code>{{ receipt.key }}</code>
        <div class="row between">
          <strong>SHA-256</strong>
          <button type="button" class="upload-trigger" @click="copyDigest">
            <UiIcon name="copy" :size="16" />{{ copied || tr('复制摘要') }}
          </button>
        </div>
        <code>{{ receipt.sha256 }}</code>
      </div>
      <div v-else class="stack">
        <input
          ref="picker"
          type="file"
          hidden
          :disabled="busy"
          @change="choose($event.target.files)"
        />
        <button
          type="button"
          class="drop-zone"
          :class="{ dragging }"
          :disabled="busy"
          @click="picker.click()"
          @dragover.prevent="dragging = true"
          @dragleave="dragging = false"
          @drop.prevent="choose($event.dataTransfer.files)"
        >
          <UiIcon :name="selected ? 'file' : 'upload'" :size="26" />
          <strong>{{ selected?.name || tr('拖放文件到这里，或点击选择') }}</strong>
          <span class="muted">{{
            selected ? bytes(selected.size) : tr('单个文件，最大 500 MiB')
          }}</span>
        </button>
        <label v-if="selected" class="upload-path">
          {{ tr('对象相对路径（同名将覆盖）') }}
          <input
            v-model="path"
            type="text"
            :disabled="busy"
            spellcheck="false"
            @keydown.enter.prevent="upload"
          />
        </label>
        <div v-if="busy" role="status">
          <div class="row between">
            <span>{{ sent >= selected.size ? tr('正在写入文件床…') : tr('正在上传…') }}</span>
            <span>{{ Math.floor((sent / selected.size) * 100) }}%</span>
          </div>
          <progress :max="selected.size" :value="sent" :aria-label="tr('正在上传…')" />
        </div>
        <p v-if="error" class="feedback bad" role="alert">{{ error }}</p>
      </div>
      <template #footer>
        <button type="button" :disabled="busy" @click="open = false">
          {{ receipt || !writable ? tr('关闭') : tr('取消') }}
        </button>
        <button
          v-if="writable && !receipt"
          type="button"
          class="primary"
          :disabled="busy || !selected || !path"
          @click="upload"
        >
          {{ busy ? tr('正在上传…') : tr('上传') }}
        </button>
      </template>
    </UiModal>
  </Teleport>
</template>

<style scoped>
.upload-trigger {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.upload-info,
.drop-zone strong {
  overflow-wrap: anywhere;
  white-space: normal;
}
.drop-zone {
  display: grid;
  justify-items: center;
  gap: 8px;
  width: 100%;
  height: auto;
  padding: 24px 16px;
  border: 1px dashed var(--line-strong);
  background: var(--sidebar);
}
.drop-zone > * {
  pointer-events: none;
}
.drop-zone svg {
  color: var(--accent);
}
.drop-zone.dragging,
.drop-zone:hover {
  border-color: var(--accent);
  background: var(--hover-wash);
}
.upload-path {
  display: grid;
  gap: 6px;
}
progress {
  width: 100%;
  accent-color: var(--accent);
}
</style>
