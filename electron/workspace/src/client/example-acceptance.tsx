import { useSyncExternalStore } from 'react'
import type { Preview } from '../types.ts'
import { uploadFile, type LibraryCall } from './library-transfer.ts'
import css from './tools.module.css'

export type Sample = { file: File; columns: string[]; header: number; sheet: number }
type Copy = (zh: string, en: string) => string
type Report = { state: string; kind?: string; hint?: string; expected?: number; actual?: number
  first?: number[]; columns?: [number,number][]; extra?: number; missing?: number }
type Difference = { row: number; column: number; expected: string | null; actual: string | null }
type Trial = { differences?: Difference[]; samples: Sample[]; order: number | "ordered" | "unordered"; revision?: string; report?: Report; running?: boolean }
const trials = new Map<string, Trial>()
const listeners = new Set<() => void>()
function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}
export function remember(session: string, trial?: Trial) {
  if (trial) trials.set(session, trial)
  else trials.delete(session)
  for (const listener of listeners) listener()
}

function describe(r: Report, t: Copy) {
  switch (r.state) {
    case 'passed': return t('示例数据一致，共 '+r.actual+' 行','Sample matched, '+r.actual+' rows')
    case 'executed': return t('运行成功，未提供期望结果','Ran successfully without expected output')
    case 'ambiguous': return t('匹配列有空值或重复，请更换匹配方式。','Blank or duplicate keys. Choose another comparison.')
    case 'unavailable': return t('无法完成验收，请检查文件并重试。','Could not check the example. Check the files and retry.')
    case 'input': return r.hint
    case 'unsupported': return t('该工具或表格暂不支持自动验收，请手动试用。','Try manually. This tool or table is unsupported.')
    case 'stale': return t('草稿已变化，请刷新预览再验收。','Refresh the changed preview and check again.')
    case 'mismatch': {
      if (r.kind === 'missing') return t('未生成结果文件','Missing output file')
      if (r.kind === 'format') return t('输出文件类型不一致','Output format differs')
      if (r.kind === 'structure') return t('工作表、列名或列顺序不一致','Sheet, columns or column order differ')
      const counts = t('期望 '+r.expected+' 行，实际 '+r.actual+' 行','Expected '+r.expected+' rows, got '+r.actual)
      if (r.kind === 'rows') return counts + t('，缺少 '+r.missing+' 行，多出 '+r.extra+' 行',' · missing '+r.missing+', extra '+r.extra)
      return counts + (r.first ? t('，首处差异在期望表第 '+r.first[0]+' 行第 '+r.first[1]+' 列',' · first difference at expected row '+r.first[0]+', column '+r.first[1]) : '')
    }
    default: return t('示例运行失败，请检查处理逻辑。','Example failed. Check the processing logic.')
  }
}

