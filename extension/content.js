// content.js — Local X Post Archiver
// Sections:
//   1. DOM helpers
//   2. Feature extractors
//   3. Post / quote extraction
//   4. UI injection
//   5. GraphQL data bridge (from page-collector.js)

// ---------- 5. GraphQL data bridge ----------

const graphqlCache = new Map(); // id -> { views, parentId, text, ... }

window.addEventListener('message', (event) => {
  if (event.source !== window || !event.data || event.data.type !== 'x-archiver-data') return;
  const data = event.data.data || {};
  for (const [id, info] of Object.entries(data)) {
    graphqlCache.set(id, info);
  }
});

function getGraphqlData(tweetId) {
  if (!tweetId) return null;
  return graphqlCache.get(String(tweetId)) || null;
}

// ---------- 1. DOM helpers ----------

function sleep(ms) {
  return new Promise(r => setTimeout(r, ms));
}

function q(root, ...selectors) {
  if (!root) return null;
  for (const s of selectors) {
    try {
      const el = root.querySelector(s);
      if (el) return el;
    } catch (e) {}
  }
  return null;
}

function qa(root, ...selectors) {
  if (!root) return [];
  for (const s of selectors) {
    try {
      const els = root.querySelectorAll(s);
      if (els && els.length) return Array.from(els);
    } catch (e) {}
  }
  return [];
}

/** Collect text including emoji that X renders as <img alt="…">. */
function collectTextWithEmoji(root) {
  if (!root) return '';
  let out = '';
  const walk = (node) => {
    for (const child of node.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) {
        out += child.textContent || '';
      } else if (child.nodeType === Node.ELEMENT_NODE) {
        if (child.tagName === 'IMG' && child.alt) {
          out += child.alt;
        } else if (child.tagName === 'BR') {
          out += '\n';
        } else {
          walk(child);
        }
      }
    }
  };
  walk(root);
  return out.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
}

/** True if the text is one of X’s truncated/mangled quote-link displays. */
function isMangledQuoteLink(text) {
  if (!text) return false;
  const t = text.trim();
  return /^https?:\/\/(x|twitter)\.com\/[^/]+\/st\/[^/]+\/status\/\d+/.test(t)
      || /^https?:\/\/(x|twitter)\.com\/[^/]+\/status\/\d+…?$/.test(t)
      || (t.includes('/st/') && /\/status\/\d+/.test(t) && t.length < 120);
}

/** Click "Show more" and sensitive-content reveal buttons. Fully automatic.
 *  After clicks, briefly poll so lazily-injected media has a chance to appear. */
async function expandContent(tweet) {
  const showMore = tweet.querySelector('[data-testid="tweet-text-show-more-link"]');
  const candidates = [];
  if (showMore && showMore.offsetParent !== null) candidates.push(showMore);
  // Sensitive-content reveals still need a text match (no stable testid)
  Array.from(tweet.querySelectorAll('button, [role="button"]')).forEach(el => {
    if (el.tagName === 'A' || el.closest('a')) return;
    if (el.offsetParent === null) return;
    const t = (el.innerText || el.textContent || '').trim();
    if (/sensitive|content warning|click to view|view media|show media/i.test(t)) candidates.push(el);
  });

  for (const el of candidates) {
    try { el.click(); } catch (e) {}
  }
  if (!candidates.length) return;

  // Give the DOM a moment, then poll briefly for a video/img to appear
  await sleep(300);
  for (let i = 0; i < 6; i++) {
    if (tweet.querySelector('video, img[src*="pbs.twimg.com/media"], img[src*="video_thumb"]')) {
      break;
    }
    await sleep(200);
  }
}

// ---------- 2. Feature extractors ----------

function parseCount(el) {
  if (!el) return 0;
  // Prefer a numeric child (X puts the count in app-text-transition-container).
  // Fall back to aria-label, which may be "123 Likes. Liked" after you like it.
  const numEl = el.querySelector('[data-testid="app-text-transition-container"]');
  const label = (numEl && (numEl.innerText || numEl.textContent)) || el.getAttribute('aria-label') || el.innerText || '';
  const m = String(label).match(/([\d,.]+[KMB]?)/i);
  if (!m) return 0;
  let n = m[1].replace(/,/g, '');
  if (/k$/i.test(n)) return Math.round(parseFloat(n) * 1e3);
  if (/m$/i.test(n)) return Math.round(parseFloat(n) * 1e6);
  if (/b$/i.test(n)) return Math.round(parseFloat(n) * 1e9);
  return parseInt(n, 10) || 0;
}

function actionButton(root, names) {
  if (!root) return null;
  for (const name of names) {
    const el = root.querySelector('[data-testid="' + name + '"]');
    if (el) return el;
  }
  return null;
}

