<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type { AdminConfigResponseDTO, ModelProfileInput, ModelProfileStatusDTO } from '@/types/admin'

const emit = defineEmits<{ selected: [config: AdminConfigResponseDTO] }>()
const data = ref<AdminConfigResponseDTO | null>(null)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const web = ref('')
const qq = ref('')
const rounds = ref<number | ''>('')
const chatgptEffort = ref('')
const apiEffort = ref('')
const calibration = ref<boolean | null>(null)
const editor = ref<ModelProfileInput | null>(null)
const editing = ref(false)
const available = computed(() => data.value?.model_profiles.filter(p => p.ready) ?? [])
const selectedProfiles = computed(() => available.value.filter(p => p.id === web.value || p.id === qq.value))
const chatgptEfforts = computed(() => [...new Set(selectedProfiles.value
  .filter(p => p.provider === 'chatgpt-plan')
  .flatMap(p => p.supported_reasoning_efforts))])
const apiEfforts = computed(() => [...new Set(selectedProfiles.value
  .filter(p => p.provider !== 'chatgpt-plan')
  .flatMap(p => p.supported_reasoning_efforts))])

function hydrate(res: AdminConfigResponseDTO) {
  data.value = res
  const m = res.config.models
  const current = m.web_model_id ?? res.effective_models.web.profile_id
  web.value = available.value.find(p => p.id === current)?.id ?? ''
  qq.value = m.onebot_model_id ?? ''
  rounds.value = m.max_tool_rounds ?? ''
  chatgptEffort.value = m.reasoning_effort ?? ''
  apiEffort.value = m.api_reasoning_effort ?? ''
  calibration.value = m.answer_calibration_enabled
  if (!res.catalog_revision) error.value = res.effective_models.web.error ?? '无法读取模型配置文件'
}

async function run(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  notice.value = error.value = ''
  try {
    await action()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = false
  }
}

function load() {
  void run(async () => hydrate(await adminApi.getConfig()))
}

function save() {
  const revision = data.value?.catalog_revision
  if (!revision || !web.value) return
  void run(async () => {
    hydrate(await adminApi.patchConfig({
      revision,
      models: {
        web_model_id: web.value,
        onebot_model_id: qq.value || null,
        max_tool_rounds: rounds.value === '' ? null : rounds.value,
        reasoning_effort: chatgptEfforts.value.includes(chatgptEffort.value) ? chatgptEffort.value : null,
        api_reasoning_effort: apiEfforts.value.includes(apiEffort.value) ? apiEffort.value : null,
        answer_calibration_enabled: calibration.value,
      },
    }))
    if (data.value) emit('selected', data.value)
    notice.value = '已写入模型配置文件，下次提问生效。'
  })
}

function openEditor(p?: ModelProfileStatusDTO) {
  notice.value = error.value = ''
  editing.value = !!p
  editor.value = {
    id: p?.id ?? '', provider: p?.provider ?? 'openai-compatible', model: p?.model ?? '',
    base_url: p?.auth_type === 'api_key' ? p.base_url : '', api_key: '',
  }
}

function changeProvider() {
  const form = editor.value!
  form.api_key = ''
  form.base_url = form.provider === 'deepseek' ? 'https://api.deepseek.com' : ''
}

function saveProfile() {
  const profile = editor.value
  const revision = data.value?.catalog_revision
  if (!profile || !revision) return
  void run(async () => {
    const res = await adminApi.saveProfile(profile, editing.value, revision)
    data.value = res
    editor.value = null
    if (!web.value && available.value.some(p => p.id === profile.id)) web.value = profile.id
    const active = [res.effective_models.web, res.effective_models.onebot].some(p => p.profile_id === profile.id)
    notice.value = active ? '模型已保存，下次提问使用新配置。' : '模型已保存，请在对话设置中选择使用。'
  })
}

onMounted(load)
</script>

