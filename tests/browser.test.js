'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'yt_live_chat', 'browser.js'),
  'utf8',
);
const styles = fs.readFileSync(
  path.join(__dirname, '..', 'yt_live_chat', 'browser.css'),
  'utf8',
);

function registeredPlugin(globals = {}) {
  let plugin = null;
  const context = {
    ...globals,
    window: {
      YTLibraryBrowserPlugins: {
        apiVersion: 2,
        features: { channelVideoTabs: 1, entityCards: 1 },
        register(value) {
          plugin = value;
        },
      },
    },
  };
  vm.runInNewContext(source, context, { filename: 'browser.js' });
  return plugin;
}

class TestTextNode {
  constructor(data, parent) {
    this.data = data;
    this.parent = parent;
  }

  get textContent() { return this.data; }

  replaceWith(...parts) {
    this.parent.childNodes.splice(this.parent.childNodes.indexOf(this), 1,
      ...parts.map(part => typeof part === 'string' ? new TestTextNode(part, this.parent) : part));
  }
}

class TestElement {
  constructor(tagName) {
    this.tagName = tagName;
    this.className = '';
    this.childNodes = [];
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
  }

  get children() { return this.childNodes.filter(child => child instanceof TestElement); }

  set textContent(value) {
    this.replaceChildren(String(value));
  }

  get textContent() {
    return this.childNodes.map(child => child.textContent).join('');
  }

  set innerHTML(value) {
    this.replaceChildren();
    let target = this;
    for (const part of value.split(/(<mark class="search-highlight">|<\/mark>)/)) {
      if (part === '<mark class="search-highlight">') {
        target = new TestElement('mark');
        target.className = 'search-highlight';
        this.append(target);
      } else if (part === '</mark>') {
        target = this;
      } else if (part) {
        target.append(part);
      }
    }
  }

  append(...children) {
    this.childNodes.push(...children.map(child => typeof child === 'string' ? new TestTextNode(child, this) : child));
  }
  replaceChildren(...children) { this.childNodes = []; this.append(...children); }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
}

function createTreeWalker(element) {
  const nodes = [];
  function collect(parent) {
    for (const child of parent.childNodes) {
      if (child instanceof TestElement) collect(child);
      else nodes.push(child);
    }
  }
  collect(element);
  return {nextNode: () => nodes.shift()};
}

function descendants(element, className) {
  return [element, ...element.children.flatMap(child => descendants(child, className))]
    .filter(child => child.className.split(' ').includes(className));
}

function renderChat(item, {ui, ...host} = {}) {
  const plugin = registeredPlugin({
    document: {createElement: name => new TestElement(name), createTreeWalker},
    NodeFilter: {SHOW_TEXT: 4},
  });
  return plugin.search.renderResult({ video_id: 'abcdefghijk', ...item }, {
    ui: {
      createSearchVideoCard(video, options) {
        const card = new TestElement('article');
        card.video = video;
        card.options = options;
        card.classList = {add: name => { card.className += ` ${name}`; }};
        card.append(options.content);
        return card;
      },
      localVideoHref: id => `/videos/${id}`,
      localChannelHref: id => `/channels/${id}`,
      formatTime: value => value || '',
      ...ui,
    },
    ...host,
  });
}

test('emoji names wrap exact glyphs without changing text or search highlights', () => {
  const names = {'👍': 'Thumbs up', '👍🏽': 'Thumbs up: medium skin tone', '👩‍💻': 'Woman technologist'};
  const messageText = '👍🏽 & 👩‍💻 :_yt_custom: 👍';
  const plain = renderChat({messages: [{messageText, emojiNames: names}]});
  const message = descendants(plain, 'ytlc-message-text')[0];
  assert.equal(message.textContent, messageText);
  assert.deepEqual(descendants(message, 'ytlc-emoji').map(node => [node.textContent, node.title]), [
    ['👍🏽', names['👍🏽']], ['👩‍💻', names['👩‍💻']], ['👍', names['👍']],
  ]);
  const snippet = 'Match 👍🏽 and <mark>👩‍💻</mark> then 👍.';
  const search = renderChat({query: 'match', messages: [{snippet, emojiNames: names}]}, {ui: {
    searchHighlight: {snippetHtml: value => value.replace('<mark>', '<mark class="search-highlight">')},
  }});
  const mark = descendants(search, 'search-highlight')[0];
  const tooltip = descendants(mark, 'ytlc-emoji')[0];
  assert.equal(mark.textContent, '👩‍💻');
  assert.equal(tooltip.title, 'Woman technologist');
  assert.equal(tooltip.attributes['aria-label'], tooltip.title);
  assert.equal(tooltip.attributes.role, 'img');
  assert.equal(descendants(search, 'ytlc-message-text')[0].textContent, 'Match 👍🏽 and 👩‍💻 then 👍.');
  assert.equal(descendants(search, 'ytlc-emoji').length, 3);
});

