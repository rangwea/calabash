import type { Sample } from './example-acceptance.tsx'
import { useEffect, useRef, useState } from 'react'
import { maxArchiveBytes, uploadFile, type LibraryCall } from './library-transfer.ts'
import { exampleSummary, type Analysis } from './example-analysis.ts'
import css from './tools.module.css'

type Copy = (zh: string, en: string) => string
type Selection = { columns?: string[]; file?: File | undefined; sheet: number; header: number; sheets?: string[] | undefined }
const blank = (): Selection => ({ sheet: 0, header: 0 })

type Props = { t: Copy; call: LibraryCall; send: (message: string, samples?: Sample[]) => Promise<void>; compact?: boolean; disabled?: boolean }
export function ExampleButton(props: Props) {
  const [open, setOpen] = useState(false)
  const label = props.t('从示例创建', 'Create from example')
  const hint = props.compact ? props.t('参考表格示例创建或修改工具', 'Create or edit with sample tables') : label
  return <>
    <button type="button" disabled={props.disabled} className={props.compact ? css.exampleIcon : css.exampleStart} title={hint} aria-label={hint} onClick={() => setOpen(true)}>
      <svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M10 10v10M3 15h18"/></svg>
      {!props.compact && label}
    </button>
    {open && <ExampleDialog {...props} close={() => setOpen(false)} />}
  </>
}

