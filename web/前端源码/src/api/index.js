// 后端数据服务客户端（server/pigapi.py）
//
// 地址解析顺序：
//   1. VITE_API_BASE 环境变量（构建时写死，适合部署到别的机器）
//   2. localStorage.pigapi_base（运行时手动指定，见 setApiBase）
//   3. 同源 /api —— 开发模式下由 vite proxy 转发，生产由 nginx 反代
//   4. 最后兜底 http://127.0.0.1:8081
import { reactive } from 'vue'

export const DEFAULT_REMOTE = 'http://127.0.0.1:8081'

export const conn = reactive({
  base: '',
  resolved: false,
  online: false,
  checked: false,
  lastOk: 0,
  lastError: ''
})

// ---------------------------------------------------------------- 登录态
const TOKEN_KEY = 'pigapi_token'
const USER_KEY = 'pigapi_user'
const ROLE_KEY = 'pigapi_role'
const OFFLINE_KEY = 'pigapi_offline_session'

export const auth = reactive({
  token: '',
  user: '',
  role: '',
  exp: 0,
  required: true,   // 后端是否开了鉴权（由 /api/health 的 auth 字段决定）
  checked: false
})

export function readToken() {
  try {
    return localStorage.getItem(TOKEN_KEY) || ''
  } catch {
    return ''
  }
}

// 离线演示会话：后端连不上时，本地记一个「已登录」标记，
// 让账密登录和路由守卫共用同一套登录态判断，避免两条路径行为不一致。
// 离线态没后端可校验角色，就按登录账号决定：默认管理员账号给 admin，其余给 user。
function offlineRoleFor(user) {
  return String(user || '').trim() === 'admin' ? 'admin' : 'user'
}
function setOfflineSession(user, role) {
  const r = role || offlineRoleFor(user)
  try {
    localStorage.setItem(OFFLINE_KEY, JSON.stringify({ user: user || '演示用户', role: r, at: Date.now() }))
  } catch { /* 忽略 */ }
  // 同时落地账号和角色，右上角用户信息 / 菜单权限离线时也能正确显示
  auth.user = user || ''
  auth.role = r
  try {
    localStorage.setItem(USER_KEY, auth.user)
    localStorage.setItem(ROLE_KEY, auth.role)
  } catch { /* 忽略 */ }
}
function hasOfflineSession() {
  try {
    return !!localStorage.getItem(OFFLINE_KEY)
  } catch {
    return false
  }
}
function clearOfflineSession() {
  try {
    localStorage.removeItem(OFFLINE_KEY)
  } catch { /* 忽略 */ }
}

function tokenExp(t) {
  try {
    const body = t.split('.')[0].replace(/-/g, '+').replace(/_/g, '/')
    const pad = '='.repeat((4 - (body.length % 4)) % 4)
    const bin = atob(body + pad)
    const bytes = Uint8Array.from(bin, (c) => c.charCodeAt(0))
    const payload = JSON.parse(new TextDecoder().decode(bytes))
    return Number(payload.exp) || 0
  } catch {
    return 0
  }
}

export function setSession(token, user, role) {
  auth.token = token || ''
  auth.user = user || ''
  auth.role = role || ''
  auth.exp = tokenExp(token)
  try {
    localStorage.setItem(TOKEN_KEY, auth.token)
    localStorage.setItem(USER_KEY, auth.user)
    localStorage.setItem(ROLE_KEY, auth.role)
  } catch {
    /* 隐私模式下忽略，这次会话仍可用 */
  }
}

export function clearSession() {
  auth.token = ''
  auth.user = ''
  auth.role = ''
  auth.exp = 0
  clearOfflineSession()
  try {
    localStorage.removeItem(TOKEN_KEY)
    localStorage.removeItem(USER_KEY)
    localStorage.removeItem(ROLE_KEY)
  } catch {
    /* 忽略 */
  }
}

/** 当前账号角色：admin（管理员）/ user（操作员）。未登录或未开鉴权时按管理员放行。 */
export function currentRole() {
  if (auth.role) return auth.role
  try {
    return localStorage.getItem(ROLE_KEY) || ''
  } catch {
    return ''
  }
}

/** 本地判断够不够用：有离线演示会话，或有 token 且没过期。过期最终以后端 401 为准。 */
export function isLoggedIn() {
  if (hasOfflineSession()) return true
  const t = readToken()
  if (!t) return false
  const exp = tokenExp(t)
  return !exp || exp * 1000 > Date.now()
}

