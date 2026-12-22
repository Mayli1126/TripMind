import axios from 'axios'
import type { ManualOperation } from './revision'
import type {
  CandidatePlace,
  GuideSourcePayload,
  GuideSourceRecord,
  PlanningJobResponse,
  PlanningProgressEvent,
  TripFormData,
  TripPlan,
  TripRevisionRequest,
  SavedTripDetail,
  SavedTripSummary,
  MemoryLayersResponse,
  PlazaFeedResponse,
  PlazaPostDetail,
  PlazaPostSummary,
  TripPhoto,
  TripNote,
  TripExpense,
  TripExpenseSummary,
  ExpenseCategory,
  UserPreferences,
  TripProgressResponse,
  WaitingInputPayload
} from '@/types'
import type { PlannerChatMessage, PlannerChatResponse } from '@/types'

// 未配置时使用同源 /api；本地开发由 Vite 代理，部署由 Nginx 代理。
export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || '').replace(/\/$/, '')

export const apiClient = axios.create({
  baseURL: API_BASE_URL,
  withCredentials: true,
  timeout: 300000, // 5分钟超时；规划进度本身通过SSE实时返回
  headers: {
    'Content-Type': 'application/json'
  }
})

// 手动操作无需模型解析，后端统一核验游玩顺序、参考耗时和预算。
export async function previewManualRevision(tripId: string, baseVersion: number, operations: ManualOperation[]): Promise<TripPlan> {
  const response = await apiClient.post<TripPlan>(`/api/library/trips/${tripId}/revision-preview`, {
    base_version: baseVersion, operations
  })
  return response.data
}

export async function sendPlannerMessage(
  messages: PlannerChatMessage[],
  draft: PlannerChatResponse['draft'], conversationId?: string
): Promise<PlannerChatResponse> {
  const response = await apiClient.post<PlannerChatResponse>('/api/planner-chat/messages', { messages, draft, conversation_id: conversationId })
  return response.data
}

// 请求拦截器
apiClient.interceptors.request.use(
  (config) => {
    console.log('发送请求:', config.method?.toUpperCase(), config.url)
    return config
  },
  (error) => {
    console.error('请求错误:', error)
    return Promise.reject(error)
  }
)

// 响应拦截器
apiClient.interceptors.response.use(
  (response) => {
    console.log('收到响应:', response.status, response.config.url)
    return response
  },
  (error) => {
    console.error('响应错误:', error.response?.status, error.message)
    const requestId=error.response?.headers?.['x-request-id']
    if(requestId && typeof error.response?.data?.detail==='string'){
      error.response.data.detail+=`（请求编号 ${requestId}）`
    }
    if (typeof error.response?.data?.detail === 'string') error.message = error.response.data.detail
    if (error.response?.status === 401 && !error.config?.url?.startsWith('/api/auth/')) {
      window.dispatchEvent(new Event('tripmind:unauthorized'))
    }
    return Promise.reject(error)
  }
)

async function createPlanningJob(formData: TripFormData): Promise<PlanningJobResponse> {
  return submitTask('/api/trip/jobs',formData)
}

async function createRevisionJob(request: TripRevisionRequest): Promise<PlanningJobResponse> {
  return submitTask('/api/trip/revision-jobs',request)
}

async function submitTask(url:string,payload:unknown):Promise<PlanningJobResponse> {
  // 浏览器只保存哈希和随机提交令牌，不保存私密请求正文。
  const text=JSON.stringify(payload); let hash=2166136261, second=5381
  for(let i=0;i<text.length;i++){hash=Math.imul(hash^text.charCodeAt(i),16777619);second=Math.imul(second,33)^text.charCodeAt(i)}
  const storageKey=`tripmind.submit.${url}.${hash>>>0}.${second>>>0}.${text.length}`
  let key=''
  try {const saved=JSON.parse(sessionStorage.getItem(storageKey)||'null');if(saved&&Date.now()-saved.at<86400000)key=saved.key}catch{/* 浏览器存储不可用时可以跳过。 */}
  if(!key)key=Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,'0')).join('')
  try{sessionStorage.setItem(storageKey,JSON.stringify({key,at:Date.now()}))}catch{/* 仅使用内存记录也能正常提交请求。 */}
  const response=await apiClient.post<PlanningJobResponse>(url,payload,{headers:{'Idempotency-Key':key}})
  try{sessionStorage.removeItem(storageKey)}catch{/* 此处没有保存私密请求内容。 */}
  return response.data
}

export async function cancelPlanningJob(jobId:string):Promise<PlanningJobResponse> {
  return (await apiClient.post(`/api/trip/jobs/${jobId}/cancel`)).data
}

