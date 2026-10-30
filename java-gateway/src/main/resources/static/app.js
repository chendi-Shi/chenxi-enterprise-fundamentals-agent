"use strict";
(() => {
  const $ = id => document.getElementById(id);
  let token = "", session = null, generation = 0, view = "research", polling = null;
  let resources = {datasets: [], documents: []}, activeRun = null, experiments = [], selectedExperiment = null, experimentDetail = null, activeSample = null;
  let runSelection = 0, experimentSelection = 0, sampleSelection = 0, runTarget = null;
  const controllers = new Set();
  const statusNames = {queued:"排队中",running:"研究中",waiting_review:"待审校",completed:"已审校",rejected:"已退回",failed:"执行失败",blocked:"业务校验阻断",needs_review:"待审校"};
  const pending = status => ["queued", "running"].includes(status);
  const node = (tag, text, cls) => { const el = document.createElement(tag); if (text !== undefined) el.textContent = text; if (cls) el.className = cls; return el; };
  const notice = (text, error = false) => { $("notice").textContent = text; $("notice").classList.toggle("error", error); };
  const stopPolling = () => { if (polling !== null) clearTimeout(polling); polling = null; };
  const labelStatus = status => statusNames[status] || status || "未知状态";
  const statusPill = status => node("span", labelStatus(status), "pill " + (["failed","blocked"].includes(status) ? "danger" : pending(status) ? "pending" : ""));
  function assessmentView(report) {
    const assessment = report?.assessment, known = ["available","failed","unavailable"].includes(assessment?.status);
    const status = known ? assessment.status : "unknown";
    const count = Array.isArray(assessment?.observations) ? assessment.observations.length : 0;
    const content = status === "available" && count > 0;
    const label = status === "available" ? (content ? "有模型解读 · 未人审" : "模型返回空观察") : {failed:"模型解读失败",unavailable:"未取得模型解读",unknown:"解读状态未记录"}[status];
    const message = status === "available" ? (content ? "模型仅对已核验引用作暂定解释，内容仍需人工核对。" : (report.question_answer?.sections?.length ? "模型没有给出已支持的解释，但已明确列出本题待核验事项与所需证据；这不等于已证实公司情况。" : "模型返回成功但观察为空，不能计作已有模型解读内容。")) : {failed:"定性模型解读失败。财务计算与来源选段可保留，但不能将待审状态或工具调用成功视为业务可用。",unavailable:"未取得模型定性解读；财务结果与上传选段仍可阅读，不能计作解读成功。",unknown:"历史报告未记录可识别的解读状态，不推定成功或失败。"}[status];
    return {status, content, count, label, message};
  }
  function assessmentPill(summary) {
    const report = {assessment:{status:summary?.status,observations:summary?.content_available ? [{}] : []}}, state = assessmentView(report);
    return node("span", state.label, "pill " + (state.status === "failed" ? "danger" : ""));
  }
  const idPath = id => encodeURIComponent(id);
  const submissionKey = () => typeof crypto.randomUUID === "function" ? crypto.randomUUID() : Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2,"0")).join("");
  const isLegacy = item => typeof session?.workflow_version === "string" && item.workflow_version !== session.workflow_version;
  const isLegacyExperiment = item => typeof session?.workflow_version === "string" && (item.configuration?.workflow_version !== session.workflow_version || (session.assessment_policy_version && item.configuration?.assessment_policy_version !== session.assessment_policy_version) || (session.evaluation_protocol && item.configuration?.evaluation_protocol !== session.evaluation_protocol));
  function legacyNotice(target, item) { target.append(node("p", `历史工作流 ${item.workflow_version || "未记录版本"} 与当前 ${session.workflow_version} 不一致。历史报告只读，不能重新执行、批准或作为当前版本实验评分。`, "callout")); }
  const isCurrent = stamp => stamp === generation && Boolean(token);
  function requireSession(stamp) { if (!isCurrent(stamp)) { const error = new Error("会话已变更"); error.silent = true; throw error; } }
  function details(parent, title, data) { const el = node("details"); el.append(node("summary", title), node("pre", JSON.stringify(data ?? null, null, 2))); parent.append(el); }
  async function api(path, method = "GET", body, extra = {}) {
    const stamp = generation, credential = token, controller = new AbortController();
    controllers.add(controller);
    const timeout = setTimeout(() => controller.abort(), 25000);
    try {
      const response = await fetch("/api" + path, {method, headers:{Authorization:"Bearer " + credential,"Content-Type":"application/json",...extra}, body:body === undefined ? undefined : JSON.stringify(body), signal:controller.signal});
      let result;
      try { result = await response.json(); }
      catch { throw new Error("服务响应未能完整读取，请刷新核对任务状态；已提交的操作请勿直接重复提交。"); }
      if (!isCurrent(stamp)) { const error = new Error("会话已变更"); error.silent = true; throw error; }
      if (!response.ok) {
        const queueMessages = {"User outstanding task limit reached (20)":"本人未结任务已达 20 个上限，包括排队、执行和待审。日额度仍有余量也不能新建；请先由实际审阅者处理待审任务。", "Team outstanding task limit reached":"企业未结任务容量已满，请联系运行负责人处理待审积压。", "Outstanding task capacity reached":"未结任务容量已满，当前不能重新入队；请刷新容量并处理待审积压。"};
        if (response.status === 429 && queueMessages[result.error]) throw new Error(queueMessages[result.error]);
        const budgetMessages = {subject_research_daily_budget_exceeded:"本人今日新研究任务额度已用尽。配对实验需要两个名额，历史任务也计入；额度按 UTC 日期重置。",tenant_research_daily_budget_exceeded:"企业今日研究任务额度已用尽，请联系服务负责人。",subject_model_daily_budget_exceeded:"本人今日模型请求额度已用尽，重试也计入额度。",tenant_model_daily_budget_exceeded:"企业今日模型请求额度已用尽。",subject_source_storage_budget_exceeded:"本人源资料容量已达上限。",tenant_source_storage_budget_exceeded:"企业源资料容量已达上限。"};
        if (response.status === 429 && budgetMessages[result.error]) throw new Error(budgetMessages[result.error]);
        if (response.status === 503 && result.error === "gateway_busy") throw new Error("当前访问较多，本次请求尚未进入后台，请稍后手动重试。已有研究任务会继续执行。");
        const messages = {401:"访问令牌无效或已失效，请重新连接。",403:"当前个人身份没有执行此操作的权限。",404:"该记录不存在，或不在您的授权范围内。",409:"记录状态、版本或已提交评分发生冲突，请刷新后核对。",413:"资料超过服务端大小限制，请拆分后上传。",422:"请求未通过业务校验，请检查输入、实验方式或报告状态。",429:"请求过于频繁，请稍后手动重试。",503:"服务暂不可用；请先刷新核对任务状态，再决定是否重试。"};
        const retry = [429,503].includes(response.status) ? response.headers.get("Retry-After") : null;
        const detail = typeof result.detail === "string" && response.status !== 429 ? "（" + result.detail.slice(0,300) + "）" : "";
        throw new Error((messages[response.status] || "服务请求失败（" + response.status + "）") + (retry ? "建议等待 " + retry + " 秒。" : detail));
      }
      return result;
    } catch (error) {
      if (!isCurrent(stamp)) error.silent = true;
      if (error.name === "AbortError" && !error.silent) throw new Error("请求超时；请手动刷新核对任务状态，写入操作不会自动重试。");
      throw error;
    } finally { clearTimeout(timeout); controllers.delete(controller); }
  }
  async function busy(button, action) { const stamp = generation; button.disabled = true; try { await action(stamp); } catch (error) { if (!error.silent && stamp === generation) notice(error.message || "操作未完成，请刷新后核对。", true); } finally { button.disabled = false; } }
  async function readUTF8(file) { if (!file) throw new Error("请选择文件"); if (file.size > 1000000) throw new Error("单份上传文件限 1 MB"); try { return new TextDecoder("utf-8", {fatal:true}).decode(await file.arrayBuffer()); } catch { throw new Error("文件必须为有效的 UTF-8 编码，请按模板重新导出。"); } }
  async function readJSON(file) { return JSON.parse(await readUTF8(file)); }
  function financialIsSynthetic(filename, content) {
    if (filename.toLowerCase().endsWith(".json")) { const data = JSON.parse(content); if (!data || typeof data !== "object" || Array.isArray(data)) throw new Error("财务 JSON 应为一个数据集对象。"); return data.synthetic === true; }
    if (!filename.toLowerCase().endsWith(".csv")) throw new Error("财务文件仅支持标准长表 CSV 或 JSON。");
    // This parser reads only the disclosure flag; it never converts or rewrites
    // financial values. The original UTF-8 text goes to the authoritative parser.
    const rows = []; let row = [], field = "", quoted = false, closedQuote = false;
    for (let i = 0; i < content.length; i++) {
      const char = content[i];
      if (quoted) { if (char === '"') { if (content[i + 1] === '"') { field += '"'; i++; } else { quoted = false; closedQuote = true; } } else field += char; continue; }
      if (char === "," || char === "\n" || char === "\r") { row.push(field); field = ""; closedQuote = false; if (char !== ",") { if (row.some(value => value !== "")) rows.push(row); row = []; if (char === "\r" && content[i + 1] === "\n") i++; } }
      else if (char === '"' && field === "" && !closedQuote) quoted = true;
      else { if (closedQuote || char === '"') throw new Error("CSV 引号位置无效，请按模板重新导出。"); field += char; }
    }
    if (quoted) throw new Error("CSV 引号未闭合，请按模板重新导出。");
    if (field !== "" || row.length) { row.push(field); rows.push(row); }
    const header = rows.shift() || [], index = header.indexOf("synthetic");
    if (new Set(header).size !== header.length || rows.length === 0) throw new Error("CSV 需要唯一表头和有效数据行。");
    return index >= 0 && rows.length > 0 && rows.every(values => values.length === header.length && /^(true|1|t|yes|y|on)$/i.test(values[index]));
  }
  function assertUploadApproval(synthetic, approved) { if (synthetic) return; if (!session?.allow_real_data || session.data_policy !== "approved_sanitized_only") throw new Error("当前服务未开放公司批准且脱敏的真实资料上传；请先核对服务使用范围。"); if (!approved) throw new Error("真实样本上传前，请确认已获公司批准且完成脱敏，并勾选存储与 DeepSeek 处理确认。"); }
  function setView(next) {
    view = next; stopPolling();
    for (const name of ["research", "experiments", "operations"]) { const active = name === next; $(name + "-view").hidden = !active; $(name + "-tab").classList.toggle("active", active); if (active) $(name + "-tab").setAttribute("aria-current", "page"); else $(name + "-tab").removeAttribute("aria-current"); }
    schedulePolling();
  }
  function schedulePolling() {
    stopPolling();
    if (!token || document.hidden || view === "operations") return;
    const needed = view === "research" ? activeRun && !isLegacy(activeRun) && pending(activeRun.status) : experimentDetail?.samples?.some(sample => !isLegacy(sample) && pending(sample.status));
    if (!needed) return;
    polling = setTimeout(async () => {
      polling = null; if (!token || document.hidden) return;
      try { if (view === "research") await refreshRuns(); else if (selectedExperiment) await loadExperiment(selectedExperiment); }
      catch (error) { if (!error.silent) notice(error.message, true); }
    }, 3000);
  }
  function renderService() {
    $("operations-tab").hidden = !session.effective_permissions?.includes("admin:governance");
    $("model-state").textContent = session.model_mode === "gateway" ? "模型网关已配置" : "规则预览 · 未接入真实模型";
    $("endpoint-state").textContent = "当前连接：" + location.host;
    $("data-policy").textContent = session.allow_real_data && session.data_policy === "approved_sanitized_only" ? "仅允许公司已批准且完成脱敏的真实样本：存储于 Render / Neon，并交由 DeepSeek 处理。每次上传需本人确认；系统不会自动完成脱敏。" : "当前仅允许合成数据。公司批准脱敏真实样本入口尚未开放。";
    $("session").textContent = session.tenant + " · " + session.subject;
  }
  function outstandingCapacity(usage) {
    const value = usage?.outstanding;
    if (!value || !Number.isInteger(value.available_slots) || value.available_slots < 0) return null;
    for (const scope of ["subject", "tenant"]) {
      if (!["count", "limit", "remaining"].every(key => Number.isInteger(value[scope]?.[key]) && value[scope][key] >= 0)) return null;
      if (value[scope].remaining !== Math.max(0, value[scope].limit - value[scope].count)) return null;
    }
    return value.available_slots === Math.min(value.subject.remaining,value.tenant.remaining) ? value : null;
  }
  function usageSummary(usage) {
    const mine = usage.usage.subject, limits = usage.limits, capacity = outstandingCapacity(usage);
    const backlog = capacity ? `本人未结任务 ${capacity.subject.count}/${capacity.subject.limit}，企业 ${capacity.tenant.count}/${capacity.tenant.limit}；当前可容纳 ${capacity.available_slots} 个新任务（包括排队、执行和待审；配对需要 2 个位置）。${capacity.available_slots < 2 ? "未结容量不足以提交新配对，请先由实际审阅者处理待审任务。" : ""}` : "未取得未结任务容量，请刷新后再提交。";
    return `UTC ${usage.day_utc} · 本人今日任务 ${mine.research}/${limits.subject_research_daily}，日额度余量 ${Math.max(0,limits.subject_research_daily-mine.research)} 个；${backlog} · 模型请求 ${mine.model_attempts}/${limits.subject_model_attempts_daily} 次（含重试） · 源资料 ${(mine.source_bytes/1048576).toFixed(2)}/${(limits.subject_source_bytes/1048576).toFixed(0)} MiB。日额度不等于可提交容量；以上是刷新时快照，提交时服务端仍会原子检查。模型次数不是金额。`;
  }
  function requireSubmissionCapacity(usage, required) {
    const capacity = outstandingCapacity(usage);
    if (!capacity) throw new Error("未取得有效的未结任务容量，本次未提交研究。请刷新本人额度。");
    if (capacity.available_slots < required) throw new Error(`未结任务容量不足：本次需要 ${required} 个位置，当前只有 ${capacity.available_slots} 个。本次未提交；请由实际审阅者处理待审任务，系统不会自动批准、退回或删除旧报告。`);
    for (const scope of ["subject", "tenant"]) {
      const remaining = usage.limits[scope + "_research_daily"] - usage.usage[scope].research;
      if (!Number.isFinite(remaining) || remaining < required) throw new Error("今日研究额度不足，本次未提交研究。");
    }
  }
  async function refreshUsage() {
    const usage = await api("/usage");
    $("usage-state").textContent = usageSummary(usage);
    return usage;
  }
  async function refreshResources() {
    resources = await api("/resources"); const previous = $("dataset").value; $("dataset").replaceChildren();
    const empty = node("option", "请选择数据集"); empty.value = ""; $("dataset").append(empty);
    for (const item of resources.datasets || []) { const option = node("option", (item.company_name || item.company_id) + " · " + item.id.slice(0,8)); option.value = item.id; $("dataset").append(option); }
    if (resources.datasets?.some(item => item.id === previous)) $("dataset").value = previous;
    else if (resources.datasets?.length) $("dataset").value = resources.datasets[0].id;
    $("resource-note").textContent = `本人可见：${resources.datasets?.length || 0} 个数据集、${resources.documents?.length || 0} 份文档（列表有数量上限）。`;
    renderDocuments();
  }
  function renderDocuments() {
    const selected = resources.datasets?.find(item => item.id === $("dataset").value), box = $("documents"); box.replaceChildren();
    const docs = (resources.documents || []).filter(item => item.company_id === selected?.company_id);
    for (const doc of docs) { const label = node("label", undefined, "check"), check = node("input"); check.type = "checkbox"; check.value = doc.id; check.checked = true; label.append(check, document.createTextNode(doc.title + " · " + doc.available_at)); box.append(label); }
    box.append(node("p", docs.length ? "最多选择 20 份；创建任务时固定来源快照。" : "未选择文档时，仅能生成财务计算底板。", "muted small"));
  }
  async function refreshRuns() {
    const rows = await api("/runs");
    if (!Array.isArray(rows)) throw new Error("任务列表响应格式异常，已保留当前显示；请稍后刷新核对。");
    const box = $("runs"); box.replaceChildren();
    for (const row of rows) { const button = node("button", undefined, "run" + (row.id === activeRun?.id ? " active" : "")); button.append(node("strong", row.company_id || "研究任务"), statusPill(row.status), node("small", row.question || row.id.slice(0,8))); button.addEventListener("click", () => busy(button, () => loadRun(row.id))); box.append(button); }
    if (!rows.length) box.append(node("p", "还没有研究任务", "muted"));
    if (runTarget || activeRun) await loadRun(runTarget || activeRun.id);
  }
  async function loadRun(id) {
    runTarget = id;
    const selection = ++runSelection, row = await api("/runs/" + idPath(id));
    if (selection !== runSelection) return;
    activeRun = row; renderRun(row); schedulePolling();
  }
  function decimalParts(value) {
    const text = String(value); if (text.length > 200) return null;
    const match = /^([+-]?)(\d+)(?:\.(\d+))?$/.exec(text); if (!match) return null;
    return {negative:match[1] === "-", integer:match[2].replace(/^0+(?=\d)/, ""), fraction:match[3] || ""};
  }
  function formatDecimal(value, shift = 0, places = 2) {
    const parsed = decimalParts(value); if (!parsed) return String(value);
    const digits = BigInt(parsed.integer + parsed.fraction), exponent = shift + places - parsed.fraction.length;
    let rounded;
    if (exponent >= 0) rounded = digits * (10n ** BigInt(exponent));
    else { const divisor = 10n ** BigInt(-exponent); rounded = (digits + divisor / 2n) / divisor; }
    const text = rounded.toString().padStart(places + 1, "0"), whole = places ? text.slice(0,-places) : text;
    return (parsed.negative && rounded ? "-" : "") + whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (places ? "." + text.slice(-places) : "");
  }
  function metricText(metric) {
    if (metric.value === null || metric.value === undefined || metric.status !== "available") return "缺失";
    if (metric.unit === "ratio") return formatDecimal(metric.value, 2) + "%";
    if (metric.unit === "multiple") return formatDecimal(metric.value) + " 倍";
    if (metric.unit === "currency") {
      const parsed = decimalParts(metric.value), length = parsed?.integer.length || 0, shift = length > 8 ? -8 : length > 4 ? -4 : 0;
      return formatDecimal(metric.value, shift) + " " + (shift === -8 ? "亿" : shift === -4 ? "万" : "") + (metric.currency === "CNY" ? "元" : metric.currency || "货币单位未提供");
    }
    return String(metric.value) + (metric.unit ? " " + metric.unit : "");
  }
  function renderAgentExecution(target, report) {
    if (!report.react && !report.harness) return;
    target.append(node("h3", "研究执行与校验"));
    const react = report.react;
    if (react) {
      const reasons = {REQUIRED_TOPIC:"补查必需主题",EMPTY_RESULT_FOLLOWUP:"空结果后补查",TRANSIENT_FAILURE_FOLLOWUP:"临时失败后补查",COVERAGE_ATTEMPTED:"已完成主题尝试",BUDGET_EXHAUSTED:"已达到执行预算",NO_ALLOWED_ACTION:"没有可用动作",PERMISSION_DENIED:"权限不足",HARD_GATE_BLOCKED:"业务校验阻断",PLANNER_LIMIT:"决策纠错达到上限",NO_DOCUMENTS:"没有可用文档",PLAN_REJECTED:"决策未通过校验"};
      const topics = {business:"业务",margin:"毛利率",cashflow:"现金流",debt:"债务",industry:"行业",valuation:"估值"};
      const statuses = {success:"引用通过核验",empty:"没有匹配证据",transient_failure:"临时失败",permanent_failure:"不可重试的失败",permission_denied:"权限不足",invalid_evidence:"引用未通过核验",invalid_plan:"决策未通过校验"};
      target.append(node("p", `ReAct · ${react.version || "版本未提供"} · 结束原因：${reasons[react.stop_reason] || react.stop_reason || "未提供"}`, "muted small"));
      const unresolved = react.coverage?.unresolved_topics || [];
      target.append(node("p", unresolved.length ? "仍缺少已核验引用的主题：" + unresolved.map(topic => topics[topic] || topic).join("、") : "本轮主题覆盖记录见详情；引用命中仍需研究员判断是否充分。", unresolved.length ? "callout" : "muted small"));
      const wrap = node("div", undefined, "table-scroll"), table = node("table"), head = node("thead"), heading = node("tr"), body = node("tbody");
      for (const title of ["动作", "触发原因", "工具观察"]) heading.append(node("th", title));
      head.append(heading); table.append(head);
      for (const step of react.steps || []) {
        const action = step.action || {}, observation = step.observation;
        const name = action.kind === "stop" ? "结束检索" : action.kind === "replan" ? "重新决策" : "检索 " + (topics[action.topic] || action.topic || "");
        const row = node("tr");
        row.append(node("td", name), node("td", reasons[action.reason_code] || action.reason_code || "未提供"), node("td", observation ? (statuses[observation.status] || observation.status || "未提供") + (observation.result_count ? ` · ${observation.result_count} 条` : "") : "—"));
        body.append(row);
      }
      table.append(body); wrap.append(table); target.append(wrap);
      details(target, "ReAct 动作、观察与覆盖记录", react);
    }
    if (report.harness) {
      const harness = report.harness;
      target.append(node("p", `Harness · ${harness.version || "版本未提供"} · ${harness.actions ?? "未知"} 项动作 / ${harness.tool_attempts ?? "未知"} 次工具尝试 · 回执一致性：${harness.verified === true ? "通过" : "未通过或不可用"}`, harness.verified === true ? "muted small" : "callout danger"));
      target.append(node("p", "Harness 执行回执记录了本次工具调用的约束与结果。执行校验通过不等于研究结论已获批准。", "muted small"));
      details(target, "Harness 执行回执与预算", report.harness);
    }
  }
  function renderQuestionAnswer(target, report) {
    const answer = report.question_answer;
    target.append(node("h3", "对本题的结构化回答"));
    if (!answer || answer.version !== "question-answer/1") { target.append(node("p", "历史报告未记录逐题回答结构，不推定已完整回答问题。", "callout")); return; }
    const names = {available:"已有回答结构",evidence_limited:"回答明确保留证据不足",partial:"回答结构不完整",unavailable:"未取得本题回答",open:"开放问题，尚不能完整覆盖"};
    const coverage = {full:"题目目录项已覆盖",partial:"仍有题目目录项未覆盖",unavailable:"无可用回答结构",open:"不在当前完整目录范围"};
    target.append(node("p", `${names[answer.status] || "回答状态未识别"} · ${coverage[answer.structure_coverage] || "覆盖未记录"}。结构覆盖不代表证据充分、结论真实或已通过业务验收。`, "callout"));
    if (report.assessment?.status !== "available") return;
    for (const section of answer.sections || []) {
      const card = node("div", undefined, "observation"); card.append(node("h3", section.label || section.topic));
      for (const item of section.supported_conclusions || []) card.append(node("p", item.explanation), node("blockquote", item.quote), node("small", "引用：" + item.citation_id, "muted"));
      for (const [title, items] of [["尚不能判断",section.cannot_determine],["需要补充的证据",section.needed_evidence]]) {
        if (items?.length) { card.append(node("strong", title)); const list = node("ul"); for (const item of items) list.append(node("li", item.label)); card.append(list); }
      }
      if (section.financial_support?.length) { card.append(node("strong", "代码核算的相关财务指标")); const list = node("ul"); for (const metric of section.financial_support) list.append(node("li", `${metric.label || metric.metric} · ${metric.period_end || "期间未提供"}：${metricText(metric)}`)); card.append(list, node("p", "本节最多显示六条相关近期指标；完整指标、公式及来源见下方财务详情。", "muted small")); }
      target.append(card);
    }
    if (answer.unmapped_facets?.length) target.append(node("p", "尚未覆盖的具体事项：" + answer.unmapped_facets.join("、"), "callout"));
    details(target, "逐题回答结构与校验限制", answer);
  }
  function renderReportBody(target, report, evaluationView = false) {
    const assessmentState = assessmentView(report);
    target.append(node("p", assessmentState.message, assessmentState.status === "failed" ? "callout danger" : "callout"));
    target.append(node("p", `报告版本 ${report.revision ?? "未知"} · ${report.synthetic ? "合成测试数据" : "已授权研究资料"} · ${report.confidence?.label || ""}`, "muted small"), node("p", report.conclusion || "未提供结论"));
    if (report.status === "blocked") target.append(node("p", "业务校验已阻断：不能批准或据此形成投资结论。请先解决财务、引用或版本冲突。", "callout danger"));
    if (report.gaps?.length) { target.append(node("h3", "证据缺口")); const list = node("ul"); for (const gap of report.gaps) list.append(node("li", gap)); target.append(list); }
    renderQuestionAnswer(target, report);
    target.append(node("h3", "财务计算"), node("p", "百分比与货币单位仅为阅读格式；精确原值、公式和来源保留在详情中。", "muted small"));
    const wrap = node("div", undefined, "table-scroll"), table = node("table"), head = node("thead"), heading = node("tr"), body = node("tbody");
    for (const title of ["指标 / 期间", "阅读值", "状态"]) heading.append(node("th", title)); head.append(heading); table.append(head);
    for (const metric of report.finance?.metrics || []) { const row = node("tr"), name = node("td", metric.label || metric.metric || "指标"), value = node("td", metricText(metric), "metric-value"); name.append(node("div", (metric.period_end || "期间未提供") + " · " + ({annual:"年度",quarter:"单季",ytd:"年初至今",instant:"时点"}[metric.basis] || metric.basis || ""), "muted small")); value.title = "精确原值：" + (metric.value ?? "缺失") + "；原始单位：" + (metric.unit || "未提供"); row.append(name, value, node("td", metric.reason || (metric.status === "available" ? "已计算" : "缺失"))); body.append(row); }
    table.append(body); wrap.append(table); target.append(wrap); if (!report.finance?.metrics?.length) target.append(node("p", "没有可显示的已计算指标；请核对财务校验与资料完整性。", "muted"));
    details(target, "精确数值、计算公式、来源与估值", report.finance);
    target.append(node("h3", "模型定性解读")); const assessment = report.assessment || {};
    target.append(assessmentPill({status:assessmentState.status,content_available:assessmentState.content}));
    for (const observation of assessmentState.content ? assessment.observations : []) { const card = node("div", undefined, "observation"); card.append(node("p", observation.explanation || ""), node("blockquote", observation.quote || ""), node("small", "引用：" + (observation.citation_id || "未提供") + (observation.counter_citation_id ? " · 对照引用：" + observation.counter_citation_id : ""), "muted")); target.append(card); }
    if (assessment.diagnostics?.attempts?.length) {
      const stages = {transport:"模型连接未完成",http:"模型服务返回错误",response:"模型响应未通过完整性检查",schema:"模型结果结构未通过校验",citation:"引用校验未通过",interpretation:"解释越出证据边界",question_answer:"本题回答结构未通过校验",complete:"完成"};
      const list = node("ul");
      for (const attempt of assessment.diagnostics.attempts) list.append(node("li", `尝试 ${attempt.attempt}：${attempt.outcome === "accepted_empty" ? "返回空观察" : stages[attempt.stage] || "未识别状态"}${attempt.http_status ? " · HTTP " + attempt.http_status : ""} · ${attempt.code}`));
      target.append(list);
    }
    if (assessment.limitations?.length) details(target, "定性解读限制", assessment.limitations);
    const usage = evaluationView ? null : report.model_usage;
    if (usage?.totals && ["available","partial"].includes(usage.status)) {
      const known = usage.status === "partial" ? "已知用量下限，部分调用缺失 usage" : "提供商返回的实际 token";
      target.append(node("p", `${known}：输入 ${usage.totals.prompt_tokens} / 输出 ${usage.totals.completion_tokens} / 总计 ${usage.totals.total_tokens}。费用尚未提供，未估算金额。`, "callout"));
      details(target, "模型实际用量与统计限制", usage);
    } else if (!evaluationView) target.append(node("p", "本报告没有可用的提供商 token 用量；上下文预算不等于实际用量或费用。", "muted small"));
    target.append(node("h3", "授权来源选段"));
    for (const evidence of report.evidence || []) { const quote = node("blockquote", evidence.quote || ""); quote.append(node("small", [evidence.title,evidence.locator,evidence.available_at,"v" + (evidence.version || 1),evidence.chunk_id].filter(Boolean).join(" · "))); target.append(quote); }
    if (!report.evidence?.length) target.append(node("p", "没有通过核验的引用，不补写来源或事实。", "muted"));
    details(target, "版本冲突与历史版本", {conflicts:report.document_conflicts,provenance:report.document_provenance});
    details(target, "上下文预算与未纳入证据", report.context_summary);
    renderAgentExecution(target, report);
    if (report.trace || report.tool_results) details(target, "执行轨迹与工具结果", {trace:report.trace,tools:report.tool_results});
  }
  function renderRun(run) {
    const target = $("report"); target.replaceChildren(); target.append(statusPill(run.status), node("h2", run.company_id || "研究任务"), node("p", run.question || ""), node("p", "研究时点：" + (run.as_of || "未提供"), "muted"));
    const legacy = isLegacy(run); if (legacy) legacyNotice(target, run);
    if (run.error) target.append(node("p", run.error, "callout danger"));
    if (run.status === "failed") { target.append(node("p", "本次执行未完成，不能把执行失败视为研究结论。", "callout danger")); if (!legacy) { const retry = node("button", "修复后恢复执行", "secondary"); retry.addEventListener("click", () => busy(retry, async () => { await api(`/runs/${idPath(run.id)}/retry`, "POST", {}); await loadRun(run.id); })); target.append(retry); } }
    const report = run.result?.report;
    if (!report) { target.append(node("p", legacy ? "历史任务没有可读取的报告，不能按当前工作流恢复执行。" : pending(run.status) ? "任务正在准备或执行；到达待审校或终态后自动停止轮询。" : "当前任务没有可读取的报告，请检查状态或手动刷新。", "muted")); return; }
    target.append(assessmentPill({status:report.assessment?.status,content_available:assessmentView(report).content}));
    renderReportBody(target, report);
    if (run.status === "waiting_review") { if (legacy) renderLegacyCleanup(target, run, report); else renderReview(target, run, report); }
  }
  function renderLegacyCleanup(target, run, report) {
    target.append(node("h3", "结束历史待审任务"), node("p", "可退回并结束本人历史待审任务，以释放任务配额。此操作保留快照与审计，不恢复旧工作流或调用模型。", "muted small"));
    if (!Number.isInteger(report.revision)) { target.append(node("p", "未取得报告版本，暂不能提交结束操作。", "muted")); return; }
    const button = node("button", "退回并结束历史任务", "secondary"); button.addEventListener("click", () => busy(button, async () => { await api(`/runs/${idPath(run.id)}/review`, "POST", {expected_revision:report.revision,decision:"reject",feedback:"结束历史工作流待审任务；保留原始报告与来源快照。"}); notice("历史任务已退回并结束，原报告仍可阅读。"); await loadRun(run.id); })); target.append(button);
  }
  function renderReview(target, run, report) {
    target.append(node("h3", "研究员审校")); const label = node("label", "审校意见"), feedback = node("textarea"); feedback.maxLength = 2000; feedback.rows = 3; feedback.placeholder = "填写证据缺口、需要补查的主题或修订意见"; label.append(feedback); target.append(label);
    const actions = node("div", undefined, "actions");
    for (const [decision,title] of [["approve","确认审校"],["revise","重新研究"],["reject","退回报告"]]) { const button = node("button", title, decision === "approve" ? "" : "secondary"); button.disabled = (decision === "approve" && report.status === "blocked") || (decision === "revise" && report.revision >= 2); button.addEventListener("click", () => busy(button, async () => { await api(`/runs/${idPath(run.id)}/review`, "POST", {expected_revision:report.revision,decision,feedback:feedback.value}); notice("审校意见已提交，将基于该版本继续处理。"); await loadRun(run.id); })); actions.append(button); }
    target.append(actions, node("p", "校验阻断不能批准。最多修订两次；需要更换源数据时请创建新任务。", "muted small"));
  }
  async function refreshExperiments() {
    const result = await api("/experiments"); experiments = result.experiments || [];
    const previous = $("research-experiment").value, selector = $("research-experiment"); selector.replaceChildren(); const empty = node("option", "不加入实验"); empty.value = ""; selector.append(empty);
    const list = $("experiment-list"); list.replaceChildren();
    for (const experiment of experiments) { const option = node("option", experiment.name + " · " + (experiment.mode === "paired" ? "配对" : "固定分组")); option.value = experiment.id; option.disabled = isLegacyExperiment(experiment); if (option.disabled) option.textContent += " · 历史只读"; selector.append(option); const button = node("button", undefined, "run" + (selectedExperiment === experiment.id ? " active" : "")); button.dataset.experimentId = experiment.id; button.append(node("strong", experiment.name), node("small", (experiment.mode === "paired" ? "同输入配对" : "服务端固定分组") + " · " + (experiment.scope === "tenant" ? "企业实验" : "个人实验"))); button.addEventListener("click", () => busy(button, () => loadExperiment(experiment.id))); list.append(button); }
    if (experiments.some(item => item.id === previous && !isLegacyExperiment(item))) selector.value = previous;
    if (!experiments.length) list.append(node("p", "没有可见实验。创建实验后即可加入研究。", "muted"));
    updateAssignmentNote();
  }
  function updateAssignmentNote() { const experiment = experiments.find(item => item.id === $("research-experiment").value); $("assignment-note").textContent = !experiment ? "不加入实验时按默认受控策略研究。" : experiment.mode === "paired" ? "将以同一输入创建两份报告，两组实际调用可能产生模型费用。" : "服务端按参与者固定分组，本人在该实验中始终使用同一策略；不能手动选组。"; }
  function syncExperimentSelection() { for (const button of $("experiment-list").querySelectorAll("button[data-experiment-id]")) button.classList.toggle("active", button.dataset.experimentId === selectedExperiment); }
  async function loadExperiment(id) {
    const selection = ++experimentSelection; if (selectedExperiment !== id) { activeSample = null; sampleSelection++; $("experiment-sample").hidden = true; }
    selectedExperiment = id; const result = await api("/experiments/" + idPath(id)); if (selection !== experimentSelection) return;
    experimentDetail = result; syncExperimentSelection(); renderExperiment(result);
    if (activeSample) await loadSample(id, activeSample.run_id);
    schedulePolling();
  }
  function displayStat(value, suffix = "", places = null) { if (value === null || value === undefined || typeof value !== "number" || !Number.isFinite(value)) return "—"; return (places === null ? String(value) : value.toFixed(places)) + suffix; }
  function renderExperiment(detail) {
    const target = $("experiment-detail"), experiment = detail.experiment || {}, groups = detail.stats?.groups || {}; target.replaceChildren();
    const visibility = detail.stats?.visibility === "tenant_aggregate" ? "企业参与者聚合 · 私有报告不共享" : experiment.scope === "tenant" ? "企业实验 · 当前统计仅含本人样本" : "个人配对研究记录";
    target.append(node("p", visibility, "eyebrow"), node("h2", experiment.name || "实验"), node("p", `${experiment.mode === "paired" ? "同输入配对" : "参与者固定分组"} · 策略版本 ${experiment.version || "未提供"}`, "muted"));
    const basisLabels = {no_samples:"暂无样本，尚不能评价策略效果。",synthetic_only:"合成数据 · 仅用于接口与流程验证，不代表真实业务质量或已完成真人评价。",real_only:"真实资料样本 · 分数是已提交的研究评价，不是客观正确率。",mixed:"混合样本 · 同时包含合成与真实资料，不能把混合均值当作纯真实业务效果。"};
    target.append(node("p", basisLabels[detail.stats?.data_basis] || "样本来源类型尚未提供，不能据此认定为真实业务评测。", "callout data-basis"));
    const use = node("button", "在研究表单加入此实验", "secondary"); use.addEventListener("click", () => { $("research-experiment").value = experiment.id; updateAssignmentNote(); setView("research"); $("question").focus(); }); target.append(use);
    if (isLegacyExperiment(experiment)) { use.disabled = true; target.append(node("p", "该实验的工作流、解释政策或评价协议已冻结为历史配置，不能继续加入；请创建新实验。原样本仍可阅读，兼容的稳定报告可独立评价。", "callout")); }
    target.append(node("p", detail.stats?.note || "这里只展示描述性统计。小样本、缺少人工评分或分组不均衡时，不能据此认定策略优劣。", "callout"));
    const table = node("table"), heading = node("tr"); for (const label of ["指标", "A · 现有策略", "B · 证据优先"]) heading.append(node("th", label)); table.append(heading);
    for (const [index,variant] of [[1,"baseline"],[2,"evidence_first"]]) heading.children[index].append(node("div", {no_samples:"无样本",synthetic_only:"合成样本",real_only:"真实资料",mixed:"混合样本"}[groups[variant]?.data_basis] || "来源未提供", "muted small"));
    const metrics = [["样本数","samples"],["参与者数","participants"],["排队中","queued"],["执行中","running"],["已完成审校","completed"],["执行失败","failed"],["业务阻断","blocked"],["待审校（流程状态）","waiting_review"],["已退回","rejected"],["模型返回成功（含空观察）","assessment_available"],["有模型解读内容（未人审）","assessment_with_content"],["模型返回空观察","assessment_empty"],["模型解读失败","assessment_failed"],["未取得模型解读","assessment_unavailable"],["解读状态未记录","assessment_unknown"],["回答目录项已覆盖（不代表业务通过）","answer_full_structure"],["回答保留证据不足","answer_evidence_limited"],["回答结构不完整","answer_partial"],["尚无本题回答","answer_unavailable"],["开放题待补充","answer_open"],["回答结构未记录","answer_unknown"],["独立评价数","evaluated"],["独立评价：业务正确性 / 5","mean_evaluation_business_correctness",2],["独立评价：引用忠实度 / 5","mean_evaluation_citation_faithfulness",2],["独立评价：研究有用性 / 5","mean_evaluation_usefulness",2],["历史批准后评分数","rated"],["业务正确性评价 / 5","mean_business_correctness",2],["引用忠实度评价 / 5","mean_citation_faithfulness",2],["研究有用性评价 / 5","mean_usefulness",2],["提交至审校完成 / 秒","mean_completion_seconds",2],["已报告 token 总量","known_model_tokens"],["含 usage 的样本","usage_reported_samples"],["用量不完整的样本","usage_incomplete_samples"]];
    for (const [label,key,places] of metrics) { const row = node("tr"); row.append(node("td", label)); for (const variant of ["baseline","evidence_first"]) { const group = groups[variant], isRating = key.startsWith("mean_") && key !== "mean_completion_seconds"; row.append(node("td", isRating && !(key.startsWith("mean_evaluation_") ? group?.evaluated : group?.rated) ? "未评分" : displayStat(group?.[key], "", places ?? null), "stat-number")); } table.append(row); }
    const scroll = node("div", undefined, "table-scroll"); scroll.append(table); target.append(scroll, node("p", "— 表示服务端尚无该项数据。待审或已审校不等于模型解读成功、内容充分或业务可用。执行失败、解读失败、业务阻断与低评分分别统计；完成耗时包含人工等待。", "muted small"));
    target.append(node("h3", "本人样本与评价")); const samples = node("div", undefined, "sample-list");
    for (const sample of detail.samples || []) { const button = node("button", undefined, "sample-row"); button.append(node("strong", "样本 " + sample.blind_label), statusPill(sample.blocked ? "blocked" : sample.status), assessmentPill(sample.assessment_summary), node("span", "版本 " + (sample.revision ?? "—") + " · " + (sample.evaluated ? "已评价" : "未评价") + (isLegacy(sample) ? " · 历史工作流" : ""), "muted small")); button.addEventListener("click", () => busy(button, () => loadSample(experiment.id, sample.run_id))); samples.append(button); }
    if (!detail.samples?.length) samples.append(node("p", "暂无本人样本。聚合统计不会赋予您访问其他研究员私有报告的权限。", "muted")); target.append(samples);
    target.append(node("p", detail.stats?.token_note || "Token 仅汇总提供商已报告用量；缺失不作零，不完整用量仅为已知下限，费用未估算。", "muted small"));
  }
  async function loadSample(experimentId, runId) {
    const selection = ++sampleSelection, sample = await api(`/experiments/${idPath(experimentId)}/samples/${idPath(runId)}`); if (selectedExperiment !== experimentId || selection !== sampleSelection) return;
    activeSample = sample; const target = $("experiment-sample"); target.hidden = false; target.replaceChildren(); target.append(node("h2", "样本 " + sample.blind_label), statusPill(sample.status), node("p", "样本视图不展示策略标签；评价前请独立核对原始资料。", "muted small"));
    if (isLegacy(sample)) legacyNotice(target, sample);
    if (sample.report) renderReportBody(target, sample.report, true); else target.append(node("p", pending(sample.status) ? "样本仍在执行，尚无可评价报告。" : "没有可读取的报告。", "muted"));
    const open = node("button", "打开任务查看 / 审校", "secondary"); open.addEventListener("click", () => busy(open, async () => { setView("research"); await loadRun(runId); })); target.append(open);
    target.append(node("h3", "独立质量评价"), node("p", "质量评价与批准使用分开。待审和已退回的报告也可评价；低分不会批准报告，高分也不会解除业务阻断。当前页面隐藏策略信息，本人仍可打开完整任务，不属于强制盲评。", "muted small"));
    if (sample.evaluation) { target.append(node("p", "该研究内容版本已评价，原始记录不可覆盖。后续研究修订需要重新评价。", "muted")); details(target, "当前版本评价", sample.evaluation); }
    else if (sample.can_evaluate && Number.isInteger(sample.revision) && /^[a-f0-9]{64}$/.test(sample.report_hash || "")) renderEvaluation(target, experimentId, sample);
    else target.append(node("p", "该样本当前没有可评价的稳定报告，或当前身份无评价权限。请等待研究结束或刷新核对。", "muted"));
    if (sample.rating) details(target, "历史批准后评分（独立保留）", sample.rating);
  }
  function renderEvaluation(target, experimentId, sample) {
    const form = node("form"), inputs = {};
    for (const [key,label] of [["business_correctness","业务正确性"],["citation_faithfulness","引用忠实度"],["usefulness","研究有用性"]]) { const field = node("label", label + "（1–5 分）"), select = node("select"); select.required = true; const empty = node("option", "请选择评分"); empty.value = ""; select.append(empty); for (let score = 1; score <= 5; score++) { const option = node("option", score + (score === 1 ? " · 很低" : score === 5 ? " · 很高" : "")); option.value = String(score); select.append(option); } field.append(select); inputs[key] = select; form.append(field); }
    const label = node("label", "评价依据与缺口（必填）"), comment = node("textarea"); comment.maxLength = 1000; comment.minLength = 3; comment.required = true; comment.rows = 3; label.append(comment); form.append(label); const submit = node("button", "提交评价，不批准报告"); submit.type = "submit"; form.append(submit, node("p", "评分初始为空。同一研究内容版本提交后不可改为不同评分，请先核对授权选段与原始资料。", "muted small"));
    form.addEventListener("submit", event => { event.preventDefault(); busy(submit, async () => { const payload = {expected_revision:sample.revision,expected_report_hash:sample.report_hash,comment:comment.value.trim()}; if (payload.comment.length < 3) throw new Error("请填写评价依据和仍未解决的缺口。"); for (const [key,input] of Object.entries(inputs)) { const score = Number(input.value); if (!Number.isInteger(score) || score < 1 || score > 5) throw new Error("请完成三项评分。"); payload[key] = score; } await api(`/experiments/${idPath(experimentId)}/samples/${idPath(sample.run_id)}/evaluation`, "POST", payload); notice("质量评价已保存；报告审批状态未改变。汇总仅描述当前样本。"); await loadExperiment(experimentId); }); }); target.append(form);
  }
  $("connect").addEventListener("click", () => busy($("connect"), async () => {
    token = $("token").value.trim(); if (!token) throw new Error("请输入您本人的访问令牌。");
    const connectionStamp = generation, wake = new AbortController(); controllers.add(wake);
    try { await ChenxiConnection.waitForReady({signal:wake.signal,onProgress:progress => { requireSession(connectionStamp); notice(`正在连接服务，首次唤醒可能需要等待（已等 ${progress.elapsedSeconds} 秒，最多 90 秒）。此阶段不提交研究或调用模型。`); }}); requireSession(connectionStamp); }
    finally { controllers.delete(wake); }
    session = await api("/status"); $("token").value = ""; $("login").hidden = true; $("workspace").hidden = false; $("logout").hidden = false; renderService(); await refreshUsage(); notice("个人空间已连接。模型实际调用与失败状态以每份报告为准。");
    await refreshResources(); await refreshRuns(); try { await refreshExperiments(); } catch (error) { if (!error.silent) { $("experiment-list").replaceChildren(node("p", "实验服务尚未读取成功，请手动刷新。", "muted")); notice(error.message, true); } }
  }));
  $("logout").addEventListener("click", () => { generation++; token = ""; session = null; activeRun = null; runTarget = null; activeSample = null; selectedExperiment = null; experimentDetail = null; resources = {datasets:[],documents:[]}; experiments = []; $("approved-sanitized").checked = false; runSelection++; experimentSelection++; sampleSelection++; stopPolling(); for (const controller of controllers) controller.abort(); $("login").hidden = false; $("workspace").hidden = true; $("logout").hidden = true; $("session").textContent = "尚未连接"; for (const id of ["token","token-file","financial-file","document-file","dcf-file","question","experiment-name"]) $(id).value = ""; for (const id of ["runs","report","experiment-list","experiment-detail","experiment-sample","dataset","documents","research-experiment"]) $(id).replaceChildren(); setView("research"); notice("已退出，个人令牌与已载入的研究内容已从本页清除。"); });
  $("token-file").addEventListener("change", () => busy($("connect"), async stamp => { const file = $("token-file").files[0]; if (!file || file.size > 4096) throw new Error("令牌文件无效"); const text = (await file.text()).trim(); if (stamp !== generation) return; $("token").value = text; $("token-file").value = ""; }));
  $("upload").addEventListener("click", () => busy($("upload"), async stamp => {
    const financial = $("financial-file").files[0], documentFile = $("document-file").files[0], approved = $("approved-sanitized").checked;
    if (!financial && !documentFile) throw new Error("请先选择资料");
    let financialContent = null, docs = [];
    if (financial) { financialContent = await readUTF8(financial); assertUploadApproval(financialIsSynthetic(financial.name, financialContent), approved); }
    if (documentFile) { const value = await readJSON(documentFile); docs = Array.isArray(value) ? value : [value]; if (!docs.length) throw new Error("文档 JSON 没有可上传条目。"); for (const doc of docs) { if (!doc || typeof doc !== "object" || Array.isArray(doc)) throw new Error("每份文档必须为 JSON 对象。"); assertUploadApproval(doc.synthetic === true, approved); } }
    requireSession(stamp);
    if (financial) await api("/datasets/import", "POST", {filename:financial.name,content:financialContent,approved_sanitized:approved});
    for (const doc of docs) await api("/documents/import", "POST", {document:doc,approved_sanitized:approved});
    $("financial-file").value = ""; $("document-file").value = ""; $("approved-sanitized").checked = false;
    await refreshResources(); notice("资料已保存，服务端已记录本次上传的身份与确认信息；这不代表系统完成了脱敏。");
  }));
  for (const id of ["financial-file", "document-file"]) $(id).addEventListener("change", () => { $("approved-sanitized").checked = false; });
  $("sample").addEventListener("click", () => busy($("sample"), async stamp => { const [financial, docs] = await Promise.all([fetch("/examples/financials.json").then(response => response.json()), fetch("/examples/docs.json").then(response => response.json())]); requireSession(stamp); const row = await api("/datasets", "POST", financial); for (const doc of docs) await api("/documents", "POST", doc); await refreshResources(); $("dataset").value = row.id; renderDocuments(); $("asof").value = "2026-06-30"; $("question").value = "利润率变化是否得到现金流支持？哪些业务解释仍需核验？"; notice("合成样例已导入，不对应任何真实公司。"); }));
  $("dataset").addEventListener("change", renderDocuments); $("research-experiment").addEventListener("change", updateAssignmentNote);
  $("research").addEventListener("submit", event => { event.preventDefault(); busy($("submit"), async stamp => { const request = {dataset_id:$("dataset").value,document_ids:Array.from($("documents").querySelectorAll("input:checked")).map(input => input.value),question:$("question").value,as_of:$("asof").value}; if (request.document_ids.length > 20) throw new Error("最多选择 20 份文档，请取消部分勾选后再提交。"); const file = $("dcf-file").files[0]; if (file) request.dcf = await readJSON(file); requireSession(stamp); const experimentId = $("research-experiment").value; const latestUsage = await refreshUsage(); requireSession(stamp); requireSubmissionCapacity(latestUsage, experimentId && experiments.find(item => item.id === experimentId)?.mode !== "online" ? 2 : 1); if (experimentId) { const result = await api(`/experiments/${idPath(experimentId)}/runs`, "POST", request, {"Idempotency-Key":submissionKey()}); if (!result.runs?.length) throw new Error("实验提交未返回任务，请刷新核对。"); activeRun = {id:result.runs[0].id,status:result.runs[0].status}; notice(result.deduplicated ? "相同实验工作已存在，已打开原任务；不会把去重任务计作新样本。" : `实验已提交 ${result.runs.length} 个任务，策略由服务端分配。`); if (selectedExperiment !== experimentId) { activeSample = null; experimentDetail = null; sampleSelection++; $("experiment-sample").hidden = true; } selectedExperiment = experimentId; } else { activeRun = await api("/runs", "POST", request, {"Idempotency-Key":submissionKey()}); notice("研究任务已入队，将刷新执行状态。"); } runTarget = activeRun.id; await refreshRuns(); await refreshUsage(); }); });
  $("create-experiment").addEventListener("submit", event => { event.preventDefault(); busy($("experiment-create"), async () => { const experiment = await api("/experiments", "POST", {name:$("experiment-name").value.trim(),mode:$("experiment-mode").value,scope:$("experiment-mode").value === "online" ? "tenant" : "personal"}); $("experiment-name").value = ""; await refreshExperiments(); await loadExperiment(experiment.id); notice("实验已创建。选择该实验提交研究后，结果会从实际任务记录汇总。"); }); });
  $("refresh").addEventListener("click", () => busy($("refresh"), refreshRuns));
  $("refresh-experiments").addEventListener("click", () => busy($("refresh-experiments"), async () => { await refreshExperiments(); if (selectedExperiment) await loadExperiment(selectedExperiment); }));
  $("research-tab").addEventListener("click", () => { setView("research"); });
  $("experiments-tab").addEventListener("click", () => { setView("experiments"); busy($("experiments-tab"), async () => { await refreshExperiments(); if (selectedExperiment) await loadExperiment(selectedExperiment); }); });
  $("asof").value = new Date().toISOString().slice(0,10);
  const alertNames = {worker_unavailable:"研究执行器不可用",queue_delay:"排队超过五分钟",expired_execution_lease:"执行租约过期",research_failures:"一小时内多次任务失败",model_assessment_failures:"近期更新报告中存在多份失败解释",database_capacity:"整库容量接近免费上限",quota_research:"研究任务日额度压力",quota_model_attempts:"模型调用日额度压力",quota_source_bytes:"源资料容量压力"};
  async function refreshOperations() {
    const [observed, access] = await Promise.all([api("/admin/operations"), api("/admin/principals")]);
    const summary = $("operations-summary"), inbox = $("operations-alerts"); summary.replaceChildren(); inbox.replaceChildren();
    const state = observed.summary;
    summary.append(node("p", `观测时间 ${observed.observed_at} · 数据库可达 · 执行器 ${state.worker === "ready" ? "就绪" : state.worker === "unavailable" ? "不可用" : "未观测外部执行器"} · 已配置并发 ${state.configured_concurrency}`));
    summary.append(node("p", `排队 ${state.run_counts.queued || 0} · 执行中 ${state.run_counts.running || 0} · 最长排队 ${state.oldest_queued_seconds} 秒 · 近一小时任务失败 ${state.failed_runs_last_hour} · 整库字节数 ${state.database_bytes ?? "未提供"}`, "muted small"));
    for (const limitation of observed.limitations) summary.append(node("p", limitation, "muted small"));
    if (!observed.alerts.length) inbox.append(node("p", "本次观测未发现预设阈值告警；这不代表完整可用性监控或业务验收。", "callout"));
    for (const alert of observed.alerts) {
      const card = node("div", undefined, "callout" + (alert.active ? " danger" : ""));
      card.append(node("strong", alertNames[alert.code] || alert.code), node("p", `${alert.active ? "条件仍存在" : "最近观测条件已消失"} · ${alert.state === "open" ? "待处理" : alert.state === "acknowledged" ? "已确认" : "已解决"} · 累计出现 ${alert.occurrences} 次`), node("p", `首次 ${alert.first_seen} · 最近 ${alert.last_seen}`, "muted small"));
      const details = node("pre", JSON.stringify(alert.evidence, null, 2)); card.append(details);
      if (alert.state !== "resolved") {
        const action = node("button", alert.active ? "确认收到" : "记录处理结果并解决", "secondary"), note = node("textarea"); note.placeholder = "处理结果（解决告警时必填）"; note.maxLength = 500;
        if (!alert.active) card.append(note);
        action.addEventListener("click", () => busy(action, async () => { if (!alert.active && !note.value.trim()) throw new Error("请填写处理结果。"); await api(`/admin/alerts/${idPath(alert.id)}/${alert.active ? "ack" : "resolve"}`, "POST", {expected_version:alert.version,note:note.value}); await refreshOperations(); notice("告警状态已记录；活动条件将继续显示。"); })); card.append(action);
      } else card.append(node("p", `处理人 ${alert.resolved_by} · ${alert.resolution || ""}`, "small"));
      inbox.append(card);
    }
    const principals = $("operations-principals"); principals.replaceChildren();
    for (const person of access.principals) {
      const form = node("form"), checks = []; form.append(node("h3", person.subject + (person.subject === session.subject ? "（本人）" : "")));
      const pausedLabel = node("label", undefined, "check"), paused = node("input"); paused.type = "checkbox"; paused.checked = person.revoked; pausedLabel.append(paused, document.createTextNode("暂停该账号")); form.append(pausedLabel);
      for (const permission of person.registered_permissions) { const label = node("label", undefined, "check"), input = node("input"); input.type = "checkbox"; input.value = permission; input.checked = person.allowed_permissions === null || person.allowed_permissions.includes(permission); label.append(input, document.createTextNode(permission)); checks.push(input); form.append(label); }
      const save = node("button", "保存该账号权限", "secondary"); save.type = "submit"; save.disabled = person.subject === session.subject; if (save.disabled) { paused.disabled = true; for (const input of checks) input.disabled = true; }
      form.append(save); form.addEventListener("submit", event => { event.preventDefault(); busy(save, async () => { await api(`/admin/principals/${idPath(person.subject)}`, "PATCH", {expected_version:person.version,revoked:paused.checked,allowed_permissions:checks.filter(input => input.checked).map(input => input.value)}); await refreshOperations(); notice("账号策略已持久保存，后续请求即时检查。"); }); }); principals.append(form);
    }
    const form = $("operations-limits"), budget = observed.budget, fields = {}; form.replaceChildren();
    const names = {subject_research_daily:"每人每日新研究任务",tenant_research_daily:"企业每日新研究任务",subject_model_attempts_daily:"每人每日模型请求尝试",tenant_model_attempts_daily:"企业每日模型请求尝试",subject_source_bytes:"每人源资料字节上限",tenant_source_bytes:"企业源资料字节上限"};
    form.append(node("p", `UTC 日期 ${budget.day_utc} · 企业已用：研究 ${budget.usage.tenant.research}，模型请求 ${budget.usage.tenant.model_attempts}，源资料 ${budget.usage.tenant.source_bytes} 字节`, "muted small"));
    for (const [key, labelText] of Object.entries(names)) { const label = node("label", labelText), input = node("input"); input.type = "number"; input.min = "0"; input.step = "1"; input.required = true; input.value = budget.limits[key]; label.append(input); form.append(label); fields[key] = input; }
    const save = node("button", "保存企业限额", "secondary"); save.type = "submit"; form.append(save); form.onsubmit = event => { event.preventDefault(); busy(save, async () => { const limits = {}; for (const [key, input] of Object.entries(fields)) { const value = Number(input.value); if (!Number.isSafeInteger(value) || value < 0) throw new Error("限额须为非负整数。"); limits[key] = value; } await api("/admin/limits", "PATCH", {expected_version:budget.version,limits}); await refreshOperations(); notice("限额已保存。降低限额不会删除既有数据；后续申请按新限额检查。"); }); };
  }
  $("operations-tab").addEventListener("click", () => { setView("operations"); busy($("operations-tab"), refreshOperations); });
  $("refresh-operations").addEventListener("click", () => busy($("refresh-operations"), refreshOperations));
  $("refresh-usage").addEventListener("click", () => busy($("refresh-usage"), refreshUsage));
  $("logout").addEventListener("click", () => { $("usage-state").textContent = "尚未读取本人额度"; });
  $("logout").addEventListener("click", () => { $("operations-tab").hidden = true; $("operations-view").hidden = true; for (const id of ["operations-summary","operations-alerts","operations-principals","operations-limits"]) $(id).replaceChildren(); });
  document.addEventListener("visibilitychange", () => { if (document.hidden) stopPolling(); else if (token) schedulePolling(); });
  window.addEventListener("pagehide", stopPolling);
})();
