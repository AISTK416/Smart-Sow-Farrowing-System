<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../api'

// 12 个事件类型枚举的完整中文映射；遇到未知枚举值原样显示
const EVENT_TYPE_LABELS = Object.freeze({
  first_piglet: '第一头',
  new_piglet: '新增产出',
  farrowing_end: '产程结束',
  stage_shift: '阶段变化',
  dystocia: '难产',
  piglet_danger: '仔猪危险',
  interval_prolonged: '产程间歇延长',
  labor_prolonged: '产程过长',
  pipeline_stalled: '分析中断',
  count_jump: '头数跳变',
  stage_unknown: '阶段未知',
  none: '无事件'
})

const FILTERS = [
  { label: '全部', value: 'all' },
  { label: '正常', value: 'normal' },
  { label: '异常', value: 'abnormal' },
  { label: '定时', value: 'schedule' }
]

const filter = ref('all')
const loading = ref(false)
const dataReady = ref(false)   // 是否成功拿到过后端真实数据
const fatalError = ref(false)  // 从未成功过且当前请求失败
const staleError = ref(false)  // 刷新失败，但保留上次成功数据

const items = ref([])
const allItems = ref([])
const counts = ref({ all: 0, normal: 0, abnormal: 0, schedule: 0 })
const lastUploadAt = ref('')
const agoBase = ref(null)
const agoAt = ref(0)
const agoTick = ref(0)

let reqSeq = 0
let refreshTimer = null
let agoTimer = null

const rows = computed(() => (dataReady.value ? items.value : []))

const eventCount = computed(() => {
  if (!dataReady.value) return '—'
  return Math.max(0, Number(counts.value.all || 0) - Number(counts.value.schedule || 0))
})

const scheduleCount = computed(() => (dataReady.value ? Number(counts.value.schedule || 0) : '—'))

const latestEventTime = computed(() => {
  if (!dataReady.value) return '—'
  const hit = allItems.value.find((e) => e && e.trigger === 'event')
  return hit?.time ? String(hit.time) : '—'
})

const lastUploadAtText = computed(() => {
  if (!dataReady.value) return '—'
  return lastUploadAt.value || '—'
})

const uploadAgoSec = computed(() => {
  agoTick.value // 每 5 秒触发一次重算，不重新请求接口
  if (!dataReady.value || agoBase.value == null) return null
  const extra = Math.max(0, Math.floor((Date.now() - agoAt.value) / 1000))
  return Math.max(0, Number(agoBase.value) + extra)
})

const uploadAgoText = computed(() => {
  if (uploadAgoSec.value == null) return '—'
  return `${uploadAgoSec.value} 秒`
})

const emptyText = computed(() => {
  if (!dataReady.value) return loading.value ? '加载中…' : '暂无识别记录'
  if (Number(counts.value.all || 0) === 0) return '暂无识别记录'
  return '当前筛选条件下没有识别记录'
})

function eventTypeLabel(t) {
  const key = String(t ?? '')
  return Object.prototype.hasOwnProperty.call(EVENT_TYPE_LABELS, key) ? EVENT_TYPE_LABELS[key] : key
}

function triggerLabel(t) {
  if (t === 'schedule') return '定时上传'
  if (t === 'event') return '事件触发'
  return t ? String(t) : '—'
}

function resultLabel(r) {
  if (r === 'abnormal') return '异常'
  if (r === 'normal') return '正常'
  return r ? String(r) : '—'
}

function confText(v) {
  if (v === null || v === undefined || v === '') return '—'
  const n = Number(v)
  return Number.isFinite(n) ? n.toFixed(2) : String(v)
}

function validPayload(d) {
  return !!d && Array.isArray(d.items) && d.counts && typeof d.counts === 'object'
}

async function load() {
  const seq = ++reqSeq
  loading.value = true
  const curFilter = filter.value
  let res = null
  let allRes = null
  if (curFilter === 'all') {
    res = await api.birthEvents('all')
    allRes = res
  } else {
    const pair = await Promise.all([api.birthEvents(curFilter), api.birthEvents('all')])
    res = pair[0]
    allRes = pair[1]
  }
  if (seq !== reqSeq) return
  loading.value = false
  if (!validPayload(res)) {
    if (dataReady.value) {
      staleError.value = true
      fatalError.value = false
    } else {
      fatalError.value = true
      staleError.value = false
    }
    return
  }
  dataReady.value = true
  fatalError.value = false
  staleError.value = false
  items.value = res.items
  const c = res.counts || {}
  counts.value = {
    all: Number(c.all) || 0,
    normal: Number(c.normal) || 0,
    abnormal: Number(c.abnormal) || 0,
    schedule: Number(c.schedule) || 0
  }
  lastUploadAt.value = String(res.lastUploadAt || '')
  agoBase.value = (typeof res.lastUploadAgoS === 'number' && Number.isFinite(res.lastUploadAgoS))
    ? res.lastUploadAgoS
    : null
  agoAt.value = Date.now()
  if (validPayload(allRes)) allItems.value = allRes.items
  else if (curFilter === 'all') allItems.value = res.items
}

watch(filter, () => {
  load()
})