// 查询任务状态（含 waiting_input 载荷）——恢复监听与决策卡片拉详情共用
export async function getPlanningJob(jobId: string): Promise<PlanningJobResponse> {
  const response = await apiClient.get<PlanningJobResponse>(`/api/trip/jobs/${jobId}`)
  return response.data
}

// 恢复等待用户确认的任务（interrupt）：Worker 从 Checkpointer 断点继续。
// questionId 用来声明"我回答的是哪张卡片"：卡片过期时服务端会拒绝，避免旧选项套到新一轮确认。
export async function resumePlanningJob(jobId: string, resumeValue: string, questionId?: string): Promise<PlanningJobResponse> {
  const response = await apiClient.post<PlanningJobResponse>(`/api/trip/jobs/${jobId}/resume`, {
    resume_value: resumeValue,
    ...(questionId ? { question_id: questionId } : {})
  })
  return response.data
}

export function waitForPlanningJob(
  jobId: string,
  onProgress: (event: PlanningProgressEvent) => void,
  onWaitingInput?: (jobId: string, payload: WaitingInputPayload) => void,
  onSnapshot?: (job: PlanningJobResponse) => void
): Promise<TripPlan> & { cancel: () => void } {
  let settled = false
  let disconnectCount = 0
  let rejectFn: (reason: unknown) => void = () => {}
  const events = new EventSource(`${API_BASE_URL}/api/trip/jobs/${jobId}/events`, { withCredentials: true })

  const promise = new Promise<TripPlan>((resolve, reject) => {
    rejectFn = reject

    const finish = async (status: PlanningJobResponse['status']) => {
      if (settled) return
      try {
        const job = await getPlanningJob(jobId)
        if (status === 'completed' && job.data) {
          settled = true
          events.close()
          resolve(job.data)
        } else if (job.status === 'cancelled' || status === 'cancelled') {
          settled=true;events.close();reject(Object.assign(new Error('任务已取消'),{name:'JobCancelled'}))
        } else if (status === 'failed') {
          settled = true
          events.close()
          reject(new Error(job.error || job.message || '规划失败'))
        }
      } catch (error) {
        settled = true
        events.close()
        reject(error)
      }
    }

    events.addEventListener('progress', (rawEvent) => {
      disconnectCount = 0
      const event = JSON.parse((rawEvent as MessageEvent).data) as PlanningProgressEvent
      onProgress(event)
      if (event.status === 'waiting_input') {
        // interrupt 事件只带问题文本，完整载荷（选项/金额）从任务详情拉取；
        // 不关闭 EventSource，用户 resume 后继续在此连接上收 completed
        void getPlanningJob(jobId)
          .then((job) => {
            if (!settled && job.waiting_input) onWaitingInput?.(jobId, job.waiting_input)
          })
          .catch(() => {/* 详情拉取失败不打断监听，下次事件会再触发 */})
        return
      }
      if (event.status === 'completed' || event.status === 'failed' || event.status === 'cancelled') {
        void finish(event.status)
      }
    })

    events.addEventListener('snapshot', (rawEvent) => {
      if (settled) return
      disconnectCount = 0
      const job = JSON.parse((rawEvent as MessageEvent).data) as PlanningJobResponse
      onSnapshot?.(job)
      if (job.waiting_input) onWaitingInput?.(jobId, job.waiting_input)
      if (job.status === 'completed' || job.status === 'failed' || job.status === 'cancelled') void finish(job.status)
    })

    events.onerror = async () => {
      if (settled) return
      disconnectCount += 1
      try {
        const job = await getPlanningJob(jobId)
        if (job.status === 'completed' && job.data) {
          settled = true
          events.close()
          resolve(job.data)
        } else if (job.status === 'cancelled') {
          settled=true;events.close();reject(Object.assign(new Error('任务已取消'),{name:'JobCancelled'}))
        } else if (job.status === 'failed') {
          settled = true
          events.close()
          reject(new Error(job.error || job.message || '规划失败'))
        } else if (disconnectCount >= 3) {
          settled = true
          events.close()
          reject(new Error('进度连接多次中断，任务可能仍在后台执行，请恢复连接查看状态。'))
        } else {
          // EventSource 会按服务端 retry 指令自动重连，并携带 Last-Event-ID 续传。
          return
        }
      } catch (error) {
        if (disconnectCount >= 3) {
          settled = true
          events.close()
          reject(error)
        }
      }
    }
  }) as Promise<TripPlan> & { cancel: () => void }

  // 组件卸载时调用：关连接、置终态，防止后台连接泄漏与迟到回调（幽灵导航）
  promise.cancel = () => {
    if (settled) return
    settled = true
    events.close()
    rejectFn(new DOMException('页面已离开，任务监听已取消', 'AbortError'))
  }
  return promise
}

