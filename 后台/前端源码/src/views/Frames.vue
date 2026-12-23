<script setup>
import { onMounted, reactive, ref } from 'vue'
import { api } from '../api'

// 识别帧浏览：读取 MinIO 里 cam_ch1/<日期>/<帧号>.jpg + 同帧 .json 识别结果
const days = ref([])
const day = ref('')
const page = ref(1)
const size = 48
const total = ref(0)
const items = ref([])
const loading = ref(false)
const err = ref('')

let seq = 0

async function loadDays() {
  const r = await api.minioDays()
  if (!r || !r.ok) {
    err.value = r?.error || 'MinIO 日期列表加载失败'
    days.value = []
    return false
  }
  days.value = r.days || []
  if (!day.value || !days.value.some((d) => d.date === day.value)) {
    day.value = days.value.length ? days.value[0].date : ''
  }
  return true
}

async function loadFrames() {
  if (!day.value) {
    items.value = []
    total.value = 0
    return
  }
  const my = ++seq
  loading.value = true
  err.value = ''
  try {
    const r = await api.minioFrames(day.value, page.value, size)
    if (my !== seq) return
    if (!r || !r.ok) {
      err.value = r?.error || '识别帧加载失败'
      items.value = []
      total.value = 0
      return
    }
    items.value = r.items || []
    total.value = r.total || 0
  } finally {
    if (my === seq) loading.value = false
  }
}

async function refresh() {
  err.value = ''
  const ok = await loadDays()
  if (ok) await loadFrames()
}

function onDayChange() {
  page.value = 1
  loadFrames()
}

function onPage(p) {
  page.value = p
  loadFrames()
  window.scrollTo({ top: 0, behavior: 'smooth' })
}

// 预览：大图 + 同帧 JSON（识别结果）
const preview = reactive({ visible: false, key: '', name: '', json: '', jsonLoading: false, jsonErr: '' })

async function open(it) {
  preview.visible = true
  preview.key = it.key
  preview.name = it.name
  preview.json = ''
  preview.jsonErr = ''
  preview.jsonLoading = true
  const jsonKey = it.key.replace(/\.jpg$/i, '.json')
  try {
    const res = await fetch(api.minioObjectUrl(jsonKey), { cache: 'no-store' })
    if (!res.ok) throw new Error('HTTP ' + res.status)
    const txt = await res.text()
    try {
      preview.json = JSON.stringify(JSON.parse(txt), null, 2)
    } catch {
      preview.json = txt
    }
  } catch (e) {
    preview.jsonErr = '同帧识别结果读取失败：' + (e?.message || e)
  } finally {
    preview.jsonLoading = false
  }
}

onMounted(refresh)
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div>
        <h2 class="page-title">识别帧</h2>
        <p class="page-desc">
          识别流水线抽帧上传到 MinIO 的画面（每帧一张 jpg + 同帧识别结果 json），按日期查看并预览。
        </p>
      </div>
      <div class="head-actions">
        <el-select v-model="day" style="width: 170px" placeholder="选择日期" @change="onDayChange">
          <el-option v-for="d in days" :key="d.date" :label="d.date" :value="d.date" />
        </el-select>
        <el-button :loading="loading" @click="refresh">
          <el-icon><Refresh /></el-icon>刷新
        </el-button>
      </div>
    </div>

    <div v-if="err" class="panel msg-box err">
      {{ err }}
      <el-button size="small" type="primary" plain @click="refresh">重试</el-button>
    </div>
    <div v-else-if="!loading && !items.length" class="panel msg-box">
      {{ day ? '这一天没有识别帧。' : 'MinIO 里还没有识别帧。' }}
    </div>

    <div v-else class="frame-wrap">
      <div class="frame-bar">
        <span class="mono">{{ day || '—' }}</span>
        <span>共 {{ total }} 帧</span>
        <span v-if="loading" class="muted">加载中…</span>
      </div>
      <div class="frame-grid" :class="{ dim: loading }">
        <div v-for="it in items" :key="it.key" class="frame-card" @click="open(it)">
          <img class="thumb" :src="api.minioObjectUrl(it.key)" :alt="it.name" loading="lazy" />
          <div class="meta mono">
            <span>{{ it.name.replace(/\.jpg$/i, '') }}</span>
            <span>{{ (it.size / 1024).toFixed(0) }} KB</span>
          </div>
        </div>
      </div>
      <div class="pager">
        <el-pagination
          background
          layout="prev, pager, next, jumper"
          :total="total"
          :page-size="size"
          :current-page="page"
          @current-change="onPage"
        />
      </div>
    </div>

    <el-dialog v-model="preview.visible" :title="`识别帧预览 · ${preview.name}`" width="860px" destroy-on-close>
      <div class="preview-wrap">
        <img class="preview-img" :src="api.minioObjectUrl(preview.key)" :alt="preview.name" />
        <div class="preview-side">
          <div class="preview-title">同帧识别结果</div>
          <div v-if="preview.jsonLoading" class="preview-json muted">正在读取…</div>
          <div v-else-if="preview.jsonErr" class="preview-json err">{{ preview.jsonErr }}</div>
          <pre v-else class="preview-json mono">{{ preview.json }}</pre>
        </div>
      </div>
    </el-dialog>
  </div>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 14px;
}
.head-actions { display: flex; align-items: center; gap: 10px; }

.msg-box {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 18px 20px;
  color: var(--text-2);
}
.msg-box.err { color: #b91c1c; border-color: #fecaca; background: #fef2f2; }

.frame-bar {
  display: flex;
  align-items: center;
  gap: 14px;
  font-size: 12.5px;
  color: var(--text-2);
  margin-bottom: 10px;
}
.muted { color: #94a3b8; }

.frame-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
  gap: 12px;
}
.frame-grid.dim { opacity: .55; }

.frame-card {
  background: #fff;
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 10px;
  overflow: hidden;
  cursor: pointer;
  transition: box-shadow .15s, transform .15s;
}
.frame-card:hover {
  box-shadow: 0 6px 18px rgba(15, 23, 42, .12);
  transform: translateY(-1px);
}
.thumb {
  display: block;
  width: 100%;
  aspect-ratio: 16 / 9;
  object-fit: cover;
  background: #0f172a;
}
.meta {
  display: flex;
  justify-content: space-between;
  padding: 6px 9px;
  font-size: 12px;
  color: var(--text-2);
  background: #fafbfc;
  border-top: 1px solid var(--border, #e5e7eb);
}

.pager {
  display: flex;
  justify-content: center;
  margin-top: 16px;
}

.preview-wrap {
  display: flex;
  gap: 16px;
  align-items: flex-start;
}
.preview-img {
  flex: 1 1 58%;
  min-width: 0;
  max-width: 58%;
  border-radius: 8px;
  background: #000;
  image-rendering: auto;
}
.preview-side {
  flex: 1 1 42%;
  min-width: 0;
}
.preview-title { font-size: 13px; font-weight: 600; margin-bottom: 8px; color: var(--text-1, #0f172a); }
.preview-json {
  margin: 0;
  max-height: 420px;
  overflow: auto;
  padding: 10px 12px;
  font-size: 12px;
  line-height: 1.55;
  background: #f8fafc;
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 8px;
  white-space: pre-wrap;
  word-break: break-all;
}
.preview-json.err { color: #b91c1c; }
</style>
