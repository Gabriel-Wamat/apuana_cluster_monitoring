import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

function loadRemoteExplorerContext() {
  const storage = new Map();
  const context = {
    closeRemoteTileMenus() {},
    document: {
      querySelectorAll() {
        return [];
      },
    },
    findRemoteExplorerItem() {
      return null;
    },
    isRemoteImageItem() {
      return false;
    },
    remoteExplorerCache: new Map(),
    localStorage: {
      getItem(key) {
        return storage.has(key) ? storage.get(key) : null;
      },
      setItem(key, value) {
        storage.set(key, String(value));
      },
    },
    remoteExplorerState: {items: [], dragPath: '', path: '/home/CIN/gwam', home: '/home/CIN/gwam', period: 'all', favorites: [], favoriteScope: ''},
    sshAuth: {login: 'gwam'},
    transferState: {user: 'gwam', host: 'slurm-client2.cin.ufpe.br', home: '/home/CIN/gwam'},
    uploadTasks: [],
    $() {
      return null;
    },
  };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync('apuana/dashboard/static/scripts/features/remote-explorer.js', 'utf8'), context);
  return context;
}

test('remote drag/drop rejects self and descendant folder targets', () => {
  const context = loadRemoteExplorerContext();

  assert.equal(
    context.canDropRemoteItem('/home/CIN/gwam/project', '/home/CIN/gwam/project'),
    false,
  );
  assert.equal(
    context.canDropRemoteItem('/home/CIN/gwam/project', '/home/CIN/gwam/project/nested'),
    false,
  );
});

test('remote drag/drop accepts moving an item into another folder', () => {
  const context = loadRemoteExplorerContext();

  assert.equal(
    context.canDropRemoteItem('/home/CIN/gwam/file.txt', '/home/CIN/gwam/research'),
    true,
  );
  assert.equal(context.parentRemotePath('/home/CIN/gwam/file.txt'), '/home/CIN/gwam');
});

test('remote folder favorites persist per user and host without duplicates', () => {
  const context = loadRemoteExplorerContext();

  context.toggleRemoteFavorite('/home/CIN/gwam/experiments/');
  context.toggleRemoteFavorite('/home/CIN/gwam/results');

  assert.deepEqual(
    Array.from(context.remoteExplorerState.favorites),
    ['/home/CIN/gwam/results', '/home/CIN/gwam/experiments'],
  );
  assert.equal(context.isRemoteFavorite('/home/CIN/gwam/experiments'), true);

  const key = context.remoteFavoriteStorageKey();
  assert.match(key, /gwam@slurm-client2\.cin\.ufpe\.br$/);
  assert.deepEqual(
    JSON.parse(context.localStorage.getItem(key)),
    ['/home/CIN/gwam/results', '/home/CIN/gwam/experiments'],
  );
});

test('moving or deleting a folder keeps favorites consistent', () => {
  const context = loadRemoteExplorerContext();
  context.toggleRemoteFavorite('/home/CIN/gwam/project');
  context.toggleRemoteFavorite('/home/CIN/gwam/project/checkpoints');

  context.moveRemoteFavoriteTree('/home/CIN/gwam/project', '/home/CIN/gwam/archive');
  assert.deepEqual(
    Array.from(context.remoteExplorerState.favorites),
    ['/home/CIN/gwam/archive/project/checkpoints', '/home/CIN/gwam/archive/project'],
  );

  context.removeRemoteFavoriteTree('/home/CIN/gwam/archive/project');
  assert.deepEqual(Array.from(context.remoteExplorerState.favorites), []);
});
