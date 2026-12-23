<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from '../api'

/* ---------------------------------------------------------------- 模型状态 */
const loading = ref(true)
const error = ref('')
const data = ref(null)

const rt = computed(() => data.value?.runtime || {})
const bench = computed(() => data.value?.mainBenchmark || null)
const benches = computed(() => data.value?.benchmarks || [])
const device = computed(() => data.value?.device || {})
// 型号统一显示 5550（后端上报里可能带 5500，这里兜底替换）
const boardText = computed(() => String(device.value.board || '—').replace(/5500/g, '5550'))

const statusMeta = computed(() => {
  if (rt.value.status === 'online') return { text: '推理服务在线', type: 'success' }
  if (rt.value.status === 'offline') return { text: '推理服务未响应', type: 'danger' }
  return { text: '状态未知', type: 'info' }
})

async function loadModels() {
  loading.value = true
  const d = await api.models()
  if (d && d.runtime) {
    data.value = d
    error.value = ''
  } else {
    error.value = '后端没响应，读不到模型状态'
  }
  loading.value = false
}

const sec = (v) => (v ? `${Number(v).toFixed(2)} s` : '—')

/* ---------------------------------------------------------------- 可调参数 */
// 这四项后端 DEFAULT_CONFIG 里真实使用，改完写进 state.json，下一次判定即生效。
const FIELDS = [
  { key: 'endSilenceMin', label: '产程结束静默', unit: '分钟' },
  { key: 'gapWarnMin', label: '难产间隔预警', unit: '分钟' },
  { key: 'dedupeS', label: '告警去重窗口', unit: '秒' },
  { key: 'countJumpMax', label: '头数跳变容差', unit: '头' }
]

const remote = ref(false)
const busy = ref(false)
const savedAt = ref('')
const cfg = ref({ endSilenceMin: 45, gapWarnMin: 45, dedupeS: 300, countJumpMax: 3 })
const defaults = ref({})
const ranges = ref({})
const snap = ref({})
const src = ref('')          // 输入框里显示的值（密码打码）
const srcReal = ref('')      // 真实地址，保存/测试时用
const srcSnap = ref('')

// 摄像头地址里带账号密码，页面上不能明文展示
function maskUrl(u) {
  return String(u || '').replace(/\/\/([^:@/]+):([^@/]+)@/, '//$1:***@')
}
function realUrl(shown) {
  const t = String(shown || '').trim()
  // 没改过（还是打码值）就沿用真实地址，避免把 *** 存进去
  return t === maskUrl(srcReal.value) ? srcReal.value : t
}
const probing = ref(false)
const probeResult = ref(null)

const dirty = computed(
  () => FIELDS.some((f) => cfg.value[f.key] !== snap.value[f.key]) || src.value.trim() !== srcSnap.value
)

function rangeOf(key, i, fallback) {
  const r = ranges.value[key]
  return r && r.length === 2 ? r[i] : fallback
}

async function loadConfig() {
  const res = await api.config()
  if (!res?.config) return
  remote.value = true
  cfg.value = { ...cfg.value, ...res.config }
  defaults.value = res.defaults || {}
  ranges.value = res.ranges || {}
  snap.value = { ...cfg.value }
  srcReal.value = res.config.source || ''
  src.value = maskUrl(srcReal.value)
  srcSnap.value = src.value
}

function resetAll() {
  const d = { ...defaults.value }
  if (!Object.keys(d).length) return
  cfg.value = { ...cfg.value, ...d }
  ElMessage.info('已填回默认值，点「保存配置」才会下发')
}

async function testSource() {
  const url = realUrl(src.value)
  if (!url) {
    ElMessage.warning('先填一个地址')
    return
  }
  probing.value = true
  probeResult.value = null
  const r = await api.probeSource(url)
  probing.value = false
  probeResult.value = r || { ok: false, error: '数据服务没响应' }
  if (probeResult.value.ok) ElMessage.success('能出画面，可以保存了')
}

async function saveCfg() {
  if (!remote.value) {
    ElMessage.error('数据服务未连接，没法下发')
    return
  }
  const patch = {}
  FIELDS.forEach((f) => (patch[f.key] = cfg.value[f.key]))
  patch.source = realUrl(src.value)
  busy.value = true
  const res = await api.saveConfig(patch)
  busy.value = false
  if (res?.ok) {
    if (res.config) cfg.value = { ...cfg.value, ...res.config }
    snap.value = { ...cfg.value }
    if (res.config && 'source' in res.config) srcReal.value = res.config.source || ''
    src.value = maskUrl(srcReal.value)
    srcSnap.value = src.value
    savedAt.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
    ElMessage.success('已保存，下一次判定即生效')
  } else {
    ElMessage.error('保存失败：数据服务不可达')
  }
}

