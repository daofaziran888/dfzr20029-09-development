import { createRouter, createWebHistory } from 'vue-router'

import Overview from '@/views/Overview.vue'
import SourceWorkbenchView from '@/views/SourceWorkbenchView.vue'
import WorkbenchView from '@/views/WorkbenchView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'overview', component: Overview },
    // 信息源模块使用带分页中断恢复与交接班能力的专用工作台。
    { path: '/source', name: 'source', component: SourceWorkbenchView },
    { path: '/:moduleKey', name: 'module', component: WorkbenchView, props: true },
  ],
})

export default router
