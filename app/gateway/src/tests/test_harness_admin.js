// Run with: node app/gateway/src/tests/test_harness_admin.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const template = fs.readFileSync(path.join(__dirname, '../templates/harness_admin.html'), 'utf8');
const script = template.match(/<script>([\s\S]*?)<\/script>/)[1];

// Small DOM boundary: execute the complete shipped script, including event handlers.
class Element {
    constructor(tag = 'div') {
        this.tagName = tag;
        this.children = [];
        this.hidden = false;
        this.disabled = false;
        this.value = '';
        this.open = false;
        this.style = {};
        this.classList = {toggle() {}, add() {}};
    }
    set textContent(value) {this.text = value; this.children = [];}
    get textContent() {return this.text ?? '';}
    append(...children) {this.children.push(...children);}
    replaceChildren(...children) {this.children = children; this.text = '';}
    addEventListener() {}
    close() {this.open = false;}
}

function page(fetch) {
    const elements = new Map();
    const get = id => {
        if (!elements.has(id)) elements.set(id, new Element());
        return elements.get(id);
    };
    const context = vm.createContext({
        document: {getElementById: get, createElement: tag => new Element(tag), createTextNode: String},
        fetch, Headers, AbortController, DOMException, URLSearchParams,
        clearInterval() {}, setInterval() {}, navigator: {}, console,
    });
    vm.runInContext(script, context);
    vm.runInContext("accessToken='test-token'; authGeneration=1;", context);
    return {get, context, run: source => vm.runInContext(source, context)};
}

const response = (body, status = 200) => ({ok: status >= 200 && status < 300, status, json: async () => body});
const accountData = login => ({month: '2026-12', accounts: [{
    id: 1, login, name: 'Test', surname: 'Account', role: 'user',
    used_tokens: 4, monthly_token_limit: null, remaining_tokens: null, projects: [],
}]});
function deferred() {
    let resolve;
    const promise = new Promise(done => {resolve = done;});
    return {promise, resolve};
}
const tick = () => new Promise(resolve => setImmediate(resolve));

test('logout clears account data and ignores a body delivered after logout', async () => {
    const body = deferred();
    let signal;
    const p = page(async (_url, options) => {
        signal = options.signal;
        return {ok: true, status: 200, json: () => body.promise};
    });
    const loading = p.run('loadAccounts()');
    await tick();
    p.get('accountsList').append(new Element());
    p.run('endSession()');
    assert.equal(signal.aborted, true);
    assert.equal(p.get('accountsPanel').hidden, true);
    assert.equal(p.get('accountsList').children.length, 0);
    body.resolve(accountData('old-admin'));
    await loading;
    assert.equal(p.get('accountsList').children.length, 0);
    assert.equal(p.get('accountsStatus').textContent, '');
});

test('late account response cannot replace a newer response', async () => {
    const first = deferred();
    let count = 0;
    const p = page(async () => ++count === 1
        ? {ok: true, status: 200, json: () => first.promise}
        : response(accountData('newer')));
    const older = p.run('loadAccounts()');
    await tick();
    await p.run('loadAccounts()');
    first.resolve(accountData('older'));
    await older;
    assert.match(p.get('accountsList').children[0].children[0].textContent, /newer/);
    assert.equal(p.get('accountsList').children.length, 1);
});

test('closing the accounts panel aborts its pending request', async () => {
    const body = deferred();
    let signal;
    const p = page(async (_url, options) => {
        signal = options.signal;
        return {ok: true, status: 200, json: () => body.promise};
    });
    const loading = p.run('loadAccounts()');
    await tick();
    await p.get('accountsToggle').onclick();
    assert.equal(signal.aborted, true);
    body.resolve(accountData('hidden'));
    await loading;
    assert.equal(p.get('accountsList').children.length, 0);
});

test('a previous login cannot populate accounts in a new session', async () => {
    const oldBody = deferred();
    let requests = 0;
    const p = page(async () => ++requests === 1
        ? {ok: true, status: 200, json: () => oldBody.promise}
        : response(accountData('new-session')));
    const oldLoad = p.run('loadAccounts()');
    await tick();
    p.run("endSession(); accessToken='new-token'; ++authGeneration;");
    await p.get('accountsToggle').onclick();
    oldBody.resolve(accountData('old-session'));
    await oldLoad;
    assert.match(p.get('accountsList').children[0].children[0].textContent, /new-session/);
});

test('close and reopen ignores the previous panel request', async () => {
    const oldBody = deferred();
    let requests = 0;
    const p = page(async () => ++requests === 1
        ? {ok: true, status: 200, json: () => oldBody.promise}
        : response(accountData('reopened')));
    const oldLoad = p.run('loadAccounts()');
    await tick();
    await p.get('accountsToggle').onclick();
    await p.get('accountsToggle').onclick();
    oldBody.resolve(accountData('before-close'));
    await oldLoad;
    assert.match(p.get('accountsList').children[0].children[0].textContent, /reopened/);
});

