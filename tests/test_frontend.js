const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '..', 'static', 'app.js'), 'utf8');
const functionNames = ['droppedShowChoices', 'filterDroppedTitles', 'resumeReviewRows', 'describeLogEntry', 'exportBasename', 'normaliseExportEntryName', 'matchesListExportEntry',
    'signInError', 'migrationStartError', 'migrationPayload', 'filterSyncOptions', 'restoredMigrationProgress', 'migrationOutcome', 'isTerminalMigrationEvent', 'forgetMigration', 'waitingMessage', 'finalizeMigration', 'renderStageResults', 'clearPrivateLocalData', 'setPrivateDataExpiry', 'expirePrivateLocalData'];
const extracted = functionNames.map(name => {
    const match = source.match(new RegExp('^(?:async )?function ' + name + '\\([^]*?^}', 'm'));
    assert.ok(match, `The application exposes ${name}`);
    return match[0];
}).join('\n');
const datasetNames = source.match(/const traktWantedFiles = \[[^]*?\];/)[0];
const stageIds = source.match(/const MIGRATION_STAGE_IDS = \[[^]*?\];/)[0];

function storageFixture() {
    const state = { closed: 0, transaction: null };
    const db = {
        close: () => { state.closed += 1; },
        transaction: () => {
            state.transaction = { objectStore: () => ({ put: () => ({}), delete: () => ({}) }) };
            return state.transaction;
        },
    };
    const context = vm.createContext({ openDatabase: async () => db });
    for (const name of ['setDatabase', 'clearDatabase']) {
        vm.runInContext(source.match(new RegExp('^async function ' + name + '\\([^]*?^}', 'm'))[0], context);
    }
    return { context, state };
}

test('export writes and cleanup finish only after the storage transaction commits', async () => {
    for (const operation of ['setDatabase', 'clearDatabase']) {
        const { context, state } = storageFixture();
        let settled = false;
        const result = context[operation]({}, 'fixture', 1, 'fixture', 'fixture').then(() => { settled = true; });
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(settled, false);
        state.transaction.oncomplete();
        await result;
        assert.equal(settled, true);
        assert.equal(state.closed, 1);
    }
});

test('an aborted export transaction fails instead of allowing a reload', async () => {
    const { context, state } = storageFixture();
    const result = context.setDatabase({}, 'fixture', 1, 'fixture', 'fixture');
    await new Promise(resolve => setImmediate(resolve));
    state.transaction.error = new Error('synthetic storage failure');
    state.transaction.onabort();
    await assert.rejects(result, /synthetic storage failure/);
    assert.equal(state.closed, 1);
});

function browserFixture(initialStorage = {}, checkboxes = []) {
    const storage = new Map(Object.entries(initialStorage));
    const state = { clearCalls: 0, alerts: [], dots: new Map() };
    const context = vm.createContext({
        document: {
            querySelectorAll: () => checkboxes,
            querySelector: selector => state.dots.get(selector) || null,
        },
        localStorage: {
            getItem: key => storage.has(key) ? storage.get(key) : null,
            setItem: (key, value) => storage.set(key, String(value)),
            removeItem: key => storage.delete(key),
        },
        alert: message => state.alerts.push(message),
        clearDatabase: async () => { state.clearCalls += 1; },
        TRAKT_DB_NAME: 'fixture', TRAKT_DB_VERSION: 1, TRAKT_STORE_NAME: 'fixture', TRAKT_DATA_KEY: 'fixture',
    });
    vm.runInContext(datasetNames + '\n' + stageIds + '\n' + extracted, context);
    return { context, storage, state };
}