// 恢复监听一个已存在的任务（页面刷新后接续进度/等待确认/完成事件），
// SSE 自动携带 Last-Event-ID 续传，不重算后端任何步骤
export function waitForExistingJob(
  jobId: string,
  onProgress: (event: PlanningProgressEvent) => void,
  onWaitingInput?: (jobId: string, payload: WaitingInputPayload) => void,
  onSnapshot?: (job: PlanningJobResponse) => void
): Promise<TripPlan> & { cancel: () => void } {
  return waitForPlanningJob(jobId, onProgress, onWaitingInput, onSnapshot)
}

export function generateTripPlanWithProgress(
  formData: TripFormData,
  onProgress: (event: PlanningProgressEvent) => void,
  onWaitingInput?: (jobId: string, payload: WaitingInputPayload) => void,
  onJobCreated?: (jobId: string) => void,
  onSnapshot?: (job: PlanningJobResponse) => void
): Promise<TripPlan> & { cancel: () => void } {
  // 任务 ID 创建后才建立 SSE 监听；cancel 需穿透到最终连接
  let cancelInner: (() => void) | null = null
  const promise = createPlanningJob(formData)
    .then((job) => {
      onJobCreated?.(job.job_id)  // 供前端记录 active_job，页面刷新后可恢复监听
      onSnapshot?.(job)
      const waiter = waitForPlanningJob(job.job_id, onProgress, onWaitingInput, onSnapshot)
      cancelInner = waiter.cancel
      return waiter
    })
  const wrapped = promise as Promise<TripPlan> & { cancel: () => void }
  wrapped.cancel = () => cancelInner?.()
  return wrapped
}

export function reviseTripWithProgress(
  request: TripRevisionRequest,
  onProgress: (event: PlanningProgressEvent) => void,
  onWaitingInput?: (jobId: string, payload: WaitingInputPayload) => void,
  onJobCreated?: (jobId:string) => void
): Promise<TripPlan> & { cancel: () => void } {
  let cancelInner: (() => void) | null = null
  const promise = createRevisionJob(request)
    .then((job) => {
      onJobCreated?.(job.job_id)
      const waiter = waitForPlanningJob(job.job_id, onProgress, onWaitingInput)
      cancelInner = waiter.cancel
      return waiter
    })
  const wrapped = promise as Promise<TripPlan> & { cancel: () => void }
  wrapped.cancel = () => cancelInner?.()
  return wrapped
}

export async function createSavedTrip(request: TripFormData, plan: TripPlan): Promise<SavedTripDetail> {
  const response = await apiClient.post<SavedTripDetail>('/api/library/trips', { request, plan })
  return response.data
}

export async function listSavedTrips(): Promise<SavedTripSummary[]> {
  const response = await apiClient.get<SavedTripSummary[]>('/api/library/trips')
  return response.data
}

// 行程生命周期（4b）：拍板落地 / 成行回访。蒸馏在服务端后台触发，前端只管拍板。
export async function commitSavedTrip(tripId: string): Promise<SavedTripDetail> {
  const response = await apiClient.post<SavedTripDetail>(`/api/library/trips/${tripId}/commit`)
  return response.data
}

export async function tripFeedback(tripId: string, went: boolean, note = ''): Promise<SavedTripDetail> {
  const response = await apiClient.post<SavedTripDetail>(`/api/library/trips/${tripId}/feedback`, { went, note })
  return response.data
}

// 分层长期记忆（4c 透明度 API）
export async function listMemoryLayers(): Promise<MemoryLayersResponse> {
  const response = await apiClient.get<MemoryLayersResponse>('/api/library/memories/layers')
  return response.data
}

export async function deleteMemoryLayer(entryId: string): Promise<void> {
  await apiClient.delete(`/api/library/memories/layers/${entryId}`)
}

// 旅行手账（2.4）：相册 / 便签 / 花销
export async function listTripPhotos(tripId: string): Promise<TripPhoto[]> {
  const response = await apiClient.get<TripPhoto[]>(`/api/library/trips/${tripId}/photos`)
  return response.data
}

export async function uploadTripPhoto(tripId: string, file: File): Promise<TripPhoto> {
  const form = new FormData()
  form.append('file', file)
  const response = await apiClient.post<TripPhoto>(`/api/library/trips/${tripId}/photos`, form, {
    headers: { 'Content-Type': 'multipart/form-data' }
  })
  return response.data
}

