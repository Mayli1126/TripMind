<template>
  <div class="journal-page">
    <!-- 顶部：行程信息 -->
    <header class="journal-head">
      <div class="head-info">
        <button class="back-btn" aria-label="返回行程" @click="goBack">←</button>
        <div>
          <h1>{{ trip?.city || '旅行手账' }}</h1>
          <p class="sub">{{ trip ? `${trip.start_date} — ${trip.end_date} · ${trip.days} 天` : '加载中…' }}</p>
        </div>
      </div>
      <span class="script-accent">Travel Journal</span>
    </header>

    <div class="journal-body">
      <!-- 左侧工具栏 -->
      <aside class="tool-rail">
        <button v-for="tool in tools" :key="tool.id" class="tool-btn" :class="{ active: tab === tool.id }" :style="{ '--tool-color': tool.color }" @click="tab = tool.id">
          <span class="tool-icon">{{ tool.icon }}</span>
          <span class="tool-label">{{ tool.label }}</span>
        </button>
      </aside>

      <main class="journal-main">
        <!-- 相册 -->
        <section v-if="tab === 'photos'" class="panel">
          <div class="panel-head">
            <h2><em>Photo</em> 照片空间</h2>
            <label class="pill-btn upload-btn">
              上传图片
              <input type="file" accept="image/jpeg,image/png,image/webp" multiple hidden @change="onUpload" />
            </label>
          </div>
          <div v-if="!photos.length" class="empty-hint">
            <div class="empty-art">🖼️</div>
            <p>旅行中的风景、美食、笑脸——想放什么就放什么</p>
          </div>
          <div v-else class="polaroid-grid">
            <figure v-for="(photo, index) in photos" :key="photo.id" class="polaroid" :class="`tilt-${index % 4}`">
              <button class="polaroid-del" aria-label="删除照片" @click.stop="removePhoto(photo)">×</button>
              <img :src="photo.url" :alt="`照片 ${index + 1}`" loading="lazy" @click="lightbox = photo.url" />
              <figcaption>{{ formatDate(photo.created_at) }}</figcaption>
            </figure>
            <label class="polaroid polaroid-add">
              <input type="file" accept="image/jpeg,image/png,image/webp" multiple hidden @change="onUpload" />
              <span>＋<br />上传</span>
            </label>
          </div>
        </section>

        <!-- 便签墙 -->
        <section v-if="tab === 'notes'" class="panel">
          <div class="panel-head">
            <h2><em>Note</em> 便签</h2>
            <button class="pill-btn" @click="openNoteEditor()">＋ 贴一张新便签</button>
          </div>
          <div class="note-wall">
            <article v-for="(note, index) in notes" :key="note.id" class="sticky" :class="`tilt-${index % 3}`">
              <pre class="sticky-text">{{ note.content }}</pre>
              <footer>
                <time>{{ formatDate(note.created_at) }}</time>
                <span class="sticky-actions">
                  <button aria-label="编辑便签" @click="openNoteEditor(note)">✎</button>
                  <button aria-label="删除便签" @click="removeNote(note)">×</button>
                </span>
              </footer>
            </article>
            <button class="sticky sticky-add" @click="openNoteEditor()">＋<br /><small>新便签</small></button>
          </div>
        </section>

        <!-- 账本 -->
        <section v-if="tab === 'expenses'" class="panel expense-panel">
          <div class="panel-head">
            <h2><em>Expenses</em> 旅行账本</h2>
          </div>
          <div class="money-card">
            <span class="money-label">我的花费</span>
            <strong class="money-total">¥{{ total.toLocaleString() }}</strong>
            <div v-if="summary?.budget_total" class="money-compare">
              计划预算 ¥{{ summary.budget_total.toLocaleString() }}
              <b v-if="budgetDelta" :class="budgetOver ? 'over' : 'under'">{{ budgetDelta }}</b>
            </div>
          </div>

          <div v-if="!expenseItems.length" class="empty-hint">
            <div class="empty-art">✈️</div>
            <h3>快来记录你的第一笔消费吧</h3>
            <p>每一笔都会自动汇总，和计划预算实时对比</p>
            <button class="pill-btn primary" @click="openExpense()">＋ 记一笔</button>
          </div>
          <template v-else>
            <div class="expense-list">
              <div v-for="item in expenseItems" :key="item.id" class="expense-row">
                <span class="cat-chip" :style="{ '--cat-color': categoryColor(item.category) }">{{ categoryIcon(item.category) }} {{ item.category }}</span>
                <div class="expense-mid">
                  <span class="expense-note">{{ item.note || '—' }}</span>
                  <time>{{ formatDate(item.spent_at) }}</time>
                </div>
                <strong class="expense-amount">¥{{ item.amount.toLocaleString() }}</strong>
                <button class="row-del" aria-label="删除记录" @click="removeExpense(item)">×</button>
              </div>
              <button class="add-row" @click="openExpense()">＋ 记一笔</button>
            </div>
            <div class="cat-summary">
              <div v-for="category in categories" :key="category" class="cat-sum" :class="{ zero: !byCategory[category] }">
                <span>{{ categoryIcon(category) }} {{ category }}</span>
                <b>¥{{ (byCategory[category] || 0).toLocaleString() }}</b>
              </div>
            </div>
          </template>
        </section>
      </main>
    </div>

    <!-- 便签编辑弹层 -->
    <div v-if="noteEditor.open" class="modal-mask" @click.self="noteEditor.open = false">
      <div class="note-sheet">
        <div class="sheet-head">
          <em>Note</em><span>便签</span>
          <button class="check-btn" aria-label="保存便签" :disabled="noteBusy" @click="saveNote">✓</button>
        </div>
        <textarea v-model="noteEditor.content" class="note-input" maxlength="500" placeholder="想怎么写就怎么写…" />
        <span class="note-count">{{ noteEditor.content.length }}/500</span>
      </div>
    </div>

    <!-- 记一笔弹层 -->
    <div v-if="expenseEditor.open" class="modal-mask" @click.self="expenseEditor.open = false">
      <div class="expense-sheet">
        <div class="sheet-head">
          <button class="back-btn small" aria-label="关闭" @click="expenseEditor.open = false">←</button>
          <h3>记一笔</h3>
        </div>
        <div class="amount-box" :class="{ filled: expenseEditor.amount }">
          <span class="amount-currency">人民币 (CNY) ¥</span>
          <input v-model.number="expenseEditor.amount" type="number" min="1" step="1" inputmode="numeric" placeholder="0" />
        </div>
        <div class="field-row">
          <input v-model="expenseEditor.note" class="note-field" maxlength="100" placeholder="添加备注" />
          <label class="date-pill">
            {{ formatMonthDay(expenseEditor.spentAt) }}
            <input v-model="expenseEditor.spentAt" type="date" hidden />
          </label>
        </div>
        <div class="cat-grid">
          <button v-for="category in categories" :key="category" class="cat-pick" :class="{ picked: expenseEditor.category === category }" @click="expenseEditor.category = category">
            <span>{{ categoryIcon(category) }}</span>{{ category }}
          </button>
        </div>
        <button class="pill-btn primary full" :disabled="expenseBusy" @click="saveExpense">保存</button>
      </div>
    </div>

    <!-- 大图预览 -->
    <div v-if="lightbox" class="lightbox" @click="lightbox = ''">
      <img :src="lightbox" alt="照片大图" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { message } from 'ant-design-vue'