function streamFixture(initialStorage = {}) {
    const fixture = browserFixture({ events_url: '/fixture/events', trakt_data_file: 'fixture.zip', migration_logs: 'fixture-log', ...initialStorage });
    const { context, state } = fixture;
    Object.assign(state, { closeCalls: 0, reloadCalls: 0, progress: [], messages: [], streams: 0, asked: [], timers: [],
        leave: { hidden: true, addEventListener: (name, handler) => { state.leave[name] = handler; } } });
    context.document.getElementById = id => id === 'leave-migration' ? state.leave : null;
    Object.assign(context, {
        mark_form_as_hidden: () => {},
        updateProgressBar: value => state.progress.push(value),
        appendMigrationLog: entry => state.messages.push(entry),
        setMigrationMessage: message => { state.message = message; },
        isPageUnloading: false,
        location: { reload: () => { state.reloadCalls += 1; } },
        sessionStorage: { setItem: (key, value) => { state[key] = value; } },
        confirm: () => state.confirmed,
        setTimeout: (callback, delay) => { state.timers.push({ callback, delay }); },
        fetch: async url => {
            state.asked.push(url);
            if (!state.jobStatus) throw new Error('synthetic network failure');
            return { status: state.jobStatus };
        },
        EventSource: class {
            static CLOSED = 2;
            addEventListener(name, handler) { this[name] = handler; }
            constructor(url) { this.url = url; state.stream = this; state.streams += 1; }
            close() { state.closeCalls += 1; }
        },
    });
    state.refuse = async jobStatus => {
        state.jobStatus = jobStatus;
        state.stream.readyState = 2;
        state.stream.onerror();
        await new Promise(resolve => setImmediate(resolve));
    };
    // Execute the real EventSource setup and callback, rather than duplicating
    // the application's dispatch condition in this regression test.
    vm.runInContext(source.slice(source.indexOf('const eventsUrl = localStorage.getItem("events_url");'), source.lastIndexOf('})();')), context);
    return fixture;
}

test('nested ZIP entries and split dataset names normalize to supported datasets', () => {
    const { context } = browserFixture();
    assert.equal(context.normaliseExportEntryName('export-folder/watched-playback.json'), 'watched-playback');
    assert.equal(context.normaliseExportEntryName('export.folder\\watched-history-2.JSON'), 'watched-history');
    assert.equal(context.normaliseExportEntryName('folder/user-profile.json'), 'user-profile');
    assert.equal(context.normaliseExportEntryName('folder/notes.txt'), null);
    assert.equal(context.normaliseExportEntryName('folder/lists-list-123.json'), null);
});

test('list item chunks match the exact list ID inside nested folders', () => {
    const { context } = browserFixture();
    assert.equal(context.matchesListExportEntry('folder/lists-list-12-1.json', 12), true);
    assert.equal(context.matchesListExportEntry('folder/lists-list-12_2.json', 12), true);
    assert.equal(context.matchesListExportEntry('folder/lists-list-123.json', 12), false);
    assert.equal(context.matchesListExportEntry('folder/lists-list-12.txt', 12), false);
});

test('a watchlist-only export is filtered without fabricating missing playback or history', () => {
    const { context } = browserFixture();
    const options = { sync_watchlist_choice: true, trakt_data: { 'lists-watchlist': [{ type: 'movie' }] } };
    assert.equal(context.filterSyncOptions(options), options);
    assert.equal(options.trakt_data['lists-watchlist'].length, 1);
    assert.equal(Object.hasOwn(options.trakt_data, 'watched-playback'), false);
    assert.equal(Object.hasOwn(options.trakt_data, 'watched-history'), false);
});

test('an absent selected playback dataset is left absent for explicit server failure', () => {
    const { context } = browserFixture();
    const options = { sync_movie_resume_points_choice: true, trakt_data: {} };
    context.filterSyncOptions(options);
    assert.equal(Object.hasOwn(options.trakt_data, 'watched-playback'), false);
});