const flush = () => new Promise(resolve => setImmediate(resolve));
const ownCounts = (total = 3, channelId = 'UCown', captureId = 1) => ({
  videos: {abcdefghijk: {captureId, channelId, ownMessageCount: total}},
});
const ownItem = () => ({capture_id: 1, message_count: 9, author_count: 4, query: 'match',
  messages: [{messageText: 'matching preview'}], ownCounts: Promise.resolve(ownCounts())});

test('own message counts do not delay local result preparation', async () => {
  const plugin = registeredPlugin();
  const calls = [];
  let finish;
  const items = [{video_id: 'abcdefghijk', messages: []}];
  await plugin.search.prepareResults(items, {
    requestJson: (...args) => { calls.push(args); return new Promise(resolve => { finish = resolve; }); },
    libraryVideos: async () => new Map(),
  });
  assert.equal(calls[0][0], 'own-message-counts');
  assert.deepEqual(Array.from(calls[0][1].id), ['abcdefghijk']);
  finish(ownCounts());
  assert.equal((await items[0].ownCounts).videos.abcdefghijk.ownMessageCount, 3);
});

test('Show all pages full own messages; Hide all restores matching excerpts', async () => {
  const calls = [];
  const card = renderChat(ownItem(), {
    requestJson: async (path, params) => {
      calls.push([path, params]);
      if (path === 'own-message-counts') return ownCounts();
      return {captureId: 1, channelId: 'UCown', total: 3, offset: params.offset,
        messages: (params.offset === 0 ? [0, 1] : [2]).map(i => ({
          sequence: i, messageText: `full nonmatching text ${i}`, authorName: '@me',
          authorChannelId: 'UCown', offsetMs: 12000,
        }))};
    },
    libraryChannels: async () => new Map([['UCown', {thumbnail_path: 'thumbs/me.jpg'}]]),
  });
  await flush();
  assert.match(card.textContent, /9 messages · 3 own messages · 4 authors/);
  const [toggle, retry, status] = descendants(card, 'ytlc-own-controls')[0].children;
  const [preview, messages] = descendants(card, 'ytlc-search-preview');
  assert.equal(toggle.hidden, false);
  await toggle.listeners.click();
  assert.equal(toggle.textContent, 'Hide all');
  assert.equal(toggle.attributes['aria-expanded'], 'true');
  assert.equal(preview.hidden, true);
  assert.equal(messages.hidden, false);
  assert.equal(messages.children.length, 3);
  assert.match(messages.textContent, /full nonmatching text 2/);
  assert.match(status.textContent, /All 3 own messages \(not limited to search matches\)/);
  assert.equal(descendants(messages, 'ytlc-message-author')[0].href, '/channels/@me');
  assert.equal(descendants(messages, 'ytlc-message-time')[0].href, 'https://www.youtube.com/watch?v=abcdefghijk&t=12s');
  assert.equal(descendants(messages, 'ytlc-avatar')[0].children[0].src, '/thumbs/me.jpg');
  assert.deepEqual(calls.slice(1).map(call => call[1].offset), [0, 2]);
  assert.ok(calls.slice(1).every(call => call[1].channel_id === 'UCown' && call[1].capture_id === 1 && !call[1].q));
  await toggle.listeners.click();
  assert.equal(messages.hidden, true);
  assert.equal(messages.children.length, 0);
  assert.equal(preview.hidden, false);
  assert.equal(toggle.attributes['aria-expanded'], 'false');
  assert.equal(retry.hidden, true);
});

