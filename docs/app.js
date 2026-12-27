"use strict";

(() => {
  const views = { default: "默认推荐", broadband: "宽带套餐", all: "全部资费" };
  const names = {
    source: "运营商", plan_name: "套餐名称", region: "地区", plan_type: "类型", monthly_fee: "月租",
    monthly_general_gb: "月通用流量", orient_traffic_gb: "定向流量", voice_minutes: "语音",
    billing_period: "计费周期", broadband_mbps: "下行带宽", upload_mbps: "上行带宽", access_method: "接入方式",
    prepaid_fee: "预存", monthly_return: "月返", expiry_fee: "到期月租", contract_months: "合约期",
    cny_per_gb: "通用流量单价", overage_per_gb: "套外单价", promo_months: "优惠期", detail: "详情"
  };
  const units = {
    monthly_fee: "元", monthly_general_gb: "GB", orient_traffic_gb: "GB", voice_minutes: "分钟",
    broadband_mbps: "Mbps", upload_mbps: "Mbps", cny_per_gb: "元/GB", overage_per_gb: "元/GB",
    expiry_fee: "元", prepaid_fee: "元", monthly_return: "元", contract_months: "个月", promo_months: "个月"
  };
  const common = ["source", "plan_name", "region"];
  const trafficCols = [...common, "plan_type", "monthly_fee", "monthly_general_gb", "orient_traffic_gb", "voice_minutes", "cny_per_gb", "detail"];
  const broadbandCols = [...common, "monthly_fee", "billing_period", "monthly_general_gb", "broadband_mbps", "access_method", "detail"];
  const coreKeys = ["source", "region", "plan_type", "sale", "gate", "evidence"];
  const textKeys = ["search", "channel", "scope-text", "overage-text"];
  const pageSize = 60;
  const maxKeys = 5;
  const list = v => Array.isArray(v) ? v.filter(Boolean) : v ? [v] : [];
  const empty = v => v == null || v === "" || (Array.isArray(v) && !v.length);
  const escape = v => String(v ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[c]);
  const fmt = (value, unit = "") => empty(value) ? "—" : escape(value) + unit;
  const contains = (v, query) => String(v || "").normalize("NFKC").toLowerCase().includes(query.trim().normalize("NFKC").toLowerCase());
  const today = () => new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10);
  function dateKey(text) {
    if (["", "-", "—", "无", "长期", "长期有效", "不限", "永久"].includes(String(text ?? "").trim())) return "";
    const m = String(text).trim().match(/^(\d{4})(?:[-/.年]?)(\d\d?)(?:[-/.月]?)(\d\d?)日?(?:$|[ T])/);
    if (!m) return null;
    const d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
    return d.getUTCFullYear() === +m[1] && d.getUTCMonth() + 1 === +m[2] && d.getUTCDate() === +m[3]
      ? d.toISOString().slice(0, 10) : null;
  }
  function saleStatus(row, day) {
    const start = dateKey(row.online_date), end = dateKey(row.offline_date);
    if (start === null || end === null || (start && end && start > end)) return "日期待核";
    if (!start && !end) return row.sale_status || "在售";
    if (start > day) return "未上线";
    return end && day > end ? "已下线" : "在售";
  }
  const pending = r => list(r.quality_flags).length || list(r.conflicts).length || r.status === "日期待核";
  const contracted = r => r.excluded_phone_contract || r.contract || r.prepaid_fee > 0 || r.contract_months > 0;
  const visible = r => !r.excluded_campus && !r.excluded_high_fee && !r.excluded_purchase &&
    !r.excluded_phone_contract && !(r.monthly_fee > 200);
  function normalize(r, day) {
    const gb = Object.hasOwn(r, "monthly_general_gb") ? r.monthly_general_gb : r.general_traffic_gb;
    const tags = list(r.access_methods).length ? list(r.access_methods) : list(r.access_method);
    return {
      ...r, status: saleStatus(r, day), monthly_general_gb: gb, access_methods: tags,
      access_method: tags.join(" / "), billing_period: r.billing_period || (r.monthly_fee == null ? "未知" : "月付"),
      cny_per_gb: Object.hasOwn(r, "cny_per_gb") ? r.cny_per_gb : (gb > 0 && r.monthly_fee > 0 ? r.monthly_fee / gb : null)
    };
  }

  function presets(config) {
    const {plan_requirement: plan, data_pack_requirement: pack} = config.default_display;
    return {
      fee: plan.monthly_fee_max, traffic: plan.general_traffic_gb_min,
      "pack-fee": pack.monthly_fee_max, "pack-traffic": pack.general_traffic_gb_min,
      "pack-price": pack.max_cny_per_gb
    };
  }
  function controlsFor(config, view) {
    return config.filter_groups.filter(group => !group.view || group.view === view)
      .flatMap(group => group.conditions);
  }
  function resetCommon(filters, defaults) {
    return {...Object.fromEntries(coreKeys.filter(k => !empty(filters[k])).map(k => [k, filters[k]])), ...defaults};
  }

  // Return the display row, projecting a matching broadband option before sorting.
  function selectOffer(row, view, f, controls) {
    if (!visible(row)) return false;
    if (view === "broadband" && !row.is_broadband) return false;
    if (view === "default") {
      const eligible = row.recommendation_eligible ?? (!row.excluded_phone_contract && !row.restricted &&
        row.monthly_fee > 0 && row.monthly_general_gb > 0);
      if (!eligible || row.stale || pending(row) || row.status !== "在售") return false;
    }
    if (f.sale && f.sale !== row.status) return false;
    if (f.gate === "open" && (row.restricted || contracted(row))) return false;
    if (f.gate === "restricted" && !row.restricted) return false;
    if (f.gate === "contract" && !contracted(row)) return false;
    if (f.evidence === "stale" && !row.stale) return false;
    if (f.evidence === "pending" && !pending(row)) return false;
    if (f.evidence === "fresh" && (row.stale || pending(row))) return false;
    if (f.channel && !contains(row.sale_channel, f.channel)) return false;
    if (f["scope-text"] && !contains(row.use_scope, f["scope-text"])) return false;
    if (f["overage-text"] && !contains(row.overage, f["overage-text"])) return false;
    if (f.search && ![row.plan_name, row.report_no, row.service_content, row.fee_text, row.overage,
      row.use_scope, row.contract_desc, row.sale_channel, row.broadband].some(v => contains(v, f.search))) return false;
    const packed = view === "default" && row.plan_type === "流量包";
    const scoped = ["access_method", "bandwidth", "upload"];
    const active = controls.filter(c => {
      if (empty(f[c.id])) return false;
      if (["fee", "traffic", "price"].includes(c.id) && packed) return false;
      return !c.id.startsWith("pack-") || packed;
    });
    function passes(c, record) {
      const value = record[c.field];
      if (c.id === "region") {
        return f.region.some(region => {
          if (region === "全国") return value === "全国";
          const allowed = list(record.eligible_regions);
          return (region === (value || "未知") || value === "全国") &&
            !list(record.excluded_regions).includes(region) && (!allowed.length || allowed.includes(region));
        });
      }
      if (c.type === "multi_select") {
        const values = empty(value) ? ["未知"] : list(value);
        return f[c.id].some(item => values.includes(item));
      }
      if (!Number.isFinite(value)) return f.missing === "include" || f.missing === "only";
      return f.missing !== "only" && (c.max ? value <= f[c.id] : value >= f[c.id]);
    }
    // A speed and access method must be offered together, even for a combined tariff.
    if (view === "broadband" && row.access_options?.length) {
      const speed = active.filter(c => scoped.includes(c.id));
      if (!active.every(c => scoped.includes(c.id) || passes(c, row))) return false;
      const opt = row.access_options.find(option =>
        speed.every(c => passes(c, {...option, access_methods: list(option.access_method)})));
      if (!opt) return false;
      return {...row, broadband_mbps: opt.broadband_mbps, upload_mbps: opt.upload_mbps, access_method: opt.access_method};
    }
    return active.every(c => passes(c, row)) && row;
  }

  const collator = new Intl.Collator("zh-CN", { numeric: true });
  function sortRows(rows, keys, view) {
    const fields = keys.length ? keys : view === "broadband" ?
      [{field: "broadband_mbps", dir: -1}, {field: "monthly_fee", dir: 1}] :
      [{field: "monthly_fee", dir: 1}];
    return rows.sort((a, b) => {
      for (const {field, dir} of fields) {
        const x = a[field], y = b[field];
        if (empty(x) !== empty(y)) return empty(x) ? 1 : -1;
        if (empty(x)) continue;
        const diff = typeof x === "number" && typeof y === "number" ? x - y : collator.compare(x, y);
        if (diff) return dir * diff;
      }
      return 0;
    });
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {saleStatus, normalize, selectOffer, presets, controlsFor, resetCommon, sortRows};
    return;
  }
  const $ = id => document.getElementById(id);
  let config, manifest, rows, families, day;
  let view = "default", page = 1, controls = [], results = [];
  const profiles = {};
  const profile = () => profiles[view];
  const filters = () => profile().filters;
  const storageKey = "sim.filters.v2";
  let history = [], timer;
  function notify(message) {
    $("toast").textContent = message;
    clearTimeout(timer);
    timer = setTimeout(() => { $("toast").textContent = ""; }, 3000);
  }
  function persist() {
    try {
      localStorage.setItem(storageKey, JSON.stringify({view, profiles, history}));
      return true;
    } catch {
      notify("浏览器未开放本地存储，本次筛选仅在当前页面生效。");
      return false;
    }
  }
  function sanitize(viewName, state) {
    const f = state?.filters || {}, clean = {};
    for (const {id, type} of controlsFor(config, viewName)) {
      if (type === "multi_select" && Array.isArray(f[id])) {
        clean[id] = f[id].filter(x => typeof x === "string" && x.length <= 120).slice(0, 100);
      }
      if (type === "range" && Number.isFinite(f[id]) && f[id] >= 0) clean[id] = f[id];
    }
    for (const id of textKeys) if (typeof f[id] === "string") clean[id] = f[id].slice(0, 100);
    for (const id of ["gate", "sale", "evidence", "missing"]) {
      if (Array.from($(id).options).some(o => o.value === f[id])) clean[id] = f[id];
    }
    const keys = Array.isArray(state?.keys) ? state.keys.filter(k =>
      k && Object.hasOwn(names, k.field) && k.field !== "detail" && [1, -1].includes(k.dir)).slice(0, maxKeys) : [];
    return {filters: clean, keys};
  }
  function restore() {
    let data;
    try { data = JSON.parse(localStorage.getItem(storageKey)); } catch { data = null; }
    if (Object.hasOwn(views, data?.view)) view = data.view;
    for (const v of Object.keys(views)) {
      const saved = data?.profiles?.[v];
      profiles[v] = saved?.filters ? sanitize(v, saved) : {filters: v === "default" ? presets(config) : {}, keys: []};
    }
    if (Array.isArray(data?.history)) history = data.history.filter(h => h && Object.hasOwn(views, h.view) &&
      Number.isFinite(h.time)).slice(0, 10).map(h => ({view: h.view, time: h.time, ...sanitize(h.view, h)}));
  }
  function saveHistory() {
    const state = sanitize(view, profile());
    history.unshift({view, time: Date.now(), ...state});
    history.length = Math.min(history.length, 10);
    if (persist()) notify("已保存筛选，可从筛选历史恢复。");
  }
  function showHistory() {
    $("entries").innerHTML = history.map((h, i) => {
      const labels = Object.fromEntries(controlsFor(config, h.view).map(c => [c.id, c.label]));
      const summary = Object.entries(h.filters).filter(([, v]) => !empty(v))
        .map(([k, v]) => escape((labels[k] || "") + " " + v)).join(" · ");
      return `<div class="entry"><div><b>${views[h.view]}</b> · ${new Date(h.time).toLocaleString("zh-CN")}
        <p>${summary || "未设条件"}</p></div><button data-entry="${i}">恢复</button></div>`;
    }).join("") || "<p>还没有保存的筛选。</p>";
    $("history-panel").showModal();
  }

  function field(c) {
    const id = view === "broadband" ? "bf-" : "f-";
    const value = filters()[c.id];
    if (c.type === "range") {
      return `<label class="numeric">${escape(c.label)}<span><input type="number" inputmode="decimal"
        data-filter="${escape(c.id)}" id="${id}${escape(c.id)}" min="0" step="any" placeholder="不限"
        value="${escape(value)}"><small>${escape(c.unit)}</small></span></label>`;
    }
    const values = new Set([...list(c.options), ...list(value)]);
    for (const row of rows) {
      if (view === "broadband" && !row.is_broadband) continue;
      const items = list(row[c.field]);
      for (const item of items.length ? items : ["未知"]) values.add(item);
    }
    return `<fieldset id="${id}${escape(c.id)}"><legend>${escape(c.label)}</legend>${Array.from(values, v =>
      `<label class="option"><input type="checkbox" data-filter="${escape(c.id)}" value="${escape(v)}"
        ${list(value).includes(v) ? "checked" : ""}><span>${escape(v)}</span></label>`).join("")}</fieldset>`;
  }
  function buildFilters() {
    const bb = view === "broadband";
    controls = controlsFor(config, view);
    const group = id => config.filter_groups.find(g => g.id === id).conditions;
    $("facets").innerHTML = controls.filter(c => coreKeys.includes(c.id)).map(field).join("");
    $("filters-traffic").innerHTML = "";
    $("filters-broadband").innerHTML = "";
    const ranges = group("price_data");
    const line = (label, items) => `<div class="fields">${label ? `<b>${label}</b>` : ""}${items.map(field).join("")}</div>`;
    if (bb) {
      $("filters-broadband").innerHTML = line("", [ranges[0], ...group("broadband")]);
    } else {
      $("filters-traffic").innerHTML = view === "default"
        ? line("套餐", ranges.filter(c => c.id !== "voice")) + line("流量包", group("data_pack"))
        : line("", ranges);
    }
    const advanced = [...group("advanced")];
    if (bb) advanced.unshift(...ranges.slice(1));
    if (view === "default") advanced.unshift(ranges.find(c => c.id === "voice"));
    $("more-fields").innerHTML = line("", advanced.filter(c => c.type === "range")) +
      advanced.filter(c => c.type === "multi_select").map(field).join("");
    for (const id of [...textKeys, "missing", "sale", "gate", "evidence"]) $(id).value = filters()[id] || "";
    $("gate").closest(".core-options").hidden = view === "default";
    $("view-note").textContent = view === "default"
      ? "仅推荐在售、价格与月通用流量可核实且无已知办理门槛的资费。套餐和流量包分别筛选。"
      : "地区选北京时包含可在北京办理的全国资费。同一条件多选时，符合其中一项即可。";
    document.querySelectorAll("[data-view]").forEach(btn => btn.setAttribute("aria-pressed", String(view === btn.dataset.view)));
    drawSort();
    draw();
  }
  function drawSort() {
    const {keys} = profile();
    $("sort-keys").innerHTML = keys.map(({field, dir}, i) => {
      const fields = Object.keys(names).filter(k => k !== "detail" && (k === field || !keys.some(entry => entry.field === k)));
      return `<div class="sort-key-row"><b>${i+1}</b>
        <select class="sort-field" data-index="${i}" aria-label="排序字段 ${i+1}">${fields.map(k =>
          `<option value="${k}" ${field === k ? "selected" : ""}>${names[k]}</option>`).join("")}</select>
        <select class="sort-dir" data-index="${i}" aria-label="排序方向 ${i+1}">
          <option value="1">升序 ↑</option><option value="-1" ${dir === -1 ? "selected" : ""}>降序 ↓</option>
        </select>
        <button class="sort-del" data-index="${i}" aria-label="删除排序 ${i+1}">×</button></div>`;
    }).join("") || `<p>默认按${view === "broadband" ? "下行带宽降序、" : ""}月租升序排列。</p>`;
    $("btn-add-sort").disabled = keys.length >= maxKeys;
    $("sort-toggle").textContent = "多条件排序" + (keys.length ? ` · ${keys.length}` : "");
  }
  function sortBy(key) {
    const {keys} = profile();
    const index = keys.findIndex(k => k.field === key);
    if (index === 0) {
      if (keys[0].dir === 1) keys[0].dir = -1;
      else keys.shift();
    } else {
      if (index > 0) keys.splice(index, 1);
      keys.unshift({field: key, dir: 1});
      if (keys.length > maxKeys) keys.pop();
    }
    changeSort();
  }
  function changeSort() {
    drawSort();
    update();
  }
  function tags(r) {
    const flags = [];
    if (r.status !== "在售") flags.push(r.status);
    if (r.stale) flags.push("历史保留");
    if (pending(r) && r.status !== "日期待核") flags.push("待核");
    if (r.restricted) flags.push("有门槛");
    if (contracted(r)) flags.push("合约 / 预存");
    const familyCount = families.get(r.family_id)?.length;
    if (familyCount > 1) flags.push(`同系列 ${familyCount} 款`);
    return flags.map(v => `<span class="badge">${escape(v)}</span>`).join("");
  }
  function numberText(value) {
    if (!Number.isFinite(value)) return "—";
    return value > 0 && value < 0.01 ? "&lt;0.01" : String(+value.toFixed(2));
  }
  function cell(r, k, i) {
    if (k === "source") return `<span class="operator">${escape(r.source)}</span>`;
    if (k === "plan_name") return `<b>${escape(r.plan_name)}</b><div>${tags(r)}</div>`;
    if (k === "detail") return `<button class="detail-open" data-row="${i}" aria-label="查看${escape(r.plan_name)}">查看详情</button>`;
    if (k === "access_method" && r.access_options?.length > 1) {
      return `${fmt(r[k])}<small>含 ${r.access_options.length} 种方式</small>`;
    }
    if (k === "monthly_fee" && r.monthly_fee == null && r.original_fee != null) {
      return `<small>${fmt(r.original_fee, "元")} · ${escape(r.billing_period)}</small>`;
    }
    if (k === "broadband_mbps" && r.upload_mbps != null) {
      return `${numberText(r[k])}<small>上行 ${fmt(r.upload_mbps)}</small>`;
    }
    if (k in units) return numberText(r[k]);
    return fmt(r[k]);
  }
  function draw() {
    const current = today();
    if (current !== day) {
      day = current;
      rows.forEach(r => { r.status = saleStatus(r, day); });
    }
    const bb = view === "broadband";
    results = sortRows(rows.map(r => selectOffer(r, view, filters(), controls)).filter(Boolean), profile().keys, view);
    const total = results.length, pages = Math.max(1, Math.ceil(total / pageSize));
    page = Math.max(1, Math.min(pages, page));
    const start = pageSize * (page - 1);
    const columns = bb ? broadbandCols : trafficCols;
    const optional = ["orient_traffic_gb", "voice_minutes", "cny_per_gb", "monthly_general_gb"];
    const hidden = new Set(optional.filter(k => !results.some(r => !empty(r[k]))));
    $("count").dataset.total = total;
    $("count").textContent = `${total} 条资费`;
    $("range").textContent = pages === 1 ? "" : `当前 ${start+1}–${Math.min(total, start + pageSize)}`;
    $("th-traffic").hidden = bb;
    $("th-broadband").hidden = !bb;
    $(bb ? "th-broadband" : "th-traffic").innerHTML = columns.map(k => {
      if (k === "detail") return "<th>详情</th>";
      const pos = profile().keys.findIndex(key => key.field === k);
      const dir = profile().keys[pos]?.dir === 1 ? "↑" : "↓";
      const indicator = pos < 0 ? "" : `<em>${pos+1}${dir}</em>`;
      return `<th data-sort="${k}" ${hidden.has(k) ? "hidden" : ""}><button>${names[k]}${indicator}
        ${units[k] ? `<small>${units[k]}</small>` : ""}</button></th>`;
    }).join("");
    $("tbody").innerHTML = results.slice(start, start + pageSize).map((r, i) =>
      `<tr data-variant="${escape(r.variant_id)}">${columns.map(k => `<td class="${k}" ${hidden.has(k) ? "hidden" : ""}
        data-label="${names[k]}${units[k] ? " / " + units[k] : ""}">${cell(r, k, i + start)}</td>`).join("")}</tr>`).join("");
    $("table").hidden = !total;
    $("no-results").hidden = Boolean(total);
    $("pages").hidden = pages <= 1;
    $("previous").disabled = page === 1;
    $("next").disabled = page === pages;
    $("page").innerHTML = Array.from({length: pages}, (_, i) =>
      `<option ${page === i+1 ? "selected" : ""} value="${i+1}">第 ${i+1} / ${pages} 页</option>`).join("");
    const count = new Set(Array.from($("advanced").querySelectorAll("input,select"))
      .filter(el => el.type === "checkbox" ? el.checked : el.value).map(el => el.dataset.filter || el.id)).size;
    $("extra-count").textContent = count ? `已设 ${count} 项` : "";
    const summary = controls.filter(c => !coreKeys.includes(c.id) && !empty(filters()[c.id]));
    const expanded = $("toggle-common").getAttribute("aria-expanded") === "true";
    $("toggle-common").textContent = expanded ? "收起筛选 ▴" :
      (summary.length ? `常用与更多条件 · 已设 ${summary.length} 项 ▾` : "展开常用与更多条件 ▾");
  }
  function update() {
    page = 1;
    draw();
    persist();
  }

  const flagLabels = {
    traffic_unit_suspect: "流量单位待核", traffic_conflict: "流量数值冲突", fee_outlier: "费用异常",
    fee_conflict: "资费数值冲突", fee_unverified: "月租待核", promo_terms: "优惠条件待核"
  };
  function stamp(text) {
    const dt = new Date(text);
    return text && !isNaN(dt) ? dt.toLocaleString("zh-CN", {timeZone: "Asia/Shanghai", hour12: false,
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"}) : "未提供";
  }
  function operatorLink(r) {
    const domain = {"中国移动": "10086.cn", "中国电信": "189.cn", "中国联通": "10010.com", "中国广电": "10099.com.cn"}[r.source];
    let url;
    try { url = new URL(r.raw_url); } catch { return ""; }
    if (!domain || url.protocol !== "https:" || url.username || url.password || url.port ||
      !(url.hostname === domain || url.hostname.endsWith("." + domain))) return "";
    return `<a href="${escape(url.href)}" target="_blank" rel="noopener noreferrer">运营商资费公示 ↗</a>`;
  }
  function detail(r) {
    $("detail-title").textContent = r.plan_name;
    const section = (title, items) => {
      const lines = items.filter(([, value]) => !empty(value));
      return lines.length ? `<h3>${title}</h3><dl>${lines.map(([label, value, unit]) =>
        `<dt>${label}</dt><dd>${fmt(Array.isArray(value) ? value.join("、") : value, unit)}</dd>`).join("")}</dl>` : "";
    };
    const options = list(r.access_options).map(o => [o.access_method || "方式待核",
      o.broadband_mbps != null ? `下行 ${o.broadband_mbps} Mbps` : "",
      o.upload_mbps != null ? `上行 ${o.upload_mbps} Mbps` : ""].filter(Boolean).join(" · "));
    const peers = families.get(r.family_id) || [];
    const siblings = peers.length > 1 ? `<h3>同系列档位（含当前筛选外的资费）</h3>${peers.map((peer, i) =>
      `<button class="peer" data-peer="${i}" ${peer.variant_id === r.variant_id ? "disabled" : ""}>
        <b>${escape(peer.plan_name)}</b> · ${fmt(peer.region)} · ${fmt(peer.monthly_fee, "元/月")}
        · ${fmt(peer.monthly_general_gb, "GB/月")} · ${escape(peer.status)}${peer.stale ? " · 历史保留" : ""}
        ${pending(peer) ? " · 待核" : ""}</button>`).join("")}` : "";
    $("detail-body").innerHTML =
      `<p>${escape(r.source)} · ${fmt(r.region)} · ${escape(r.status)} ${operatorLink(r)}</p>${tags(r)}` +
      section("费用与周期", [
        ["可比月租", r.monthly_fee ?? "未确认", r.monthly_fee == null ? "" : " 元/月"],
        ["计费周期", r.billing_period], ["来源金额", r.original_fee, " 元"], ["资费原文", r.fee_text],
        ["折算依据", r.fee_evidence], ["预存", r.prepaid_fee, " 元"], ["月返", r.monthly_return, " 元"],
        ["优惠期", r.promo_months, " 个月"], ["到期月租", r.expiry_fee, " 元"],
        ["合约期", r.contract_months, " 个月"], ["合约条款", r.contract_desc]
      ]) +
      section("流量与通话", [
        ["月通用流量", r.monthly_general_gb, " GB"], ["月租折算单价", r.cny_per_gb, " 元/GB"],
        ["原始通用流量", r.general_traffic_gb, " GB"], ["流量周期", r.traffic_period], ["流量范围", r.traffic_scope],
        ["定向流量", r.orient_traffic_gb, " GB"], ["语音", r.voice_minutes, " 分钟"], ["短信", r.sms],
        ["套外单价", r.overage_per_gb, " 元/GB"], ["套外说明", r.overage], ["宽带", r.broadband], ["接入与带宽", options]
      ]) +
      section("办理条件", [
        ["适用人群", r.audiences], ["适用范围", r.use_scope], ["仅限地区", r.eligible_regions],
        ["除外地区", r.excluded_regions], ["办理渠道", r.sale_channel || r.sale_channels], ["上线日期", r.online_date],
        ["下线日期", r.offline_date], ["有效期", r.valid_period], ["服务原文", r.service_content]
      ]) +
      section("来源与核验", [
        ["备案或方案号", r.report_no || "未提供"], ["最近核验", stamp(r.last_verified_at || r.crawled_at), "（北京时间）"],
        ["数据状态", r.stale ? "历史保留，本轮未核验" : "本轮采集"],
        ["冲突字段", r.conflicts], ["待核原因", list(r.quality_flags).map(flag => flagLabels[flag] || flag)]
      ]) + siblings;
    $("detail-body").onclick = ev => {
      const btn = ev.target.closest("[data-peer]");
      if (btn) detail(peers[+btn.dataset.peer]);
    };
    if (!$("detail").open) $("detail").showModal();
    $("detail").scrollTop = 0;
  }

  function applyFilters(values) {
    profile().filters = values;
    page = 1;
    buildFilters();
    persist();
  }
  function turnPage(n) {
    page = n;
    draw();
    $("count").scrollIntoView({block: "start"});
  }
  function bind() {
    document.querySelectorAll("[data-view]").forEach(btn => btn.onclick = () => {
      view = btn.dataset.view;
      applyFilters(filters());
    });
    $("filters").oninput = e => {
      const el = e.target, key = el.dataset.filter || el.id;
      if (!key) return;
      if (el.type === "checkbox") {
        filters()[key] = Array.from(el.closest("fieldset").querySelectorAll(":checked"), opt => opt.value);
      } else if (el.type === "number") {
        if (el.value && el.validity.valid) filters()[key] = el.valueAsNumber;
        else delete filters()[key];
      } else filters()[key] = el.value;
      update();
    };
    $("search").oninput = () => { filters().search = $("search").value; update(); };
    $("toggle-common").onclick = e => {
      const btn = e.currentTarget;
      btn.setAttribute("aria-expanded", String(btn.getAttribute("aria-expanded") !== "true"));
      draw();
    };
    $("clear-common").onclick = $("relax").onclick = () => applyFilters(resetCommon(filters(), {}));
    $("clear-all").onclick = () => applyFilters({});
    $("restore-defaults").onclick = () => {
      const kept = resetCommon(filters(), presets(config));
      delete kept.gate;
      delete kept.sale;
      delete kept.evidence;
      view = "default";
      applyFilters(kept);
    };
    $("table").onclick = e => {
      const th = e.target.closest("[data-sort]");
      if (th) sortBy(th.dataset.sort);
      const button = e.target.closest("[data-row]");
      if (button) detail(results[+button.dataset.row]);
    };
    $("next").onclick = () => turnPage(page + 1);
    $("previous").onclick = () => turnPage(page - 1);
    $("page").onchange = e => turnPage(+e.target.value);
    $("sort-toggle").onclick = () => {
      $("sort-panel").hidden = !$("sort-panel").hidden;
      $("sort-toggle").setAttribute("aria-expanded", String(!$("sort-panel").hidden));
    };
    $("btn-clear-sort").onclick = () => { profile().keys = []; changeSort(); };
    $("btn-add-sort").onclick = () => {
      const {keys} = profile();
      const field = ["monthly_fee", "monthly_general_gb", ...Object.keys(names)].find(k => !keys.some(x => x.field === k));
      if (field && keys.length < maxKeys) keys.push({field, dir: 1});
      changeSort();
    };
    $("sort-keys").onchange = e => {
      const el = e.target, key = profile().keys[+el.dataset.index];
      if (el.classList.contains("sort-field")) key.field = el.value;
      else key.dir = +el.value;
      changeSort();
    };
    $("sort-keys").onclick = e => {
      if (e.target.classList.contains("sort-del")) {
        profile().keys.splice(+e.target.dataset.index, 1);
        changeSort();
      }
    };
    $("save").disabled = $("history").disabled = false;
    $("save").onclick = saveHistory;
    $("history").onclick = showHistory;
    $("entries").onclick = e => {
      const record = history[+e.target.dataset.entry];
      if (!record) return;
      view = record.view;
      profiles[view] = sanitize(view, record);
      $("history-panel").close();
      applyFilters(filters());
    };
    $("forget").onclick = () => {
      try { localStorage.removeItem(storageKey); }
      catch { notify("无法清除本地记录，请检查浏览器存储权限。"); return; }
      history = [];
      $("history-panel").close();
      notify("已清除保存记录和上次筛选。");
    };
    const refresh = () => { if (today() !== day) draw(); };
    setInterval(refresh, 30000);
    document.addEventListener("visibilitychange", refresh);
  }

  async function readJson(path) {
    const res = await fetch(path, {cache: "no-cache"});
    if (!res.ok) throw new Error(`${path} 读取失败（${res.status}）`);
    const data = await res.arrayBuffer();
    const asset = manifest?.assets?.[path];
    if (asset) {
      if (asset.size !== data.byteLength) throw new Error(`${path} 版本不一致`);
      if (window.crypto?.subtle) {
        const digest = await crypto.subtle.digest("SHA-256", data);
        const hex = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, "0")).join("");
        if (asset.sha256 !== hex) throw new Error(`${path} 校验失败`);
      }
    }
    return JSON.parse(new TextDecoder().decode(data));
  }
  async function init() {
    manifest = await readJson("data/manifest.json");
    if (manifest.files?.filteredJson !== "data/filtered.json") throw new Error("资费清单缺少全量数据文件");
    const [all, rules] = await Promise.all([readJson(manifest.files.filteredJson), readJson("config/filter_conditions.json")]);
    if (!Array.isArray(all) || !all.length || all.some(r => !r?.plan_name || !r.source) ||
      (manifest.schemaVersion >= 2 && all.length !== manifest.rowCount)) throw new Error("全量资费缺失或与清单不一致");
    config = rules;
    day = today();
    rows = all.filter(visible).map(r => normalize(r, day));
    if (!rows.length) throw new Error("未找到可发布资费");
    families = new Map();
    for (const r of rows) {
      if (!r.family_id) continue;
      if (!families.has(r.family_id)) families.set(r.family_id, []);
      families.get(r.family_id).push(r);
    }
    restore();
    buildFilters();
    bind();
    const older = rows.filter(r => r.stale);
    const partial = Object.keys(manifest.sourceComplete || {}).filter(s => !manifest.sourceComplete[s]);
    if (partial.length || older.length) {
      $("stale").hidden = false;
      $("stale").textContent = (partial.length ? `${partial.join("、")} 本轮未完成全量核验。` : "") +
        (older.length ? `${older.length} 条历史保留资费未参与推荐，详情中可查核验时间。` : "");
    }
    $("updated").textContent = `北京及全国 · 最近采集 ${stamp(manifest.observedAt || manifest.updatedAt)}（北京时间）`;
    $("footer").textContent = `共 ${rows.length} 条公开资费 · ${[...new Set(rows.map(r => r.source))].join(" / ")}。具体办理条件以运营商公示为准。`;
    $("catalogue").hidden = false;
    $("loading").hidden = true;
  }
  $("retry").onclick = () => location.reload();
  init().catch(error => {
    $("loading").hidden = true;
    $("load-error").hidden = false;
    $("error-reason").textContent = error.message;
  });
})();
