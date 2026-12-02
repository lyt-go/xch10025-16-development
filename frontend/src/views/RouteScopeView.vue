<template>
  <section class="page route-scope-page" data-testid="route-scope-view">
    <header class="page-head">
      <div>
        <h2>路线范围协作 · 受限分区与核对凭据</h2>
        <p class="page-desc">
          迁徙路线新增受限路线分区导出：按协作资格交付可继续核对的路线范围凭据；
          北段位置记录只可按分区分享，完整细范围每轮仅一份有效发放，
          逐点核对必须凭终端已签收的同申请细件编号。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="scope-refresh" type="button" :disabled="loading" @click="reload">
          {{ loading ? '加载中…' : '刷新工作台' }}
        </button>
        <button class="btn ghost" data-testid="scope-reset" type="button" :disabled="running" @click="resetFixture">
          重置场景夹具
        </button>
      </div>
    </header>

    <div v-if="state" class="stat-row">
      <article class="stat-card"><span class="stat-label">协作申请</span><strong class="stat-value">{{ state.counts.applications }}</strong></article>
      <article class="stat-card"><span class="stat-label">本轮有效细范围</span><strong class="stat-value fine">{{ state.counts.current_round_active_fine ?? 0 }}</strong></article>
      <article class="stat-card"><span class="stat-label">范围文件发放</span><strong class="stat-value">{{ state.counts.grants }}</strong></article>
      <article class="stat-card"><span class="stat-label">签收记录</span><strong class="stat-value">{{ state.counts.receipts }}</strong></article>
      <article class="stat-card"><span class="stat-label">核对提交</span><strong class="stat-value">{{ state.counts.checks }}</strong></article>
    </div>

    <div v-if="state?.policy" class="policy-banner">
      <div class="policy-item">
        <b>北段</b>：{{ state.policy.location_record?.north?.mode === 'partition_only' ? '只可按分区分享' : state.policy.location_record?.north?.mode }}
        <span>{{ state.policy.location_record?.north?.rule }}</span>
      </div>
      <div class="policy-item">
        <b>南段</b>：{{ state.policy.location_record?.south?.mode === 'original_permission' ? '按各组原许可照常开放' : '' }}
        <span>{{ state.policy.location_record?.south?.rule }}</span>
      </div>
      <div class="policy-item">
        <b>本轮细范围持有者</b>：
        <span v-if="state.policy.current_fine_holder">
          {{ state.policy.current_fine_holder.group_code }} · {{ state.policy.current_fine_holder.grant_no }}
          （{{ state.policy.current_fine_holder.status }}）
        </span>
        <span v-else>暂无领取</span>
      </div>
    </div>

    <div class="branch-runner">
      <h3>两条分支核对（自动演练题述情形）</h3>
      <div class="branch-buttons">
        <button class="btn primary" data-testid="run-branch-1" type="button" :disabled="running" @click="runBranch(1)">
          分支一：甲已收到完整细件（签收丢失→文件对账→逐点；乙重试）
        </button>
        <button class="btn" data-testid="run-branch-2" type="button" :disabled="running" @click="runBranch(2)">
          分支二：甲实际只收到分区件（细件编号办逐点被拒；乙重试）
        </button>
      </div>
      <div v-if="logs.length" class="log-panel" data-testid="branch-log">
        <div v-for="(line, i) in logs" :key="i" class="log-line" :class="line.ok ? 'log-ok' : 'log-fail'">
          {{ line.ok ? '✓' : '✗' }} {{ line.text }}
        </div>
      </div>
    </div>

    <p v-if="lastMessage" class="last-message" :class="lastOk ? 'msg-ok' : 'msg-fail'" data-testid="scope-message">
      {{ lastMessage }}
    </p>

    <section class="scope-section">
      <h3>协作申请与领取冲突</h3>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr><th>申请编号</th><th>协作组</th><th>核对凭据</th><th>申请精度</th><th>申请时间</th><th>领取结论</th><th>操作</th></tr>
          </thead>
          <tbody>
            <tr v-for="app in state?.applications ?? []" :key="String(app.application_no)" :data-testid="`app-${app.application_no}`">
              <td>{{ app.application_no }}</td>
              <td>{{ app.group_code }}<span v-if="app.reservation_no" class="tag">已预约</span><span v-if="app.field_verification_no" class="tag">已现场核验</span></td>
              <td>{{ app.credential_no }}</td>
              <td>{{ precisionLabel(String(app.requested_precision)) }}</td>
              <td>{{ app.created_at }}</td>
              <td>
                <span v-if="app.claim_outcome" class="outcome" :class="outcomeClass(String(app.claim_outcome.result))">
                  {{ outcomeText(String(app.claim_outcome.result)) }} · {{ app.claim_outcome.grant_no }}
                </span>
                <span v-else class="muted">待领取</span>
              </td>
              <td class="row-actions">
                <button class="link" type="button" :data-testid="`claim-${app.application_no}`" @click="claimApp(String(app.application_no))">领取</button>
                <button class="link" type="button" :data-testid="`retry-${app.application_no}`" @click="retryApp(String(app.application_no))">重试</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="scope-section">
      <h3>实际发到手的范围文件（精度 · 凭据 · 发放时间一致）</h3>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr><th>文件编号</th><th>申请</th><th>协作组</th><th>精度</th><th>状态</th><th>真实发放时间</th><th>签收</th><th>操作</th></tr>
          </thead>
          <tbody>
            <tr v-for="g in state?.grants ?? []" :key="g.grant_no" :data-testid="`grant-${g.grant_no}`"
                :class="{ 'old-grant': g.seeded }">
              <td>{{ g.grant_no }}<span v-if="g.seeded" class="tag old-tag">早前合法旧件</span></td>
              <td>{{ g.application_no }}</td>
              <td>{{ g.group_code }}</td>
              <td><span class="precision-badge" :class="g.precision">{{ g.precision_label || precisionLabel(g.precision) }}</span></td>
              <td>{{ g.status }}</td>
              <td>{{ g.issued_at }}</td>
              <td>{{ g.receipt_no ? g.receipt_no : '—' }}</td>
              <td class="row-actions">
                <a class="link" :href="scopeApi.fileUrl(g.grant_no, 'json')" target="_blank" rel="noreferrer">JSON</a>
                <a class="link" :href="scopeApi.fileUrl(g.grant_no, 'csv')" target="_blank" rel="noreferrer">CSV</a>
                <button class="link" type="button" :disabled="g.status === 'signed'" @click="signGrant(g)">文件核对签收</button>
                <button class="link" type="button" @click="useForCheck(g)">用于核对</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="scope-section">
      <h3>登记下一次核对（只能按实际签收文件的精度提交）</h3>
      <form class="check-form" @submit.prevent="submitCheck">
        <label>核对类型
          <select v-model="checkForm.check_type" data-testid="check-type">
            <option value="逐点核对">逐点核对（仅已签收细件）</option>
            <option value="分区核对">分区核对（已签收分区/细件）</option>
          </select>
        </label>
        <label>范围文件编号
          <input v-model="checkForm.file_no" list="grant-nos" data-testid="check-file-no" placeholder="SCOPE-FINE-… / SCOPE-PART-…" />
          <datalist id="grant-nos">
            <option v-for="g in state?.grants ?? []" :key="g.grant_no" :value="g.grant_no"></option>
          </datalist>
        </label>
        <label>申请编号<input v-model="checkForm.application_no" data-testid="check-app-no" placeholder="APP-…" /></label>
        <label>协作组<input v-model="checkForm.group_code" data-testid="check-group" placeholder="甲组 / 乙组 / GA / GB" /></label>
        <label>位置记录 id（逗号分隔，逐点）<input v-model="checkForm.location_ids" data-testid="check-loc-ids" placeholder="1,2,3" /></label>
        <button class="btn primary" type="submit" data-testid="submit-check">提交核对</button>
      </form>
      <div class="table-scroll">
        <table class="data-table">
          <thead><tr><th>核对单号</th><th>类型</th><th>协作组</th><th>依据文件</th><th>精度</th><th>状态</th><th>时间</th></tr></thead>
          <tbody>
            <tr v-for="c in state?.checks ?? []" :key="c.check_no">
              <td>{{ c.check_no }}</td><td>{{ c.check_type }}</td><td>{{ c.group_code }}</td>
              <td>{{ c.grant_no }}</td><td>{{ c.precision }}</td><td>{{ c.status }}</td><td>{{ c.created_at }}</td>
            </tr>
            <tr v-if="!(state?.checks?.length)"><td colspan="7" class="empty-state">暂无核对提交</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="scope-section">
      <h3>协作审计轨迹（回看甲乙各自申请与发放）</h3>
      <div class="table-scroll audit-scroll">
        <table class="data-table">
          <thead><tr><th>时间</th><th>动作</th><th>主体</th><th>明细</th></tr></thead>
          <tbody>
            <tr v-for="(ev, i) in (state?.audit ?? []).slice().reverse()" :key="i">
              <td>{{ ev.ts }}</td><td>{{ ev.action }}</td><td>{{ ev.actor }}</td><td>{{ JSON.stringify(ev.detail) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <footer class="page-foot">
      <span>路线范围协作工作台 · 数据持久化于后端 sqlite（rs_* 表）</span>
      <span v-if="lastMessage" :class="lastOk ? 'msg-ok' : 'msg-fail'">{{ lastMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { scopeApi, type ScopeGrant, type ScopeState } from '@/api/routeScope'

type LogLine = { ok: boolean; text: string }

const state = ref<ScopeState | null>(null)
const loading = ref(false)
const running = ref(false)
const logs = ref<LogLine[]>([])
const lastMessage = ref('')
const lastOk = ref(true)
const checkForm = ref({ check_type: '逐点核对', file_no: '', application_no: '', group_code: '甲组', location_ids: '1,2,3' })

function precisionLabel(p: string): string {
  if (p === 'fine') return '细范围（逐点）'
  if (p === 'partition') return '分区'
  return p
}
function outcomeText(code: string): string {
  return { fine_allocated: '细范围已发放', partition_conflict: '冲突→北段分区', partition_entitlement: '资格不足→分区', partition_export: '分区导出', idempotent_replay: '幂等重放' }[code] || code
}
function outcomeClass(code: string): string {
  if (code === 'fine_allocated') return 'outcome-fine'
  if (code.startsWith('partition')) return 'outcome-part'
  return 'outcome-other'
}

async function reload(): Promise<void> {
  loading.value = true
  try {
    state.value = await scopeApi.state()
  } catch (e) {
    lastOk.value = false
    lastMessage.value = `状态读取失败：${e instanceof Error ? e.message : String(e)}`
  } finally {
    loading.value = false
  }
}

async function resetFixture(): Promise<void> {
  running.value = true
  logs.value = []
  try {
    state.value = await scopeApi.reset()
    lastOk.value = true
    lastMessage.value = '场景夹具已重置：甲/乙/丙申请与早前旧细件恢复初始状态'
  } catch (e) {
    lastOk.value = false
    lastMessage.value = `重置失败：${e instanceof Error ? e.message : String(e)}`
  } finally {
    running.value = false
  }
}

function showResult(r: { ok?: boolean; message?: string; code?: string }, ok?: boolean): void {
  lastOk.value = ok === undefined ? Boolean(r.ok) : ok
  lastMessage.value = r.message || (r.ok ? '操作完成' : `操作被拒绝（${r.code ?? '未知'}）`)
}

async function claimApp(appNo: string): Promise<void> {
  try {
    const r = await scopeApi.claim({ application_no: appNo })
    showResult(r)
    await reload()
  } catch (e) {
    lastOk.value = false
    lastMessage.value = `领取失败：${e instanceof Error ? e.message : String(e)}`
  }
}

async function retryApp(appNo: string): Promise<void> {
  try {
    const r = await scopeApi.retry(appNo)
    showResult(r)
    await reload()
  } catch (e) {
    lastOk.value = false
    lastMessage.value = `重试失败：${e instanceof Error ? e.message : String(e)}`
  }
}

async function signGrant(g: ScopeGrant): Promise<void> {
  try {
    const r = await scopeApi.confirmReceipt({ file_no: g.grant_no, checksum: g.checksum })
    showResult(r)
    await reload()
  } catch (e) {
    lastOk.value = false
    lastMessage.value = `签收核对失败：${e instanceof Error ? e.message : String(e)}`
  }
}

function useForCheck(g: ScopeGrant): void {
  checkForm.value.file_no = g.grant_no
  checkForm.value.application_no = g.application_no ?? ''
  checkForm.value.group_code = g.group_code === 'GA' ? '甲组' : g.group_code === 'GB' ? '乙组' : g.group_code
  checkForm.value.check_type = g.precision === 'fine' ? '逐点核对' : '分区核对'
}

async function submitCheck(): Promise<void> {
  const ids = checkForm.value.location_ids.split(',').map((s) => Number(s.trim())).filter((n) => Number.isInteger(n) && n > 0)
  try {
    const r = await scopeApi.submitCheck({
      check_type: checkForm.value.check_type,
      file_no: checkForm.value.file_no,
      application_no: checkForm.value.application_no,
      group_code: checkForm.value.group_code,
      location_entry_ids: ids,
    })
    showResult(r)
    await reload()
  } catch (e) {
    lastOk.value = false
    lastMessage.value = `核对提交失败：${e instanceof Error ? e.message : String(e)}`
  }
}

type Step = { name: string; cond: boolean; detail?: string }
function logStep(step: Step): void {
  logs.value.push({ ok: step.cond, text: `${step.name}${step.detail ? ` — ${step.detail}` : ''}` })
}

async function runBranch(branch: 1 | 2): Promise<void> {
  running.value = true
  logs.value = []
  try {
    await scopeApi.reset()
    const appA = 'APP-JIA-CO-20261202-01'
    const appB = 'APP-YI-CO-20261202-02'

    if (branch === 1) {
      const c1 = await scopeApi.claim({ application_no: appA, idempotency_key: 'UI-B1-A-1' })
      const fsA = c1.grant?.grant_no ?? ''
      logStep({ name: '甲首次领取细范围', cond: c1.ok && c1.code === 'fine_allocated' && c1.file?.precision === 'fine', detail: fsA })
      const c1b = await scopeApi.claim({ application_no: appA, idempotency_key: 'UI-B1-A-1' })
      logStep({ name: '首笔响应丢失后同键重试→同一份发放', cond: c1b.grant?.grant_no === fsA && c1b.replayed === true, detail: c1b.grant?.grant_no })
      const rc = await scopeApi.confirmReceipt({ file_no: fsA, checksum: c1.file?.checksum, confirmed_by: '甲终端' })
      logStep({ name: '甲用收到的细件核对签收', cond: rc.ok && rc.verified_precision === 'fine', detail: rc.receipt?.receipt_no })
      const chk = await scopeApi.submitCheck({ check_type: '逐点核对', file_no: fsA, application_no: appA, group_code: '甲组', location_entry_ids: [1, 2, 3] })
      logStep({ name: '甲提交逐点核对成功', cond: chk.ok === true, detail: chk.check?.check_no })
      const rb = await scopeApi.retry(appB)
      const pbB = rb.grant?.grant_no ?? ''
      logStep({ name: '乙从原申请重试→冲突仅得北段分区', cond: rb.code === 'partition_conflict' && rb.file?.precision === 'partition', detail: pbB })
      const rcb = await scopeApi.confirmReceipt({ file_no: pbB, checksum: rb.file?.checksum, confirmed_by: '乙终端' })
      logStep({ name: '乙签收分区件', cond: rcb.ok === true })
      const bchk = await scopeApi.submitCheck({ check_type: '分区核对', file_no: pbB, application_no: appB, group_code: '乙组' })
      logStep({ name: '乙办理分区核对成功', cond: bchk.ok === true, detail: bchk.check?.check_no })
      const bdeny = await scopeApi.submitCheck({ check_type: '逐点核对', file_no: pbB, application_no: appB, group_code: '乙组' })
      logStep({ name: '乙用分区件办逐点被拒（精度相符性）', cond: bdeny.ok === false && bdeny.code === 'PRECISION_MISMATCH', detail: bdeny.code })
      const st = await scopeApi.state()
      const old = st.grants.find((g) => g.grant_no === 'SCOPE-FINE-20260618-JIA-01')
      logStep({ name: '早前旧细件真实时间与精度保留', cond: !!old && old.issued_at.startsWith('2026-06-18') && old.precision === 'fine', detail: old?.issued_at })
      const fineCount = st.counts.current_round_active_fine ?? 0
      logStep({ name: '本轮有效细范围发放仅一份', cond: fineCount === 1, detail: `count=${fineCount}` })
      lastOk.value = logs.value.every((l) => l.ok)
      lastMessage.value = `分支一演练完成：${logs.value.filter((l) => l.ok).length}/${logs.value.length} 步符合预期`
    } else {
      const ca = await scopeApi.claim({ application_no: appA, idempotency_key: 'UI-B2-A-1' })
      const fsA = ca.grant?.grant_no ?? ''
      logStep({ name: '甲申请生成细件记录（尚未签收）', cond: ca.code === 'fine_allocated' && ca.grant?.status === 'issued', detail: fsA })
      const dp = await scopeApi.deliverPartition({ group_code: '甲组' })
      const paA = dp.grant?.grant_no ?? ''
      logStep({ name: '甲终端实际取得分区件', cond: dp.ok && dp.file?.precision === 'partition', detail: paA })
      const rcp = await scopeApi.confirmReceipt({ file_no: paA, checksum: dp.file?.checksum, confirmed_by: '甲终端' })
      logStep({ name: '甲签收的是分区件', cond: rcp.ok && rcp.verified_precision === 'partition' })
      const denyFine = await scopeApi.submitCheck({ check_type: '逐点核对', file_no: fsA, application_no: appA, group_code: '甲' })
      logStep({ name: '甲用同申请细件编号办逐点被拒（生成≠收到）', cond: denyFine.ok === false && denyFine.code === 'FINE_NOT_RECEIVED', detail: denyFine.code })
      const denyPart = await scopeApi.submitCheck({ check_type: '逐点核对', file_no: paA, application_no: appA, group_code: '甲' })
      logStep({ name: '甲用分区件办逐点被拒（精度不符）', cond: denyPart.ok === false && denyPart.code === 'PRECISION_MISMATCH', detail: denyPart.code })
      const pchk = await scopeApi.submitCheck({ check_type: '分区核对', file_no: paA, application_no: appA, group_code: '甲组' })
      logStep({ name: '甲凭分区件办理分区核对成功', cond: pchk.ok === true, detail: pchk.check?.check_no })
      const rb = await scopeApi.retry(appB)
      const pbB = rb.grant?.grant_no ?? ''
      logStep({ name: '乙重试仍只得到分区（不因甲缺签收而补发细件）', cond: rb.code === 'partition_conflict' && rb.file?.precision === 'partition', detail: pbB })
      const st = await scopeApi.state()
      const fine = st.grants.filter((g) => g.round_key === 'JR2026-CO-REVIEW' && g.precision === 'fine' && ['issued', 'downloaded', 'received', 'signed'].includes(g.status))
      logStep({ name: '本轮细范围发放仍只有甲那一份', cond: fine.length === 1 && fine[0]?.grant_no === fsA, detail: fine.map((g) => g.grant_no).join(',') })
      const bdl = await scopeApi.confirmReceipt({ file_no: pbB, checksum: rb.file?.checksum })
      await scopeApi.submitCheck({ check_type: '分区核对', file_no: pbB, application_no: appB, group_code: '乙组' })
      logStep({ name: '乙分区核对可办理（签收结果正常）', cond: bdl.ok === true })
      lastOk.value = logs.value.every((l) => l.ok)
      lastMessage.value = `分支二演练完成：${logs.value.filter((l) => l.ok).length}/${logs.value.length} 步符合预期`
    }
    await reload()
  } catch (e) {
    lastOk.value = false
    lastMessage.value = `分支演练中断：${e instanceof Error ? e.message : String(e)}`
  } finally {
    running.value = false
  }
}

onMounted(reload)
</script>

<style scoped>
.route-scope-page h2 { margin: 0; }
.stat-row { display: flex; gap: 10px; margin: 12px 0; flex-wrap: wrap; }
.stat-value.fine { color: #b45309; }
.policy-banner {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 8px;
  margin: 10px 0 16px;
  padding: 12px 14px;
  background: #f1f5f9;
  border: 1px solid #d8dee6;
  border-radius: 8px;
  font-size: 13px;
  color: #334155;
}
.policy-item b { color: #175849; margin-right: 6px; }
.policy-item span { color: #64748b; font-size: 12px; }
.branch-runner {
  background: #fff;
  border: 1px solid var(--border, #d8dee6);
  border-radius: 8px;
  padding: 14px 16px;
  margin-bottom: 14px;
}
.branch-runner h3, .scope-section h3 { margin: 0 0 10px; font-size: 15px; color: #1f2937; }
.branch-buttons { display: flex; gap: 10px; flex-wrap: wrap; }
.log-panel {
  margin-top: 12px;
  max-height: 260px;
  overflow: auto;
  background: #0f172a;
  color: #d1fae5;
  border-radius: 6px;
  padding: 10px 12px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  line-height: 1.7;
}
.log-line.log-fail { color: #fca5a5; }
.last-message { font-size: 13px; margin: 6px 0 12px; }
.msg-ok { color: #166534; }
.msg-fail { color: #991b1b; }
.scope-section { margin: 18px 0; background: transparent; }
.table-scroll { overflow-x: auto; }
.tag {
  display: inline-block;
  margin-left: 6px;
  padding: 0 6px;
  border-radius: 10px;
  background: #e0e7ff;
  color: #3730a3;
  font-size: 11px;
}
.old-tag { background: #fef3c7; color: #92400e; }
.old-grant { background: #fffbeb; }
.muted { color: #94a3b8; }
.outcome { font-size: 12px; font-weight: 600; }
.outcome-fine { color: #166534; }
.outcome-part { color: #92400e; }
.outcome-other { color: #475569; }
.precision-badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 12px; }
.precision-badge.fine { background: #dcfce7; color: #166534; }
.precision-badge.partition { background: #fef3c7; color: #92400e; }
.row-actions { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
.check-form {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 10px;
  align-items: end;
  background: #fff;
  border: 1px solid var(--border, #d8dee6);
  border-radius: 8px;
  padding: 12px 14px;
  margin-bottom: 12px;
}
.check-form label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: #50665e; }
.check-form input, .check-form select {
  padding: 6px 8px;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  font-size: 13px;
}
.audit-scroll { max-height: 320px; overflow-y: auto; }
.empty-state { text-align: center; color: #94a3b8; padding: 16px; }
</style>
