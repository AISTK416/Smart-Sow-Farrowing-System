<script setup>
import { computed, onMounted, onBeforeUnmount, ref, reactive } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api'
import { useLiveData } from '../api/useLive'

const { status, conn, refresh } = useLiveData()

// 摄像头清单与每台的真实状态都来自后端 /api/cameras：
// 在线 = 后端按它的 RTSP 地址真实探测可连通，或它当前真的在出帧（与流水线是否推帧无关）
const list = ref([])
const streamInfo = ref({ streaming: false, running: false, viewers: 0 })
const defaultCam = ref('')
async function loadCameras(fresh = false) {
  const d = await api.cameras(fresh)
  if (d && Array.isArray(d.cameras)) {
    list.value = d.cameras.map((c) => ({ ...c }))
    if (d.stream) streamInfo.value = d.stream
    if (d.defaultCamera) defaultCam.value = d.defaultCamera
  }
}

const onlineCount = computed(() => list.value.filter((c) => c.online).length)
const configuredCount = computed(() => list.value.filter((c) => c.rtsp).length)
const isStreaming = computed(() => !!streamInfo.value.streaming)
const onlineHint = computed(() => {
  if (!conn.checked) return '连接中…'
  if (!conn.online) return '未连数据服务'
  if (!list.value.length) return '还没有登记摄像头'
  if (onlineCount.value) return 'RTSP 地址可连通'
  return configuredCount.value ? '摄像头地址不可达' : '均未配置 RTSP 地址'
})
const streamHint = computed(() => {
  if (!conn.checked) return '连接中…'
  if (!conn.online) return '未连数据服务'
  if (isStreaming.value) return '正在向页面输出实时画面'
  if (streamInfo.value.running) return '已连上源，等待首帧'
  return '当前没有页面在看实时画面'
})
const stateText = (c) => (c.state === 'online' ? '在线' : c.state === 'unconfigured' ? '未配置地址' : '离线')

const sourceHostText = computed(() => {
  // rtsp / http 都解析出 host:port，http 源时页脚也不至于显示「未配置」
  const m = String(status.value?.source || '').match(/^(?:rtsps?|https?):\/\/(?:[^@/]*@)?([^/:]+)(?::(\d+))?/)
  return m ? (m[2] ? `${m[1]}:${m[2]}` : m[1]) : ''
})

// 磁盘占用只用于一条告警提示
const diskPct = ref(null)
let sysTimer = null
let camTimer = null
async function loadDisk() {
  const got = await api.system()
  if (got?.disk?.usedPct != null) diskPct.value = got.disk.usedPct
}
onMounted(() => {
  loadCameras()
  loadDisk()
  sysTimer = setInterval(loadDisk, 30000)
  camTimer = setInterval(() => loadCameras(), 10000)
})
onBeforeUnmount(() => {
  clearInterval(sysTimer)
  clearInterval(camTimer)
})
const diskBad = computed(() => diskPct.value !== null && diskPct.value >= 90)

async function refreshStatus() {
  await Promise.all([refresh(), loadCameras(true)])
  ElMessage.success(`已刷新：在线 ${onlineCount.value}/${list.value.length} 台 · ${isStreaming.value ? '正在出流' : '未出流'}`)
}

/* ---------------- 新增 / 删除摄像头 ---------------- */
const addVisible = ref(false)
const addBusy = ref(false)
const form = reactive({ id: '', label: '', rtsp: '' })

function openAdd() {
  form.id = ''
  form.label = ''
  form.rtsp = ''
  addVisible.value = true
}

async function submitAdd() {
  if (!form.id.trim()) {
    ElMessage.warning('请填摄像头编号')
    return
  }
  addBusy.value = true
  const res = await api.addCamera({ id: form.id.trim(), label: form.label.trim(), rtsp: form.rtsp.trim() })
  addBusy.value = false
  if (res?.ok) {
    addVisible.value = false
    await loadCameras()
    ElMessage.success('摄像头已添加')
  } else {
    ElMessage.error(res?.error || '添加失败')
  }
}

async function removeCam(row) {
  try {
    await ElMessageBox.confirm(`确定删除摄像头 ${row.id}？绑定它的母猪会自动解绑。`, '删除摄像头', {
      type: 'warning',
      confirmButtonText: '删除',
      cancelButtonText: '取消'
    })
  } catch {
    return
  }
  const res = await api.deleteCamera(row.id)
  if (res?.ok) {
    await loadCameras()
    ElMessage.success('已删除')
  } else {
    ElMessage.error(res?.error || '删除失败')
  }
}