import {
  addTripExpense, addTripNote, deleteTripExpense, deleteTripNote, deleteTripPhoto,
  getSavedTrip, listTripExpenses, listTripNotes, listTripPhotos,
  updateTripNote, uploadTripPhoto
} from '@/services/api'
import type { ExpenseCategory, SavedTripDetail, TripExpense, TripNote, TripPhoto, TripExpenseSummary } from '@/types'

const route = useRoute()
const router = useRouter()
const tripId = String(route.params.id)

const trip = ref<SavedTripDetail | null>(null)
const initialTab = String(route.query.tab || '')
const tab = ref<'notes' | 'expenses' | 'photos'>(
  initialTab === 'notes' || initialTab === 'expenses' ? initialTab : 'photos'
)
const photos = ref<TripPhoto[]>([])
const notes = ref<TripNote[]>([])
const summary = ref<TripExpenseSummary | null>(null)
const lightbox = ref('')
const noteBusy = ref(false)
const expenseBusy = ref(false)

const tools = [
  { id: 'photos' as const, label: '相册', icon: '🖼️', color: '#EAD9B8' },
  { id: 'notes' as const, label: '便签', icon: '🗒️', color: '#FFE9A3' },
  { id: 'expenses' as const, label: '账本', icon: '🧾', color: '#CFE8F5' }
]
const categories: ExpenseCategory[] = ['餐饮', '交通', '住宿', '购物', '门票', '娱乐', '出行', '其他']

