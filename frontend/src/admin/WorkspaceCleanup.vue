<script setup>
import { onMounted, ref } from 'vue';
import { useAdminI18n } from '../shared/adminI18n.js';
import HelpTip from '../shared/HelpTip.vue';
import { api, confirm, notify, run } from './state.js';

const { tr } = useAdminI18n();
const emit = defineEmits(['cleaned']);
const route = '/admin/v1/resources/workspace-cleanup';
const policy = ref(null);
const busy = ref(false);
const scope = ref('expired');
const result = ref(null);

async function load() {
  await run(async () => {
    policy.value = await api('GET', route);
  });
}
async function save() {
  busy.value = true;
  try {
    await run(async () => {
      policy.value = await api('PATCH', route, policy.value);
      notify(tr('清理设置已保存'));
    });
  } finally {
    busy.value = false;
  }
}
async function clean() {
  const selected = scope.value;
  if (
    !(await confirm(
      tr('清理机器工作区'),
      selected === 'idle'
        ? tr(
            '清理所有空闲机器工作区，包括尚未到期的工作台？任务记录会保留，工作台和文件下载将失效。',
          )
        : tr('清理已到期的机器工作区？任务记录和文件树快照会保留。'),
    ))
  )
    return;
  busy.value = true;
  try {
    await run(async () => {
      result.value = await api('POST', route, { scope: selected });
      emit('cleaned');
    });
  } finally {
    busy.value = false;
  }
}
onMounted(load);
</script>

<template>
  <section id="workspace-cleanup" class="card">
    <header class="card-head">
      <div class="heading-line">
        <h2>{{ tr('机器工作区清理') }}</h2>
        <HelpTip
          :text="
            tr(
              '只清理机器任务的工作区文件。正在排队、执行或续聊的任务会保留。任务详情和文件树快照保留至任务历史过期。',
            )
          "
        />
      </div>
    </header>
    <div class="card-body stack">
      <div class="row">
        <label for="workspace-cleanup-scope">{{ tr('清理范围') }}</label>
        <select id="workspace-cleanup-scope" v-model="scope" :disabled="busy">
          <option value="expired">{{ tr('已到期工作区') }}</option>
          <option value="idle">{{ tr('所有空闲机器工作区') }}</option>
        </select>
        <button class="danger" :disabled="busy" @click="clean">{{ tr('立即清理') }}</button>
      </div>
      <p v-if="result" class="feedback" :class="{ bad: result.failed > 0 }" role="status">
        {{ tr('已清理 {cleaned} 个，跳过 {skipped} 个，失败 {failed} 个', result) }}
      </p>
      <form v-if="policy" class="stack" @submit.prevent="save">
        <div class="heading-line">
          <label class="row">
            <input v-model="policy.auto_cleanup" type="checkbox" :disabled="busy" />
            {{ tr('自动清理') }}
          </label>
          <HelpTip
            :text="
              tr('关闭后暂停定时删除工作区和任务历史。空闲时长用于新建或续期。到期工作台仍会失效。')
            "
          />
        </div>
        <div class="field-grid">
          <div class="field">
            <label for="workspace-machine-idle">{{ tr('纯机器工作区空闲秒数') }}</label>
            <input
              id="workspace-machine-idle"
              v-model="policy.machine_idle_seconds"
              type="number"
              min="60"
              max="2592000"
              step="1"
              :disabled="busy"
              required
            />
          </div>
          <div class="field">
            <label for="workspace-tmp-idle">{{ tr('浏览器工作台空闲秒数') }}</label>
            <input
              id="workspace-tmp-idle"
              v-model="policy.tmp_idle_seconds"
              type="number"
              min="60"
              max="2592000"
              step="1"
              :disabled="busy"
              required
            />
          </div>
        </div>
        <div class="row">
          <button class="primary" :disabled="busy">{{ tr('保存清理设置') }}</button>
        </div>
      </form>
      <button v-else @click="load">{{ tr('加载清理设置') }}</button>
    </div>
  </section>
</template>
