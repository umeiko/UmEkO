<script setup>
import { computed, ref, watch } from 'vue';
import UiIcon from '../../shared/UiIcon.vue';
import UiModal from '../../shared/UiModal.vue';
import { useAdminI18n } from '../../shared/adminI18n.js';
import { bytes } from '../../shared/api.js';
import { api } from '../state.js';
import ObsUpload from './ObsUpload.vue';

const props = defineProps({
  modelValue: Boolean,
  instance: String,
  destination: String,
  pickOnly: Boolean,
  allowUpload: Boolean,
});
const emit = defineEmits(['update:modelValue', 'imported', 'picked']);
const { tr, date } = useAdminI18n();
const endpoint = '/admin/v1/server-files';
const folder = ref('');
const entries = ref([]);
const cursor = ref(null);
const key = ref('');
const filename = ref('');
const preview = ref(null);
const folderBusy = ref(false);
const previewBusy = ref(false);
const importing = ref(false);
const folderError = ref('');
const previewError = ref('');
const importError = ref('');
let folderRequest = 0;
let previewRequest = 0;
const currentPreview = computed(() => (preview.value?.key === key.value ? preview.value : null));
const parent = computed(() => folder.value.split('/').slice(0, -1).join('/'));
const reason = {
  unsupported: '此格式仅显示文件信息。',
  too_large: '图片超过预览大小上限，可以直接拉取。',
  invalid_content: '文件内容无法安全预览，可以直接拉取。',
};

function query(params) {
  return new URLSearchParams(props.instance ? { ...params, instance: props.instance } : params);
}

async function loadFolder(path, more = null) {
  const request = ++folderRequest;
  folderBusy.value = true;
  folderError.value = '';
  if (!more) {
    folder.value = path;
    entries.value = [];
    cursor.value = null;
  }
  try {
    const params = query(more ? { folder: path, cursor: more } : { folder: path });
    const result = await api('GET', endpoint + '/obs?' + params);
    if (request !== folderRequest) return;
    entries.value = more ? [...entries.value, ...result.entries] : result.entries;
    cursor.value = result.next_cursor;
  } catch (error) {
    if (request === folderRequest) folderError.value = error.message;
  } finally {
    if (request === folderRequest) folderBusy.value = false;
  }
}

async function openFile(value = key.value) {
  const selected = value;
  if (!selected.trim()) return;
  const request = ++previewRequest;
  if (key.value !== selected) filename.value = '';
  key.value = selected;
  preview.value = null;
  previewBusy.value = true;
  previewError.value = '';
  importError.value = '';
  try {
    const result = await api('GET', endpoint + '/obs/preview?' + query({ key: selected }));
    if (request === previewRequest) preview.value = result;
  } catch (error) {
    if (request === previewRequest) previewError.value = error.message;
  } finally {
    if (request === previewRequest) previewBusy.value = false;
  }
}

function showUploaded(receipt) {
  filename.value = '';
  void loadFolder(receipt.key.split('/').slice(0, -1).join('/'));
  void openFile(receipt.key);
}

async function importSelected() {
  const selected = key.value;
  if (!selected.trim() || importing.value) return;
  if (props.pickOnly) {
    emit('picked', selected);
    emit('update:modelValue', false);
    return;
  }
  const name = filename.value.trim() || selected.split('/').at(-1);
  const path = [props.destination, name].filter(Boolean).join('/');
  importing.value = true;
  importError.value = '';
  try {
    await api('POST', endpoint + '/import-obs', { instance: props.instance, key: selected, path });
    emit('imported');
    emit('update:modelValue', false);
  } catch (error) {
    importError.value = error.message;
  } finally {
    importing.value = false;
  }
}

watch(
  () => props.modelValue,
  (opened) => {
    if (opened) {
      key.value = '';
      filename.value = '';
      preview.value = null;
      previewError.value = '';
      importError.value = '';
      previewBusy.value = false;
      void loadFolder('');
    } else {
      folderRequest++;
      previewRequest++;
    }
  },
  { immediate: true },
);
</script>