const expenseItems = computed<TripExpense[]>(() => summary.value?.items || [])
const total = computed(() => summary.value?.total || 0)
const byCategory = computed(() => summary.value?.by_category || {})

const ICONS: Record<ExpenseCategory, string> = { 餐饮: '🍜', 交通: '🚄', 住宿: '🏨', 购物: '🛍️', 门票: '🎫', 娱乐: '🎡', 出行: '🚕', 其他: '📎' }
const COLORS: Record<ExpenseCategory, string> = { 餐饮: '#2BB3B3', 交通: '#6C7CE8', 住宿: '#E8847C', 购物: '#E86CA8', 门票: '#E8B44C', 娱乐: '#9B6CE8', 出行: '#4DA3F5', 其他: '#8A8F98' }
const categoryIcon = (category: string) => ICONS[category as ExpenseCategory] || '📎'
const categoryColor = (category: string) => COLORS[category as ExpenseCategory] || '#8A8F98'

const todayISO = () => {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}
const formatDate = (epoch: number) => new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric' }).format(new Date(epoch * 1000))
const formatMonthDay = (iso: string) => iso.slice(5).replace('-', '.')
const budgetOver = computed(() => (summary.value?.diff ?? 0) > 0)
const budgetDelta = computed(() => {
  const diff = summary.value?.diff
  if (diff === null || diff === undefined) return ''
  return diff > 0 ? `超支 ¥${diff.toLocaleString()}` : `省下 ¥${Math.abs(diff).toLocaleString()}`
})

const noteEditor = reactive({ open: false, editingId: '', content: '' })
const expenseEditor = reactive({ open: false, amount: 0 as number | null, category: '餐饮' as ExpenseCategory, note: '', spentAt: todayISO() })

const goBack = () => router.push(`/trips/${tripId}`)

const loadAll = async () => {
  try {
    trip.value = await getSavedTrip(tripId)
    if (trip.value.trip_status === 'planned') {
      message.warning('先拍板落地这趟行程，再开始记录旅行手账')
      router.replace(`/trips/${tripId}`)
      return
    }
  } catch (error: any) {
    message.error(error.message || '行程不存在')
    router.replace('/trips')
    return
  }
  const [photoList, noteList, expenseData] = await Promise.all([
    listTripPhotos(tripId).catch(() => [] as TripPhoto[]),
    listTripNotes(tripId).catch(() => [] as TripNote[]),
    listTripExpenses(tripId).catch(() => null)
  ])
  photos.value = photoList
  notes.value = noteList
  summary.value = expenseData
}

onMounted(loadAll)

// ---- 相册 ----
const onUpload = async (event: Event) => {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files || [])
  input.value = ''
  for (const file of files) {
    if (file.size > 8 * 1024 * 1024) { message.error(`${file.name} 超过 8MB`); continue }
    try {
      photos.value = [await uploadTripPhoto(tripId, file), ...photos.value]
    } catch (error: any) {
      message.error(error.response?.data?.detail || '上传失败')
    }
  }
}
const removePhoto = async (photo: TripPhoto) => {
  try {
    await deleteTripPhoto(tripId, photo.id)
    photos.value = photos.value.filter(item => item.id !== photo.id)
  } catch (error: any) {
    message.error(error.response?.data?.detail || '删除失败')
  }
}