export function Acceptance({ refresh, session, preview, t, call, run, repair, disabled, stale }: {
  refresh: () => Promise<Preview | undefined>
  session: string; preview: Preview; t: Copy; call: LibraryCall; run: LibraryCall
  repair: (reason: string) => Promise<void>; disabled: boolean; stale: boolean
}) {
  const trial = useSyncExternalStore(subscribe, () => trials.get(session))
  if (!trial) return null
  const { samples, order, running } = trial
  const report = stale ? {state:'stale'} : trial.revision === preview.revision ? trial.report : undefined
  const needsRefresh = report?.state === 'stale'
  const check = async () => {
    if (running || trials.get(session) !== trial || !window.confirm(t(
      '运行一次当前草稿的业务接口？仅将输入副本交给工具。临时数据目录不能隔离任意 Python 代码，请仅运行可信草稿。',
      'Run this draft once with a copy of the input? Temporary storage cannot sandbox Python code. Run only trusted drafts.'))) return
    const pending = { samples, order, running: true, revision: preview.revision }
    remember(session, pending)
    const items: {ticket:string; header:number; sheet:number}[] = []
    let result: Report
    let differences: Difference[] = []
    try {
      if (needsRefresh) {
        const fresh = await refresh()
        if (trials.get(session) !== pending) return
        if (!fresh || fresh.project !== preview.project || fresh.name !== preview.name) {
          remember(session, {...trial, report:{state:'stale'}, revision:preview.revision})
          return
        }
        pending.revision = fresh.revision
      }
      for (const {file, header, sheet} of samples) {
        const ticket = await uploadFile(call, file, /\.xlsx$/i.test(file.name) ? 'xlsx' : 'csv')
        items.push({ticket,header,sheet})
      }
      const {detailTicket, ...summary} = JSON.parse(await run('workspace.accept_example', {
        session, revision: pending.revision, items, confirmed: true, order,
      }))
      result = summary
      if (detailTicket) {
        try {
          differences = JSON.parse(await call('example_differences', {session, revision:pending.revision, ticket:detailTicket})).details
        } catch { /* Keep the summary if the local preview expired. */ }
      }
    } catch { result = {state:'unavailable'} }
    finally { await Promise.all(items.map(({ticket})=>call('discard',{ticket}).catch(()=>undefined))) }
    if (trials.get(session) === pending) remember(session, {...pending, running:false, report:result, differences})
  }
  const details = report && describe(report,t)
  const rows = report?.state === 'mismatch' ? trial.differences : undefined
  const cell = (value: string | null) => value === null ? <em>{t('缺失','Missing')}</em> : value === '' ? <em>{t('空值','Blank')}</em> : value
  return <div className={css.acceptance}>
    <div>{samples.map(s=>s.file.name).join(' → ')}</div>
    {samples[1] && <label>{t('比较方式','Compare by')} <select disabled={running} value={order}
      onChange={e=>{const v=e.target.value; remember(session,{samples, order:v==='ordered'||v==='unordered'?v:Number(v)})}}>
      <option value="ordered">{t('按行顺序','Row order')}</option>
      <option value="unordered">{t('忽略行顺序，保留重复次数','Ignore order, count duplicates')}</option>
      {samples[1].columns.map((name,i)=><option key={i} value={i+1}>{t('按唯一列 ','Unique key ')}{name}</option>)}
    </select></label>}
    <div role="status">{running ? t('正在验收…','Checking…') : details}</div>
    {!!(report?.columns?.length || rows?.length) && <details><summary>{t('查看差异','View differences')}</summary>
      {report?.columns?.map(([col,n])=><div key={col}>{t('第 '+col+' 列有 '+n+' 处差异','Column '+col+' has '+n+' differences')}</div>)}
      {!!rows?.length && <>
        <div>{t('仅本地显示前 20 处，每项最多 120 字。AI 只接收脱敏摘要。','Local only, up to 20 differences and 120 characters per value. AI receives only a redacted summary.')}</div>
        <table><thead><tr><th>{t('位置','Location')}</th><th>{t('期望值','Expected')}</th><th>{t('实际值','Actual')}</th></tr></thead>
          <tbody>{rows.map(({row,column,expected,actual},i)=><tr key={i}>
            <th scope="row">{!row ? t('工作表','Sheet') : (expected === null ? t('实际','Actual ') : t('期望','Expected ')) + t('第 '+row+' 行第 '+column+' 列','row '+row+', column '+column)}</th>
            <td>{cell(expected)}</td><td>{cell(actual)}</td>
          </tr>)}</tbody>
        </table>
      </>}
    </details>}
    <button className={css.previewButton} disabled={disabled||running} onClick={()=>void check()}>{needsRefresh?t('刷新并重新验收','Refresh and check again'):report?t('重新验收','Check again'):t('开始验收','Check example')}</button>
    {report && ['mismatch','failed'].includes(report.state) && <button className={css.previewButton} disabled={disabled||running}
      onClick={()=>void repair(t('示例验收未通过。','Example check failed. ')+details+t(' 请先读取当前工具和应用记忆，保留已确认规则。不要针对样例硬编码、修改验收标准或擅自改变记忆。',' Read current tool and memory. Preserve rules and criteria. Do not hardcode samples.'))}>{t('让 AI 修复','Ask AI to repair')}</button>}
    <button className={css.previewButton} disabled={running} onClick={()=>remember(session)}>{t('移除示例','Remove sample')}</button>
  </div>
}
