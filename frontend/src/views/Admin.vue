<template>
  <section class="admin-page"><div class="admin-heading"><div><span>TRIPMIND · ADMIN</span><h1>旅行管理中心</h1><p>查看全部用户的行程、攻略和任务；个人页面仍只展示你自己的记录。</p></div><button @click="load" :disabled="loading">{{ loading ? '正在更新…' : '刷新记录 ↻' }}</button></div>
    <p v-if="error" class="admin-error">{{ error }}</p>
    <div class="admin-stats"><article v-for="stat in stats" :key="stat.label"><span>{{ stat.label }}</span><strong>{{ stat.count }}</strong></article></div>
    <section class="runtime-card"><div class="runtime-heading"><div><span class="runtime-light" :class="{ ready: runtime?.ready }" /><strong>{{ runtime?.ready ? '规划服务已就绪' : '规划服务尚未就绪' }}</strong></div><button :disabled="warming || loading" @click="warmRuntime">{{ warming ? '正在预热地图会话…' : '重新预热地图工具' }}</button></div><div v-if="runtime" class="runtime-facts"><span>地图会话 {{ runtime.mcp.ready_sessions }}/{{ runtime.mcp.pool_size }}</span><span>模型配置 {{ runtime.llm_configured ? '已填写，调用时验证' : '未填写' }}</span><span>{{ runtime.redis_enabled ? `规划 Worker ${runtime.worker.running ? '运行中' : '未启动'}` : '内存任务队列' }}</span><span>工具依赖：离线缓存加载</span></div><p v-if="runtime?.error">{{ runtime.error }}</p><p v-if="runtimeError">{{ runtimeError }}</p><small>首次部署或更换环境，请先在后端运行 <code>python -m app.services.mcp_setup prepare</code>。这里重新预热只读缓存，不会触发依赖下载或调用模型。</small></section>
    <section class="runtime-card search-quota-card">
      <div class="runtime-heading"><strong>今日搜索服务额度</strong><span>{{ searchQuota?.date }} · 北京时间每日重置</span></div>
      <p v-if="searchQuotaError" class="admin-error">{{ searchQuotaError }}</p>
      <template v-if="searchQuota">
        <div class="search-quota-grid">
          <article v-for="provider in searchQuota.providers" :key="provider.id">
            <strong>{{ provider.label }}</strong>
            <p>剩余 <b>{{ provider.remaining }}</b> / {{ provider.daily_limit }} 次</p>
            <small>今日已用 {{ provider.used }} 次 · {{ !provider.enabled ? '已关闭' : !searchQuota.configured ? '未配置 Key' : searchQuota.active_provider === provider.id ? '当前优先使用' : '备用' }}</small>
          </article>
        </div>
        <p>{{ searchQuota.active_provider === 'standard' ? '高性能版当日上限已用完，当前使用普通版。' : searchQuota.active_provider ? '优先使用高性能版，用满后自动切换普通版。' : '今日可用搜索次数已用完或服务已关闭。' }}</p>
        <small>这里是本项目记录，不是百度账号余额；失败请求保守计数，缓存命中不扣次数。普通版模型费用另算。</small>
      </template>
    </section>
    <section class="runtime-card llm-card">
      <div class="runtime-heading">
        <div><span class="runtime-light" :class="{ ready: llm && llm.pricing.configured }" /><strong>模型成本账单</strong><span class="llm-scope">仅管理员可见</span></div>
        <span class="llm-range">近 {{ llm?.days || 7 }} 天 · 北京时间每日重置</span>
      </div>
      <p v-if="llmError" class="admin-error">{{ llmError }}</p>
      <template v-if="llm">
        <p v-if="!llm.pricing.configured" class="llm-hint">{{ llm.pricing.hint }}</p>
        <div class="llm-metrics">
          <article><span>今日花费</span><strong>{{ money(llm.today.cost_yuan) }}</strong><small>{{ llm.today.calls }} 次调用 · {{ tokens(llm.today.total_tokens) }}</small></article>
          <article><span>近 {{ llm.days }} 天花费</span><strong>{{ money(llm.range.cost_yuan) }}</strong><small>{{ llm.range.calls }} 次调用 · {{ tokens(llm.range.total_tokens) }} token</small></article>
          <article><span>单次规划均值</span><strong>{{ money(perJob) }}</strong><small>{{ llm.range.jobs }} 个任务 · {{ tokens(perJobTokens) }} token/任务</small></article>
          <article><span>计量可信度</span><strong>{{ llm.range.calls ? (estimatedRate + '%') : '—' }}</strong><small>估算调用占比 · {{ llm.range.unpriced_calls }} 次未计价</small></article>
        </div>
        <div class="llm-columns">
          <div class="llm-panel">
            <h4>每日用量</h4>
            <div class="llm-bars">
              <div v-for="day in llm.daily" :key="day.day" class="llm-bar">
                <div class="llm-bar-slot"><div class="llm-bar-shape" :style="{ height: barHeight(day.total_tokens) }" /></div>
                <b>{{ tokens(day.total_tokens) }}</b>
                <small>{{ day.day.slice(5) }}</small>
              </div>
              <p v-if="!llm.daily.length" class="llm-empty">这段时间还没有调用记录。</p>
            </div>
          </div>
          <div class="llm-panel">
            <h4>按功能分布</h4>
            <div class="llm-rows">
              <div v-for="item in llm.by_feature" :key="item.feature" class="llm-row">
                <span>{{ featureLabel(item.feature) }}</span>
                <div class="llm-track"><i :style="{ width: featureWidth(item.calls) }" /></div>
                <b>{{ item.calls }}</b>
                <small>{{ money(item.cost_yuan) }}</small>
              </div>
              <p v-if="!llm.by_feature.length" class="llm-empty">还没有按功能的记录。</p>
            </div>
          </div>
        </div>
        <div class="llm-recent">
          <div class="llm-recent-head"><h4>最近调用</h4><small>时间倒序，最多 12 条</small></div>
          <div class="llm-recent-wrap">
            <table>
              <thead><tr><th>时间</th><th>功能</th><th>模型</th><th>输入/输出</th><th>耗时</th><th>状态</th><th>金额</th></tr></thead>
              <tbody>
                <tr v-for="row in recent" :key="row.id">
                  <td>{{ formatClock(row.created_at) }}</td>
                  <td>{{ featureLabel(row.feature) }}<em v-if="row.job_id" class="llm-job">{{ row.job_id.slice(0, 8) }}</em></td>
                  <td class="llm-model">{{ row.model }}</td>
                  <td>{{ row.prompt_tokens }} / {{ row.completion_tokens }}<em v-if="row.estimated" class="llm-est">估算</em></td>
                  <td>{{ row.latency_ms }} ms</td>
                  <td :class="row.ok ? 'llm-ok' : 'llm-fail'">{{ row.ok ? '成功' : row.error_type || '失败' }}</td>
                  <td>{{ money(row.cost_yuan) }}</td>
                </tr>
              </tbody>
            </table>
            <p v-if="!recent.length" class="llm-empty">还没有调用记录。</p>
          </div>
        </div>
        <small class="llm-note">金额按 <code>LLM_PRICE_JSON</code> 单价（{{ llm.pricing.unit }}）估算，用于成本决策，不是财务对账凭证；上游未返回 usage 的调用按字符估算并标记「估算」。此页数据只有管理员能看到，普通用户界面不展示任何用量或花费。</small>
      </template>
    </section>
    <div class="admin-tabs"><button v-for="tab in tabs" :key="tab.key" :class="{ active: section === tab.key }" @click="section = tab.key">{{ tab.label }}</button></div>
    <div class="admin-table-wrap">
      <table v-if="section === 'users'"><thead><tr><th>用户</th><th>身份</th><th>行程</th><th>攻略</th><th>注册时间</th></tr></thead><tbody><tr v-for="user in data.users" :key="user.id"><td>{{ user.username }}</td><td>{{ user.role === 'admin' ? '管理员' : '普通用户' }}</td><td>{{ user.trip_count }}</td><td>{{ user.guide_count }}</td><td>{{ formatDate(user.created_at) }}</td></tr></tbody></table>
      <table v-else-if="section === 'trips'"><thead><tr><th>行程</th><th>所属用户</th><th>最近更新</th><th /></tr></thead><tbody><tr v-for="trip in data.trips" :key="trip.id"><td>{{ trip.title }}</td><td>{{ trip.username || '待迁移' }}</td><td>{{ trip.updated_at }}</td><td><router-link :to="`/trips/${trip.id}`">查看行程 ↗</router-link></td></tr></tbody></table>
      <table v-else-if="section === 'guides'"><thead><tr><th>攻略</th><th>所属用户</th><th>状态</th><th /></tr></thead><tbody><tr v-for="guide in data.guides" :key="guide.id"><td>{{ guide.title || '未命名攻略' }}</td><td>{{ guide.username || '待迁移' }}</td><td>{{ guide.parse_status }}</td><td><button @click="showGuide(guide.id)">查看解析 ↗</button></td></tr></tbody></table>
      <table v-else><thead><tr><th>任务 ID（最近 100 条）</th><th>所属用户</th><th>提交时间</th><th /></tr></thead><tbody><tr v-for="job in data.jobs" :key="job.id"><td class="job-id">{{ job.id }}</td><td>{{ job.username }}</td><td>{{ formatDate(job.created_at) }}</td><td><button @click="showJob(job.id)">查看状态 ↗</button></td></tr></tbody></table>
      <p v-if="!loading && !data[section].length" class="empty-admin">这里还没有记录。</p>
    </div>
    <section v-if="detail" class="admin-detail"><button @click="detail = ''">收起 ×</button><h3>{{ detailTitle }}</h3><pre>{{ detail }}</pre></section>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import apiClient, { getPlanningJob } from '@/services/api'