test('zero own messages hide expansion; verification failure is unknown and retryable', async () => {
  const zero = renderChat({...ownItem(), ownCounts: Promise.resolve(ownCounts(0))});
  await flush();
  assert.match(zero.textContent, /9 messages · 0 own messages · 4 authors/);
  assert.equal(descendants(zero, 'ytlc-own-controls')[0].children[0].hidden, true);
  const card = renderChat({...ownItem(), ownCounts: Promise.resolve({error: 'Account unavailable'})}, {
    requestJson: async () => ownCounts(1),
  });
  await flush();
  const [toggle, retry, status] = descendants(card, 'ytlc-own-controls')[0].children;
  assert.match(card.textContent, /own messages unavailable/);
  assert.doesNotMatch(card.textContent, /0 own messages/);
  assert.equal(status.textContent, 'Account unavailable');
  assert.equal(toggle.hidden, true);
  assert.equal(retry.hidden, false);
  await retry.listeners.click();
  assert.match(card.textContent, /1 own message · 4 authors/);
  assert.equal(toggle.hidden, false);
  assert.equal(retry.hidden, true);
});

test('rapid show-hide-show ignores earlier message responses', async () => {
  const pending = [];
  const card = renderChat(ownItem(), {requestJson: async (path) => {
    if (path === 'own-message-counts') return ownCounts(1);
    return new Promise(resolve => pending.push(resolve));
  }});
  await flush();
  const [toggle] = descendants(card, 'ytlc-own-controls')[0].children;
  const messages = descendants(card, 'ytlc-own-messages')[0];
  const first = toggle.listeners.click();
  await flush();
  await toggle.listeners.click();
  const second = toggle.listeners.click();
  await flush();
  pending[1]({captureId: 1, channelId: 'UCown', total: 1, offset: 0, messages: [{messageText: 'new'}]});
  await second;
  pending[0]({captureId: 1, channelId: 'UCown', total: 1, offset: 0, messages: [{messageText: 'stale'}]});
  await first;
  assert.equal(messages.children.length, 1);
  assert.match(messages.textContent, /new/);
  assert.doesNotMatch(messages.textContent, /stale/);
});

test('failed later page clears incomplete messages and retry reloads from offset zero', async () => {
  let failing = true;
  const offsets = [];
  const card = renderChat(ownItem(), {requestJson: async (path, params) => {
    if (path === 'own-message-counts') return ownCounts(2);
    offsets.push(params.offset);
    if (params.offset && failing) throw new Error('The YouTube account changed. Retry.');
    return {captureId: 1, channelId: 'UCown', total: 2, offset: params.offset, messages: [{messageText: 'own'}]};
  }});
  await flush();
  const [toggle, retry, status] = descendants(card, 'ytlc-own-controls')[0].children;
  const messages = descendants(card, 'ytlc-own-messages')[0];
  await toggle.listeners.click();
  assert.equal(messages.children.length, 0);
  assert.equal(retry.hidden, false);
  assert.match(status.textContent, /account changed/);
  failing = false;
  await retry.listeners.click();
  assert.equal(messages.children.length, 2);
  assert.deepEqual(offsets, [0, 1, 0, 1]);
});

test('replaced capture has no misleading count or Show all control', async () => {
  const card = renderChat({...ownItem(), ownCounts: Promise.resolve(ownCounts(3, 'UCown', 2))});
  await flush();
  assert.match(card.textContent, /own messages unavailable/);
  assert.match(card.textContent, /capture changed/);
  assert.equal(descendants(card, 'ytlc-own-controls')[0].children[0].hidden, true);
});