test('media and list selections filter only the requested records', () => {
    const { context } = browserFixture({}, [{ checked: true, id: 'list-2' }, { checked: false, id: 'list-1' }]);
    const options = { sync_lists_choice: true, sync_show_resume_points_choice: true,
        trakt_data: { 'watched-playback': [{ type: 'movie' }, { type: 'episode' }], 'lists-lists': [{ ids: { trakt: 1 } }, { ids: { trakt: 2 } }] } };
    context.filterSyncOptions(options);
    assert.deepEqual(options.trakt_data['watched-playback'], [{ type: 'episode' }]);
    assert.deepEqual(options.trakt_data['lists-lists'], [{ ids: { trakt: 2 } }]);
});

test('legacy six-of-seven progress restores to86 percent rather than100', () => {
    const { context } = browserFixture();
    assert.equal(Math.round(context.restoredMigrationProgress(null, '6')), 86);
    assert.equal(context.restoredMigrationProgress(null, '7'), 100);
    assert.equal(context.restoredMigrationProgress('0', '7'), 0);
    assert.equal(context.restoredMigrationProgress('bad', '7'), 0);
});

test('partial completion preserves export and selects only failed stages for manual retry', async () => {
    const { context, storage, state } = browserFixture({ events_url: '/fixture', trakt_data_file: 'fixture.zip', migration_logs: 'fixture-log' });
    await context.finalizeMigration({ type: 'complete', success: false, steps: [
        { name: 'watchlist', option: 'sync_watchlist_choice', status: 'completed' },
        { name: 'show resume points', option: 'sync_show_resume_points_choice', status: 'failed' },
    ] });
    assert.equal(state.clearCalls, 0);
    assert.equal(storage.get('trakt_data_file'), 'fixture.zip');
    assert.equal(storage.get('migration_logs'), 'fixture-log');
    assert.deepEqual(JSON.parse(storage.get('migration_retry_options')), ['sync_show_resume_points_choice']);
    assert.equal(storage.has('events_url'), false);
    assert.match(state.alerts[0], /did not fully succeed/);
});

test('a contradictory success flag cannot hide a failed stage', () => {
    const { context } = browserFixture();
    const outcome = context.migrationOutcome({ type: 'complete', success: true, steps: [{ option: 'sync_lists_choice', status: 'failed' }] });
    assert.equal(outcome.success, false);
});

test('completed stages keep the job, export and logs until an explicit terminal event', async () => {
    const { context, storage, state } = browserFixture({ events_url: '/fixture', trakt_data_file: 'fixture.zip', migration_logs: 'fixture-log' });
    for (let step = 1; step <= 7; step += 1) {
        const event = { type: 'progress', status: 'completed', step, progress: Math.round(step / 7 * 100), steps: [{ status: 'completed' }] };
        assert.equal(context.isTerminalMigrationEvent(event), false);
        assert.equal(context.migrationOutcome(event).success, false);
        assert.equal(await context.finalizeMigration(event), null);
        assert.equal(storage.get('events_url'), '/fixture');
        assert.equal(storage.get('trakt_data_file'), 'fixture.zip');
    }
    assert.equal(state.clearCalls, 0);
    assert.equal(state.alerts.length, 0);
    await context.finalizeMigration({ type: 'complete', success: true, steps: [{ status: 'completed' }] });
    assert.equal(state.clearCalls, 1);
    assert.equal(storage.has('events_url'), false);
});

