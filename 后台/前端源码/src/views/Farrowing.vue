<script setup>
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { events } from '../mock/data'
import { useLiveData } from '../api/useLive'
import { downloadCsv } from '../utils/download'

const { farrowing: live, usingReal, conn, stalled } = useLiveData()

const tab = ref('all')
const range = ref(null)
const openId = ref('')

// 真实数据优先，后端不可达时退回演示数据
const rows = computed(() => {
  const liveRows = live.value?.events || []
  return usingReal.value && liveRows.length ? liveRows : events
})

const timeOf = (e) => (/^\d{4}-\d{2}-\d{2}/.test(String(e.startAt || '')) ? String(e.startAt) : '')
const isRunning = (e) => e.endAt === '进行中'
const needsCare = (e) => !!(e.dystocia || e.pigletRisk)

// 日期筛完的集合，页签数字也基于它
const base = computed(() => {
  let list = rows.value.slice()
  const r = range.value
  if (Array.isArray(r) && r.length === 2 && r[0] && r[1]) {
    const [a, b] = r
    list = list.filter((e) => {
      const d = timeOf(e).slice(0, 10)
      return !!d && d >= a && d <= b
    })
  }
  return list.sort((x, y) => timeOf(y).localeCompare(timeOf(x)))
})

const counts = computed(() => ({
  all: base.value.length,
  progress: base.value.filter(isRunning).length,
  care: base.value.filter(needsCare).length
}))

const filtered = computed(() => {
  if (tab.value === 'progress') return base.value.filter(isRunning)
  if (tab.value === 'care') return base.value.filter(needsCare)
  return base.value
})

function toggle(id) {
  openId.value = openId.value === id ? '' : id
}

// 展开的那条被筛掉了就收起来；进来时默认展开最新一条，省一次点击
watch(
  filtered,
  (list) => {
    if (openId.value && !list.some((e) => e.id === openId.value)) openId.value = ''
    if (!openId.value && list.length) openId.value = list[0].id
  },
  { immediate: true }
)

const shortcuts = [
  { text: '今天', value: () => { const d = new Date(); return [d, d] } },
  { text: '近 7 天', value: () => { const e = new Date(); const s = new Date(); s.setDate(s.getDate() - 6); return [s, e] } },
  { text: '近 30 天', value: () => { const e = new Date(); const s = new Date(); s.setDate(s.getDate() - 29); return [s, e] } }
]

const srcTag = computed(() => {
  if (!conn.checked) return '连接中…'
  if (!conn.online) return '演示数据'
  if (stalled.value) return '数据中断'
  return usingReal.value ? '实时数据' : '等待产程'
})

function exportEvents() {
  if (!filtered.value.length) {
    ElMessage.warning('当前没有可导出的事件')
    return
  }
  const head = ['事件编号', '耳标', '位置', '开始时间', '结束时间', '产程', '已产', '活仔', '弱仔', '死胎', '难产', '仔猪风险']
  const body = filtered.value.map((e) => [
    e.id, e.earTag, `${e.barn} ${e.pen}`, e.startAt, e.endAt, e.duration, e.born,
    e.alive ?? '', e.weak ?? '', e.stillborn ?? '',
    e.dystocia ? '是' : '否', e.pigletRisk ? '是' : '否'
  ])
  body.push([])
  body.push(['导出时间', new Date().toLocaleString('zh-CN')])
  downloadCsv('分娩事件', [head, ...body])
  ElMessage.success(`已导出 ${filtered.value.length} 条`)
}
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div>
        <h2 class="page-title">分娩事件</h2>
        <p class="page-desc">每次产程一条记录，点开看四个判定</p>
      </div>
      <div class="head-right">
        <el-tag size="small" effect="plain" round :type="stalled ? 'warning' : usingReal ? 'primary' : 'info'">{{ srcTag }}</el-tag>
        <el-button size="small" plain @click="exportEvents"><el-icon><Download /></el-icon>导出</el-button>
      </div>
    </div>

    <div class="panel bar">
      <el-radio-group v-model="tab" size="small">
        <el-radio-button value="all">全部 {{ counts.all }}</el-radio-button>
        <el-radio-button value="progress">进行中 {{ counts.progress }}</el-radio-button>
        <el-radio-button value="care">需关注 {{ counts.care }}</el-radio-button>
      </el-radio-group>

      <div class="bar-right">
        <el-date-picker
          v-model="range"
          type="daterange"
          size="small"
          unlink-panels
          value-format="YYYY-MM-DD"
          range-separator="至"
          start-placeholder="开始日期"
          end-placeholder="结束日期"
          :shortcuts="shortcuts"
          class="date-range"
        />
        <el-button v-if="range" size="small" text type="primary" @click="range = null">清除</el-button>
      </div>
    </div>

    <div class="panel list">
      <div
        v-for="e in filtered"
        :key="e.id"
        class="ev"
        :class="{ open: openId === e.id }"
      >
        <div class="ev-row" @click="toggle(e.id)">
          <span class="ev-dot" :class="isRunning(e) ? 'run' : needsCare(e) ? 'care' : 'ok'"></span>

          <div class="ev-main">
            <div class="ev-title">
              <b class="mono">{{ String(e.startAt || '—').slice(5) }}</b>
              <span class="st" :class="isRunning(e) ? 'run' : 'done'">{{ isRunning(e) ? '进行中' : '已结束' }}</span>
              <span v-if="e.dystocia" class="f danger">难产</span>
              <span v-if="e.pigletRisk" class="f warn">仔猪风险</span>
            </div>
            <div class="ev-sub">{{ e.earTag }} · {{ e.barn }} {{ e.pen }}</div>
          </div>

          <div class="ev-nums">
            <span><b>{{ e.born }}</b> 头</span>
            <span class="sep"></span>
            <span>{{ e.duration }}</span>
          </div>

          <el-icon class="ev-arrow"><ArrowDown v-if="openId === e.id" /><ArrowRight v-else /></el-icon>
        </div>

        <div v-if="openId === e.id" class="ev-detail">
          <div class="dl"><span>① 第一头产出</span><b class="mono">{{ e.startAt }}</b></div>
          <div class="dl"><span>② 产程结束</span><b class="mono">{{ isRunning(e) ? '进行中（静默满阈值后判定）' : e.endAt }}</b></div>
          <div class="dl"><span>③ 是否难产</span><b :class="{ bad: e.dystocia }">{{ e.dystocia ? '有难产特征，建议助产' : '未见异常' }}</b></div>
          <div class="dl"><span>④ 仔猪安全</span><b :class="{ bad: e.pigletRisk }">{{ e.pigletRisk ? '有风险，需查看保暖与哺乳' : '未见风险' }}</b></div>
          <div class="dl">
            <span>产仔情况</span>
            <b>
              总 {{ e.born }} 头
              <template v-if="e.alive != null">（活 {{ e.alive }} / 弱 {{ e.weak }} / 死 {{ e.stillborn }}）</template>
              <span v-else class="muted">（活/弱/死由人工登记）</span>
            </b>
          </div>
        </div>
      </div>

      <el-empty v-if="!filtered.length" :image-size="64" class="empty">
        <template #description>
          <p class="empty-t">{{ range ? '这段时间没有事件' : '暂无分娩事件' }}</p>
          <p class="empty-s">{{ range ? '换个时间段，或点「清除」看全部' : 'AI 检测到第一头仔猪产出后自动建立事件' }}</p>
        </template>
        <el-button v-if="range" size="small" plain @click="range = null">清除时间筛选</el-button>
      </el-empty>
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