export async function deleteTripPhoto(tripId: string, photoId: string): Promise<void> {
  await apiClient.delete(`/api/library/trips/${tripId}/photos/${photoId}`)
}

export async function listTripNotes(tripId: string): Promise<TripNote[]> {
  const response = await apiClient.get<TripNote[]>(`/api/library/trips/${tripId}/notes`)
  return response.data
}

export async function addTripNote(tripId: string, content: string): Promise<TripNote> {
  const response = await apiClient.post<TripNote>(`/api/library/trips/${tripId}/notes`, { content })
  return response.data
}

export async function updateTripNote(tripId: string, noteId: string, content: string): Promise<TripNote> {
  const response = await apiClient.patch<TripNote>(`/api/library/trips/${tripId}/notes/${noteId}`, { content })
  return response.data
}

export async function deleteTripNote(tripId: string, noteId: string): Promise<void> {
  await apiClient.delete(`/api/library/trips/${tripId}/notes/${noteId}`)
}

export async function listTripExpenses(tripId: string): Promise<TripExpenseSummary> {
  const response = await apiClient.get<TripExpenseSummary>(`/api/library/trips/${tripId}/expenses`)
  return response.data
}

export async function addTripExpense(
  tripId: string,
  payload: { amount: number; category: ExpenseCategory; note: string; spent_at?: number }
): Promise<TripExpense> {
  const response = await apiClient.post<TripExpense>(`/api/library/trips/${tripId}/expenses`, payload)
  return response.data
}

export async function deleteTripExpense(tripId: string, expenseId: string): Promise<void> {
  await apiClient.delete(`/api/library/trips/${tripId}/expenses/${expenseId}`)
}

// 广场（2.5 一期）：实时引用式分享
export async function createPlazaPost(tripId: string, hideBudget: boolean): Promise<PlazaPostSummary> {
  const response = await apiClient.post<PlazaPostSummary>('/api/plaza/posts', { trip_id: tripId, hide_budget: hideBudget })
  return response.data
}

export async function getTripPlazaPost(tripId: string): Promise<PlazaPostSummary | null> {
  const response = await apiClient.get<PlazaPostSummary | null>(`/api/plaza/trips/${tripId}/post`)
  return response.data
}

// 分享者给某个景点写一句话（可选）；传空字符串即删除
export async function setPlazaNote(postId: string, attraction: string, text: string): Promise<Record<string, string>> {
  const response = await apiClient.put<{ notes: Record<string, string> }>(`/api/plaza/posts/${postId}/notes`, { attraction, text })
  return response.data.notes
}

export async function deletePlazaPost(postId: string): Promise<void> {
  await apiClient.delete(`/api/plaza/posts/${postId}`)
}

// 广场列表（公开，匿名可浏览）
export async function listPlazaPosts(sort: 'latest' | 'heat' = 'latest', offset = 0, limit = 12): Promise<PlazaFeedResponse> {
  const response = await apiClient.get<PlazaFeedResponse>('/api/plaza/posts', { params: { sort, offset, limit } })
  return response.data
}

// 广场互动：点赞/收藏是切换语义，复制生成自己的行程
export async function togglePlazaLike(postId: string): Promise<{ active: boolean; count: number }> {
  const response = await apiClient.post<{ active: boolean; count: number }>(`/api/plaza/posts/${postId}/like`)
  return response.data
}

export async function togglePlazaFavorite(postId: string): Promise<{ active: boolean; count: number }> {
  const response = await apiClient.post<{ active: boolean; count: number }>(`/api/plaza/posts/${postId}/favorite`)
  return response.data
}

// 我的收藏（只读引用）：收藏的帖子随作者更新而更新
export async function listFavoritePosts(offset = 0, limit = 12): Promise<PlazaFeedResponse> {
  const response = await apiClient.get<PlazaFeedResponse>('/api/plaza/favorites', { params: { offset, limit } })
  return response.data
}

export async function getPlazaPost(slug: string): Promise<PlazaPostDetail> {
  const response = await apiClient.get<PlazaPostDetail>(`/api/plaza/posts/${slug}`)
  return response.data
}

export async function getSavedTrip(tripId: string): Promise<SavedTripDetail> {
  const response = await apiClient.get<SavedTripDetail>(`/api/library/trips/${tripId}`)
  return response.data
}

export async function refreshTripAdvisories(tripId: string): Promise<{ trip: SavedTripDetail; checked: number; partial: number; skipped: number }> {
  return (await apiClient.post(`/api/library/trips/${tripId}/refresh-advisories`)).data
}