test('navigation away discards an in-flight own page and stops further paging', async () => {
  let finish;
  let pages = 0;
  const card = renderChat(ownItem(), {requestJson: async (path) => {
    if (path === 'own-message-counts') return ownCounts(3);
    pages += 1;
    return new Promise(resolve => { finish = resolve; });
  }});
  await flush();
  const [toggle] = descendants(card, 'ytlc-own-controls')[0].children;
  const loading = toggle.listeners.click();
  await flush();
  card.options.content.isConnected = false;
  finish({captureId: 1, channelId: 'UCown', total: 3, offset: 0, messages: [{messageText: 'old page'}]});
  await loading;
  assert.equal(pages, 1);
  assert.equal(descendants(card, 'ytlc-own-messages')[0].children.length, 0);
});

test('browser asset registers recorded-chat card and detail extensions', () => {
  const plugin = registeredPlugin();
  assert.equal(plugin.id, 'live_chat');
  assert.deepEqual([...plugin.entityCards.kinds], ['video']);
  assert.equal(
    plugin.entityCards.capability,
    'video_live_chat_availability',
  );
  assert.equal(plugin.videoDetail.capability, 'video_live_chat_messages');
  assert.equal(plugin.search.serverResults, true);
  assert.equal(plugin.channelVideoTabs[0].label, 'Chat history');
  assert.equal(
    plugin.channelVideoTabs[0].capability,
    'channel_live_chat_history',
  );
  assert.match(source, /host\.libraryChannels\(channelIds\)/);
  assert.match(source, /\^@\[\^\\s\/@\]\+\$\/u\.test\(authorName\)/);
  assert.match(source, /host\.ui\.localChannelHref\(authorReference\)/);
  assert.match(source, /document\.createElement\(linked \? 'a' : 'strong'\)/);
  assert.match(source, /MESSAGE_SCROLL_THRESHOLD/);
  assert.match(source, /dataset\.ytlcScroll/);
  assert.match(source, /dataset\.ytlcSearchInput/);
  assert.match(source, /messages\$\{searchQuery \? '\/search' : ''\}/);
  assert.doesNotMatch(source, /data\.ytlcMore/);
  assert.match(styles, /a\.ytlc-message-author \{ color: var\(--accent\);/);
  assert.match(styles, /\.ytlc-message-scroll \{[^}]*overflow: auto/);
  assert.match(styles, /\.ytlc-message-search/);
  assert.match(styles, /\.ytlc-search-card \[hidden\] \{ display: none; \}/);
  assert.match(source, /details ytlc-excerpt-label/);
  assert.match(styles, /\.search-grid:is\(\.layout-compact, \.layout-grid\) \.ytlc-search-card :is\(\.ytlc-excerpt-label, \.ytlc-own-controls, \.ytlc-own-messages\)\s*\{\s*display: none/);
  assert.doesNotMatch(styles, /\.ytlc-load-more/);
});

test('channel chat-history tab counts and loads participated video ids', async () => {
  const plugin = registeredPlugin();
  const tab = plugin.channelVideoTabs[0];
  const calls = [];
  const host = {
    async requestJson(pathname, params) {
      calls.push({ pathname, params });
      return {
        videos: [{ videoId: 'abcdefghijk' }, { videoId: 'lmnopqrstuv' }],
        total: 2,
        limit: params.limit,
        offset: params.offset,
      };
    },
  };
  const channel = { channel_id: 'UCauthor1' };

  assert.equal(await tab.count(channel, host), 2);
  const page = await tab.load(channel, host, { limit: 50, offset: 0 });

  assert.deepEqual(Array.from(page.videoIds), ['abcdefghijk', 'lmnopqrstuv']);
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
    {
      pathname: 'channels/UCauthor1/videos',
      params: { limit: 1, offset: 0 },
    },
    {
      pathname: 'channels/UCauthor1/videos',
      params: { limit: 50, offset: 0 },
    },
  ]);
});

test('entity-card preparation retains only captured chat state', async () => {
  const plugin = registeredPlugin();
  const calls = [];
  const prepared = await plugin.entityCards.prepare(
    [
      { id: 'abcdefghijk' },
      { id: 'abcdefghijk' },
      { id: 'lmnopqrstuv' },
    ],
    {
      async requestJson(pathname, params) {
        calls.push({ pathname, params });
        return {
          videos: {
            abcdefghijk: { replay_status: 'captured', message_count: 2 },
            lmnopqrstuv: { replay_status: 'not_available' },
          },
        };
      },
    },
  );

  assert.equal(calls.length, 1);
  assert.deepEqual(
    Array.from(calls[0].params.id),
    ['abcdefghijk', 'lmnopqrstuv'],
  );
  assert.equal(prepared.size, 1);
  assert.equal(prepared.get('abcdefghijk').message_count, 2);
});