.head-right { display: flex; align-items: center; gap: 10px; }

.bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 14px;
  margin-bottom: 14px;
  flex-wrap: wrap;
}

.bar-right { display: flex; align-items: center; gap: 6px; }
.date-range { width: 250px; }

.list { overflow: hidden; }

.ev { border-bottom: 1px solid var(--border); }
.ev:last-child { border-bottom: none; }
.ev.open { background: #f8fbff; }

.ev-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 16px;
  cursor: pointer;
  transition: background 0.15s ease;
}

.ev-row:hover { background: #f7f9fd; }

.ev-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: 0 0 8px;
}

.ev-dot.run { background: #d24a36; box-shadow: 0 0 0 3px rgba(210, 74, 54, 0.14); }
.ev-dot.care { background: #e0a13d; box-shadow: 0 0 0 3px rgba(224, 161, 61, 0.16); }
.ev-dot.ok { background: #c3ccd9; }

.ev-main { min-width: 0; flex: 1; }

.ev-title { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ev-title b { font-size: 13.5px; font-weight: 600; }

.st {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 20px;
  border: 1px solid;
}

.st.run { color: #c8422e; background: #fdecea; border-color: #f6cdc5; }
.st.done { color: #5b6b80; background: #f2f5f9; border-color: #e2e8f0; }

.f {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  border: 1px solid;
}

.f.danger { color: #b93f2c; background: #fdf3f1; border-color: #f5d6cf; }
.f.warn { color: #a9741c; background: #fdf6e9; border-color: #f2e0bd; }

.ev-sub { font-size: 11.5px; color: var(--text-3); margin-top: 4px; }

.ev-nums {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12.5px;
  color: var(--text-2);
  white-space: nowrap;
}

.ev-nums b { font-size: 14px; font-weight: 600; color: var(--text-1); }
.sep { width: 1px; height: 11px; background: #e2e8f0; }

.ev-arrow { color: #b9c4d1; font-size: 13px; flex: 0 0 auto; }

.ev-detail {
  padding: 2px 16px 14px 36px;
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.dl { display: flex; gap: 10px; font-size: 12.5px; line-height: 1.6; }
.dl > span { color: var(--text-3); flex: 0 0 84px; }
.dl > b { font-weight: 500; color: var(--text-1); }
.dl > b.bad { color: #b93f2c; }

.muted { color: var(--text-3); font-weight: 400; }

.empty { padding: 36px 10px; }
.empty-t { font-size: 13px; color: var(--text-2); }
.empty-s { font-size: 11.5px; color: var(--text-3); margin-top: 5px; line-height: 1.5; }

.mono { font-family: 'JetBrains Mono', Consolas, monospace; }

@media (max-width: 640px) {
  .page-head { flex-direction: column; align-items: flex-start; }
  .bar { padding: 10px 12px; }
  .bar-right { width: 100%; }
  .date-range { flex: 1; width: auto; }
  .ev-row { padding: 12px; gap: 10px; align-items: flex-start; }
  .ev-dot { margin-top: 6px; }
  .ev-nums { flex-direction: column; align-items: flex-end; gap: 2px; font-size: 11.5px; }
  .sep { display: none; }
  .ev-detail { padding: 0 12px 14px 30px; }
  .dl > span { flex: 0 0 auto; white-space: nowrap; }
}
</style>