test('the live event handler stays connected through completed stages and finalizes once', async () => {
    const { storage, state } = streamFixture();
    const dispatch = entry => state.stream.onmessage({ data: JSON.stringify(entry) });
    assert.equal(state.stream.url, '/fixture/events');
    for (let step = 1; step <= 7; step += 1) {
        await dispatch({ type: 'progress', status: 'completed', step, progress: Math.round(step / 7 * 100), steps: [{ status: 'completed' }] });
        assert.equal(state.closeCalls, 0);
        assert.equal(state.reloadCalls, 0);
        assert.equal(state.clearCalls, 0);
        assert.equal(state.alerts.length, 0);
        assert.equal(storage.get('events_url'), '/fixture/events');
        assert.equal(storage.get('trakt_data_file'), 'fixture.zip');
    }
    assert.equal(state.progress.at(-1), 100);
    const complete = { type: 'complete', success: true, steps: [{ status: 'completed' }] };
    await dispatch(complete);
    assert.equal(state.closeCalls, 1);
    assert.equal(state.reloadCalls, 1);
    assert.equal(state.clearCalls, 1);
    assert.equal(state.alerts.length, 1);
    assert.equal(storage.has('events_url'), false);
    assert.equal(storage.has('trakt_data_file'), false);
    const messageCount = state.messages.length;
    await dispatch(complete);
    await dispatch({ type: 'progress', status: 'completed', progress: 14 });
    assert.equal(state.closeCalls, 1);
    assert.equal(state.reloadCalls, 1);
    assert.equal(state.clearCalls, 1);
    assert.equal(state.alerts.length, 1);
    assert.equal(state.messages.length, messageCount);
    assert.equal(state.progress.at(-1), 100);
});

test('terminal success requires an explicit success true flag', async () => {
    const { context, storage, state } = browserFixture({ trakt_data_file: 'fixture.zip' });
    assert.equal(context.isTerminalMigrationEvent({ type: 'critical' }), true);
    assert.equal(context.isTerminalMigrationEvent({ type: 'complete' }), true);
    assert.equal(context.isTerminalMigrationEvent({ status: 'completed' }), false);
    await context.finalizeMigration({ type: 'complete' });
    assert.equal(state.clearCalls, 0);
    assert.equal(storage.get('trakt_data_file'), 'fixture.zip');
});

test('critical failures keep export and all unrun selected stages available', async () => {
    const { context, storage, state } = browserFixture({ trakt_data_file: 'fixture.zip' });
    await context.finalizeMigration({ type: 'critical', success: false, failed_steps: ['sync_movie_resume_points_choice'] });
    assert.equal(state.clearCalls, 0);
    assert.equal(storage.get('trakt_data_file'), 'fixture.zip');
    assert.deepEqual(JSON.parse(storage.get('migration_retry_options')), ['sync_movie_resume_points_choice']);
});

test('the final message tells how many items each stage imported', async () => {
    const { context, state } = browserFixture();
    const steps = [{ name: 'lists', status: 'skipped' }, { name: 'dropped shows', status: 'completed', totals: { added: 2, present: 1, failed: 0 } }];
    await context.finalizeMigration({ type: 'complete', success: true, steps });
    assert.equal(state.alerts[0], 'Migration completed successfully.\ndropped shows: 2 added, 1 already in PMDB, 0 not imported');
    steps.push({ name: 'show resume points', option: 'sync_show_resume_points_choice', status: 'failed' });
    await context.finalizeMigration({ type: 'complete', success: false, steps });
    assert.match(state.alerts[1], /Unfinished: show resume points\..*\ndropped shows: 2 added, 1 already in PMDB, 0 not imported$/);
    await context.finalizeMigration({ type: 'complete', success: true, steps: [{ status: 'completed' }] });
    assert.match(state.alerts[2], /Check the logs/);
});

test('only successful completion removes export data and preserves logs', async () => {
    const { context, storage, state } = browserFixture({ trakt_data_file: 'fixture.zip', migration_logs: 'fixture-log' });
    await context.finalizeMigration({ type: 'complete', success: true, steps: [{ status: 'completed' }] });
    assert.equal(state.clearCalls, 1);
    assert.equal(storage.has('trakt_data_file'), false);
    assert.equal(storage.get('migration_logs'), 'fixture-log');
});

function privacyFixture(initial) {
    const fixture = browserFixture(initial);
    vm.runInContext('const LOCAL_DATA_TTL_MS = 86400000; const PRIVATE_LOCAL_KEYS = ["trakt_data", "trakt_data_file", "migration_logs", "migration_retry_options"];', fixture.context);
    return fixture;
}