onMounted(() => {
  loadModels()
  loadConfig()
  loadPrompt()
})

/* ------------------------------------------------------------ AI 判定提示词 */
const promptText = ref('')      // 输入框里要下发的提示词
const promptActive = ref('')    // 流水线回报的当前生效内容（可能是内置默认）
const promptSnap = ref('')
const promptBusy = ref(false)

async function loadPrompt() {
  const r = await api.prompt()
  if (r && 'prompt' in r) {
    promptText.value = r.prompt || ''
    promptActive.value = r.active || ''
    promptSnap.value = promptText.value
  }
}

async function savePromptCfg() {
  promptBusy.value = true
  const r = await api.savePrompt(promptText.value)
  promptBusy.value = false
  if (r?.ok) {
    promptSnap.value = promptText.value
    ElMessage.success('提示词已下发，下一帧判读即生效')
  } else {
    ElMessage.error(r?.error || '下发失败：数据服务不可达')
  }
}

function useActive() {
  promptText.value = promptActive.value
}

// 验收记录过滤掉冒烟测试批次，只留正式验收
const realBenches = computed(() => benches.value.filter((b) => !/smoke|test|demo/i.test(b.id || '')))
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div></div>
      <div class="head-actions">
        <el-button size="small" :disabled="!remote" @click="resetAll">恢复默认</el-button>
        <el-button size="small" type="primary" :loading="busy" :disabled="!remote" @click="saveCfg">保存配置</el-button>
        <el-button size="small" plain :loading="loading" @click="loadModels">刷新状态</el-button>
      </div>
    </div>

    <!-- 1. 模型状态 -->
    <el-alert v-if="error" :title="error" type="warning" show-icon :closable="false" class="mb" />

    <div class="hero">
      <div class="panel deployed">
        <div class="dh">
          <div>
            <div class="dh-label">线上模型</div>
            <div class="dh-name">视觉识别模型</div>
          </div>
          <el-tag :type="statusMeta.type" effect="light" round>{{ statusMeta.text }}</el-tag>
        </div>
        <div class="metrics">
          <div class="mt"><div class="mt-num">{{ sec(rt.avgLatencyS) }}</div><div class="mt-label">流水线实测单帧</div></div>
          <div class="mt"><div class="mt-num">{{ rt.framesAnalyzed || 0 }}</div><div class="mt-label">已分析帧</div></div>
          <div class="mt"><div class="mt-num">{{ rt.uptimeS ? Math.round(rt.uptimeS) + 's' : '—' }}</div><div class="mt-label">服务已运行</div></div>
          <div class="mt"><div class="mt-num">{{ rt.pipelineOnline ? '在线' : '停流' }}</div><div class="mt-label">流水线</div></div>
        </div>
        <div class="kv">
          <div><span>接口</span><b class="mono">{{ rt.api || '—' }}</b></div>
          <div><span>精度</span><b class="mono">{{ rt.dtype || '—' }}</b></div>
          <div><span>视频源</span><b class="mono">{{ rt.source ? maskUrl(rt.source) : '—' }}</b></div>
        </div>
        <div class="d-foot">
          <span>最后一批数据 {{ rt.lastSeen || '—' }}</span>
          <span class="muted">检测框能力：{{ rt.capability?.bbox ? '有' : '无' }}</span>
        </div>
      </div>

      <div class="panel side">
        <div class="panel-title">硬件与推理栈</div>
        <div class="kv col">
          <div><span>板卡</span><b>{{ boardText }}</b></div>
          <div><span>系统</span><b>{{ device.os }}</b></div>
          <div><span>内存</span><b>{{ device.memory }}</b></div>
          <div><span>推理方式</span><b>{{ device.runtime }}</b></div>
        </div>
      </div>
    </div>

    <!-- 2. 可调参数 -->
    <div class="section-title">判定参数</div>
    <div class="panel cfg-panel">
      <div class="cfg-grid">
        <div v-for="f in FIELDS" :key="f.key" class="cfg-item">
          <div class="cfg-label">{{ f.label }}</div>
          <div class="cfg-line">
            <el-input-number
              v-model="cfg[f.key]"
              :min="rangeOf(f.key, 0, 1)"
              :max="rangeOf(f.key, 1, 999)"
              :step="1"
              :disabled="!remote"
              controls-position="right"
              class="num"
            />
            <span class="cfg-unit">{{ f.unit }}</span>
          </div>
          <div class="cfg-range mono" v-if="ranges[f.key]">{{ ranges[f.key][0] }}–{{ ranges[f.key][1] }}</div>
        </div>
      </div>

      <div class="src-block">
        <div class="src-label">实时画面源</div>
        <div class="src-body">
          <el-input v-model="src" placeholder="留空则跟随流水线上报的地址" clearable :disabled="!remote" />
          <el-button size="small" :loading="probing" :disabled="!remote" @click="testSource">测试连接</el-button>
        </div>
        <div v-if="probeResult" class="probe" :class="probeResult.ok ? 'ok' : 'bad'">
          <template v-if="probeResult.ok">能出画面：{{ probeResult.codec }} {{ probeResult.width }}×{{ probeResult.height }}</template>
          <template v-else>{{ probeResult.error }}</template>
        </div>
        <div class="src-hint">只影响「实时画面」页看到的画面，不改变 AI 分析用的流。</div>
      </div>

      <div class="cfg-foot">
        <span v-if="savedAt" class="saved mono">已保存 {{ savedAt }}</span>
        <span v-else-if="dirty" class="pending">有未保存的改动</span>
        <span v-else-if="remote" class="same">当前值已生效</span>
        <span v-else class="same">数据服务未连接，显示的是默认值</span>
      </div>
    </div>

    <!-- 2.5 AI 判定提示词 -->
    <div class="section-title">AI 判定提示词</div>
    <div class="panel prompt-panel">
      <div class="prompt-hint">
        这段文字直接交给视觉模型，决定它怎么判「当前阶段 / 仔猪头数 / 难产 / 压仔」。
        留空表示沿用产房主机内置的默认提示词；改完下发后从下一帧判读开始生效，不用重启服务。
      </div>
      <el-input
        v-model="promptText"
        type="textarea"
        :rows="9"
        resize="vertical"
        :disabled="!remote"
        placeholder="留空 = 使用内置默认提示词"
        class="prompt-box"
      />
      <div class="prompt-actions">
        <el-button size="small" :disabled="!promptActive" @click="useActive">载入当前生效内容</el-button>
        <el-button size="small" type="primary" :loading="promptBusy" :disabled="!remote" @click="savePromptCfg">
          下发提示词
        </el-button>
        <span class="prompt-state">
          {{ promptText === promptSnap ? '与已下发内容一致' : '有未下发的改动' }}
        </span>
      </div>
      <div v-if="!promptText && promptActive" class="prompt-active">
        <div class="pa-title">当前实际生效（内置默认，只读）</div>
        <pre class="pa-pre">{{ promptActive }}</pre>
      </div>
    </div>

    <!-- 3. 验收数据 -->
    <div class="section-title">验收数据</div>
    <div class="stats" v-if="bench">
      <div class="panel st"><div class="st-label">验收帧数</div><div class="st-value">{{ bench.frames }}</div></div>
      <div class="panel st"><div class="st-label">单帧延迟</div><div class="st-value">{{ (bench.avgLatencyMs / 1000).toFixed(2) }}<i>s</i></div></div>
      <div class="panel st"><div class="st-label">解析成功</div><div class="st-value">{{ bench.parsedOk }}/{{ bench.frames }}</div></div>
    </div>
    <div class="notice">数据仅供参考，关键结论请人工核实</div>

    <div class="panel">
      <div class="panel-head">
        <div class="panel-title">验收记录</div>
      </div>
      <el-table v-loading="loading" :data="realBenches" style="width: 100%">
        <el-table-column label="批次" min-width="140">
          <template #default="{ row }"><span class="mono">{{ row.id }}</span></template>
        </el-table-column>
        <el-table-column label="帧数" min-width="100">
          <template #default="{ row }"><span class="mono">{{ row.frames }}</span></template>
        </el-table-column>
        <el-table-column label="单帧延迟" min-width="120">
          <template #default="{ row }"><span class="mono">{{ row.avgLatencyMs }} ms</span></template>
        </el-table-column>
        <el-table-column label="时间" min-width="180">
          <template #default="{ row }"><span class="muted tiny mono">{{ row.updated }}</span></template>
        </el-table-column>
      </el-table>
    </div>
  </div>
