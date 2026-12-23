<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, conn } from '../api'
import bgUrl from '../assets/login-bg.jpg'

const route = useRoute()
const router = useRouter()

const bgStyle = { backgroundImage: `url("${bgUrl}")` }

const form = ref({ user: '', pass: '' })
const loading = ref(false)
const error = ref('')
const wait = ref(0)          // 被限流时的倒计时
const showPass = ref(false)
const userBox = ref(null)

let ticker = null
function startCountdown(sec) {
  wait.value = sec
  clearInterval(ticker)
  ticker = setInterval(() => {
    wait.value = Math.max(0, wait.value - 1)
    if (wait.value === 0) clearInterval(ticker)
  }, 1000)
}

onMounted(() => {
  userBox.value?.focus?.()
})
onBeforeUnmount(() => clearInterval(ticker))

async function submit() {
  error.value = ''
  if (wait.value > 0) return
  const user = form.value.user.trim()
  if (!user || !form.value.pass) {
    error.value = '账号和密码都要填'
    return
  }
  loading.value = true
  const res = await api.login(user, form.value.pass)
  loading.value = false
  if (res.ok) {
    const to = typeof route.query.redirect === 'string' ? route.query.redirect : '/live'
    router.replace(to)
    return
  }
  error.value = res.error
  if (res.retryAfter) startCountdown(res.retryAfter)
}
</script>

<template>
  <div class="login" :style="bgStyle">
    <div class="veil"></div>

    <div class="card">
      <div class="brand">
        <div class="mark">
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="#fff"
               stroke-width="1.9" stroke-linecap="round">
            <path d="M4 18V9l8-5 8 5v9" />
            <path d="M9 18v-5h6v5" />
          </svg>
        </div>
        <div class="brand-text">
          <div class="name">智慧母猪分娩</div>
          <div class="en">FARROWING MONITOR</div>
        </div>
      </div>

      <h1 class="title">登录</h1>
      <p class="tip">请使用已分配的账号登录</p>

      <form class="form" @submit.prevent="submit">
        <label class="field">
          <span class="label">账号</span>
          <el-input
            ref="userBox"
            v-model="form.user"
            size="large"
            placeholder="用户名"
            autocomplete="username"
            :disabled="loading"
          >
            <template #prefix><el-icon><User /></el-icon></template>
          </el-input>
        </label>

        <label class="field">
          <span class="label">密码</span>
          <el-input
            v-model="form.pass"
            size="large"
            :type="showPass ? 'text' : 'password'"
            placeholder="密码"
            autocomplete="current-password"
            :disabled="loading"
            @keyup.enter="submit"
          >
            <template #prefix><el-icon><Lock /></el-icon></template>
          </el-input>
          <button type="button" class="peek" @click="showPass = !showPass">
            {{ showPass ? '隐藏' : '显示' }}
          </button>
        </label>

        <div v-if="error" class="err">
          <el-icon><WarningFilled /></el-icon>
          <span>{{ error }}</span>
        </div>

        <el-button
          type="primary"
          size="large"
          class="submit"
          :loading="loading"
          :disabled="wait > 0"
          native-type="submit"
        >
          {{ wait > 0 ? `${wait} 秒后可重试` : loading ? '登录中…' : '登录' }}
        </el-button>
      </form>

      <div class="foot">
        <span class="led" :class="{ off: conn.checked && !conn.online }"></span>
        <span>{{ conn.checked ? (conn.online ? '数据服务已连接' : '数据服务未连接') : '正在检测数据服务…' }}</span>
        <span class="sep">·</span>
        <span>登录状态保留 72 小时</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.login {
  position: relative;
  min-height: 100vh;
  display: flex;
  align-items: center;
  padding: clamp(20px, 4vh, 48px) clamp(20px, 3vw, 56px);
  background-color: #0d1622;
  background-size: cover;
  background-position: 64% center;
  background-repeat: no-repeat;
  overflow: auto;
}

/* 左侧压暗、右侧留亮的渐变，保证表单可读又不遮住母猪 */
.veil {
  position: fixed;
  inset: 0;
  background:
    linear-gradient(100deg,
      rgba(6, 14, 26, 0.88) 0%,
      rgba(6, 14, 26, 0.72) 26%,
      rgba(6, 14, 26, 0.38) 46%,
      rgba(6, 14, 26, 0.12) 64%,
      rgba(6, 14, 26, 0.26) 100%),
    radial-gradient(900px 600px at 78% 46%, rgba(255, 214, 160, 0.12), transparent 70%);
  pointer-events: none;
}