function extractUserInfo(userNameEl) {
  if (!userNameEl) return { display_name: '', username: '', verified: false, verified_type: null, affiliate_badges: [] };

  function collectNameText(root) {
    if (!root) return '';
    const nameLink = root.querySelector('a[role="link"]:not([tabindex="-1"])') ||
                     root.querySelector('span');
    return collectTextWithEmoji(nameLink || root);
  }

  let display_name = collectNameText(userNameEl);
  display_name = display_name.replace(/\s*@[\w]+\s*$/, '').trim();
  if (!display_name) {
    display_name = (userNameEl.innerText || '').split('\n').map(s => s.trim()).filter(Boolean)[0] || '';
    display_name = display_name.replace(/\s*@[\w]+\s*$/, '').trim();
  }

  // Prefer the profile link href (structured) over regex on visible text.
  let username = '';
  const profileLink = userNameEl.querySelector('a[href^="/"][role="link"], a[href^="/"]');
  if (profileLink) {
    const href = profileLink.getAttribute('href') || '';
    const hm = href.match(/^\/([A-Za-z0-9_]+)/);
    if (hm) username = hm[1];
  }
  if (!username) {
    const full = userNameEl.innerText || '';
    const handleMatch = full.match(/@([\w]+)/);
    if (handleMatch) username = handleMatch[1];
  }

  // Verified check + type by SVG fill color
  let verified = false;
  let verified_type = null;
  const verifiedSvg = userNameEl.querySelector(
    '[data-testid="icon-verified"], svg[aria-label*="Verified" i], svg[aria-label*="verified" i]'
  );

  function parseColor(str) {
    if (!str) return null;
    str = String(str).trim().toLowerCase();
    if (str === 'currentcolor' || str === 'none' || str === 'transparent') return null;
    const rgb = str.match(/rgba?\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/i);
    if (rgb) return [+rgb[1], +rgb[2], +rgb[3]];
    if (str.startsWith('#')) {
      let hex = str.slice(1);
      if (hex.length === 3) hex = hex.split('').map(c => c+c).join('');
      if (hex.length === 6) {
        return [parseInt(hex.slice(0,2),16), parseInt(hex.slice(2,4),16), parseInt(hex.slice(4,6),16)];
      }
    }
    return null;
  }

  function classify(r, g, b) {
    if (r == null) return null;
    const dist = (tr, tg, tb) => Math.abs(r-tr)+Math.abs(g-tg)+Math.abs(b-tb);
    const dBlue = dist(29, 155, 240);
    const dGold = dist(209, 136, 0);
    const dGrey = dist(130, 154, 171);
    const min = Math.min(dBlue, dGold, dGrey);
    if (min >= 90) return null;
    if (min === dGold) return 'gold';
    if (min === dGrey) return 'grey';
    return 'blue';
  }

  if (verifiedSvg) {
    verified = true;
    const candidates = [];

    // 1. All path fill attributes and styles
    verifiedSvg.querySelectorAll('path').forEach(path => {
      candidates.push(path.getAttribute('fill'));
      candidates.push(path.style && path.style.fill);
    });
    // 2. SVG itself and immediate parents
    let el = verifiedSvg;
    for (let i = 0; i < 3 && el; i++) {
      candidates.push(el.getAttribute && el.getAttribute('fill'));
      candidates.push(el.style && el.style.fill);
      candidates.push(el.style && el.style.color);
      el = el.parentElement;
    }
    // 3. Computed style (handles currentColor / CSS classes)
    try {
      const cs = getComputedStyle(verifiedSvg);
      candidates.push(cs.color);
      candidates.push(cs.fill);
      const p0 = verifiedSvg.querySelector('path');
      if (p0) {
        const pcs = getComputedStyle(p0);
        candidates.push(pcs.fill);
        candidates.push(pcs.color);
      }
    } catch (e) {}

    for (const c of candidates) {
      const rgb = parseColor(c);
      if (!rgb) continue;
      const t = classify(rgb[0], rgb[1], rgb[2]);
      if (t && t !== 'blue') { verified_type = t; break; }
      if (t === 'blue' && !verified_type) verified_type = 'blue';
    }
    if (!verified_type) verified_type = 'blue';
  }

  // Affiliation badges: org profile images inside the name container
  // (X sizes them via CSS; naturalWidth of _bigger.jpg is larger than the display size)
  const affiliate_badges = [];
  const seen = new Set();
  const candidates = userNameEl.querySelectorAll('img');
  candidates.forEach(img => {
    if (img.closest('[data-testid="Tweet-User-Avatar"]')) return;
    let src = img.getAttribute('src') || img.src || '';
    if (!src && img.srcset) {
      const first = img.srcset.split(',')[0];
      if (first) src = first.trim().split(/\s+/)[0];
    }
    if (!src || seen.has(src)) return;
    // Skip emoji / non-profile images
    if (!/profile_images/i.test(src)) return;
    seen.add(src);
    affiliate_badges.push({ image_url: src });
  });
  // Also catch CSS background-image badges (X sometimes renders the visible badge this way)
  userNameEl.querySelectorAll('[style*="profile_images"]').forEach(el => {
    const m = (el.getAttribute('style') || '').match(/url\(["']?(https?:[^"')]+)["']?\)/i);
    if (m && m[1] && /profile_images/i.test(m[1]) && !seen.has(m[1])) {
      seen.add(m[1]);
      affiliate_badges.push({ image_url: m[1] });
    }
  });

  return { display_name, username, verified, verified_type, affiliate_badges };
}

/** Extract images belonging only to this post (excludes avatars, video thumbs, and any excluded containers). */
function extractImages(root, excludeContainers = []) {
  if (!root) return [];
  const imgs = Array.from(root.querySelectorAll(
    'div[data-testid="tweetPhoto"] img, a[href*="/photo/"] img, img[src*="pbs.twimg.com/media"]'
  ));
  return imgs.filter(img => {
    const src = img.src || '';
    if (!src) return false;
    if (src.includes('profile_images')) return false;
    if (/emoji|twemoji|abs\.twimg\.com/i.test(src)) return false;
    if (/ext_tw_video_thumb|amplify_video_thumb|video_thumb|card_img/.test(src)) return false;
    for (const ex of excludeContainers) {
      if (ex && ex.contains(img)) return false;
    }
    // Any image inside a link card belongs to the card, not author media
    if (img.closest('[data-testid="card.wrapper"], [data-testid^="card.layout"], [data-testid*="card."]')) return false;
    const photoParent = img.closest('[data-testid="tweetPhoto"], a[href*="/photo/"]');
    return !!photoParent || src.includes('/media/');
  }).map(img => img.src);
}

/** True if this root (excluding given containers) appears to contain a video. */
function hasVideo(root, excludeContainers = []) {
  if (!root) return false;
  const indicators = root.querySelectorAll(
    'video, [data-testid="videoPlayer"], [data-testid="videoComponent"], [data-testid="previewInterstitial"], div[aria-label*="video" i], div[aria-label*="GIF" i], [data-testid*="gif"]'
  );
  for (const el of indicators) {
    if (excludeContainers.some(ex => ex && ex.contains(el))) continue;
    return true;
  }
  return false;
}

