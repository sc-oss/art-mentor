import { createRouter, createWebHistory } from 'vue-router'

/**
 * 路由分层：
 *   * `/`                用户端：志愿填报对话
 *   * `/admin/knowledge` 管理端：知识库上传 / 任务 / 文档 / 检索测试
 * 目前只需要这两块，管理端统一挂在 `/admin` 下，便于后续扩展。
 */
const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    {
      path: '/',
      name: 'chat',
      component: () => import('@/views/ChatView.vue'),
      meta: { title: '用户端 · 志愿填报助手' },
    },
    {
      path: '/admin',
      redirect: '/admin/knowledge',
    },
    {
      path: '/admin/knowledge',
      name: 'admin-knowledge',
      component: () => import('@/views/KnowledgeView.vue'),
      meta: { title: '管理端 · 知识库' },
    },
    {
      path: '/:pathMatch(.*)*',
      redirect: '/',
    },
  ],
})

router.afterEach((to) => {
  const title = to.meta.title
  if (typeof title === 'string' && title) {
    document.title = title
  }
})

export default router
