"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { saleStatus, normalize, selectOffer, presets, controlsFor, resetCommon, sortRows } = require("../docs/app.js");
const config = require("../config/filter_conditions.json");
const day = "2026-12-26";
const base = {
  source: "中国联通", plan_name: "测试套餐", region: "全国", plan_type: "套餐",
  monthly_fee: 69, monthly_general_gb: 20, cny_per_gb: 3.45, recommendation_eligible: true
};
const pick = (overrides = {}, filters = presets(config), view = "default") =>
  selectOffer(normalize({...base, ...overrides}, day), view, filters, controlsFor(config, view));

test("recommendation ranges can be widened, subject to sale and evidence checks", () => {
  const edited = {...presets(config), fee: 99};
  const plan = {monthly_fee: 99, default_show: false};
  assert.equal(pick(plan), false);
  assert.equal(pick(plan, edited).monthly_fee, 99);
  for (const changed of [
    {recommendation_eligible: false}, {stale: true}, {offline_date: "2026年12月25日"},
    {online_date: "20261227"}, {quality_flags: ["fee_conflict"]}, {conflicts: ["月租"]}
  ]) {
    assert.equal(pick({...changed, default_show: true}, edited), false);
    assert.ok(pick(changed, {}, "all"));
  }
  assert.equal(pick({excluded_campus: true}, {}, "all"), false);
  assert.equal(pick({monthly_fee: 201}, {}, "all"), false);
  assert.ok(pick({contract: true, excluded_phone_contract: false}, {gate: "contract"}, "all"));
  assert.equal(pick({contract: true, excluded_phone_contract: true}, {gate: "contract"}, "all"), false);
});

test("pack limits operate independently and monthly filters never substitute raw data for null", () => {
  const pack = {plan_type: "流量包", monthly_fee: 10, monthly_general_gb: 10, cny_per_gb: 1};
  assert.ok(pick(pack, {...presets(config), fee: 1, traffic: 100}));
  assert.equal(pick({...pack, cny_per_gb: 1.01}), false);
  assert.ok(pick({...pack, cny_per_gb: 1.01}, {...presets(config), "pack-price": 1.1}));
  const annual = {general_traffic_gb: 240, monthly_general_gb: null};
  assert.equal(pick(annual, {traffic: 20}, "all"), false);
  assert.ok(pick(annual, {traffic: 20, missing: "only"}, "all"));
  assert.ok(pick({monthly_general_gb: 0}, {traffic: 0}, "all"));
  assert.equal(pick({monthly_general_gb: 0}, {traffic: 0, missing: "only"}, "all"), false);
});

test("Beijing sale dates are inclusive and invalid dates remain unconfirmed", () => {
  assert.equal(saleStatus({online_date: "20261226", offline_date: "2026年12月26日"}, day), "在售");
  assert.equal(saleStatus({offline_date: "2026/12/25 08:00"}, day), "已下线");
  assert.equal(saleStatus({online_date: "2027-1-2"}, day), "未上线");
  assert.equal(saleStatus({online_date: "2026-02-29"}, day), "日期待核");
  assert.equal(saleStatus({online_date: "2027-01-01", offline_date: "2026-01-01"}, day), "日期待核");
  assert.equal(saleStatus({offline_date: "长期有效"}, day), "在售");
  for (const value of ["永久", "—", " 永久 ", "长期", "无", "不限", "-"]) {
    assert.equal(saleStatus({online_date: value, offline_date: value}, day), "在售");
  }
});

test("device offers stay hidden in every view and ordinary commitments remain searchable", () => {
  for (const view of ["default", "all", "broadband"]) {
    assert.equal(pick({excluded_phone_contract: true, is_broadband: true}, {}, view), false);
  }
  assert.ok(pick({contract: true, recommendation_eligible: false}, {}, "all"));
});

test("multiselect OR within fields, AND across fields, Beijing exclusions and reset scope", () => {
  const core = {region: ["北京"], source: ["中国联通", "中国移动"], plan_type: ["套餐"]};
  assert.ok(pick({}, core, "all"));
  assert.equal(pick({excluded_regions: ["北京"]}, core, "all"), false);
  assert.equal(pick({eligible_regions: ["江苏"]}, core, "all"), false);
  assert.equal(pick({source: "中国广电"}, core, "all"), false);
  assert.deepEqual(resetCommon({...core, fee: 99, voice: 50, search: "测试", channel: "线下"}, {}), core);
  assert.deepEqual(resetCommon(core, presets(config)), {...core, ...presets(config)});
});

test("broadband projection never combines two access options or sorts by another option", () => {
  const card = {is_broadband: true, broadband_mbps: 1000, access_options: [
    {access_method: "光纤", broadband_mbps: 1000, upload_mbps: 20},
    {access_method: "同轴(HFC)", broadband_mbps: 300, upload_mbps: 100}
  ]};
  assert.equal(pick(card, {access_method: ["光纤"], upload: 50}, "broadband"), false);
  assert.equal(pick(card, {bandwidth: 500, upload: 50}, "broadband"), false);
  const offer = pick(card, {upload: 50}, "broadband");
  assert.equal(offer.broadband_mbps, 300);
  assert.equal(offer.access_method, "同轴(HFC)");
  assert.equal(offer.access_options.length, 2);
});

test("numeric limits, free text and evidence must hold on the same tariff", () => {
  const card = {audiences: ["老用户"], sale_channels: ["营业厅", "线下"], sale_channel: "线下营业厅", use_scope: "在网一年", overage: "3元/GB",
    monthly_return: 10, expiry_fee: 88, overage_per_gb: 3, voice_minutes: 30, traffic_scope: ["手机通用", "夜间"]};
  const f = {audience: ["新用户", "老用户"], channel: "线下", "scope-text": "一年", "overage-text": "元/gb",
    refund: 10, expiry: 88, overage: 3, voice: 30, scope: ["夜间"], channels: ["APP", "线下"], "fee-min": 69};
  assert.ok(pick(card, f, "all"));
  for (const mismatch of [{refund: 11}, {expiry: 87}, {overage: 2}, {voice: 31}, {channel: "线上"}, {scope: ["定向"]},
    {channels: ["APP", "客服"]}, {"fee-min": 70}]) {
    assert.equal(pick(card, {...f, ...mismatch}, "all"), false);
  }
});

test("empty sort keys always trail known values, including zero and secondary keys", () => {
  const rows = [{monthly_fee: null}, {monthly_fee: 9, voice_minutes: 10}, {monthly_fee: 9, voice_minutes: 20}, {monthly_fee: 0}];
  for (const dir of [1, -1]) {
    const sorted = sortRows(rows.slice(), [{field: "monthly_fee", dir}, {field: "voice_minutes", dir: -1}], "all");
    assert.equal(sorted.at(-1).monthly_fee, null);
    assert.deepEqual(sorted.filter(r => r.monthly_fee === 9).map(r => r.voice_minutes), [20, 10]);
  }
});