onMounted(() => {
  load()
  refreshTimer = setInterval(() => {
    load()
  }, 30000)
  agoTimer = setInterval(() => {
    agoTick.value += 1
  }, 5000)
})

onBeforeUnmount(() => {
  if (refreshTimer) clearInterval(refreshTimer)
  if (agoTimer) clearInterval(agoTimer)
})
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div>
        <h2 class="page-title">产程事件</h2>
        <p class="page-desc">按帧识别产程事件，事件触发与每 60 秒定时上传记录分开统计</p>
      </div>
    </div>

    <div v-if="staleError" class="stale-banner">
      <span>连接失败，显示的是上次数据</span>
      <el-button size="small" text type="primary" @click="load()">重试</el-button>
    </div>

    <div class="cards">
      <div class="panel card">
        <div class="card-label">事件触发</div>
        <div class="card-main">{{ eventCount }}</div>
        <div class="card-sub">记录条数</div>
        <div class="card-foot">
          最近一条事件时间：<span class="mono">{{ latestEventTime }}</span>
        </div>
      </div>
      <div class="panel card">
        <div class="card-label">定时上传</div>
        <div class="card-main">{{ scheduleCount }}</div>
        <div class="card-sub">记录条数</div>
        <div class="card-foot">
          最近上传时间：<span class="mono">{{ lastUploadAtText }}</span>
        </div>
        <div class="card-foot">
          距离上次上传：<span class="mono">{{ uploadAgoText }}</span>
        </div>
      </div>
    </div>

    <div class="panel bar">
      <div class="bar-left">
        <span class="bar-label">筛选</span>
        <el-select v-model="filter" size="small" class="filter-select" placeholder="全部">
          <el-option v-for="f in FILTERS" :key="f.value" :label="f.label" :value="f.value" />
        </el-select>
        <span class="result-count">当前筛选结果：{{ dataReady ? rows.length : '—' }} 条</span>
      </div>
      <span v-if="loading" class="loading-hint">加载中…</span>
    </div>

    <div class="panel table-wrap">
      <div v-if="fatalError && !dataReady" class="error-state">
        <p class="error-title">后端未连接，加载失败</p>
        <el-button size="small" type="primary" plain @click="load()">重试</el-button>
      </div>
      <el-table
        v-else
        v-loading="loading && !dataReady"
        :data="rows"
        :empty-text="emptyText"
        style="width: 100%"
      >
        <el-table-column label="时间" min-width="170">
          <template #default="{ row }">
            <span class="mono">{{ row.time || '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="触发方式" min-width="110">
          <template #default="{ row }">
            <el-tag size="small" effect="plain" :type="row.trigger === 'schedule' ? 'info' : 'primary'">
              {{ triggerLabel(row.trigger) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="识别结果" min-width="96">
          <template #default="{ row }">
            <el-tag size="small" :type="row.result === 'abnormal' ? 'danger' : 'success'">
              {{ resultLabel(row.result) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="事件类型" min-width="130">
          <template #default="{ row }">
            {{ eventTypeLabel(row.eventType) }}
          </template>
        </el-table-column>
        <el-table-column label="说明" min-width="260" show-overflow-tooltip>
          <template #default="{ row }">{{ row.desc || '—' }}</template>
        </el-table-column>
        <el-table-column label="置信度" min-width="90" align="right">
          <template #default="{ row }">
            <span class="mono">{{ confText(row.confidence) }}</span>
          </template>
        </el-table-column>
      </el-table>
    </div>
  </div>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 14px;
}

.stale-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 14px;
  margin-bottom: 14px;
  border: 1px solid #f2e0bd;
  border-radius: 10px;
  background: #fdf6e9;
  color: #a9741c;
  font-size: 12.5px;
}

.cards {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
  margin-bottom: 14px;
}

.card {
  padding: 16px 20px;
  min-width: 0;
}

.card-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-2);
}

.card-main {
  margin-top: 10px;
  font-size: 28px;
  line-height: 1.1;
  font-weight: 700;
  color: var(--text-1);
  letter-spacing: 0.3px;
}

.card-sub {
  margin-top: 4px;
  font-size: 11.5px;
  color: var(--text-3);
}

.card-foot {
  margin-top: 10px;
  font-size: 12.5px;
  color: var(--text-2);
  line-height: 1.7;
  word-break: break-all;
}

.bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 14px;
  margin-bottom: 14px;
  flex-wrap: wrap;
}

.bar-left {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.bar-label {
  font-size: 12.5px;
  color: var(--text-3);
}

.filter-select {
  width: 120px;
}

.result-count {
  font-size: 12.5px;
  color: var(--text-2);
}

.loading-hint {
  font-size: 12px;
  color: var(--text-3);
}

.table-wrap {
  overflow: hidden;
  min-height: 160px;
}

.error-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 46px 16px;
  text-align: center;
}

.error-title {
  margin: 0;
  font-size: 13.5px;
  color: var(--text-2);
}

.mono {
  font-family: 'JetBrains Mono', 'Cascadia Mono', Consolas, monospace;
}

@media (max-width: 640px) {
  .cards {
    grid-template-columns: minmax(0, 1fr);
  }
  .bar {
    padding: 10px 12px;
  }
  .card {
    padding: 14px 16px;
  }
}
</style>
