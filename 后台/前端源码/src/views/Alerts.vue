<script setup>
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import StatusTag from '../components/StatusTag.vue'
import { api, currentRole } from '../api'
import { useLiveData } from '../api/useLive'

// 阈值配置只有管理员能改，操作员看不到这个入口
const isAdmin = computed(() => currentRole() === 'admin')

const { alerts: liveAlerts, usingReal, conn } = useLiveData()

const list = ref([])

// 列表只来自后端真实告警；返回空数组时也同步清空，不做任何演示数据兜底
watch(
  liveAlerts,
  (v) => {
    if (Array.isArray(v)) list.value = v.map((a) => ({ ...a }))
  },
  { deep: true }
)

const tab = ref('pending')
const level = ref('')
const range = ref([])        // ['2026-11-18', '2026-11-20']，空数组=不限日期

function startOfDay(d) {
  const x = new Date(d)
  x.setHours(0, 0, 0, 0)
  return x
}

const shortcuts = [
  { text: '今天', value: () => [startOfDay(new Date()), new Date()] },
  {
    text: '近 7 天',
    value: () => {
      const end = new Date()
      const start = startOfDay(end)
      start.setDate(start.getDate() - 6)
      return [start, end]
    }
  },
  {
    text: '近 30 天',
    value: () => {
      const end = new Date()
      const start = startOfDay(end)
      start.setDate(start.getDate() - 29)
      return [start, end]
    }
  }
]

/** 告警有 ts（epoch 秒）；没有 ts 时退化成解析 time 字符串 */
function tsOf(a) {
  if (a.ts != null && Number.isFinite(Number(a.ts))) return Number(a.ts)
  const v = Date.parse(String(a.time || '').replace(' ', 'T'))
  return Number.isFinite(v) ? v / 1000 : NaN
}

const inRange = (a) => {
  const r = range.value
  if (!r || r.length !== 2) return true
  const from = new Date(r[0] + 'T00:00:00').getTime() / 1000
  const to = new Date(r[1] + 'T23:59:59').getTime() / 1000
  const t = tsOf(a)
  return Number.isFinite(t) ? t >= from && t <= to : true
}

// 日期先筛，页签计数跟着日期走——否则会出现「待处理 5」但列表是空的
const scoped = computed(() => list.value.filter(inRange))

const tabs = [
  { key: 'pending', label: '待处理', count: computed(() => scoped.value.filter((a) => a.status === 'pending').length) },
  { key: 'doing', label: '处理中', count: computed(() => scoped.value.filter((a) => a.status === 'doing').length) },
  { key: 'done', label: '已处理', count: computed(() => scoped.value.filter((a) => a.status === 'done').length) },
  { key: 'all', label: '全部', count: computed(() => scoped.value.length) }
]

const filtered = computed(() =>
  scoped.value.filter(
    (a) => (tab.value === 'all' || a.status === tab.value) && (!level.value || a.level === level.value)
  )
)

// 切换日期后回到「全部」，免得日期内全是已处理却停在空的“待处理”页签
function onRangeChange() {
  tab.value = 'all'
}

const dialog = ref(false)
const current = ref(null)
const note = ref('')
const handler = ref('')

function open(a) {
  current.value = a
  note.value = ''
  handler.value = ''
  dialog.value = true
}

async function submit() {
  if (!current.value) return
  const handlerText = handler.value.trim()
  if (!handlerText) {
    ElMessage.warning('请填写处理人')
    return
  }
  const noteText = note.value || '已现场查看并处理'
  const res = await api.handleAlert(current.value.id, { handler: handlerText, note: noteText })
  // 后端不可达或处理失败时不改本地状态，避免假装已处理
  if (!res || res.ok === false) {
    ElMessage.error('后端未连接或处理失败，告警状态未修改')
    return
  }
  const row = list.value.find((a) => a.id === current.value.id)
  if (row) {
    row.status = 'done'
    row.handler = handlerText
    row.handleNote = noteText
  }
  dialog.value = false
  ElMessage.success('已处理，产房管理的状态与风险已同步更新')
}

const levelColor = { urgent: '#d24a36', warn: '#e0a13d', info: '#0ea5e9' }

