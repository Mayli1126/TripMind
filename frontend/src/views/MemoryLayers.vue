<template>
  <div class="memories-page">
    <section class="memories-hero">
      <div>
        <span class="eyebrow">LONG-TERM MEMORY</span>
        <h1>我的记忆</h1>
        <p>系统从你拍板的旅行中沉淀的长期印象。语义强信号可单独入选；这些只是给规划模型看的参考——判断权永远在你。</p>
      </div>
    </section>

    <section class="memories-content">
      <div class="memory-rule">
        记忆只存"你说过什么"，不存"你是什么人"；每条都带原话依据。与你的显式偏好冲突时，显式偏好永远优先。
      </div>

      <div v-if="loading" class="state-card"><a-spin /><span>正在整理你的记忆…</span></div>
      <div v-else-if="isEmpty" class="empty-card">
        <div class="empty-mark">✦</div>
        <h2>还没有长期记忆</h2>
        <p>行程拍板落地、成行确认之后，系统会在这里沉淀跨次规划会用到的印象。</p>
      </div>

      <template v-else>
        <article v-for="(group, layer) in groups" :key="layer" class="layer-section">
          <h2>{{ layerMeta[layer].title }}<span>{{ layerMeta[layer].hint }}</span></h2>
          <p v-if="!group.length" class="empty">暂无{{ layerMeta[layer].title.slice(0, 2) }}类记忆。</p>
          <div v-for="entry in group" :key="entry.id" class="entry-card" :class="{ expired: expired(entry) }">
            <div class="entry-main">
              <div class="entry-content">{{ entry.content }}</div>
              <div class="entry-meta">
                <span v-if="entry.city" class="meta-city">📍 {{ entry.city }}</span>
                <span class="meta-conf">置信 {{ Math.round(entry.confidence * 100) }}%</span>
                <span v-if="entry.evidence" class="meta-evidence" :title="entry.evidence">依据：{{ entry.evidence }}</span>
                <span v-if="expired(entry)" class="meta-expired">已过期</span>
              </div>
            </div>
            <button class="entry-delete" :disabled="busyId === entry.id" @click="removeEntry(entry)">清除</button>
          </div>
        </article>
      </template>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Spin as ASpin, message } from 'ant-design-vue'
import { deleteMemoryLayer, listMemoryLayers } from '@/services/api'
import type { MemoryLayerEntry, MemoryLayersResponse } from '@/types'

const loading = ref(true)
const busyId = ref('')
const groups = ref<MemoryLayersResponse>({ semantic: [], episodic: [], procedural: [] })

const layerMeta = {
  semantic: { title: '偏好印象', hint: '从你拍板的规划与修改语言中沉淀（曾表示过的倾向）' },
  episodic: { title: '旅行经历', hint: '你确认成行的行程事实（90 天时效）' },
  procedural: { title: '编辑倾向', hint: '多次同类修订行为升格的模式（单次不计）' }
} as const

const isEmpty = computed(() => Object.values(groups.value).every(group => !group.length))

const expired = (entry: MemoryLayerEntry) =>
  entry.expires_at !== null && entry.expires_at <= Date.now() / 1000

onMounted(async () => {
  try {
    groups.value = await listMemoryLayers()
  } catch (error: any) {
    message.error(error.message || '暂时无法读取记忆')
  } finally {
    loading.value = false
  }
})

const removeEntry = async (entry: MemoryLayerEntry) => {
  busyId.value = entry.id
  try {
    await deleteMemoryLayer(entry.id)
    groups.value = {
      ...groups.value,
      [entry.layer]: groups.value[entry.layer].filter(item => item.id !== entry.id)
    }
    message.success('已清除这条记忆')
  } catch (error: any) {
    message.error(error.message || '清除失败')
  } finally {
    busyId.value = ''
  }
}
</script>

<style scoped>
.memories-page { min-height: calc(100vh - 166px); background: #f6f8fb; }
.memories-hero { min-height: 240px; padding: 56px max(28px, calc((100vw - 1180px) / 2)); display: flex; align-items: end; color: white; background: radial-gradient(circle at 78% 24%, rgba(126, 180, 255, .3), transparent 30%), #14213d; }
.eyebrow { color: #9fc3ff; font-size: 11px; font-weight: 900; letter-spacing: 2px; }
h1 { margin: 10px 0 8px; font-size: clamp(34px, 4.6vw, 50px); letter-spacing: -2px; }
.memories-hero p { max-width: 640px; margin: 0; color: #aeb9ca; line-height: 1.8; }
.memories-content { max-width: 900px; margin: 0 auto; padding: 40px 28px 80px; }
.memory-rule { margin-bottom: 24px; border-left: 3px solid #2f6f8f; padding: 10px 16px; background: #eef6f9; color: #2c5566; font-size: 13px; line-height: 1.7; border-radius: 0 10px 10px 0; }
.state-card, .empty-card { min-height: 280px; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 14px; border: 1px dashed #ccd5e0; border-radius: 20px; color: #7b8799; background: white; text-align: center; }
.empty-mark { width: 60px; height: 60px; display: grid; place-items: center; border-radius: 16px; color: white; background: #14213d; font-size: 30px; }
.empty-card h2 { margin: 5px 0 -6px; color: #14213d; }
.empty-card p { margin: 0; }
.layer-section { margin-top: 34px; }
.layer-section h2 { display: flex; align-items: baseline; gap: 10px; margin: 0 0 14px; color: #14213d; font-size: 19px; }
.layer-section h2 span { color: #7b8799; font-size: 12px; font-weight: 400; }
.empty { color: #98a2b1; font-size: 13px; padding: 10px 0 4px; }
.entry-card { display: flex; align-items: center; gap: 18px; justify-content: space-between; padding: 16px 18px; margin-bottom: 10px; border: 1px solid #e3e9f0; border-radius: 14px; background: white; box-shadow: 0 6px 18px rgba(30, 47, 72, .05); }
.entry-card.expired { opacity: .55; }
.entry-main { min-width: 0; }
.entry-content { color: #1c2b3a; font-size: 15px; line-height: 1.6; overflow-wrap: anywhere; }
.entry-meta { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 7px; color: #8792a3; font-size: 12px; }
.meta-city { color: #2f6f8f; }
.meta-evidence { max-width: 420px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.meta-expired { color: #b0654a; font-weight: 700; }
.entry-delete { flex-shrink: 0; border: 1px solid #ecd7d7; border-radius: 8px; padding: 8px 14px; background: transparent; color: #a05050; font-size: 13px; cursor: pointer; }
.entry-delete:hover { background: #fdf1f1; }
.entry-delete:disabled { opacity: .5; cursor: default; }
@media (max-width: 640px) {
  .memories-hero { min-height: 220px; padding-block: 40px; }
  .memories-content { padding-inline: 16px; }
  .entry-card { flex-direction: column; align-items: stretch; }
  .entry-delete { align-self: flex-end; }
}
</style>