export function currentUser() {
  try {
    return localStorage.getItem(USER_KEY) || '管理员'
  } catch {
    return '管理员'
  }
}

let unauthorizedCb = null
let redirecting = false

/** 由 main.js 注册：任何请求收到 401 就回到登录页 */
export function onUnauthorized(cb) {
  unauthorizedCb = cb
}

function fireUnauthorized() {
  clearSession()
  if (redirecting || !unauthorizedCb) return
  redirecting = true
  unauthorizedCb()
  setTimeout(() => (redirecting = false), 1500)
}

function withToken(url) {
  const t = readToken()
  if (!t) return url
  return url + (url.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(t)
}

let basePromise = null
let resolvedBase = null
// 四个接口并行请求，一次超时不该把整页判成离线——连续失败两次才亮红灯
let failStreak = 0

function normalize(b) {
  return String(b || '').replace(/\/+$/, '')
}

async function probeSameOrigin() {
  const ctrl = new AbortController()
  // 经 SSH 隧道/反代访问时，一次健康检查可能超过 1.5 秒；
  // 探得太短会误判"同源不可用"，然后退回本机 8081，整页显示未连接。
  const timer = setTimeout(() => ctrl.abort(), 6000)
  try {
    const res = await fetch('/api/health', { cache: 'no-store', signal: ctrl.signal })
    return res.ok
  } catch {
    return false
  } finally {
    clearTimeout(timer)
  }
}

function readStoredBase() {
  try {
    return localStorage.getItem('pigapi_base') || ''
  } catch {
    return ''            // 隐私模式/被禁用时 localStorage 会抛异常
  }
}

async function resolveBase() {
  const explicit = import.meta.env?.VITE_API_BASE || readStoredBase()
  if (explicit) return normalize(explicit)
  if (await probeSameOrigin()) return ''          // 同源，直接 /api/xxx
  // 探不通也可能只是链路慢：只要页面本身是 http(s)，仍按同源走；
  // 只有 file:// 打开这种没有同源的情况才退回本机默认端口。
  if (typeof location !== 'undefined' && /^https?:$/.test(location.protocol)) return ''
  return DEFAULT_REMOTE
}

export function ensureBase() {
  if (!basePromise) {
    basePromise = resolveBase().then((b) => {
      resolvedBase = b
      conn.base = b || (typeof location !== 'undefined' ? location.origin : '')
      conn.resolved = true
      return b
    })
  }
  return basePromise
}

async function request(path, { method = 'GET', body, timeout = 8000, silent401 = false } = {}) {
  const base = await ensureBase()
  const ctrl = new AbortController()
  const timer = setTimeout(() => ctrl.abort(), timeout)
  const headers = {}
  if (body) headers['Content-Type'] = 'application/json'
  const tk = readToken()
  if (tk) headers.Authorization = 'Bearer ' + tk
  try {
    const res = await fetch(base + path, {
      method,
      signal: ctrl.signal,
      headers,
      body: body ? JSON.stringify(body) : undefined,
      cache: 'no-store'
    })
    // 401 说明服务是通的，只是没登录 / 票据过期：不能按“离线”处理
    if (res.status === 401) {
      failStreak = 0
      conn.online = true
      conn.checked = true
      conn.lastOk = Date.now()
      if (!silent401) fireUnauthorized()
      return null
    }
    if (!res.ok) throw new Error('HTTP ' + res.status)
    const data = await res.json()
    failStreak = 0
    conn.online = true
    conn.checked = true
    conn.lastOk = Date.now()
    conn.lastError = ''
    return data
  } catch (e) {
    failStreak += 1
    // 连接槽位被长连接占满时，请求是「排队到超时」而不是服务挂了。
    // 所以要求连续失败 3 次、且距上次成功超过 10 秒，才认定离线，
    // 否则一次网络抖动就把整页打回演示画面。
    const cold = !conn.lastOk || Date.now() - conn.lastOk > 10000
    if (failStreak >= 3 && cold) conn.online = false
    conn.checked = true
    conn.lastError = String(e?.message || e)
    return null
  } finally {
    clearTimeout(timer)
  }
}

export const api = {
  health: () => request('/api/health', { timeout: 8000 }),
  me: () => request('/api/me', { silent401: true }),
  dashboard: () => request('/api/dashboard'),
  farrowing: () => request('/api/farrowing'),
  birthEvents: (filter = 'all') =>
    request('/api/birth-events?filter=' + encodeURIComponent(filter), { timeout: 8000 }),
  alerts: () => request('/api/alerts'),
  liveStatus: () => request('/api/live/status'),
  frames: (limit = 200) => request('/api/frames?limit=' + limit),
  sows: () => request('/api/sows'),
  cameras: (fresh = false) => request('/api/cameras' + (fresh ? '?fresh=1' : ''), { timeout: 8000 }),
  bindings: () => request('/api/bindings'),
  saveBinding: (sow, camera) => request('/api/binding', { method: 'POST', body: { sow, camera }, timeout: 5000 }),
  users: () => request('/api/users'),
  addUser: (data) => request('/api/user/add', { method: 'POST', body: data, timeout: 5000 }),
  deleteUser: (user) => request('/api/user/delete', { method: 'POST', body: { user }, timeout: 5000 }),
  resetPassword: (user, pass) => request('/api/user/reset', { method: 'POST', body: { user, pass }, timeout: 5000 }),
  changePassword: (old, nw) => request('/api/password', { method: 'POST', body: { old, new: nw }, timeout: 5000 }),
  addCamera: (data) => request('/api/camera/add', { method: 'POST', body: data, timeout: 5000 }),
  deleteCamera: (id) => request('/api/camera/delete', { method: 'POST', body: { id }, timeout: 5000 }),
  addSow: (data) => request('/api/sow/add', { method: 'POST', body: data, timeout: 5000 }),
  deleteSow: (id) => request('/api/sow/delete', { method: 'POST', body: { id }, timeout: 5000 }),
  datasets: () => request('/api/datasets'),
  datasetFrames: (name, limit = 24) =>
    request(`/api/datasets/${encodeURIComponent(name)}/frames?limit=${limit}`),
  models: () => request('/api/models'),
  /** 边缘盒子自身：磁盘、内存、负载、温度（设备上用 /proc 与 statvfs 读） */
  system: () => request('/api/system'),
  config: () => request('/api/config'),
  saveConfig: (patch) => request('/api/config', { method: 'POST', body: { config: patch }, timeout: 5000 }),
  handleAlert: (id, payload) => request(`/api/alerts/${id}/handle`, { method: 'POST', body: payload }),

  /** 登录：不走 request()，要拿到 401 的具体文案和限流秒数 */
  async login(user, pass) {
    const base = await ensureBase()
    const ctrl = new AbortController()
    const timer = setTimeout(() => ctrl.abort(), 6000)
    try {
      const res = await fetch(base + '/api/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ user, pass }),
        cache: 'no-store',
        signal: ctrl.signal
      })
      const data = await res.json().catch(() => null)
      if (res.ok && data?.ok) {
        setSession(data.token, data.user, data.role)
        clearOfflineSession()
        conn.online = true
        conn.checked = true
        conn.lastOk = Date.now()
        return { ok: true, offline: false }
      }
      // 后端不可用（反代 503/502/504）：数据服务没起时允许账密登录进入演示态，
      // 否则退出登录后再登就会被「pigapi 不可用」卡死在登录页。
      if (res.status === 503 || res.status === 502 || res.status === 504) {
        setOfflineSession(user, offlineRoleFor(user))
        conn.online = false
        conn.checked = true
        return { ok: true, offline: true }
      }
      return {
        ok: false,
        error: data?.error || `登录失败（HTTP ${res.status}）`,
        retryAfter: data?.retryAfter || 0
      }
    } catch (e) {
      // fetch 直接抛错（连不上/被中止）：同样按离线演示放行，保证账密能进
      setOfflineSession(user, offlineRoleFor(user))
      conn.online = false
      conn.checked = true
      return { ok: true, offline: true }
    } finally {
      clearTimeout(timer)
    }
  },

  async logout() {
    await request('/api/logout', { method: 'POST', body: {}, timeout: 2000, silent401: true })
    clearSession()
  },

  // 用 last_seen 当版本号，避免浏览器复用上一帧
  latestFrame(version) {
    const b = resolvedBase === null ? '' : resolvedBase
    return withToken(`${b}/api/live/latest.jpg?v=${encodeURIComponent(version || '0')}`)
  },
  /**
   * 实时画面（MJPEG 长连接）。后端自己拉 RTSP 转 MJPEG，
   * <img src> 直接就能播，不需要 hls.js / WebRTC。
   * 加 ts 是为了换源后不吃浏览器缓存。
   */
  liveStream(cam = '') {
    const b = resolvedBase === null ? '' : resolvedBase
    const camQ = cam ? `&cam=${encodeURIComponent(cam)}` : ''
    return withToken(`${b}/api/live/stream.mjpg?ts=${Date.now()}${camQ}`)
  },
  /** 热成像（红外）那一路，双光摄像机的 channel=2 */
  liveStreamThermal(cam = '') {
    const b = resolvedBase === null ? '' : resolvedBase
    const camQ = cam ? `&cam=${encodeURIComponent(cam)}` : ''
    return withToken(`${b}/api/live/stream-thermal.mjpg?ts=${Date.now()}${camQ}`)
  },
  streamStatus: () => request('/api/live/stream/status', { timeout: 3000 }),
  /** 试一下某个地址能不能出画面，返回 {ok,width,height,codec,error} */
  probeSource: (url) => request('/api/live/probe?url=' + encodeURIComponent(url), { timeout: 12000 }),
  /** 数据集里的单张原图（后端直接吐 jpg，不需要走 fetch） */
  datasetFrameUrl(name, file) {
    const b = resolvedBase === null ? '' : resolvedBase
    return withToken(`${b}/api/datasets/${encodeURIComponent(name)}/frame/${encodeURIComponent(file)}`)
  },
  /** 某条告警触发那一刻的现场图 */
  alertImageUrl(id) {
    const b = resolvedBase === null ? '' : resolvedBase
    return withToken(`${b}/api/alert/image?id=${encodeURIComponent(id)}`)
  },
  /** 录像回放：后端支持 Range，<video> 可以拖进度 */
  recordingUrl(name) {
    const b = resolvedBase === null ? '' : resolvedBase
    return withToken(`${b}/api/recording/${encodeURIComponent(name)}`)
  },
  recordings: () => request('/api/recordings', { timeout: 8000 }),
  /** 本机分段录像（recorder.sh）开关：开关文件 data/recorder.stop 不存在=开启 */
  recorder: () => request('/api/recorder', { timeout: 6000 }),
  setRecorder: (enabled) => request('/api/recorder', { method: 'POST', body: { enabled }, timeout: 6000 }),
  /** MinIO 识别帧：日期列表 / 某天帧列表 / 对象图片地址（<img> 用，带 ?token=） */
  minioDays: () => request('/api/minio/days', { timeout: 12000 }),
  minioFrames: (date, page = 1, size = 48) =>
    request(`/api/minio/frames?date=${encodeURIComponent(date)}&page=${page}&size=${size}`, { timeout: 15000 }),
  minioObjectUrl(key) {
    const b = resolvedBase === null ? '' : resolvedBase
    return withToken(`${b}/api/minio/object?key=${encodeURIComponent(key)}`)
  },
  prompt: () => request('/api/prompt', { timeout: 6000 }),
  savePrompt: (text) => request('/api/prompt', { method: 'POST', body: { prompt: text }, timeout: 8000 })
}