// 来源只对内部有意义，且历史数据里带着模型名——统一显示中性说法
function cleanSource(s) {
  const t = String(s || '')
  return /qwen|\bvl\b|llm/i.test(t) ? '视觉分析' : t || '视觉分析'
}
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div></div>
      <div class="head-right">
        <el-tag size="small" effect="plain" round :type="usingReal ? 'primary' : 'info'">
          {{ !conn.online ? '后端未连接' : (usingReal ? '实时告警 · 服务端持久化' : '已连接 · 等待告警') }}
        </el-tag>
        <el-date-picker
          v-model="range"
          class="dpick"
          type="daterange"
          size="small"
          value-format="YYYY-MM-DD"
          range-separator="至"
          start-placeholder="开始日期"
          end-placeholder="结束日期"
          unlink-panels
          :shortcuts="shortcuts"
          @change="onRangeChange"
        />
        <el-select v-model="level" placeholder="全部等级" clearable size="small" style="width: 130px">
          <el-option label="紧急" value="urgent" />
          <el-option label="重要" value="warn" />
          <el-option label="提示" value="info" />
        </el-select>
        <el-button v-if="isAdmin" size="small" type="primary" plain title="难产间隔、告警去重窗口在参数配置里调" @click="$router.push('/settings')"><el-icon><Bell /></el-icon>阈值配置</el-button>
      </div>
    </div>

    <div class="tabs">
      <button v-for="t in tabs" :key="t.key" class="tab" :class="{ active: tab === t.key }" @click="tab = t.key">
        {{ t.label }}<span class="cnt">{{ t.count.value }}</span>
      </button>
      <div v-if="range && range.length === 2" class="scope">
        <el-icon><Calendar /></el-icon>
        {{ range[0] }} 至 {{ range[1] }} · 共 {{ scoped.length }} 条
        <button class="link" @click="range = []; onRangeChange()">清除</button>
      </div>
    </div>

    <div v-if="!filtered.length" class="empty panel">
      <el-icon :size="22"><BellFilled /></el-icon>
      <div class="empty-title">这个条件下没有告警</div>
      <div class="empty-sub">
        {{ range && range.length === 2 ? '可能是这几天本来就没有异常，换个日期试试' : '当前页签与等级组合下没有记录' }}
      </div>
      <el-button v-if="range && range.length === 2" size="small" plain @click="range = []; onRangeChange()">
        看全部日期
      </el-button>
    </div>

    <div v-else class="list">
      <div v-for="a in filtered" :key="a.id" class="card panel">
        <div class="bar" :style="{ background: levelColor[a.level] }"></div>
        <div class="card-body">
          <div class="row1">
            <span class="type">{{ a.type }}</span>
            <StatusTag kind="alertLevel" :value="a.level" :dot="false" />
            <span class="spacer"></span>
            <span class="time mono">{{ a.time }}</span>
          </div>
          <p class="desc">{{ a.desc }}</p>
          <div class="row2">
            <span class="meta"><el-icon><Location /></el-icon>{{ [a.barn, a.pen].filter(Boolean).join(' · ') || '—' }}</span>
            <span v-if="a.earTag !== '—'" class="meta mono">{{ a.earTag }}</span>
            <span class="meta"><el-icon><Cpu /></el-icon>{{ cleanSource(a.source) }}</span>
            <span class="spacer"></span>
            <template v-if="a.status === 'done'">
              <span class="done"><el-icon><CircleCheck /></el-icon>{{ a.handler }} 已处理</span>
            </template>
            <template v-else>
              <el-button size="small" plain @click="open(a)">处理</el-button>
              <el-button size="small" type="primary" @click="open(a)">立即跟进</el-button>
            </template>
          </div>
        </div>
        <div v-if="a.frame" class="shot">
          <el-image
            :src="api.alertImageUrl(a.id)"
            :preview-src-list="[api.alertImageUrl(a.id)]"
            :initial-index="0"
            fit="cover"
            preview-teleported
            hide-on-click-modal
            class="thumb"
          >
            <template #error>
              <div class="no-img">图片已过期</div>
            </template>
          </el-image>
          <div class="shot-hint">报警现场</div>
        </div>
      </div>
    </div>

    <el-dialog v-model="dialog" title="处理告警" width="520px">
      <div v-if="current" class="dlg">
        <div class="dlg-alert">
          <span class="dlg-type">{{ current.type }}</span>
          <StatusTag kind="alertLevel" :value="current.level" :dot="false" />
        </div>
        <p class="dlg-desc">{{ current.desc }}</p>
        <div v-if="current.frame" class="dlg-shot">
          <el-image
            :src="api.alertImageUrl(current.id)"
            :preview-src-list="[api.alertImageUrl(current.id)]"
            fit="contain"
            preview-teleported
            hide-on-click-modal
            class="dlg-img"
          >
            <template #error><div class="no-img">这张图已过期</div></template>
          </el-image>
          <div class="dlg-shot-hint">告警时刻画面（第 {{ Number(current.frame) }} 帧）</div>
        </div>
        <el-form label-width="72px">
          <el-form-item label="处理人">
            <el-input
              v-model="handler"
              maxlength="20"
              clearable
              placeholder="请输入处理人姓名"
            />
          </el-form-item>
          <el-form-item label="处理说明">
            <el-input v-model="note" type="textarea" :rows="3" placeholder="例如：已进栏助产，产出 2 头，母猪状态稳定" />
          </el-form-item>
        </el-form>
      </div>
      <template #footer>
        <el-button @click="dialog = false">取消</el-button>
        <el-button type="primary" @click="submit">确认处理</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  margin-bottom: 16px;
}

