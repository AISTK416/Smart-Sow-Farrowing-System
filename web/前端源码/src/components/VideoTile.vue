<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'

const props = defineProps({
  camera: { type: Object, required: true },
  compact: { type: Boolean, default: false },
  // 实时画面（MJPEG 长连接，/api/live/stream.mjpg）；有它就优先播它
  stream: { type: String, default: '' },
  // 热成像那一路（同一台双光摄像机的 channel=2）
  thermal: { type: String, default: '' },
  // visible 只看可见光 / thermal 只看热成像 / blend 两路叠加
  mode: { type: String, default: 'visible' },
  // 真实帧地址（由 pigapi 的 /api/live/latest.jpg 提供）；传空则退回占位场景
  frame: { type: String, default: '' },
  // 这一帧的真实分析时间，显示在画面右下角；空则显示 —
  frameTime: { type: String, default: '' },
  // 画面右上角显示本机当前时间（实时画面页开；大厅小组件不开）
  showClock: { type: Boolean, default: false }
})

// 把真实帧的像素尺寸报给父组件，通道信息里显示分辨率用
const emit = defineEmits(['size'])

// 右上角时钟：取浏览器本机当前时间，每秒走一次，与后端/摄像头是否在线无关
const clockText = ref('')
let clockTimer = null
const _p2 = (n) => String(n).padStart(2, '0')
function tickClock() {
  const d = new Date()
  clockText.value = `${d.getFullYear()}-${_p2(d.getMonth() + 1)}-${_p2(d.getDate())} ${_p2(d.getHours())}:${_p2(d.getMinutes())}:${_p2(d.getSeconds())}`
}
function scheduleClock() {
  tickClock()
  // 对齐到整秒再触发下一次，避免长时间运行后跳秒
  clockTimer = setTimeout(scheduleClock, 1000 - new Date().getMilliseconds())
}
if (props.showClock) scheduleClock()
onUnmounted(() => clearTimeout(clockTimer))

const frameOk = ref(true)
const streamOk = ref(true)
const retryKey = ref(0)     // 推流断了以后自动重连用
let retryTimer = null
const thermalOk = ref(true)
const thermalKey = ref(0)
let thermalTimer = null
const size = ref(null)      // 真实帧像素尺寸，用于底部标注

// 空白看门狗。MJPEG 是「连上了但一帧不给」也不会触发 error 的长连接，
// 摄像头掉线那段时间打开页面就会永久空白，用户只能自己 F5。
// 这里每 4 秒量一次 img 有没有解出帧，连续两次为 0 就换 URL 重新连。
const visImg = ref(null)
const irImg = ref(null)
let visBlank = 0
let irBlank = 0

function watchdog() {
  const v = visImg.value
  if (v && liveSrc.value) {
    if (v.naturalWidth === 0) {
      visBlank += 1
      if (visBlank >= 2 && hasStream.value) { visBlank = 0; retryKey.value += 1 }
    } else visBlank = 0
  }
  const t = irImg.value
  if (t && thermalSrc.value) {
    if (t.naturalWidth === 0) {
      irBlank += 1
      if (irBlank >= 2) { irBlank = 0; thermalKey.value += 1 }
    } else irBlank = 0
  }
}
const wdTimer = setInterval(watchdog, 4000)
onUnmounted(() => clearInterval(wdTimer))

// 页面开久了 MJPEG 长连接会攒下旧帧（延迟从 2~3 秒拖到 10~20 秒）：
// 每 10 分钟、以及页面从后台回到前台时换一次 URL 重建连接（retryKey/thermalKey +1），立刻回到最新画面
const connTimer = setInterval(() => {
  retryKey.value += 1
  thermalKey.value += 1
}, 600000)
function onVisibility() {
  if (!document.hidden) {
    retryKey.value += 1
    thermalKey.value += 1
  }
}
document.addEventListener('visibilitychange', onVisibility)
onUnmounted(() => {
  clearInterval(connTimer)
  document.removeEventListener('visibilitychange', onVisibility)
})

function onFrameLoad(e) {
  frameOk.value = true
  streamOk.value = true
  const img = e?.target
  if (img?.naturalWidth) {
    size.value = { w: img.naturalWidth, h: img.naturalHeight }
    emit('size', size.value)
  }
}

// 推流断了（摄像头掉线、ffmpeg 被杀、token 过期）不要一直黑着，
// 8 秒后自动重连一次；接不上就退回 AI 抽帧那张静图。
function onImgError() {
  if (hasStream.value) {
    streamOk.value = false
    clearTimeout(retryTimer)
    retryTimer = setTimeout(() => {
      retryKey.value += 1
      streamOk.value = true
    }, 8000)
  } else {
    frameOk.value = false
  }
}

