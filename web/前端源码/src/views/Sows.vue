<script setup>
import { onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import StatusTag from '../components/StatusTag.vue'
import { api } from '../api'

const loading = ref(true)
const rows = ref([])
const counts = ref({ total: 0, farrowing: 0, toFarrow: 0, watch: 0, risk: 0, done: 0 })
const error = ref('')

const drawer = ref(false)
const current = ref(null)

// 绑定摄像头
const cameras = ref([])
const bindDialog = ref(false)
const bindSow = ref('')
const bindCam = ref('')
const saving = ref(false)
const bindTip = ref('')

// 新增 / 删除母猪
const addVisible = ref(false)
const addBusy = ref(false)
const addForm = reactive({ id: '', barn: '', pen: '', parity: null, camera: '' })
// 地点/胎次未配置或未填时统一显示「—」，不预填假地点/假胎次
function place(row) {
  return [row?.barn, row?.pen].filter(Boolean).join(' · ') || '—'
}
function parityText(p) {
  return p ? `第 ${p} 胎` : '—'
}
function openAdd() {
  addForm.id = ''
  addForm.barn = ''
  addForm.pen = ''
  addForm.parity = null
  addForm.camera = (cameras.value[0] && cameras.value[0].id) || ''
  addVisible.value = true
}
async function submitAdd() {
  if (!addForm.id.trim()) { ElMessage.warning('请填耳标号'); return }
  addBusy.value = true
  const sid = addForm.id.trim()
  const res = await api.addSow({ id: sid, barn: addForm.barn, pen: addForm.pen, parity: addForm.parity })
  if (res?.ok && addForm.camera) {
    // 添加后立刻把摄像头绑上，不用再加完手动点一次
    await api.saveBinding(sid, addForm.camera)
  }
  addBusy.value = false
  if (res?.ok) {
    addVisible.value = false
    await load()
    ElMessage.success('母猪已添加并绑定摄像头，产仔数请人工核填')
  } else {
    ElMessage.error(res?.error || '添加失败')
  }
}
async function removeSow(row, ev) {
  ev.stopPropagation()
  try {
    await ElMessageBox.confirm(`确定删除母猪 ${row.id}？`, '删除母猪', {
      type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消'
    })
  } catch { return }
  const res = await api.deleteSow(row.id)
  if (res?.ok) { await load(); ElMessage.success('已删除') }
  else ElMessage.error(res?.error || '删除失败')
}

async function load(silent = false) {
  if (!silent) loading.value = true
  const [d, c] = await Promise.all([api.sows(), api.cameras()])
  if (d && Array.isArray(d.sows)) {
    rows.value = d.sows
    counts.value = d.counts || counts.value
    error.value = ''
    // 打开抽屉/正在看的那头，同步刷新为最新状态与风险
    if (current.value) {
      const hit = d.sows.find((x) => x.id === current.value.id)
      if (hit) current.value = hit
    }
  } else {
    rows.value = []
    error.value = '后端没响应，读不到档案（这里不是"没有母猪"，是没连上）'
  }
  if (c && Array.isArray(c.cameras)) cameras.value = c.cameras
  loading.value = false
}

// 告警在「报警信息」里处理完，产房管理的状态/风险要跟着变：每 10 秒静默刷新一次
let sowsTimer = null
onMounted(() => {
  load()
  sowsTimer = setInterval(() => load(true), 10000)
})
onBeforeUnmount(() => clearInterval(sowsTimer))

function open(row) {
  current.value = row
  drawer.value = true
}

function openBind(row) {
  bindSow.value = row.id
  bindCam.value = row.camera || (cameras.value[0] && cameras.value[0].id) || ''
  bindTip.value = ''
  bindDialog.value = true
}

async function saveBind() {
  if (!bindCam.value) {
    bindTip.value = '请先选择一个摄像头'
    return
  }
  saving.value = true
  const r = await api.saveBinding(bindSow.value, bindCam.value)
  saving.value = false
  if (r && r.ok) {
    bindDialog.value = false
    await load()
  } else {
    bindTip.value = (r && r.error) || '保存失败，请重试'
  }
}

const NA = '—'
const na = (v) => (v === null || v === undefined ? NA : v)
const span = (row) => (row.durationMin ? `${row.durationMin} 分钟` : '—')
const camLabel = (id) => {
  const c = cameras.value.find((x) => x.id === id)
  return c ? c.label : id
}
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div class="mini-stats">
        <div class="mini"><span class="m-label">在监</span><span class="m-value">{{ counts.total }}</span></div>
        <div class="mini"><span class="m-label">分娩中</span><span class="m-value red">{{ counts.farrowing }}</span></div>
        <div class="mini"><span class="m-label">待产</span><span class="m-value amber">{{ counts.toFarrow }}</span></div>
        <div class="mini"><span class="m-label">观察中</span><span class="m-value amber">{{ counts.watch || 0 }}</span></div>
        <div class="mini"><span class="m-label">已结束</span><span class="m-value muted">{{ counts.done }}</span></div>
        <div class="mini"><span class="m-label">风险</span><span class="m-value" :class="{ red: counts.risk > 0 }">{{ counts.risk }}</span></div>
      </div>
      <div class="head-actions">
        <el-button size="small" plain :loading="loading" @click="load()">刷新</el-button>
        <el-button size="small" type="primary" @click="openAdd"><el-icon><Plus /></el-icon>添加母猪</el-button>
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="warning" show-icon :closable="false" style="margin-bottom: 12px" />

    <div class="panel">
      <el-table v-loading="loading" :data="rows" style="width: 100%" @row-click="open" row-class-name="clickable">
        <el-table-column prop="id" label="耳标号" min-width="100">
          <template #default="{ row }">
            <span class="mono strong">{{ row.id }}</span>
            <el-tag v-if="row.manual" size="small" type="info" effect="plain" class="manual-tag">手工登记</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="位置" min-width="120">
          <template #default="{ row }">{{ place(row) }}</template>
        </el-table-column>
        <el-table-column label="胎次" min-width="76">
          <template #default="{ row }">{{ parityText(row.parity) }}</template>
        </el-table-column>
        <el-table-column label="状态" min-width="92">
          <template #default="{ row }"><StatusTag :value="row.status" /></template>
        </el-table-column>
        <el-table-column label="风险" min-width="92">
          <template #default="{ row }"><StatusTag kind="risk" :value="row.risk" /></template>
        </el-table-column>
        <el-table-column label="已产仔猪（人工核填）" min-width="150">
          <template #default="{ row }">
            <span v-if="row.born" class="piglet">{{ row.born }} 头</span>
            <span v-else-if="row.manual" class="muted tiny">待人工核填</span>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="第一头产出" min-width="120">
          <template #default="{ row }">
            <div>{{ row.firstPigletAt ? row.firstPigletAt.slice(11, 16) : '—' }}</div>
            <div class="muted tiny">{{ row.firstPigletAt ? row.firstPigletAt.slice(0, 10) : '未检出' }}</div>
          </template>
        </el-table-column>
        <el-table-column label="产程" min-width="104">
          <template #default="{ row }">
            <div>{{ span(row) }}</div>
            <div class="muted tiny">{{ row.ended ? '已判定结束' : '计时中' }}</div>
          </template>
        </el-table-column>
        <el-table-column label="摄像机" min-width="170">
          <template #default="{ row }">
            <div class="cam-line">
              <span class="mono tiny">{{ row.camera || '未绑定' }}</span>
              <el-button size="small" plain type="primary" class="bind-btn" @click.stop="openBind(row)">更换</el-button>
            </div>
            <div class="cam-line sub">
              <el-tag size="small" :type="row.online ? 'success' : 'info'" effect="light" round class="cam-tag">
                {{ row.online ? '推流中' : '无新帧' }}
              </el-tag>
              <el-button v-if="row.manual" size="small" text type="danger" class="del-btn" @click.stop="removeSow(row, $event)">删除</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <el-drawer v-model="drawer" size="520px" :with-header="false">
      <div v-if="current" class="drawer">
        <div class="drawer-head">
          <div>
            <div class="drawer-title mono">{{ current.id }}</div>
            <div class="drawer-sub">{{ place(current) }}<template v-if="current.parity"> · {{ parityText(current.parity) }}</template></div>
          </div>
          <StatusTag :value="current.status" />
        </div>

        <div class="time-cards">
          <div class="tc">
            <div class="tc-label">第一头仔猪</div>
            <div class="tc-value">{{ current.firstPigletAt ? current.firstPigletAt.slice(11, 16) : '—' }}</div>
          </div>
          <div class="tc">
            <div class="tc-label">最近一次新增</div>
            <div class="tc-value">{{ current.lastPigletAt ? current.lastPigletAt.slice(11, 16) : '—' }}</div>
          </div>
          <div class="tc">
            <div class="tc-label">产程</div>
            <div class="tc-value">{{ span(current) }}</div>
          </div>
        </div>

        <div class="block">
          <div class="block-title">产仔统计</div>
          <div class="piglet-grid">
            <div class="pg"><div class="pg-num">{{ current.born || 0 }}</div><div class="pg-label">总产仔</div></div>
            <div class="pg"><div class="pg-num na">{{ na(current.alive) }}</div><div class="pg-label">活仔</div></div>
            <div class="pg"><div class="pg-num na">{{ na(current.weak) }}</div><div class="pg-label">弱仔</div></div>
            <div class="pg"><div class="pg-num na">{{ na(current.stillborn) }}</div><div class="pg-label">死胎</div></div>
          </div>
          <div class="na-note">活仔 / 弱仔 / 死胎需要人工点检，当前模型只输出「仔猪总数」，所以显示「—」，不做估算。</div>
        </div>

        <div class="block">
          <div class="block-title">AI 判断说明</div>
          <div class="ai-box">
            <div class="ai-tag"><el-icon><MagicStick /></el-icon>{{ current.model }} 视觉分析</div>
            <p>{{ current.note }}</p>
            <div class="ai-foot">
              <span>风险判定 <StatusTag kind="risk" :value="current.risk" /></span>
              <span v-if="current.alertTotal">告警已处理 {{ current.alertDone }}/{{ current.alertTotal }}</span>
            </div>
          </div>
        </div>

        <div class="block">
          <div class="block-title">关键时间线</div>
          <el-timeline>
            <el-timeline-item v-if="current.firstPigletAt" :timestamp="current.firstPigletAt" type="danger" size="large">
              检测到第一头仔猪产出，产程开始
            </el-timeline-item>
            <el-timeline-item v-if="current.lastPigletAt" :timestamp="current.lastPigletAt" type="primary">
              最近一次新增仔猪
            </el-timeline-item>
            <el-timeline-item :timestamp="current.updatedAt" type="info">
              最后一帧分析于 {{ current.updatedAt }}（累计 {{ current.frames }} 帧）
            </el-timeline-item>
          </el-timeline>
        </div>
      </div>
    </el-drawer>

    <el-dialog v-model="bindDialog" title="绑定摄像头" width="420px">
      <div class="bind-form">
        <div class="bind-row"><span class="bind-label">母猪耳号</span><span class="mono strong">{{ bindSow }}</span></div>
        <div class="bind-row">
          <span class="bind-label">选择摄像头</span>
          <el-select v-model="bindCam" size="small" style="width: 220px">
            <el-option v-for="c in cameras" :key="c.id" :label="c.id + ' · ' + c.label" :value="c.id" />
          </el-select>
        </div>
        <div v-if="bindTip" class="bind-tip">{{ bindTip }}</div>
      </div>
      <template #footer>
        <el-button size="small" @click="bindDialog = false">取消</el-button>
        <el-button size="small" type="primary" :loading="saving" @click="saveBind">保存绑定</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="addVisible" title="添加母猪" width="440px">
      <el-form label-width="90px">
        <el-form-item label="耳标号" required>
          <el-input v-model="addForm.id" placeholder="如 2402" />
        </el-form-item>
        <el-form-item label="产房">
          <el-input v-model="addForm.barn" placeholder="如 产房名称" />
        </el-form-item>
        <el-form-item label="栏位">
          <el-input v-model="addForm.pen" placeholder="如 栏位号" />
        </el-form-item>
        <el-form-item label="胎次">
          <el-input-number v-model="addForm.parity" :min="1" :max="20" />
        </el-form-item>
        <el-form-item label="绑定摄像头">
          <el-select v-model="addForm.camera" placeholder="选择摄像头" style="width: 100%" clearable>
            <el-option v-for="c in cameras" :key="c.id" :label="c.id + ' · ' + c.label" :value="c.id" />
          </el-select>
        </el-form-item>
      </el-form>
      <div class="add-hint">识别是按视频流做的：只有该摄像头有独立推流和识别会话，这头猪才会有自动产仔数据；否则状态和产仔数留空，需要人工核填。</div>
      <template #footer>
        <el-button @click="addVisible = false">取消</el-button>
        <el-button type="primary" :loading="addBusy" @click="submitAdd">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 16px;
}
.head-actions { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
.mini-stats {
  display: flex;
  gap: 22px;
  background: #fff;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 8px 18px;
}
.mini { display: flex; flex-direction: column; align-items: center; gap: 2px; }
.m-label { font-size: 11.5px; color: var(--text-3); }
.m-value { font-size: 17px; font-weight: 600; }
.m-value.red { color: #d24a36; }
.m-value.amber { color: #c08426; }
.m-value.muted { color: var(--text-3); }
.mono { font-family: 'JetBrains Mono', Consolas, monospace; }
.strong { font-weight: 600; }
.tiny { font-size: 11px; }
.piglet { font-size: 12.5px; font-weight: 500; }
.cam-line { display: flex; align-items: center; gap: 18px; }
.cam-line.sub { margin-top: 4px; }
.bind-btn { padding: 2px 8px; height: auto; font-size: 11.5px; }
.cam-tag { margin-left: 0; transform: scale(.94); transform-origin: left center; display: inline-flex; }
.del-btn { padding: 0 4px; height: auto; font-size: 12px; }
.manual-tag { margin-left: 6px; transform: scale(.9); transform-origin: left center; }
.add-hint { font-size: 12px; line-height: 1.6; color: var(--text-3); background: #f7f9fd; border-radius: 8px; padding: 10px 12px; }
.bind-form { padding: 4px 0; }
.bind-row { display: flex; align-items: center; gap: 16px; margin-bottom: 14px; }
.bind-label { font-size: 13px; color: var(--text-2); width: 88px; flex-shrink: 0; }
.bind-tip { font-size: 12px; color: #d24a36; margin-top: -6px; }
.drawer { padding: 4px 4px 20px; }
.drawer-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  padding-bottom: 16px;
  border-bottom: 1px solid var(--border);
}
.drawer-title { font-size: 20px; font-weight: 600; }
.drawer-sub { font-size: 12.5px; color: var(--text-3); margin-top: 4px; }
.time-cards { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin: 16px 0; }
.tc { background: #f7f9fd; border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
.tc-label { font-size: 11.5px; color: var(--text-3); }
.tc-value { font-size: 14px; font-weight: 600; margin-top: 4px; }
.block { margin-top: 18px; }
.block-title { font-size: 13px; font-weight: 600; margin-bottom: 10px; }
.piglet-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
.pg { background: #f7f9fd; border: 1px solid var(--border); border-radius: 10px; padding: 12px; text-align: center; }
.pg-num { font-size: 20px; font-weight: 600; }
.pg-num.na { font-size: 13px; font-weight: 500; color: var(--text-3); }
.pg-label { font-size: 11.5px; color: var(--text-3); margin-top: 2px; }
.na-note { margin-top: 8px; font-size: 11.5px; line-height: 1.6; color: var(--text-3); }
.ai-box { background: #f5f8ff; border: 1px solid #dfe8fb; border-radius: 10px; padding: 12px 14px; }
.ai-tag { display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; color: #3b82f6; font-weight: 500; margin-bottom: 6px; }
.ai-box p { margin: 0; font-size: 12.5px; line-height: 1.65; color: var(--text-2); }
.ai-foot { margin-top: 8px; font-size: 11.5px; color: var(--text-3); display: flex; align-items: center; gap: 6px; }
:deep(.clickable) { cursor: pointer; }
:deep(.el-table .cell) { padding: 0 14px; }
:deep(.el-table .el-table__cell) { padding: 10px 0; }
:deep(.el-table th.el-table__cell) { padding: 9px 0; }
:deep(.el-table th.el-table__cell > .cell) { font-size: 12px; font-weight: 500; color: var(--text-3); white-space: nowrap; }
:deep(.el-table .tiny) { font-size: 11px; line-height: 15px; margin-top: 2px; }
:deep(.el-table .mono) { font-variant-numeric: tabular-nums; }
@media (max-width: 768px) {
  .page-head { flex-direction: column; }
  .mini-stats { width: 100%; justify-content: space-between; }
}
</style>