<template>
  <section class="admin-section" data-testid="admin-tab-models">
    <div class="admin-section-head">
      <div>
        <h2>模型配置</h2>
        <p class="admin-subtitle">网页和 QQ 可以使用不同的模型。保存后，下次提问生效。</p>
      </div>
      <button type="button" class="admin-btn secondary" :disabled="busy || !!editor" @click="load">重新读取</button>
    </div>
    <div v-if="error && !editor" class="admin-banner error" role="alert">{{ error }}</div>
    <div v-if="notice" class="admin-banner success" role="status">{{ notice }}</div>
    <p v-if="busy && !data" class="admin-muted">正在读取模型配置…</p>
    <div v-if="data" class="admin-two-col">
      <article class="admin-card">
        <div class="admin-card-head">
          <h3>对话使用的模型</h3>
          <span class="admin-pill">models.yaml</span>
        </div>
        <form @submit.prevent="save">
          <fieldset class="admin-form" :disabled="busy || !!editor || !data.catalog_revision">
            <label class="admin-field">
              <span>网页对话</span>
              <select v-model="web" required data-testid="admin-web-model-select">
                <option disabled value="">请选择模型</option>
                <option v-for="p in available" :key="p.id" :value="p.id">{{ p.id }}{{ p.id !== p.model ? ' · ' + p.model : '' }}</option>
              </select>
            </label>
            <label class="admin-field">
              <span>QQ 机器人</span>
              <select v-model="qq" data-testid="admin-onebot-model-select">
                <option value="">与网页相同</option>
                <option v-if="qq && !available.some(p => p.id === qq)" disabled :value="qq">原模型不可用，请重新选择</option>
                <option v-for="p in available" :key="p.id" :value="p.id">{{ p.id }}{{ p.id !== p.model ? ' · ' + p.model : '' }}</option>
              </select>
              <small>可以在「群聊与权限」中给单个群指定模型。</small>
            </label>
            <p v-if="!available.length" class="admin-hint is-danger">还没有已配置凭据的模型，请先添加模型或补充密钥。</p>
            <p v-else-if="!data.effective_models.web.profile_id && data.effective_models.web.model" class="admin-hint">
              当前使用升级前的模型 {{ data.effective_models.web.model }}，保存对话设置后使用此处选择的模型。
            </p>
            <p v-else-if="!web" class="admin-hint is-danger">原配置不在可选目录，请重新选择网页模型。</p>
            <label class="admin-field">
              <span>每次提问最多调用工具的轮数</span>
              <input v-model="rounds" type="number" min="1" max="12" placeholder="默认 6 轮" data-testid="admin-max-tool-rounds" />
            </label>
            <label v-if="apiEfforts.length" class="admin-field">
              <span>{{ chatgptEfforts.length ? 'API 模型推理强度' : '推理强度' }}</span>
              <select v-model="apiEffort" data-testid="admin-api-reasoning-effort">
                <option value="">使用模型默认值</option>
                <option v-for="option in apiEfforts" :key="option">{{ option }}</option>
              </select>
            </label>
            <label v-if="chatgptEfforts.length" class="admin-field">
              <span>{{ apiEfforts.length ? 'ChatGPT 订阅推理强度' : '推理强度' }}</span>
              <select v-model="chatgptEffort" data-testid="admin-chatgpt-reasoning-effort">
                <option value="">使用模型默认值</option>
                <option v-for="option in chatgptEfforts" :key="option">{{ option }}</option>
              </select>
            </label>
            <label class="admin-field">
              <span>回答后再次核验引用</span>
              <select v-model="calibration">
                <option :value="null">使用服务默认值</option>
                <option :value="true">开启，会增加等待时间和用量</option>
                <option :value="false">关闭</option>
              </select>
            </label>
            <div class="admin-actions-row">
              <button
                type="submit" class="admin-btn primary" data-testid="admin-save-models"
                :disabled="!web || (!!qq && !available.some(p => p.id === qq))"
              >
                保存对话设置
              </button>
            </div>
          </fieldset>
        </form>
      </article>

      <article class="admin-card">
        <div class="admin-card-head">
          <h3>{{ editor ? (editing ? '编辑模型' : '添加模型') : '我的模型' }}</h3>
          <button
            v-if="!editor" type="button" class="admin-btn secondary small" data-testid="admin-add-model"
            :disabled="busy || !data.catalog_revision" @click="openEditor()"
          >
            ＋ 添加模型
          </button>
        </div>
        <form v-if="editor" @submit.prevent="saveProfile">
          <fieldset class="admin-form" :disabled="busy">
            <label class="admin-field">
              <span>配置名称</span>
              <input v-model.trim="editor.id" :disabled="editing" required maxlength="64" placeholder="如 my-model，使用字母、数字、点、短横线或下划线" />
            </label>
            <label class="admin-field">
              <span>服务类型</span>
              <select v-model="editor.provider" :disabled="editing" @change="changeProvider">
                <option value="openai-compatible">OpenAI 兼容接口</option>
                <option value="deepseek">DeepSeek</option>
                <option value="chatgpt-plan">ChatGPT 订阅</option>
              </select>
            </label>
            <label class="admin-field">
              <span>模型 ID</span>
              <input v-model.trim="editor.model" required maxlength="200" placeholder="服务商提供的模型名称" />
            </label>
            <template v-if="editor.provider !== 'chatgpt-plan'">
              <label class="admin-field">
                <span>接口地址</span>
                <input v-model.trim="editor.base_url" type="url" required placeholder="https://api.example.com/v1" />
                <small>需支持 Chat Completions 和工具调用。提问及检索到的内容会发送至此地址。</small>
              </label>
              <label class="admin-field">
                <span>API Key</span>
                <input
                  v-model="editor.api_key" type="password" :required="!editing" autocomplete="new-password"
                  :placeholder="editing ? '留空保留原密钥，更换地址时需重新填写' : '输入服务商密钥'"
                />
                <small>密钥单独保存在服务端，不会写入 YAML 或在页面回显。</small>
              </label>
            </template>
            <p v-else class="admin-hint">使用本机 ChatGPT 登录。保存时会核对账号的可用型号。</p>
            <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>
            <div class="admin-actions-row">
              <button class="admin-btn primary" type="submit" data-testid="admin-save-profile">{{ busy ? '正在保存…' : '保存模型' }}</button>
              <button class="admin-btn ghost" type="button" @click="editor = null; error = ''">取消</button>
            </div>
          </fieldset>
        </form>
        <template v-else>
          <div v-for="p in data.model_profiles" :key="p.id" class="admin-profile-item">
            <div class="admin-profile-top">
              <strong>{{ p.id }}</strong>
              <button type="button" class="admin-btn secondary small" :disabled="busy" @click="openEditor(p)">编辑</button>
            </div>
            <div class="admin-profile-meta">{{ p.provider }} · {{ p.model }}</div>
            <div class="admin-actions-row">
              <span class="admin-pill" :class="p.ready ? 'accent' : 'danger'">{{ p.ready ? '凭据已配置' : '缺少有效凭据' }}</span>
              <span v-if="data.effective_models.web.profile_id === p.id" class="admin-pill">网页</span>
              <span v-if="data.effective_models.onebot.profile_id === p.id" class="admin-pill">QQ</span>
            </div>
            <p v-if="!p.ready" class="admin-profile-err">{{ p.auth_type === 'api_key' ? '请编辑模型，填写 API Key。' : '请重新登录 ChatGPT 并授权。' }}</p>
          </div>
          <p class="admin-hint">仅已配置凭据的模型可供选择。实际可用性取决于服务商授权和额度。</p>
        </template>
      </article>
    </div>
  </section>
</template>