.head-right { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }

.dpick { width: 250px; }

.tabs {
  display: flex;
  gap: 6px;
  margin-bottom: 14px;
  align-items: center;
  flex-wrap: wrap;
}

.scope {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: var(--text-3);
  margin-left: auto;
}

.link {
  border: none;
  background: transparent;
  color: #2563eb;
  font-size: 12px;
  cursor: pointer;
  padding: 2px 4px;
}

.link:hover { text-decoration: underline; }

.empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 46px 20px 42px;
  color: var(--text-3);
}

.empty .el-icon { color: #c3ccd9; }
.empty-title { font-size: 13.5px; color: var(--text-2); margin-top: 2px; }
.empty-sub { font-size: 12px; margin-bottom: 8px; }

.tab {
  border: 1px solid var(--border);
  background: #fff;
  border-radius: 20px;
  padding: 6px 14px;
  font-size: 13px;
  color: var(--text-2);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.tab.active {
  background: #2563eb;
  border-color: #2563eb;
  color: #fff;
}

.cnt {
  font-size: 11px;
  background: rgba(0, 0, 0, 0.06);
  border-radius: 8px;
  padding: 1px 6px;
}

.tab.active .cnt { background: rgba(255, 255, 255, 0.22); }

.list { display: flex; flex-direction: column; gap: 10px; }

.card {
  display: flex;
  overflow: hidden;
}

.bar { width: 3px; flex: 0 0 3px; }

.card-body { flex: 1; padding: 14px 18px; min-width: 0; }

.row1 { display: flex; align-items: center; gap: 8px; }

.type { font-size: 14px; font-weight: 600; }

.spacer { flex: 1; }

.time { font-size: 11.5px; color: var(--text-3); }

.desc {
  font-size: 13px;
  color: var(--text-2);
  line-height: 1.6;
  margin: 8px 0 10px;
}

.row2 { display: flex; align-items: center; gap: 14px; }

.meta {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11.5px;
  color: var(--text-3);
}

.done {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: #2563eb;
}

.mono { font-family: 'JetBrains Mono', Consolas, monospace; }

.dlg-alert { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
.dlg-type { font-size: 15px; font-weight: 600; }
.dlg-desc { font-size: 13px; color: var(--text-2); line-height: 1.65; margin: 0 0 12px; }

/* 报警现场图：卡片右侧缩略图 + 弹窗大图 */
.shot {
  flex: 0 0 136px;
  padding: 12px 14px 12px 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 5px;
}
.thumb {
  width: 124px;
  height: 88px;
  border-radius: 8px;
  overflow: hidden;
  background: #f2f5fa;
  cursor: zoom-in;
}
.shot-hint { font-size: 10.5px; color: var(--text-3); }
.no-img {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  color: var(--text-3);
}
.dlg-shot { margin-bottom: 14px; }
.dlg-img {
  width: 100%;
  height: 210px;
  border-radius: 8px;
  background: #f2f5fa;
  cursor: zoom-in;
}
.dlg-shot-hint { font-size: 11px; color: var(--text-3); margin-top: 5px; }

@media (max-width: 900px) {
  .page-head { flex-direction: column; align-items: flex-start; gap: 10px; }
  .head-right { flex-wrap: wrap; width: 100%; }
  .dpick { width: 100%; }
  .tabs { overflow-x: auto; padding-bottom: 2px; flex-wrap: nowrap; }
  .scope { margin-left: 0; order: 9; width: 100%; }
  .row1, .row2 { flex-wrap: wrap; gap: 6px 10px; }
  .card-body { padding: 12px 14px; }
  .desc { font-size: 12.5px; }
  .shot { flex: 0 0 92px; padding: 10px 10px 10px 0; }
  .thumb { width: 84px; height: 62px; }
  .shot-hint { display: none; }
}

</style>
