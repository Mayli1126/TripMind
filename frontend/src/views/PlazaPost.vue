<template>
  <div class="plaza-detail">
    <div v-if="loading" class="state">正在打开分享…</div>

    <div v-else-if="missing" class="state">
      <div class="state-art">🕊️</div>
      <h2>分享不存在</h2>
      <p>链接可能已被作者停止分享，或原行程已删除。</p>
      <router-link class="state-link" to="/trips">回到我的行程</router-link>
    </div>

    <template v-else-if="detail">
      <!-- 封面 -->
      <header class="cover" :class="{ 'has-image': detail.cover_url }">
        <img v-if="detail.cover_url" :src="detail.cover_url" :alt="`${detail.city} 封面`" />
        <div v-else class="cover-fallback">{{ detail.city.slice(0, 1) }}</div>
        <div class="cover-shade" />
        <div class="cover-meta">
          <span class="cover-kicker">SHARED ITINERARY</span>
          <h1>{{ detail.title }}</h1>
          <p>{{ detail.city }} · {{ detail.start_date }} — {{ detail.end_date }} · {{ detail.days }} 天</p>
          <span class="author">由 {{ detail.author }} 分享</span>
        </div>
      </header>

      <main class="content">
        <div class="toolbar">
          <router-link class="ghost-btn" to="/trips">← 我的行程</router-link>
          <div class="actions">
            <button class="act-btn" :class="{ active: liked }" :disabled="acting" @click="toggleLike">
              <em>♡</em>{{ likeCount }}
            </button>
            <button class="act-btn" :class="{ active: faved }" :disabled="acting"
                    :title="faved ? '取消收藏' : '收藏到「我的收藏」'" @click="toggleFavorite">
              <em>☆</em>{{ favCount }}<span class="act-label">{{ faved ? '已收藏' : '收藏' }}</span>
            </button>
            <button v-if="detail.is_owner" class="danger-btn" :disabled="busy" @click="stopShare">停止分享</button>
          </div>
        </div>

        <section v-for="day in planDays" :key="day.day_index" class="day-card">
          <header>
            <span class="day-pill">DAY {{ day.day_index + 1 }}</span>
            <strong>{{ day.date }}</strong>
            <span class="day-desc">{{ day.description }}</span>
          </header>
          <ul class="stops">
            <li v-for="attraction in day.attractions" :key="attraction.name">
              <span class="stop-thumb" :class="{ empty: !photoOf(attraction) }">
                <img v-if="photoOf(attraction)" :src="photoOf(attraction)!" :alt="attraction.name"
                     loading="lazy" @error="dropPhoto(attraction)" />
                <template v-else>{{ attraction.name.slice(0, 1) }}</template>
              </span>
              <div class="stop-main">
                <b>{{ attraction.name }}</b>
                <p>{{ attraction.description }}</p>
                <!-- 分享者写的一句话（可选）：像手写批注，别人看得到 -->
                <p v-if="notes[attraction.name]" class="share-note">“{{ notes[attraction.name] }}”</p>
                <div v-if="detail.is_owner" class="note-edit">
                  <template v-if="editingNote === attraction.name">
                    <textarea v-model="noteDraft" rows="2" maxlength="200"
                              placeholder="写一句这地方给你的感受（别人能看到，可留空）" />
                    <div class="note-actions">
                      <button class="note-save" :disabled="savingNote" @click="saveNote(attraction.name)">
                        {{ savingNote ? '保存中…' : '保存' }}
                      </button>
                      <button class="note-cancel" @click="editingNote = null">取消</button>
                    </div>
                  </template>
                  <button v-else class="note-trigger" @click="openNote(attraction.name)">
                    {{ notes[attraction.name] ? '改这句' : '＋ 加一句' }}
                  </button>
                </div>
              </div>
              <span v-if="attraction.visit_duration" class="stop-duration">{{ attraction.visit_duration }} 分钟</span>
            </li>
          </ul>
        </section>

        <p v-if="detail.plan.overall_suggestions" class="overall">{{ detail.plan.overall_suggestions }}</p>
      </main>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { message } from 'ant-design-vue'
import { deletePlazaPost, getPlazaPost, setPlazaNote,
  togglePlazaFavorite, togglePlazaLike } from '@/services/api'
import type { PlazaPostDetail } from '@/types'

const route = useRoute()
const router = useRouter()
const slug = String(route.params.slug)

const loading = ref(true)
const missing = ref(false)
const busy = ref(false)
const detail = ref<PlazaPostDetail | null>(null)

const planDays = computed(() => detail.value?.plan.days || [])

