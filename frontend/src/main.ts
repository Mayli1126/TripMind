import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import 'ant-design-vue/dist/reset.css'
import './styles/tokens.css'
import App from './App.vue'
import { authState, initializeAuth, sessionExpired } from './services/auth'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    // 历史对话页已下线：从行程/对话进入即可看到，旧链接重定向到我的行程
    { path: '/conversations', redirect: '/trips' },
    { path: '/memories', component: () => import('./views/TravelMemories.vue') },
    { path: '/login', name: 'Login', component: () => import('./views/Login.vue') },
    { path: '/admin', name: 'Admin', component: () => import('./views/Admin.vue') },
    {
      path: '/',
      name: 'Home',
      component: () => import('./views/ChatHome.vue')
    },
    {
      path: '/guide',
      name: 'GuideImport',
      component: () => import('./views/GuideImport.vue')
    },
    {
      path: '/result',
      name: 'Result',
      component: () => import('./views/Result.vue')
    },
    {
      path: '/trips',
      name: 'Trips',
      component: () => import('./views/MyTrips.vue')
    },
    {
      path: '/plaza',
      name: 'Plaza',
      component: () => import('./views/PlazaHome.vue'),
      meta: { public: true }
    },
    {
      path: '/plaza/s/:slug',
      name: 'PlazaPost',
      component: () => import('./views/PlazaPost.vue'),
      meta: { public: true }  // 分享链接免登录可看
    },
    {
      path: '/memories/layers',
      name: 'MemoryLayers',
      component: () => import('./views/MemoryLayers.vue')
    },
    {
      path: '/trips/:id',
      name: 'SavedTrip',
      component: () => import('./views/Result.vue')
    },
    {
      path: '/trips/:id/memory',
      name: 'TripMemory',
      component: () => import('./views/TripMemory.vue')
    },
    {
      path: '/trips/:id/today',
      name: 'TodayPlan',
      component: () => import('./views/TodayPlan.vue')
    },
    {
      path: '/trips/:id/assistant',
      name: 'TripAssistant',
      component: () => import('./views/TripAssistant.vue')
    }
  ]
})

router.beforeEach(async to => {
  try { await initializeAuth() }
  catch { return to.name === 'Login' ? true : { name: 'Login', query: { redirect: to.fullPath } } }
  if (!authState.user && to.name !== 'Login' && !to.meta.public) return { name: 'Login', query: { redirect: to.fullPath } }
  if (authState.user && to.name === 'Login') return { name: 'Home' }
  if (to.name === 'Admin' && authState.user?.role !== 'admin') return { name: 'Home' }
})

window.addEventListener('tripmind:unauthorized', () => {
  sessionExpired()
  if (router.currentRoute.value.name !== 'Login') void router.replace({ name: 'Login', query: { redirect: router.currentRoute.value.fullPath } })
})

const app = createApp(App)

app.use(router)
app.mount('#app')
