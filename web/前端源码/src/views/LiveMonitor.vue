<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import VideoTile from '../components/VideoTile.vue'
import { downloadCanvas, downloadFrame } from '../utils/download'
import { api } from '../api'
import { useLiveData } from '../api/useLive'

const { status, dashboard, usingReal, live, conn, stalled, alerts: liveAlerts } = useLiveData()

const route = useRoute()
const router = useRouter()
const stageRef = ref(null)
const frameSize = ref(null)     // 真实帧尺寸，由 VideoTile 的 img.onload 回报

// ---------------- 摄像头切换：多台登记在 cameras，当前观看哪台由 viewCam 决定 ----------------
const cameras = ref([])
const defaultCamId = ref('')
const viewCam = ref('')
const selCam = computed(() => cameras.value.find((c) => c.id === viewCam.value) || null)
// 流水线只分析默认那一路；切到其它摄像头时，监测对象/接口地址跟着换，AI 区如实说未接入
const isDefaultCam = computed(() => !viewCam.value || viewCam.value === (defaultCamId.value || 'CAM-01'))

// /api/sows 聚合出来的档案（耳标/胎次/产程），按当前选中摄像头找绑定母猪
const sowRows = ref([])
const realSow = computed(() => {
  const hit = sowRows.value.find((s) => (s.camera || '') === viewCam.value)
  if (hit) return hit
  return isDefaultCam.value ? (sowRows.value[0] || null) : null
})

// 双光摄像机的可见光源地址里带 channel=，或参数设置里单独配了热成像源，才启用热成像/叠加
function hasThermalFor(c) {
  if (!c) return false
  if (c.id === (defaultCamId.value || 'CAM-01') && status.value?.thermal_source) return true
  return /channel=\d+/i.test(String(c.rtsp || ''))
}
const hasThermal = computed(() => {
  if (!cameras.value.length) return true
  return selCam.value ? hasThermalFor(selCam.value) : true
})
// 摄像头清单还没拉到时先按默认源放行，避免接口偶发失败直接没画面
const camHasSource = computed(() => {
  if (!selCam.value) return cameras.value.length === 0
  return !!selCam.value.rtsp
})

// 位置取真实档案；还没拿到时用后端 dashboard.pilot 的部署位置，都没有就显示「—」
const locationText = computed(() => {
  const r = realSow.value
  const own = [r?.barn, r?.pen].filter(Boolean)
  if (own.length) return own.join(' · ')
  if (!isDefaultCam.value) return selCam.value?.label || '未绑定母猪'
  const p = dashboard.value?.pilot
  return p ? [p.farm, p.pen].filter(Boolean).join(' · ') || '—' : '—'
})

// 耳标/胎次：胎次未配置时只显示耳标，不显示「第 0 胎」
const sowMeta = computed(() => {
  const r = realSow.value
  if (!r) return isDefaultCam.value ? '—' : '未绑定'
  return r.parity ? `${r.id} · 第 ${r.parity} 胎` : `${r.id} · 胎次 —`
})

// VideoTile 需要相机对象：名称/在线状态来自当前选中摄像头（探测结果），不再用演示摄像头
const cam = computed(() => {
  const c = status.value?.camera || {}
  const sc = selCam.value
  return {
    name: sc
      ? `${sc.id}${sc.label && sc.label !== sc.id ? ' · ' + sc.label : ''}`
      : (locationText.value === '—' ? '实时画面' : locationText.value),
    online: sc ? !!sc.online : (isDefaultCam.value && !!c.online),
    lastOnline: '',
    resolution: '—',
    fps: '—'
  }
})

async function loadCameras() {
  const d = await api.cameras()
  if (!d || !Array.isArray(d.cameras)) return
  cameras.value = d.cameras
  defaultCamId.value = d.defaultCamera || 'CAM-01'
  const ids = d.cameras.map((c) => c.id)
  if (!ids.includes(viewCam.value)) {
    const q = String(route.query.cam || '')
    viewCam.value = ids.includes(q)
      ? q
      : (ids.includes(defaultCamId.value) ? defaultCamId.value : (ids[0] || ''))
  }
}

function camOptionLabel(c) {
  const name = `${c.id}${c.label && c.label !== c.id ? ' · ' + c.label : ''}`
  if (!c.rtsp) return `${name}（未配置地址）`
  return `${name}${c.online ? '' : '（离线）'}`
}

function onCamChange(id) {
  frameSize.value = null
  const c = cameras.value.find((x) => x.id === id)
  if (!c) return
  try {
    router.replace({ query: { ...route.query, cam: c.id } })
  } catch { /* 忽略路由同步失败 */ }
  if (!hasThermalFor(c) && (viewMode.value === 'thermal' || viewMode.value === 'blend')) {
    viewMode.value = 'visible'
  }
  if (c.id !== defaultCamId.value && viewMode.value === 'frame') {
    viewMode.value = 'visible'
  }
  ElMessage.success(`已切换到 ${c.id}${c.label && c.label !== c.id ? ' · ' + c.label : ''}`)
}

