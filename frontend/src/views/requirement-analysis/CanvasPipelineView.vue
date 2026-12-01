<template>
  <div class="canvas-pipeline">
    <div class="page-header">
      <div class="header-left">
        <el-button size="small" plain @click="goBack">← 返回画布看板</el-button>
        <h2>🚀 画布独立流水线</h2>
      </div>
      <div class="header-right">
        <span v-if="proto" class="proto-title">{{ proto.title || ('任务 #' + protoId) }}</span>
        <el-button size="small" @click="loadDetail" :loading="loading">刷新</el-button>
      </div>
    </div>

    <div class="pipeline-layout">
      <!-- 左侧：画布列表 -->
      <div class="canvas-list-panel">
        <div class="panel-header">
          <h3>画布列表 ({{ pages.length }})</h3>
          <el-select v-model="folderFilter" placeholder="按文件夹筛选" clearable size="mini" style="width: 100%">
            <el-option label="全部文件夹" value="" />
            <el-option v-for="fg in folderGroups" :key="fg.path" :label="fg.path || '未分组'" :value="fg.path" />
          </el-select>
        </div>
        <div class="canvas-list">
          <div v-for="p in filteredPages" :key="p.id" 
               class="canvas-list-item"
               :class="{ active: activeCanvasId === p.id }"
               @click="selectCanvas(p)">
            <div class="item-header">
              <span class="page-no">P{{ p.page_no }}</span>
              <span class="page-name">{{ p.page_name || '未命名' }}</span>
              <el-tag :type="stageMeta(p.current_stage, p.stage_status).type" size="mini">
                {{ stageMeta(p.current_stage, p.stage_status).label }}
              </el-tag>
            </div>
            <div class="item-folder" v-if="p.folder">{{ p.folder }}</div>
            <el-progress :percentage="Math.round(p.current_stage / 4 * 100)" :stroke-width="4" />
          </div>
        </div>
      </div>

      <!-- 右侧：当前画布的流水线 -->
      <div class="pipeline-panel" v-if="activeCanvas">
        <div class="panel-header">
          <h3>{{ activeCanvas.page_name || '未命名画布' }} · 独立流水线</h3>
          <el-tag type="info" size="small">{{ activeCanvas.folder || '未分组' }}</el-tag>
        </div>

        <el-alert type="info" :closable="false" show-icon
          :title="`当前阶段：${stageMeta(activeCanvas.current_stage, activeCanvas.stage_status).label}`"
          description="本画布作为独立任务分支运行，以下操作只影响当前画布，互不干扰其它画布。" />

        <div class="stage-actions">
          <el-button size="small" :loading="busy" :disabled="isRunning" @click="runStage('struct')">① 结构化</el-button>
          <el-button size="small" :loading="busy" :disabled="isRunning" @click="runStage('clarify')">② 澄清</el-button>
          <el-button size="small" :loading="busy" :disabled="isRunning" @click="runStage('design')">③ 测试点合并</el-button>
          <el-button size="small" type="primary" :loading="busy" :disabled="isRunning" @click="runStage('generate-cases')">④ 生成用例</el-button>
        </div>

        <el-steps :active="activeCanvas.current_stage" align-center finish-status="success" class="pipeline-steps">
          <el-step title="结构化" />
          <el-step title="澄清" />
          <el-step title="测试点/用例" />
          <el-step title="冒烟" />
        </el-steps>

        <!-- 画布级产物：查看 / 编辑（保存后自动重算任务级合并视图） -->
        <CanvasArtifactCard class="stage-card" title="需求结构化（画布级摘要）" icon="📄" kind="text"
          field="page_summary" :raw="activeCanvas.page_summary"
          :proto-id="protoId" :page-id="activeCanvas.id"
          :class="{ 'stage-current': activeCanvas.current_stage === 1 }"
          @saved="loadDetail" />

        <CanvasArtifactCard class="stage-card" title="需求澄清（画布级）" icon="❓" kind="clarify"
          field="page_clarification" :raw="activeCanvas.page_clarification"
          :proto-id="protoId" :page-id="activeCanvas.id"
          :class="{ 'stage-current': activeCanvas.current_stage === 2 }"
          @saved="loadDetail" />

        <CanvasArtifactCard class="stage-card" title="测试点（画布级）" icon="🧩" kind="json"
          field="page_testpoints_json" :raw="activeCanvas.page_testpoints_json"
          :proto-id="protoId" :page-id="activeCanvas.id"
          :class="{ 'stage-current': activeCanvas.current_stage === 3 }"
          @saved="loadDetail" />

        <CanvasArtifactCard class="stage-card" title="测试用例（画布级）" icon="🧪" kind="json"
          field="page_testcases_json" :raw="activeCanvas.page_testcases_json"
          :proto-id="protoId" :page-id="activeCanvas.id"
          :class="{ 'stage-current': activeCanvas.current_stage === 3 }"
          @saved="loadDetail" />

        <CanvasArtifactCard class="stage-card" title="冒烟用例（画布级）" icon="🔥" kind="json"
          field="page_smoke_json" :raw="activeCanvas.page_smoke_json"
          :proto-id="protoId" :page-id="activeCanvas.id"
          :class="{ 'stage-current': activeCanvas.current_stage === 4 }"
          @saved="loadDetail" />
      </div>

      <div class="pipeline-panel empty" v-else>
        <el-empty description="请从左侧选择一个画布" />
      </div>
    </div>
  </div>