test('video detail omits the panel when chat is not captured', async () => {
  const plugin = registeredPlugin();
  const panel = await plugin.videoDetail.render('abcdefghijk', {
    supports: capability => capability === 'video_live_chat_messages',
    requestJson: async () => ({
      videos: { abcdefghijk: { replay_status: 'unobserved' } },
    }),
  });
  assert.equal(panel, null);
});

test('collection fetch preserves blank query and delegates shared sort and page', async () => {
  const plugin = registeredPlugin();
  const calls = [];
  const payload = {total: 12, totalIsExact: true, limit: 5, offset: 5, results: []};
  const host = {requestJson: async (...args) => { calls.push(args); return payload; }};
  assert.equal(await plugin.collection.fetch({query: '', limit: 5, offset: 5, sort: 'oldest'}, host), payload);
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
    ['collection', {q: '', limit: 5, offset: 5, sort: 'oldest', own: '1', others: '1'}],
  ]);
  assert.deepEqual([...plugin.collection.sorts], ['newest', 'oldest']);
  assert.equal(plugin.search.fetch, undefined);
  assert.equal(plugin.search.catalogCount({pluginStatus: {searchCatalogCount: 12}}), 12);
  await plugin.collection.fetch({query: 'hi', limit: 5, offset: 0, sort: 'newest', filters: {others: false}}, host);
  assert.equal(calls.at(-1)[1].own, '1');
  assert.equal(calls.at(-1)[1].others, '0');
  assert.deepEqual(Array.from(plugin.search.filters, option => option.key), ['own', 'others']);
});

test('live chat text search defaults off in every scope and keeps independent video facets', () => {
  const { searchField, videoFacet } = registeredPlugin().search;
  assert.equal(searchField.key, 'live_chat');
  assert.equal(searchField.defaultEnabled, false);
  assert.equal(searchField.homeDefaultEnabled, undefined);
  assert.deepEqual([...searchField.appliesToKinds], ['videos']);
  assert.equal(videoFacet.presentHashParam, 'with-live-chats');
  assert.equal(videoFacet.absentHashParam, 'without-live-chats');
  assert.equal(videoFacet.presentDisabledPreferenceKey, 'plugins.live_chat.filters.hide_present');
  assert.equal(videoFacet.absentDisabledPreferenceKey, 'plugins.live_chat.filters.hide_absent');
});

test('search preparation batches only selected video cards and captured authors', async () => {
  const plugin = registeredPlugin();
  const calls = [];
  const items = [{video_id: 'abcdefghijk', messages: [{authorChannelId: 'UCauthor'}]},
    {video_id: 'lmnopqrstuv', messages: [{authorChannelId: 'UCauthor'}]}];
  await plugin.search.prepareResults(items, {
    libraryVideos: async ids => { calls.push([...ids]); return new Map([['abcdefghijk', {
      title: 'Canonical title', metadata_channel_thumbnail_path: 'thumbs/creator.jpg',
      metadata_channel_name: 'Creator',
    }]]); },
    libraryChannels: async ids => { calls.push([...ids]); return new Map([['UCauthor', {}]]); },
  });
  assert.deepEqual(calls, [['abcdefghijk', 'lmnopqrstuv'], ['UCauthor']]);
  assert.equal(items[0].title, 'Canonical title');
  assert.equal(items[0].channelThumbnailPath, 'thumbs/creator.jpg');
  assert.equal(items[0].channelName, 'Creator');
  assert.equal(items[1].channelThumbnailPath, '');
  assert.equal(items[1].channelName, '');
  assert.ok(items[0].authorChannels.has('UCauthor'));
});

