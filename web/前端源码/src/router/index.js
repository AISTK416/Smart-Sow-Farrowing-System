import { createRouter, createWebHashHistory } from 'vue-router'
import DefaultLayout from '../layouts/DefaultLayout.vue'
import { checkAuth, currentRole, isLoggedIn } from '../api'

// 试点阶段只保留真正用得到的页面。
// 已从菜单摘掉（文件仍在 src/views 下，需要时把路由加回来即可）：
//   Dashboard.vue 总览看板、Farrowing.vue 分娩事件、Dataset.vue 数据集
// 摘掉原因：单栏单头试点下，这些页面的信息与「实时监控 + 告警中心」大量重复，
// 反而让操作员多点两次。后端 /api/dashboard、/api/farrowing、/api/datasets 都还在，
// 重新挂回来时不用改后端。
const routes = [
  {
    path: '/login',
    name: 'login',
    component: () => import('../views/Login.vue'),
    meta: { title: '登录', public: true }
  },
  {
    path: '/',
    component: DefaultLayout,
    redirect: '/live',
    children: [
      {
        path: 'live',
        name: 'live',
        component: () => import('../views/LiveMonitor.vue'),
        meta: { title: '实时画面', icon: 'VideoCamera', group: 'menu' }
      },
      {
        path: 'birth-events',
        name: 'birth-events',
        component: () => import('../views/BirthEvents.vue'),
        meta: { title: '产程事件', icon: 'Histogram', group: 'menu' }
      },
      {
        path: 'frames',
        name: 'frames',
        component: () => import('../views/Frames.vue'),
        meta: { title: '识别帧', icon: 'Collection', group: 'menu' }
      },
      {
        path: 'devices',
        name: 'devices',
        component: () => import('../views/Devices.vue'),
        meta: { title: '摄像头管理', icon: 'Monitor', group: 'menu' }
      },
      {
        path: 'sows',
        name: 'sows',
        component: () => import('../views/Sows.vue'),
        meta: { title: '母猪产房管理', icon: 'Files', group: 'menu' }
      },
      {
        path: 'alerts',
        name: 'alerts',
        component: () => import('../views/Alerts.vue'),
        meta: { title: '报警信息', icon: 'BellFilled', group: 'menu' }
      },
      {
        path: 'settings',
        name: 'settings',
        component: () => import('../views/Models.vue'),
        meta: { title: '大模型配置', icon: 'Cpu', group: 'menu', adminOnly: true }
      }
    ]
  },
  // 旧书签 / 外部链接指向已摘掉的页面时，统一落到实时监控
  { path: '/:pathMatch(.*)*', redirect: '/live' }
]

const router = createRouter({
  history: createWebHashHistory(),
  routes
})

// 后端开了鉴权就必须先登录；连不上后端时放行，让页面自己显示“未连接”，不要卡在登录页
router.beforeEach(async (to) => {
  if (to.meta?.public) {
    if (to.name === 'login' && isLoggedIn()) return { path: '/live' }
    return true
  }
  const state = await checkAuth()
  if (state === 'login') {
    return { name: 'login', query: to.fullPath === '/live' ? {} : { redirect: to.fullPath } }
  }
  // 只有管理员能进「大模型配置」；连不上后端时角色未知，放行让页面自己提示
  if (to.meta?.adminOnly && state !== 'offline' && currentRole() !== 'admin') {
    return { path: '/live' }
  }
  return true
})

export default router