.card {
  position: relative;
  z-index: 2;
  width: min(392px, 100%);
  margin-left: clamp(0px, 7vw, 120px);
  padding: 28px 30px 22px;
  border-radius: 16px;
  background: rgba(255, 255, 255, 0.95);
  backdrop-filter: blur(18px) saturate(130%);
  border: 1px solid rgba(255, 255, 255, 0.6);
  box-shadow: 0 28px 70px rgba(3, 9, 18, 0.42), 0 2px 8px rgba(3, 9, 18, 0.18);
}

/* ------------------------------------------------------------------ 品牌 */
.brand { display: flex; align-items: center; gap: 10px; }

.mark {
  width: 34px;
  height: 34px;
  border-radius: 9px;
  background: linear-gradient(150deg, #2563eb, #1b3a72);
  display: grid;
  place-items: center;
  box-shadow: 0 4px 12px rgba(37, 99, 235, 0.32);
}

.name { font-size: 14px; font-weight: 600; letter-spacing: 0.3px; color: var(--text-1); }
.en { font-size: 9px; letter-spacing: 1.4px; color: #98a4b6; margin-top: 2px; }

/* ------------------------------------------------------------------ 表单 */
.title { font-size: 22px; font-weight: 600; margin: 22px 0 5px; color: var(--text-1); }
.tip { font-size: 12.5px; color: var(--text-3); margin: 0 0 20px; }

.form { display: flex; flex-direction: column; gap: 14px; }

.field { display: block; position: relative; }

.label {
  display: block;
  font-size: 12.5px;
  color: var(--text-2);
  margin-bottom: 6px;
}

.form :deep(.el-input__wrapper) {
  border-radius: 9px;
  box-shadow: 0 0 0 1px #e2e7f0 inset;
  padding-left: 10px;
  background: #fff;
}

.form :deep(.el-input__wrapper.is-focus) {
  box-shadow: 0 0 0 1px #2563eb inset;
}

.form :deep(.el-input__prefix) { color: #9aa6b5; }

.peek {
  position: absolute;
  right: 2px;
  top: 26px;
  border: none;
  background: transparent;
  color: #7f8ba0;
  font-size: 11.5px;
  cursor: pointer;
  padding: 4px 8px;
  border-radius: 6px;
}

.peek:hover { color: #2563eb; background: #f2f6ff; }

.err {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  font-size: 12.5px;
  line-height: 1.5;
  color: #b3261e;
  background: #fdf1f0;
  border: 1px solid #f7d7d4;
  border-radius: 8px;
  padding: 9px 11px;
}

.err .el-icon { margin-top: 1px; }

.submit {
  margin-top: 2px;
  width: 100%;
  height: 42px;
  border-radius: 9px;
  font-size: 14.5px;
  letter-spacing: 1px;
}

code {
  font-family: ui-monospace, Menlo, Consolas, monospace;
  font-size: 10.5px;
  background: #f2f5fa;
  border: 1px solid #e8edf6;
  border-radius: 4px;
  padding: 1px 5px;
  color: #3d4f68;
  word-break: break-all;
}

.foot {
  margin-top: 14px;
  padding-top: 13px;
  border-top: 1px solid #eef1f7;
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: #9aa6b5;
  flex-wrap: wrap;
}

.led {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #34c77b;
  box-shadow: 0 0 0 3px rgba(52, 199, 123, 0.16);
  flex: 0 0 6px;
}

.led.off { background: #f0b45f; box-shadow: 0 0 0 3px rgba(240, 180, 95, 0.18); }

.sep { color: #c8d1de; }

@media (max-width: 760px) {
  .login {
    justify-content: center;
    padding: 18px;
    background-position: 68% center;
  }
  .card { margin-left: 0; width: 100%; max-width: 420px; padding: 24px 22px 18px; }
  .veil {
    background: linear-gradient(180deg, rgba(6, 14, 26, 0.52) 0%, rgba(6, 14, 26, 0.84) 100%);
  }
  .title { margin-top: 18px; }
}
</style>