test('chat cards use cached author and uploader thumbnails without changing links', () => {
  const card = renderChat({
    title: 'Captured video', channelName: 'Creator', channelThumbnailPath: '/thumbs/creator.jpg',
    authorChannels: new Map([['UCauthor', {thumbnail_path: 'thumbs/author.jpg'}]]),
    messages: [{authorChannelId: 'UCauthor', authorName: '@Known', offsetMs: 125000,
      messageText: 'Hello from chat'}],
  });
  const [avatar] = descendants(card, 'ytlc-message').flatMap(row => descendants(row, 'ytlc-avatar'));
  assert.equal(avatar.attributes['aria-hidden'], 'true');
  assert.equal(avatar.children[0].tagName, 'img');
  assert.equal(avatar.children[0].src, '/thumbs/author.jpg');
  assert.equal(avatar.children[0].alt, '');
  assert.equal(avatar.children[0].loading, 'lazy');
  assert.equal(avatar.children[0].decoding, 'async');
  const author = descendants(card, 'ytlc-message-author')[0];
  assert.equal(author.tagName, 'a');
  assert.equal(author.textContent, '@Known');
  assert.equal(author.href, '/channels/@Known');
  assert.equal(descendants(card, 'ytlc-message-time')[0].href,
    'https://www.youtube.com/watch?v=abcdefghijk&t=125s');
  assert.equal(descendants(card, 'ytlc-message-text')[0].textContent, 'Hello from chat');
  assert.equal(card.video.video_id, 'abcdefghijk');
  assert.equal(card.video.metadata_title, 'Captured video');
  assert.equal(card.video.metadata_channel_thumbnail_path, '/thumbs/creator.jpg');
  assert.equal(card.options.resultKind, 'Live chat');
});

test('unknown, missing-image and unnamed authors get initial placeholders', () => {
  const card = renderChat({
    authorChannels: new Map([['UCknown', {}]]),
    messages: [
      {authorChannelId: 'UCunknown', authorName: '@unknown'},
      {authorChannelId: 'UCknown', authorName: '@Known'},
      {authorName: ''},
      {authorName: '@😀friend'},
    ],
  });
  const rows = descendants(card, 'ytlc-message');
  assert.deepEqual(rows.map(row => descendants(row, 'ytlc-avatar')[0].textContent), ['U', 'K', '?', '😀']);
  assert.ok(rows.every(row => descendants(row, 'ytlc-avatar')[0].children.length === 0));
  assert.deepEqual(rows.map(row => descendants(row, 'ytlc-message-author')[0].tagName),
    ['strong', 'a', 'strong', 'strong']);
});

test('broken cached images fall back and remote thumbnail URLs are not loaded', () => {
  const card = renderChat({
    channelName: 'Uploader', channelThumbnailPath: 'thumbs/missing.jpg',
    authorChannels: new Map([
      ['UCbroken', {thumbnail_path: 'thumbs/missing.jpg'}],
      ['UCremote', {thumbnail_path: 'https://example.org/avatar.jpg'}],
      ['UCrelative', {thumbnail_path: '//example.org/avatar.jpg'}],
      ['UCwindows', {thumbnail_path: '\\\\example.org\\avatar.jpg'}],
      ['UCpadded', {thumbnail_path: ' https://example.org/avatar.jpg '}],
    ]),
    messages: [
      {authorChannelId: 'UCbroken', authorName: '@Broken'},
      {authorChannelId: 'UCremote', authorName: '@Remote'},
      {authorChannelId: 'UCrelative', authorName: '@Relative'},
      {authorChannelId: 'UCwindows', authorName: '@Windows'},
      {authorChannelId: 'UCpadded', authorName: '@Padded'},
    ],
  });
  const avatars = descendants(card, 'ytlc-avatar');
  assert.equal(card.video.metadata_channel_thumbnail_path, 'thumbs/missing.jpg');
  assert.equal(avatars[0].children.length, 1);
  avatars[0].children[0].listeners.error();
  assert.deepEqual(avatars.map(avatar => avatar.textContent), ['B', 'R', 'R', 'W', 'P']);
  assert.ok(avatars.every(avatar => avatar.children.length === 0));
});