// 查看画面：实时画面页支持切换摄像头，带上 cam 参数直接定位到这一台
function viewLive(cam) {
  if (!cam.rtsp) {
    ElMessage.info(`${cam.id} 未配置 RTSP 地址，暂无实时画面`)
    return
  }
  window.location.hash = `#/live?cam=${encodeURIComponent(cam.id)}`
}
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div></div>
      <div class="head-actions">
        <el-button size="small" plain @click="refreshStatus"><el-icon><Refresh /></el-icon>刷新状态</el-button>
        <el-button size="small" type="primary" @click="openAdd"><el-icon><Plus /></el-icon>添加摄像头</el-button>
      </div>
    </div>

    <!-- 统计：只放跟摄像头直接相关的（分辨率不再展示） -->
    <div class="sum">
      <div class="panel sum-card">
        <div class="sum-label">在线摄像机</div>
        <div class="sum-value">{{ onlineCount }}<span class="unit">/ {{ list.length }}</span></div>
        <div class="sum-hint" :class="{ bad: conn.online && configuredCount > 0 && onlineCount === 0 }">{{ onlineHint }}</div>
      </div>
      <div class="panel sum-card">
        <div class="sum-label">推流状态</div>
        <div class="sum-value small">{{ isStreaming ? '正在出流' : '未出流' }}</div>
        <div class="sum-hint">{{ streamHint }}</div>
      </div>
      <div class="panel sum-card">
        <div class="sum-label">摄像头总数</div>
        <div class="sum-value small">{{ list.length }} 路</div>
        <div class="sum-hint">已配置地址 {{ configuredCount }} 路</div>
      </div>
    </div>

    <div class="panel alert-strip" v-if="diskBad">
      <el-icon class="warn-icon"><WarningFilled /></el-icon>
      <div class="as-text">
        <b>设备磁盘已用 {{ diskPct }}%，空间不足</b>
        <span>抽帧图片持续累积，建议清理旧的抽帧目录。</span>
      </div>
    </div>

    <!-- 摄像机列表 -->
    <div class="panel">
      <div class="panel-head" style="padding-bottom: 12px">
        <div>
          <div class="panel-title">摄像机</div>
          <div class="panel-sub">有线双光（可见光 + 热成像）</div>
        </div>
      </div>

      <el-table :data="list" style="width: 100%">
        <el-table-column label="摄像机" min-width="220">
          <template #default="{ row }">
            <div class="cam-name">{{ row.label || row.id }}</div>
            <div class="muted tiny mono">{{ row.id }}</div>
          </template>
        </el-table-column>
        <el-table-column label="地址" min-width="240">
          <template #default="{ row }">
            <span v-if="row.rtsp" class="muted tiny mono">{{ row.rtspMasked }}</span>
            <span v-else class="muted tiny">未配置</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" min-width="150">
          <template #default="{ row }">
            <span
              class="st"
              :class="{ off: row.state === 'offline', wait: row.state === 'unconfigured' }"
              :title="row.error || ''"
            >
              <i class="st-dot"></i>{{ stateText(row) }}<template v-if="row.streaming"> · 出流中</template>
            </span>
          </template>
        </el-table-column>
        <el-table-column min-width="150" align="right">
          <template #default="{ row }">
            <el-button size="small" text type="primary" @click="viewLive(row)">查看画面</el-button>
            <el-button v-if="row.id !== 'CAM-01'" size="small" text type="danger" @click="removeCam(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <div class="net-note">
      <el-icon><Connection /></el-icon>
      默认摄像头的画面源取自「参数设置」里的实时画面源（当前 {{ sourceHostText || '未配置' }}）；在线状态按后端对每台 RTSP 地址的实际连通探测更新（每 10 秒自动刷新），手工登记的摄像头需填写真实地址。
    </div>

    <!-- 添加摄像头弹窗 -->
    <el-dialog v-model="addVisible" title="添加摄像头" width="440px">
      <el-form label-width="90px">
        <el-form-item label="编号" required>
          <el-input v-model="form.id" placeholder="如 CAM-02" />
        </el-form-item>
        <el-form-item label="名称">
          <el-input v-model="form.label" placeholder="如 2号产房" />
        </el-form-item>
        <el-form-item label="RTSP 地址">
          <el-input v-model="form.rtsp" placeholder="rtsp://...（可留空，接入后再填）" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="addVisible = false">取消</el-button>
        <el-button type="primary" :loading="addBusy" @click="submitAdd">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.page-head { display: flex; align-items: flex-start; justify-content: space-between; margin-bottom: 16px; }
.head-actions { display: flex; gap: 8px; }

.sum { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; margin-bottom: 16px; }
.sum-card { padding: 14px 18px; }
.sum-label { font-size: 12px; color: var(--text-3); }
.sum-value { margin-top: 6px; font-size: 24px; font-weight: 600; color: var(--text-1); line-height: 1.2; }
.sum-value.small { font-size: 19px; }
.sum-hint { margin-top: 4px; font-size: 11px; color: var(--text-3); }
.sum-hint.bad { color: #b3563f; }
.unit { font-size: 12px; font-weight: 400; color: var(--text-3); margin-left: 5px; }

.alert-strip {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 18px;
  margin-bottom: 16px;
  background: #fdf8ef;
  border-color: #f2e3c9;
}
.warn-icon { color: #d99a2b; font-size: 18px; }
.as-text { flex: 1; display: flex; flex-direction: column; gap: 3px; }
.as-text b { font-size: 13px; }
.as-text span { font-size: 12px; color: var(--text-2); }

.cam-name { font-size: 13px; font-weight: 500; }
.tiny { font-size: 11px; }
.mono { font-family: 'JetBrains Mono', Consolas, monospace; }
.muted { color: var(--text-3); }

.st { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: #2563eb; }
.st.off { color: #c8422e; }
.st.wait { color: var(--text-3); }
.st-dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }

.net-note { display: flex; align-items: center; gap: 8px; margin-top: 16px; font-size: 12px; color: var(--text-3); }

@media (max-width: 1100px) {
  .sum { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 640px) {
  .page-head { flex-direction: column; align-items: flex-start; gap: 10px; }
  .alert-strip { flex-wrap: wrap; }
}
</style>
