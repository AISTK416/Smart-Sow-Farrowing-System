<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from '../api'

// 这一页只放「真的会影响判定」的参数。
// 后端 DEFAULT_CONFIG 就这四项，改完写进 state.json，下一次请求即生效，不用重启。
const FIELDS = [
  {
    key: 'endSilenceMin',
    label: '产程结束静默',
    unit: '分钟',
    hint: '连续这么久没有新仔猪产出，就判定这一胎生完了。调小会更早收尾，但可能把停歇误判成结束。'
  },
  {
    key: 'gapWarnMin',
    label: '难产间隔预警',
    unit: '分钟',
    hint: '相邻两头间隔超过这个值，事件状态转为「需关注」并生成难产预警。'
  },
  {
    key: 'dedupeS',
    label: '告警去重窗口',
    unit: '秒',
    hint: '同类告警在这个时间窗内只推一次，避免飞书被同一个问题刷屏。'
  },
  {
    key: 'countJumpMax',
    label: '头数跳变容差',
    unit: '头',
    hint: '某一帧比此前最多的一帧突然多出超过这个数值、下一帧又掉回来，就按模型误识别丢掉，不累加进总数。'
  }
]

const remote = ref(false)     // 是否读到后端配置
const busy = ref(false)       // 正在下发
const savedAt = ref('')

const cfg = ref({ endSilenceMin: 45, gapWarnMin: 45, dedupeS: 300, countJumpMax: 3 })
const defaults = ref({})
const ranges = ref({})
const snap = ref({})          // 上一次成功下发的快照，用来判断有没有改动

// 实时画面源：只影响「实时监控」页看到哪路画面，不改变流水线 AI 分析的流
const src = ref('')
const srcSnap = ref('')
const probing = ref(false)
const probeResult = ref(null)   // {ok,width,height,codec,error}

const dirty = computed(
  () => FIELDS.some((f) => cfg.value[f.key] !== snap.value[f.key]) || src.value.trim() !== srcSnap.value
)

function rangeOf(key, i, fallback) {
  const r = ranges.value[key]
  return r && r.length === 2 ? r[i] : fallback
}

onMounted(async () => {
  const res = await api.config()
  if (!res?.config) return
  remote.value = true
  cfg.value = { ...cfg.value, ...res.config }
  defaults.value = res.defaults || {}
  ranges.value = res.ranges || {}
  snap.value = { ...cfg.value }
  src.value = res.config.source || ''
  srcSnap.value = src.value
})

function resetAll() {
  const d = { ...defaults.value }
  if (!Object.keys(d).length) return
  cfg.value = { ...cfg.value, ...d }
  ElMessage.info('已填回出厂默认值，点「保存配置」才会真正下发')
}

async function testSource() {
  const url = src.value.trim()
  if (!url) {
    ElMessage.warning('先填一个地址，比如 rtsp://192.168.4.111:8554/cam_ch1')
    return
  }
  probing.value = true
  probeResult.value = null
  const r = await api.probeSource(url)
  probing.value = false
  probeResult.value = r || { ok: false, error: '数据服务没响应' }
  if (probeResult.value.ok) ElMessage.success('能出画面，可以保存了')
}