/**
 * 路由守卫用：判断这次访问要不要先去登录。
 * 返回 'ok'（放行）/ 'login'（去登录页）/ 'offline'（连不上，仍放行让页面显示未连接）
 */
export async function checkAuth() {
  const h = await api.health()
  auth.checked = true
  // 后端连不上时不再无条件放行：只有已有登录态（真 token 或离线演示会话）
  // 才放行进页面，否则一律回登录页——这样直接敲 #/live 无法绕过登录。
  if (!h) return isLoggedIn() ? 'offline' : 'login'
  auth.required = h.auth !== false
  if (!auth.required) return 'ok'
  if (!isLoggedIn()) return 'login'
  const me = await api.me()
  if (me?.ok) {
    auth.user = me.user
    auth.role = me.role || ''
    auth.token = readToken()
    try {
      localStorage.setItem(ROLE_KEY, auth.role)
    } catch {
      /* 忽略 */
    }
    return 'ok'
  }
  return 'login'
}

export function setApiBase(base) {
  const b = normalize(base)
  if (!b) return clearApiBase()
  if (!/^https?:\/\//i.test(b)) return false
  try {
    localStorage.setItem('pigapi_base', b)
  } catch {
    return false
  }
  failStreak = 0
  basePromise = null
  resolvedBase = null
  conn.resolved = false
  conn.online = false
  conn.checked = false
  return true
}

/** 清掉手动指定的地址，回到「同源 / 自动探测」 */
export function clearApiBase() {
  try {
    localStorage.removeItem('pigapi_base')
  } catch {
    /* 忽略 */
  }
  failStreak = 0
  basePromise = null
  resolvedBase = null
  conn.resolved = false
  conn.online = false
  conn.checked = false
}