<template>
  <UiModal
    wide
    :model-value="modelValue"
    :title="tr('文件床浏览与预览')"
    :aria-label="tr('文件床浏览与预览')"
    :busy="importing"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="obs-browser">
      <section class="obs-list" :aria-label="tr('文件床目录')">
        <div class="row obs-location">
          <button :disabled="!folder || folderBusy || importing" @click="loadFolder(parent)">
            {{ tr('上一级') }}
          </button>
          <code :title="'/' + folder">/{{ folder }}</code>
          <ObsUpload
            compact
            configured
            :folder="folder"
            :disabled="folderBusy || importing"
            :enabled="allowUpload"
            @uploaded="showUploaded"
          />
        </div>
        <p v-if="folderError" class="feedback bad" role="alert">{{ folderError }}</p>
        <ul v-if="entries.length" class="obs-entries">
          <li v-for="entry in entries" :key="(entry.directory ? 'folder:' : 'file:') + entry.key">
            <button
              type="button"
              :class="{ active: !entry.directory && key === entry.key }"
              :disabled="importing || (entry.directory && folderBusy)"
              :aria-label="
                entry.directory ? tr('打开目录 {name}', { name: entry.name }) : entry.name
              "
              @click="entry.directory ? loadFolder(entry.key) : openFile(entry.key)"
            >
              <UiIcon :name="entry.directory ? 'folder' : 'file'" :size="16" />
              <span>{{ entry.name }}</span>
              <small v-if="!entry.directory && entry.size !== null">{{ bytes(entry.size) }}</small>
            </button>
          </li>
        </ul>
        <button
          v-if="cursor"
          :disabled="folderBusy || importing"
          @click="loadFolder(folder, cursor)"
        >
          {{ tr('加载更多') }}
        </button>
        <p v-if="folderBusy" class="muted" role="status">{{ tr('正在读取目录…') }}</p>
        <p v-else-if="!entries.length && !folderError && !cursor" class="muted">
          {{ tr('此目录暂无文件') }}
        </p>
      </section>

      <section class="stack obs-preview" :aria-label="tr('文件床内容预览')">
        <form class="stack" @submit.prevent="openFile()">
          <label :for="pickOnly ? 'obs-pick-key' : 'obs-key'">{{ tr('OBS 对象相对路径') }}</label>
          <div class="row obs-key-row">
            <input
              :id="pickOnly ? 'obs-pick-key' : 'obs-key'"
              v-model="key"
              required
              :disabled="importing"
            />
            <button :disabled="!key.trim() || importing">{{ tr('预览') }}</button>
          </div>
        </form>
        <p v-if="previewBusy" class="muted" role="status">{{ tr('正在读取文件预览…') }}</p>
        <p v-else-if="previewError" class="feedback bad" role="alert">{{ previewError }}</p>
        <template v-else-if="currentPreview">
          <div class="row muted obs-meta">
            <span>{{ bytes(currentPreview.size) }}</span>
            <span v-if="currentPreview.modified">{{ date(currentPreview.modified) }}</span>
            <span v-if="currentPreview.truncated && currentPreview.kind === 'text'">
              {{ tr('仅显示前 64 KiB') }}
            </span>
          </div>
          <pre v-if="currentPreview.kind === 'text'">{{ currentPreview.content }}</pre>
          <img
            v-else-if="currentPreview.kind === 'image'"
            :src="currentPreview.content"
            :alt="currentPreview.key"
          />
          <p v-else class="muted">{{ tr(reason[currentPreview.reason]) }}</p>
        </template>
        <template v-if="!pickOnly">
          <label for="obs-filename">{{ tr('本地文件名（留空沿用原名）') }}</label>
          <input id="obs-filename" v-model="filename" :disabled="importing" />
        </template>
        <p v-if="importError" class="feedback bad" role="alert">{{ importError }}</p>
      </section>
    </div>
    <template #footer>
      <button :disabled="importing" @click="emit('update:modelValue', false)">
        {{ tr('取消') }}
      </button>
      <button class="primary" :disabled="!key.trim() || importing" @click="importSelected">
        {{ pickOnly ? tr('选择此内核') : importing ? tr('正在拉取…') : tr('拉取到当前目录') }}
      </button>
    </template>
  </UiModal>
</template>

<style scoped>
.obs-browser {
  display: grid;
  grid-template-columns: minmax(210px, 1fr) minmax(0, 2fr);
  gap: 18px;
}
.obs-list {
  min-width: 0;
  border-right: 1px solid var(--line);
  padding-right: 14px;
}
.obs-location,
.obs-meta {
  gap: 8px;
  flex-wrap: wrap;
}
.obs-location code {
  flex: 1;
  min-width: 0;
  overflow-wrap: anywhere;
}
.obs-entries {
  list-style: none;
  margin: 10px 0;
  padding: 0;
  max-height: 50vh;
  overflow: auto;
}
.obs-entries button {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
  text-align: left;
  background: transparent;
  border-color: transparent;
}
.obs-entries button.active {
  background: var(--hover-wash);
  border-color: var(--line);
}
.obs-entries button span {
  flex: 1;
  min-width: 0;
  overflow-wrap: anywhere;
}
.obs-entries button small {
  color: var(--muted);
  white-space: nowrap;
}
.obs-key-row input {
  flex: 1;
  min-width: 0;
}
.obs-preview pre {
  margin: 0;
  padding: 12px;
  max-height: 44vh;
  overflow: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  background: var(--sidebar);
  border: 1px solid var(--line);
  border-radius: 8px;
}
.obs-preview img {
  display: block;
  max-width: 100%;
  max-height: 44vh;
  object-fit: contain;
  margin: 0 auto;
}
@media (max-width: 670px) {
  .obs-browser {
    grid-template-columns: minmax(0, 1fr);
  }
  .obs-list {
    border-right: 0;
    border-bottom: 1px solid var(--line);
    padding: 0 0 12px;
  }
  .obs-entries {
    max-height: 22vh;
  }
}
</style>