// 互动（点赞/收藏/复制）：点一下就有反应，未登录会被后端挡回登录页
const liked = ref(false)
const faved = ref(false)
const likeCount = ref(0)
const favCount = ref(0)
const acting = ref(false)

const syncInteraction = () => {
  if (!detail.value) return
  liked.value = detail.value.viewer_liked
  faved.value = detail.value.viewer_faved
  likeCount.value = detail.value.like_count
  favCount.value = detail.value.fav_count
}

const toggleLike = async () => {
  if (!detail.value) return
  acting.value = true
  try {
    const result = await togglePlazaLike(detail.value.id)
    liked.value = result.active
    likeCount.value = result.count
  } catch (error: any) {
    message.error(error.response?.data?.detail || '请先登录后再点赞')
  } finally {
    acting.value = false
  }
}

const toggleFavorite = async () => {
  if (!detail.value) return
  acting.value = true
  try {
    const result = await togglePlazaFavorite(detail.value.id)
    faved.value = result.active
    favCount.value = result.count
  } catch (error: any) {
    message.error(error.response?.data?.detail || '请先登录后再收藏')
  } finally {
    acting.value = false
  }
}


// 景点实拍图（后端在分享详情里已补好，取不到则为空 → 显示首字色块）
const brokenPhotos = ref<Set<string>>(new Set())
const photoOf = (attraction: any): string | null => {
  if (brokenPhotos.value.has(attraction.name)) return null
  return attraction.photos?.[0] || attraction.image_url || null
}
const dropPhoto = (attraction: any) => {
  brokenPhotos.value = new Set([...brokenPhotos.value, attraction.name])
}

// 分享者给景点写的一句话（可选）：作者现场可写可改，读者只读
const notes = ref<Record<string, string>>({})
const editingNote = ref<string | null>(null)
const noteDraft = ref('')
const savingNote = ref(false)

const openNote = (name: string) => {
  editingNote.value = name
  noteDraft.value = notes.value[name] || ''
}

const saveNote = async (name: string) => {
  if (!detail.value) return
  savingNote.value = true
  try {
    notes.value = await setPlazaNote(detail.value.id, name, noteDraft.value)
    editingNote.value = null
    message.success(noteDraft.value.trim() ? '已加上这句话' : '已删除')
  } catch (error: any) {
    message.error(error.response?.data?.detail || '保存失败')
  } finally {
    savingNote.value = false
  }
}

onMounted(async () => {
  try {
    detail.value = await getPlazaPost(slug)
    notes.value = detail.value.notes || {}
    syncInteraction()
  } catch {
    missing.value = true
  } finally {
    loading.value = false
  }
})

const stopShare = async () => {
  if (!detail.value) return
  busy.value = true
  try {
    await deletePlazaPost(detail.value.id)
    message.success('已停止分享')
    router.replace('/trips')
  } catch (error: any) {
    message.error(error.response?.data?.detail || '操作失败')
  } finally {
    busy.value = false
  }
}
</script>

