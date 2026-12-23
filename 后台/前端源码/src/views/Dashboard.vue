<script setup>
import { computed } from 'vue'
import StatCard from '../components/StatCard.vue'
import ChartBox from '../components/ChartBox.vue'
import StatusTag from '../components/StatusTag.vue'
import VideoTile from '../components/VideoTile.vue'
import { ElMessage } from 'element-plus'
import { statCards, birthIntervals, timeline, alerts, cameras, pipeline, sow, pilot } from '../mock/data'
import { useLiveData } from '../api/useLive'
import { api } from '../api'
import { downloadCsv } from '../utils/download'

const { dashboard: liveDash, status, usingReal, conn } = useLiveData()

const cam = cameras[0]

const frameUrl = computed(() =>
  usingReal.value && status.value?.online ? api.latestFrame(status.value.last_seen) : ''
)

// 有真实产程数据用真实的，没有就退回演示数据（页面不会白屏）
const cards = computed(() => (usingReal.value ? liveDash.value.statCards : statCards))
const rhythm = computed(() => (usingReal.value ? liveDash.value.birthIntervals : birthIntervals))
const pendingAlerts = computed(() => {
  const list = usingReal.value ? liveDash.value.alerts || [] : alerts
  return list.filter((a) => a.status !== 'done')
})
const timelineRows = computed(() => (usingReal.value ? liveDash.value.timeline : timeline))
const pipelineRows = computed(() => (usingReal.value ? liveDash.value.pipeline : pipeline))
const head = computed(() => (usingReal.value ? liveDash.value.pilot : pilot))

// 管线断流：真实数据停在最后一帧，必须显式告诉人，不能装作还在算
const stalled = computed(() => !!(usingReal.value && head.value?.stalled))
const stalledMin = computed(() => head.value?.stalledMin ?? 0)

const sourceLabel = computed(() => {
  if (!conn.checked) return '连接中…'
  if (!conn.online) return '演示数据 · 未连服务'
  if (!usingReal.value) return '已连接 · 等待产程数据'
  if (stalled.value) return `数据中断 ${stalledMin.value} 分钟`
  if (status.value?.online) return `实时数据 · 已分析 ${status.value.analyzed} 帧`
  return `管线空闲 · 最后 ${(status.value?.last_seen || '').slice(11, 16) || '—'}`
})

// 导出本次产程：指标 + 四问 + 出生间隔，直接用当前页面已拿到的数据，不额外请求
function exportFarrowing() {
  const rows = [['项目', '值', '说明']]
  cards.value.forEach((c) => rows.push([c.label, `${c.value}${c.unit || ''}`, c.hint || '']))
  rows.push([])
  rows.push(['核心问题', '判定', '依据'])
  answers.value.forEach((a) => rows.push([a.q, `${a.value} ${a.unit || ''}`, a.note || '']))
  rows.push([])
  rows.push(['出生序号', '间隔（分钟）'])
  ;(rhythm.value?.values || []).forEach((v, i) => rows.push([i === 0 ? '第 1 头' : `第 ${i + 1} 头`, v]))
  rows.push([])
  rows.push(['数据来源', usingReal.value ? '边缘设备实时管线' : '演示数据'])
  rows.push(['导出时间', new Date().toLocaleString('zh-CN')])
  downloadCsv('产程记录', rows)
  ElMessage.success(usingReal.value ? '已导出本次产程' : '已导出（当前为演示数据）')
}

const baseText = { color: '#55617a', fontSize: 12 }
const axisStyle = {
  axisLine: { lineStyle: { color: '#e3e9f4' } },
  axisTick: { show: false },
  axisLabel: baseText,
  splitLine: { lineStyle: { color: '#eef2f9' } }
}

const rhythmOption = computed(() => ({
  grid: { left: 34, right: 16, top: 24, bottom: 28 },
  tooltip: { trigger: 'axis', backgroundColor: '#fff', borderColor: '#e3e9f4', textStyle: { color: '#162033', fontSize: 12 } },
  xAxis: { type: 'category', data: rhythm.value.labels, ...axisStyle, splitLine: { show: false }, axisLabel: { ...baseText, fontSize: 11 } },
  yAxis: { type: 'value', splitLine: { lineStyle: { color: '#eef2f8' } }, ...axisStyle },
  series: [
    {
      type: 'bar',
      data: rhythm.value.values,
      barWidth: 22,
      itemStyle: {
        borderRadius: [4, 4, 0, 0],
        color: (p) => (p.value >= 45 ? '#d24a36' : p.value >= 30 ? '#e0a13d' : '#3b82f6')
      },
      label: { show: true, position: 'top', fontSize: 11, color: '#55617a' }
    }
  ]
}))

