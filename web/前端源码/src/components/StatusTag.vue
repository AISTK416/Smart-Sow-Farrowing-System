<script setup>
import { computed } from 'vue'
import { dict } from '../constants/dict'

const props = defineProps({
  kind: { type: String, default: 'sowStatus' },
  value: String,
  dot: { type: Boolean, default: true }
})

const meta = computed(() => {
  const map = dict[props.kind] || {}
  return map[props.value] || { text: props.value || '—', type: 'info' }
})
</script>

<template>
  <span class="tag" :class="`is-${meta.type}`">
    <i v-if="dot" class="dot"></i>{{ meta.text }}
  </span>
</template>

<style scoped>
.tag {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  border-radius: 20px;
  font-size: 12px;
  line-height: 20px;
  white-space: nowrap;
  border: 1px solid transparent;
}

.dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
}

.is-success { background: #e8f1fe; color: #2563eb; border-color: #cfdefb; }
.is-warning { background: #fbf2e2; color: #a9741c; border-color: #f0ddb9; }
.is-danger { background: #fdecea; color: #c8422e; border-color: #f6cdc5; }
.is-info { background: #eef1f6; color: #51637a; border-color: #dde4ee; }
</style>