test('invalid limits do not issue PUT requests', async () => {
    let requests = 0;
    const p = page(async () => {requests++; return response({});});
    for (const value of ['-1', '1.5', 'NaN', '9007199254740992']) {
        p.context.input = {value}; p.context.button = {disabled: false};
        await p.run('saveLimit(1,input,button)');
        assert.match(p.get('accountsStatus').textContent, /целым неотрицательным/);
        assert.equal(p.context.button.disabled, false);
    }
    assert.equal(requests, 0);
});

test('saving supports unlimited, zero and positive limits and refreshes accounts', async () => {
    const bodies = [];
    let refreshes = 0;
    const p = page(async (url, options) => {
        assert.equal(options.headers.get('Authorization'), 'Bearer test-token');
        if (options.method === 'PUT') {
            bodies.push(JSON.parse(options.body));
            return response({});
        }
        assert.equal(url, '/v1/admin/accounts');
        refreshes++;
        return response(accountData('updated'));
    });
    for (const value of ['', '0', '25']) {
        p.context.input = {value}; p.context.button = {disabled: false};
        await p.run('saveLimit(1,input,button)');
        assert.equal(p.context.button.disabled, false);
    }
    assert.deepEqual(bodies, [{monthly_token_limit: null}, {monthly_token_limit: 0}, {monthly_token_limit: 25}]);
    assert.equal(refreshes, 3);
});

test('failed saves report network and HTTP errors and re-enable the button', async () => {
    for (const failure of [() => {throw new Error('offline');}, () => response({}, 422)]) {
        const p = page(async () => failure());
        p.context.input = {value: '1'}; p.context.button = {disabled: false};
        await p.run('saveLimit(1,input,button)');
        assert.match(p.get('accountsStatus').textContent, /Ошибка:/);
        assert.equal(p.context.button.disabled, false);
    }
});

test('logout aborts a pending save and its late result cannot refresh accounts', async () => {
    const pending = deferred();
    let requests = 0, signal;
    const p = page(async (_url, options) => {requests++; signal = options.signal; return pending.promise;});
    p.context.input = {value: '1'}; p.context.button = {disabled: false};
    const saving = p.run('saveLimit(1,input,button)');
    assert.equal(p.context.button.disabled, true);
    p.run('endSession()');
    assert.equal(signal.aborted, true);
    pending.resolve(response({}));
    await saving;
    assert.equal(requests, 1);
    assert.equal(p.get('accountsStatus').textContent, '');
});

test('a repeated click during saving cannot issue a second PUT', async () => {
    const pending = deferred();
    let puts = 0;
    const p = page(async (_url, options) => {
        if (options.method === 'PUT') {puts++; return pending.promise;}
        return response(accountData('saved'));
    });
    p.context.input = {value: '1'}; p.context.button = {disabled: false};
    const saving = p.run('saveLimit(1,input,button)');
    await p.run('saveLimit(1,input,button)');
    assert.equal(puts, 1);
    pending.resolve(response({}));
    await saving;
    assert.equal(p.context.button.disabled, false);
});

test('parallel account saves each refresh after their PUT completes', async () => {
    const firstPut = deferred(), secondPut = deferred();
    let reads = 0;
    const p = page(async (url, options) => {
        if (options.method === 'PUT') {
            return url.includes('/1/') ? firstPut.promise : secondPut.promise;
        }
        return response(accountData(++reads === 1 ? 'first-saved' : 'both-saved'));
    });
    p.context.firstInput = {value: '1'}; p.context.firstButton = {disabled: false};
    p.context.secondInput = {value: '2'}; p.context.secondButton = {disabled: false};
    const first = p.run('saveLimit(1,firstInput,firstButton)');
    const second = p.run('saveLimit(2,secondInput,secondButton)');
    firstPut.resolve(response({}));
    await first;
    assert.equal(reads, 1);
    assert.match(p.get('accountsList').children[0].children[0].textContent, /first-saved/);
    secondPut.resolve(response({}));
    await second;
    assert.equal(reads, 2);
    assert.match(p.get('accountsList').children[0].children[0].textContent, /both-saved/);
    assert.equal(p.context.firstButton.disabled, false);
    assert.equal(p.context.secondButton.disabled, false);
});

test('admin can enter the viewer while the Harness database is unavailable', async () => {
    const urls = [];
    const p = page(async url => {
        urls.push(url);
        if (url === '/v1/auth/login') return response({access_token: 'admin-token'});
        if (url === '/v1/admin/harness/access') return response({status: 'ok'});
        if (url.startsWith('/v1/admin/harness/runs?')) return response({detail: 'Harness database is unavailable'}, 503);
        throw new Error('Unexpected request: ' + url);
    });
    await p.get('loginForm').onsubmit({preventDefault() {}});
    assert.equal(p.get('viewer').hidden, false);
    assert.equal(p.get('loginPanel').hidden, true);
    assert.equal(urls[1], '/v1/admin/harness/access');
    assert.match(p.get('status').textContent, /503/);
});
