<script setup>
import { computed, ref, watch } from 'vue';
import UiModal from '../../shared/UiModal.vue';
import HelpTip from '../../shared/HelpTip.vue';
import { useAdminI18n } from '../../shared/adminI18n.js';
import { api, notify } from '../state.js';
import ObsFileBrowser from './ObsFileBrowser.vue';

const props = defineProps({ modelValue: Boolean, allowUpload: Boolean });
const emit = defineEmits(['update:modelValue']);
const { tr } = useAdminI18n();
const endpoint = '/admin/v1/browser';
const current = ref(null);
const source = ref('auto');
const enabled = ref(false);
const localPath = ref('');
const member = ref('');
const objectKey = ref('');
const example = computed(() =>
  JSON.stringify(
    { [objectKey.value.trim() || 'releases/chromium.zip']: tr('替换为上传文件的 64 位 SHA-256') },
    null,
    2,
  ),
);
const picking = ref(false);
const busy = ref('');
const error = ref('');
const result = ref(null);
let generation = 0;
const payload = computed(() => ({
  enabled: enabled.value,
  obs_key: source.value === 'obs' ? objectKey.value.trim() : '',
  executable_path:
    source.value === 'obs'
      ? member.value.trim()
      : source.value === 'local'
        ? localPath.value.trim()
        : '',
}));
const valid = computed(
  () =>
    current.value &&
    (source.value === 'auto' ||
      (source.value === 'obs' ? payload.value.obs_key : payload.value.executable_path)),
);

watch([source, localPath, objectKey, member], () => {
  error.value = '';
  result.value = null;
});

async function operate(action) {
  if (busy.value) return;
  const attempt = ++generation;
  const testedHash = result.value?.sha256;
  busy.value = action;
  error.value = '';
  if (action !== 'save') result.value = null;
  try {
    if (action === 'load') {
      current.value = null;
      const data = await api('GET', endpoint);
      if (attempt !== generation) return;
      source.value = data.obs_key ? 'obs' : data.executable_path ? 'local' : 'auto';
      enabled.value = data.enabled;
      objectKey.value = data.obs_key;
      member.value = data.obs_key ? data.executable_path : '';
      localPath.value = data.obs_key ? '' : data.executable_path;
      current.value = data;
    } else if (action === 'test') {
      let probe = await api('POST', endpoint + '/probe', payload.value);
      while (probe.status === 'running' && attempt === generation) {
        await new Promise((resolve) => setTimeout(resolve, 1200));
        if (attempt !== generation) return;
        probe = await api('GET', endpoint + '/probe/' + encodeURIComponent(probe.id));
      }
      if (attempt !== generation) return;
      if (probe.status === 'failed') error.value = tr(probe.error);
      else result.value = probe;
    } else {
      const body = { ...payload.value };
      if (body.enabled && testedHash) body.expected_sha256 = testedHash;
      await api('PUT', endpoint, body);
      notify(tr('浏览器配置已保存，下一轮对话生效。'));
      emit('update:modelValue', false);
    }
  } catch (exception) {
    if (attempt === generation) error.value = exception.message;
  } finally {
    if (attempt === generation) busy.value = '';
  }
}

watch(
  () => props.modelValue,
  (opened) => {
    if (opened) void operate('load');
    else {
      generation++;
      busy.value = '';
    }
  },
);
</script>