/** Extract video thumbnail URL and duration (seconds) from a quote or post.
 *  Skips any elements inside the provided excludeContainers. */
function extractVideoPreview(root, excludeContainers = []) {
  if (!root) return { thumb: '', duration: null };

  const isExcluded = (el) => excludeContainers.some(ex => ex && ex.contains(el));

  // Only look for a thumb if this root actually appears to contain video/GIF media.
  const hasVid = hasVideo(root, excludeContainers);
  if (!hasVid) return { thumb: '', duration: null };

  let thumb = '';

  // Prefer explicit video poster
  const videos = root.querySelectorAll('video');
  for (const v of videos) {
    if (isExcluded(v)) continue;
    if (v.poster && v.poster.startsWith('http')) {
      thumb = v.poster;
      break;
    }
  }

  // Then known video-thumb image patterns (not ordinary photos)
  if (!thumb) {
    const thumbCandidates = root.querySelectorAll(
      'img[src*="ext_tw_video_thumb"], img[src*="amplify_video_thumb"], img[src*="tweet_video_thumb"], img[src*="video_thumb"]'
    );
    for (const el of thumbCandidates) {
      if (isExcluded(el)) continue;
      const src = el.src || '';
      if (!src || /emoji|twemoji|abs\.twimg\.com/i.test(src)) continue;
      if (src && !src.includes('profile_images') && !src.includes('card_img')
          && /ext_tw_video_thumb|amplify_video_thumb|tweet_video_thumb|video_thumb/.test(src)) {
        thumb = src;
        break;
      }
    }
  }

  // Fallback: any video element poster/src
  if (!thumb) {
    for (const v of videos) {
      if (isExcluded(v)) continue;
      thumb = v.poster || v.src || '';
      if (thumb && thumb.startsWith('http')) break;
      thumb = '';
    }
  }

  let duration = null;

  // Prefer the video element's own duration (works for many sensitive videos
  // once the element exists, even when the m:ss badge is absent).
  for (const v of videos) {
    if (isExcluded(v)) continue;
    const d = v.duration;
    if (typeof d === 'number' && isFinite(d) && d > 0) {
      duration = Math.round(d);
      break;
    }
  }

  // Fallback: visible m:ss badge
  if (duration == null) {
    const textCandidates = root.querySelectorAll('span, div');
    for (const el of textCandidates) {
      if (isExcluded(el)) continue;
      const t = (el.innerText || '').trim();
      if (/^\d{1,2}:\d{2}$/.test(t)) {
        const [m, s] = t.split(':').map(Number);
        duration = m * 60 + s;
        break;
      }
    }
  }

  return { thumb, duration };
}

/** Extract a direct playable video URL belonging only to this root (excludes nested quotes). */
function extractDirectVideoUrl(root, excludeContainers = []) {
  if (!root) return '';
  const videos = root.querySelectorAll('video');
  for (const video of videos) {
    if (excludeContainers.some(ex => ex && ex.contains(video))) continue;
    let src = video.currentSrc || video.src || '';
    if (!src) {
      const source = video.querySelector('source');
      if (source) src = source.src || '';
    }
    if (src && src.startsWith('http') && !src.startsWith('blob:')) {
      return src;
    }
  }
  return '';
}

/** Extract translation indicator if the post is currently showing a translation. */
function extractTranslationInfo(root, excludeContainers = []) {
  if (!root) return null;
  const isExcluded = (el) => excludeContainers.some(ex => ex && ex.contains(el));

  // Reliable signal: X's own translation controls (not author text).
  const control = Array.from(root.querySelectorAll(
    '[aria-label="Show original"], [aria-label="About automatic translation"], [aria-label*="original" i]'
  )).find(el => !isExcluded(el));
  const label = Array.from(root.querySelectorAll('span, div, a, button'))
    .find(el => {
      if (isExcluded(el)) return false;
      const t = (el.innerText || el.textContent || '').trim();
      return /translated from|show original/i.test(t) && t.length < 80;
    });
  if (!control && !label) return null;
  let lang = 'unknown';
  if (label) {
    const t = (label.innerText || label.textContent || '').trim();
    const m = t.match(/translated from\s+([^\s·•\n]+)/i);
    if (m) lang = m[1].replace(/[.,;:]$/, '');
    else if (/grok/i.test(t)) lang = 'Grok';
  }
  return { translated_from: lang };
}

function extractPoll(root) {
  if (!root) return null;

  // Only trust elements that are clearly a poll.
  const pollRoot = root.querySelector(
    '[data-testid="pollResults"], [data-testid="poll"], [data-testid="cardPoll"], [data-testid^="pollOption"]'
  );
  if (!pollRoot) return null;

  // Results view (percentages present)
  const results = root.querySelector('[data-testid="pollResults"]') || pollRoot;
  if (results) {
    const options = [];
    results.querySelectorAll('[role="radio"], [data-testid^="pollOption"], div[role="option"]').forEach(row => {
      const text = (row.innerText || '').trim();
      const pct = text.match(/(\d+(?:\.\d+)?)\s*%/);
      const label = text.replace(/\d+(?:\.\d+)?\s*%/g, '').replace(/\s+/g, ' ').trim();
      if (label && label.length < 200 && !/^\d/.test(label)) {
        options.push({ label, percent: pct ? parseFloat(pct[1]) : null });
      }
    });
    if (options.length >= 2) {
      const totalEl = root.querySelector('[data-testid="pollTotalVotes"]');
      const total_votes = totalEl ? (totalEl.innerText || '').replace(/[^\d]/g, '') : null;
      return { options, total_votes };
    }
  }

  // Open poll: labels without percentages, but only inside the poll root
  const options = [];
  pollRoot.querySelectorAll('[role="radio"], [role="option"], button, [data-testid^="pollOption"]').forEach(el => {
    const text = (el.innerText || '').trim();
    if (!text || text.length > 120) return;
    if (/^\d/.test(text) || /\d+\s*%/.test(text) || /votes?/i.test(text)) return;
    if (!options.some(o => o.label === text)) {
      options.push({ label: text, percent: null });
    }
  });
  if (options.length >= 2) {
    const totalEl = root.querySelector('[data-testid="pollTotalVotes"]');
    const total_votes = totalEl ? (totalEl.innerText || '').replace(/[^\d]/g, '') : null;
    return { options, total_votes };
  }
  return null;
}