const staticAnswers = [
  { key: 'q1', q: '① 第一头什么时候产出', value: '03:42', unit: '今日', tone: 'blue', note: '以「仔猪完全脱离产道」为判定点，误差 ±8 秒' },
  { key: 'q2', q: '② 什么时候生完', value: '计时中', unit: `已 ${sow.durationMin} 分钟`, tone: 'amber', note: '连续 45 分钟无新仔猪产出即判定产程结束' },
  { key: 'q3', q: '③ 会不会难产', value: '观察中', unit: `间隔 ${sow.lastGapMin} 分钟`, tone: 'amber', note: '阈值 45 分钟，努责间隔过长 / 痛苦甩尾 / 胎位异常' },
  { key: 'q4', q: '④ 仔猪是否危险', value: '1 头', unit: '已处理', tone: 'red', note: '出生 90 秒无自主活动 / 被压 / 未寻乳' }
]

const answers = computed(() => (usingReal.value ? liveDash.value.fourAnswers : staticAnswers))
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div>
        <h2 class="page-title">总览看板</h2>
        <p class="page-desc">
          {{ head.farm }} · {{ head.pen }} · {{ head.mode }}，产程自 {{ answers[0].value }} 开始计时
        </p>
      </div>
      <div class="head-actions">
        <span class="live-tag" :class="{ demo: !usingReal }"><i></i>{{ sourceLabel }}</span>
        <el-button size="small" type="primary" plain @click="exportFarrowing">
          <el-icon><Download /></el-icon>导出本次产程
        </el-button>
      </div>
    </div>

    <div v-if="stalled" class="stalled-bar">
      <el-icon><WarningFilled /></el-icon>
      <div>
        <b>数据中断 {{ stalledMin }} 分钟</b>
        <span>管线最后一帧在 {{ head.updatedAt }}，页面数字停在那一刻。请检查摄像机电源 / WiFi / 推理服务。</span>
      </div>
    </div>

    <div class="stats">
      <StatCard v-for="s in cards" :key="s.key" v-bind="s" />
    </div>

    <div class="row row-2">
      <div class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">本次产程节奏</div>
            <div class="panel-sub">每头仔猪的出生间隔（分钟），超过 45 分钟即触发难产预警</div>
          </div>
          <span class="src-tag">{{ usingReal ? (status?.model || 'AI 视觉分析') : '演示数据' }}</span>
        </div>
        <ChartBox :option="rhythmOption" :height="300" />
      </div>

      <div class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">四个核心问题</div>
            <div class="panel-sub">AI 当前判定结果</div>
          </div>
        </div>
        <div class="answers">
          <div v-for="a in answers" :key="a.key" class="ans" :class="a.tone">
            <div class="ans-bar"></div>
            <div class="ans-body">
              <div class="ans-q">{{ a.q }}</div>
              <div class="ans-v">{{ a.value }}<span>{{ a.unit }}</span></div>
              <div class="ans-note">{{ a.note }}</div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="panel pipeline-card">
      <div class="panel-head" style="padding-bottom: 14px">
        <div>
          <div class="panel-title">数据链路</div>
          <div class="panel-sub">WIFI 摄像机 → AI 推理 → 事件判定 → 告警推送</div>
        </div>
        <div class="pipe-latency">单帧推理 <b class="mono">{{ usingReal ? (status?.latency_s ?? '—') : '4.2' }}s</b></div>
      </div>
      <div class="pipeline">
        <template v-for="(p, i) in pipelineRows" :key="p.key">
          <div class="pipe-node">
            <div class="pipe-dot" :class="p.state"></div>
            <div class="pipe-name">{{ p.name }}</div>
            <div class="pipe-desc">{{ p.desc }}</div>
          </div>
          <div v-if="i < pipelineRows.length - 1" class="pipe-arrow">
            <span></span><el-icon><Right /></el-icon>
          </div>
        </template>
      </div>
    </div>

    <div class="row row-2b">
      <div class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">实时画面</div>
            <div class="panel-sub">{{ cam.name }} · {{ cam.id }}</div>
          </div>
          <el-button size="small" text type="primary" @click="$router.push('/live')">放大查看 <el-icon><ArrowRight /></el-icon></el-button>
        </div>
        <div class="live-single">
          <VideoTile :camera="cam" :frame="frameUrl" :frame-time="usingReal ? status?.last_seen : ''" />
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">待处理告警</div>
            <div class="panel-sub">{{ pendingAlerts.length }} 条待跟进</div>
          </div>
          <el-button size="small" text type="primary" @click="$router.push('/alerts')">全部</el-button>
        </div>
        <div class="alert-list">
          <div v-for="a in pendingAlerts" :key="a.id" class="alert-item">
            <div class="alert-flag" :class="a.level"></div>
            <div class="alert-main">
              <div class="alert-top">
                <span class="alert-type">{{ a.type }}</span>
                <StatusTag kind="alertLevel" :value="a.level" :dot="false" />
                <span class="alert-time mono">{{ a.time.slice(5) }}</span>
              </div>
              <div class="alert-desc">{{ a.desc }}</div>
              <div class="alert-meta">
                <span>{{ a.barn }} · {{ a.pen }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="row row-3">
      <div class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">本次产程时间线</div>
            <div class="panel-sub">AI 判定 + 人工处理记录</div>
          </div>
        </div>
        <div class="tl">
          <div v-for="(t, i) in timelineRows" :key="i" class="tl-item">
            <div class="tl-time mono">{{ t.time }}</div>
            <div class="tl-line">
              <i class="tl-dot" :class="t.type"></i>
            </div>
            <div class="tl-text">{{ t.text }}</div>
          </div>
        </div>
      </div>

      <div class="panel insight">
        <div class="panel-head">
          <div>
            <div class="panel-title">AI 洞察</div>
            <div class="panel-sub">基于本次产程</div>
          </div>
        </div>
        <ul class="insight-list">
          <li><b>节奏判断</b>：前 5 头平均间隔 16 分钟，第 6~7 头拉到 42 分钟，属典型产程中段停滞，需重点盯。</li>
          <li><b>仔猪风险</b>：本次弱仔 1 头，出生 90 秒无活动，已人工干预；后续 3 头建议持续观察寻乳情况。</li>
          <li><b>试点提示</b>：单摄像头俯视角度对「胎位异常」检出率偏低，正式上量前建议补一路侧面机位。</li>
        </ul>
      </div>
    </div>
  </div>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  margin-bottom: 16px;
}