async function save() {
  if (!remote.value) {
    ElMessage.error('数据服务未连接，没法下发')
    return
  }
  const patch = {}
  FIELDS.forEach((f) => (patch[f.key] = cfg.value[f.key]))
  patch.source = src.value.trim()
  busy.value = true
  const res = await api.saveConfig(patch)
  busy.value = false
  if (res?.ok) {
    // 后端会把越界值夹回范围，用它返回的实际值回填，避免页面显示和真实值不一致
    if (res.config) cfg.value = { ...cfg.value, ...res.config }
    snap.value = { ...cfg.value }
    if (res.config && 'source' in res.config) src.value = res.config.source || ''
    srcSnap.value = src.value
    savedAt.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
    ElMessage.success('已写入数据服务，下一次判定即生效')
  } else {
    ElMessage.error('下发失败：数据服务不可达，改动没有保存')
  }
}
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div></div>
      <div class="head-actions">
        <el-button size="small" :disabled="!remote" @click="resetAll">
          <el-icon><RefreshLeft /></el-icon>恢复默认
        </el-button>
        <el-button size="small" type="primary" :loading="busy" :disabled="!remote" @click="save">
          <el-icon><Check /></el-icon>保存配置
        </el-button>
      </div>
    </div>

    <el-alert
      v-if="!remote"
      title="数据服务未连接：下面的数值只显示本页默认值，改动不会影响判定"
      type="warning" :closable="false" show-icon class="mb"
    />

    <div class="panel src-panel">
      <div class="panel-head">
        <span class="panel-title">实时画面源</span>
        <span v-if="srcSnap" class="same mono">{{ srcSnap }}</span>
        <span v-else class="same">留空：跟随流水线上报的地址</span>
      </div>

      <div class="src-body">
        <el-input
          v-model="src"
          class="src-input"
          placeholder="rtsp://192.168.4.111:8554/cam_ch1"
          clearable
          :disabled="!remote"
        />
        <el-button size="small" :loading="probing" :disabled="!remote" @click="testSource">
          <el-icon><VideoCamera /></el-icon>测试连接
        </el-button>
        <el-button size="small" type="primary" :disabled="!remote" @click="save">
          <el-icon><Check /></el-icon>保存
        </el-button>
      </div>

      <div class="src-hint">
        「实时监控」页看到的画面从这条地址拉。
        <b>只影响看画面</b>，AI 分析仍然用流水线自己的 <code>--source</code>。
        支持 <code>rtsp://</code> 摄像头、<code>http://</code> 的 MJPEG 流，以及设备上的本地视频文件路径。
        <br />
        双光摄像机（可见光 + 热成像）不用填两条：地址里带 <code>channel=1</code> 时，
        热成像会自动改用同一地址的 <code>channel=2</code>。
      </div>

      <div v-if="probeResult" class="probe" :class="probeResult.ok ? 'ok' : 'bad'">
        <template v-if="probeResult.ok">
          能出画面：{{ probeResult.codec }} {{ probeResult.width }}×{{ probeResult.height }}
        </template>
        <template v-else>{{ probeResult.error }}</template>
      </div>
    </div>

    <div class="grid">
      <div class="panel main">
        <div class="panel-head">
          <span class="panel-title">判定阈值</span>
          <span v-if="savedAt" class="saved mono">已下发 {{ savedAt }}</span>
          <span v-else-if="dirty" class="pending">有未保存的改动</span>
          <span v-else-if="remote" class="same">当前值已生效</span>
        </div>

        <div class="rows">
          <div v-for="f in FIELDS" :key="f.key" class="row">
            <div class="row-label">{{ f.label }}</div>
            <div class="row-body">
              <div class="line">
                <el-input-number
                  v-model="cfg[f.key]"
                  :min="rangeOf(f.key, 0, 1)"
                  :max="rangeOf(f.key, 1, 999)"
                  :step="1"
                  :disabled="!remote"
                  controls-position="right"
                  class="num"
                />
                <span class="unit">{{ f.unit }}</span>
                <span class="range mono" v-if="ranges[f.key]">可填 {{ ranges[f.key][0] }}–{{ ranges[f.key][1] }}</span>
                <span class="was mono" v-if="snap[f.key] != null && cfg[f.key] !== snap[f.key]">
                  原 {{ snap[f.key] }}
                </span>
              </div>
              <div class="hint">{{ f.hint }}</div>
            </div>
          </div>
        </div>

        <div class="foot">
          这几项存在后端的 <code>state.json</code> 里，由数据服务统一判定；
          页面上改的只是阈值，判定逻辑本身在服务端。
        </div>
      </div>

      <aside class="panel side">
        <div class="panel-head"><span class="panel-title">这些值不在这里改</span></div>

        <div class="side-item">
          <div class="s-name">抽帧间隔 <b class="mono">6 秒</b></div>
          <div class="s-where">设备上的 <code>device.env</code> → <code>EVERY</code></div>
          <div class="s-note">实测单帧约 4.4 秒，间隔小于 5 秒会积压，建议 6–10</div>
        </div>

        <div class="side-item">
          <div class="s-name">AI 分析用的流</div>
          <div class="s-where">设备上的 <code>device.env</code> → <code>SOURCE</code></div>
          <div class="s-note">上面那块只管「看画面」；真正喂模型、出告警的是这条，改完要重启流水线</div>
        </div>

        <div class="side-item">
          <div class="s-name">飞书告警 webhook</div>
          <div class="s-where">设备上的 <code>device.env</code> → <code>FEISHU_WEBHOOK</code></div>
          <div class="s-note">留空则不发飞书，只在本系统里留告警记录</div>
        </div>

        <div class="side-item">
          <div class="s-name">码流分辨率 / 帧率</div>
          <div class="s-where">摄像机自己的 Web 界面</div>
          <div class="s-note">本系统只读，不下发到摄像机</div>
        </div>

        <div class="side-item">
          <div class="s-name">录像保留天数</div>
          <div class="s-where">硬盘录像机（NVR）的配置界面</div>
          <div class="s-note">不在本系统的管辖范围</div>
        </div>

        <div class="side-tip">
          改完 <code>device.env</code> 要重启设备端服务才生效：<br />
          <code>bash deploy/device/stop-device.sh</code><br />
          <code>bash deploy/device/start-device.sh</code>
        </div>
      </aside>
    </div>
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