<template>
  <UiModal
    :model-value="modelValue"
    :title="tr('无头浏览器')"
    :aria-label="tr('无头浏览器')"
    :busy="busy === 'save'"
    initial-focus=".modal-header > button"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <template #help>
      <HelpTip
        :text="
          tr(
            '保存后新任务和已有会话的下一轮生效。仍需在工具权限中允许 playwright_browser。测试只渲染本地页面。',
          )
        "
      />
    </template>
    <div class="stack browser-config">
      <template v-if="current">
        <div class="row status-row">
          <label class="row"
            ><input id="browser-enabled" v-model="enabled" type="checkbox" :disabled="!!busy" />{{
              tr('启用浏览器工具')
            }}</label
          >
          <span class="muted"
            >{{ tr('实例') }} {{ current.instance.slice(0, 8) }} ·
            {{ tr(current.sandbox ? '沙箱已开启' : '沙箱已关闭') }}</span
          >
        </div>
        <p v-if="!current.dependencies_installed" class="feedback bad">
          {{ tr('服务镜像缺少 browser 可选依赖，请安装 Playwright 和 cryptography。') }}
        </p>
        <label for="browser-source">{{ tr('内核来源') }}</label>
        <select id="browser-source" v-model="source" :disabled="!!busy">
          <option value="auto">{{ tr('Playwright 默认内核') }}</option>
          <option value="local">{{ tr('容器内已有路径') }}</option>
          <option value="obs">{{ tr('文件床按需加载') }}</option>
        </select>
        <template v-if="source === 'local'">
          <label for="chrome-path">{{ tr('Chrome 可执行文件绝对路径') }}</label>
          <input
            id="chrome-path"
            v-model="localPath"
            :disabled="!!busy"
            placeholder="/usr/bin/chromium"
          />
          <details>
            <summary>{{ tr('允许的安装目录') }}</summary>
            <code v-for="directory in current.allowed_directories" :key="directory">{{
              directory
            }}</code>
          </details>
        </template>
        <template v-if="source === 'obs'">
          <div class="row">
            <label for="browser-key">{{ tr('OBS 对象相对路径') }}</label>
            <HelpTip
              :text="
                tr(
                  '建议使用带依赖文件的完整压缩包。各实例首次使用时自动下载，核对 SHA-256 后用 7-Zip 解压并缓存。',
                )
              "
            />
          </div>
          <div class="row key-row">
            <input
              id="browser-key"
              v-model="objectKey"
              :disabled="!!busy"
              placeholder="releases/chromium.zip"
            />
            <button :disabled="!!busy || !current.filebed_configured" @click="picking = true">
              {{ tr('浏览文件床') }}
            </button>
          </div>
          <p v-if="!current.filebed_configured" class="feedback bad">
            {{ tr('未配置运维文件床。') }}
          </p>
          <label for="browser-member">{{ tr('包内可执行文件路径（留空自动查找）') }}</label>
          <input
            id="browser-member"
            v-model="member"
            :disabled="!!busy"
            placeholder="chrome-headless-shell"
          />
          <details>
            <summary>{{ tr('发布者批准清单') }} · {{ current.approval_key }}</summary>
            <p>
              {{ tr('由文件床发布者在运维前缀下维护。每个对象对应一个摘要，更新时保留其他条目。') }}
            </p>
            <pre>{{ example }}</pre>
          </details>
          <code v-if="current.sha256 && current.obs_key === payload.obs_key"
            >{{ tr('已保存版本') }} · SHA-256 {{ current.sha256 }}</code
          >
        </template>
      </template>
      <p v-if="busy" role="status" class="muted">
        {{ busy === 'test' ? tr('正在准备内核并测试启动…') : tr('正在处理…') }}
      </p>
      <p v-if="error" role="alert" class="feedback bad">{{ error }}</p>
      <div v-if="result" class="probe-result" role="status">
        <strong>{{ tr('测试通过') }} · Chromium {{ result.version }}</strong>
        <span>{{ tr('实例') }} {{ result.instance.slice(0, 8) }}</span>
        <code v-if="result.executable_path">{{ result.executable_path }}</code>
        <code v-if="result.sha256">SHA-256 {{ result.sha256 }}</code>
      </div>
    </div>
    <template #footer>
      <button
        v-if="current"
        class="probe"
        :disabled="!!busy || !valid || !current.dependencies_installed"
        @click="operate('test')"
      >
        {{ tr('测试启动') }}
      </button>
      <button :disabled="busy === 'save'" @click="emit('update:modelValue', false)">
        {{ tr('取消') }}
      </button>
      <button class="primary" :disabled="!!busy || !valid" @click="operate('save')">
        {{ tr('保存') }}
      </button>
    </template>
  </UiModal>
  <ObsFileBrowser
    v-if="picking"
    v-model="picking"
    pick-only
    :allow-upload="allowUpload"
    @picked="objectKey = $event"
  />
</template>

<style scoped>
.status-row {
  justify-content: space-between;
  flex-wrap: wrap;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--line);
}
.browser-config label {
  font-weight: 600;
}
.browser-config code {
  display: block;
  font-size: 0.9rem;
  overflow-wrap: anywhere;
}
.browser-config summary {
  cursor: pointer;
  overflow-wrap: anywhere;
}
.browser-config pre {
  padding: 10px;
  margin-bottom: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  background: var(--hover-wash);
  border-radius: 8px;
}
.key-row input {
  flex: 1;
  min-width: 0;
}
.probe {
  margin-inline-end: auto;
}
.probe-result {
  display: grid;
  gap: 6px;
  padding: 12px;
  border-radius: 8px;
  background: var(--hover-wash);
}
</style>