.head-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.live-tag {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: #2563eb;
  background: #eaf1fe;
  border: 1px solid #d7e3fb;
  padding: 4px 10px;
  border-radius: 999px;
}

.live-tag i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #2563eb;
  box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.16);
}

.live-tag.demo {
  color: #8892a6;
  background: #f4f6fa;
  border-color: #e2e8f2;
}

.live-tag.demo i {
  background: #b9c4d1;
  box-shadow: none;
}

.stats {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 16px;
  margin-bottom: 16px;
}

.row {
  display: grid;
  gap: 16px;
  margin-bottom: 16px;
}

.row-2 {
  grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr);
}

.row-2b {
  grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr);
}

.row-3 {
  grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
}

.pipeline-card {
  margin-bottom: 16px;
}

.pipe-latency {
  font-size: 12px;
  color: var(--text-2);
}

.src-tag {
  font-size: 11.5px;
  color: #2563eb;
  background: #eaf1fe;
  border: 1px solid #d7e3fb;
  border-radius: 999px;
  padding: 2px 10px;
  line-height: 1.6;
  white-space: nowrap;
}

.pipe-latency b {
  color: #2563eb;
}

.pipeline {
  display: flex;
  align-items: center;
  padding: 6px 20px 20px;
}

.pipe-node {
  flex: 1;
  min-width: 0;
  background: #f7f9fd;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px 14px;
}

.pipe-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  margin-bottom: 8px;
}

.pipe-dot.ok {
  background: #3b82f6;
  box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.16);
}

.pipe-dot.idle {
  background: #cbd5e1;
}

.pipe-dot.bad {
  background: #d24a36;
  box-shadow: 0 0 0 3px rgba(210, 74, 54, 0.16);
}

.stalled-bar {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 11px 14px;
  margin-bottom: 14px;
  border-radius: 10px;
  background: #fdecea;
  border: 1px solid #f6cdc5;
  color: #8f2f1f;
  font-size: 12.5px;
  line-height: 1.6;
}

