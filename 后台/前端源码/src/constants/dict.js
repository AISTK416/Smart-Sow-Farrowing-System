// 状态标签的展示字典：后端返回原始枚举值，StatusTag 负责映射成中文文案与颜色
export const dict = {
  sowStatus: {
    pregnant: { text: '妊娠中', type: 'info' },
    toFarrow: { text: '待产', type: 'warning' },
    farrowing: { text: '分娩中', type: 'danger' },
    watch: { text: '观察中', type: 'warning' },
    done: { text: '已分娩', type: 'success' },
    unknown: { text: '无数据', type: 'info' }
  },
  risk: {
    normal: { text: '正常', type: 'success' },
    dystocia: { text: '难产风险', type: 'danger' },
    pigletRisk: { text: '仔猪危险', type: 'warning' },
    watch: { text: '观察中', type: 'info' }
  },
  alertLevel: {
    urgent: { text: '紧急', type: 'danger' },
    warn: { text: '重要', type: 'warning' },
    info: { text: '提示', type: 'info' }
  }
}
