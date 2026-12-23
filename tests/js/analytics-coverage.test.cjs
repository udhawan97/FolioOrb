const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(require.resolve("../../static/js/analytics-charts.js"), "utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));

test("exposure refresh drops stale charts, ignores old requests and recovers USD weights", async () => {
    const nodes = {};
    for (const id of ["geo-exposure-list", "geo-empty", "treemap-empty", "treemap-label-overlay",
        "sector-tilt-chart", "sector-tilt-empty"]) {
        const title = { dataset: {} }, body = { dataset: {} };
        nodes[id] = {
            style: {}, innerHTML: "old weight", title, body,
            replaceChildren() { this.innerHTML = ""; },
            querySelector(selector) { return selector.endsWith("title") ? title : body; },
        };
    }
    const read = name => ({ allocation_complete: true, country_exposure: [{ name, weight_pct: 100 }] });
    let release;
    let exposure = new Promise(resolve => { release = resolve; });
    let priced = true;
    const warnings = [];
    const context = {
        window: {}, document: { getElementById: id => nodes[id], querySelectorAll: () => [] },
        requestAnimationFrame: fn => fn(), console: { warn: msg => warnings.push(msg) },
        isLocalIntelligenceMode: () => true, escapeHtml: String,
        hasCompletePrices: () => priced,
        cachedPortfolioExposure: read("Stale"),
        PortfolioWorkspace: {
            invalidate() {},
            cached: url => url.endsWith("/portfolio-exposure") ? exposure : Promise.resolve({}),
            response: async () => ({ json: async () => ({ has_data: false }) }),
        },
    };
    vm.runInNewContext(source, context);
    const charts = context.window.AnalyticsCharts;
    charts.setSubPane("exposure");
    priced = false;
    charts.onRefresh();
    await flush();
    release(read("Delayed"));
    await flush();
    assert.equal(nodes["geo-exposure-list"].innerHTML, "");
    assert.equal(nodes["treemap-label-overlay"].innerHTML, "");
    assert.equal(nodes["sector-tilt-chart"].innerHTML, "");
    assert.match(nodes["geo-empty"].body.textContent, /usable USD price/);
    assert.match(nodes["treemap-empty"].title.textContent, /unavailable/);
    priced = true;
    exposure = Promise.resolve({ ...read("Ineligible"), allocation_complete: false });
    charts.onRefresh(); await flush();
    assert.equal(nodes["geo-exposure-list"].innerHTML, "");
    exposure = Promise.resolve(read("Recovered"));
    charts.onRefresh(); await flush();
    assert.match(nodes["geo-exposure-list"].innerHTML, /Recovered/);
    assert.doesNotMatch(nodes["geo-exposure-list"].innerHTML, /Stale|Delayed|Ineligible/);
    assert.equal(nodes["geo-empty"].style.display, "none");
    assert.deepEqual(warnings, []);
});

function sizingHarness() {
    const nodes = {}, painted = new Map(), warnings = [];
    const zone = { active: false, classList: {
        contains: name => name === "vol-zone--choppy",
        toggle: (_, active) => { zone.active = active; },
        remove: () => { zone.active = false; },
    } };
    for (const id of ["beta-lens", "beta-layman-note", "beta-empty", "rolling-vol-empty",
        "rolling-vol-summary", "rolling-vol-trend", "rolling-vol-badge", "rolling-vol-zones",
        "rolling-vol-layman", "rolling-vol-chart", "risk-reward-chart", "risk-reward-empty",
        "macro-alignment-chart", "macro-alignment-empty", "macro-alignment-legend",
        "markets-portfolio-grid", "markets-portfolio-summary", "contribution-chart",
        "portfolio-outlook", "portfolio-outlook-quip", "portfolio-outlook-empty", "signal-board-grid",
        "verdict-mix-stats", "verdict-mix-bar", "verdict-mix-legend", "conviction-gap-summary",
        "conviction-gap-list", "confidence-spectrum-chart"]) {
        const title = { dataset: {} }, body = { dataset: {} };
        nodes[id] = {
            style: {}, dataset: {}, innerHTML: "", textContent: "", title, body,
            getContext: () => id,
            setAttribute(key) { if (key === "hidden") this.hidden = true; },
            replaceChildren() { this.innerHTML = this.textContent = ""; },
            querySelectorAll: () => [zone],
            querySelector: selector => selector.endsWith("title") ? title : body,
        };
    }
    const state = { priced: true, beta: 1.6, vol: 28, name: "Original", empty: false, wait: null };
    async function read(url) {
        const { beta, vol, name, empty, wait, failSignals, confidence = 75 } = state;
        const row = { ticker: name, name, allocation_pct: 100, geo_weight_pct: 65 };
        const endpoint = url.split("?")[0].split("/").at(-1);
        const metrics = {
            beta: { beta }, "rolling-volatility": { current_vol_pct: vol, series: [{ vol_pct: vol }] },
            "risk-metrics": { holdings: [row] }, "macro-alignment": { points: [row] },
            "market-context": { summary: name, markets: [] },
            all: { signals: { AAA: { action: "buy", confidence } }, portfolio_health: { quip: name } },
            contribution: { top_gainers: [{ ...row, contribution: 1 }] },
            "conviction-gaps": { gaps: [row], summary: { flagged: 1, total: 1, flagged_alloc_pct: 100 } },
            "confidence-spectrum": { avg_confidence: confidence },
        }[endpoint];
        if (wait && metrics) await wait;
        if (failSignals && endpoint === "all") throw new Error("fixture signals unavailable");
        return !empty && metrics ? { has_data: true, ...metrics } : { has_data: false };
    }
    const context = {
        window: {}, document: { getElementById: id => nodes[id], querySelectorAll: () => [], querySelector: () => null },
        chartTheme: () => ({}), uiScale: () => 1, tooltipOptions: () => ({}),
        html: (strings, ...values) => String.raw({ raw: strings }, ...values),
        latestHoldings: [{ ticker: "AAA", allocation_pct: 100 }],
        Chart: class {
            constructor(id, options) { this.id = id; painted.set(id, options.data.datasets[0].data); }
            destroy() { painted.delete(this.id); }
        },
        requestAnimationFrame: fn => fn(), console: { warn: (...args) => warnings.push(args.join(" ")) },
        FolioMarketState: { availableRows: rows => rows }, isLocalIntelligenceMode: () => true,
        hasCompletePrices: () => state.priced,
        PortfolioWorkspace: {
            invalidate() {}, cached: async () => ({}), json: read,
            response: async url => ({ ok: true, json: () => read(url) }),
        },
    };
    vm.runInNewContext(source, context);
    return { charts: context.window.AnalyticsCharts, nodes, painted, warnings, state, zone };
}

test("risk estimates, explanations and resize state clear on lost coverage or missing history and recover", async () => {
    const { charts, nodes, painted, warnings, state, zone } = sizingHarness();
    charts.setSubPane("risk");
    await flush();
    assert.deepEqual(warnings, []);
    assert.match(nodes["beta-lens"].innerHTML, /1\.60x/);
    assert.match(nodes["beta-layman-note"].textContent, /1\.6%/);
    assert.match(nodes["rolling-vol-layman"].innerHTML, /28\.0%/);
    assert.equal(zone.active, true);
    for (const reason of ["empty", "incomplete"]) {
        state.empty = reason === "empty";
        state.priced = reason !== "incomplete";
        charts.onRefresh();
        await flush();
        charts.onAnalyticsZoneEnter(); // invokes the same resize callback as window resize
        assert.equal(nodes["beta-lens"].innerHTML, "");
        assert.equal(nodes["beta-layman-note"].textContent, "");
        assert.equal(nodes["rolling-vol-summary"].hidden, true);
        assert.equal(nodes["rolling-vol-layman"].innerHTML, "");
        assert.equal(zone.active, false);
        if (!state.priced) {
            assert.equal(painted.size, 0);
            assert.match(nodes["beta-empty"].body.textContent, /usable USD price/);
            assert.match(nodes["rolling-vol-empty"].body.textContent, /usable USD price/);
        }
        Object.assign(state, { empty: false, priced: true, beta: 0.8, vol: 24 });
        charts.onRefresh();
        await flush();
        assert.match(nodes["beta-lens"].innerHTML, /0\.80x/);
        assert.match(nodes["rolling-vol-layman"].innerHTML, /24\.0%/);
        assert.equal(zone.active, true);
        assert.equal(painted.size, 2);
    }
    assert.deepEqual(warnings, []);
});

test("delayed risk and market responses cannot repaint after a pricing gap and recovery", async () => {
    const { charts, nodes, painted, warnings, state } = sizingHarness();
    let release;
    state.wait = new Promise(resolve => { release = resolve; });
    charts.setSubPane("markets");
    charts.setSubPane("risk");
    await flush();
    Object.assign(state, { priced: false, wait: null });
    charts.onRefresh();
    await flush();
    assert.equal(painted.size, 0);
    assert.equal(nodes["markets-portfolio-summary"].hidden, true);
    Object.assign(state, { priced: true, beta: 0.6, vol: 12, name: "Recovered" });
    charts.onRefresh();
    await flush();
    release();
    await flush();
    charts.onAnalyticsZoneEnter();
    assert.deepEqual(warnings, []);
    assert.match(nodes["beta-lens"].innerHTML, /0\.60x/);
    assert.match(nodes["rolling-vol-layman"].innerHTML, /12\.0%/);
    assert.equal(painted.get("risk-reward-chart")[0].ticker, "Recovered");
    assert.match(nodes["macro-alignment-legend"].innerHTML, /Recovered/);
    assert.equal(nodes["markets-portfolio-summary"].textContent, "Recovered");
});

test("Signals clears weighted results immediately, survives a failed read and ignores late earlier results", async () => {
    const { charts, nodes, warnings, state } = sizingHarness();
    const outlook = nodes["portfolio-outlook"];
    const weighted = ["verdict-mix-bar", "verdict-mix-legend", "verdict-mix-stats", "contribution-chart",
        "conviction-gap-list", "conviction-gap-summary", "confidence-spectrum-chart"];
    charts.setSubPane("signals");
    await flush();
    assert.deepEqual(warnings, []);
    assert.equal(outlook.hidden, false);
    for (const id of weighted) assert.ok(nodes[id].innerHTML, id);

    let release;
    state.wait = new Promise(resolve => { release = resolve; });
    charts.onRefresh();
    assert.equal(outlook.hidden, true);
    for (const id of weighted) assert.equal(nodes[id].innerHTML, "", id);
    await flush();
    Object.assign(state, { wait: null, failSignals: true });
    charts.onRefresh();
    await flush();
    assert.equal(outlook.hidden, true);
    assert.equal(outlook.style.display, "none");
    assert.equal(nodes["portfolio-outlook-empty"].style.display, "");
    assert.match(nodes["portfolio-outlook-empty"].body.textContent, /Refresh/);
    assert.equal(warnings.length, 1);
    assert.match(warnings[0], /fixture signals unavailable/);

    Object.assign(state, { failSignals: false, name: "Recovered", confidence: 83 });
    charts.onRefresh();
    await flush();
    release();
    await flush();
    assert.equal(outlook.hidden, false);
    assert.equal(outlook.style.display, "");
    assert.equal(nodes["portfolio-outlook-quip"].textContent, "Recovered");
    for (const id of ["contribution-chart", "conviction-gap-list"]) assert.match(nodes[id].innerHTML, /Recovered/);
    assert.match(nodes["confidence-spectrum-chart"].innerHTML, /83%/);

    charts.setSubPane("exposure");
    state.priced = false;
    charts.onRefresh();
    assert.equal(outlook.hidden, true);
    charts.setSubPane("signals");
    await flush();
    assert.match(nodes["signal-board-grid"].innerHTML, /AAA/);
    assert.match(nodes["portfolio-outlook-empty"].body.textContent, /usable USD price/);
    for (const id of weighted) assert.equal(nodes[id].innerHTML, "", id);
    assert.equal(warnings.length, 1);
});