function extractCard(root) {
  if (!root) return null;

  const candidates = qa(root,
    '[data-testid="card.wrapper"]',
    '[data-testid="card.layoutLarge.media"]',
    '[data-testid="card.layoutSmall.media"]',
    '[data-testid="card.layoutLarge.detail"]',
    '[data-testid="articleCard"]',
    '[data-testid="articlePreview"]'
  );

  for (const card of candidates) {
    if (card.closest('[data-testid="poll"], [data-testid="pollResults"], [role="radiogroup"]')) continue;
    if (card.querySelector('[role="radio"], [data-testid^="pollOption"]')) continue;

    // Prefer the detail block's own text; fall back to the first non-trivial span.
    const detail = card.querySelector('[data-testid="card.layoutLarge.detail"], [data-testid="card.layoutSmall.detail"]');
    let title = detail ? (detail.innerText || '').trim().split('\n')[0] : '';
    if (!title) {
      const span = Array.from(card.querySelectorAll('span, strong')).find(el => {
        const t = (el.innerText || '').trim();
        return t && !/^https?:\/\//.test(t) && !/t\.co\//.test(t);
      });
      title = span ? (span.innerText || '').trim() : '';
    }
    const link = card.querySelector('a[href]') || (card.tagName === 'A' ? card : null);
    const url = link ? link.href : '';
    const image = card.querySelector('img') ? card.querySelector('img').src : '';

    if (!title && !url) continue;
    if (url && /\/status\/\d+/.test(url) && !url.includes('t.co')) continue;

    return { title: title || '', url, image };
  }
  return null;
}

function extractNote(root) {
  if (!root) return null;
  const note = q(root, '[data-testid="noteTweet"]', '[data-testid="longformNote"]');
  if (!note) return null;
  const text = collectTextWithEmoji(note);
  return text ? { text } : null;
}

/** Collect note body text, skipping rating/action controls that X injects into the same container. */
function collectNoteText(root) {
  if (!root) return '';
  const isControl = (el) => el.tagName === 'BUTTON' || el.getAttribute('role') === 'button';
  let out = '';
  const walk = (node) => {
    for (const child of node.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) {
        out += child.textContent || '';
      } else if (child.nodeType === Node.ELEMENT_NODE) {
        if (isControl(child)) continue;
        if (child.tagName === 'IMG' && child.alt) {
          out += child.alt;
        } else if (child.tagName === 'BR') {
          out += '\n';
        } else {
          walk(child);
        }
      }
    }
  };
  walk(root);
  return out.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
}