test('expired browser data is removed but a running job remains reconnectable', async () => {
    const {context, storage, state} = privacyFixture({private_data_expires_at: '1', trakt_data_file: 'test.zip', migration_logs: 'private', events_url: '/job/events'});
    assert.equal(await context.expirePrivateLocalData(), true);
    assert.equal(state.clearCalls, 1);
    assert.equal(storage.has('migration_logs'), false);
    assert.equal(storage.has('trakt_data_file'), false);
    assert.equal(storage.get('events_url'), '/job/events');
});

test('unexpired exports remain available for retry and legacy storage gets a deadline', async () => {
    const {context, storage, state} = privacyFixture({trakt_data_file: 'test.zip'});
    assert.equal(await context.expirePrivateLocalData(), false);
    assert.ok(Number(storage.get('export_expires_at')) > Date.now());
    assert.equal(await context.expirePrivateLocalData(), false);
    assert.equal(state.clearCalls, 0);
});

test('session revocation closes the stream without forgetting or resubmitting the job', () => {
    const {storage, state} = streamFixture();
    state.stream.session_expired();
    assert.equal(state.closeCalls, 1);
    assert.equal(storage.get('events_url'), '/fixture/events');
    assert.equal(state.clearCalls, 0);
    assert.match(state.message, /Connect PMDB with the same key/);
});

test('a job the server no longer has gives the form back with its unfinished stages selected', async () => {
    const {storage, state} = streamFixture({
        migration_last_event: '12', migration_progress_percent: '40',
        migration_steps: JSON.stringify([{id: 'watchlist', option: 'sync_watchlist_choice', status: 'completed'}, {id: 'lists', option: 'sync_lists_choice', status: 'failed'}]),
        migration_retry_options: JSON.stringify(['sync_watchlist_choice', 'sync_lists_choice', 'sync_dropped_shows_choice']),
    });
    await state.refuse(404);
    assert.deepEqual(state.asked, ['/fixture']);
    assert.deepEqual(['events_url', 'migration_last_event', 'migration_progress_percent', 'migration_steps'].filter(key => storage.has(key)), []);
    assert.deepEqual(JSON.parse(storage.get('migration_retry_options')), ['sync_lists_choice', 'sync_dropped_shows_choice']);
    assert.equal(storage.get('trakt_data_file'), 'fixture.zip');
    assert.equal(state.clearCalls, 0);
    assert.match(state.session_action_message, /no longer has your last migration/);
    assert.equal(state.reloadCalls, 1);
});

test('a job that cannot be shown to this visitor is explained, kept, and can be left on request', async () => {
    for (const [status, explanation] of [[401, /same key/], [403, /another PMDB account/]]) {
        const {storage, state} = streamFixture();
        assert.equal(state.leave.hidden, true);
        await state.refuse(status);
        assert.match(state.message, explanation);
        assert.equal(state.leave.hidden, false);
        assert.equal(state.timers.length, 0);
        state.confirmed = false;
        state.leave.click();
        assert.equal(storage.get('events_url'), '/fixture/events');
        assert.equal(state.reloadCalls, 0);
        state.confirmed = true;
        state.leave.click();
        assert.equal(storage.has('events_url'), false);
        assert.equal(storage.get('trakt_data_file'), 'fixture.zip');
        assert.equal(state.reloadCalls, 1);
    }
});

test('an unreachable server is asked again until the job can be followed', async () => {
    const {storage, state} = streamFixture();
    await state.refuse(0);
    for (const status of [502, 200]) {
        assert.match(state.message, /cannot be reached/);
        assert.equal(state.leave.hidden, false);
        const {callback, delay} = state.timers.shift();
        assert.ok(delay >= 1000);
        state.jobStatus = status;
        await callback();
    }
    assert.equal(state.streams, 1);
    state.timers.shift().callback();
    assert.equal(state.streams, 2);
    assert.equal(state.leave.hidden, true);
    assert.equal(storage.get('events_url'), '/fixture/events');
});

