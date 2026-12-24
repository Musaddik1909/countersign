'use strict';
(async function () {
  const $ = function (id) { return document.getElementById(id); };
  const S = globalThis.CountersignSites, R = globalThis.CountersignRecord;
  const state = (await chrome.storage.local.get('cs_record')).cs_record || R.emptyState();
  const s = R.summary(state.receipts);
  $('n-paused').textContent = s.paused;
  $('n-hidden').textContent = s.hidden;
  $('n-cancelled').textContent = s.cancelled;
  $('settings').addEventListener('click', function () { chrome.runtime.openOptionsPage(); window.close(); });

  const names = S.SITES.map(function (x) { return x.name; });
  let tab = null, status = null;
  try {
    tab = (await chrome.tabs.query({ active: true, currentWindow: true }))[0];
    if (tab) status = await chrome.tabs.sendMessage(tab.id, { type: 'status' });
  } catch (err) { status = null; }
  if (status && status.site) {
    $('status').innerHTML = '';
    const dot = document.createElement('span');
    dot.className = 'dot on';
    $('status').append(dot, 'Checking what you paste, upload and send on ' + status.site + '.' +
      (status.paused ? ' Paused ' + status.paused + (status.paused === 1 ? ' time' : ' times') + ' on this page.' : ''));
    $('status').classList.remove('muted');
    $('check').hidden = false;
    $('check').addEventListener('click', async function () {
      try { await chrome.tabs.sendMessage(tab.id, { type: 'check-this' }); } catch (err) { /* the page went away */ }
      window.close();
    });
  } else {
    $('status').textContent = 'Countersign doesn\u2019t check this page. It works on ' + names.slice(0, -1).join(', ') + ' and ' +
      names[names.length - 1] + '. (On a chat page opened before Countersign was installed, reload the page.)';
  }
})();