// 每次换 URL 都重新尝试加载；加载失败就静默回落到占位场景
watch(
  () => props.frame,
  () => { frameOk.value = true }
)
watch(
  () => props.stream,
  () => { streamOk.value = true; retryKey.value += 1; visBlank = 0 }
)
watch(
  () => props.thermal,
  () => { thermalOk.value = true; thermalKey.value += 1; irBlank = 0 }
)

// 热成像单独一套重连：两路是两条长连接，一路断不该拖死另一路
function onThermalLoad(e) {
  thermalOk.value = true
  if (props.mode === 'thermal' && e?.target?.naturalWidth) {
    size.value = { w: e.target.naturalWidth, h: e.target.naturalHeight }
    emit('size', size.value)
  }
}

function onThermalError() {
  thermalOk.value = false
  clearTimeout(thermalTimer)
  thermalTimer = setTimeout(() => {
    thermalKey.value += 1
    thermalOk.value = true
  }, 8000)
}

const hasStream = computed(() => !!(props.stream && streamOk.value))
const hasRealFrame = computed(() => !!(props.frame && frameOk.value))

const showVisible = computed(() => props.mode !== 'thermal')
const showThermal = computed(() => props.mode === 'thermal' || props.mode === 'blend')

// 一张图搞定两种来源：MJPEG 也是 <img>，浏览器自己会一帧帧换
const liveSrc = computed(() => {
  if (hasStream.value) {
    return props.stream + (props.stream.includes('?') ? '&' : '?') + 'r=' + retryKey.value
  }
  return hasRealFrame.value ? props.frame : ''
})

const thermalSrc = computed(() => {
  if (!showThermal.value || !props.thermal) return ''
  return props.thermal + (props.thermal.includes('?') ? '&' : '?') + 'tr=' + thermalKey.value
})

// 画面上已经有真实图像了吗（占位体型/扫描线只在完全没有图像时出现）
const pictureShown = computed(() =>
  !!liveSrc.value || (showThermal.value && !!thermalSrc.value && thermalOk.value)
)

// 画面左下角那行说明，写清这一格到底是什么画面
const pictureLabel = computed(() => {
  if (props.mode === 'blend') return '可见光 + 热成像'
  if (props.mode === 'thermal') return '热成像（红外）'
  return hasStream.value ? '摄像头实时画面' : '模型推理原帧'
})

</script>