function ExampleDialog({ t, call, send, compact, close }: Props & { close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [items, setItems] = useState<Selection[]>([blank()])
  const [summary, setSummary] = useState<string | null>(null)
  const [retain, setRetain] = useState(false)
  const [goal, setGoal] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => { dialog.current?.showModal() }, [])
  const update = (next: Selection[]) => { setItems(next); setSummary(null); setError('') }
  const change = (i: number, item: Selection) => update(items.map((v, n) => i === n ? item : v))
  const analyze = async () => {
    const uploads: {ticket: string; sheet: number; header: number}[] = []
    setBusy(true); setError('')
    try {
      for (const {file, sheet, header} of items) {
        if (!file || !/\.(xlsx|csv)$/i.test(file.name) || !file.size || file.size > maxArchiveBytes) throw new Error()
        const ticket = await uploadFile(call, file, /\.xlsx$/i.test(file.name) ? 'xlsx' : 'csv')
        uploads.push({ ticket, sheet, header })
      }
      const result: Analysis = JSON.parse(await call('analyze_examples', {items: uploads}))
      if (result.tables?.length !== items.length) throw new Error('Incomplete analysis')
      setItems(items.map((item, i) => {
        const table = result.tables[i]!
        return { ...item, columns: table.columns?.map(c=>c.name) ?? [], sheets: table.sheets, header: table.header }
      }))
      if (result.tables.some(v => v.oversize)) {
        setError(t('工作表超出分析范围。请选择其他工作表或缩小样例。', 'Sheet exceeds limits. Choose a different sheet or a smaller sample.'))
        return
      }
      if (result.tables.some(v => v.empty)) {
        setError(t('未找到表头，请切换工作表或调整表头行。', 'No header found. Choose another sheet or header row.'))
        return
      }
      const task = compact ? t('结合当前对话，根据示例创建或修改工具。', 'Use the examples to create or update the tool in this conversation.') : t('请根据示例新建一个可重复使用的工具。', 'Create a reusable tool from these examples.')
      setSummary([task, t('重要规则有歧义时先问我，只将确认的长期规则写入应用记忆。', 'Ask about ambiguous rules. Keep only confirmed long-term rules in application memory.'), retain ? t('为本地示例验收登记 tool.json 的 example.operation，复用页面真实文件处理接口。', 'Declare example.operation in tool.json for the same real processing endpoint as the UI.') : '', goal.trim(), exampleSummary(result, t)].filter(Boolean).join('\n\n'))
    } catch {
      setError(t('无法分析。请检查文件格式、大小和表头，或用较小的未加密样例重试。', 'Check the file type, size and header, or retry with a smaller unencrypted example.'))
    } finally {
      await Promise.all(uploads.map(({ticket}) => call('discard', {ticket}).catch(() => undefined)))
      setBusy(false)
    }
  }
  const submit = async () => {
    if (busy || !summary?.trim() || summary.length > 12000) return
    setBusy(true); setError('')
    try { await send(summary, retain ? items.map(({file,header,sheet,columns})=>({file:file!,header,sheet,columns:columns ?? []})) : undefined); close() }
    catch { setError(t('请检查会话和模型，确认消息是否已发送后再重试。', 'Check the conversation and model before retrying.')); setBusy(false) }
  }
  return <dialog ref={dialog} className={css.examples} aria-label={t('表格示例', 'Sample tables')} onKeyDown={e => e.stopPropagation()} onPaste={e => e.stopPropagation()} onCancel={e => busy ? e.preventDefault() : close()}>
    <h3>{t('表格示例', 'Sample tables')}</h3>
    <fieldset disabled={busy}>
      <div className={css.exampleModes}>{[t('参考一个文件', 'One file'), t('对比处理前后', 'Before and after')].map((mode, i) =>
        <button type="button" key={i} aria-pressed={items.length === i+1} onClick={() => { if (items.length !== i+1) update(i ? [...items, blank()] : items.slice(0, 1)) }}>{mode}</button>)}</div>
      <p>{t('仅在本机分析 .xlsx 和 .csv，每份最多 8 MiB、2 万行、64 列、20 万个单元格。', 'Local .xlsx and .csv analysis. Up to 8 MiB, 20,000 rows, 64 columns and 200,000 cells per file.')}</p>
      {items.map((item, i) => <div className={css.exampleFile} key={i}>
        <label>{i ? t('处理后', 'After') : items.length === 2 ? t('处理前', 'Before') : t('输入文件', 'Input file')}
          <input type="file" accept=".xlsx,.csv" onChange={e => change(i, {...blank(), file:e.target.files?.[0]})}/></label>
        {item.sheets && <label>{t('工作表', 'Sheet')}<select value={item.sheet} onChange={e => change(i, {...item, sheet:Number(e.target.value), header:0})}>
          {item.sheets.map((name, j) => <option key={j} value={j}>{name}</option>)}</select></label>}
        <label>{t('表头行', 'Header row')}<input type="number" min={1} max={20000} placeholder={t('自动', 'Auto')} value={item.header || ''} onChange={e => change(i, {...item, header:Number(e.target.value)})}/></label>
      </div>)}
      {summary === null && <label className={css.keepSample}><input type="checkbox" checked={retain} onChange={e=>setRetain(e.target.checked)}/>{t('本次会话保留示例供验收，退出后释放。运行前需确认。','Keep samples in memory for this session until exit. Confirm before running.')}</label>}
      {summary === null ? <label>{t('你想做什么？（可选）', 'What should the tool do? (optional)')}<textarea rows={2} maxLength={2000} value={goal} onChange={e => setGoal(e.target.value)}/></label> :
        <label>{t('即将发送的消息 · 可编辑', 'Message to send · editable')}
          <textarea rows={11} spellCheck={false} value={summary} onChange={e => setSummary(e.target.value)} />
          <small>{t('请核对表头和敏感字段。只发送上方文字，不附原文件。', 'Check headers and sensitive fields. Only the text above will be sent.')} {summary.length}/12000</small>
        </label>}
    </fieldset>
    {error && <p role="alert">{error}</p>}
    <footer><button type="button" disabled={busy} onClick={close}>{t('取消', 'Cancel')}</button>
      {summary !== null && <button type="button" disabled={busy} onClick={() => setSummary(null)}>{t('返回', 'Back')}</button>}
      <button type="button" disabled={busy || (summary !== null ? !summary.trim() || summary.length > 12000 : items.some(i => !i.file))} onClick={summary !== null ? submit : analyze}>
        {busy ? t('处理中…', 'Working…') : summary === null ? t('本地分析', 'Analyze locally') : compact ? t('发送到当前对话', 'Send to this chat') : t('新建对话并发送', 'Send in new chat')}
      </button>
    </footer>
  </dialog>
}
