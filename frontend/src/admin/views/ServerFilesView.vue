<script setup>
import { computed, onMounted, ref } from 'vue';
import { useAdminI18n } from '../../shared/adminI18n.js';
import { appUrl, bytes } from '../../shared/api.js';
import UiIcon from '../../shared/UiIcon.vue';
import HelpTip from '../../shared/HelpTip.vue';
import { api, ask, notify } from '../state.js';
import ObsFileBrowser from '../components/ObsFileBrowser.vue';
import ObsUpload from '../components/ObsUpload.vue';
import BrowserSettings from '../components/BrowserSettings.vue';

const { tr, date } = useAdminI18n();
const endpoint = '/admin/v1/server-files';
const listing = ref(null);
const selected = ref(null);
const busy = ref(false);
const error = ref('');
const browseObs = ref(false);
const configureBrowser = ref(false);
const cwd = computed(() => listing.value?.cwd ?? '');
const parent = computed(() => cwd.value.split('/').slice(0, -1).join('/'));
const here = (name) => [cwd.value, name].filter(Boolean).join('/');

const download = computed(() =>
  selected.value && !selected.value.directory
    ? appUrl(
        endpoint +
          '/download?' +
          new URLSearchParams({
            path: here(selected.value.name),
            instance: listing.value.instance,
          }),
      )
    : '',
);

async function list(path, instance) {
  const query = new URLSearchParams({ path });
  if (instance) query.set('instance', instance);
  listing.value = await api('GET', endpoint + '?' + query);
  selected.value = null;
}

async function interact(action) {
  if (busy.value) return;
  busy.value = true;
  error.value = '';
  try {
    await action();
  } catch (exception) {
    error.value = exception.message;
  } finally {
    busy.value = false;
  }
}

const navigate = (path) => interact(() => list(path, listing.value?.instance));
const refresh = () => interact(() => list(cwd.value));

async function mutate(suffix, data, message) {
  const instance = listing.value.instance;
  await interact(async () => {
    await api('POST', endpoint + suffix, { ...data, instance });
    notify(tr(message));
    await list(cwd.value, instance);
  });
}

async function transfer(operation) {
  const source = here(selected.value.name);
  const values = await ask(tr(operation === 'cp' ? '复制到' : '移动到'), [
    { name: 'destination', label: tr('目标相对路径'), value: source, required: true },
  ]);
  if (values) {
    await mutate(
      '/operation',
      { operation, path: source, destination: values.destination.trim() },
      operation === 'cp' ? '文件已复制' : '文件已移动',
    );
  }
}

async function newFolder() {
  const values = await ask(tr('新建文件夹'), [
    { name: 'name', label: tr('文件夹名称'), required: true },
  ]);
  if (values) {
    await mutate(
      '/operation',
      { operation: 'mkdir', path: here(values.name.trim()) },
      '文件夹已创建',
    );
  }
}

function obsImported() {
  notify(tr('文件已下载到服务器'));
  void navigate(cwd.value);
}

async function install() {
  const path = here(selected.value.name);
  const values = await ask(tr('启用此 7-Zip 版本'), [
    { name: 'dll', label: tr('Windows 配套 DLL 的相对路径（可选）') },
  ]);
  if (values) {
    await mutate('/sevenzip', { path, dll: values.dll.trim() || null }, '7-Zip 已启用');
  }
}

onMounted(refresh);
</script>

<template>
  <section id="page-server-files" class="card card-body stack server-files">
    <div class="row server-actions">
      <button :disabled="!cwd || busy" @click="navigate(parent)">
        {{ tr('上一级') }}
      </button>
      <button :disabled="busy" @click="refresh">{{ tr('刷新') }}</button>
      <button :disabled="!listing || busy" @click="newFolder">{{ tr('新建文件夹') }}</button>
      <button :disabled="!listing?.obs_import || busy" @click="browseObs = true">
        {{ tr('从文件床拉取') }}
      </button>
      <ObsUpload
        folder="releases"
        :disabled="busy || !listing"
        :configured="listing?.obs_import"
        :enabled="listing?.obs_upload"
      />
      <HelpTip :text="tr('文件床由部署方配置，路径相对于指定的 OBS 前缀。')" />
      <button class="browser-settings" @click="configureBrowser = true">
        {{ tr('无头浏览器') }}
      </button>
    </div>
    <p v-if="error" class="feedback bad" role="alert">{{ error }}</p>
    <template v-if="listing">
      <div class="row server-location">
        <code :title="listing.directory">{{ listing.directory }}</code>
        <span class="muted">{{ tr('实例') }} {{ listing.instance.slice(0, 8) }}</span>
      </div>
      <div class="row server-actions">
        <button :disabled="!selected || busy" @click="transfer('cp')">{{ tr('复制到') }}</button>
        <button :disabled="!selected || busy" @click="transfer('mv')">{{ tr('移动到') }}</button>
        <a v-if="download && !busy" :href="download" class="server-download">
          <UiIcon name="download" :size="16" />{{ tr('下载文件') }}
        </a>
        <button
          class="primary"
          :disabled="!download || !listing.sevenzip_install || busy"
          @click="install"
        >
          {{ tr('启用此 7-Zip 版本') }}
        </button>
        <HelpTip :text="tr('通过文件床发布者的摘要校验后才会启用，无需重启。')" />
        <span v-if="listing.sevenzip_active" class="muted">{{ tr('托管 7-Zip 已启用') }}</span>
      </div>
      <div v-if="listing.entries.length" class="table-wrap">
        <table>
          <thead>
            <tr>
              <th scope="col">{{ tr('名称') }}</th>
              <th scope="col">{{ tr('大小') }}</th>
              <th scope="col">{{ tr('修改时间') }}</th>
              <th scope="col">{{ tr('操作') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="entry in listing.entries"
              :key="entry.name"
              :class="{ 'server-selected': entry.name === selected?.name }"
            >
              <td>
                <button
                  class="server-file-name"
                  :aria-pressed="selected?.name === entry.name"
                  :disabled="busy"
                  @click="selected = entry"
                  @dblclick="entry.directory && navigate(here(entry.name))"
                >
                  <UiIcon :name="entry.directory ? 'folder' : 'file'" :size="19" />
                  <span>{{ entry.name }}</span>
                </button>
              </td>
              <td>{{ entry.directory ? '—' : bytes(entry.size) }}</td>
              <td>{{ date(entry.modified) }}</td>
              <td>
                <button
                  v-if="entry.directory"
                  :disabled="busy"
                  :aria-label="tr('打开目录 {name}', { name: entry.name })"
                  @click="navigate(here(entry.name))"
                >
                  {{ tr('打开目录') }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="empty">{{ tr('此目录暂无文件') }}</p>
    </template>
  </section>
  <BrowserSettings v-model="configureBrowser" :allow-upload="listing?.obs_upload" />
  <ObsFileBrowser
    v-model="browseObs"
    :allow-upload="listing?.obs_upload"
    :instance="listing?.instance"
    :destination="cwd"
    @imported="obsImported"
  />
</template>

<style scoped>
.browser-settings {
  margin-inline-start: auto;
}
.server-actions,
.server-location {
  flex-wrap: wrap;
}
.server-location {
  min-width: 0;
  justify-content: space-between;
}
.server-location code {
  overflow-wrap: anywhere;
  font-size: 0.9rem;
}
.server-download,
.server-file-name {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
}
.server-file-name {
  text-align: left;
  background: transparent;
  border-color: transparent;
}
.server-selected {
  background: var(--hover-wash);
}
</style>
