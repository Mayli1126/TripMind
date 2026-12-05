<template>
  <!-- 广场：大家分享出来的行程（实时引用，作者改了这里也跟着变） -->
  <div class="plaza">
    <header class="plaza-head">
      <div>
        <span class="kicker">PLAZA</span>
        <h1>广场</h1>
        <p>别人走过的路，也许正好是你下一趟的方向。</p>
      </div>
      <div class="tabs">
        <button :class="{ active: sort === 'latest' }" @click="switchSort('latest')">最新</button>
        <button :class="{ active: sort === 'heat' }" @click="switchSort('heat')">最热</button>
      </div>
    </header>

    <div v-if="loading" class="state">正在加载…</div>

    <div v-else-if="!items.length" class="state empty">
      <div class="state-art">🏝️</div>
      <h2>广场还是空的</h2>
      <p>打开一份行程，点「分享到广场」，它就出现在这里。</p>
      <router-link class="state-link" to="/trips">去我的行程</router-link>
    </div>

    <template v-else>
      <div class="grid">
        <router-link v-for="item in items" :key="item.id" class="card" :to="item.url">
          <div class="card-cover" :class="{ empty: !item.cover_url }">
            <img v-if="item.cover_url" :src="item.cover_url" :alt="`${item.city} 封面`" loading="lazy" />
            <span v-else class="cover-letter">{{ (item.city || '旅').slice(0, 1) }}</span>
            <span class="card-days">{{ item.days }} 天</span>
          </div>
          <div class="card-body">
            <h3>{{ item.title }}</h3>
            <p class="card-meta">{{ item.city }} · {{ item.start_date }} 出发</p>
            <div class="card-foot">
              <span class="author">{{ item.author }}</span>
              <span class="stats">
                <span class="stat"><em>♡</em>{{ item.like_count }}</span>
                <span class="stat"><em>☆</em>{{ item.fav_count }}</span>
              </span>
            </div>
          </div>
        </router-link>
      </div>

      <button v-if="hasMore" class="more-btn" :disabled="loadingMore" @click="loadMore">
        {{ loadingMore ? '加载中…' : '看更多' }}
      </button>
    </template>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { message } from 'ant-design-vue'
import { listPlazaPosts } from '@/services/api'
import type { PlazaFeedItem } from '@/types'

const items = ref<PlazaFeedItem[]>([])
const sort = ref<'latest' | 'heat'>('latest')
const offset = ref(0)
const hasMore = ref(false)
const loading = ref(true)
const loadingMore = ref(false)

const fetchPage = async (reset: boolean) => {
  try {
    const data = await listPlazaPosts(sort.value, reset ? 0 : offset.value, 12)
    items.value = reset ? data.items : [...items.value, ...data.items]
    offset.value = data.next_offset
    hasMore.value = data.has_more
  } catch {
    if (reset) items.value = []
    message.error('广场加载失败，请稍后重试')
  }
}

onMounted(async () => {
  await fetchPage(true)
  loading.value = false
})

const switchSort = async (next: 'latest' | 'heat') => {
  if (sort.value === next) return
  sort.value = next
  loading.value = true
  await fetchPage(true)
  loading.value = false
}

const loadMore = async () => {
  loadingMore.value = true
  await fetchPage(false)
  loadingMore.value = false
}
</script>

<style scoped>
.plaza { max-width: 1120px; margin: 0 auto; padding: 34px 28px 80px; }
.plaza-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 20px; margin-bottom: 26px; }
.kicker { font-size: 11px; font-weight: 900; letter-spacing: 3px; color: #b9a06a; }
.plaza-head h1 { margin: 6px 0 4px; font-size: 34px; letter-spacing: -1px; color: #2b2b2b; }
.plaza-head p { margin: 0; color: #8a8373; font-size: 14px; }
.tabs { display: flex; gap: 8px; }
.tabs button { border: 1px solid #e3dccb; border-radius: 999px; padding: 8px 18px; background: #fff; color: #5c5546; font-size: 13px; font-weight: 700; cursor: pointer; }
.tabs button.active { background: #171717; border-color: #171717; color: #fff; }

.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(258px, 1fr)); gap: 22px; }
.card { display: flex; flex-direction: column; border-radius: 18px; overflow: hidden; background: #fff; border: 1px solid #efe8d8; text-decoration: none; color: inherit; transition: transform .18s ease, box-shadow .18s ease; }
.card:hover { transform: translateY(-3px); box-shadow: 0 18px 34px rgba(60, 50, 30, .14); }
.card-cover { position: relative; height: 168px; background: linear-gradient(135deg, #d9cdb2, #b9a883); overflow: hidden; }
.card-cover img { width: 100%; height: 100%; object-fit: cover; display: block; }
.cover-letter { position: absolute; inset: 0; display: grid; place-items: center; font-size: 56px; font-weight: 900; color: rgba(255, 255, 255, .55); }
.card-days { position: absolute; right: 12px; bottom: 12px; padding: 3px 10px; border-radius: 999px; background: rgba(23, 23, 23, .72); color: #fff; font-size: 11px; font-weight: 700; }
.card-body { padding: 14px 16px 16px; display: flex; flex-direction: column; gap: 6px; flex: 1; }
.card-body h3 { margin: 0; font-size: 16px; color: #2b2b2b; line-height: 1.4; }
.card-meta { margin: 0; color: #9c9483; font-size: 12px; }
.card-foot { margin-top: auto; padding-top: 10px; display: flex; align-items: center; justify-content: space-between; }
.author { font-size: 12px; color: #7c7462; }
.stats { display: flex; gap: 14px; color: #8a8373; font-size: 13px; font-weight: 600; }
.stat { display: inline-flex; align-items: center; gap: 4px; }
.stat em { font-style: normal; font-size: 18px; line-height: 1; color: #b3a68c; }

.state { min-height: 40vh; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 8px; color: #8a8373; text-align: center; }
.state-art { font-size: 50px; }
.state h2 { margin: 4px 0 0; color: #2b2b2b; font-size: 20px; }
.state p { margin: 0; font-size: 13px; }
.state-link { margin-top: 12px; padding: 10px 20px; border-radius: 999px; background: #171717; color: #fff; text-decoration: none; font-weight: 700; font-size: 13px; }
.more-btn { display: block; margin: 30px auto 0; border: 1px solid #e3dccb; border-radius: 999px; padding: 11px 26px; background: #fff; color: #5c5546; font-weight: 700; font-size: 13px; cursor: pointer; }
.more-btn:disabled { opacity: .6; cursor: default; }
</style>
