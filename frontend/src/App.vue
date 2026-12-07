<template>
  <a-config-provider :theme="theme">
  <div id="app">
    <header class="app-header">
      <router-link to="/" class="brand" aria-label="TripMind 首页">
        <span class="brand-mark">T</span>
        <span class="brand-text"><strong>TripMind</strong><small>智能旅行规划</small></span>
      </router-link>

      <nav class="main-nav" aria-label="主导航">
        <router-link to="/">首页</router-link>
        <router-link to="/guide">攻略导入</router-link>
        <router-link to="/trips">我的行程</router-link>
        <router-link to="/plaza">广场</router-link>
        <router-link to="/memories">旅行偏好</router-link>
        <router-link to="/memories/layers">我的记忆</router-link>
      </nav>

      <div v-if="authState.user" class="account-menu"><router-link v-if="authState.user.role === 'admin'" to="/admin">管理中心</router-link><span>{{ authState.user.username }}</span><button @click="logout" :disabled="loggingOut">退出</button></div>

    </header>

    <main class="app-main"><router-view /></main>

    <footer class="app-footer">
      <div>
        <span class="footer-brand">TripMind</span>
        <span>让旅行计划有依据，也有温度。</span>
      </div>
      <div class="footer-meta">每个地点都在地图上核对 · 每笔费用都算得清</div>
    </footer>
  </div>
  </a-config-provider>
</template>

<script setup lang="ts">
import { ConfigProvider as AConfigProvider, message } from 'ant-design-vue'
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { authState, signOut } from './services/auth'

const router = useRouter()
const loggingOut = ref(false)
const logout = async () => {
  loggingOut.value = true
  try { await signOut(); await router.replace('/login') }
  catch { message.error('暂时无法退出，请检查网络后再试。') }
  finally { loggingOut.value = false }
}

const theme = {
  token: {
    colorPrimary: '#2f8f9c',
    colorInfo: '#2f8f9c',
    colorSuccess: '#21a179',
    colorText: '#1f3a44',
    borderRadius: 12,
    fontFamily: 'Inter, PingFang SC, Microsoft YaHei, sans-serif'
  }
}
</script>

<style>
:root {
  color: var(--tm-ink);
  background: var(--tm-bg);
  font-family: Inter, "PingFang SC", "Microsoft YaHei", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-synthesis: none;
  text-rendering: optimizeLegibility;
}

* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body { margin: 0; min-width: 320px; background: var(--tm-bg); }
button, input, textarea, select { font: inherit; }

#app { min-height: 100vh; }

.app-header {
  position: sticky;
  top: 0;
  z-index: 1000;
  height: 72px;
  padding: 0 max(var(--tm-gutter), calc((100vw - var(--tm-container)) / 2));
  display: flex;
  align-items: center;
  gap: 44px;
  border-bottom: 1px solid rgba(226, 234, 237, .9);
  background: rgba(255, 255, 255, .9);
  backdrop-filter: blur(16px);
}

.brand { display: inline-flex; align-items: center; gap: 11px; color: var(--tm-ink); text-decoration: none; }
.brand-mark { width: 38px; height: 38px; display: grid; place-items: center; border-radius: 11px; color: white; background: var(--tm-ink); font-weight: 900; box-shadow: 5px 5px 0 var(--tm-accent-soft); }
.brand-text { display: flex; flex-direction: column; line-height: 1.05; }
.brand-text strong { font-size: 17px; letter-spacing: -.3px; }
.brand-text small { margin-top: 5px; color: var(--tm-muted); font-size: 9px; letter-spacing: 1.2px; text-transform: uppercase; }

.main-nav { display: flex; gap: 30px; margin-left: auto; }
.main-nav a { position: relative; padding: 26px 0 23px; color: var(--tm-text); font-size: 13px; font-weight: 700; text-decoration: none; }
.main-nav a:hover, .main-nav .router-link-active { color: var(--tm-ink); }
.main-nav a:hover::after, .main-nav .router-link-active::after { content: ""; position: absolute; left: 0; right: 0; bottom: 17px; height: 2px; background: var(--tm-accent); }
.account-menu { display: flex; align-items: center; gap: 12px; font-size: 11px; color: var(--tm-muted); white-space: nowrap; }
.account-menu a { color: var(--tm-accent); text-decoration: none; }
.account-menu button { border: 0; border-radius: 15px; background: var(--tm-accent-wash); padding: 6px 10px; color: var(--tm-text); cursor: pointer; }
@media(max-width:720px) { .account-menu { margin-left: auto; gap: 10px; } }

.header-status { display: flex; align-items: center; gap: 8px; padding: 8px 11px; border: 1px solid #dfeae5; border-radius: 999px; color: #39755e; background: #f4fbf8; font-size: 10px; font-weight: 800; letter-spacing: .7px; }
.header-status span { width: 7px; height: 7px; border-radius: 50%; background: #21a179; box-shadow: 0 0 0 4px rgba(33, 161, 121, .12); }

.app-main { min-height: calc(100vh - 150px); }

.app-footer { min-height: 94px; padding: 26px max(var(--tm-gutter), calc((100vw - var(--tm-container)) / 2)); display: flex; align-items: center; justify-content: space-between; gap: 20px; color: var(--tm-faint); background: var(--tm-deep); font-size: 12px; }
.app-footer > div:first-child { display: flex; flex-direction: column; gap: 5px; }
.footer-brand { color: white; font-size: 18px; font-weight: 900; }
.footer-meta { color: #7f97a1; letter-spacing: .7px; }

@media (max-width: 720px) {
  .app-header { height: 64px; padding-inline: 18px; }
  .main-nav { display: none; }
  .header-status { margin-left: auto; }
  .app-footer { align-items: flex-start; flex-direction: column; padding-inline: 20px; }
}

@media (max-width: 420px) {
  .brand-text small { display: none; }
  .header-status { font-size: 0; padding: 10px; }
}
</style>
