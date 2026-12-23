<script setup>
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'

const loading = ref(true)
const data = ref({ datasets: [], totals: {}, root: '', available: false, hint: '' })
const error = ref('')

const active = ref('')
const frames = ref([])
const framesLoading = ref(false)

const totals = computed(() => data.value.totals || {})
const activeRow = computed(() => data.value.datasets.find((d) => d.id === active.value) || null)

async function load() {
  loading.value = true
  const d = await api.datasets()
  if (d && Array.isArray(d.datasets)) {
    data.value = d
    error.value = ''
    if (!active.value && d.datasets.length) pick(d.datasets[0].id)
    else if (active.value) pick(active.value)
  } else {
    error.value = '后端没响应，读不到数据集目录'
  }
  loading.value = false
}

async function pick(id) {
  active.value = id
  framesLoading.value = true
  const d = await api.datasetFrames(id, 12)
  frames.value = d && d.frames ? d.frames : []
  framesLoading.value = false
}

onMounted(load)
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div>
        <h2 class="page-title">数据集</h2>
        <p class="page-desc">
          边缘设备上真实存在的抽帧目录，直接读盘，不做二次转存
          <span v-if="data.root" class="muted mono">· {{ data.root }}</span>
        </p>
      </div>
      <el-button size="small" plain :loading="loading" @click="load">刷新</el-button>
    </div>

    <el-alert v-if="error" :title="error" type="warning" show-icon :closable="false" style="margin-bottom: 12px" />
    <el-alert
      v-else-if="!loading && !data.available"
      :title="data.hint || '没找到 outputs 目录'"
      type="info"
      show-icon
      :closable="false"
      style="margin-bottom: 12px"
    />

    <div class="stats">
      <div class="panel st"><div class="st-label">数据集</div><div class="st-value">{{ totals.datasets || 0 }}</div><div class="st-sub">outputs/ 下的抽帧目录</div></div>
      <div class="panel st"><div class="st-label">抽帧总数</div><div class="st-value">{{ (totals.frames || 0).toLocaleString() }}</div><div class="st-sub">张真实 jpg</div></div>
      <div class="panel st"><div class="st-label">已验收帧</div><div class="st-value">{{ (totals.labeled || 0).toLocaleString() }}</div><div class="st-sub">来自 results.jsonl</div></div>
      <div class="panel st"><div class="st-label">占用</div><div class="st-value">{{ totals.sizeMb || 0 }} MB</div><div class="st-sub">仅图片</div></div>
    </div>

    <div class="panel">
      <div class="panel-head">
        <div>
          <div class="panel-title">数据集列表</div>
          <div class="panel-sub">「已验收」= 这批图跑过验收脚本；对照答案是上一轮流水线写的 analysis.log，不是人工标注</div>
        </div>
      </div>
      <el-table v-loading="loading" :data="data.datasets" style="width: 100%" row-class-name="clickable" @row-click="(r) => pick(r.id)">
        <el-table-column label="名称" min-width="200">
          <template #default="{ row }">
            <div class="ds-name mono">{{ row.name }}</div>
            <div class="muted tiny">更新 {{ row.updated }}</div>
          </template>
        </el-table-column>
        <el-table-column label="帧数" width="100">
          <template #default="{ row }"><span class="mono">{{ row.frames }}</span></template>
        </el-table-column>
        <el-table-column label="已验收" width="180">
          <template #default="{ row }">
            <el-progress
              :percentage="row.frames ? Math.round((row.labeled / row.frames) * 100) : 0"
              :stroke-width="7"
              :color="row.labeled >= row.frames && row.frames ? '#2563eb' : '#c2ccd7'"
              :show-text="false"
            />
            <div class="muted tiny" style="margin-top: 4px">{{ row.labeled }} / {{ row.frames }}</div>
          </template>
        </el-table-column>
        <el-table-column label="体积" width="100">
          <template #default="{ row }"><span class="mono">{{ row.sizeMb }} MB</span></template>
        </el-table-column>
        <el-table-column label="验收结果（vs 预标注）" min-width="210">
          <template #default="{ row }">
            <template v-if="row.summary">
              <span class="mono">{{ row.summary.agreement || '—' }}</span>
              <span class="muted tiny"> 一致 · 单帧 {{ row.summary.avgLatencyMs }} ms · {{ row.summary.frames }} 帧</span>
              <div v-if="row.summary.by && row.summary.by !== row.id" class="muted tiny mono">via {{ row.summary.by }}</div>
            </template>
            <span v-else class="muted tiny">未跑验收</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="80" align="right">
          <template #default="{ row }">
            <el-button size="small" text type="primary" @click.stop="pick(row.id)">查看</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <div class="panel" style="margin-top: 16px">
      <div class="panel-head">
        <div>
          <div class="panel-title">最近抽帧</div>
          <div class="panel-sub">
            {{ activeRow ? activeRow.name : '—' }} · 最新 12 张
            <span v-if="activeRow && activeRow.summary" class="muted">
              · {{ activeRow.summary.model }} 阶段分布 {{ Object.entries(activeRow.summary.stageDistribution || {}).map(([k, v]) => `${k} ${v}`).join(' / ') }}
            </span>
          </div>
        </div>
      </div>
      <div v-loading="framesLoading" class="shots">
        <figure v-for="f in frames" :key="f.name" class="shot">
          <img :src="api.datasetFrameUrl(active, f.name)" :alt="f.name" loading="lazy" />
          <figcaption class="mono">{{ f.name }}</figcaption>
        </figure>
        <el-empty v-if="!framesLoading && !frames.length" description="这个数据集里没有图片" :image-size="70" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.page-head { display: flex; align-items: flex-start; justify-content: space-between; margin-bottom: 16px; }

.stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 16px; }

.st { padding: 16px 18px; }
.st-label { font-size: 12.5px; color: var(--text-2); }
.st-value { font-size: 24px; font-weight: 600; margin: 8px 0 4px; }
.st-sub { font-size: 11.5px; color: var(--text-3); }

.ds-name { font-size: 13.5px; font-weight: 500; }
.tiny { font-size: 11px; }
.mono { font-family: 'JetBrains Mono', Consolas, monospace; }

.shots {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
  gap: 10px;
  padding: 14px 18px 18px;
}

.shot { margin: 0; }
.shot img {
  width: 100%;
  aspect-ratio: 16 / 9;
  object-fit: cover;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: #f2f5fa;
  display: block;
}
.shot figcaption { font-size: 11px; color: var(--text-3); margin-top: 4px; }

@media (max-width: 768px) {
  .stats { grid-template-columns: repeat(2, 1fr); }
  .shots { grid-template-columns: repeat(auto-fill, minmax(110px, 1fr)); }
}
</style>
