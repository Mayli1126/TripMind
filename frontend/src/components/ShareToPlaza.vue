<template>
  <!-- 分享到广场（2.5 一期）：实时引用式——作者改了行程，读者刷新即见新版 -->
  <div class="share-wrap">
    <button class="share-btn" :class="{ shared: !!post }" :disabled="busy" @click="onClick">
      <span class="share-icon">🔗</span>
      <span>{{ post ? '已分享' : '分享到广场' }}</span>
    </button>

    <div v-if="open" class="share-mask" @click.self="open = false">
      <div class="share-card">
        <h3>{{ post ? '已分享到广场' : '分享到广场' }}</h3>
        <p class="share-sub">分享后生成一个链接，任何人可打开查看这份行程。</p>

        <ul class="share-points">
          <li>公开：行程标题、城市与日期、每天的景点安排</li>
          <li>封面：旅行手账里最早上传的一张照片</li>
          <li>不公开：对话记录、回忆、便签与花销明细</li>
          <li class="warn">作者修改行程后，分享页会同步更新</li>
        </ul>

        <label v-if="!post" class="budget-toggle">
          <input v-model="hideBudget" type="checkbox" />
          <span>隐藏预算金额（推荐）</span>
        </label>
        <p v-else class="budget-state">{{ post.hide_budget ? '预算已隐藏' : '预算公开' }}</p>

        <div v-if="post" class="link-row">
          <input class="link-input" :value="shareUrl(post)" readonly @focus="($event.target as HTMLInputElement).select()" />
          <button class="mini-btn" @click="copyLink(post)">复制</button>
        </div>

        <div class="share-actions">
          <button v-if="!post" class="primary-btn" :disabled="busy" @click="publish">{{ busy ? '发布中…' : '确认分享' }}</button>
          <button v-if="post" class="danger-btn" :disabled="busy" @click="stopShare">停止分享</button>
          <button class="ghost-btn" @click="open = false">关闭</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { message } from 'ant-design-vue'
import { createPlazaPost, deletePlazaPost, getTripPlazaPost } from '@/services/api'
import type { PlazaPostSummary, SavedTripDetail } from '@/types'

const props = defineProps<{ trip: SavedTripDetail }>()

const post = ref<PlazaPostSummary | null>(null)
const open = ref(false)
const busy = ref(false)
const hideBudget = ref(true)

// 复制给外部用带 og 标签的壳页（微信/微博能显示封面和标题）；壳页会自动跳回详情页
const shareUrl = (item: PlazaPostSummary) => `${window.location.origin}${item.share_url || item.url}`

onMounted(async () => {
  try {
    post.value = await getTripPlazaPost(props.trip.id)
  } catch {
    /* 未分享或接口暂不可用——按钮保持可点 */
  }
})

const onClick = () => { open.value = true }

const publish = async () => {
  busy.value = true
  try {
    post.value = await createPlazaPost(props.trip.id, hideBudget.value)
    message.success('分享链接已生成')
  } catch (error: any) {
    message.error(error.response?.data?.detail || '分享失败')
  } finally {
    busy.value = false
  }
}

const stopShare = async () => {
  if (!post.value) return
  busy.value = true
  try {
    await deletePlazaPost(post.value.id)
    post.value = null
    open.value = false
    message.success('已停止分享，链接已失效')
  } catch (error: any) {
    message.error(error.response?.data?.detail || '操作失败')
  } finally {
    busy.value = false
  }
}

const copyLink = async (item: PlazaPostSummary) => {
  try {
    await navigator.clipboard.writeText(shareUrl(item))
    message.success('链接已复制')
  } catch {
    message.info(shareUrl(item))
  }
}
</script>

<style scoped>
.share-btn { display: inline-flex; align-items: center; gap: 6px; border: 1px solid #e3dccb; border-radius: 999px; padding: 8px 14px; background: #fff; color: #5c5546; font-weight: 700; font-size: 13px; cursor: pointer; }
.share-btn:hover { border-color: #d8cfb8; }
.share-btn.shared { color: #17796f; border-color: #bfe3dc; background: #f1faf7; }
.share-icon { font-size: 13px; }
.share-mask { position: fixed; inset: 0; z-index: 80; display: grid; place-items: center; padding: 24px; background: rgba(30, 26, 18, .45); backdrop-filter: blur(2px); }
.share-card { width: min(460px, 100%); border-radius: 20px; padding: 24px; background: #fdfbf5; box-shadow: 0 30px 60px rgba(0, 0, 0, .28); }
.share-card h3 { margin: 0 0 6px; font-size: 18px; color: #2b2b2b; }
.share-sub { margin: 0 0 14px; color: #8a8373; font-size: 13px; line-height: 1.7; }
.share-points { margin: 0 0 14px; padding-left: 18px; color: #5c5546; font-size: 13px; line-height: 1.9; }
.share-points .warn { color: #a05050; }
.budget-toggle { display: flex; align-items: center; gap: 8px; padding: 10px 12px; border: 1px solid #ece4d3; border-radius: 12px; background: #fff; font-size: 13px; color: #5c5546; }
.budget-state { font-size: 12px; color: #8a8373; }
.link-row { display: flex; gap: 8px; margin: 12px 0 4px; }
.link-input { flex: 1; min-width: 0; border: 1px solid #ece4d3; border-radius: 10px; padding: 10px 12px; font-size: 12px; background: #fff; color: #5c5546; }
.mini-btn { border: 0; border-radius: 10px; padding: 10px 14px; background: #171717; color: #fff; font-size: 12px; font-weight: 700; cursor: pointer; }
.share-actions { display: flex; gap: 10px; margin-top: 18px; }
.primary-btn { flex: 1; border: 0; border-radius: 999px; padding: 13px; background: #171717; color: #fff; font-weight: 800; font-size: 14px; cursor: pointer; box-shadow: 0 8px 18px rgba(23, 23, 23, .22); }
.primary-btn:disabled { opacity: .55; cursor: default; }
.danger-btn { border: 1px solid #ecd7d7; border-radius: 999px; padding: 12px 18px; background: transparent; color: #a05050; font-weight: 700; font-size: 13px; cursor: pointer; }
.ghost-btn { border: 1px solid #e3dccb; border-radius: 999px; padding: 12px 18px; background: #fff; color: #5c5546; font-weight: 700; font-size: 13px; cursor: pointer; }
</style>