test('a dropped connection is left to the browser, which reconnects by itself', () => {
    const {state} = streamFixture();
    state.stream.readyState = 0;
    state.stream.onerror();
    assert.match(state.message, /Reconnecting/);
    assert.deepEqual(state.asked, []);
    assert.equal(state.closeCalls, 0);
});

test('events repeated after a reload update the page but are logged once, and counts are not logged', async () => {
    const {storage, state} = streamFixture({migration_last_event: '2'});
    const send = (lastEventId, entry) => state.stream.onmessage({lastEventId, data: JSON.stringify(entry)});
    await send('1', {type: 'log', message: 'first'});
    await send('2', {type: 'item_progress', step: 1, completed: 5, total: 10, stage: 'watchlist'});
    assert.equal(state.message, 'watchlist: 5 / 10');
    await send('3', {type: 'log', message: 'third'});
    await send('4', {type: 'item_progress', step: 1, completed: 6, total: 10, stage: 'watchlist'});
    assert.equal(storage.get('migration_last_event'), '4');
    // The stored result of a finished job has no number of its own, so the browser reports the previous one.
    await send('4', {type: 'complete', success: true});
    assert.deepEqual(state.messages.map(entry => entry.message || entry.type), ['third', 'complete']);
});

test('a long wait is shown with the time at which it ends', async () => {
    const {context, state} = streamFixture();
    const until = Date.UTC(2026, 0, 1, 12, 30) / 1000;
    await state.stream.onmessage({lastEventId: '1', data: JSON.stringify({type: 'waiting', until,
        message: 'PMDB is limiting new lists. Continuing automatically in about 60 minute(s).'})});
    const time = new Date(until * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
    assert.equal(state.message, `PMDB is limiting new lists. Continuing automatically at about ${time}.`);
    assert.equal(context.waitingMessage({until, message: 'Other text'}), 'Other text');
});

test('new export does not extend old logs', async () => {
    const {context, storage, state} = privacyFixture({logs_expires_at: '1', migration_logs: 'private', trakt_data_file: 'fresh'});
    context.setPrivateDataExpiry('export_expires_at');
    await context.expirePrivateLocalData();
    assert.equal(storage.has('migration_logs'), false);
    assert.equal(storage.get('trakt_data_file'), 'fresh');
    assert.equal(state.clearCalls, 0);
});

test('dropped-only payload excludes profile, filename, notes and unrelated datasets', () => {
    const {context} = browserFixture();
    const payload = context.migrationPayload({sync_dropped_shows_choice: true, trakt_data: {
        file_name: 'private', 'user-profile': {username: 'private'}, 'watched-history': [],
        'hidden-dropped': [{type: 'show', note: 'private', show: {title: 'private', ids: {tmdb: 7, imdb: 'private'}}}]
    }});
    assert.deepEqual(JSON.parse(JSON.stringify(payload.trakt_data)), {'hidden-dropped': [{type:'show', show:{ids:{tmdb:7}}}]});
});

test('the dropped-show picker puts unfinished shows first, longest pause on top', () => {
    const {context} = browserFixture();
    const show = (tmdb, title, aired_episodes) => ({title, year: 2020, ids: {tmdb}, aired_episodes});
    const play = (tmdb, title, season, number, watched_at) => ({type: 'episode', watched_at, show: show(tmdb, title), episode: {season, number}});
    const choices = context.droppedShowChoices({
        file_name: 'export.zip', 'user-profile': {username: 'private'},
        'watched-history': [
            play(1, 'Paused recently', 1, 1, '2026-05-01T20:00:00.000Z'), play(1, 'Paused recently', 1, 1, '2026-06-01T20:00:00.000Z'),
            play(1, 'Paused recently', 1, 1, '2026-04-01T20:00:00.000Z'), play(1, 'Paused recently', 0, 1, '2026-07-01T20:00:00.000Z'),
            play(2, 'Finished', 1, 1, '2020-01-01T20:00:00.000Z'), play(2, 'Finished', 2, 1, '2020-01-02T20:00:00.000Z'),
            play(3, 'Paused long ago', 1, 1, '2022-03-04T05:06:07.000Z'),
            play(4, 'Unknown date', 1, 1, '1970-01-01T00:00:00.000Z'), play(5, 'Unknown length', 1, 1, '2021-01-01T20:00:00.000Z'),
            play(6, 'Only a special', 0, 1, '2021-01-01T20:00:00.000Z'), {type: 'movie', movie: {title: 'Film', ids: {tmdb: 3}}}],
        'watched-shows': [show(1, 'Paused recently', 10), show(2, 'Finished', 2), show(3, 'Paused long ago', 3), show(4, 'Unknown date', 5),
            show(6, 'Only a special', 8)].map(show => ({show})),
        'watched-playback': [{type: 'episode', progress: 20, show: show(7, 'Not one episode finished', 8), episode: {season: 1, number: 1}}],
        'lists-watchlist': [{type: 'show', show: show(8, 'Another show')}, {type: 'show', show: {title: 'Without ID', ids: {trakt: 9}}}],
    });
    assert.deepEqual(Array.from(choices, choice => [choice.id, choice.unfinished, choice.text]), [
        [4, true, 'Unknown date (2020): 1 of 5 episodes'],
        [3, true, 'Paused long ago (2020): 1 of 3 episodes, last watched 2022-03-04'],
        [1, true, 'Paused recently (2020): 1 of 10 episodes, last watched 2026-06-01'],
        [8, false, 'Another show (2020)'], [2, false, 'Finished (2020)'], [7, false, 'Not one episode finished (2020)'],
        [6, false, 'Only a special (2020)'], [5, false, 'Unknown length (2020)'],
    ]);
});

test('the dropped-show search finds every show and never hides a ticked one', () => {
    const {context} = browserFixture();
    const label = (textContent, unfinished, checked = false) =>
        ({textContent, dataset: {unfinished: String(unfinished)}, style: {}, querySelector: () => ({checked})});
    const visible = (search, ...children) => {
        Object.assign(context, {droppedSearch: {value: search}, droppedOptions: {children}});
        context.filterDroppedTitles();
        return children.filter(child => child.style.display === 'block').map(child => child.textContent);
    };
    const paused = label('Paused', true), finished = label('Finished', false), ticked = label('Ticked', false, true);
    assert.deepEqual(visible('', paused, finished, ticked), ['Paused', 'Ticked']);
    assert.deepEqual(visible(' FINI ', paused, finished, ticked), ['Finished', 'Ticked']);
    assert.deepEqual(visible('', finished, label('Unknown length', false)), ['Finished', 'Unknown length']);
});

test('a failed sign-in says whether the key, PMDB or the website is the problem', () => {
    const {context} = browserFixture();
    assert.match(context.signInError(401, 'PMDB does not accept this API key'), /does not accept this key/);
    assert.match(context.signInError(401, 'Missing or invalid API key'), /did not reach/);
    assert.match(context.signInError(424, 'PMDB answered with status 403'), /status 403, .*key may be fine/);
    assert.match(context.signInError(424), /PMDB could not be reached, .*key may be fine/);
    assert.match(context.signInError(429), /Wait one minute/);
    assert.match(context.signInError(503), /temporarily unavailable/);
    assert.match(context.signInError(502), /status 502/);
});

test('migration admission failures explain the relevant recovery action', () => {
    const {context} = browserFixture();
    assert.match(context.migrationStartError(503, 'Migration capacity reached; retry later'), /not queued/);
    assert.match(context.migrationStartError(503, 'Insufficient memory for this export; retry later or select fewer datasets'), /fewer datasets/);
    assert.match(context.migrationStartError(503), /temporarily unavailable/);
    assert.match(context.migrationStartError(401), /Reconnect PMDB/);
    assert.match(context.migrationStartError(413), /upload limit/);
});

test('log presentation distinguishes failed, warning and successful outcomes', () => {
    const ctx = vm.createContext({});
    vm.runInContext(extracted, ctx);
    assert.equal(ctx.describeLogEntry({type: 'complete', success: false}).level, 'error');
    assert.equal(ctx.describeLogEntry({type: 'complete', success: true, steps: [{name: 'History', status: 'failed', option: 'history'}]}).level, 'error');
    assert.equal(ctx.describeLogEntry({type: 'complete', success: true}).level, 'success');
    assert.equal(ctx.describeLogEntry({type: 'critical'}).level, 'error');
    assert.equal(ctx.describeLogEntry({type: 'log', level: 'warning', message: 'Skipped'}).level, 'warning');
    assert.equal(ctx.describeLogEntry({type: 'progress', status: 'completed', message: 'One stage'}).level, 'info');
    assert.equal(ctx.describeLogEntry({message: '<script>alert(1)</script>'}).message, '<script>alert(1)</script>');
    assert.equal(ctx.describeLogEntry(null).level, 'info');
});

test('log renderer preserves raw text and treats HTML as text while filtering issues', () => {
    const raw = '{"level":"info","message":"hello"}\n{"level":"warning","message":"<img src=x onerror=alert(1)>"}\n{"level":"error","message":"failed"}\n';
    const node = () => ({children: [], textContent: '', appendChild(child) { this.children.push(child); }});
    const content = {replaceChildren(fragment) { this.children = fragment.children; }};
    const filter = {checked: false};
    const ctx = vm.createContext({localStorage: {getItem: () => raw}, logsContent: content,
        document: {getElementById: () => filter, createDocumentFragment: node,
            createElement: () => node(), createTextNode: text => ({textContent: text})}});
    vm.runInContext(extracted, ctx);
    vm.runInContext(source.match(/^function renderMigrationLogs\([^]*?^}/m)[0], ctx);
    ctx.renderMigrationLogs();
    assert.equal(content.children.map(x => x.textContent).join(''), raw);
    assert.deepEqual(content.children.filter(x => x.className).map(x => [x.className, x.textContent]),
        [['log-warning', 'warning'], ['log-error', 'error']]);
    ctx.localStorage.getItem = () => JSON.stringify({success: true}) + "\n" + JSON.stringify({success: false}) + "\n";
    ctx.renderMigrationLogs();
    assert.deepEqual(content.children.filter(x => x.className).map(x => x.className), ['log-success']);
    ctx.localStorage.getItem = () => raw;
    filter.checked = true;
    ctx.renderMigrationLogs();
    assert.equal(content.children.map(x => x.textContent).join(''), raw.split('\n').slice(1).join('\n'));
});


test('resume preview flags the same watched episode but retains rewatch choices and filters selected types', () => {
    const ctx = vm.createContext({});
    vm.runInContext(extracted, ctx);
    const episode = {type: 'episode', show: {title: 'Example', ids: {tmdb: 12}}, episode: {season: 1, number: 1}, progress: 2.3, paused_at: '2026-10-20T13:27:40Z'};
    const movie = {type: 'movie', movie: {title: 'Film', ids: {tmdb: 12}}, progress: 40};
    const data = {'watched-history': [episode], 'watched-playback': [episode, movie]};
    const rows = ctx.resumeReviewRows(data, {sync_show_resume_points_choice: true});
    assert.equal(rows.length, 1);
    assert.match(rows[0].label, /Example S1E1/);
    assert.match(rows[0].label, /Already watched/);
    assert.equal(rows[0].index, 0);
    const films = ctx.resumeReviewRows(data, {sync_movie_resume_points_choice: true});
    assert.equal(films.length, 1);
    assert.doesNotMatch(films[0].label, /Already watched/);
    assert.equal(data['watched-playback'].length, 2);
});
