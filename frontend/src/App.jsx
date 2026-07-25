import { useEffect, useMemo, useState } from 'react'
import './App.css'

const API = 'http://127.0.0.1:8000/api'
const EXAMPLES = [
  { label: '本地登录', url: 'http://127.0.0.1:8000/demo/login.html', goal: '测试登录链路：验证账号和密码必填；使用授权测试账号完成登录；验证重复提交被阻止。', credentials: { username: 'demo-user', password: 'demo-password' } },
  { label: '百度搜索', url: 'https://www.baidu.com', goal: '打开百度首页，在搜索框输入“AI QA Agent”，点击搜索，验证搜索结果页可正常展示；再验证空关键词提交和连续搜索。' },
  { label: '维基百科搜索', url: 'https://zh.wikipedia.org', goal: '打开维基百科首页，搜索“人工智能”，验证进入条目或搜索结果页面；再验证连续搜索不会导致页面异常。' },
]

function Badge({ children, tone = 'neutral' }) { return <span className={`badge ${tone}`}>{children}</span> }

function App() {
  const [targetUrl, setTargetUrl] = useState(EXAMPLES[0].url)
  const [goal, setGoal] = useState(EXAMPLES[0].goal)
  const [credentials, setCredentials] = useState({ username: '', password: '', allowSubmit: true, allowTermsConsent: true })
  const [manualAssist, setManualAssist] = useState(false)
  const [analysis, setAnalysis] = useState(null)
  const [cases, setCases] = useState([])
  const [selected, setSelected] = useState(new Set())
  const [run, setRun] = useState(null)
  const [dashboard, setDashboard] = useState(null)
  const [dashboardLoading, setDashboardLoading] = useState(false)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [traceQuery, setTraceQuery] = useState('')
  const [traceResult, setTraceResult] = useState(null)
  const selectedCases = useMemo(() => cases.filter(item => selected.has(item.id)), [cases, selected])

  const loadDashboard = async () => {
    setDashboardLoading(true)
    try {
      const response = await fetch(`${API}/dashboard`, { cache: 'no-store' })
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || '刷新看板失败')
      setDashboard(data)
    } catch (err) { setError(err.message) } finally { setDashboardLoading(false) }
  }
  useEffect(() => { loadDashboard() }, [])
  const applyExample = example => { setTargetUrl(example.url); setGoal(example.goal); if (example.credentials) setCredentials({ ...credentials, ...example.credentials }); setCases([]); setAnalysis(null); setRun(null); setError(''); generate(example.url, example.goal) }
  const generate = async (url = targetUrl, requirement = goal) => {
    setBusy('generate'); setError(''); setRun(null)
    try {
      const response = await fetch(`${API}/test-cases/generate`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, cache: 'no-store', body: JSON.stringify({ url, requirement }) })
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || '生成测试计划失败')
      setAnalysis({ ...data.analysis, source: data.source, plannerError: data.plannerError }); setCases(data.cases); setSelected(new Set(data.cases.map(item => item.id)))
    } catch (err) { setError(`无法生成任务计划：${err.message}`) } finally { setBusy('') }
  }
  const toggleCase = id => setSelected(previous => { const next = new Set(previous); next.has(id) ? next.delete(id) : next.add(id); return next })
  const execute = async () => {
    if (!selectedCases.length) return setError('请至少选择一条测试用例。')
    setBusy('run'); setError(''); setRun(null)
    try {
      const response = await fetch(`${API}/test-runs`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ url: targetUrl, cases: selectedCases, credentials, headless: !manualAssist, manualAssist }) })
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || '执行失败')
      setRun(data); setTraceQuery(data.traceId); loadDashboard()
    } catch (err) { setError(err.message) } finally { setBusy('') }
  }
  const lookupTrace = async () => {
    const traceId = traceQuery.trim()
    if (!traceId) return setError('请输入 Trace ID。')
    setError(''); setTraceResult(null)
    try {
      const response = await fetch(`${API}/traces/${encodeURIComponent(traceId)}`)
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || '查询 Trace 失败')
      setTraceResult(data)
    } catch (err) { setError(err.message) }
  }
  const toneFor = status => status === 'passed' ? 'green' : status === 'manual_review' ? 'orange' : 'red'
  const labelFor = status => status === 'passed' ? 'PASS' : status === 'manual_review' ? 'REVIEW' : 'FAIL'

  return <main className="app-shell">
    <header className="topbar"><div><p className="eyebrow">AUTONOMOUS QUALITY ENGINEERING</p><h1>AI QA Agent</h1></div><div className="status"><i /> 任务驱动模式 <span>FastAPI + Playwright</span></div></header>
    <section className="hero"><div><Badge tone="purple">业务链路测试</Badge><h2>测试计划与证据</h2></div><div className="flow"><span>1 目标</span><b>→</b><span>2 计划</span><b>→</b><span>3 执行</span><b>→</b><span>4 证据</span></div></section>
    {error && <div className="alert"><strong>提示：</strong>{error}</div>}
    <section className="workspace">
      <article className="panel requirement-panel"><div className="panel-title"><div><span className="step">01</span><h3>业务目标</h3></div><Badge>URL + Goal</Badge></div><label>快捷样例</label><div className="quick-sites">{EXAMPLES.map(item => <button type="button" key={item.label} onClick={() => applyExample(item)}>{item.label}</button>)}</div><label>目标 URL<input value={targetUrl} onChange={event => setTargetUrl(event.target.value)} placeholder="https://www.baidu.com" /></label><label>测试目标 / 用户业务链路<textarea value={goal} onChange={event => setGoal(event.target.value)} rows="8" placeholder="例如：搜索关键词并验证结果页" /></label><button className="primary" onClick={generate} disabled={busy === 'generate'}>{busy === 'generate' ? '正在解析业务链路…' : '生成任务计划与测试矩阵'}</button>{analysis && <div className="analysis"><h4>{analysis.site} · 解析结果</h4><p>{analysis.summary}</p><div className="chips">{analysis.scope.map(item => <Badge key={item} tone="blue">{item}</Badge>)}<Badge tone={analysis.source?.startsWith('openai:') ? 'green' : 'orange'}>{analysis.source?.startsWith('openai:') ? analysis.source : '规则降级'}</Badge></div><small>风险：{analysis.risks.join('；')}</small>{analysis.plannerError && <small className="planner-error">OpenAI 不可用，已降级：{analysis.plannerError}</small>}</div>}</article>
      <article className="panel cases-panel"><div className="panel-title"><div><span className="step">02</span><h3>可执行测试计划</h3></div><Badge tone={cases.length ? 'purple' : 'neutral'}>{cases.length || 0} Cases</Badge></div>{!cases.length ? <div className="empty">输入一个业务目标。例如“百度搜索 AI QA Agent 并验证结果页”，系统会拆分为可执行用例。</div> : <div className="case-list">{cases.map(item => <label className="case" key={item.id}><input type="checkbox" checked={selected.has(item.id)} onChange={() => toggleCase(item.id)} /><div><div className="case-heading"><code>{item.id}</code><Badge tone={item.category === 'positive' ? 'green' : item.category === 'negative' ? 'red' : 'orange'}>{item.category}</Badge></div><strong>{item.title}</strong><p>{item.expected}</p><small>{item.steps.join(' → ')}</small></div></label>)}</div>}</article>
      <article className="panel execution-panel"><div className="panel-title"><div><span className="step">03</span><h3>受控执行</h3></div><Badge tone="blue">Playwright</Badge></div><p className="safety-note">登录只支持授权测试账号。验证码、MFA、风控、支付和下单会停止自动化，转为人工确认。</p><div className="credential-grid"><label>测试账号<input value={credentials.username} onChange={event => setCredentials({ ...credentials, username: event.target.value })} autoComplete="off" /></label><label>测试密码<input type="password" value={credentials.password} onChange={event => setCredentials({ ...credentials, password: event.target.value })} autoComplete="new-password" /></label></div><button type="button" className="secondary" onClick={() => setCredentials({ username: '', password: '', allowSubmit: credentials.allowSubmit, allowTermsConsent: credentials.allowTermsConsent })}>清空账号和密码</button><label className="consent"><input type="checkbox" checked={credentials.allowSubmit} onChange={event => setCredentials({ ...credentials, allowSubmit: event.target.checked })} /> 我确认这是授权测试账号，并允许 Agent 提交登录表单</label><label className="consent"><input type="checkbox" checked={credentials.allowTermsConsent} onChange={event => setCredentials({ ...credentials, allowTermsConsent: event.target.checked })} /> 我同意登录站点的协议与隐私说明，并允许 Agent 勾选登录页协议</label><label className="consent"><input type="checkbox" checked={manualAssist} onChange={event => setManualAssist(event.target.checked)} /> 显示浏览器并允许我手动完成验证码/滑块（最长等待 60 秒）</label><button className="primary run" onClick={execute} disabled={busy === 'run' || !cases.length}>{busy === 'run' ? '浏览器执行中…' : `运行 ${selectedCases.length} 条用例`}</button>{!run ? <div className="empty execution-empty">执行后显示步骤、通过率、人工确认项与截图/DOM 证据。</div> : <div className="run-result"><p className="trace-note">Trace ID：{run.traceId}（已保存运行、用例状态、网络失败和证据索引）</p><div className="metrics"><div><b>{run.summary.total}</b><span>总用例</span></div><div><b className="pass">{run.summary.passed}</b><span>通过</span></div><div><b className="fail">{run.summary.failed}</b><span>失败</span></div><div><b>{run.summary.passRate}%</b><span>通过率</span></div></div>{run.summary.manualReview > 0 && <p className="review-note">{run.summary.manualReview} 项需要人工确认（通常是验证码、MFA 或特殊登录结构）。</p>}<div className="result-list">{run.results.map(item => <details key={item.caseId}><summary><Badge tone={toneFor(item.status)}>{labelFor(item.status)}</Badge><strong>{item.title}</strong><small>{item.durationMs} ms</small></summary><p>{item.message}</p><p className="trace-note">用例 Trace：{item.traceId}</p>{item.steps.map((step, index) => <p className="log" key={`${item.caseId}-${index}`}>{index + 1}. {step.action} · {step.target} — {step.result}</p>)}{item.evidence.screenshot && <a target="_blank" rel="noreferrer" href={`http://127.0.0.1:8000/artifacts/${run.id}/${item.evidence.screenshot}`}>查看截图证据 ↗</a>}{item.evidence.dom && <a target="_blank" rel="noreferrer" href={`http://127.0.0.1:8000/artifacts/${run.id}/${item.evidence.dom}`}>查看 DOM 快照 ↗</a>}</details>)}</div></div>}</article>
    </section>
    <section className="dashboard panel"><div className="panel-title"><div><span className="step">04</span><h3>测试结果看板</h3></div><button className="text-button" onClick={loadDashboard} disabled={dashboardLoading}>{dashboardLoading ? '刷新中…' : '刷新'}</button></div><div className="dashboard-grid"><div className="kpis"><div><span>累计运行</span><b>{dashboard?.metrics.runs ?? 0}</b></div><div><span>累计用例</span><b>{dashboard?.metrics.total ?? 0}</b></div><div><span>累计通过</span><b className="pass">{dashboard?.metrics.passed ?? 0}</b></div><div><span>失败用例</span><b className="fail">{dashboard?.metrics.failed ?? 0}</b></div></div><div className="log-card"><Badge tone={dashboard?.observability?.level === 'ERROR' ? 'red' : dashboard?.observability?.level === 'REVIEW' ? 'orange' : 'green'}>运行 Trace</Badge><p>{dashboard?.observability ? `最新运行：${dashboard.observability.level}；网络异常 ${dashboard.observability.networkErrorCount} 条。` : '等待首次运行。'}</p><small>Trace ID：{dashboard?.observability?.traceId || '—'}</small>{dashboard?.observability?.traceArtifact && <a target="_blank" rel="noreferrer" href={`http://127.0.0.1:8000${dashboard.observability.traceArtifact}`}>查看 Trace JSON ↗</a>}{dashboard?.observability?.jiraPayloadReady && <small className="jira-ready">已生成 {dashboard.observability.failedCases.length} 条 Jira 缺陷载荷</small>}<div className="trace-lookup"><input value={traceQuery} onChange={event => setTraceQuery(event.target.value)} placeholder="输入 trace-xxxxxxxxxxxx" /><button type="button" className="secondary" onClick={lookupTrace}>追踪</button></div>{traceResult && <div className="trace-result"><strong>{traceResult.traceId}</strong><p>{traceResult.events.length} 条事件 · {traceResult.networkErrors.length} 条网络异常</p><small>{traceResult.events.slice(-3).map(event => `${event.event} · ${event.caseId || 'run'}`).join(' ｜ ')}</small></div>}</div></div></section>
  </main>
}

export default App
