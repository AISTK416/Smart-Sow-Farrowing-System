<script setup>
import { onMounted, onBeforeUnmount, ref, watch, shallowRef } from 'vue'
// 按需引入：只注册本项目用到的柱/折线与组件，别把整个 echarts 塞进包里
import * as echarts from 'echarts/core'
import { BarChart, LineChart } from 'echarts/charts'
import {
  GridComponent,
  TooltipComponent,
  LegendComponent,
  TitleComponent,
  MarkLineComponent
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([
  BarChart,
  LineChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  TitleComponent,
  MarkLineComponent,
  CanvasRenderer
])

const props = defineProps({
  option: { type: Object, required: true },
  height: { type: Number, default: 260 }
})

const el = ref(null)
const chart = shallowRef(null)
let ro = null

onMounted(() => {
  chart.value = echarts.init(el.value)
  chart.value.setOption(props.option)
  ro = new ResizeObserver(() => chart.value && chart.value.resize())
  ro.observe(el.value)
})

watch(
  () => props.option,
  (o) => chart.value && chart.value.setOption(o, true),
  { deep: true }
)

onBeforeUnmount(() => {
  ro && ro.disconnect()
  chart.value && chart.value.dispose()
})
</script>

<template>
  <div ref="el" :style="{ height: height + 'px', width: '100%' }"></div>
</template>