</template>

<script>
import request from '@/utils/api'
import CanvasArtifactCard from './CanvasArtifactCard.vue'

export default {
  name: 'CanvasPipelineView',
  components: { CanvasArtifactCard },
  data() {
    return {
      protoId: this.$route.params.id,
      proto: null,
      pages: [],
      activeCanvasId: null,
      loading: false,
      busy: false,
      folderFilter: '',
      pollTimer: null,
    }
  },
  computed: {
    activeCanvas() {
      return this.pages.find(p => p.id === this.activeCanvasId) || null
    },
    folderGroups() {
      const map = new Map()
      for (const p of this.pages) {
        const folder = (p.folder || '').trim()
        if (!map.has(folder)) {
          map.set(folder, { path: folder, count: 0 })
        }
        map.get(folder).count++
      }
      return Array.from(map.values()).sort((a, b) => (a.path || '').localeCompare(b.path || ''))
    },
    filteredPages() {
      if (!this.folderFilter) return this.pages
      return this.pages.filter(p => (p.folder || '').trim() === this.folderFilter)
    },
    isRunning() {
      const protoBusy = Boolean(
        this.proto && ['extracting', 'structuring', 'clarifying', 'designing'].includes(this.proto.status)
      )
      const pageBusy = Array.isArray(this.pages) && this.pages.some(p => p && p.stage_status === 'extracting')
      return protoBusy || pageBusy
    },
  },
  mounted() {
    this.loadDetail()
  },
  beforeDestroy() {
    this.stopPoll()
  },
  methods: {
    base() {
      return '/requirement-analysis/api/modao'
    },
    stageMeta(stage, status) {
      if (status === 'failed') return { label: '失败', type: 'danger' }
      if (status === 'extracting') return { label: '运行中', type: 'warning' }
      if (status === 'needs_rerun') return { label: '需重跑', type: 'warning' }
      const map = {
        0: { label: '待读取', type: 'info' },
        1: { label: '已结构化', type: 'success' },
        2: { label: '已澄清', type: 'success' },
        3: { label: '已生成测试点', type: 'success' },
        4: { label: '已冒烟决策', type: 'success' },
      }
      return map[stage] || { label: '阶段' + stage, type: 'info' }
    },
    parseArr(s) {
      if (!s) return []
      try {
        const v = JSON.parse(s)
        return Array.isArray(v) ? v : (v.data && Array.isArray(v.data) ? v.data : [])
      } catch (e) {
        return []
      }
    },
    pretty(s) {
      if (!s) return ''
      try {
        return JSON.stringify(JSON.parse(s), null, 2)
      } catch (e) {
        return s
      }
    },
    async loadDetail() {
      this.loading = true
      try {
        const res = await request({ url: `${this.base()}/${this.protoId}/`, method: 'get' })
        this.proto = res.data
        this.pages = (res.data.pages || []).slice().sort((a, b) => (a.page_no || 0) - (b.page_no || 0))
        if (!this.activeCanvasId && this.pages.length) {
          this.activeCanvasId = this.pages[0].id
        }
        if (this.isRunning) {
          this.startPoll()
        } else {
          this.stopPoll()
        }
      } catch (e) {
        this.$message.error('加载失败：' + (e.response?.data?.detail || e.message))
      } finally {
        this.loading = false
      }
    },
    selectCanvas(p) {
      this.activeCanvasId = p.id
    },
    /** 运行时长展示：<60s 显示秒，否则显示分（避免「生成中 420 秒」这种读起来费劲的文案） */
    fmtElapsed(sec) {
      const s = Math.max(0, Number(sec) || 0)
      if (s < 60) return `${Math.round(s)} 秒`
      const m = Math.floor(s / 60)
      const r = Math.round(s % 60)
      return r ? `${m} 分 ${r} 秒` : `${m} 分`
    },
    /**
     * 提交前先问后端实时运行状态（GET /running/）。
     * 本页 isRunning 依赖 3 秒轮询回填的 proto.status / stage_status，
     * 刚点完那几秒按钮仍可点，连点会重复给同一画布起线程
     * （画布板 ModaoCanvasBoard 早已有这套拦截，本页此前漏了，只能靠后端 409 兜）。
     * 探测失败不阻塞，交给后端 409 兜底。
     */
    async checkRunningBeforeSubmit(pageIds) {
      let state
      try {
        const res = await request({ url: `${this.base()}/${this.protoId}/running/`, method: 'get' })
        state = res.data || {}
      } catch (e) {
        return { ok: true, forceRun: false }
      }
      const runningMap = {}
      for (const r of (state.running_pages || [])) runningMap[String(r.page_id)] = r.elapsed_sec || 0
      const busyIds = pageIds.filter(id => runningMap[String(id)] !== undefined)
      const protoRunning = state.proto_running
      if (!busyIds.length && !protoRunning && state.can_start !== false) {
        return { ok: true, forceRun: false }
      }
      let tip
      if (protoRunning) {
        tip = `该任务正在全量生成中（已运行 ${this.fmtElapsed(protoRunning.elapsed_sec)}），`
          + '全量运行已覆盖所有画布，单独再跑只会重复消耗模型额度。'
      } else if (busyIds.length) {
        const names = busyIds.map(id => {
          const p = this.pages.find(x => x.id === id)
          return p ? (p.page_name || ('P' + p.page_no)) : ('#' + id)
        })
        const maxSec = Math.max(...busyIds.map(id => runningMap[String(id)] || 0))
        tip = `${names.join('、')} 正在生成中（已运行 ${this.fmtElapsed(maxSec)}）。`
          + '同一画布并行跑多份不会更快，只会重复消耗模型额度、产物互相覆盖。'
      } else {
        tip = `任务状态为「${state.status || '运行中'}」，可能仍有线程在跑。`
      }
      try {
        await this.$confirm(
          tip + '若确认原线程已中断（如容器重启），可选择强制重跑。',
          '画布正在运行',
          { type: 'warning', confirmButtonText: '强制重跑', cancelButtonText: '知道了' }
        )
        return { ok: true, forceRun: true }
      } catch (e) {
        return { ok: false, forceRun: false }
      }
    },
    /**
     * 重跑覆盖预警（2026-12-01）：后端 modao_design 会算 is_rerun / rerun_page_count
     * 并写进工作日志，但那是"事后可见"；用户点下去之前并不知道会把已有产物整批覆盖
     * （实测 proto 111 在 26 分钟内对同一画布完整跑了两轮）。
     */
    async confirmOverwrite(pageIds, action) {
      const artifactKey = action === 'design' ? 'page_testpoints_json' : 'page_testcases_json'
      const label = action === 'design' ? '测试点' : '测试用例'
      const hits = []
      for (const id of pageIds) {
        const p = this.pages.find(x => x.id === id)
        if (!p) continue
        const n = this.parseArr(p[artifactKey]).length
        if (n > 0) hits.push({ name: p.page_name || ('P' + p.page_no), n })
      }
      if (!hits.length) return true
      const total = hits.reduce((a, b) => a + b.n, 0)
      const who = hits.length === 1 ? `画布「${hits[0].name}」` : `${hits.length} 个画布`
      try {
        await this.$confirm(
          `${who}已有 ${total} 条${label}，本次是「重新生成」而不是「续跑」，会整批覆盖这些内容。\n\n是否继续？`,
          `将覆盖已有${label}`,
          { type: 'warning', confirmButtonText: '继续重跑', cancelButtonText: '取消' }
        )
        return true
      } catch (e) {
        return false
      }
    },
    /** 提交成功后立刻本地标记运行态：轮询 3 秒后才回填，否则这几秒内按钮还是可点的 */
    markRunningLocal(pageIds, action) {
      const statusMap = {
        struct: 'structuring', clarify: 'clarifying',
        design: 'designing', 'generate-cases': 'designing',
      }
      if (this.proto) this.proto.status = statusMap[action] || 'designing'
      this.pages = this.pages.map(p => (
        pageIds.includes(p.id) ? { ...p, stage_status: 'extracting' } : p
      ))
    },
    async runStage(action) {
      if (this.busy || !this.activeCanvas) return
      const pageIds = [this.activeCanvas.id]
      // ③④依赖①结构化摘要，缺失时先提示（否则需求输入为空，模型容易顺着知识库编无关内容）
      if (['design', 'generate-cases'].includes(action) && !(this.activeCanvas.page_summary || '').trim()) {
        try {
          await this.$confirm(
            `画布「${this.activeCanvas.page_name || '未命名'}」还没有①结构化摘要。\n\n` +
            '继续的话会用「本画布原文 + 已填澄清结论」兜底生成，建议先运行①结构化。仍要继续吗？',
            '该画布尚未结构化',
            { type: 'warning', confirmButtonText: '仍然继续', cancelButtonText: '先去结构化' }
          )
        } catch (e) {
          this.$message.info('已取消：请先运行「① 结构化」')
          return
        }
      }
      const guard = await this.checkRunningBeforeSubmit(pageIds)
      if (!guard.ok) return
      if (!(await this.confirmOverwrite(pageIds, action))) return
      this.busy = true
      try {
        await request({
          url: `${this.base()}/${this.protoId}/${action}/`,
          method: 'post',
          data: { page_ids: pageIds, ...(guard.forceRun ? { force_run: true } : {}) },
        })
        this.markRunningLocal(pageIds, action)
        this.$message.success(`已启动「${this.stageMeta(this.activeCanvas.current_stage, this.activeCanvas.stage_status).label}」独立运行`)
        this.startPoll()
      } catch (e) {
        const st = e.response?.status
        this.$message.error((st === 409 ? '未启动：' : '启动失败：') + (e.response?.data?.detail || e.message))
      } finally {
        this.busy = false
      }
    },
    startPoll() {
      this.stopPoll()
      this.pollTimer = setInterval(() => this.loadDetail(), 3000)
    },
    stopPoll() {
      if (this.pollTimer) {
        clearInterval(this.pollTimer)
        this.pollTimer = null
      }
    },
    goBack() {
      this.$router.push(`/ai-generation/modao-board/${this.protoId}`)
    },
  },
}
</script>

