<script setup>
defineProps({
  label: String,
  value: [Number, String],
  unit: String,
  delta: String,
  trend: { type: String, default: 'up' },
  icon: { type: String, default: 'DataLine' },
  tone: { type: String, default: 'green' },
  hint: String
})
</script>

<template>
  <div class="stat" :class="`tone-${tone}`">
    <div class="stat-top">
      <div class="stat-label">{{ label }}</div>
      <div class="stat-icon">
        <el-icon><component :is="icon" /></el-icon>
      </div>
    </div>
    <div class="stat-value">
      {{ value }}<span class="stat-unit">{{ unit }}</span>
    </div>
    <div class="stat-foot">
      <span class="stat-delta" :class="trend">
        <el-icon v-if="trend === 'up'"><Top /></el-icon>
        <el-icon v-else><Bottom /></el-icon>
        {{ delta }}
      </span>
      <span class="stat-hint">{{ hint }}</span>
    </div>
  </div>
</template>

<style scoped>
.stat {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 16px 18px 14px;
  box-shadow: var(--shadow);
  position: relative;
  overflow: hidden;
}

.stat::after {
  content: '';
  position: absolute;
  inset: 0 auto 0 0;
  width: 3px;
  border-radius: 3px 0 0 3px;
}

.tone-green::after { background: #3b82f6; }
.tone-blue::after { background: #0ea5e9; }
.tone-amber::after { background: #e0a13d; }
.tone-red::after { background: #e4553f; }

.stat-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.stat-label {
  font-size: 13px;
  color: var(--text-2);
}

.stat-icon {
  width: 30px;
  height: 30px;
  border-radius: 9px;
  display: grid;
  place-items: center;
  font-size: 15px;
}

.tone-green .stat-icon { background: #eaf1fe; color: #2563eb; }
.tone-blue .stat-icon { background: #e8f0fd; color: #0ea5e9; }
.tone-amber .stat-icon { background: #fbf1e1; color: #c08426; }
.tone-red .stat-icon { background: #fdeceb; color: #d24a36; }

.stat-value {
  font-size: 28px;
  font-weight: 600;
  letter-spacing: -0.5px;
  margin: 10px 0 8px;
  font-variant-numeric: tabular-nums;
}

.stat-unit {
  font-size: 12px;
  font-weight: 400;
  color: var(--text-3);
  margin-left: 4px;
}

.stat-foot {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}

.stat-delta {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  font-weight: 500;
}

.stat-delta.up { color: #2563eb; }
.stat-delta.down { color: #d24a36; }

.stat-hint {
  color: var(--text-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