.head-actions { display: flex; gap: 8px; flex-shrink: 0; }

.mb { margin-bottom: 14px; }

/* ---------------------------------------------------------------- 实时画面源 */
.src-panel { margin-bottom: 16px; }

.src-body {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 0 4px;
}

.src-input { max-width: 520px; }

.src-hint {
  font-size: 12px;
  color: var(--text-3);
  line-height: 1.7;
  padding-bottom: 12px;
}

.src-hint b { color: var(--text-2); font-weight: 500; }

.probe {
  font-size: 12px;
  border-radius: 8px;
  padding: 7px 10px;
  margin-bottom: 12px;
  line-height: 1.5;
}

.probe.ok { color: #2f7d5b; background: #eefaf3; border: 1px solid #d3f0e1; }
.probe.bad { color: #b4442f; background: #fdf1ee; border: 1px solid #f7d8d0; }

.grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 340px;
  gap: 16px;
  align-items: start;
}

.panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 4px 20px 18px;
}

.main { padding-bottom: 16px; }

.panel-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 14px 0 4px;
  border-bottom: 1px solid #eef1f6;
  margin-bottom: 4px;
}

.panel-title { font-size: 13.5px; font-weight: 600; }

.saved { font-size: 11.5px; color: #2f9e6b; margin-left: auto; }
.pending { font-size: 11.5px; color: #b4791f; margin-left: auto; }
.same { font-size: 11.5px; color: #9aa6b5; margin-left: auto; }

.rows { padding-top: 6px; }

.row {
  display: flex;
  gap: 18px;
  padding: 14px 0;
  border-bottom: 1px dashed #eef1f6;
}

.row:last-child { border-bottom: none; }

.row-label {
  flex: 0 0 132px;
  font-size: 13px;
  color: var(--text-2);
  padding-top: 5px;
}

.row-body { flex: 1; min-width: 0; }

.line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.num { width: 128px; }

.unit { font-size: 12.5px; color: var(--text-3); }

.range { font-size: 11.5px; color: #9aa6b5; }

.was {
  font-size: 11.5px;
  color: #b4791f;
  background: #fdf6e7;
  border-radius: 6px;
  padding: 2px 7px;
}

.hint {
  font-size: 12px;
  color: var(--text-3);
  line-height: 1.6;
  margin-top: 6px;
}

.foot {
  font-size: 12px;
  color: var(--text-3);
  line-height: 1.7;
  background: #f7f9fd;
  border-radius: 8px;
  padding: 10px 12px;
  margin-top: 14px;
}

/* ---------------------------------------------------------------- 右侧说明 */
.side { padding-bottom: 14px; }

.side-item {
  padding: 12px 0;
  border-bottom: 1px dashed #eef1f6;
}

.side-item:last-of-type { border-bottom: none; }

.s-name { font-size: 13px; color: var(--text-1); margin-bottom: 4px; }

.s-where { font-size: 12px; color: var(--text-2); }

.s-note { font-size: 11.5px; color: var(--text-3); margin-top: 4px; line-height: 1.6; }

.side-tip {
  font-size: 11.5px;
  color: var(--text-3);
  line-height: 1.9;
  background: #f7f9fd;
  border-radius: 8px;
  padding: 10px 12px;
  margin-top: 12px;
}

code {
  font-family: ui-monospace, Menlo, Consolas, monospace;
  font-size: 11.5px;
  background: #f0f3f8;
  border-radius: 4px;
  padding: 1px 5px;
  color: #33465f;
}

@media (max-width: 1100px) {
  .grid { grid-template-columns: minmax(0, 1fr); }
}

@media (max-width: 900px) {
  .page-head { flex-direction: column; gap: 10px; }
  .row { flex-direction: column; gap: 8px; }
  .row-label { flex: none; padding-top: 0; font-weight: 500; }
  .num { width: 120px; }
}
</style>