// 画面有三种看法，用途不一样：
//   可见光 —— 彩色画面，看「现在猪在干什么」
//   热成像 —— 同一台双光摄像机的 channel=2，暗光/夜间靠体热也能看见
//   叠加   —— 可见光打底 + 热成像混一层，发热的地方会自己浮出来
//   另有 AI 抽帧 —— 流水线真正喂给模型的每一帧，5 秒一张
const viewMode = ref('visible')

/* ---------------- 录像回放：产房主机分段录的 mp4 ---------------- */
const recVisible = ref(false)
const recLoading = ref(false)
const recErr = ref('')
const recExists = ref(true)
const recInfo = ref(null)
const recs = ref([])
const recTotal = ref(0)
const playing = ref('')

// 录制进程当前状态（后端 /api/recordings 的 record 字段 = 本机分段录制 recorder.sh 的真实状态）
const recHint = computed(() => {
  const r = recInfo.value
  if (!r) return ''
  if (r.running) return `正在录制 · 每 ${Math.round((r.segmentSec || 600) / 60)} 分钟一段`
  if (r.enabled === false) return '本机录制已关闭（可用上方开关重新开启）'
  return r.error ? `未在录制：${r.error}` : '未在录制'
})
const recBad = computed(() => !!recInfo.value && !recInfo.value.running && recInfo.value.enabled !== false)

// 本机录制启停开关：写/删后端 data/recorder.stop，recorder.sh 检测到就停 / 恢复
const recOn = ref(true)
const recSwitching = ref(false)

async function toggleRec(v) {
  if (recSwitching.value) return
  recSwitching.value = true
  try {
    const r = await api.setRecorder(!!v)
    if (r && r.ok === true) {
      recOn.value = r.enabled !== false
      ElMessage.success(recOn.value ? '本机录制已开启' : '本机录制已暂停（不再写新录像）')
      // 录制脚本每隔 2 秒检查开关，稍等再刷新列表/状态
      setTimeout(() => { if (recVisible.value) loadRec() }, 2500)
    } else {
      recOn.value = !v
      ElMessage.error('切换失败：后端未响应')
    }
  } finally {
    recSwitching.value = false
  }
}

async function loadRec() {
  recLoading.value = true
  recErr.value = ''
  try {
    const r = await api.recordings()
    // request() 把断网/超时/非 2xx 都吞成 null，这里必须当失败，不能当「没有录像」
    if (!r || !Array.isArray(r.items)) {
      recs.value = []
      recTotal.value = 0
      recInfo.value = null
      recErr.value = '后端未连接，加载失败'
      return
    }
    recs.value = r.items
    recTotal.value = r.totalBytes || 0
    recExists.value = r.exists !== false
    recInfo.value = r.record || null
    try {
      const st = await api.recorder()
      if (st && typeof st.enabled === 'boolean') recOn.value = st.enabled
    } catch { /* 忽略：状态刷新失败不影响看录像 */ }
  } finally {
    recLoading.value = false
  }
}

function play(name) {
  playing.value = name
}

function openRec() {
  playing.value = ''
  recVisible.value = true
  loadRec()
}

// 离线也别立刻拆掉长连接：3 秒轮询偶尔超时很常见，拆了再建反而更卡。
// 这里给 15 秒宽限期，期间继续播，真的连不上才退回离线态。
const streamHold = ref(false)
let holdTimer = null
watch(
  () => usingReal.value,
  (v) => {
    clearTimeout(holdTimer)
    if (v) streamHold.value = true
    else holdTimer = setTimeout(() => { streamHold.value = false }, 15000)
  },
  { immediate: true }
)
const wantStream = computed(() => usingReal.value || streamHold.value)

const modeLabel = computed(() => ({
  visible: '实时画面',
  thermal: '热成像',
  blend: '双光叠加',
  frame: '实时帧'
}[viewMode.value] || '实时画面'))

let camTimer = null
onMounted(async () => {
  const [got] = await Promise.all([api.sows(), loadCameras()])
  if (got && Array.isArray(got.sows)) sowRows.value = got.sows
  camTimer = setInterval(loadCameras, 10000)
})
onUnmounted(() => clearInterval(camTimer))

// 全屏与截图以前是死按钮，点了没反应；这里做成真的能用
async function toggleFullscreen() {
  const el = stageRef.value
  if (!el) return
  try {
    if (document.fullscreenElement) await document.exitFullscreen()
    else await el.requestFullscreen()
  } catch {
    ElMessage.warning('当前浏览器不允许全屏，可试试 F11')
  }
}

async function shot() {
  // 实时画面是 MJPEG 长连接，不能像静态图那样再 request 一次，
  // 直接从已经在显示的 <img> 抠一帧；叠加模式把两路合在一张图上。
  const stage = stageRef.value
  const imgs = stage ? [...stage.querySelectorAll('img.real-frame')] : []
  const ready = imgs.filter((i) => i.naturalWidth)
  if (ready.length) {
    try {
      const w = ready[0].naturalWidth
      const h = ready[0].naturalHeight
      const canvas = document.createElement('canvas')
      canvas.width = w
      canvas.height = h
      const ctx = canvas.getContext('2d')
      ctx.drawImage(ready[0], 0, 0, w, h)
      if (ready.length > 1) {
        // 和页面上的 CSS 保持一致：压暗热成像背景 + screen + 同一组滤镜，
        // 截出来的样子才跟看到的一样
        ctx.filter = 'brightness(0.55) contrast(2.4) saturate(1.3)'
        ctx.globalCompositeOperation = 'screen'
        ctx.drawImage(ready[1], 0, 0, w, h)
        ctx.filter = 'none'
      }
      await downloadCanvas(canvas, viewCam.value || 'CAM-01')
      ElMessage.success('截图已保存')
    } catch (e) {
      ElMessage.error(e?.message || '截图失败')
    }
    return
  }
  if (!frameUrl.value) {
    ElMessage.warning('还没收到真实画面帧，暂无可截画面')
    return
  }
  try {
    await downloadFrame(frameUrl.value, viewCam.value || 'CAM-01')
    ElMessage.success('截图已保存')
  } catch (e) {
    ElMessage.error(e?.message || '截图失败')
  }
}