<style scoped lang="scss">
.canvas-pipeline {
  padding: 16px 20px 40px;
  
  .page-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 16px;
    .header-left {
      display: flex;
      align-items: center;
      gap: 12px;
      h2 { margin: 0; font-size: 18px; }
    }
    .proto-title { color: #606266; font-size: 13px; }
  }
  
  .pipeline-layout {
    display: flex;
    gap: 20px;
    min-height: 600px;
  }
  
  .canvas-list-panel {
    width: 280px;
    flex-shrink: 0;
    border: 1px solid #e4e7ed;
    border-radius: 8px;
    background: #fff;
    overflow: hidden;
    
    .panel-header {
      padding: 12px 16px;
      border-bottom: 1px solid #ebeef5;
      h3 { margin: 0 0 8px; font-size: 14px; }
    }
    
    .canvas-list {
      max-height: 700px;
      overflow-y: auto;
    }
    
    .canvas-list-item {
      padding: 12px 16px;
      border-bottom: 1px solid #f0f0f0;
      cursor: pointer;
      transition: background 0.2s;
      
      &:hover { background: #f5f7fa; }
      &.active { background: #ecf5ff; border-left: 3px solid #409eff; }
      
      .item-header {
        display: flex;
        align-items: center;
        gap: 8px;
        margin-bottom: 4px;
        .page-no { font-size: 11px; color: #909399; }
        .page-name { font-weight: 600; font-size: 13px; flex: 1; }
      }
      .item-folder { font-size: 11px; color: #909399; margin-bottom: 6px; }
    }
  }
  
  .pipeline-panel {
    flex: 1;
    border: 1px solid #e4e7ed;
    border-radius: 8px;
    background: #fff;
    padding: 20px;
    overflow-y: auto;
    
    &.empty {
      display: flex;
      align-items: center;
      justify-content: center;
    }
    
    .panel-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 16px;
      h3 { margin: 0; font-size: 16px; }
    }
    
    .stage-actions {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin: 16px 0;
    }
    
    .pipeline-steps {
      margin: 20px 0;
    }
    
    .stage-card {
      margin-bottom: 16px;
      &.stage-current { border: 1px solid #409eff; box-shadow: 0 0 8px rgba(64,158,255,.25); }
      
      .stage-pre {
        white-space: pre-wrap;
        word-break: break-word;
        max-height: 360px;
        overflow: auto;
        background: #fafafa;
        padding: 10px;
        border-radius: 6px;
        font-size: 12px;
        margin: 0;
      }
      
      .sub-block {
        margin-bottom: 12px;
        h5 { margin: 6px 0; color: #409eff; }
      }
    }
  }
}
</style>