export async function saveTripVersion(
  tripId: string,
  plan: TripPlan,
  changeNote: string,
  baseVersion: number
): Promise<SavedTripDetail> {
  const response = await apiClient.post<SavedTripDetail>(`/api/library/trips/${tripId}/versions`, {
    plan,
    change_note: changeNote,
    base_version: baseVersion
  })
  return response.data
}

export async function restoreTripVersion(tripId: string, version: number, baseVersion: number): Promise<SavedTripDetail> {
  const response = await apiClient.post<SavedTripDetail>(`/api/library/trips/${tripId}/versions/${version}/restore`, null, { params: { base_version: baseVersion } })
  return response.data
}

export interface TripAssistantAnswer {
  conversation_summary?: import('./conversations').ConversationSummary | null
  answer: string
  evidence: { path: string; value: string }[]
  tool_evidence?: { tool: string; arguments: Record<string, unknown>; ok: boolean; result: string }[]
  uncertainties: string[]
  proposed_instruction: string | null
  can_apply: boolean
  base_version: number
}

export async function askSavedTrip(tripId: string, baseVersion: number, messages: PlannerChatMessage[], conversationId?: string): Promise<TripAssistantAnswer> {
  return (await apiClient.post(`/api/library/trips/${tripId}/assistant/messages`, { base_version: baseVersion, messages, conversation_id: conversationId })).data
}

export async function createAssistantRevision(tripId: string, baseVersion: number, instruction: string): Promise<PlanningJobResponse> {
  return submitTask(`/api/library/trips/${tripId}/assistant/revision-jobs`, { base_version: baseVersion, instruction })
}

export async function deleteSavedTrip(tripId: string): Promise<void> {
  await apiClient.delete(`/api/library/trips/${tripId}`)
}

export async function getUserPreferences(): Promise<UserPreferences> {
  const response = await apiClient.get<UserPreferences>('/api/library/preferences')
  return response.data
}

export async function saveUserPreferences(preferences: UserPreferences): Promise<UserPreferences> {
  const response = await apiClient.put<UserPreferences>('/api/library/preferences', preferences)
  return response.data
}

export async function getTripProgress(tripId: string): Promise<TripProgressResponse> {
  const response = await apiClient.get<TripProgressResponse>(`/api/library/trips/${tripId}/progress`)
  return response.data
}

export async function updateTripProgress(
  tripId: string,
  itemKey: string,
  completed: boolean,
  baseVersion: number,
  expectedRevision: string | null
): Promise<TripProgressResponse> {
  const response = await apiClient.put<TripProgressResponse>(
    `/api/library/trips/${tripId}/progress/${encodeURIComponent(itemKey)}`,
    { completed, base_version: baseVersion, expected_revision: expectedRevision }
  )
  return response.data
}

// ---------------------------------------------------------------------------
// 攻略导入（提交后同步解析，单篇一般 1 分钟内；超时给足 5 分钟）
// ---------------------------------------------------------------------------

export async function parseGuideSource(payload: GuideSourcePayload): Promise<GuideSourceRecord> {
  try {
    const response = await apiClient.post<GuideSourceRecord>('/api/guide-sources', payload)
    return response.data
  } catch (error: any) {
    console.error('攻略解析失败:', error)
    throw new Error(error.response?.data?.detail || error.message || '攻略解析失败')
  }
}

export async function listGuideSources(): Promise<GuideSourceRecord[]> {
  const response = await apiClient.get<GuideSourceRecord[]>('/api/guide-sources')
  return response.data
}

export async function retryGuideSource(sourceId: string): Promise<GuideSourceRecord> {
  const response = await apiClient.post<GuideSourceRecord>(`/api/guide-sources/${sourceId}/retry`)
  return response.data
}

// 删除攻略及其候选与事实
export async function deleteGuideSource(sourceId: string): Promise<void> {
  await apiClient.delete(`/api/guide-sources/${sourceId}`)
}

// 候选四档选择回写服务端（user_choice 跨设备一致）
export async function updateCandidateChoices(
  sourceId: string,
  choices: Record<string, string>
): Promise<void> {
  await apiClient.patch(`/api/guide-sources/${sourceId}/candidates/choices`, { choices })
}

// 跨来源聚合候选池（候选云端化）：后端已按 poi_id 合并去重
export async function fetchGuideCandidates(city?: string): Promise<CandidatePlace[]> {
  const response = await apiClient.get<CandidatePlace[]>('/api/guide-sources/candidates', {
    params: city ? { city } : undefined
  })
  return response.data
}

export default apiClient