// 真实帧：只在管线在线时取，last_seen 当版本号避免浏览器缓存旧图（只有默认摄像头有 AI 抽帧）
const frameUrl = computed(() =>
  usingReal.value && live.value && viewMode.value === 'frame' && isDefaultCam.value
    ? api.latestFrame(status.value?.last_seen)
    : ''
)

// 可见光：MJPEG 长连接。注意这里不能依赖 live，否则每 5 秒轮询
// 都会生成新 URL，浏览器会把流反复掐断重连。
const streamUrl = computed(() =>
  wantStream.value && camHasSource.value && (viewMode.value === 'visible' || viewMode.value === 'blend')
    ? api.liveStream(viewCam.value)
    : ''
)

// 热成像：同一台双光摄像机的第二路通道，后端按 channel=2 推导地址
const thermalUrl = computed(() =>
  wantStream.value && camHasSource.value && hasThermal.value && (viewMode.value === 'thermal' || viewMode.value === 'blend')
    ? api.liveStreamThermal(viewCam.value)
    : ''
)

const linkState = computed(() => {
  if (!conn.online) return 'off'
  if (cameraOnline.value && !stalled.value && live.value) return 'ok'      // 画面和分析都在
  if (cameraOnline.value || live.value) return 'warn'                       // 只有一边在
  return 'off'
})
const linkText = computed(() => {
  if (!conn.online) return '后端未连接'
  const pic = cameraOnline.value ? '画面在线' : cameraConnecting.value ? '画面连接中' : '画面未出'
  const pipe = stalled.value
    ? `分析中断 ${stalledMin.value} 分钟`
    : live.value ? '分析在线' : '分析未推数据'
  return `${pic} · ${pipe}`
})

// 画面链路与分析链路分开判：摄像头有没有推流，和流水线有没有把结果推过来，
// 是两件独立的事。混在一个 online 里就会出现「视频明明在动，却写摄像头未开启」。
const camera = computed(() => status.value?.camera || null)
const cameraOnline = computed(() => {
  const sc = selCam.value
  if (sc) return !!sc.online || (isDefaultCam.value && !!camera.value?.online)
  return !!camera.value?.online
})
const cameraConnecting = computed(() => !!camera.value?.running)
const pipeFresh = computed(() => !!status.value?.pipeline?.fresh)
const stalledMin = computed(() => dashboard.value?.pilot?.stalledMin ?? 0)

const stageText = computed(() => status.value?.stage || '—')
const pigletNow = computed(() => status.value?.piglet_count ?? '—')
const bornText = computed(() => {
  const card = dashboard.value?.statCards?.find((c) => c.key === 'born')
  return card ? card.value : '—'
})
const firstAt = computed(() => dashboard.value?.fourAnswers?.[0]?.value || '—')
const latency = computed(() => (usingReal.value ? status.value?.latency_s : null))

// 热成像副路指标：流水线本地算，模型不参与，所以夜间也能给出「有没有活体」
const thermal = computed(() => (usingReal.value ? status.value?.thermal || null : null))
const isNight = computed(() => !!(usingReal.value && status.value?.night))
// 热成像指标是流水线自己算的，没推数据时这里只能说「未接入」，
// 不能写成「摄像头未开启」——那是画面链路的事，会把排查方向带偏。
const thermalText = computed(() => {
  if (!thermal.value) return pipeFresh.value ? '未检出' : '未接入（流水线未推数据）'
  return thermal.value.alive ? `有 · ${thermal.value.blobs} 团` : '未检出活体'
})
const hotPctText = computed(() => (thermal.value ? `${thermal.value.hot_pct}%` : '未接入'))

// 视频源地址：优先取当前选中摄像头登记的真实源（已打码），拿不到再退回 /api/live/status
const rtsp = computed(() => {
  const sc = selCam.value
  if (sc) {
    if (sc.rtsp) return sc.rtspMasked || String(sc.rtsp).replace(/\/\/([^:@/]+):([^@/]+)@/, '//$1:***@')
    return ''
  }
  const real = status.value?.source
  if (usingReal.value && real) {
    return String(real).replace(/\/\/([^:@/]+):([^@/]+)@/, '//$1:***@')
  }
  return ''
})

// 从 rtsp://host:port/path 取主机；http(s) 源同样取 host:port，单独一行展示
const sourceHost = computed(() => {
  const m = rtsp.value.match(/^(?:rtsps?|https?):\/\/(?:[^@/]*@)?([^/:]+)(?::(\d+))?/)
  if (!m) return ''
  return m[2] ? `${m[1]}:${m[2]}` : m[1]
})