<template>
  <div class="tile" :class="{ offline: !camera.online, compact }">
    <div class="scene">
      <div class="pen-floor"></div>
      <div class="grid-lines"></div>

      <img
        v-if="showVisible && liveSrc"
        ref="visImg"
        class="real-frame"
        :src="liveSrc"
        alt=""
        @load="onFrameLoad"
        @error="onImgError"
      />

      <!-- 热成像：单独看时铺满，叠加时用 screen 混合压一层热源 -->
      <img
        v-if="showThermal && thermalOk && thermalSrc"
        ref="irImg"
        class="real-frame thermal-layer"
        :class="{ solo: mode === 'thermal' }"
        :src="thermalSrc"
        alt=""
        @load="onThermalLoad"
        @error="onThermalError"
      />

      <div v-if="camera.online && !pictureShown" class="scan"></div>

      <template v-if="camera.online && !pictureShown">
        <div class="sow-body"></div>
        <div class="piglet p1"></div>
        <div class="piglet p2"></div>
        <div class="piglet p3"></div>
      </template>

      <div v-if="!camera.online" class="offline-mask">
        <el-icon :size="26"><VideoCameraFilled /></el-icon>
        <div class="offline-title">信号丢失</div>
        <div class="offline-sub">最后在线 {{ camera.lastOnline || '未知' }}</div>
      </div>

      <div class="tile-top">
        <div class="cam-name">
          <span class="rec" v-if="camera.online"></span>{{ camera.name }}
        </div>
        <div class="chips">
          <!-- 真实画面只说是什么画面，不再显示电量/信号：这台设备没有这两个传感器 -->
          <span class="chip ok" v-if="mode === 'blend'">双光叠加</span>
          <span class="chip ok" v-else-if="mode === 'thermal'">热成像</span>
          <span class="chip ok" v-else-if="hasStream">实时视频</span>
          <span class="chip ok" v-else-if="hasRealFrame">实时帧</span>
          <span class="chip" v-else>示意画面</span>
          <span class="chip clock mono" v-if="showClock">{{ clockText }}</span>
        </div>
      </div>

      <div class="tile-bottom" v-if="!compact">
        <template v-if="pictureShown || hasRealFrame">
          <template v-if="size">
            <span class="mono">{{ size.w }}×{{ size.h }}</span>
            <span class="sep">·</span>
          </template>
          <span class="mono">{{ pictureLabel }}</span>
        </template>
        <template v-else>
          <span class="mono">{{ camera.resolution }}</span>
          <span class="sep">·</span>
          <span class="mono">{{ camera.fps }}fps</span>
        </template>
        <span class="ts mono">{{ pictureShown ? 'LIVE' : hasRealFrame ? frameTime || '—' : '示意画面' }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.tile {
  border-radius: 12px;
  overflow: hidden;
  background: #0d1319;
  border: 1px solid #1b2530;
}

.scene {
  position: relative;
  aspect-ratio: 16 / 9;
  overflow: hidden;
}

.pen-floor {
  position: absolute;
  inset: 0;
  background:
    radial-gradient(circle at 50% 30%, rgba(110, 140, 180, 0.22), transparent 60%),
    linear-gradient(180deg, #1b2430 0%, #131b24 55%, #0e151c 100%);
}

.compact .pen-floor {
  background:
    radial-gradient(circle at 50% 40%, rgba(110, 150, 190, 0.16), transparent 65%),
    #10181f;
}

.grid-lines {
  position: absolute;
  inset: 0;
  background-image:
    linear-gradient(rgba(255, 255, 255, 0.03) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255, 255, 255, 0.03) 1px, transparent 1px);
  background-size: 40px 40px;
}

/* pigapi 推来的真实帧（AI 视觉分析 分析用的同一张图） */
.real-frame {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  filter: saturate(0.92) contrast(1.02);
}

/* 热成像层：叠加时先用亮度/对比把热成像的暗紫背景压成黑色，再 screen 上去。
   这样只有「热」的像素会亮起来，可见光的墙、地面、纸箱都保持原色。
   单纯 lighten / 半透明都会把整幅图染紫（实测对比过四种组合）。 */
.thermal-layer {
  mix-blend-mode: screen;
  opacity: 1;
  pointer-events: none;
  filter: brightness(0.55) contrast(2.4) saturate(1.3);
}

.thermal-layer.solo {
  mix-blend-mode: normal;
  opacity: 1;
  filter: none;
}

/* 占位体型：让检测框看起来是框在动物身上，而不是浮在空画面里 */
.sow-body {
  position: absolute;
  left: 33%;
  top: 40%;
  width: 28%;
  height: 24%;
  border-radius: 50%;
  background: radial-gradient(ellipse at 45% 40%, rgba(226, 232, 240, 0.22), rgba(148, 163, 184, 0.08) 70%, transparent 78%);
  filter: blur(3px);
}

.piglet {
  position: absolute;
  width: 5.5%;
  height: 6.5%;
  border-radius: 50%;
  background: radial-gradient(ellipse at 45% 40%, rgba(251, 191, 140, 0.34), rgba(180, 120, 80, 0.1));
  filter: blur(2px);
}

.p1 { left: 25.5%; top: 72%; }
.p2 { left: 38.5%; top: 74%; }
.p3 { left: 50.5%; top: 70.5%; }

.scan {
  position: absolute;
  left: 0;
  right: 0;
  height: 60px;
  background: linear-gradient(180deg, rgba(96, 165, 250, 0), rgba(96, 165, 250, 0.10));
  animation: scan 4.5s linear infinite;
}

@keyframes scan {
  0% { top: -60px; }
  100% { top: 100%; }
}

.tile-top {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 10px;
  background: linear-gradient(180deg, rgba(6, 10, 14, 0.72), transparent);
}

.cam-name {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: #e8eef4;
  letter-spacing: 0.2px;
}

.rec {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #e4553f;
  box-shadow: 0 0 0 2px rgba(228, 85, 63, 0.25);
  animation: blink 1.6s infinite;
}

@keyframes blink {
  50% { opacity: 0.25; }
}

.chips {
  display: flex;
  gap: 6px;
}

.chip {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.12);
  color: #dbe4ec;
  backdrop-filter: blur(4px);
}

.chip.ok { color: #93c5fd; }
.chip.warn { color: #f3c274; }
.chip.bad { color: #f79b8c; }

.chip.clock {
  color: #f2f6fa;
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.2px;
  background: rgba(6, 10, 14, 0.55);
  border: 1px solid rgba(255, 255, 255, 0.16);
}

.tile-bottom {
  position: absolute;
  bottom: 0;
  left: 0;
  right: 0;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 10px;
  font-size: 10.5px;
  color: #93a3b4;
  background: linear-gradient(0deg, rgba(6, 10, 14, 0.8), transparent);
}

.sep {
  opacity: 0.4;
}

.ts {
  margin-left: auto;
  color: #b7c5d3;
}

.offline-mask {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  color: #6c7c8c;
  background: #0c1217;
}

.offline-title {
  font-size: 12px;
  letter-spacing: 2px;
}

.offline-sub {
  font-size: 10.5px;
  color: #51606e;
}
</style>