// ---- 便签 ----
const openNoteEditor = (note?: TripNote) => {
  noteEditor.open = true
  noteEditor.editingId = note?.id || ''
  noteEditor.content = note?.content || ''
}
const saveNote = async () => {
  const content = noteEditor.content.trim()
  if (!content) { message.warning('便签还是空的'); return }
  noteBusy.value = true
  try {
    if (noteEditor.editingId) {
      const updated = await updateTripNote(tripId, noteEditor.editingId, content)
      notes.value = notes.value.map(item => (item.id === updated.id ? updated : item))
    } else {
      notes.value = [await addTripNote(tripId, content), ...notes.value]
    }
    noteEditor.open = false
  } catch (error: any) {
    message.error(error.response?.data?.detail || '保存失败')
  } finally {
    noteBusy.value = false
  }
}
const removeNote = async (note: TripNote) => {
  try {
    await deleteTripNote(tripId, note.id)
    notes.value = notes.value.filter(item => item.id !== note.id)
  } catch (error: any) {
    message.error(error.response?.data?.detail || '删除失败')
  }
}

// ---- 账本 ----
const openExpense = () => {
  expenseEditor.open = true
  expenseEditor.amount = null
  expenseEditor.category = '餐饮'
  expenseEditor.note = ''
  expenseEditor.spentAt = todayISO()
}
const saveExpense = async () => {
  const amount = Math.round(Number(expenseEditor.amount || 0))
  if (amount <= 0) { message.warning('金额要大于 0'); return }
  expenseBusy.value = true
  try {
    await addTripExpense(tripId, {
      amount,
      category: expenseEditor.category,
      note: expenseEditor.note.trim(),
      spent_at: Math.floor(new Date(`${expenseEditor.spentAt}T12:00:00`).getTime() / 1000)
    })
    summary.value = await listTripExpenses(tripId)
    expenseEditor.open = false
  } catch (error: any) {
    message.error(error.response?.data?.detail || '保存失败')
  } finally {
    expenseBusy.value = false
  }
}
const removeExpense = async (item: TripExpense) => {
  try {
    await deleteTripExpense(tripId, item.id)
    summary.value = await listTripExpenses(tripId)
  } catch (error: any) {
    message.error(error.response?.data?.detail || '删除失败')
  }
}
</script>