/** Extract Community Note belonging only to this root (excludes nested quotes). */
function extractCommunityNote(root, excludeContainers = []) {
  if (!root) return null;

  const isExcluded = (el) => excludeContainers.some(ex => ex && ex.contains(el));

  // Prefer the structural container; fall back to the heading text
  let container = Array.from(root.querySelectorAll('[data-testid="birdwatch-pivot"]'))
    .find(el => !isExcluded(el));
  if (!container) {
    const heading = Array.from(root.querySelectorAll('span, div, strong, b'))
      .find(el => {
        if (isExcluded(el)) return false;
        const t = (el.innerText || el.textContent || '').trim();
        return /^readers added context$/i.test(t) ||
               /readers added context they thought/i.test(t);
      });
    if (!heading) return null;
    container = heading;
  }
  if (!container) return null;

  // If we only found the heading, walk up a bit for the body
  if (!container.matches('[data-testid="birdwatch-pivot"]')) {
    for (let i = 0; i < 5 && container.parentElement && container !== root; i++) {
      const parent = container.parentElement;
      if (isExcluded(parent)) break;
      if (parent.querySelector('[data-testid="tweetText"]')) break;
      const parentText = (parent.innerText || '').trim();
      if (parentText.length > 600) break;
      container = parent;
    }
  }

  let text = collectNoteText(container);
  if (!text || text.length < 20) return null;

  text = text
    .replace(/readers added context( they thought people might want to know)?/gi, '')
    .replace(/do you find this helpful\??/gi, '')
    .replace(/\brate it\b/gi, '')
    .replace(/you rated (this (note|context) )?as (helpful|not helpful|somewhat helpful)/gi, '')
    .replace(/\s*\bedit\b\s*/gi, ' ')
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();

  if (text.length < 15) return null;

  const rawLinks = Array.from(container.querySelectorAll('a[href]'))
    .map(a => {
      const href = a.href;
      let text = (a.innerText || a.textContent || '').trim();
      if (!text || text.length > 120) text = '';
      return { href, text };
    })
    .filter(l => {
      const h = l.href;
      if (!h || h.startsWith('javascript:') || h.startsWith('#')) return false;
      if (/\/(status|analytics|photo|video)\//.test(h)) return false;
      if (/^https?:\/\/(x|twitter)\.com\/[^/]+\/?$/.test(h)) return false;
      if (/\/i\/(birdwatch|communitynotes)\//.test(h)) return false;
      return true;
    });

  const seen = new Set();
  const links = [];
  for (const l of rawLinks) {
    if (!seen.has(l.href)) {
      seen.add(l.href);
      links.push(l);
    }
  }

  for (const l of links) {
    if (l.text) {
      text = text.split(l.text).join('');
    }
  }
  text = text
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();

  return { text, links };
}

const UNAVAILABLE_PATTERNS = [
  /this\s+post\s+is\s+unavailable/i,
  /this\s+post\s+is\s+from\s+a\s+suspended\s+account/i,
  /this\s+post\s+is\s+from\s+an\s+account\s+that\s+no\s+longer\s+exists/i,
  /this\s+post\s+was\s+deleted\s+by\s+the\s+post\s+author/i,
  /you.?re\s+unable\s+to\s+view\s+this\s+post/i,
  /this\s+post\s+has\s+been\s+withheld/i,
  /content\s+is\s+not\s+available/i,
  /this\s+media\s+has\s+been\s+deleted/i,
  /this\s+media\s+is\s+unavailable/i,
  /this\s+video\s+has\s+been\s+deleted/i,
  /this\s+media\s+could\s+not\s+be\s+played/i,
  /this\s+video\s+is\s+unavailable/i,
  /this\s+media\s+is\s+not\s+available/i,
  /visibility\s+limited/i
];

function detectUnavailable(root, excludeContainers = []) {
  if (!root) return null;
  const isExcluded = (el) => excludeContainers.some(ex => ex && ex.contains(el));

  function clean(el) {
    return ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  }
  function matches(t) {
    return !!t && UNAVAILABLE_PATTERNS.some(re => re.test(t));
  }
  // Leaf-ish: no element children, or only inline formatting.
  function isLeafish(el) {
    return !Array.from(el.children).some(c => !/^(SPAN|A|STRONG|EM|B|I|BR)$/i.test(c.tagName));
  }

  // Smallest element whose own text is a tombstone message, outside excluded
  // containers (quote containers). Ownership is decided later by tweet ID.
  const leaves = Array.from(root.querySelectorAll('span, div, p, a'))
    .filter(el => isLeafish(el) && !isExcluded(el));
  for (const el of leaves) {
    const t = clean(el);
    if (matches(t)) return { unavailable: true, reason: t };
  }
  return null;
}

function findPostUrl(tweet) {
  const quoteContainers = getQuoteContainers(tweet);
  const times = Array.from(tweet.querySelectorAll('time'));
  for (const t of times) {
    if (quoteContainers.some(qc => qc.contains(t))) continue;
    const a = t.closest('a');
    if (a && /\/status\/\d+/.test(a.href)) return a.href;
  }
  const links = Array.from(tweet.querySelectorAll('a[href*="/status/"]'));
  for (const a of links) {
    if (quoteContainers.some(qc => qc.contains(a))) continue;
    if (/\/status\/\d+/.test(a.href)) return a.href;
  }
  if (/\/status\/\d+/.test(location.href)) {
    const first = document.querySelector('article[data-testid="tweet"]');
    if (first === tweet) return location.href.split('?')[0];
  }
  return '';
}

// ---------- 3. Post / quote extraction ----------

/** Centralized quote container detection. */
function getQuoteContainers(root) {
  if (!root) return [];
  const explicit = Array.from(root.querySelectorAll('[data-testid="quoteTweet"]'));
  // Also accept role=link quotes that contain media even when tweetText is absent
  // (pure-image / pure-video quotes often hide or omit the text node).
  // role=link only for pure-media quotes that omit tweetText. Tombstone
  // ownership is by ID on the server, so no tombstone heuristic here.
  const roleLinks = Array.from(root.querySelectorAll('div[role="link"]'))
    .filter(el => {
      if (el === root || !root.contains(el)) return false;
      if (el.querySelector('[data-testid="tweetText"], [data-testid="tweet"]')) return true;
      if (el.querySelector('[data-testid="tweetPhoto"], video, [data-testid="videoPlayer"], [data-testid="videoComponent"]')) return true;
      return false;
    });
  const set = new Set([...explicit, ...roleLinks]);
  return Array.from(set);
}

function findQuoteContainer(root, depth = 0) {
  const containers = getQuoteContainers(root);
  return containers[0] || null;
}

/** Build the common post-object shape from a DOM root. DOM-only; no public provider. */
function buildPostObject(root, exclude, extras = {}) {
  const preview = extractVideoPreview(root, exclude);
  const translation = extractTranslationInfo(root, exclude);
  const notExcluded = (el) => !exclude.some(ex => ex && ex.contains(el));
  const userNameEl = qa(root, '[data-testid="User-Name"]', '[data-testid="User-Names"]', 'div[data-testid*="User"]')
    .find(notExcluded);
  const user = extractUserInfo(userNameEl);
  const avatarEl = qa(root, 'div[data-testid="Tweet-User-Avatar"] img', 'img[src*="profile_images"]')
    .find(notExcluded);
  const textEl = qa(root, '[data-testid="tweetText"]', 'div[lang]', 'div[dir="auto"]')
    .find(el => !exclude.some(ex => ex && ex.contains(el)));
  let text = textEl ? collectTextWithEmoji(textEl) : '';
  if (isMangledQuoteLink(text)) text = '';
  // Drop X interstitial / follow-gate placeholders. They are not the post.
  if (/^(click to follow\b|show$|content warning\b|sensitive content\b)/i.test(text.trim())) {
    text = '';
  }

  return {
    url: extras.url || '',
    timestamp: extras.timestamp || '',
    text,
    display_name: user.display_name,
    username: user.username,
    verified: user.verified,
    verified_type: user.verified_type || null,
    affiliate_badges: user.affiliate_badges || [],
    avatar_url: avatarEl ? avatarEl.src : '',
    image_urls: extractImages(root, exclude),
    has_video: hasVideo(root, exclude),
    video_thumb_url: preview.thumb,
    video_duration: preview.duration,
    direct_video_url: extractDirectVideoUrl(root, exclude),
    replies: extras.replies || 0,
    reposts: extras.reposts || 0,
    likes: extras.likes || 0,
    views: extras.views || 0,
    poll: extractPoll(root),
    quoted: extras.quoted || null,
    card: extractCard(root),
    note: extractNote(root),
    community_note: extractCommunityNote(root, exclude),
    unavailable: detectUnavailable(root, exclude),
    translated_from: translation ? translation.translated_from : '',
    original_text: ''
  };
}

function extractQuoted(root, depth = 0) {
  if (depth > 1 || !root) return null;

  const quote = findQuoteContainer(root, depth);
  if (!quote) return null;

  const nested = depth === 0 ? extractQuoted(quote, 1) : null;
  const nestedContainer = nested ? findQuoteContainer(quote, 1) : null;
  const exclude = nestedContainer ? [nestedContainer] : [];

  const notExcluded = (el) => !exclude.some(ex => ex && ex.contains(el));
  const qTime = Array.from(quote.querySelectorAll('time')).find(notExcluded);
  let qLink = qTime ? qTime.closest('a') : null;
  if (!qLink || !/\/status\/\d+/.test(qLink.href || '') || !notExcluded(qLink)) {
    qLink = Array.from(quote.querySelectorAll('a[href*="/status/"]'))
      .find(a => /\/status\/\d+/.test(a.href) && notExcluded(a) && !a.closest('[data-testid="quoteTweet"]'));
  }

  const obj = buildPostObject(quote, exclude, {
    url: qLink ? qLink.href : '',
    quoted: nested
  });

  // Pure-media quotes often have only a t.co short-link as text; X hides it.
  // Drop it when the quote already has images or video so the archive matches the UI.
  if (obj && obj.text && /^(https?:\/\/t\.co\/\w+)\s*$/i.test(obj.text.trim())) {
    if ((obj.image_urls && obj.image_urls.length) || obj.has_video || obj.video_thumb_url) {
      obj.text = '';
    }
  }

  return obj;
}


// ---------- Article support ----------

/** True if this page is a dedicated X Article view. */
function isArticlePage() {
  return !!document.querySelector('[data-testid="twitterArticleReadView"]')
      || !!document.querySelector('[data-testid="twitter-article-title"]')
      || /\/article\//.test(location.pathname);
}

/** More reliable text collection for Draft.js longform blocks. */
function collectLongformText(root) {
  if (!root) return '';
  const blocks = root.querySelectorAll('[data-block="true"], .public-DraftStyleDefault-block, [data-offset-key]');
  const parts = [];
  const seen = new Set();
  blocks.forEach(b => {
    const t = (b.innerText || b.textContent || '').trim();
    if (t && !seen.has(t)) {
      seen.add(t);
      parts.push(t);
    }
  });
  if (parts.length) return parts.join('\n\n');
  return collectTextWithEmoji(root) || (root.innerText || '').trim();
}

/** Extract structured article content: ordered text and image blocks. */
function extractArticleContent() {
  const result = { title: '', content: [], coverUrl: '', previewText: '' };

  const titleEl = document.querySelector('[data-testid="twitter-article-title"]');
  if (titleEl) {
    result.title = collectTextWithEmoji(titleEl) || (titleEl.innerText || '').trim();
  }

  const longform = document.querySelector('[data-testid="longformRichTextComponent"]');
  if (longform) {
    // Walk top-level blocks in order
    const blocks = longform.querySelectorAll('[data-block="true"]');
    const seenText = new Set();
    blocks.forEach(b => {
      // Video inside block?
      const video = b.querySelector('video');
      if (video) {
        const src = video.src || video.querySelector('source')?.src || '';
        const poster = video.poster || '';
        if (src || poster) {
          result.content.push({ type: 'video', url: src, poster });
          return;
        }
      }
      // Image inside block?
      const img = b.querySelector('img[src*="pbs.twimg.com"]');
      if (img) {
        const src = img.src || img.getAttribute('src') || '';
        if (src) result.content.push({ type: 'image', url: src });
        return;
      }

      // Block type from longform class
      let blockType = 'unstyled';
      const cls = b.className || '';
      if (/header-one/i.test(cls)) blockType = 'header-one';
      else if (/header-two/i.test(cls)) blockType = 'header-two';
      else if (/unordered-list/i.test(cls)) blockType = 'unordered-list';
      else if (/ordered-list/i.test(cls)) blockType = 'ordered-list';
      else if (/blockquote/i.test(cls)) blockType = 'blockquote';

      // Inline runs: walk spans with data-text or style
      const runs = [];
      // Only the innermost data-text spans; style lives on the parent span
      const textSpans = b.querySelectorAll('span[data-text="true"]');
      if (textSpans.length) {
        textSpans.forEach(sp => {
          const t = sp.textContent || '';
          if (!t) return;
          const parentStyle = (sp.parentElement && sp.parentElement.getAttribute('style')) || '';
          const bold = /font-weight:\s*bold/i.test(parentStyle);
          const italic = /font-style:\s*italic/i.test(parentStyle);
          const strike = /text-decoration[^;]*line-through/i.test(parentStyle);
          runs.push({ text: t, bold, italic, strike });
        });
      }
      // Fallback: whole block as one run
      if (!runs.length) {
        const t = (b.innerText || b.textContent || '').trim();
        if (t) runs.push({ text: t, bold: false, italic: false, strike: false });
      }

      const fullText = runs.map(r => r.text).join('');
      if (fullText && !seenText.has(fullText)) {
        seenText.add(fullText);
        result.content.push({ type: 'text', block: blockType, runs, text: fullText });
      }
    });
    // Fallback if no blocks found
    if (!result.content.length) {
      const body = collectLongformText(longform);
      if (body) result.content.push({ type: 'text', text: body });
    }
    // Preview = first text block
    const firstText = result.content.find(b => b.type === 'text');
    result.previewText = firstText ? firstText.text.slice(0, 240) : '';
  }

  // Cover: banner above the body. X often paints it as a background-image.
  function bgUrl(el) {
    if (!el) return '';
    const bg = (el.style && el.style.backgroundImage) || '';
    const m = bg.match(/url\(["']?(https?:[^"')]+)/);
    if (m) return m[1];
    try {
      const computed = getComputedStyle(el).backgroundImage || '';
      const cm = computed.match(/url\(["']?(https?:[^"')]+)/);
      if (cm) return cm[1];
    } catch (e) {}
    return '';
  }
  let coverUrl = '';
  const coverEl = document.querySelector('[data-testid="articleCoverImage"]')
               || document.querySelector('[data-testid="twitterArticleReadView"]')
               || document.querySelector('[data-testid="twitter-article-title"]')?.previousElementSibling;
  if (coverEl) {
    coverUrl = bgUrl(coverEl);
    if (!coverUrl) {
      const img = coverEl.querySelector('img[src*="twimg.com"]') || coverEl.querySelector('video');
      if (img) coverUrl = img.poster || img.src || img.getAttribute('src') || '';
    }
  }
  if (!coverUrl) {
    const any = document.querySelector('img[src*="amplify_video_thumb"], img[src*="pbs.twimg.com/media"]');
    if (any && any.closest('[data-testid="twitterArticleReadView"], [data-testid="twitter-article-title"]') === null) {
      // only accept a banner that sits above the title
      const title = document.querySelector('[data-testid="twitter-article-title"]');
      if (title && any.compareDocumentPosition(title) & Node.DOCUMENT_POSITION_FOLLOWING) {
        coverUrl = any.src || '';
      }
    }
  }
  if (coverUrl) result.coverUrl = coverUrl;

  return result;
}

/** Force a status URL from the current page. */
function forceArticleUrl() {
  const m = location.href.match(/https?:\/\/(?:x|twitter)\.com\/[^/]+\/status\/\d+/);
  return m ? m[0] : location.href.split('?')[0];
}

/** Build a complete post object for a dedicated article page (ignores incomplete tweet elements). */
function buildArticlePost() {
  const art = extractArticleContent();
  const url = forceArticleUrl();

  // User info from the header (the tweet element that has the avatar/name)
  const headerTweet = document.querySelector('article[data-testid="tweet"]');
  const userNameEl = headerTweet ? q(headerTweet, '[data-testid="User-Name"]', '[data-testid="User-Names"]') : null;
  const user = extractUserInfo(userNameEl);
  const avatarEl = headerTweet ? q(headerTweet, 'div[data-testid="Tweet-User-Avatar"] img', 'img[src*="profile_images"]') : null;

  // Timestamp
  const timeEl = document.querySelector('time[datetime]');
  const timestamp = timeEl ? (timeEl.getAttribute('datetime') || '') : '';

  // Stats from the action group near the title
  const group = document.querySelector('[data-testid="twitter-article-title"]')?.parentElement?.parentElement?.querySelector('[role="group"]')
             || document.querySelector('[aria-label*="replies"][role="group"]');
  const replies = group ? parseCount(actionButton(group, ['reply'])) : 0;
  const reposts = group ? parseCount(actionButton(group, ['retweet', 'unretweet'])) : 0;
  const likes = group ? parseCount(actionButton(group, ['like', 'unlike'])) : 0;
  const viewsEl = group ? q(group, 'a[href*="/analytics"]', '[data-testid="app-text-transition-container"]') : null;
  const views = viewsEl ? parseCount(viewsEl) : 0;

  return {
    url,
    timestamp,
    title: art.title,
    content: art.content,
    preview_text: art.previewText,
    cover_url: art.coverUrl,
    display_name: user.display_name,
    username: user.username,
    verified: user.verified,
    verified_type: user.verified_type || null,
    affiliate_badges: user.affiliate_badges || [],
    avatar_url: avatarEl ? avatarEl.src : '',
    image_urls: art.coverUrl ? [art.coverUrl] : [],
    has_video: false,
    video_thumb_url: '',
    video_duration: null,
    direct_video_url: '',
    replies, reposts, likes, views,
    poll: null,
    quoted: null,
    card: null,
    note: null,
    community_note: null,
    unavailable: null,
    translated_from: '',
    original_text: '',
    is_article: true
  };
}

async function extractPostData(tweet, expand = true) {
  if (expand) await expandContent(tweet);

  const quoteContainers = getQuoteContainers(tweet);
  const url = findPostUrl(tweet);

  const timeEl = Array.from(tweet.querySelectorAll('time')).find(t =>
    !quoteContainers.some(qc => qc.contains(t))
  );
  const timestamp = timeEl ? (timeEl.getAttribute('datetime') || '') : '';

  const replies = parseCount(actionButton(tweet, ['reply']));
  const reposts = parseCount(actionButton(tweet, ['retweet', 'unretweet']));
  const likes = parseCount(actionButton(tweet, ['like', 'unlike']));
  const viewsEl = q(tweet, 'a[href*="/analytics"]', '[data-testid="app-text-transition-container"]');
  let views = parseCount(viewsEl);

  // Prefer GraphQL view count when available (fixes timeline pages where X no longer renders views)
  const idMatch = (url || '').match(/\/status\/(\d+)/);
  const gql = idMatch ? getGraphqlData(idMatch[1]) : null;
  if (gql && gql.views > 0) {
    views = gql.views;
  }

  const quoted = extractQuoted(tweet);

  const obj = buildPostObject(tweet, quoteContainers, {
    url,
    timestamp,
    replies,
    reposts,
    likes,
    views,
    quoted
  });

  // Attach parent hint from GraphQL if present
  if (gql && gql.parentId) {
    obj.parent_id_hint = gql.parentId;
  }

  if (!obj.text && !obj.note && !obj.unavailable) {
    console.warn('[Archiver] No text found for', url);
  }

  return obj;
}


// ---------- 4. UI injection ----------

function addArchiveButtons() {
  // On a dedicated article page the real buttons are injected into the article action bar.
  // Skip the incomplete header tweet elements so they don't produce garbage archives.
  if (isArticlePage()) return;

  document.querySelectorAll('article[data-testid="tweet"]').forEach(tweet => {
    if (tweet.querySelector('.local-archive-btn')) return;

    const actionBar = q(tweet, 'div[role="group"]', '[data-testid="reply"]')?.closest('div[role="group"]')
      || q(tweet, 'div[role="group"]');
    if (!actionBar) return;

    const style = 'margin-left:6px;background:transparent;color:#536471;border:1px solid #cfd9de;border-radius:12px;padding:2px 8px;cursor:pointer;font-size:14px;line-height:1;';

    function makeBtn(emoji, title, textOnly) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.innerText = emoji;
      btn.title = title;
      btn.className = 'local-archive-btn';
      btn.style.cssText = style;

      btn.onclick = async (e) => {
        e.preventDefault();
        e.stopPropagation();

        const original = btn.innerText;
        btn.innerText = '…';
        btn.disabled = true;

        try {
          const main = await extractPostData(tweet);
          // media fidelity is decided server-side; client only sends the flag

          // True parent IDs: prefer GraphQL data already loaded (passive), fall back to server.
          let parentIds = new Set();
          try {
            const idMatch = (main.url || '').match(/\/status\/(\d+)/);
            if (idMatch) {
              const tid = idMatch[1];
              const gql = getGraphqlData(tid);
              if (gql && gql.parentId) {
                parentIds.add(gql.parentId);
                let current = gql.parentId;
                for (let i = 0; i < 10 && current; i++) {
                  const pgql = getGraphqlData(current);
                  if (pgql && pgql.parentId && !parentIds.has(pgql.parentId)) {
                    parentIds.add(pgql.parentId);
                    current = pgql.parentId;
                  } else {
                    break;
                  }
                }
              }
              const res = await browser.runtime.sendMessage({
                action: 'ancestor-ids',
                id: tid
              });
              if (res && res.ok && Array.isArray(res.ids)) {
                for (const id of res.ids) parentIds.add(id);
              }
            }
          } catch (e) {}

          // Collect any posts currently visible on the page (for translations + richer media).
          // Expand only true parents. Server will only use posts that are in the chain.
          const visible_posts = {};
          const allTweets = Array.from(document.querySelectorAll('article[data-testid="tweet"]'));
          for (const t of allTweets) {
            if (t === tweet) continue;
            try {
              const url = findPostUrl(t);
              const idMatch = (url || '').match(/\/status\/(\d+)/);
              const isParent = idMatch && parentIds.has(idMatch[1]);
              const data = await extractPostData(t, !!isParent);
              const m = (data.url || '').match(/\/status\/(\d+)/);
              if (m && data.url) {
                visible_posts[m[1]] = data;
              }
            } catch (e) {}
          }

          // Include parent posts obtained from passive GraphQL cache
          // so the server can use them even when they are not visible on the page.
          for (const pid of parentIds) {
            if (visible_posts[pid]) continue;
            const gql = getGraphqlData(pid);
            if (gql && gql.id) {
              visible_posts[pid] = {
                url: `https://x.com/i/status/${pid}`,
                text: gql.text || '',
                views: gql.views || 0,
                likes: gql.likes || 0,
                reposts: gql.reposts || 0,
                replies: gql.replies || 0,
                quotes: gql.quotes || 0,
                parent_id_hint: gql.parentId || null,
                // Minimal object; server will still try the public provider for missing fields
              };
            }
          }

          const payload = { ...main, visible_posts, minimal: !!textOnly };

          const response = await browser.runtime.sendMessage({
            action: 'archive',
            payload
          });

          if (response && response.ok) {
            const yr = response.data?.year || '';
            btn.innerText = yr ? `✅` : '✅';
            btn.title = yr ? `Saved (${yr})` : 'Saved';
            btn.style.background = 'transparent'; btn.style.borderColor = '#00ba7c'; btn.style.color = '#00ba7c';
          } else {
            btn.innerText = '❌';
            console.error('Archive failed:', response);
          }
        } catch (err) {
          btn.innerText = original;
          btn.disabled = false;
          alert('Save is taking long. The post may still be saved — check the archive.');
          console.error(err);
        }
      };
      return btn;
    }

    const fullBtn = makeBtn('💾', 'Archive full (original images & videos)', false);
    const textBtn = makeBtn('📰', 'Archive minimal (thumbnails only)', true);

    actionBar.appendChild(fullBtn);
    actionBar.appendChild(textBtn);
  });
}

function addArticleArchiveButtons() {
  if (!isArticlePage()) return;
  const group = document.querySelector('[data-testid="twitter-article-title"]')?.closest('div')?.parentElement?.querySelector('[role="group"]')
             || document.querySelector('[aria-label*="replies"][role="group"]');
  if (!group || group.querySelector('.local-archive-btn')) return;

  const style = 'margin-left:6px;background:transparent;color:#536471;border:1px solid #cfd9de;border-radius:12px;padding:2px 8px;cursor:pointer;font-size:14px;line-height:1;';

  function makeBtn(emoji, title, textOnly) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.innerText = emoji;
    btn.title = title;
    btn.className = 'local-archive-btn';
    btn.style.cssText = style;

    btn.onclick = async (e) => {
      e.preventDefault();
      e.stopPropagation();
      const original = btn.innerText;
      btn.innerText = '…';
      btn.disabled = true;
      try {
        const main = buildArticlePost();
        main.minimal = !!textOnly;
        const response = await browser.runtime.sendMessage({ action: 'archive-article', payload: main });
        if (response && response.ok) {
          btn.innerText = '✅';
          btn.title = 'Saved';
          btn.style.borderColor = '#00ba7c';
          btn.style.color = '#00ba7c';
          btn.disabled = false;
        } else {
          btn.innerText = '❌';
          btn.disabled = false;
          console.error('Archive failed:', response);
        }
      } catch (err) {
        btn.innerText = original;
        btn.disabled = false;
        alert('Save is taking long. The post may still be saved — check the archive.');
        console.error(err);
      }
    };
    return btn;
  }

  group.appendChild(makeBtn('💾', 'Archive full article', false));
  group.appendChild(makeBtn('📰', 'Archive minimal (thumbnails only)', true));
}

const observer = new MutationObserver(() => {
  addArchiveButtons();
  addArticleArchiveButtons();
});
observer.observe(document.body, { childList: true, subtree: true });
addArchiveButtons();
addArticleArchiveButtons();