.stalled-bar b { font-weight: 600; margin-right: 8px; }
.stalled-bar span { color: #a4553f; }

.pipe-name {
  font-size: 13px;
  font-weight: 500;
}

.pipe-desc {
  font-size: 11.5px;
  color: var(--text-3);
  margin-top: 3px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.pipe-arrow {
  flex: 0 0 42px;
  display: flex;
  align-items: center;
  color: #c2ccd7;
}

.pipe-arrow span {
  flex: 1;
  height: 1px;
  background: #e2e8f2;
}

/* 四个核心问题 */
.answers {
  padding: 10px 16px 16px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.ans {
  display: flex;
  gap: 0;
  background: #f7f9fd;
  border: 1px solid var(--border);
  border-radius: 10px;
  overflow: hidden;
}

.ans-bar {
  flex: 0 0 3px;
  background: #3b82f6;
}

.ans.amber .ans-bar { background: #e0a13d; }
.ans.red .ans-bar { background: #d24a36; }

.ans-body {
  padding: 9px 12px 10px;
  min-width: 0;
}

.ans-q {
  font-size: 12px;
  color: var(--text-3);
}

.ans-v {
  font-size: 17px;
  font-weight: 600;
  color: var(--text-1);
  margin-top: 2px;
}

.ans-v span {
  font-size: 11.5px;
  font-weight: 400;
  color: var(--text-3);
  margin-left: 6px;
}

.ans-note {
  font-size: 11px;
  color: var(--text-3);
  margin-top: 4px;
  line-height: 1.5;
}

.live-single {
  padding: 14px 20px 20px;
}

.alert-list {
  padding: 10px 12px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.alert-item {
  display: flex;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 10px;
  background: #f7f9fd;
  border: 1px solid #eef2f9;
}

.alert-flag {
  width: 3px;
  border-radius: 2px;
  flex: 0 0 3px;
}

.alert-flag.urgent { background: #d24a36; }
.alert-flag.warn { background: #e0a13d; }
.alert-flag.info { background: #0ea5e9; }

.alert-main { min-width: 0; flex: 1; }

.alert-top {
  display: flex;
  align-items: center;
  gap: 8px;
}

.alert-type {
  font-size: 13px;
  font-weight: 500;
}

.alert-time {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-3);
}

.alert-desc {
  font-size: 12.5px;
  color: var(--text-2);
  margin: 5px 0 6px;
  line-height: 1.55;
}

.alert-meta {
  display: flex;
  gap: 12px;
  font-size: 11px;
  color: var(--text-3);
}

.conf { margin-left: auto; }

/* 时间线 */
.tl {
  padding: 12px 20px 18px;
  display: flex;
  flex-direction: column;
}

.tl-item {
  display: grid;
  grid-template-columns: 44px 18px minmax(0, 1fr);
  gap: 4px;
  align-items: start;
  padding-bottom: 12px;
}

.tl-time {
  font-size: 11.5px;
  color: var(--text-3);
  padding-top: 1px;
}

.tl-line {
  position: relative;
  display: flex;
  justify-content: center;
  padding-top: 4px;
}

.tl-line::before {
  content: '';
  position: absolute;
  top: 12px;
  bottom: -12px;
  width: 1px;
  background: var(--border);
}

.tl-item:last-child .tl-line::before { display: none; }

.tl-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #94b4f2;
  position: relative;
  z-index: 1;
}

.tl-dot.start { background: #2563eb; }
.tl-dot.warn { background: #e0a13d; }
.tl-dot.danger { background: #d24a36; }
.tl-dot.ok { background: #3b82f6; }
.tl-dot.info { background: #c2d4f9; }

.tl-text {
  font-size: 12.5px;
  color: var(--text-2);
  line-height: 1.6;
}

.insight-list {
  margin: 0;
  padding: 12px 20px 18px;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.insight-list li {
  font-size: 12.5px;
  color: var(--text-2);
  line-height: 1.6;
  padding-left: 14px;
  position: relative;
}

.insight-list li::before {
  content: '';
  position: absolute;
  left: 0;
  top: 7px;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: #94b4f2;
}

.insight-list b {
  color: #2563eb;
  font-weight: 600;
}

@media (max-width: 1180px) {
  .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .row-2, .row-2b, .row-3 { grid-template-columns: minmax(0, 1fr); }
}

@media (max-width: 640px) {
  .stats { grid-template-columns: minmax(0, 1fr); gap: 10px; }
  .page-head { flex-direction: column; align-items: flex-start; gap: 10px; }
  .head-actions { width: 100%; flex-wrap: wrap; gap: 8px; justify-content: flex-start; }
  .live-tag { max-width: 100%; }
  .timer-line { flex-wrap: wrap; }
}

</style>