<style scoped>
/* 手账气质：米色底 + 虚线网格、圆角卡片、黑色胶囊按钮、英文手写体点缀 */
.journal-page {
  min-height: calc(100vh - 166px);
  background-color: #f7f3ea;
  background-image: radial-gradient(#e3dccb 1px, transparent 1px);
  background-size: 22px 22px;
  color: #2b2b2b;
  padding-bottom: 72px;
}
.journal-head {
  max-width: 1180px; margin: 0 auto; padding: 34px 28px 12px;
  display: flex; align-items: center; justify-content: space-between;
}
.head-info { display: flex; align-items: center; gap: 14px; }
.head-info h1 { margin: 0; font-size: 30px; letter-spacing: -1px; }
.sub { margin: 4px 0 0; color: #8a8373; font-size: 13px; }
.script-accent { font-style: italic; font-size: 26px; color: #b7ac93; letter-spacing: .5px; }
.back-btn { border: 1px solid #e3dccb; background: #fff; border-radius: 50%; width: 40px; height: 40px; cursor: pointer; font-size: 16px; color: #5c5546; }
.back-btn.small { width: 34px; height: 34px; }

.journal-body { max-width: 1180px; margin: 0 auto; padding: 18px 28px 0; display: flex; gap: 24px; align-items: flex-start; }

/* 左侧工具栏 */
.tool-rail { display: flex; flex-direction: column; gap: 10px; position: sticky; top: 90px; }
.tool-btn {
  width: 76px; padding: 12px 0 10px; display: flex; flex-direction: column; align-items: center; gap: 5px;
  border: 1px solid #ece4d3; border-radius: 16px; background: #fffdf8; cursor: pointer;
  color: #6b6353; transition: transform .18s ease, box-shadow .18s ease;
}
.tool-btn .tool-icon { font-size: 22px; width: 38px; height: 38px; display: grid; place-items: center; border-radius: 12px; background: var(--tool-color); }
.tool-btn .tool-label { font-size: 12px; font-weight: 700; }
.tool-btn:hover { transform: translateY(-2px); box-shadow: 0 8px 18px rgba(120, 100, 60, .12); }
.tool-btn.active { border-color: #2b2b2b; box-shadow: 0 10px 22px rgba(43, 43, 43, .14); }

/* 面板 */
.journal-main { flex: 1; min-width: 0; }
.panel { background: #fffdf8; border: 1px solid #ece4d3; border-radius: 22px; padding: 26px; box-shadow: 0 16px 40px rgba(120, 100, 60, .07); }
.panel-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 20px; gap: 12px; flex-wrap: wrap; }
.panel-head h2 { margin: 0; font-size: 20px; display: flex; align-items: baseline; gap: 10px; }
.panel-head h2 em { font-family: "Segoe Script", "Bradley Hand", "Comic Sans MS", cursive; font-style: italic; font-size: 26px; color: #2bb3b3; letter-spacing: .5px; }

.pill-btn {
  border: 0; border-radius: 999px; padding: 10px 18px; background: #f1ecdf; color: #3a352a;
  font-weight: 700; font-size: 13px; cursor: pointer; transition: background .18s ease;
}
.pill-btn:hover { background: #e9e2d1; }
.pill-btn.primary { background: #171717; color: #fff; box-shadow: 0 8px 18px rgba(23, 23, 23, .22); }
.pill-btn.primary:hover { background: #000; }
.pill-btn.full { width: 100%; padding: 15px; font-size: 15px; margin-top: 18px; }
.upload-btn { position: relative; overflow: hidden; }

/* 空状态 */
.empty-hint { text-align: center; padding: 42px 20px; color: #8a8373; }
.empty-hint .empty-art { font-size: 52px; margin-bottom: 10px; }
.empty-hint h3 { color: #3a352a; margin: 6px 0; font-size: 17px; }
.empty-hint p { margin: 6px 0 18px; font-size: 13px; line-height: 1.7; }

/* 宝丽来相册 */
.polaroid-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 18px; }
.polaroid {
  position: relative; margin: 0; padding: 10px 10px 34px; background: #fff;
  border: 1px solid #efe9db; border-radius: 4px; box-shadow: 0 10px 22px rgba(120, 100, 60, .12);
  transition: transform .2s ease, box-shadow .2s ease;
}
.polaroid img { width: 100%; aspect-ratio: 1 / 1; object-fit: cover; display: block; cursor: zoom-in; border-radius: 2px; }
.polaroid figcaption { position: absolute; left: 12px; bottom: 9px; font-size: 11px; color: #9a927f; }
.polaroid.tilt-0 { transform: rotate(-1.6deg); }
.polaroid.tilt-1 { transform: rotate(1.2deg); }
.polaroid.tilt-2 { transform: rotate(-.6deg); }
.polaroid.tilt-3 { transform: rotate(1.8deg); }
.polaroid:hover { transform: rotate(0) scale(1.03); box-shadow: 0 16px 32px rgba(120, 100, 60, .2); z-index: 2; }
.polaroid-del { position: absolute; top: 6px; right: 6px; z-index: 3; width: 24px; height: 24px; border: 0; border-radius: 50%; background: rgba(23, 23, 23, .55); color: #fff; cursor: pointer; opacity: 0; transition: opacity .18s; }
.polaroid:hover .polaroid-del { opacity: 1; }
.polaroid-add { display: flex; align-items: center; justify-content: center; aspect-ratio: 1 / 1.18; border-style: dashed; border-color: #d8cfb8; background: #fdfaf2; color: #a89e87; cursor: pointer; font-size: 22px; text-align: center; }
.polaroid-add:hover { color: #6b6353; }
.polaroid-add span { line-height: 1.5; }

/* 便签墙 */
.note-wall { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 18px; }
.sticky {
  position: relative; margin: 0; padding: 18px 16px 12px; min-height: 150px;
  background: #fff3c4; border-radius: 4px; box-shadow: 0 10px 20px rgba(160, 140, 60, .16);
  display: flex; flex-direction: column; justify-content: space-between;
  background-image: repeating-linear-gradient(transparent, transparent 27px, rgba(190, 170, 100, .22) 28px);
}
.sticky.tilt-0 { transform: rotate(-1deg); }
.sticky.tilt-1 { transform: rotate(1.3deg); }
.sticky.tilt-2 { transform: rotate(-.4deg); }
.sticky:hover { transform: rotate(0); z-index: 2; }
.sticky-text { margin: 0; font-family: "PingFang SC", "Microsoft YaHei", sans-serif; font-size: 14px; line-height: 28px; white-space: pre-wrap; overflow-wrap: anywhere; flex: 1; }
.sticky footer { display: flex; align-items: center; justify-content: space-between; margin-top: 10px; color: #a5976b; font-size: 11px; }
.sticky-actions { display: flex; gap: 6px; }
.sticky-actions button { border: 0; background: transparent; color: #a5976b; cursor: pointer; font-size: 13px; padding: 2px 4px; }
.sticky-actions button:hover { color: #6b5c33; }
.sticky-add { border: 1px dashed #d8cfb0; background: #fdfaf0; background-image: none; color: #b3a884; cursor: pointer; font-size: 26px; align-items: center; justify-content: center; gap: 4px; }
.sticky-add small { font-size: 12px; }

/* 账本 */
.money-card {
  border-radius: 20px; padding: 22px 24px; color: #fff; margin-bottom: 20px;
  background: linear-gradient(135deg, #3aa9a9, #7fd0c4 60%, #cfeee3);
  box-shadow: 0 14px 30px rgba(58, 169, 169, .28);
}
.money-label { font-size: 12px; letter-spacing: 1px; opacity: .9; }
.money-total { display: block; font-size: 40px; margin-top: 6px; letter-spacing: -1px; }
.money-compare { margin-top: 10px; font-size: 12px; opacity: .95; }
.money-compare b { margin-left: 8px; padding: 3px 9px; border-radius: 999px; background: rgba(255, 255, 255, .22); }
.expense-list { display: flex; flex-direction: column; }
.expense-row { display: flex; align-items: center; gap: 12px; padding: 13px 4px; border-bottom: 1px dashed #e8e1d0; }
.cat-chip { flex-shrink: 0; padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 700; color: #fff; background: var(--cat-color); }
.expense-mid { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.expense-note { font-size: 14px; color: #3a352a; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.expense-mid time { font-size: 11px; color: #a89e87; margin-top: 2px; }
.expense-amount { font-size: 16px; }
.row-del { border: 0; background: transparent; color: #c0b6a0; cursor: pointer; font-size: 16px; padding: 2px 6px; }
.row-del:hover { color: #a05050; }
.add-row { border: 1px dashed #d8cfb8; background: transparent; border-radius: 12px; margin-top: 14px; padding: 12px; color: #8a8373; cursor: pointer; font-weight: 700; }
.add-row:hover { background: #faf6ec; }
.cat-summary { margin-top: 20px; display: grid; grid-template-columns: repeat(auto-fill, minmax(130px, 1fr)); gap: 8px; }
.cat-sum { display: flex; justify-content: space-between; align-items: center; padding: 9px 12px; border-radius: 10px; background: #f7f3e8; font-size: 12px; color: #6b6353; }
.cat-sum b { color: #3a352a; }
.cat-sum.zero { opacity: .45; }

/* 便签编辑弹层 */
.modal-mask { position: fixed; inset: 0; z-index: 60; background: rgba(30, 26, 18, .45); display: grid; place-items: center; padding: 24px; backdrop-filter: blur(2px); }
.note-sheet {
  width: min(560px, 100%); min-height: 420px; padding: 22px 26px; position: relative;
  background: #fff3c4; border-radius: 6px; box-shadow: 0 30px 60px rgba(0, 0, 0, .28);
  background-image: repeating-linear-gradient(transparent, transparent 33px, rgba(190, 170, 100, .25) 34px);
}
.sheet-head { display: flex; align-items: center; gap: 10px; }
.sheet-head em { font-family: "Segoe Script", "Bradley Hand", "Comic Sans MS", cursive; font-style: italic; font-size: 30px; color: #8a7326; }
.sheet-head span { color: #a5976b; font-size: 13px; }
.check-btn { margin-left: auto; width: 38px; height: 38px; border-radius: 50%; border: 0; background: #171717; color: #fff; font-size: 17px; cursor: pointer; }
.note-input { width: 100%; min-height: 300px; margin-top: 14px; border: 0; background: transparent; resize: none; font: inherit; font-size: 16px; line-height: 34px; outline: none; color: #3a352a; }
.note-count { position: absolute; right: 26px; bottom: 14px; font-size: 11px; color: #b3a884; }

/* 记一笔弹层 */
.expense-sheet { width: min(460px, 100%); background: #fdfbf5; border-radius: 24px; padding: 22px 24px 24px; box-shadow: 0 30px 60px rgba(0, 0, 0, .28); }
.expense-sheet .sheet-head h3 { margin: 0 0 0 6px; font-size: 18px; }
.amount-box { margin: 18px 0; border: 1.5px solid #e3dccb; border-radius: 16px; padding: 16px 18px; background: #fff; transition: border-color .18s; }
.amount-box.filled { border-color: #2bb3b3; }
.amount-currency { font-size: 12px; color: #a89e87; }
.amount-box input { width: 100%; border: 0; outline: none; font-size: 44px; font-weight: 800; letter-spacing: -1px; background: transparent; color: #171717; margin-top: 6px; }
.field-row { display: flex; gap: 10px; margin-bottom: 18px; }
.note-field { flex: 1; border: 1px solid #e3dccb; border-radius: 12px; padding: 11px 14px; font: inherit; font-size: 13px; background: #fff; }
.date-pill { flex-shrink: 0; border: 1px solid #e3dccb; border-radius: 999px; padding: 11px 16px; background: #fff; font-size: 13px; font-weight: 700; color: #5c5546; cursor: pointer; }
.cat-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
.cat-pick {
  border: 1.5px solid #ece4d3; border-radius: 14px; background: #fff; padding: 12px 0 10px;
  display: flex; flex-direction: column; align-items: center; gap: 5px; font-size: 13px; color: #5c5546; cursor: pointer;
  transition: border-color .15s, background .15s, transform .15s;
}
.cat-pick span { font-size: 20px; }
.cat-pick:hover { transform: translateY(-1px); }
.cat-pick.picked { border-color: #2bb3b3; background: #e9f7f6; color: #17796f; font-weight: 800; }
.lightbox { position: fixed; inset: 0; z-index: 70; background: rgba(15, 13, 8, .86); display: grid; place-items: center; padding: 32px; cursor: zoom-out; }
.lightbox img { max-width: 92vw; max-height: 88vh; border-radius: 6px; box-shadow: 0 30px 80px rgba(0, 0, 0, .5); }

@media (max-width: 860px) {
  .journal-body { flex-direction: column; }
  .tool-rail { flex-direction: row; position: static; width: 100%; }
  .tool-btn { flex: 1; width: auto; }
  .journal-head { flex-direction: column; align-items: flex-start; gap: 8px; }
  .script-accent { display: none; }
  .panel { padding: 18px; }
  .cat-grid { grid-template-columns: repeat(4, 1fr); }
}
</style>
