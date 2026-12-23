const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const script = fs.readFileSync(require.resolve("../../static/js/updates.js"), "utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));

async function harness({ launch = {}, saved = true } = {}) {
    const elements = new Map();
    function element() {
        return {
            textContent: "", checked: false, disabled: false, children: [], listeners: {},
            classList: { add() {}, remove() {}, toggle() {} }, setAttribute() {}, focus() {},
            addEventListener(event, listener) { this.listeners[event] = listener; },
            appendChild(child) { this.children.push(child); },
            click() { if (!this.disabled) (this.onclick || this.listeners.click)(); },
            check(value) { this.checked = value; this.listeners.change?.(); },
        };
    }
    function get(id) {
        if (!elements.has(id)) elements.set(id, element());
        return elements.get(id);
    }
    const document = { getElementById: get, body: element(), createElement: element };
    const window = {
        location: { search: "" }, setTimeout() {},
        FolioModalSurface: { open: () => ({ close() {} }) },
    };
    const requests = [];
    const routes = {
        "/api/system/version": { version: "5.16.1", ...launch },
        "/api/system/rollback/status": { can_rollback: true, can_restore_settings: saved },
        "/api/system/update/settings": {},
        "/api/system/update/status": { status: "idle" },
        "/api/system/rollback": { status: "rollback_pending" },
    };
    async function fetch(path, options) {
        assert.ok(path in routes, path);
        if (options?.method === "POST") requests.push(JSON.parse(options.body));
        return { ok: true, json: async () => routes[path] };
    }
    vm.runInNewContext(script, { document, window, fetch, requestAnimationFrame: fn => fn() });
    await flush();
    const content = node => [node.textContent, ...node.children.map(content)].join(" ");
    return { get, requests, toast: content(document.body) };
}

for (const [data, settings, available] of [
    [false, false, true], [true, false, true], [true, true, true], [true, false, false],
]) {
    test("rollback consent " + JSON.stringify({ data, settings, available }), async () => {
        const { get, requests } = await harness({ saved: available });
        get("update-restore").click();
        const database = get("update-rollback-restore-data");
        const environment = get("update-rollback-restore-settings");
        assert.ok(environment.disabled);
        database.check(true);
        assert.equal(environment.disabled, !available);
        if (available) environment.check(true);
        database.check(false);
        assert.equal(environment.checked, false);
        assert.ok(environment.disabled);
        database.check(true);
        if (available) environment.check(true);
        get("update-secondary").click();
        get("update-restore").click();
        assert.equal(database.checked, false);
        assert.equal(environment.checked, false);
        database.check(data);
        if (settings) environment.check(true);
        get("update-primary").click();
        await flush();
        assert.deepEqual(requests, [{ restore_data: data, restore_settings: settings }]);
        assert.equal(get("update-sheet-title").textContent, "Rollback queued");
        assert.ok(get("update-restore").disabled);
    });
}

test("launch status gives failure priority and makes no integrity claims", async () => {
    const { toast } = await harness({ launch: { update_failed: true, just_updated: true } });
    assert.match(toast, /couldn't be installed/);
    assert.match(toast, /Running FolioOrb 5\.16\.1/);
    assert.doesNotMatch(toast, /updated to|verified|holdings|safe/i);
});

test("a manual version change reports only the running version", async () => {
    const { toast } = await harness({ launch: { just_updated: true, previous_version: "6.0.0" } });
    assert.match(toast, /Running FolioOrb 5\.16\.1/);
    assert.doesNotMatch(toast, /updated to|verified|holdings|safe/i);
});

test("partial restore displays a settings warning before any downgrade", async () => {
    const { toast } = await harness({ launch: { restore_notice: "held" } });
    assert.match(toast, /Database restored.*Settings could not be restored.*Installer paused/);
    assert.match(toast, /Backup Vault/);
});