</template>

<style scoped>
.page-head { display: flex; align-items: flex-start; justify-content: space-between; margin-bottom: 16px; }
.head-actions { display: flex; gap: 8px; }
.mb { margin-bottom: 16px; }

.hero { display: grid; grid-template-columns: 1.5fr 1fr; gap: 16px; margin-bottom: 20px; }
.deployed, .side { padding: 18px 20px; }

.dh { display: flex; align-items: flex-start; justify-content: space-between; }
.dh-label { font-size: 12px; color: var(--text-3); }
.dh-name { font-size: 17px; font-weight: 600; margin-top: 4px; }

.metrics { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin: 18px 0 14px; }
.mt-num { font-size: 20px; font-weight: 600; letter-spacing: -0.5px; }
.mt-num i { font-size: 12px; font-style: normal; color: var(--text-3); margin-left: 1px; }
.mt-label { font-size: 11.5px; color: var(--text-3); margin-top: 2px; }

.kv { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 20px; }
.kv.col { grid-template-columns: 1fr; gap: 10px; margin-top: 12px; }
.kv span { display: block; font-size: 11.5px; color: var(--text-3); }
.kv b { font-size: 12.5px; font-weight: 500; word-break: break-all; }
.d-foot { display: flex; justify-content: space-between; gap: 20px; font-size: 11.5px; color: var(--text-3); border-top: 1px solid var(--border); padding-top: 12px; margin-top: 14px; }
.src { font-size: 11px; color: var(--text-3); margin-top: 12px; }