// ---------------------------------------------------------------- 直播下方的告警流
const levelColor = { urgent: '#d24a36', warn: '#e0a13d', info: '#0ea5e9' }
const levelText = { urgent: '紧急', warn: '重要', info: '提示' }

// 告警只来自真实接口（与告警中心同一份 source），没有就是空列表
const alertSource = computed(() =>
  Array.isArray(liveAlerts.value) ? liveAlerts.value : []
)

const pendingCount = computed(() => alertSource.value.filter((a) => a.status !== 'done').length)

// 未处理的排前面，其次按时间倒序（服务端已是倒序，稳定排序不破坏）
const alertRows = computed(() => {
  const rank = (s) => (s === 'done' ? 1 : 0)
  return [...alertSource.value]
    .sort((x, y) => rank(x.status) - rank(y.status))
    .slice(0, 5)
    .map((a) => ({ ...a, hhmm: fmtTime(a.time) }))
})

function fmtTime(t) {
  if (!t) return '—'
  const s = String(t)
  return s.length >= 16 ? s.slice(5, 16) : s
}

// 滚动式展示：一屏放 3 条，超出的自动向上轮播（悬停暂停，可点进去处理）
const VISIBLE_ROWS = 3
const ROW_H = 64

const alertScroll = computed(() => alertRows.value.length > VISIBLE_ROWS)

// 无缝循环需要把整份内容复制一遍，动画滚到 -50% 正好接上
const scrollRows = computed(() => {
  const base = alertRows.value
  if (!alertScroll.value) return base.map((a) => ({ ...a, _k: a.id, _dup: false }))
  return [...base, ...base].map((a, i) => ({
    ...a,
    _k: `${a.id}-${i}`,
    _dup: i >= base.length
  }))
})

