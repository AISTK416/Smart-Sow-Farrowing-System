<script setup>
import { computed, reactive, ref, onMounted, onBeforeUnmount } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useLiveData } from '../api/useLive'
import { api, auth, currentUser, currentRole } from '../api'

const route = useRoute()
const router = useRouter()

const menus = computed(() => {
  // 后台菜单一律平铺，不再按业务分组（老师要求的就是几个平级栏目）
  const order = ['live', 'birth-events', 'frames', 'devices', 'sows', 'alerts', 'settings']
  return router.getRoutes()
    .filter((r) => r.meta && r.meta.title && r.meta.group === 'menu')
    // 「大模型配置」只给管理员看，操作员不显示
    .filter((r) => !r.meta.adminOnly || role.value === 'admin')
    .map((r) => ({ path: '/' + r.path.replace(/^\//, ''), title: r.meta.title, icon: r.meta.icon, badge: r.meta.badge }))
    .sort((a, b) => order.indexOf(a.path.slice(1)) - order.indexOf(b.path.slice(1)))
})

const current = computed(() => route.path)

const clock = ref('')
let timer = null
function tick() {
  const d = new Date()
  const p = (n) => String(n).padStart(2, '0')
  clock.value = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}
onMounted(() => {
  tick()
  timer = setInterval(tick, 1000)
})
onBeforeUnmount(() => clearInterval(timer))

const title = computed(() => route.meta?.title || '实时画面')

// 桌面：侧栏可折叠成图标条；手机：侧栏改成抽屉，点汉堡滑出
const rail = ref(false)
const narrow = ref(false)
const mobileOpen = ref(false)

function toggleNav() {
  if (narrow.value) mobileOpen.value = !mobileOpen.value
  else rail.value = !rail.value
}

let mq = null
function applyMq() {
  narrow.value = mq.matches
  if (!narrow.value) mobileOpen.value = false
}

onMounted(() => {
  mq = window.matchMedia('(max-width: 768px)')
  applyMq()
  mq.addEventListener('change', applyMq)
})

onBeforeUnmount(() => {
  if (mq) mq.removeEventListener('change', applyMq)
})

// 顶栏铃铛与侧栏“系统状态”都接真实数据，不再写死 2 / “运行正常”
const { alerts: liveAlerts, conn, stalled } = useLiveData()

const pendingCount = computed(() => {
  const list = Array.isArray(liveAlerts.value) ? liveAlerts.value : []
  return list.filter((a) => a.status !== 'done').length
})

const healthText = computed(() => {
  if (!conn.checked) return '连接中…'
  if (!conn.online) return '未连数据服务'
  return stalled.value ? '数据中断' : '系统运行正常'
})

// 登录态来自 localStorage 里的票据；没开鉴权时也显示得下去
const userName = computed(() => auth.user || currentUser())
const avatarChar = computed(() => (userName.value || '管').slice(0, 1))
// 初值取自本地登录态：后端离线时 /api/me 拿不到，角色也要显示正确
const role = ref(currentRole())
const roleText = computed(() => (role.value === 'admin' ? '管理员' : '操作员'))

async function loadMe() {
  const me = await api.me()
  if (me?.ok) role.value = me.role || ''
}
onMounted(loadMe)

/* ---------------- 账户管理 / 修改密码 ---------------- */
const pwdVisible = ref(false)
const pwdBusy = ref(false)
const pwdForm = reactive({ old: '', n: '', n2: '' })

function openPwd() {
  pwdForm.old = ''
  pwdForm.n = ''
  pwdForm.n2 = ''
  pwdVisible.value = true
}

async function submitPwd() {
  if (!pwdForm.old) return ElMessage.warning('请填原密码')
  if (pwdForm.n.length < 6) return ElMessage.warning('新密码至少 6 位')
  if (pwdForm.n !== pwdForm.n2) return ElMessage.warning('两次输入的新密码不一致')
  pwdBusy.value = true
  const r = await api.changePassword(pwdForm.old, pwdForm.n)
  pwdBusy.value = false
  if (r?.ok) {
    pwdVisible.value = false
    ElMessage.success('密码已修改')
  } else {
    ElMessage.error(r?.error || '修改失败')
  }
}

const usersVisible = ref(false)
const usersLoading = ref(false)
const userList = ref([])
const addBusy = ref(false)
const addForm = reactive({ user: '', name: '', pass: '', role: 'user' })

async function openUsers() {
  usersVisible.value = true
  await loadUsers()
}

async function loadUsers() {
  usersLoading.value = true
  const r = await api.users()
  usersLoading.value = false
  if (r?.users) userList.value = r.users
  else ElMessage.error(r?.error || '读不到账号列表')
}

async function submitAddUser() {
  if (!addForm.user.trim()) return ElMessage.warning('请填账号')
  if (addForm.pass.length < 6) return ElMessage.warning('密码至少 6 位')
  addBusy.value = true
  const r = await api.addUser({
    user: addForm.user.trim(),
    name: addForm.name.trim(),
    pass: addForm.pass,
    role: addForm.role
  })
  addBusy.value = false
  if (r?.ok) {
    addForm.user = ''
    addForm.name = ''
    addForm.pass = ''
    addForm.role = 'user'
    await loadUsers()
    ElMessage.success('账号已添加')
  } else {
    ElMessage.error(r?.error || '添加失败')
  }
}

async function removeUser(row) {
  try {
    await ElMessageBox.confirm(`确定删除账号 ${row.user}？`, '删除账号', {
      type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消'
    })
  } catch {
    return
  }
  const r = await api.deleteUser(row.user)
  if (r?.ok) {
    await loadUsers()
    ElMessage.success('已删除')
  } else {
    ElMessage.error(r?.error || '删除失败')
  }
}

async function resetUserPwd(row) {
  try {
    const { value } = await ElMessageBox.prompt(`给 ${row.user} 设置新密码（至少 6 位）`, '重置密码', {
      inputType: 'password', confirmButtonText: '确定', cancelButtonText: '取消'
    })
    if (!value) return
    if (value.length < 6) return ElMessage.warning('密码至少 6 位')
    const r = await api.resetPassword(row.user, value)
    if (r?.ok) ElMessage.success('密码已重置')
    else ElMessage.error(r?.error || '重置失败')
  } catch {
    /* 取消 */
  }
}

async function onUserCommand(cmd) {
  if (cmd === 'logout') {
    await api.logout()          // 无状态票据：服务端只应答，真正作废靠本地删掉
    router.replace({ name: 'login' })
  } else if (cmd === 'users') {
    openUsers()
  } else if (cmd === 'pwd') {
    openPwd()
  }
}
</script>

<template>
  <div class="layout" :class="{ collapsed: rail, narrow, 'mobile-open': mobileOpen }">
    <div v-if="narrow && mobileOpen" class="nav-mask" @click="mobileOpen = false"></div>
    <aside class="sidebar">
      <div class="brand">
        <div class="brand-mark">
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="#fff" stroke-width="1.8" stroke-linecap="round">
            <path d="M4 18V9l8-5 8 5v9" />
            <path d="M9 18v-5h6v5" />
          </svg>
        </div>
        <div v-show="!rail" class="brand-text">
          <div class="brand-name">智慧母猪分娩系统</div>
          <div class="brand-sub">Farrowing Monitor</div>
        </div>
      </div>

      <nav class="nav scroll-y">
        <router-link
          v-for="m in menus"
          :key="m.path"
          :to="m.path"
          class="nav-item"
          :class="{ active: current === m.path }"
          @click="narrow && (mobileOpen = false)"
        >
          <el-icon class="nav-icon"><component :is="m.icon" /></el-icon>
          <span v-show="!rail" class="nav-text">{{ m.title }}</span>
          <span v-if="m.path === '/alerts' && pendingCount" class="nav-badge" :class="{ 'rail-badge': rail }">{{ pendingCount }}</span>
        </router-link>
      </nav>

      <div class="sidebar-foot">
        <div class="status-dot" :class="{ off: conn.checked && !conn.online, warn: conn.online && stalled }"></div>
        <span v-show="!rail">{{ healthText }}</span>
      </div>
    </aside>

    <div class="main">
      <header class="topbar">
        <div class="topbar-left">
          <button class="icon-btn" :title="narrow ? '菜单' : rail ? '展开菜单' : '收起菜单'" @click="toggleNav">
            <el-icon>
              <Fold v-if="narrow ? mobileOpen : !rail" />
              <Expand v-else />
            </el-icon>
          </button>
          <h1 class="topbar-title">{{ title }}</h1>
        </div>
        <div class="topbar-right">
          <span class="clock mono">{{ clock }}</span>
          <el-divider direction="vertical" />
          <router-link to="/alerts" class="bell" :title="pendingCount ? `${pendingCount} 条待处理告警` : '暂无待处理告警'">
            <el-badge :value="pendingCount" :max="99" :hidden="!pendingCount">
              <el-icon :size="18"><Bell /></el-icon>
            </el-badge>
          </router-link>
          <el-dropdown trigger="click" @command="onUserCommand">
            <div class="user">
              <div class="avatar">{{ avatarChar }}</div>
              <div class="user-meta">
                <div class="user-name">{{ userName }}</div>
                <div class="user-role">{{ roleText }}</div>
              </div>
              <el-icon class="caret"><ArrowDown /></el-icon>
            </div>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item v-if="role === 'admin'" command="users">
                  <el-icon><User /></el-icon>账户管理
                </el-dropdown-item>
                <el-dropdown-item command="pwd">
                  <el-icon><Lock /></el-icon>修改密码
                </el-dropdown-item>
                <el-dropdown-item command="logout" divided>
                  <el-icon><SwitchButton /></el-icon>退出登录
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </header>

      <div class="content scroll-y">
        <router-view v-slot="{ Component }">
          <transition name="fade" mode="out-in">
            <component :is="Component" />
          </transition>
        </router-view>
      </div>
    </div>

    <!-- 修改密码 -->
    <el-dialog v-model="pwdVisible" title="修改密码" width="420px">
      <el-form label-width="86px">
        <el-form-item label="原密码">
          <el-input v-model="pwdForm.old" type="password" show-password />
        </el-form-item>
        <el-form-item label="新密码">
          <el-input v-model="pwdForm.n" type="password" show-password placeholder="至少 6 位" />
        </el-form-item>
        <el-form-item label="确认新密码">
          <el-input v-model="pwdForm.n2" type="password" show-password />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="pwdVisible = false">取消</el-button>
        <el-button type="primary" :loading="pwdBusy" @click="submitPwd">保存</el-button>
      </template>
    </el-dialog>

    <!-- 账户管理 -->
    <el-dialog v-model="usersVisible" title="账户管理" width="640px">
      <el-table v-loading="usersLoading" :data="userList" style="width: 100%">
        <el-table-column label="账号" min-width="120">
          <template #default="{ row }"><span class="mono">{{ row.user }}</span></template>
        </el-table-column>
        <el-table-column label="姓名" min-width="120">
          <template #default="{ row }">{{ row.name }}</template>
        </el-table-column>
        <el-table-column label="角色" min-width="100">
          <template #default="{ row }">
            <el-tag size="small" :type="row.role === 'admin' ? 'danger' : 'info'" effect="plain">
              {{ row.role === 'admin' ? '管理员' : '操作员' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column min-width="150" align="right">
          <template #default="{ row }">
            <el-button size="small" text type="primary" @click="resetUserPwd(row)">重置密码</el-button>
            <el-button size="small" text type="danger" :disabled="row.user === userName" @click="removeUser(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="add-user">
        <div class="add-title">添加账号</div>
        <div class="add-row">
          <el-input v-model="addForm.user" placeholder="账号" style="width: 130px" />
          <el-input v-model="addForm.name" placeholder="姓名（可选）" style="width: 130px" />
          <el-input v-model="addForm.pass" type="password" show-password placeholder="密码（≥6 位）" style="width: 150px" />
          <el-select v-model="addForm.role" style="width: 100px">
            <el-option label="操作员" value="user" />
            <el-option label="管理员" value="admin" />
          </el-select>
          <el-button type="primary" :loading="addBusy" @click="submitAddUser">添加</el-button>
        </div>
        <div class="add-hint">操作员能看数据和告警，但不能增删账户、不能改判定参数。</div>
      </div>
    </el-dialog>
  </div>
</template>

<style scoped>
.layout {
  display: flex;
  height: 100%;
  overflow: hidden;
}

.sidebar {
  width: 220px;
  flex: 0 0 220px;
  background: var(--sidebar-bg);
  color: #cbd4e0;
  display: flex;
  flex-direction: column;
  transition: width 0.2s ease, flex-basis 0.2s ease;
}

.collapsed .sidebar {
  width: 68px;
  flex-basis: 68px;
}

.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 18px 16px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.06);
}

.brand-mark {
  width: 34px;
  height: 34px;
  flex: 0 0 34px;
  border-radius: 9px;
  background: linear-gradient(135deg, #3b82f6, #2563eb);
  display: grid;
  place-items: center;
}

.brand-name {
  font-size: 14px;
  font-weight: 600;
  color: #fff;
  letter-spacing: 0.3px;
  white-space: nowrap;
}

.brand-sub {
  font-size: 10px;
  color: #7d8b9c;
  letter-spacing: 0.6px;
  text-transform: uppercase;
  white-space: nowrap;
}

.nav {
  flex: 1;
  padding: 12px 10px;
}

.nav-group-title {
  font-size: 11px;
  color: #66717f;
  padding: 12px 10px 6px;
  letter-spacing: 0.5px;
}

.nav-item {
  position: relative;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 10px;
  border-radius: 8px;
  color: #b9c4d2;
  font-size: 13.5px;
  margin-bottom: 2px;
  transition: background 0.15s ease, color 0.15s ease;
  position: relative;
}

.nav-item:hover {
  background: var(--sidebar-hover);
  color: #fff;
}

.nav-item.active {
  background: linear-gradient(90deg, rgba(37, 99, 235, 0.22), rgba(37, 99, 235, 0.05));
  color: #fff;
}

.nav-item.active::before {
  content: '';
  position: absolute;
  left: -10px;
  top: 8px;
  bottom: 8px;
  width: 3px;
  border-radius: 0 3px 3px 0;
  background: #3b82f6;
}

.nav-icon {
  font-size: 16px;
}

.nav-badge {
  margin-left: auto;
  background: #e4553f;
  color: #fff;
  font-size: 10px;
  line-height: 1;
  padding: 3px 5px;
  border-radius: 8px;
}

.nav-badge.rail-badge {
  position: absolute;
  top: 6px;
  right: 6px;
  margin-left: 0;
  padding: 2px 4px;
  font-size: 9px;
}

.sidebar-foot {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 14px 18px;
  font-size: 12px;
  color: #7d8b9c;
  border-top: 1px solid rgba(255, 255, 255, 0.06);
  white-space: nowrap;
}

.status-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #60a5fa;
  box-shadow: 0 0 0 3px rgba(96, 165, 250, 0.20);
  flex: 0 0 7px;
}

.status-dot.warn {
  background: #e0a13d;
  box-shadow: 0 0 0 3px rgba(224, 161, 61, 0.22);
}

.status-dot.off {
  background: #7d8b9c;
  box-shadow: 0 0 0 3px rgba(125, 139, 156, 0.18);
}

.main {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.topbar {
  height: 60px;
  flex: 0 0 60px;
  background: #fff;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 20px 0 12px;
}

.topbar-left {
  display: flex;
  align-items: center;
  gap: 12px;
}

.icon-btn {
  border: none;
  background: transparent;
  width: 32px;
  height: 32px;
  border-radius: 8px;
  cursor: pointer;
  color: var(--text-2);
  display: grid;
  place-items: center;
}

.icon-btn:hover {
  background: #f2f4f7;
}

.topbar-title {
  font-size: 16px;
  font-weight: 600;
  margin: 0;
}

.topbar-right {
  display: flex;
  align-items: center;
  gap: 14px;
}

.clock {
  font-size: 12.5px;
  color: var(--text-2);
}

.bell {
  color: var(--text-2);
  display: grid;
  place-items: center;
  cursor: pointer;
}

.user {
  display: flex;
  align-items: center;
  gap: 9px;
  cursor: pointer;
  border-radius: 8px;
  padding: 4px 6px;
}

.user:hover { background: #f4f7fc; }

.caret { color: #9aa6b5; font-size: 12px; }

.avatar {
  width: 32px;
  height: 32px;
  border-radius: 50%;
  background: #eaf1fe;
  color: #2563eb;
  display: grid;
  place-items: center;
  font-size: 13px;
  font-weight: 600;
}

.user-name {
  font-size: 13px;
  font-weight: 500;
}

.user-role {
  font-size: 11px;
  color: var(--text-3);
}

.content {
  flex: 1;
  overflow-y: auto;
  min-height: 0;
}

/* ---------------------------------------------------------------- 窄屏 */
.nav-mask {
  position: fixed;
  inset: 0;
  background: rgba(12, 20, 32, 0.42);
  z-index: 90;
}

@media (max-width: 1100px) {
  .clock { display: none; }
  .user-meta { display: none; }
}

@media (max-width: 768px) {
  .sidebar {
    position: fixed;
    left: 0;
    top: 0;
    bottom: 0;
    z-index: 100;
    width: 224px;
    flex-basis: 224px;
    transform: translateX(-100%);
    transition: transform 0.2s ease;
    box-shadow: 0 0 24px rgba(8, 14, 24, 0.28);
  }

  .mobile-open .sidebar { transform: translateX(0); }

  .topbar { padding: 0 12px; height: 54px; flex: 0 0 54px; }
  .topbar-title { font-size: 15px; }
  .content { -webkit-overflow-scrolling: touch; }
}

@media (max-width: 420px) {
  .caret { display: none; }
  .avatar { width: 30px; height: 30px; }
}

.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.14s ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}

.mono { font-family: 'JetBrains Mono', Consolas, monospace; }

.add-user { margin-top: 16px; padding-top: 14px; border-top: 1px solid var(--border); }
.add-title { font-size: 13px; font-weight: 600; margin-bottom: 10px; }
.add-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.add-hint { font-size: 11.5px; color: var(--text-3); margin-top: 8px; }
</style>