.section-title { font-size: 13px; font-weight: 600; color: var(--text-2); margin: 4px 0 10px; }

/* 判定参数 */
.cfg-panel { padding: 18px 20px; margin-bottom: 20px; }
.cfg-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; }
.cfg-item { background: #f7f9fd; border-radius: 10px; padding: 14px 14px 12px; }
.cfg-label { font-size: 12.5px; color: var(--text-2); margin-bottom: 10px; }
.cfg-line { display: flex; align-items: center; gap: 8px; }
.num { width: 100%; }
.cfg-unit { font-size: 12px; color: var(--text-3); white-space: nowrap; }
.cfg-range { font-size: 11px; color: #9aa6b5; margin-top: 6px; }

.src-block { margin-top: 18px; padding-top: 16px; border-top: 1px solid var(--border); }
.src-label { font-size: 12.5px; color: var(--text-2); margin-bottom: 8px; }
.src-body { display: flex; gap: 8px; align-items: center; }
.src-hint { font-size: 11.5px; color: var(--text-3); margin-top: 8px; }
.probe { font-size: 12px; border-radius: 8px; padding: 6px 10px; margin-top: 8px; }
.probe.ok { color: #2f7d5b; background: #eefaf3; }
.probe.bad { color: #b4442f; background: #fdf1ee; }

.cfg-foot { font-size: 11.5px; margin-top: 14px; }
.saved { color: #2f9e6b; }
.pending { color: #b4791f; }
.same { color: #9aa6b5; }

/* AI 判定提示词 */
.prompt-panel { padding: 18px 20px; margin-bottom: 20px; }
.prompt-hint { font-size: 12px; color: var(--text-3); line-height: 1.75; margin-bottom: 10px; }
.prompt-box :deep(.el-textarea__inner) {
  font-family: 'JetBrains Mono', Consolas, monospace;
  font-size: 12.5px;
  line-height: 1.7;
}
.prompt-actions { display: flex; align-items: center; gap: 10px; margin-top: 10px; }
.prompt-state { font-size: 11.5px; color: var(--text-3); margin-left: auto; }
.prompt-active { margin-top: 12px; border-top: 1px dashed var(--border); padding-top: 10px; }
.pa-title { font-size: 11.5px; color: var(--text-3); margin-bottom: 6px; }
.pa-pre {
  font-family: 'JetBrains Mono', Consolas, monospace;
  font-size: 11.5px;
  line-height: 1.65;
  color: var(--text-2);
  background: #f7f9fd;
  border-radius: 8px;
  padding: 10px 12px;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 220px;
  overflow: auto;
  margin: 0;
}

/* 验收数据 */
.stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; margin-bottom: 10px; }
.notice { font-size: 12px; color: var(--text-3); margin-bottom: 16px; }
.st { padding: 16px 18px; }
.st-label { font-size: 12.5px; color: var(--text-2); }
.st-value { font-size: 24px; font-weight: 600; margin: 8px 0 4px; }
.st-value i { font-size: 12px; font-style: normal; color: var(--text-3); margin-left: 1px; }

.panel-head { padding-bottom: 4px; }
.tiny { font-size: 11px; }
.mono { font-family: 'JetBrains Mono', Consolas, monospace; }
.muted { color: var(--text-3); }

@media (max-width: 1100px) {
  .cfg-grid { grid-template-columns: repeat(2, 1fr); }
}
@media (max-width: 900px) {
  .hero, .stats { grid-template-columns: 1fr; }
  .metrics { grid-template-columns: repeat(2, 1fr); }
  .kv { grid-template-columns: 1fr; }
  .cfg-grid { grid-template-columns: 1fr; }
  .page-head { flex-direction: column; gap: 10px; }
}
</style>