// 约 3.5 秒滚一行，条数越多一轮越久（速度保持恒定）
const scrollDur = computed(() => `${alertRows.value.length * 3.5}s`)
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div></div>
      <div class="head-right">
        <div class="pill"><span class="dot" :class="linkState"></span>{{ linkText }}</div>
        <div class="pill" v-if="usingReal && !live && status?.last_seen"><el-icon><Timer /></el-icon>最后数据 {{ status.last_seen }}</div>
        <div class="pill" v-if="status?.every_sec"><el-icon><Timer /></el-icon>抽帧 {{ status.every_sec }} 秒 / 帧</div>
        <div class="pill" v-if="frameSize"><el-icon><Camera /></el-icon>{{ frameSize.w }}×{{ frameSize.h }}</div>
        <el-button size="small" plain @click="openRec"><el-icon><VideoPlay /></el-icon>录像回放</el-button>
      </div>
    </div>

    <div class="panel toolbar">
      <div class="cam-pick" title="切换摄像头">
        <el-icon><VideoCamera /></el-icon>
        <el-select
          v-model="viewCam"
          size="small"
          class="cam-select"
          placeholder="选择摄像头"
          :teleported="true"
          @change="onCamChange"
        >
          <el-option
            v-for="c in cameras"
            :key="c.id"
            :label="camOptionLabel(c)"
            :value="c.id"
            :disabled="!c.rtsp"
          />
        </el-select>
      </div>
      <div class="seg" role="group" aria-label="画面来源">
        <button
          type="button"
          :class="{ on: viewMode === 'visible' }"
          title="摄像机可见光通道（彩色），白天用这个"
          @click="viewMode = 'visible'"
        >可见光</button>
        <button
          type="button"
          :class="{ on: viewMode === 'thermal' }"
          :disabled="!hasThermal"
          :title="hasThermal ? '同一台双光摄像机的热成像通道，靠体热成像，暗光下也能看见猪' : '当前摄像头未配置热成像通道（地址里没有 channel=）'"
          @click="hasThermal && (viewMode = 'thermal')"
        >热成像</button>
        <button
          type="button"
          :class="{ on: viewMode === 'blend' }"
          :disabled="!hasThermal"
          :title="hasThermal ? '可见光打底 + 热成像提亮，发热的猪体会自己浮出来' : '当前摄像头未配置热成像通道'"
          @click="hasThermal && (viewMode = 'blend')"
        >叠加</button>
        <button
          type="button"
          :class="{ on: viewMode === 'frame' }"
          :disabled="!isDefaultCam"
          :title="isDefaultCam ? '流水线真正喂给模型的每一帧，5 秒一张' : `AI 抽帧只来自流水线分析的 ${defaultCamId || 'CAM-01'}`"
          @click="isDefaultCam && (viewMode = 'frame')"
        >AI 抽帧</button>
      </div>
      <span class="stream-fixed mono">
        {{ frameSize ? `${modeLabel} ${frameSize.w}×${frameSize.h}` : (selCam ? `${selCam.id} · 等待画面` : '单路 RTSP 流') }}
      </span>
      <div class="spacer"></div>
      <span class="muted tiny">
        {{ isDefaultCam && status?.every_sec ? `每 ${status.every_sec} 秒抽一帧` : '单路 RTSP 流' }} · 模型只输出阶段与头数，不输出检测框
      </span>
    </div>

    <div class="live-layout">
      <div class="left-col">
        <div ref="stageRef" class="panel stage">
          <VideoTile
            :camera="cam"
            :stream="streamUrl"
            :thermal="thermalUrl"
            :mode="viewMode"
            :frame="frameUrl"
            :frame-time="usingReal ? status?.last_seen : ''"
            :show-clock="true"
            @size="frameSize = $event"
          />
        </div>

        <div class="panel alert-panel">
          <div class="panel-head alert-head">
            <div class="ah-left">
              <div class="panel-title">实时告警</div>
              <span v-if="pendingCount" class="ah-badge">{{ pendingCount }} 条待处理</span>
              <span v-else class="ah-clear"><el-icon><CircleCheck /></el-icon>暂无待处理</span>
            </div>
            <div class="ah-right">
              <span class="src-tag" :class="{ bad: stalled }">
                {{ stalled ? '中断' : usingReal ? '实时' : (conn.online ? '等待数据' : '未连接') }}
              </span>
              <router-link to="/alerts" class="ah-more">告警中心 →</router-link>
            </div>
          </div>

          <div
            v-if="alertRows.length"
            class="alert-list"
            :class="{ 'is-scrolling': alertScroll }"
            :style="alertScroll ? { height: VISIBLE_ROWS * ROW_H + 'px' } : null"
          >
            <div class="scroll-track" :style="{ '--dur': scrollDur }">
              <router-link
                v-for="a in scrollRows"
                :key="a._k"
                :aria-hidden="a._dup || undefined"
                :tabindex="a._dup ? -1 : undefined"
                to="/alerts"
                class="alert-row"
                :class="{ done: a.status === 'done' }"
              >
                <span class="lv-bar" :style="{ background: levelColor[a.level] || '#94a3b8' }"></span>
                <div class="ar-main">
                  <div class="ar-top">
                    <b class="ar-type">{{ a.type }}</b>
                    <span class="ar-lv" :style="{ color: levelColor[a.level] || '#64748b' }">
                      {{ levelText[a.level] || '提示' }}
                    </span>
                    <span class="spacer"></span>
                    <span class="ar-time mono">{{ a.hhmm }}</span>
                    <span class="ar-status" :class="a.status">
                      {{ a.status === 'done' ? '已处理' : a.status === 'doing' ? '处理中' : '待处理' }}
                    </span>
                  </div>
                  <p class="ar-desc">{{ a.desc }}</p>
                </div>
                <el-icon class="ar-arrow"><ArrowRight /></el-icon>
              </router-link>
            </div>
          </div>
          <div v-else class="alert-empty">
            <el-icon><CircleCheck /></el-icon>当前无告警，管线运行正常
          </div>
        </div>
      </div>

      <aside class="panel side">
        <div class="panel-head" style="padding-bottom: 10px">
          <div>
            <div class="panel-title">通道信息</div>
            <div class="panel-sub mono">{{ sourceHost || '—' }}</div>
          </div>
          <span class="st-online" v-if="cameraOnline"><i></i>在线</span>
          <span class="st-online off" v-else><i></i>{{ conn.online ? '离线' : '未连接' }}</span>
        </div>
        <div class="side-body">
          <div class="kv"><span>位置</span><b>{{ locationText }}</b></div>
          <div class="kv"><span>视频源</span><b class="mono">{{ sourceHost || '—' }}</b></div>
          <div class="kv"><span>分辨率</span><b class="mono">{{ frameSize ? `${frameSize.w}×${frameSize.h}` : '—' }}</b></div>
          <div class="kv"><span>抽帧间隔</span><b class="mono">{{ !isDefaultCam ? '该路未做 AI 分析' : (status?.every_sec ? `${status.every_sec} 秒 / 帧` : (usingReal && !pipeFresh ? '流水线未推数据' : '—')) }}</b></div>
          <div class="kv"><span>单帧推理</span><b class="mono">{{ !isDefaultCam ? '该路未做 AI 分析' : (latency ? latency + ' 秒' : (usingReal && !pipeFresh ? '流水线未推数据' : '—')) }}</b></div>
          <div class="kv"><span>本次已分析</span><b class="mono">{{ !isDefaultCam ? '—' : `${usingReal ? (status?.analyzed ?? '—') : '—'} 帧` }}</b></div>
          <div v-if="viewMode === 'thermal' || viewMode === 'blend'" class="rtsp-hint">
            热成像取同一路视频的 <code>channel=2</code>，后端自动推导，不用另填
          </div>

          <div class="divider"></div>
          <div class="side-title">当前监测对象</div>
          <div class="kv"><span>耳标 / 胎次</span><b class="mono">{{ sowMeta }}</b></div>
          <div class="kv"><span>产程开始</span><b class="mono">{{ realSow?.firstPigletAt || '未开始' }}</b></div>
          <div class="kv"><span>已产 / 当前帧</span><b v-if="isDefaultCam">{{ bornText }} 头 / {{ pigletNow }} 头</b><b v-else>{{ realSow?.born ?? '—' }} 头 / —</b></div>

          <div class="divider"></div>
          <div class="side-title">AI 分析</div>
          <div v-if="!isDefaultCam" class="ai-note">
            <el-icon><InfoFilled /></el-icon>
            <span>该路未接入 AI 分析：流水线只分析 {{ defaultCamId || 'CAM-01' }}，切换回默认摄像头可看阶段与热成像指标。</span>
          </div>
          <template v-else>
            <div class="ai-line"><span>当前阶段</span><b>{{ stageText }}</b></div>
            <div class="ai-line"><span>当前帧判读</span><b>仔猪 {{ pigletNow }} 头</b></div>
            <div class="ai-line"><span>热成像活体</span><b>{{ thermalText }}</b></div>
            <div class="ai-line"><span>热区占比</span>
              <b>{{ hotPctText }}</b>
            </div>
            <div class="ai-line" v-if="thermal && thermal.body_small">
              <span>小热团（估）</span><b>{{ thermal.body_small }} 团</b>
            </div>
            <div class="ai-line" v-if="isNight"><span>夜间模式</span><b>已启用 · 按热成像判活体</b></div>
          </template>

          <div class="side-actions">
            <el-button size="small" plain @click="toggleFullscreen"><el-icon><FullScreen /></el-icon>全屏</el-button>
            <el-button size="small" plain @click="shot"><el-icon><Camera /></el-icon>截图</el-button>
          </div>
        </div>
      </aside>
    </div>

    <el-drawer v-model="recVisible" title="录像回放" size="520px">
      <div v-if="recLoading" class="rec-empty">正在读取录像列表…</div>
      <div v-else-if="recErr" class="rec-empty rec-err">
        {{ recErr }}<br />
        <button class="rec-retry" @click="loadRec">重试</button>
      </div>
      <template v-else>
        <div v-if="playing" class="rec-player">
          <video :src="api.recordingUrl(playing)" controls autoplay playsinline class="vid"></video>
          <div class="rec-now mono">{{ playing }}</div>
        </div>
        <div class="rec-switch-row">
          <div class="rec-switch-label">
            <span>本机录制</span>
            <span class="rec-switch-sub">分段存到本机 recordings/，接硬盘录像机前可随时暂停</span>
          </div>
          <el-switch v-model="recOn" :loading="recSwitching" active-text="开启" inactive-text="关闭" @change="toggleRec" />
        </div>
        <div v-if="recHint" class="rec-state" :class="{ bad: recBad && recs.length === 0 }">
          {{ recHint }}
          <button class="rec-refresh" @click="loadRec">刷新</button>
        </div>
        <div v-if="!recExists" class="rec-empty">
          后端还没生成录像目录。<br />
          录制开启后会自动创建「后端/recordings」，每 10 分钟保存一段 mp4。
        </div>
        <div v-else-if="!recs.length" class="rec-empty">
          还没有录像。<br />
          摄像头的流正常出画面后，录满第一段（10 分钟）这里就会出现。
        </div>
        <div v-else class="rec-list">
          <div class="rec-head">
            <span>共 {{ recs.length }} 段 · {{ (recTotal / 1073741824).toFixed(2) }} GB</span>
            <button class="rec-refresh" @click="loadRec">刷新</button>
          </div>
          <div
            v-for="r in recs"
            :key="r.name"
            class="rec-item"
            :class="{ on: playing === r.name, empty: !r.size }"
            @click="r.size && play(r.name)"
          >
            <el-icon class="rec-ico"><VideoPlay /></el-icon>
            <span class="rec-time mono">{{ r.time }}</span>
            <span class="rec-size">{{ r.size ? (r.size / 1048576).toFixed(1) + ' MB' : '空文件' }}</span>
          </div>
        </div>
      </template>
    </el-drawer>
  </div>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  margin-bottom: 16px;
}

