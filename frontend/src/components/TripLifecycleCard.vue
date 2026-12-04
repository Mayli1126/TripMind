<template>
  <!-- 行程生命周期卡（4b）：拍板落地 + 成行回访。蒸馏在服务端触发，这里只负责拍板。 -->
  <section v-if="visible" class="lifecycle-card" :class="tone">
    <div class="lc-body">
      <template v-if="phase === 'commit'">
        <span class="lc-icon">📍</span>
        <div class="lc-text">
          <strong>这趟定下来了？</strong>
          <small>拍板后系统会记住这趟旅行反映的偏好，下次规划更懂你。</small>
        </div>
        <button class="lc-btn primary" :disabled="busy" @click="commit">已定下，按这个出发</button>
      </template>
      <template v-else-if="phase === 'feedback'">
        <span class="lc-icon">🎒</span>
        <div class="lc-text">
          <strong>这趟成行了吗？</strong>
          <small>告诉我实际出行情况，才会把这次经历记进长期记忆；没去就不记。</small>
        </div>
        <div class="lc-actions">
          <button class="lc-btn primary" :disabled="busy" @click="feedback(true)">成行了</button>
          <button class="lc-btn" :disabled="busy" @click="feedback(false)">没去 / 取消</button>
        </div>
      </template>
      <template v-else-if="phase === 'note'">
        <span class="lc-icon">✍️</span>
        <div class="lc-text">
          <strong>有什么想让我记住的？</strong>
          <small>一句话即可（可选）。行程中的打卡记录会一并纳入情景记忆。</small>
        </div>
        <div class="lc-actions">
          <input v-model="note" class="lc-input" maxlength="200" placeholder="例：海鲜很赞，但行程有点赶" @keyup.enter="submitFeedback(true)" />
          <button class="lc-btn primary" :disabled="busy" @click="submitFeedback(true)">记住这趟</button>
        </div>
      </template>
    </div>
    <div v-if="statusText" class="lc-status">{{ statusText }}</div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { message } from 'ant-design-vue'
import { commitSavedTrip, tripFeedback } from '@/services/api'
import type { SavedTripDetail } from '@/types'

const props = defineProps<{ trip: SavedTripDetail }>()
const emit = defineEmits<{ (e: 'changed', detail: SavedTripDetail): void }>()

const busy = ref(false)
const statusText = ref('')
const note = ref('')
const localStatus = ref(props.trip.trip_status || 'planned')

const overridePhase = ref<'note' | null>(null)
const phase = computed<'commit' | 'feedback' | 'note' | 'done'>(() => {
  const status = localStatus.value
  if (status === 'completed' || status === 'cancelled') return overridePhase.value || 'done'
  const today = new Date().toISOString().slice(0, 10)
  if (today > props.trip.end_date) return 'feedback' // 行程日期已过 → 回访
  return status === 'planned' ? 'commit' : 'note'
})
const visible = computed(() => phase.value !== 'done')
const tone = computed(() => (phase.value === 'commit' ? 'planned' : phase.value === 'feedback' ? 'past' : 'note'))

const commit = async () => {
  busy.value = true
  try {
    const detail = await commitSavedTrip(props.trip.id)
    localStatus.value = detail.trip_status || 'committed'
    statusText.value = '已标记落地。这次规划反映的偏好会在后台沉淀。'
    message.success('已拍板，行程进入出行准备阶段')
    emit('changed', detail)
  } catch (error: any) {
    message.error(error.response?.data?.detail || error.message || '操作失败')
  } finally {
    busy.value = false
  }
}

const feedback = (went: boolean) => {
  busy.value = true
  try {
    void tripFeedback(props.trip.id, went, went ? '' : '').then(() => {
      if (went) {
        localStatus.value = 'completed'
        overridePhase.value = 'note' // 成行 → 追加一句话备注（可选）
        statusText.value = '已确认成行。'
      } else {
        localStatus.value = 'cancelled'
        statusText.value = '已标记取消，这次的经历不会进入长期记忆。'
        message.success('已记录')
      }
      busy.value = false
    })
  } catch (error: any) {
    busy.value = false
    message.error(error.message || '操作失败')
  }
}

const submitFeedback = async (went: boolean) => {
  busy.value = true
  try {
    await tripFeedback(props.trip.id, went, note.value)
    statusText.value = '已记住这趟。经历沉淀在「我的记忆」里，随时可查看或清除。'
    message.success('已沉淀为长期记忆')
  } catch (error: any) {
    message.error(error.response?.data?.detail || error.message || '操作失败')
  } finally {
    busy.value = false
  }
}
</script>

<style scoped>
.lifecycle-card { max-width: 1236px; margin: 18px auto 0; padding: 0 28px; }
.lc-body { display: flex; align-items: center; gap: 16px; padding: 16px 20px; border: 1px solid #ffe0d6; border-radius: 14px; background: linear-gradient(135deg, #fff7f4, #fffdf9); }
.lifecycle-card.planned .lc-body { border-color: #d9e9f7; background: linear-gradient(135deg, #f4f9ff, #fbfdff); }
.lifecycle-card.note .lc-body { border-color: #d6f0e2; background: linear-gradient(135deg, #f2fbf6, #fbfffd); }
.lc-icon { font-size: 26px; }
.lc-text { flex: 1; min-width: 0; }
.lc-text strong { display: block; color: #14213d; font-size: 15px; }
.lc-text small { color: #7b8799; font-size: 12px; line-height: 1.6; }
.lc-actions { display: flex; align-items: center; gap: 10px; flex-shrink: 0; }
.lc-btn { border: 1px solid #d8e0ea; border-radius: 9px; padding: 9px 14px; background: white; color: #344258; font-weight: 700; font-size: 13px; cursor: pointer; }
.lc-btn.primary { border-color: transparent; background: #ff6b4a; color: white; box-shadow: 0 4px 12px rgba(255, 107, 74, .3); }
.lc-btn:disabled { opacity: .55; cursor: default; }
.lc-input { width: 260px; border: 1px solid #cad8df; border-radius: 8px; padding: 9px 12px; font: inherit; font-size: 13px; }
.lc-status { padding: 8px 4px 0; color: #28656a; font-size: 12px; }
@media (max-width: 720px) {
  .lifecycle-card { padding: 0 16px; }
  .lc-body { flex-direction: column; align-items: flex-start; }
  .lc-input { width: 100%; }
  .lc-actions { width: 100%; }
}
</style>
