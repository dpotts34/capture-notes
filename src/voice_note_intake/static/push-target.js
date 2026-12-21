"use strict";

// The page of the latest push, kept where both the service worker and the app can read it.
// iOS sometimes opens the start page, or just foregrounds the app, without a usable
// notification click, so the app opens a recorded target it has not visited yet.
(function (scope) {
  const DATABASE = "capture-push";
  const STORE = "state";
  const KEY = "latest-target";
  const MAX_AGE_MS = 30 * 60 * 1000;

  function openDatabase() {
    return new Promise((resolve, reject) => {
      const request = indexedDB.open(DATABASE, 1);
      request.onupgradeneeded = () => request.result.createObjectStore(STORE);
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
  }

  async function transact(mode, work) {
    const database = await openDatabase();
    try {
      return await new Promise((resolve, reject) => {
        const transaction = database.transaction(STORE, mode);
        const store = transaction.objectStore(STORE);
        let result;
        work(store, value => { result = value; });
        transaction.oncomplete = () => resolve(result);
        transaction.onerror = () => reject(transaction.error);
        transaction.onabort = () => reject(transaction.error);
      });
    } finally {
      database.close();
    }
  }

  function record(url) {
    return transact("readwrite", store => store.put({ url, recordedAt: Date.now() }, KEY));
  }

  // The recorded target, or null when there is none or it is stale.
  function read() {
    return transact("readonly", (store, done) => {
      const request = store.get(KEY);
      request.onsuccess = () => {
        const target = request.result;
        done(target && Date.now() - target.recordedAt <= MAX_AGE_MS ? target : null);
      };
    });
  }

  // Forget the target; a newer push to a different page is left alone.
  function clear(url) {
    return transact("readwrite", store => {
      const request = store.get(KEY);
      request.onsuccess = () => {
        if (!url || request.result?.url === url) store.delete(KEY);
      };
    });
  }

  scope.PushTarget = { record, read, clear };
})(self);