.head-right { display: flex; align-items: center; gap: 10px; }

.pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 5px 12px;
  font-size: 12px;
  color: var(--text-2);
}

.dot { width: 6px; height: 6px; border-radius: 50%; }
.dot.ok { background: #3b82f6; }
.dot.warn { background: #e0a13d; }
.dot.off { background: #cbd5e1; }

.src-mark { color: #2563eb; }

.st-online.off {
  color: #8892a6;
  background: #f4f6fa;
  border-color: #e2e8f2;
}

.st-online.off i { background: #b9c4d1; }

.st-online {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  color: #2563eb;
  background: #eaf1fe;
  border: 1px solid #d7e3fb;
  border-radius: 999px;
  padding: 2px 9px;
}

.st-online i {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: #2563eb;
}

.toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 14px;
  margin-bottom: 14px;
}

.sw { display: flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--text-2); }

/* 摄像头切换 */
.cam-pick {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--text-2);
}
.cam-select { width: 200px; }

/* 画面来源切换：实时视频 / AI 抽帧 */
.seg {
  display: inline-flex;
  background: #f2f5fa;
  border: 1px solid #e6ecf6;
  border-radius: 8px;
  padding: 2px;
  gap: 2px;
}

.seg button {
  border: none;
  background: transparent;
  color: var(--text-2);
  font-size: 12.5px;
  line-height: 1;
  padding: 6px 12px;
  border-radius: 6px;
  cursor: pointer;
  transition: background 0.15s ease, color 0.15s ease;
}

.seg button:hover { color: var(--text-1); }

.seg button:disabled {
  opacity: 0.42;
  cursor: not-allowed;
}
.seg button:disabled:hover { color: var(--text-2); }

.seg button.on {
  background: #fff;
  color: #2563eb;
  font-weight: 500;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}

.stream-fixed {
  font-size: 12px;
  color: var(--text-2);
  background: #f2f5fa;
  border: 1px solid #e6ecf6;
  border-radius: 6px;
  padding: 4px 10px;
}
.spacer { flex: 1; }
.tiny { font-size: 11.5px; }

.live-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 320px;
  gap: 16px;
  align-items: start;
}

.stage { padding: 14px; }

.stage:fullscreen {
  padding: 0;
  background: #0b1017;
  display: flex;
  align-items: center;
  justify-content: center;
}

/* 全屏时不要只居中：.tile/.scene 原本没有显式宽高（scene 内全是绝对定位），
   父级一变成 flex 居中就会塌成 0×0 黑屏，这里把画面真正铺满 */
.stage:fullscreen :deep(.tile) {
  width: 100%;
  height: 100%;
  border: 0;
  border-radius: 0;
}

.stage:fullscreen :deep(.scene) {
  width: 100%;
  height: 100%;
  aspect-ratio: auto;
}

.side { overflow: hidden; }

.side-body { padding: 4px 18px 16px; }

.kv {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  font-size: 12px;
  padding: 5px 0;
  color: var(--text-3);
}

.kv b { color: var(--text-1); font-weight: 500; }
.text-warn { color: #c08426 !important; }

.battery {
  height: 6px;
  border-radius: 4px;
  background: #eef1f7;
  overflow: hidden;
  margin: 2px 0 6px;
}

.battery-fill {
  height: 100%;
  background: linear-gradient(90deg, #60a5fa, #2563eb);
  border-radius: 4px;
  transition: width 0.3s ease;
}

.battery-fill.low { background: #e0a13d; }
.battery-fill.bad { background: #d24a36; }

.rtsp {
  font-size: 11px;
  color: var(--text-2);
  background: #f7f9fd;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 7px 9px;
  word-break: break-all;
  line-height: 1.5;
}

.rtsp-hint {
  font-size: 11px;
  color: var(--text-3);
  line-height: 1.55;
  margin-top: 6px;
}

.rtsp-hint code {
  background: #f2f5fa;
  border-radius: 4px;
  padding: 0 4px;
}

.divider { height: 1px; background: var(--border); margin: 12px 0 10px; }

.side-title { font-size: 12px; font-weight: 600; color: var(--text-2); margin-bottom: 6px; }

.ai-line {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  padding: 4px 0;
  color: var(--text-3);
}

.ai-line b { color: var(--text-1); font-weight: 500; }

.ai-note {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-3);
  background: #f7f9fd;
  border: 1px dashed var(--border);
  border-radius: 8px;
  padding: 9px 10px;
}
.ai-note .el-icon { margin-top: 2px; flex-shrink: 0; }

.side-actions { display: flex; gap: 8px; margin-top: 14px; }

/* ---------------------------------------------------------------- 直播下方的告警流 */
.left-col {
  display: flex;
  flex-direction: column;
  gap: 16px;
  min-width: 0;
}

.alert-panel { overflow: hidden; }

.alert-head {
  padding: 14px 18px 12px;
  align-items: center;
}

.ah-left { display: flex; align-items: center; gap: 10px; }

.ah-badge {
  font-size: 11.5px;
  color: #c8422e;
  background: #fdecea;
  border: 1px solid #f6cdc5;
  border-radius: 999px;
  padding: 1px 9px;
  line-height: 18px;
}

.ah-clear {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11.5px;
  color: #2563eb;
}

.ah-right { display: flex; align-items: center; gap: 12px; }

.src-tag {
  font-size: 11px;
  color: #2563eb;
  background: #eaf1fe;
  border: 1px solid #d7e3fb;
  border-radius: 999px;
  padding: 1px 8px;
  line-height: 17px;
}

.src-tag.bad {
  color: #c8422e;
  background: #fdecea;
  border-color: #f6cdc5;
}

.ah-more {
  font-size: 12px;
  color: #2563eb;
  text-decoration: none;
}

.ah-more:hover { text-decoration: underline; }

.alert-list {
  overflow: hidden;
  position: relative;
}

.scroll-track { will-change: transform; }

/* 条数超过一屏才滚；鼠标进入或键盘聚焦时暂停，方便点进告警中心 */
.alert-list.is-scrolling .scroll-track {
  animation: alert-scroll var(--dur, 18s) linear infinite;
}

/* 进出的半行做上下渐隐，避免"被切一半"的生硬感 */
.alert-list.is-scrolling {
  -webkit-mask-image: linear-gradient(to bottom, transparent 0, #000 10px, #000 calc(100% - 10px), transparent 100%);
  mask-image: linear-gradient(to bottom, transparent 0, #000 10px, #000 calc(100% - 10px), transparent 100%);
}

.alert-list.is-scrolling:hover .scroll-track,
.alert-list.is-scrolling:focus-within .scroll-track {
  animation-play-state: paused;
}

@keyframes alert-scroll {
  from { transform: translateY(0); }
  to { transform: translateY(-50%); }
}

@media (prefers-reduced-motion: reduce) {
  .alert-list.is-scrolling .scroll-track { animation: none; }
}

.alert-row {
  display: flex;
  align-items: center;
  gap: 10px;
  height: 64px;
  box-sizing: border-box;
  padding: 0 18px;
  border-top: 1px solid var(--border);
  transition: background 0.15s ease;
  text-decoration: none;
  color: inherit;
}

.alert-row:hover { background: #f8fafd; }
.alert-row:hover .ar-arrow { color: #2563eb; transform: translateX(2px); }
.alert-row.done { opacity: 0.62; }

.lv-bar {
  width: 3px;
  flex: 0 0 3px;
  height: 34px;
  align-self: center;
  border-radius: 3px;
}

.ar-main { flex: 1; min-width: 0; }

.ar-top { display: flex; align-items: center; gap: 8px; }

.ar-type { font-size: 13px; font-weight: 600; color: var(--text-1); }

.ar-lv { font-size: 11.5px; }

.ar-conf { font-size: 11px; color: var(--text-3); }

.ar-time { font-size: 11.5px; color: var(--text-3); }

.ar-status {
  font-size: 11px;
  border-radius: 999px;
  padding: 0 8px;
  line-height: 18px;
  border: 1px solid transparent;
  white-space: nowrap;
}

.ar-status.pending { color: #c8422e; background: #fdecea; border-color: #f6cdc5; }
.ar-status.doing { color: #a9741c; background: #fbf2e2; border-color: #f0ddb9; }
.ar-status.done { color: #51637a; background: #eef1f6; border-color: #dde4ee; }

.ar-desc {
  font-size: 12px;
  color: var(--text-2);
  line-height: 1.55;
  margin: 4px 0 0;
  display: -webkit-box;
  -webkit-line-clamp: 1;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.ar-arrow {
  color: #9aa7b8;
  font-size: 13px;
  flex: 0 0 auto;
  transition: color 0.15s ease, transform 0.15s ease;
}

.alert-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 22px;
  font-size: 12.5px;
  color: var(--text-3);
  border-top: 1px solid var(--border);
}

@media (max-width: 1180px) {
  .live-layout { grid-template-columns: minmax(0, 1fr); }
  .side-body { padding: 4px 14px 16px; }
}

@media (max-width: 640px) {
  .page-head { flex-direction: column; align-items: flex-start; gap: 10px; }
  .toolbar { flex-wrap: wrap; gap: 8px 10px; }
  .toolbar .spacer { display: none; }
  .alert-head { padding: 12px 14px 10px; }
  .ar-conf { display: none; }
}

/* ---------------- 录像回放抽屉 ---------------- */
.rec-empty {
  font-size: 12.5px;
  color: var(--text-3);
  line-height: 1.9;
  text-align: center;
  padding: 44px 14px;
}
.rec-err { color: #b45309; }
.rec-retry {
  margin-top: 10px;
  border: 1px solid #cbd5e1;
  background: #fff;
  color: #2563eb;
  border-radius: 8px;
  padding: 5px 14px;
  font-size: 12px;
  cursor: pointer;
}
.rec-retry:hover { border-color: #93b4f5; background: #f5f9ff; }
.rec-state {
  font-size: 11.5px;
  color: var(--text-3);
  background: #f6f8fc;
  border: 1px solid #e6ecf6;
  border-radius: 8px;
  padding: 6px 10px;
  margin-bottom: 10px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.rec-state.bad { color: #b45309; background: #fff8ec; border-color: #f5e2bf; }
.rec-item.empty { opacity: 0.55; cursor: not-allowed; }
.rec-item.empty:hover { border-color: var(--border); background: #fff; }
.rec-player { margin-bottom: 16px; }
.vid {
  width: 100%;
  max-height: 300px;
  border-radius: 10px;
  background: #0b1220;
  display: block;
}
.rec-now {
  font-size: 11px;
  color: var(--text-3);
  margin-top: 6px;
  word-break: break-all;
}
.rec-list { display: flex; flex-direction: column; gap: 6px; }
.rec-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 11.5px;
  color: var(--text-3);
  padding: 0 2px 4px;
}
.rec-refresh {
  border: none;
  background: transparent;
  color: #2563eb;
  font-size: 11.5px;
  cursor: pointer;
  padding: 2px 4px;
}
.rec-refresh:hover { text-decoration: underline; }
.rec-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 12px;
  border: 1px solid var(--border);
  border-radius: 9px;
  cursor: pointer;
  font-size: 12.5px;
  background: #fff;
  transition: border-color 0.15s, background 0.15s;
}
.rec-item:hover { border-color: #b9cdf3; background: #f7faff; }
.rec-item.on { border-color: #2563eb; background: #eef4ff; }
.rec-ico { color: #2563eb; }
.rec-time { flex: 1; }
.rec-size { color: var(--text-3); font-size: 11.5px; }

.rec-switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 12px;
  margin-bottom: 10px;
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 8px;
  background: #fafbfc;
}
.rec-switch-label { display: flex; flex-direction: column; gap: 2px; font-size: 13px; color: var(--text-1, #0f172a); }
.rec-switch-sub { font-size: 11.5px; color: var(--text-2, #64748b); }
</style>