interface UserRow { id: string; username: string; role: string; created_at: number; trip_count: number; guide_count: number }
interface TripRow { id: string; title: string; updated_at: string; username: string }
interface GuideRow { id: string; title: string; username: string; parse_status: string }
interface JobRow { id: string; username: string; created_at: number }
interface Overview { users: UserRow[]; trips: TripRow[]; guides: GuideRow[]; jobs: JobRow[] }
interface RuntimeState { ready: boolean; phase: string; error: string; llm_configured: boolean; redis_enabled: boolean; mcp: { ready_sessions: number; pool_size: number }; worker: { running: boolean } }
interface SearchQuota { date: string; configured: boolean; active_provider: string | null; providers: { id: string; label: string; daily_limit: number; used: number; remaining: number; enabled: boolean }[] }
interface LlmRow { feature: string; calls: number; total_tokens: number; cost_yuan: number | null; unpriced_calls: number }
interface LlmUsage {
  days: number
  today: { calls: number; total_tokens: number; cost_yuan: number | null; unpriced_calls: number }
  range: { calls: number; total_tokens: number; cost_yuan: number | null; unpriced_calls: number; estimated_calls: number; jobs: number }
  daily: { day: string; calls: number; total_tokens: number; cost_yuan: number | null }[]
  by_feature: LlmRow[]
  by_model: (LlmRow & { model: string })[]
  pricing: { configured: boolean; currency: string; unit: string; hint: string; models: Record<string, { input_yuan_per_million: number; output_yuan_per_million: number }> }
  budget: { enabled: boolean; configured: boolean; daily_yuan: number | null; per_user_yuan: number | null; today_spent_yuan: number | null }
}
interface LlmRecent { id: number; feature: string; model: string; job_id: string | null; prompt_tokens: number; completion_tokens: number; estimated: number; latency_ms: number; ok: number; error_type: string | null; cost_yuan: number | null; created_at: number }
type Section = keyof Overview
const data = ref<Overview>({ users: [], trips: [], guides: [], jobs: [] })
const section = ref<Section>('users')
const loading = ref(false)
const error = ref('')
const runtime = ref<RuntimeState | null>(null)
const runtimeError = ref('')
const searchQuota = ref<SearchQuota | null>(null)
const searchQuotaError = ref('')
const llm = ref<LlmUsage | null>(null)
const recent = ref<LlmRecent[]>([])
const llmError = ref('')
const warming = ref(false)
const detail = ref('')
const detailTitle = ref('')
const tabs: { key: Section; label: string }[] = [{ key: 'users', label: '用户' }, { key: 'trips', label: '全部行程' }, { key: 'guides', label: '全部攻略' }, { key: 'jobs', label: '规划任务' }]
const stats = computed(() => tabs.map(tab => ({ label: tab.label, count: data.value[tab.key].length })))
const formatDate = (value: number) => new Date(value * 1000).toLocaleString('zh-CN')
const formatClock = (value: number) => new Date(value * 1000).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })

// 账单展示口径：单价未配置时金额是「未配置」，不是 0 元——不能把没算的钱显示成免费。
const FEATURE_LABELS: Record<string, string> = {
  planning: '行程规划', revision: '修改解析', research: '资料查询', repair: '行程修复',
  tips: '出行贴士', chat: '需求对话', guide_extract: '攻略提取', guide_vision: '截图识别',
  price: '价格参考', distill: '记忆蒸馏', assistant: '行程助手', unknown: '未归类',
}
const featureLabel = (key: string) => FEATURE_LABELS[key] || key
const money = (value: number | null | undefined) => (value === null || value === undefined ? '未配置' : `¥${value.toFixed(4)}`)
const tokens = (value: number | null | undefined) => {
  const n = value || 0
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`
  return String(n)
}
const estimatedRate = computed(() => {
  const range = llm.value?.range
  if (!range?.calls) return '0'
  return ((range.estimated_calls / range.calls) * 100).toFixed(0)
})
const perJob = computed(() => {
  const range = llm.value?.range
  if (!range || !range.jobs) return null
  return range.cost_yuan === null ? null : range.cost_yuan / range.jobs
})
const perJobTokens = computed(() => {
  const range = llm.value?.range
  if (!range || !range.jobs) return 0
  return Math.round(range.total_tokens / range.jobs)
})
const barHeight = (value: number) => {
  const max = Math.max(...(llm.value?.daily.map(day => day.total_tokens) || [1]), 1)
  return `${Math.max(4, Math.round((value / max) * 100))}%`
}
const featureWidth = (calls: number) => {
  const max = Math.max(...(llm.value?.by_feature.map(item => item.calls) || [1]), 1)
  return `${Math.max(3, Math.round((calls / max) * 100))}%`
}

async function load() {
  loading.value = true
  error.value = ''
  try { data.value = (await apiClient.get<Overview>('/api/admin/overview')).data }
  catch (cause: any) { error.value = cause.response?.data?.detail || '暂时无法读取管理数据。' }
  finally { loading.value = false }
  await Promise.all([loadRuntime(), loadSearchQuota(), loadLlmUsage()])
}

async function loadLlmUsage() {
  // 只读本地账本，不触发任何真实模型调用。
  try {
    const [usage, rows] = await Promise.all([
      apiClient.get<LlmUsage>('/api/admin/llm/usage', { params: { days: 7 } }),
      apiClient.get<{ items: LlmRecent[] }>('/api/admin/llm/usage/recent', { params: { limit: 12 } }),
    ])
    llm.value = usage.data
    recent.value = rows.data.items
    llmError.value = ''
  } catch (cause: any) {
    llmError.value = cause.response?.data?.detail || '暂时无法读取模型成本账单。'
  }
}

async function loadSearchQuota() {
  // 管理页读取本地计数，不主动探测百度，刷新不会消耗搜索额度。
  try { searchQuota.value = (await apiClient.get<SearchQuota>('/api/admin/search/quota')).data; searchQuotaError.value = '' }
  catch { searchQuotaError.value = '暂时无法读取今日搜索额度。' }
}

async function loadRuntime() {
  try { runtime.value = (await apiClient.get<RuntimeState>('/api/admin/runtime')).data; runtimeError.value = '' }
  catch { runtimeError.value = '暂时未能读取运行环境状态。' }
}

async function warmRuntime() {
  warming.value = true
  runtimeError.value = ''
  try { runtime.value = (await apiClient.post<RuntimeState>('/api/admin/runtime/warmup')).data }
  catch (cause: any) { runtimeError.value = cause.response?.data?.detail || '预热未完成，请检查部署准备步骤。' }
  finally { warming.value = false; await loadRuntime() }
}

async function showGuide(id: string) {
  try { detail.value = JSON.stringify((await apiClient.get(`/api/guide-sources/${id}`)).data, null, 2); detailTitle.value = '攻略解析详情' }
  catch { error.value = '未能读取攻略详情。' }
}

async function showJob(id: string) {
  try {
    const job = await getPlanningJob(id)
    detail.value = JSON.stringify({ id, status: job.status, progress: job.progress, message: job.message, agents: job.agents, metrics: job.metrics, error: job.error,trace_id:job.trace_id,worker_id:job.worker_id,run_id:job.run_id,heartbeat_at:job.heartbeat_at,recovery_count:job.recovery_count,diagnostics:job.diagnostics }, null, 2)
    detailTitle.value = '任务运行状态'
  } catch (cause: any) { error.value = cause.response?.status === 404 ? '该任务已过期，归属记录仍保留。' : '未能读取任务状态。' }
}

onMounted(load)
</script>

<style scoped>
.llm-card { margin: 18px 0 30px; }
.llm-scope { border: 1px solid #e2edf0; border-radius: 10px; padding: 2px 8px; font-size: 10px; color: #8ca1aa; }
.llm-range { font-size: 11px; color: #93a8b1; }
.llm-hint { margin: 14px 0 0 !important; padding: 10px 14px; border-radius: 12px; background: #fdf7ec; color: #a9834f !important; border: 1px solid #f3e6ce; }
.llm-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px; margin: 20px 0 8px; }
.llm-metrics article { padding: 16px 18px; border: 1px solid #e6eef1; border-radius: 16px; background: #fcfdfd; display: flex; flex-direction: column; gap: 8px; }
.llm-metrics span { font-size: 11px; color: #93a8b1; }
.llm-metrics strong { font-size: 22px; font-weight: 500; color: #305663; }
.llm-metrics small { font-size: 10px; color: #a3b2b8; }
.llm-columns { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; margin: 20px 0 6px; }
.llm-panel { border: 1px solid #e9f0f2; border-radius: 16px; padding: 16px 18px 8px; }
.llm-panel h4, .llm-recent h4 { margin: 0 0 14px; font-size: 12px; font-weight: 500; color: #4c7280; letter-spacing: .5px; }
.llm-bars { display: flex; align-items: stretch; gap: 10px; height: 148px; padding-bottom: 6px; }
.llm-bar { flex: 1; display: flex; flex-direction: column; align-items: center; gap: 4px; min-width: 0; }
.llm-bar-slot { flex: 1; width: 100%; display: flex; align-items: flex-end; justify-content: center; }
.llm-bar-shape { width: 66%; min-height: 4px; border-radius: 6px 6px 2px 2px; background: linear-gradient(180deg, #8ed0d9, #5fa8b6); }
.llm-bar b { font-size: 10px; font-weight: 500; color: #5c7884; }
.llm-bar small { font-size: 9px; color: #a9b8be; }
.llm-rows { display: flex; flex-direction: column; gap: 9px; padding-bottom: 8px; }
.llm-row { display: grid; grid-template-columns: 72px 1fr 44px 76px; align-items: center; gap: 10px; font-size: 11px; color: #5c7884; }
.llm-row b { font-weight: 500; text-align: right; }
.llm-row small { text-align: right; color: #93a8b1; }
.llm-track { height: 6px; border-radius: 4px; background: #eef4f6; overflow: hidden; }
.llm-track i { display: block; height: 100%; border-radius: 4px; background: linear-gradient(90deg, #a5dbe3, #66b0bd); }
.llm-recent { margin-top: 22px; border-top: 1px solid #eef3f5; padding-top: 18px; }
.llm-recent-head { display: flex; align-items: baseline; justify-content: space-between; }
.llm-recent-head small { font-size: 10px; color: #a9b8be; }
.llm-recent-wrap { overflow-x: auto; }
.llm-recent table { font-size: 11px; }
.llm-recent th, .llm-recent td { padding: 10px 14px; }
.llm-model { font-family: monospace; font-size: 10px; color: #6b8894; }
.llm-job { font-style: normal; font-family: monospace; font-size: 9px; color: #b4c2c8; margin-left: 6px; }
.llm-est { font-style: normal; margin-left: 5px; padding: 1px 5px; border-radius: 6px; background: #fdf7ec; color: #a9834f; font-size: 9px; }
.llm-ok { color: #4f9683; }
.llm-fail { color: #b07157; }
.llm-empty { padding: 16px 0; font-size: 11px; color: #a9b8be; text-align: center; }
.llm-note { display: block; margin-top: 16px; font-size: 10px; line-height: 1.9; color: #a3b2b8; }
.llm-note code { padding: 1px 4px; border-radius: 4px; background: #f4f8f9; }
@media (max-width: 900px) { .llm-columns { grid-template-columns: 1fr; } }
.search-quota-card { margin-top: 18px; }
.search-quota-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 16px; margin: 18px 0; }
.search-quota-grid article { padding: 16px; border: 1px solid #e3ecef; border-radius: 12px; }
.search-quota-grid b { font-size: 24px; color: #305663; }

.runtime-card { margin: 20px 0 30px; padding: 22px; border: 1px solid #e2edf0; border-radius: 20px; background: #fff; }
.runtime-heading { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.runtime-heading > div { display: flex; align-items: center; gap: 9px; color: #557d8b; font-size: 13px; }
.runtime-light { width: 7px; height: 7px; border-radius: 50%; background: #d9af67; }
.runtime-light.ready { background: #5cac97; }
.runtime-heading button { border: 1px solid #dae9ee; background: #f8fcfd; color: #6093a1; border-radius: 16px; padding: 8px 12px; font-size: 11px; cursor: pointer; }
.runtime-heading button:disabled { opacity: .5; cursor: default; }
.runtime-facts { display: flex; flex-wrap: wrap; gap: 10px 22px; margin: 17px 0 12px; font-size: 11px; color: #8ca1aa; }
.runtime-card > p { color: #ae8b61; font-size: 11px; line-height: 1.8; }
.runtime-card > small { display: block; margin-top: 12px; font-size: 10px; line-height: 1.9; color: #a3b2b8; }
.runtime-card code { overflow-wrap: anywhere; }
.admin-page { max-width: 1240px; margin: auto; padding: 50px 28px 80px; }.admin-heading { display: flex; justify-content: space-between; gap: 20px; align-items: center; }.admin-heading span { color: #7f9da9; font-size: 10px; letter-spacing: 2px; }h1 { color: #29434e; font-size: 30px; margin: 12px 0; }.admin-heading p { color: #8a9da6; font-size: 12px; line-height: 1.8; }.admin-heading > button { border: 1px solid #dce7eb; background: white; color: #6a8996; border-radius: 20px; padding: 10px 16px; white-space: nowrap; cursor: pointer; }.admin-stats { display: grid; grid-template-columns: repeat(4,1fr); gap: 18px; margin: 32px 0; }.admin-stats article { display: flex; flex-direction: column; gap: 16px; border: 1px solid #e3ecef; border-radius: 20px; padding: 24px; background: white; }.admin-stats span { font-size: 12px; color: #8ca3ad; }.admin-stats strong { font-size: 30px; color: #305663; font-weight: 500; }.admin-tabs { display: flex; gap: 24px; margin: 28px 0 18px; }.admin-tabs button { border: 0; border-bottom: 2px solid transparent; color: #90a4ad; background: none; padding: 10px 0; font-size: 13px; cursor: pointer; }.admin-tabs .active { color: #326e7e; border-color: #60adbb; }.admin-table-wrap { overflow-x: auto; border: 1px solid #e6edf0; border-radius: 18px; background: white; }table { width: 100%; text-align: left; border-collapse: collapse; font-size: 12px; white-space: nowrap; }th { color: #8ea3ad; font-weight: 400; background: #f7fafb; }td { color: #5c7884; }th,td { padding: 18px 22px; border-bottom: 1px solid #eef3f5; }td a,td button { color: #288c9e; background: none; border: 0; text-decoration: none; font-size: 12px; cursor: pointer; }.job-id { font-family: monospace; font-size: 10px; }.empty-admin { padding: 25px; text-align: center; color: #9bafb8; font-size: 12px; }.admin-error { color: #b07157; font-size: 12px; }.admin-detail { margin-top: 25px; padding: 22px; border: 1px solid #e1e9ee; background: white; border-radius: 18px; }.admin-detail h3 { font-size: 15px; color: #537885; }.admin-detail > button { float: right; border: 0; background: none; color: #8ba1ab; cursor: pointer; }.admin-detail pre { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 450px; overflow-y: auto; color: #7a939f; font-size: 11px; line-height: 1.8; }@media(max-width:720px) { .admin-page { padding: 30px 18px; }.admin-stats { grid-template-columns: repeat(2,1fr); gap: 10px; }.admin-stats article { padding: 18px; }.admin-tabs { gap: 18px; } }
</style>
