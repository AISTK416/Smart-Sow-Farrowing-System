// 全局轮询：多处页面共用一份数据，只起一个定时器
import { computed, ref } from 'vue'
import { api, conn } from './index'

const dashboard = ref(null)
const farrowing = ref(null)
const alerts = ref(null)
const status = ref(null)

const POLL_MS = 3000

let timer = null
let busy = false          // 上一轮还没回来就不再发下一轮，慢网下不会堆积请求
let visBound = false

async function tick() {
  if (busy) return
  busy = true
  try {
    // 故意一个一个来，不发「同时 4 个」。
    // 浏览器对同一域名只有 6 条并发连接，实时监控页开着 1~2 条永不释放的
    // MJPEG 长连接，并行 4 个请求正好把剩下的槽位占满，一旦排队超时就全判失败，
    // 页面会退回演示画面（现场表现：切到热成像/叠加后过一会儿变演示）。
    // 串行只占 1 个槽位，局域网里 4 个接口加起来也就一两百毫秒。
    const d = await api.dashboard()
    if (d) dashboard.value = d
    const f = await api.farrowing()
    if (f) farrowing.value = f
    const a = await api.alerts()
    if (a) alerts.value = a.alerts
    const s = await api.liveStatus()
    if (s) status.value = s
  } finally {
    busy = false
  }
}

function start() {
  if (timer) return
  tick()
  timer = setInterval(tick, POLL_MS)
}

function stop() {
  if (timer) {
    clearInterval(timer)
    timer = null
  }
}

// 手机锁屏 / 切到后台时停掉轮询，回来立刻补一次：省电，也不至于切回来看到过期数据
function bindVisibility() {
  if (visBound || typeof document === 'undefined') return
  visBound = true
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stop()
    else start()
  })
}

export function useLiveData() {
  bindVisibility()
  start()

  // ready：后端有真实产程数据；live：管线在最近 60 秒内还有帧进来
  const ready = computed(() => dashboard.value?.mode === 'live')
  const live = computed(() => !!status.value?.online)
  const usingReal = computed(() => conn.online && ready.value)
  // 断流：有真实数据但管线已经停了（超过 60 秒没有新帧）
  const stalled = computed(() => !!(ready.value && dashboard.value?.pilot?.stalled))

  return { dashboard, farrowing, alerts, status, conn, ready, live, usingReal, stalled, refresh: tick }
}
