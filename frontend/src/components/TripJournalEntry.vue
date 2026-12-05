<template>
  <!-- 旅行手账入口卡（2.4）：落地后的主功能，状态即入口——一眼看到手账里有什么 -->
  <section class="journal-entry" aria-label="旅行手账">
    <div class="entry-paper">
      <div class="entry-lead">
        <span class="entry-icon">📔</span>
        <div>
          <h2>旅行手账 <em>Journal</em></h2>
          <p>{{ hasContent ? '相册、便签、账本——这趟旅行的样子都在这里' : '照片、便签、花销，都记在这里' }}</p>
        </div>
      </div>
      <div class="entry-stats">
        <button class="stat-chip photos" @click="open('photos')">
          <span class="chip-icon">🖼️</span>
          <b>{{ counts.photos }}</b>
          <small>张照片</small>
        </button>
        <button class="stat-chip notes" @click="open('notes')">
          <span class="chip-icon">🗒️</span>
          <b>{{ counts.notes }}</b>
          <small>张便签</small>
        </button>
        <button class="stat-chip expenses" @click="open('expenses')">
          <span class="chip-icon">🧾</span>
          <b>{{ counts.total ? `¥${counts.total.toLocaleString()}` : '0' }}</b>
          <small>已记账</small>
        </button>
      </div>
      <button class="entry-open" @click="open('photos')">
        {{ hasContent ? '打开手账' : '开始记录' }} <span>→</span>
      </button>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive } from 'vue'
import { useRouter } from 'vue-router'
import { listTripExpenses, listTripNotes, listTripPhotos } from '@/services/api'
import type { SavedTripDetail } from '@/types'

const props = defineProps<{ trip: SavedTripDetail }>()
const router = useRouter()

const counts = reactive({ photos: 0, notes: 0, total: 0 })
const hasContent = computed(() => counts.photos > 0 || counts.notes > 0 || counts.total > 0)

const open = (tab: 'photos' | 'notes' | 'expenses') => {
  router.push({ path: `/trips/${props.trip.id}/memory`, query: { tab } })
}

onMounted(async () => {
  // 统计只是入口的"存在感"，失败静默（页面不因手账数据不可用而报错）
  try {
    const [photos, notes, expenses] = await Promise.all([
      listTripPhotos(props.trip.id),
      listTripNotes(props.trip.id),
      listTripExpenses(props.trip.id)
    ])
    counts.photos = photos.length
    counts.notes = notes.length
    counts.total = expenses.total
  } catch {
    /* 静默 */
  }
})
</script>

<style scoped>
.journal-entry { max-width: 1236px; margin: 14px auto 0; padding: 0 28px; }
.entry-paper {
  display: flex; align-items: center; gap: 22px;
  padding: 18px 22px; border: 1px solid #ece4d3; border-radius: 16px;
  background-color: #fdfaf2;
  background-image: radial-gradient(#ece4d3 1px, transparent 1px);
  background-size: 18px 18px;
  box-shadow: 0 12px 28px rgba(120, 100, 60, .08);
}
.entry-lead { display: flex; align-items: center; gap: 14px; flex: 1; min-width: 0; }
.entry-icon { font-size: 26px; width: 48px; height: 48px; display: grid; place-items: center; border-radius: 14px; background: #fff3c4; box-shadow: inset 0 0 0 1px #f0e3b4; }
.entry-lead h2 { margin: 0; font-size: 17px; color: #2b2b2b; display: flex; align-items: baseline; gap: 8px; }
.entry-lead h2 em { font-family: "Segoe Script", "Bradley Hand", "Comic Sans MS", cursive; font-style: italic; font-size: 18px; color: #b7ac93; }
.entry-lead p { margin: 3px 0 0; font-size: 12px; color: #8a8373; }
.entry-stats { display: flex; gap: 8px; flex-shrink: 0; }
.stat-chip {
  display: flex; align-items: baseline; gap: 6px; padding: 9px 13px;
  border: 1px solid #ece4d3; border-radius: 12px; background: #fff; cursor: pointer;
  color: #6b6353; transition: transform .15s ease, box-shadow .15s ease, border-color .15s ease;
}
.stat-chip:hover { transform: translateY(-1px); border-color: #d8cfb8; box-shadow: 0 6px 14px rgba(120, 100, 60, .12); }
.stat-chip .chip-icon { font-size: 14px; }
.stat-chip b { font-size: 15px; color: #2b2b2b; }
.stat-chip small { font-size: 11px; color: #a89e87; }
.entry-open {
  flex-shrink: 0; border: 0; border-radius: 999px; padding: 12px 20px;
  background: #171717; color: #fff; font-weight: 800; font-size: 13px; cursor: pointer;
  box-shadow: 0 8px 18px rgba(23, 23, 23, .22); transition: transform .15s ease;
}
.entry-open:hover { transform: translateY(-1px); }
.entry-open span { margin-left: 4px; }
@media (max-width: 860px) {
  .journal-entry { padding: 0 16px; }
  .entry-paper { flex-direction: column; align-items: stretch; gap: 14px; }
  .entry-stats { justify-content: space-between; }
  .stat-chip { flex: 1; justify-content: center; }
  .entry-open { width: 100%; padding: 13px; }
}
</style>
