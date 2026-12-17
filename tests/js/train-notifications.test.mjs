import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

function createHarness() {
  const elements = new Map();
  const storage = new Map();
  const notifications = [];
  const bodyChildren = [];

  function classList() {
    return {add() {}, remove() {}, toggle() {}, contains() { return false; }};
  }

  function element(id = '') {
    if (!elements.has(id)) {
      elements.set(id, {
        id,
        innerHTML: '',
        textContent: '',
        className: '',
        dataset: {},
        classList: classList(),
        addEventListener() {},
        querySelector() {
          return {addEventListener() {}};
        },
      });
    }
    return elements.get(id);
  }

  const context = {
    TRAIN_NOTIFICATIONS_SEEN_KEY: 'seen',
    trainNotificationState: {events: [], installed: false, error: '', loading: false, loaded: false, lastFetch: 0},
    sshAuth: {loggedIn: true, token: 'tok'},
    localStorage: {
      getItem(key) {
        return storage.has(key) ? storage.get(key) : null;
      },
      setItem(key, value) {
        storage.set(key, String(value));
      },
    },
    Notification: function Notification(title, options) {
      notifications.push({title, options});
    },
    document: {
      body: {
        appendChild(node) {
          bodyChildren.push(node);
        },
      },
      createElement() {
      return {
        className: '',
        innerHTML: '',
        children: [],
        prepend(child) {
          this.children.unshift(child);
        },
        remove() {},
        querySelector() {
          return {addEventListener() {}};
          },
        };
      },
      querySelector(selector) {
        if (selector === '.train-toast-stack') return null;
        return null;
      },
    },
    setTimeout() {},
    esc(value) {
      return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
    },
    $: element,
  };
  context.Notification.permission = 'granted';
  vm.createContext(context);
  vm.runInContext(fs.readFileSync('apuana/dashboard/static/scripts/features/notifications.js', 'utf8'), context);
  return {context, element, notifications, storage, bodyChildren};
}

const baseEvents = [
  {
    id: '1',
    ts: '2026-09-10T18:20:00-03:00',
    kind: 'job_completed',
    severity: 'success',
    project_key: '/home/CIN/gwam/SAGS::train',
    project_name: 'SAGS',
    work_dir: '/home/CIN/gwam/SAGS',
    job_id: '14433',
    job_name: 'train',
    state: 'COMPLETED',
    message: 'Job 14433 completed successfully.',
  },
  {
    id: '2',
    ts: '2026-09-10T18:21:00-03:00',
    kind: 'job_failed',
    severity: 'error',
    project_key: '/home/CIN/gwam/RIV::train',
    project_name: 'RIV',
    work_dir: '/home/CIN/gwam/RIV',
    job_id: '14434',
    job_name: 'train',
    state: 'FAILED',
    message: 'Job 14434 failed.',
  },
];

test('summary is bounded to five flat rows even with a large input', () => {
  const {context,element} = createHarness();
  context.processTrainAgentPayload({ok:true,installed:true,events:Array.from({length:1000},(_,i)=>({...baseEvents[0],id:String(i)}))});
  const html = element('train-notifications-list').innerHTML;
  assert.equal((html.match(/class="activity-row /g)||[]).length,5);
  assert.doesNotMatch(html,/train-project-group/);
});

test('renders empty inbox when installed but no events exist', () => {
  const {context, element} = createHarness();

  context.processTrainAgentPayload({ok: true, installed: true, events: []});

  assert.match(element('train-notifications-status').textContent, /Nenhum evento/);
  assert.equal(element('train-notifications-list').innerHTML, '');
});

test('renders success and error tones', () => {
  const {context, element} = createHarness();

  context.processTrainAgentPayload({ok: true, installed: true, events: baseEvents});

  assert.match(element('train-notifications-list').innerHTML, /activity-success/);
  assert.match(element('train-notifications-list').innerHTML, /activity-error/);
});

test('does not toast duplicate seen events', () => {
  const {context, notifications, bodyChildren} = createHarness();

  context.processTrainAgentPayload({ok: true, installed: true, events: baseEvents});
  context.processTrainAgentPayload({ok: true, installed: true, events: baseEvents});

  assert.equal(notifications.length, 0);
  assert.equal(bodyChildren.length, 0);
});

test('legacy detected event never claims pending job started', () => {
  const {context,element} = createHarness();
  context.processTrainAgentPayload({ok:true,installed:true,events:[{...baseEvents[0],kind:'job_started',state:'PENDING'}]});
  assert.match(element('train-notifications-list').innerHTML,/Job identificado/);
  assert.doesNotMatch(element('train-notifications-list').innerHTML,/iniciado|Started/);
});

test('event content is escaped', () => {
  const {context,element} = createHarness();
  context.processTrainAgentPayload({ok:true,installed:true,events:[{...baseEvents[0],job_name:'<img src=x onerror=alert(1)>'}]});
  assert.doesNotMatch(element('train-notifications-list').innerHTML,/<img/);
  assert.match(element('train-notifications-list').innerHTML,/&lt;img/);
});
