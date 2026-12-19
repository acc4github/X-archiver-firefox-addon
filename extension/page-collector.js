// page-collector.js — runs in the page (MAIN) world
// Passive only: intercepts GraphQL responses the page already made
// and exposes views, parent hints, and tombstone messages to the content script.
// No active requests.

(function () {
  if (window.__xArchiverCollector) return;
  window.__xArchiverCollector = true;

  const cache = new Map();

  function notify() {
    const snapshot = {};
    for (const [id, data] of cache) snapshot[id] = data;
    window.postMessage({ type: 'x-archiver-data', data: snapshot }, '*');
  }

  function extractFromObject(obj) {
    if (!obj || typeof obj !== 'object') return;
    if (Array.isArray(obj)) {
      for (const item of obj) extractFromObject(item);
      return;
    }

    const restId = obj.rest_id || obj.id_str || obj.id;
    if (restId && (obj.legacy || obj.views || obj.core)) {
      const id = String(restId);
      const legacy = obj.legacy || {};
      const viewsObj = obj.views || {};
      const views = viewsObj.count != null ? parseInt(viewsObj.count, 10) || 0 : 0;

      const parentId = legacy.in_reply_to_status_id_str ||
                       obj.in_reply_to_status_id_str ||
                       (obj.reply_to_results && obj.reply_to_results.rest_id) ||
                       null;

      const text = (obj.note_tweet && obj.note_tweet.note_tweet_results &&
                    obj.note_tweet.note_tweet_results.result &&
                    obj.note_tweet.note_tweet_results.result.text) ||
                   legacy.full_text || obj.text || '';

      // Structured tombstone message only. Never treat a normal tweet's .text as a tombstone.
      function tombstoneText(o) {
        if (!o || typeof o !== 'object') return '';
        const isTomb = (o.__typename && /tombstone/i.test(o.__typename)) || o.tombstone;
        if (!isTomb) return '';
        const t = o.tombstone || o;
        const rich = t.richText || t.rich_text;
        if (rich && typeof rich === 'object' && typeof rich.text === 'string') return rich.text.trim();
        if (typeof t.text === 'string') return t.text.trim();
        if (typeof o.tombstoneText === 'string') return o.tombstoneText.trim();
        return '';
      }
      const tombstone = tombstoneText(obj) || tombstoneText(obj.tombstone);

      const entry = {
        id,
        views,
        text,
        parentId: parentId ? String(parentId) : null,
        conversationId: legacy.conversation_id_str || null,
        likes: legacy.favorite_count || 0,
        reposts: legacy.retweet_count || 0,
        replies: legacy.reply_count || 0,
        quotes: legacy.quote_count || 0,
        isReply: !!parentId,
        tombstone: tombstone || null,
      };

      const existing = cache.get(id);
      if (!existing || (views > 0 && !existing.views) || (parentId && !existing.parentId) || (tombstone && !existing.tombstone)) {
        cache.set(id, { ...(existing || {}), ...entry });
      }
    }

    for (const key of Object.keys(obj)) {
      extractFromObject(obj[key]);
    }
  }

  function ingest(url, body) {
    if (!url || !String(url).includes('/i/api/graphql/')) return;
    try {
      const data = typeof body === 'string' ? JSON.parse(body) : body;
      if (!data) return;
      extractFromObject(data);
      notify();
    } catch (e) {}
  }

  const originalFetch = window.fetch;
  window.fetch = function (...args) {
    return originalFetch.apply(this, args).then(response => {
      const clone = response.clone();
      clone.text().then(text => {
        try { ingest(response.url, text); } catch (e) {}
      }).catch(() => {});
      return response;
    });
  };

  const originalOpen = XMLHttpRequest.prototype.open;
  const originalSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this._xArchiverUrl = url;
    return originalOpen.apply(this, [method, url, ...rest]);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    this.addEventListener('load', function () {
      try {
        if (this.responseText) ingest(this._xArchiverUrl, this.responseText);
      } catch (e) {}
    });
    return originalSend.apply(this, args);
  };

  setInterval(notify, 3000);
  setTimeout(notify, 500);
})();