<style scoped>
.plaza-detail { min-height: calc(100vh - 166px); background: #f7f5f0; padding-bottom: 72px; }
.state { min-height: 60vh; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; color: #7b8799; text-align: center; padding: 24px; }
.state-art { font-size: 52px; }
.state h2 { margin: 4px 0 0; color: #14213d; }
.state-link { margin-top: 10px; padding: 10px 18px; border-radius: 9px; background: #14213d; color: #fff; text-decoration: none; font-weight: 700; }

.cover { position: relative; height: 340px; overflow: hidden; background: linear-gradient(135deg, #263858, #476483); }
.cover img { width: 100%; height: 100%; object-fit: cover; }
.cover-fallback { height: 100%; display: grid; place-items: center; font-size: 120px; font-weight: 900; color: rgba(255, 255, 255, .3); }
.cover-shade { position: absolute; inset: 0; background: linear-gradient(180deg, rgba(15, 22, 38, .05) 30%, rgba(15, 22, 38, .72)); }
.cover-meta { position: absolute; left: max(28px, calc((100vw - 1080px) / 2)); right: 28px; bottom: 28px; color: #fff; }
.cover-kicker { font-size: 11px; font-weight: 900; letter-spacing: 2px; color: #ffb39c; }
.cover-meta h1 { margin: 8px 0 6px; font-size: clamp(28px, 4vw, 42px); letter-spacing: -1px; }
.cover-meta p { margin: 0; color: rgba(255, 255, 255, .85); font-size: 14px; }
.author { display: inline-block; margin-top: 10px; padding: 4px 10px; border-radius: 999px; background: rgba(255, 255, 255, .16); font-size: 12px; }

.content { max-width: 1080px; margin: 0 auto; padding: 26px 28px 0; }
.toolbar { display: flex; justify-content: space-between; margin-bottom: 18px; }
.ghost-btn { border: 1px solid #e3e9f0; border-radius: 999px; padding: 9px 16px; background: #fff; color: #344258; font-size: 13px; font-weight: 700; text-decoration: none; }
.danger-btn { border: 1px solid #ecd7d7; border-radius: 999px; padding: 9px 16px; background: transparent; color: #a05050; font-size: 13px; font-weight: 700; cursor: pointer; }
.actions { display: flex; align-items: center; gap: 10px; }
.act-btn { display: inline-flex; align-items: center; gap: 6px; border: 1px solid #e3dccb; border-radius: 999px; padding: 8px 16px; background: #fff; color: #6b6455; font-size: 14px; font-weight: 700; cursor: pointer; transition: all .15s ease; }
.act-btn em { font-style: normal; font-size: 19px; line-height: 1; color: #b3a68c; }
.act-label { font-size: 13px; }
.act-btn:hover { border-color: #d8cfb8; transform: translateY(-1px); }
.act-btn.active { border-color: #e8bfc0; background: #fdf3f3; color: #c0524f; }
.act-btn.active em { color: #e05a56; }
.act-btn.copy { background: #171717; border-color: #171717; color: #fff; }
.act-btn.copy em { color: #f7f3ea; }
.act-btn:disabled { opacity: .6; cursor: default; transform: none; }

.day-card { background: #fff; border: 1px solid #ece8df; border-radius: 18px; padding: 20px 22px; margin-bottom: 16px; box-shadow: 0 10px 26px rgba(30, 47, 72, .05); }
.day-card header { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; padding-bottom: 12px; border-bottom: 1px dashed #eee9df; }
.day-pill { padding: 4px 10px; border-radius: 999px; background: #14213d; color: #fff; font-size: 11px; font-weight: 800; letter-spacing: 1px; }
.day-card strong { color: #14213d; font-size: 15px; }
.day-desc { color: #8a8373; font-size: 13px; }
.stops { list-style: none; margin: 6px 0 0; padding: 0; }
.stops li { display: flex; align-items: center; gap: 12px; padding: 12px 0; border-bottom: 1px solid #f4f1ea; }
.stops li:last-child { border-bottom: 0; }
.stop-thumb { width: 64px; height: 64px; flex-shrink: 0; display: grid; place-items: center; border-radius: 12px; overflow: hidden; background: #eef4f8; color: #2f6f8f; font-weight: 800; font-size: 20px; }
.stop-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.stops li > div { min-width: 0; }
.stop-main { flex: 1; min-width: 0; }
.share-note { margin: 6px 0 0; color: #7a6a3f; font-size: 13px; line-height: 1.7; background: #fdf6dd; border-left: 3px solid #e8cf86; border-radius: 0 8px 8px 0; padding: 6px 10px; }
.note-edit { margin-top: 6px; }
.note-trigger { border: 0; background: transparent; color: #9c9483; font-size: 12px; padding: 2px 0; cursor: pointer; }
.note-trigger:hover { color: #17796f; }
.note-edit textarea { width: 100%; border: 1px solid #ece4d3; border-radius: 10px; padding: 8px 10px; font-size: 13px; font-family: inherit; resize: vertical; background: #fffdf6; }
.note-actions { display: flex; gap: 8px; margin-top: 6px; }
.note-save { border: 0; border-radius: 999px; padding: 6px 14px; background: #171717; color: #fff; font-size: 12px; font-weight: 700; cursor: pointer; }
.note-save:disabled { opacity: .6; cursor: default; }
.note-cancel { border: 1px solid #e3dccb; border-radius: 999px; padding: 6px 14px; background: #fff; color: #5c5546; font-size: 12px; cursor: pointer; }
.stops b { color: #1c2b3a; font-size: 14px; }
.stops p { margin: 2px 0 0; color: #8a8373; font-size: 12px; line-height: 1.6; }
.stop-duration { margin-left: auto; flex-shrink: 0; color: #a89e87; font-size: 12px; }
.overall { margin: 22px 0 0; padding: 16px 18px; border-left: 3px solid #cfd9e2; background: #fff; border-radius: 0 12px 12px 0; color: #5c5546; font-size: 13px; line-height: 1.8; }
@media (max-width: 640px) {
  .cover { height: 260px; }
  .content { padding-inline: 16px; }
  .day-card { padding: 16px; }
  .stop-duration { display: none; }
}
</style>
