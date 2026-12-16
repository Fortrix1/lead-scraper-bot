// api/scraper_bot.js
// Personal Telegram lead-scraper bot — hosted on Vercel
// v11 (this build):
//   • 🌍 MULTI-COUNTRY store searches: the /scout country step is now a
//     multi-select — tap as many countries as you like (✅ = picked), then
//     press "✅ Done — start search". A store passes if it provably sells
//     to ANY picked country. Also: /country NG US GH sets several at once.
//   • ♻️ SELF-HEALING AUTO-CONTINUE: the self-webhook now retries 3× with
//     backoff, and every unfinished run is put on a wake:watch list — ANY
//     later message/callback resumes it, and an external free cron ping
//     (GET .../api/scraper_bot.js?wake=1, see SETUP.md) resumes one armed
//     run per hit even when Vercel freezes self-calls completely.
// v4: admin lock, audit log, /fresh as automatic tick switch, relay-aware age lookups
// v5: scout date windows skip the redundant freshness question (the chosen
//     window is enforced strictly, then it goes straight to the password
//     question); new AI Site Hunter module (/hunt + /check + 🤖 buttons) that
//     finds AI-builder sites (Lovable/Framer/v0/Bolt...) via crt.sh CT logs,
//     fingerprints them, scores AI copy, and pulls owner contacts.
// v10 (this build):
//   • 📱 STRICT-SOCIAL STARVATION FIX: the social-link extractor only matched
//     "https?://" URLs, so stores linking Facebook/Instagram protocol-relative
//     ("//facebook.com/x") or bare ("facebook.com/x") — extremely common in
//     Shopify/Wix themes — were read as "no social" and dropped. That's why a
//     USA + Facebook-required + last-14-days run checked 366 stores and
//     delivered ~1. The extractor now catches all three forms (+ fb.com/fb.me
//     short links, web.facebook.com), normalizes them, then live-validates.
//   • ⚠️ NEAR-MISS TOP-UP: when a run ends SHORT of the requested count purely
//     because the required-social filter starved it, the wrap-up also delivers
//     the stores that passed EVERY OTHER filter (status/live, not locked,
//     country, freshness, niche) but lack the demanded social — clearly tagged
//     — plus one-tap buttons that rerun the SAME search with one filter
//     loosened (any social / any country / any age). No more "1 of 366".
// v9 (this build):
//   • 🧪 Niche searches are PRODUCT-LEVEL end to end: the urlscan pool is no
//     longer title-filtered (a store called "Glow Labs" whose title never says
//     "jewelry" was invisible to discovery) — every candidate is qualified
//     against its LIVE catalog with category product keywords (jewelry →
//     earrings, necklace, bracelet, ring, pendant…; beauty → serum, cleanser,
//     lipstick…). This fixes "source finished — 0 usable of 22".
//   • 🌍 COUNTRY filter for online-store searches: detected from the currency
//     printed on the page (£/€/₦/R$/KSh…), phone prefixes, page language and
//     address keywords. Picked in the flow, or shared via /country.
//   • 🔁 AUTO-CONTINUE that actually fires: the self-webhook is now AWAITED
//     before the response is sent (Vercel froze the fire-and-forget fetch, so
//     hunts silently stalled until you typed something). Works for /scout AND
//     /hunt AND deep search — nothing to do with GitHub Actions.
//   • 📱 STRICT SOCIAL fallback: when you demand Facebook/Instagram, the bot
//     now also crawls the store's contact/about pages for that link before
//     dropping the lead (footer-only socials no longer zero out a run).
// v8:
//   • 🏬 ONLINE STORES menu with a platform picker: Shopify / Wix / Etsy /
//     More (WooCommerce, Squarespace, custom builders) — one deep pipeline.
//   • PRODUCT-LEVEL niche verification (3+ matching products from the LIVE
//     catalog, never just the page title): Shopify /products.json, Wix real
//     product pages + sitemap, Etsy shop listing slugs, WooCommerce store API.
//   • Strict social search: pick Facebook and you get Facebook-only results,
//     exact count, dead pages proven dead (page-plugin + mbasic checks).
//   • AUTO-CONTINUE: a hunt that runs out of its 40s budget now wakes itself
//     up (self-webhook) and keeps going — progress messages, no pings needed.
//   • ANTI-BLOCK: UA rotation, retry/backoff, captcha/403/429 detection;
//     blocked candidates are retried instead of silently counted as dead.
//   • /newuk fixed: default count 100, strict client-side date-range match,
//     🌐 has-website / 🕸 no-website toggle with full site verification for
//     brand-new UK companies that already have a site.

module.exports = async (req, res) => {
  res.setHeader('Access-Control-Allow-Origin', '*')
  // Keep-alive ping detection (must run BEFORE the GET early-return so cron
  // pingers work): header x-auto-ping: 1 (or your WAKE_PING_SECRET), or
  // ?wake=1 in the query (add &key=YOURSECRET when a secret is set).
  const pingSecret = process.env.WAKE_PING_SECRET || ''
  const _urlStr = String(req.url || '')
  const isWakePing = (req.headers['x-auto-ping'] === (pingSecret || '1')) ||
    (/[?&]wake=1(?:&|$)/.test(_urlStr) && (!pingSecret || new RegExp('[?&]key=' + pingSecret.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '(?:&|$)').test(_urlStr)))
  if (req.method === 'GET' && !isWakePing) return res.status(200).send('OK')

  const BOT_TOKEN = process.env.SCRAPER_BOT_TOKEN || ''
  const REDIS_URL   = process.env.UPSTASH_REDIS_REST_URL   || ''
  const REDIS_TOKEN = process.env.UPSTASH_REDIS_REST_TOKEN || ''

  // Only this Telegram user ID may use the bot. Set SCRAPER_ADMIN_ID in Vercel.
  const ADMIN_ID = process.env.SCRAPER_ADMIN_ID || ''

  // Optional crt.sh relay (Cloudflare Worker) for when Vercel's IPs get blocked.
  const CRTSH_BASE = process.env.CRTSH_RELAY_URL || 'https://crt.sh/json'

  // Optional — lets a /find job trigger the GitHub Actions daemon immediately.
  const GITHUB_DISPATCH_TOKEN = process.env.GITHUB_DISPATCH_TOKEN || ''
  const GITHUB_OWNER = process.env.GITHUB_OWNER || ''
  const GITHUB_REPO  = process.env.GITHUB_REPO  || ''
  const GITHUB_WORKFLOW_FILE = process.env.GITHUB_WORKFLOW_FILE || 'daemon.yml'

  // Free official Companies House API key — developer.company-information.service.gov.uk
  // (register -> create an application -> "Create new key", REST API key type)
  const COMPANIES_HOUSE_API_KEY = process.env.COMPANIES_HOUSE_API_KEY || ''

  const BATCH_SIZE  = 8
  const CONCURRENCY = 4

  // v9: niche searches run against the WHOLE platform pool — title-filtered
  // discovery missed stores whose name never mentions the niche. Qualification
  // is 100% product level: each candidate's LIVE catalog must contain
  // NICHE_MATCH_MIN+ products matching the niche's category keywords.
  const SAVED_SEARCHES = {
    '1': { label: 'All Shopify stores (newest first)', query: 'page.domain:myshopify.com', niche: null },
    '2': { label: 'Skincare/beauty niche',            query: 'page.domain:myshopify.com', niche: 'beauty' },
    '3': { label: 'Jewelry niche',                     query: 'page.domain:myshopify.com', niche: 'jewelry' },
    '4': { label: 'Pet products niche',                query: 'page.domain:myshopify.com', niche: 'pet' },
    '5': { label: 'Fashion/clothing niche',             query: 'page.domain:myshopify.com', niche: 'fashion' },
    '6': { label: 'Toys & games niche',                 query: 'page.domain:myshopify.com', niche: 'toys' },
    '7': { label: 'Home & decor niche',                 query: 'page.domain:myshopify.com', niche: 'home' },
    '8': { label: 'Electronics/gadgets niche',          query: 'page.domain:myshopify.com', niche: 'electronics' },
  }
  // Platform-aware menu labels: the saved searches below are written for
// Shopify, so when the user picked Wix / Etsy / More / ALL under 🏬 Online
// Stores the labels are rewritten ("All online stores — every platform",
// "Jewelry — Wix") instead of still saying "Shopify". Function declarations
// hoist, so this can sit here and be called from the /scout handler.
function scoutSearchLabel(savedSearch, platform) {
  const base = savedSearch.label
  if (!platform || platform === 'shopify') return base
  if (platform === 'all') {
    // v12 FIX: EVERY button must read as a cross-platform search when
    // "All online stores" is picked — never "Shopify" — and the niches
    // must say "all platforms", not "Shopify".
    return base.replace(/^All Shopify stores \(newest first\)/, 'All online stores — every platform (newest first)')
               .replace(/^All Shopify stores/, 'All online stores — every platform')
               .replace(/ niche$/, ' — all platforms')
  }
  if (platform === 'more') {
    return base.replace(/^All Shopify stores \(newest first\)/, 'All online stores — any builder (newest first)')
               .replace(/^All Shopify stores/, 'All online stores — any builder')
               .replace(/ niche$/, ' — any builder')
  }
  const p = PLATFORMS[platform] || PLATFORMS.shopify
  return base.replace(/^All Shopify stores/, `All ${p.name} stores`)
             .replace(/ niche$/, ` — ${p.name}`)
}

  // Base niche words per category (matched against catalog titles/tags/types).
  const NICHE_TERMS = {
    jewelry: ['jewelry', 'jewellery', 'jewel'],
    beauty: ['skincare', 'beauty', 'cosmetics', 'skin care'],
    pet: ['pet', 'pets', 'dog', 'cat'],
    fashion: ['fashion', 'clothing', 'apparel'],
    toys: ['toys', 'games', 'toy', 'game', 'puzzle'],
    home: ['home', 'decor', 'furniture', 'candle'],
    electronics: ['electronics', 'gadgets', 'tech'],
  }
  // v9 PRODUCT-level identification: what the niche actually sells. A jewelry
  // store's products are "Gold Hoop Earrings" / "Pendant Necklace" — they may
  // never use the word "jewelry" anywhere, so word-matching alone starved
  // every niche run ("0 usable of 22"). 3+ matching PRODUCTS still required.
  const NICHE_PRODUCT_TERMS = {
    jewelry: ['earring', 'earrings', 'necklace', 'bracelet', 'ring', 'rings', 'pendant', 'anklet', 'stud', 'studs',
      'hoop', 'hoops', 'charm', 'charms', 'bangle', 'brooch', 'pearl', 'gemstone', 'gold', 'silver', '14k', '18k',
      'karat', 'carat', 'choker', 'locket', 'cuff', 'tennis', 'jewel'],
    beauty: ['serum', 'moisturizer', 'moisturiser', 'cleanser', 'toner', 'mask', 'cream', 'lotion', 'sunscreen',
      'spf', 'retinol', 'hyaluronic', 'acne', 'foundation', 'lipstick', 'mascara', 'blush', 'concealer',
      'eyeshadow', 'gloss', 'highlighter', 'palette', 'facial', 'beauty'],
    pet: ['collar', 'leash', 'harness', 'bowl', 'feeder', 'treat', 'treats', 'chew', 'kennel', 'puppy', 'kitten',
      'paw', 'dog', 'cat', 'pet', 'toy', 'toys'],
    fashion: ['dress', 'shirt', 'hoodie', 'skirt', 'pants', 'jeans', 'jacket', 'tee', 't-shirt', 'sweater',
      'knitwear', 'leggings', 'loungewear', 'streetwear', 'corset', 'cargo', 'blouse', 'cardigan'],
    toys: ['plush', 'puzzle', 'figurine', 'doll', 'blocks', 'fidget', 'squishy', 'dinosaur', 'unicorn', 'slime',
      'toy', 'toys', 'game', 'games'],
    home: ['candle', 'candles', 'vase', 'pillow', 'blanket', 'throw', 'mug', 'lamp', 'planter', 'diffuser',
      'coaster', 'mirror', 'rug', 'ornament', 'tray', 'basket', 'doormat', 'wall art', 'decor'],
    electronics: ['charger', 'cable', 'headphone', 'earbuds', 'speaker', 'phone case', 'stand', 'holder',
      'smartwatch', 'usb', 'adapter', 'power bank', 'screen protector', 'keyboard', 'mouse', 'webcam', 'gadget'],
  }
  // Category product keywords that apply to a given set of niche term groups
  // (triggered when any group word overlaps the category's base words).
  function nicheExtraTerms(nicheTerms) {
    const flat = (nicheTerms || []).flat().map(w => w.toLowerCase())
    const extra = []
    for (const [key, terms] of Object.entries(NICHE_PRODUCT_TERMS)) {
      const triggers = NICHE_TERMS[key] || []
      if (flat.some(w => triggers.some(t => t.includes(w) || w.includes(t)))) extra.push(...terms)
    }
    return [...new Set(extra)]
  }
  function nicheTextMatches(text, nicheTerms, extraTerms) {
    const t = String(text || '').toLowerCase()
    if (!t) return false
    if ((nicheTerms || []).some(g => groupMatchesText(g, text))) return true
    return (extraTerms || []).some(w => t.includes(w))
  }

  // ── /scout month picker — limits the search to one calendar month using
  //  urlscan's own date filter, so picking "October 2026" really means it.
  const MONTH_NAMES = ['January','February','March','April','May','June','July',
                       'August','September','October','November','December']
  function ymLabel(month) {
    if (month === 'last7')       return 'the last 7 days'
    if (month === 'last14')      return 'the last 14 days'
    if (month === 'last30')      return 'the last 30 days'
    if (month === 'thismonth') {
      const d = new Date()
      return `${MONTH_NAMES[d.getUTCMonth()]} ${d.getUTCFullYear()} (so far)`
    }
    if (!month || month === 'any') return 'any time'
    const [y, m] = month.split('-')
    return `${MONTH_NAMES[parseInt(m, 10) - 1]} ${y}`
  }
  function monthPickerKeyboard() {
    // urlscan's public search index only covers the last 30 days
    // (search_date_limit_days: 30) — offering older months would just
    // produce empty results, so the picker stays inside that window.
    const rows = []
    const now = new Date()
    const ym = `${now.getUTCFullYear()}-${String(now.getUTCMonth() + 1).padStart(2, '0')}`
    rows.push([{ text: '🕐 Last 7 days',   callback_data: 'scoutmonth:last7'  },
               { text: '🕐 Last 14 days',  callback_data: 'scoutmonth:last14' }])
    rows.push([{ text: '🕐 Last 30 days',  callback_data: 'scoutmonth:last30' },
               { text: `📅 This month (${MONTH_NAMES[now.getUTCMonth()]})`, callback_data: 'scoutmonth:thismonth' }])
    rows.push([{ text: '🌐 Any time (newest first)', callback_data: 'scoutmonth:any' }])
    rows.push([{ text: '✏️ Custom date or backward range', callback_data: 'scoutdatecustom' }])
    return rows
  }
  // WORKING urlscan date syntax (verified live): an INCLUSIVE range —
  // date:[YYYY-MM-DD TO YYYY-MM-DD]. The date:>[...] AND date:<[...] form is
  // rejected by the API and silently returned zero results before.
  function applyMonthFilter(query, month) {
    if (!month || month === 'any') return query
    const isoDay = (d) => d.toISOString().slice(0, 10)
    const today = isoDay(new Date())
    let from
    if (month === 'last7')       from = isoDay(new Date(Date.now() - 7 * 86400000))
    else if (month === 'last14') from = isoDay(new Date(Date.now() - 14 * 86400000))
    else if (month === 'last30') from = isoDay(new Date(Date.now() - 30 * 86400000))
    else if (month === 'thismonth') {
      const d = new Date()
      from = isoDay(new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1)))
    } else {
      const [y, m] = month.split('-').map(Number)
      from = isoDay(new Date(Date.UTC(y, m - 1, 1)))
    }
    return `${query} AND date:[${from} TO ${today}]`
  }
  function applyScoutDateFilter(query, month, dateRange) {
    if (dateRange && dateRange.from && dateRange.to) {
      return `${query} AND date:[${dateRange.from} TO ${dateRange.to}]`
    }
    return applyMonthFilter(query, month)
  }
  function dateRangeLabel(range) {
    if (!range) return ''
    return range.from === range.to ? range.from : `${range.from} to ${range.to}`
  }
  function validIsoDay(year, month, day) {
    const d = new Date(Date.UTC(year, month - 1, day))
    if (d.getUTCFullYear() !== year || d.getUTCMonth() !== month - 1 || d.getUTCDate() !== day) return null
    return d.toISOString().slice(0, 10)
  }
  function customDateWindowError(from, to) {
    const today = new Date().toISOString().slice(0, 10)
    const oldest = new Date(Date.now() - 30 * 86400000).toISOString().slice(0, 10)
    if (to > today) return 'That date is in the future. Choose today or an earlier day.'
    if (from < oldest) return `urlscan\'s public search only reaches back about 30 days (${oldest} onward here). Choose a more recent date or shorten the range.`
    return ''
  }

  // ════════════════════════════════════════════════════════════════
  //  v8 CORE — platform picker, product-level niche proof, anti-block,
  //  auto-continue. Everything below is used by the scout pipeline.
  // ════════════════════════════════════════════════════════════════

  // Platforms selectable in 🏬 Online Stores. `domain` is the urlscan clause
  // swapped into saved-search queries; the deep check per platform lives in
  // deepNicheCheck() below.
  const PLATFORMS = {
    shopify: { key: 'shopify', name: 'Shopify', emoji: '🛍️', domain: 'page.domain:myshopify.com',
      desc: 'Every candidate is checked against its LIVE /products.json catalog — a lead only counts when 3+ real products match your niche.' },
    wix:     { key: 'wix', name: 'Wix', emoji: '🧩', domain: 'page.domain:wixsite.com',
      desc: 'Wix has no public products.json — I find each store\'s real product pages (links + sitemap) and match them. 3+ required.' },
    etsy:    { key: 'etsy', name: 'Etsy', emoji: '🧵', domain: 'page.domain:etsy.com',
      desc: 'Shop pages are fetched live and listing titles matched against your niche — 3+ real listings required.' },
    more:    { key: 'more', name: 'More platforms', emoji: '➕', domain: null,
      desc: 'Any builder — WooCommerce (live store API), Squarespace, BigCommerce, custom shops. The search widens beyond one platform\'s domain and the product-level check auto-detects each store\'s catalog.' },
    all:     { key: 'all', name: 'All online stores', emoji: '🌐', domain: 'page.domain:(myshopify.com OR wixsite.com OR etsy.com)',
      desc: 'A mix of Shopify, Wix and Etsy candidates — each one verified with its own platform check.' },
  }
  async function getScoutPlatform(userId) {
    try {
      const { result } = await redis('GET', `scout:platform:${userId}`)
      return (result && PLATFORMS[result]) ? result : 'shopify'
    } catch { return 'shopify' }
  }
  async function setScoutPlatform(userId, key) {
    // v12 FIX: a silent catch here used to leave the OLD platform in Redis,
    // so the next /scout still read 'shopify' no matter what the user picked.
    // Now a failed save is retried once, and a total failure is reported
    // instead of silently keeping Shopify.
    const val = PLATFORMS[key] ? key : 'shopify'
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const r = await redis('SET', `scout:platform:${userId}`, val, 'EX', 2592000)
        if (r && r.ok) return true
      } catch {}
    }
    console.error('setScoutPlatform failed for', userId, '->', val)
    return false
  }
  // Swap the platform domain clause into a saved-search query. Shopify is the
  // native shape (queries are written for myshopify.com); everything else
  // rewrites the domain clause so the SAME niche filters apply. 'More'
  // (domain: null) drops the domain clause entirely — candidates come from
  // ANY builder and the product check auto-detects each store's catalog.
  function buildPlatformQuery(query, platform) {
    const p = PLATFORMS[platform] || PLATFORMS.shopify
    if (!query || !query.includes('page.domain:myshopify.com')) return query
    if (!p.domain) {
      // 'More platforms' = any builder. With the v9 broad niche pools the
      // query can be EXACTLY the domain clause — stripping it would leave an
      // empty urlscan query, so fall back to store-ish URL paths.
      const stripped = query.replace(/page\.domain:myshopify\.com\s+AND\s+/g, '').trim()
      return stripped || 'page.url:(/product OR /products OR /cart OR /checkout)'
    }
    return query.replace(/page\.domain:myshopify\.com/g, p.domain)
  }

  // ── Niche terms from a urlscan query: every (a OR b OR c) group and every
  // bare page.title: word becomes a match-group. A product counts as matching
  // when ANY word of ANY group appears in its live catalog data.
  function extractNicheTerms(query) {
    const q = String(query || '')
    const groups = []
    let m
    const groupRe = /\(([^()]*?)\)/g
    while ((m = groupRe.exec(q))) {
      if (!/\s+OR\s+/i.test(m[1])) continue
      const words = m[1].split(/\s+OR\s+/i).map(s => s.trim().toLowerCase().replace(/["*]/g, ''))
        .filter(s => /^[a-z][a-z '&-]{1,29}$/.test(s))
      if (words.length) groups.push(words)
    }
    const titleRe = /page\.title:(\S+)/gi
    while ((m = titleRe.exec(q))) {
      const w = m[1].toLowerCase().replace(/["*()]/g, '')
      if (/^[a-z][a-z-]{1,20}$/.test(w) && !groups.some(g => g.includes(w))) groups.push([w])
    }
    return groups
  }
  function wordVariants(w) {
    const v = [w]
    if (w.endsWith('y') && w.length > 3) v.push(w.slice(0, -1) + 'ies')
    v.push(w + 's', w + 'es')
    if (w === 'jewelry') v.push('jewellery', 'jewel')
    if (w === 'jewellery') v.push('jewelry', 'jewel')
    if (w === 'clothing') v.push('clothes')
    if (w === 'pet') v.push('pets', 'dog', 'cat', 'puppy')
    if (w === 'decor') v.push('decoration', 'decorations')
    return v
  }
  function groupMatchesText(words, text) {
    const t = String(text || '').toLowerCase()
    if (!t) return false
    return words.some(w => wordVariants(w).some(v => t.includes(v)))
  }

  // A lead is a niche hit only with NICHE_MATCH_MIN+ matching products from
  // the live catalog — a matching page title alone is NOT enough.
  const NICHE_MATCH_MIN = 3

  function sleep(ms) { return new Promise(r => setTimeout(r, ms)) }

  // ── STORE COUNTRY DETECTION (v9) — the currency a storefront prints is the
  // strongest signal it carries: £ prices → UK, ₦ → Nigeria, € → Europe…,
  // backed up by phone prefixes, country keywords in addresses/shipping text,
  // and the page's declared language. Returns {code,label,why} or null (no
  // proof — callers KEEP the lead, just untagged, so a run can never be
  // starved to zero by pages that print nothing).
  const STORE_COUNTRY_LABELS = {
    US: '🇺🇸 US', UK: '🇬🇧 UK', EU: '🇪🇺 Europe', NG: '🇳🇬 Nigeria', GH: '🇬🇭 Ghana', KE: '🇰🇪 Kenya',
    ZA: '🇿🇦 South Africa', IN: '🇮🇳 India', PH: '🇵🇭 Philippines', BR: '🇧🇷 Brazil', CA: '🇨🇦 Canada',
    AU: '🇦🇺 Australia', DE: '🇩🇪 Germany', FR: '🇫🇷 France', IT: '🇮🇹 Italy', ES: '🇪🇸 Spain', NL: '🇳🇱 Netherlands'
  }
  function detectStoreCountry(html, text) {
    const t = String(text || '').slice(0, 30000)
    const h = String(html || '')
    // 1) printed phone prefixes (hardest to fake accidentally)
    const phoneHits = [[/\+\s?44[\s(]/, 'UK'], [/\+\s?234[\s(]/, 'NG'], [/\+\s?233[\s(]/, 'GH'],
      [/\+\s?254[\s(]/, 'KE'], [/\+\s?27[\s(]/, 'ZA'], [/\+\s?91[\s(]/, 'IN'], [/\+\s?63[\s(]/, 'PH'],
      [/\+\s?55[\s(]/, 'BR'], [/\+\s?49[\s(]/, 'DE'], [/\+\s?33[\s(]/, 'FR'], [/\+\s?39[\s(]/, 'IT'],
      [/\+\s?34[\s(]/, 'ES'], [/\+\s?31[\s(]/, 'NL'], [/\+\s?61[\s(]/, 'AU'], [/\+\s?1[\s(]/, 'US']]
    for (const [rx, code] of phoneHits) if (rx.test(t)) return { code, label: STORE_COUNTRY_LABELS[code], why: 'phone prefix' }
    // 2) explicit currency codes / symbols other than the ambiguous $
    if (/£|GBP/i.test(t)) return { code: 'UK', label: STORE_COUNTRY_LABELS.UK, why: '£ / GBP prices' }
    if (/₦/i.test(t)) return { code: 'NG', label: STORE_COUNTRY_LABELS.NG, why: '₦ naira prices' }
    if (/€|EUR/i.test(t)) return { code: 'EU', label: STORE_COUNTRY_LABELS.EU, why: '€ / EUR prices' }
    if (/₹/i.test(t)) return { code: 'IN', label: STORE_COUNTRY_LABELS.IN, why: '₹ rupee prices' }
    if (/₱/i.test(t)) return { code: 'PH', label: STORE_COUNTRY_LABELS.PH, why: '₱ peso prices' }
    if (/R\$\s?\d/.test(t)) return { code: 'BR', label: STORE_COUNTRY_LABELS.BR, why: 'R$ prices' }
    if (/KSh/i.test(t)) return { code: 'KE', label: STORE_COUNTRY_LABELS.KE, why: 'KSh prices' }
    if (/\bZAR\b/i.test(t)) return { code: 'ZA', label: STORE_COUNTRY_LABELS.ZA, why: 'ZAR prices' }
    if (/A\$\s?\d|AUD/i.test(t)) return { code: 'AU', label: STORE_COUNTRY_LABELS.AU, why: 'A$ / AUD prices' }
    if (/C\$\s?\d|CAD/i.test(t)) return { code: 'CA', label: STORE_COUNTRY_LABELS.CA, why: 'C$ / CAD prices' }
    // 3) country keywords in addresses / shipping text
    const kw = [[/united kingdom|england|scotland|wales/i, 'UK'], [/united states|\bUSA\b/i, 'US'],
      [/nigeria|lagos|abuja/i, 'NG'], [/ghana|accra/i, 'GH'], [/kenya|nairobi/i, 'KE'],
      [/south africa|cape town|johannesburg/i, 'ZA'], [/\bindia\b/i, 'IN'], [/philippines|manila/i, 'PH'],
      [/brazil|brasil/i, 'BR'], [/canada|toronto|vancouver/i, 'CA'], [/australia|sydney|melbourne/i, 'AU'],
      [/germany|deutschland/i, 'DE'], [/\bfrance\b/i, 'FR'], [/\bitaly\b|italia/i, 'IT'],
      [/spain|españ/i, 'ES'], [/netherlands|nederland|holland/i, 'NL']]
    for (const [rx, code] of kw) if (rx.test(t)) return { code, label: STORE_COUNTRY_LABELS[code], why: 'address / shipping text' }
    // 4) page language (weakest — only fires when everything else is silent)
    const lang = (h.match(/<html[^>]*?\slang=["']([a-z]{2})/i) || [])[1]
    const langMap = { de: 'DE', fr: 'FR', es: 'ES', it: 'IT', nl: 'NL', pt: 'BR' }
    if (lang && langMap[lang.toLowerCase()]) {
      const code = langMap[lang.toLowerCase()]
      return { code, label: STORE_COUNTRY_LABELS[code], why: `page language "${lang}"` }
    }
    // 5) bare $ prices — weak (US/CA/AU all use it), used only as a hint
    if (/\$\s?\d/.test(t)) return { code: 'US', label: STORE_COUNTRY_LABELS.US, why: '$ prices (ambiguous: also CA/AU)' }
    return null
  }
  // Per-user country filter for online-store searches (same idea as the hunt
  // filter, separate key so the two flows don't fight each other).
  // ── Store-search country filter — MULTI-SELECT (v11): tap as many
  // countries as you like, press Done. Stored as a JSON array; the legacy
  // single-value key is still read once. An empty list = any country, and a
  // store passes if it provably sells to ANY of the picked countries.
  async function getScoutCountries(userId) {
    try {
      const { result } = await redis('GET', `scout:countries:${userId}`)
      if (result) {
        const arr = JSON.parse(result)
        if (Array.isArray(arr)) {
          return [...new Set(arr.map(c => String(c).toUpperCase()).filter(c => STORE_COUNTRY_LABELS[c]))]
        }
      }
      const { result: old } = await redis('GET', `scout:country:${userId}`)
      const oc = String(old || '').toUpperCase()
      return (old && STORE_COUNTRY_LABELS[oc]) ? [oc] : []
    } catch { return [] }
  }
  async function setScoutCountries(userId, codes) {
    // v12 FIX: same silent-catch bug as setScoutPlatform — a failed save
    // used to leave the old (or no) country list in place without any sign.
    const clean = [...new Set((codes || []).map(c => String(c).toUpperCase()).filter(c => STORE_COUNTRY_LABELS[c]))]
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        if (!clean.length) {
          await redis('DEL', `scout:countries:${userId}`)
          await redis('DEL', `scout:country:${userId}`)
        } else {
          await redis('SET', `scout:countries:${userId}`, JSON.stringify(clean), 'EX', 2592000)
        }
        return
      } catch {}
    }
    console.error('setScoutCountries failed for', userId)
  }
  async function toggleScoutCountry(userId, code) {
    const cur = await getScoutCountries(userId)
    const c = String(code || '').toUpperCase()
    if (!STORE_COUNTRY_LABELS[c]) return cur
    const next = cur.includes(c) ? cur.filter(x => x !== c) : [...cur, c]
    await setScoutCountries(userId, next)
    return next
  }
  // The multi-select keyboard: ✅ marks picked countries; Done launches.
  function scoutCountryKeyboard(selected) {
    const sel = new Set((selected || []).map(c => String(c).toUpperCase()))
    const mk = (code, label) => ({ text: (sel.has(code) ? '✅ ' : '') + label, callback_data: `scoutcountry:${code.toLowerCase()}` })
    return [
      [mk('us', '🇺🇸 US'), mk('uk', '🇬🇧 UK'), mk('ng', '🇳🇬 NG'), mk('in', '🇮🇳 IN'), mk('ca', '🇨🇦 CA')],
      [mk('gh', '🇬🇭 GH'), mk('ke', '🇰🇪 KE'), mk('za', '🇿🇦 ZA'), mk('ph', '🇵🇭 PH'), mk('de', '🇩🇪 DE')],
      [mk('eu', '🇪🇺 Europe (€)'), mk('au', '🇦🇺 AU'), mk('br', '🇧🇷 BR'), mk('fr', '🇫🇷 FR')],
      [{ text: '🌍 Any country (clear selection)', callback_data: 'scoutcountry:any' }],
      [{ text: `✅ Done — start search${sel.size ? ` (${sel.size} picked)` : ''}`, callback_data: 'scoutdone' }],
      [{ text: '✍️ More countries — type /country NG US GH', callback_data: 'countryhint' }]
    ]
  }

  // ── ANTI-BLOCK fetch: rotating UAs, one retry with backoff, and explicit
  // detection of 403/429/503 + captcha/challenge pages. Used for every
  // storefront, catalog and social check so a block is SEEN and retried,
  // not silently mistaken for a dead lead.
  const ROTATING_UAS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) Gecko/20100101 Firefox/126.0',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1',
  ]
  const BLOCK_PATTERNS = /just a moment|attention required|challenge-platform|cf-browser-verification|captcha|access denied|unusual traffic|rate limit|too many requests/i
  async function blockAwareFetch(url, opts = {}) {
    const timeout = opts.timeout || 6000
    const out = { ok: false, status: 0, blocked: false, html: '', json: null, finalUrl: url }
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const ua = ROTATING_UAS[(attempt + Math.floor(Math.random() * ROTATING_UAS.length)) % ROTATING_UAS.length]
        const r = await fetch(url, {
          redirect: 'follow', signal: AbortSignal.timeout(timeout),
          headers: { 'User-Agent': ua, 'Accept': 'text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8', 'Accept-Language': 'en-US,en;q=0.9' }
        })
        out.status = r.status
        out.finalUrl = r.url || url
        if ([429, 503].includes(r.status)) {
          // Rate-limited by the origin — retry after backoff.
          out.blocked = true
        } else if ([200, 401, 403].includes(r.status)) {
          // 200 = live page; 401/403 = often a Shopify/Wix password page or a
          // bot-protected site that is STILL a real business (the original
          // pipeline treated these as valid leads and that must not regress).
          // But a 403 carrying a captcha/challenge body IS a block — retry.
          const body = await r.text()
          if (BLOCK_PATTERNS.test(body.slice(0, 4000))) {
            out.blocked = true
          } else {
            out.ok = true
            out.html = body
            if (opts.json) { try { out.json = JSON.parse(body) } catch {} }
          }
        } else if (r.ok) {
          // other 2xx
          const body = await r.text()
          out.ok = true
          out.html = body
          if (opts.json) { try { out.json = JSON.parse(body) } catch {} }
        }
        if (out.ok || out.status === 404 || out.status === 410) break
      } catch (e) {
        out.blocked = true   // timeout / network error — retryable, not proof of dead
      }
      if (attempt === 0) await sleep(1200 + Math.floor(Math.random() * 900))
    }
    return out
  }

  // ── WAKE WATCH — users with unfinished work that ANY later input (or an
  // external keep-alive ping) can resume. Members are user ids; the chat id
  // lives in wake:chat:{uid} so pings never need a Telegram body.
  async function watchUser(userId, chatId) {
    try {
      await redis('SADD', 'wake:watch', String(userId))
      await redis('SET', `wake:chat:${userId}`, String(chatId), 'EX', '86400')
    } catch {}
  }
  async function unwatchUser(userId) {
    try {
      await redis('SREM', 'wake:watch', String(userId))
      await redis('DEL', `wake:chat:${userId}`)
    } catch {}
  }

  // Shared "resume whatever is in progress" dispatcher — used by normal user
  // pings AND by the keep-alive ping. Returns falsy when nothing to do.
  async function resumeQueuedWork(chatId, userId, userQueue) {
    if (userQueue.deepQ && userQueue.deepQ.started && userQueue.deepIdx < userQueue.deepQ.urls.length) {
      return await runDeepSearchBatch(chatId, userId, userQueue)
    }
    if (userQueue.aiHunt && !userQueue.aiHunt.done) {
      return await runAiHuntBatch(chatId, userId, userQueue)
    }
    if (!userQueue.done && (userQueue.pending.length > 0 || (userQueue.searchCtx && !userQueue.searchCtx.exhausted))) {
      return await runBatch(chatId, userId, userQueue)
    }
    return false
  }

  // ── AUTO-CONTINUE: keep hunting without the user sending anything. When a
  // run hits its 40s budget with work still pending, we POST to our own
  // webhook with an auto_wake marker; the next invocation resumes the saved
  // queue exactly where this one stopped. Bounded by wake:runs (15 rounds
  // ≈ 12+ minutes) so it can never loop forever.
  async function scheduleAutoWake(chatId, userId, reason) {
    try {
      const { result: runs } = await redis('GET', `wake:runs:${userId}`)
      const n = parseInt(runs || '0', 10) || 0
      if (n >= 40) { await watchUser(userId, chatId); return false }
      await redis('SET', `wake:runs:${userId}`, String(n + 1), 'EX', 1800)
      const proto = String(req.headers['x-forwarded-proto'] || 'https').split(',')[0].trim()
      const host = req.headers['x-forwarded-host'] || req.headers.host || ''
      const path = String(req.url || '/api/scraper_bot.js').split('?')[0]
      const selfUrl = process.env.SCRAPER_SELF_URL || (host ? `${proto}://${host}${path}` : '')
      if (!selfUrl) { await watchUser(userId, chatId); return false }
      // AWAIT the self-call before this invocation responds — Vercel freezes
      // fire-and-forget fetches the moment the response is sent, which is why
      // auto-continue silently died and you had to type to continue. v11:
      // retry up to 3× with backoff (one flaky fetch used to silently kill
      // the whole loop), and ALWAYS arm the wake:watch list — so even if
      // every self-call fails, an external pinger (SETUP.md) or ANY later
      // message/callback can still resume the run.
      for (let attempt = 0; attempt < 3; attempt++) {
        try {
          await fetch(selfUrl, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'x-bot-wake': '1' },
            body: JSON.stringify({ auto_wake: true, chat_id: chatId, user_id: userId, reason, ts: Date.now() }),
            signal: AbortSignal.timeout(9000)
          })
          await watchUser(userId, chatId)
          return true
        } catch {
          if (attempt < 2) await sleep(1500 * (attempt + 1))
        }
      }
      await watchUser(userId, chatId)
      return false
    } catch { return false }
  }

  const LEAD_STATUSES = ['new', 'contacted', 'replied', 'interested', 'not_interested', 'do_not_contact', 'client']

  let body = req.body
  if (typeof body === 'string') { try { body = JSON.parse(body) } catch { return res.status(200).send('OK') } }

  // ── KEEP-ALIVE PING (cron-job.org / UptimeRobot / your own cron) ──
  // Resumes one armed, unfinished scout / AI hunt / deep search per hit —
  // the "something that sends the message itself" fallback for when Vercel
  // freezes or drops the bot's own self-webhook. Does nothing (replies OK)
  // when no run is armed.
  if (isWakePing) {
    try {
      const { result: watchIds } = await redis('SMEMBERS', 'wake:watch')
      for (const uid of (watchIds || [])) {
        const q = await getUserQueue(String(uid))
        const pingChat = await redis('GET', `wake:chat:${uid}`)
        if (!pingChat) { await unwatchUser(uid); continue }
        const resumed = await resumeQueuedWork(pingChat, String(uid), q)
        if (resumed) return   // the resumed runner already sent the response
      }
    } catch (e) { console.error('keep-alive ping error:', e.message) }
    return res.status(200).send('OK')
  }
  if (!body) return res.status(200).send('OK')

  // ── AUTO-WAKE ENTRY: a continuation ping we scheduled ourselves. It arrives
  // as a bare JSON body (not a Telegram update), so we synthesize a /continue
  // message from the saved chat/user ids and let the normal resume logic run.
  // The 2s delay lets the previous invocation release its per-user lock.
  const isAutoWake = !!(body.auto_wake && body.user_id && body.chat_id)
  if (isAutoWake) {
    await sleep(2000)
    body = {
      message: {
        chat: { id: body.chat_id },
        from: { id: body.user_id, is_bot: false, first_name: 'Auto-continue' },
        text: '/continue'
      }
    }
  }

  async function answerCallback(callbackQueryId) {
    try {
      await fetch(`https://api.telegram.org/bot${BOT_TOKEN}/answerCallbackQuery`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ callback_query_id: callbackQueryId })
      })
    } catch (e) { console.error('answerCallback error:', e.message) }
  }

  async function send(chatId, text) {
    try {
      const r = await fetch(`https://api.telegram.org/bot${BOT_TOKEN}/sendMessage`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chat_id: chatId, text: text })
      })
      const d = await r.json()
      if (!d.ok) console.error('Telegram send failed:', d.description)
    } catch (e) { console.error('Send error:', e.message) }
  }

  function sendKeyboard(chatId, text, keyboard) {
    return fetch(`https://api.telegram.org/bot${BOT_TOKEN}/sendMessage`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chat_id: chatId, text: text, reply_markup: { inline_keyboard: keyboard } })
    }).catch(e => console.error('Keyboard error:', e.message))
  }

  async function getFileContent(fileId) {
    try {
      const r  = await fetch(`https://api.telegram.org/bot${BOT_TOKEN}/getFile?file_id=${fileId}`)
      const d  = await r.json()
      const fr = await fetch(`https://api.telegram.org/file/bot${BOT_TOKEN}/${d.result.file_path}`)
      return await fr.text()
    } catch { return '' }
  }

  // ── Redis ──
  async function triggerGithubWorkflow() {
    if (!GITHUB_DISPATCH_TOKEN || !GITHUB_OWNER || !GITHUB_REPO) {
      console.log('GitHub dispatch not configured — skipping, cron will catch it')
      return false
    }
    try {
      const r = await fetch(
        `https://api.github.com/repos/${GITHUB_OWNER}/${GITHUB_REPO}/actions/workflows/${GITHUB_WORKFLOW_FILE}/dispatches`,
        {
          method: 'POST',
          headers: {
            Authorization: `Bearer ${GITHUB_DISPATCH_TOKEN}`,
            Accept: 'application/vnd.github+json',
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ ref: 'main' })
        }
      )
      if (r.status === 204) return true
      console.error('GitHub dispatch failed:', r.status, await r.text())
      return false
    } catch (e) {
      console.error('GitHub dispatch error:', e.message)
      return false
    }
  }

  async function redis(...args) {
    try {
      const r = await fetch(REDIS_URL, {
        method: 'POST',
        headers: { Authorization: `Bearer ${REDIS_TOKEN}`, 'Content-Type': 'application/json' },
        body: JSON.stringify(args)
      })
      const d = await r.json()
      if (d.error) { console.error('Redis error:', d.error); return { ok: false, result: null } }
      return { ok: true, result: d.result }
    } catch (e) {
      console.error('Redis unreachable:', e.message)
      return { ok: false, result: null }
    }
  }

  async function getSeenBatch(keys) {
    if (!keys.length) return {}
    const { result: vals } = await redis('HMGET', 'seen', ...keys)
    const out = {}
    if (vals) keys.forEach((k, i) => { if (vals[i]) out[k] = JSON.parse(vals[i]) })
    return out
  }

  async function markSeenBatch(entries) {
    if (!entries.length) return
    const flat = entries.flatMap(([k, v]) => [k, JSON.stringify(v)])
    await redis('HSET', 'seen', ...flat)
  }

  async function getUserQueue(userId) {
    const { result: v } = await redis('GET', `queue:${userId}`)
    return v ? JSON.parse(v) : { pending: [], results: [], awaitingMessages: false, messages: [], awaitingCustomQuery: false, awaitingReviewCap: false, awaitingCompanyList: false, pendingFindJob: null, answeringGift: null, giftDraft: null, awaitingStartText: false, awaitingBroadcast: false }
  }

  async function saveUserQueue(userId, queue) {
    await redis('SET', `queue:${userId}`, JSON.stringify(queue))
  }

  // True while the user is mid-answer in ANY user-facing flow. Admin-edit
  // flags (payment contact/price, trial size, start text, broadcast, gift
  // draft) are deliberately NOT listed — they're guarded separately, below.
  // Without this, a stuck admin-edit flag silently swallows every plain
  // message the user sends afterwards (e.g. "20" meant for /scout getting
  // interpreted as a payment contact).
  function activeFlowFlags(q) {
    return !!(q && (q.awaitingReviewCap || q.awaitingCompanyList || q.awaitingMessages ||
      q.awaitingCustomQuery || q.awaitingLeadCount || q.awaitingLockedFilter ||
      q.awaitingScoutAgeGate ||
      q.awaitingCustomDate || q.awaitingSocialFilter || q.awaitingScoutCountry || q.awaitingHuntUrl || q.wizard || q.answeringGift))
  }

  async function saveFilteredOut(userId, list) {
    // Merge with what's already stored — a hunt drops leads across several
    // batches/messages, replacing the list each time would lose earlier drops.
    const prev = await getFilteredOut(userId)
    const merged = [...prev, ...list].slice(-200)
    await redis('SET', `filtered:${userId}`, JSON.stringify(merged))
  }

  async function getFilteredOut(userId) {
    const { result } = await redis('GET', `filtered:${userId}`)
    return result ? JSON.parse(result) : []
  }

  async function acquireLock(userId) {
    const { ok, result } = await redis('SET', `lock:${userId}`, '1', 'NX', 'EX', '25')
    if (!ok) return true
    return result === 'OK'
  }

  async function releaseLock(userId) {
    await redis('DEL', `lock:${userId}`)
  }

  // ══════════════════════════════════════════════
  //  ACCESS TIERS — owner / paid pass / bring-your-own-cookies
  //  Session-heavy commands (/findco, /find, /scout, /fresh...) run on a
  //  logged-in Google session. A stranger can use them two ways:
  //    paid  — a pass bought from the owner (shared session, shared budget)
  //    byoc  — they uploaded their own google.com cookies (their session,
  //            their own rate budget — the owner's is never touched)
  // ══════════════════════════════════════════════
  let PASS_DAYS = parseInt(process.env.ACCESS_PASS_DAYS || '30')
  let ACCESS_PRICE = process.env.ACCESS_PRICE_TEXT || '$1'
  let PAY_CONTACT = process.env.PAY_CONTACT || ''     // e.g. "@zammynn" or a full payment link
  let PAYMENT_LINK = process.env.PAYMENT_LINK || ''   // legacy raw-URL env var, still honoured
  const OWNER_SESSION_CMDS = ['/find', '/findco', '/scout', '/fresh', '/freshoff', '/scoutlist', '/autopitch', '/fb']
  // Of those, only these three are bounded, one-shot searches a free credit can safely
  // cover — /fresh turns on INDEFINITE background monitoring (not a search that finishes),
  // /freshoff/scoutlist/autopitch stay paid/owner-only too.
  const FREE_TIER_CMDS = ['/find', '/findco', '/scout']

  // "@name" -> a clickable t.me link; a full URL is used as-is.
  function payUrlFrom(contact) {
    const c = (contact || '').trim()
    if (!c) return ''
    return /^https?:\/\//i.test(c) ? c : 'https://t.me/' + c.replace(/^@/, '')
  }

  // Pay contact/price/pass-length are owner-editable from inside the bot (🧰 Tools →
  // 👥 Access requests) — stored in Redis so no Vercel redeploy is ever needed.
  // The env vars above are only the very-first-run default.
  // ON by default now — set AUTO_TRIAL=false in Vercel to switch the free trial off.
  let AUTO_TRIAL = process.env.AUTO_TRIAL !== 'false'
  let START_TEXT = ''   // custom /start message (owner-editable via /admin)
  let TRIAL_SIZE = parseInt(process.env.AUTO_TRIAL_SIZE || '2') || 2   // free searches per new account
  const FREE_RESULT_CAP = parseInt(process.env.FREE_RESULT_CAP || '10') || 10   // max results per free (one-time) search
  const DAILY_RESULT_CAP = parseInt(process.env.DAILY_RESULT_CAP || '5') || 5   // max results for the ongoing once-a-day free search
  const RESULTS_ARE_YOURS_LINE =
    `🔥 These are pulled live, right now, just for you — nobody else gets your run, and tomorrow's pull is a whole new batch.`
  // UTC calendar date, e.g. "2026-10-15" — the daily free search resets at midnight UTC,
  // not the person's local time.
  function todayKey() {
    return new Date().toISOString().slice(0, 10)
  }

  // A free-tier user picking "50" would just get silently capped anyway — showing
  // the real number up front is more honest than offering choices that don't apply.
  function countButtons(tier) {
    if (tier === 'daily') return [[B(`🎁 Free search (${DAILY_RESULT_CAP})`, `wiz:count:${DAILY_RESULT_CAP}`)]]
    if (tier === 'onetime') return [[B(`🎁 Free search (${FREE_RESULT_CAP})`, `wiz:count:${FREE_RESULT_CAP}`)]]
    return [[B('10', 'wiz:count:10'), B('20', 'wiz:count:20'), B('50', 'wiz:count:50')]]
  }
  async function loadPayConfig() {
    const [{ result: c }, { result: p }, { result: d }, { result: at }, { result: ts }, { result: stx }] = await Promise.all([
      redis('GET', 'config:pay_contact'),
      redis('GET', 'config:pay_price'),
      redis('GET', 'config:pay_days'),
      redis('GET', 'config:auto_trial'),
      redis('GET', 'config:trial_size'),
      redis('GET', 'config:start_text')
    ])
    if (c) PAY_CONTACT = c
    if (p) ACCESS_PRICE = p
    if (d && parseInt(d) > 0) PASS_DAYS = parseInt(d)
    if (at !== null && at !== undefined) AUTO_TRIAL = at === 'true'
    if (ts && parseInt(ts) > 0) TRIAL_SIZE = parseInt(ts)
    if (stx) START_TEXT = stx
    if (PAY_CONTACT) PAYMENT_LINK = payUrlFrom(PAY_CONTACT)
  }
  await loadPayConfig()

  // Every pay:request is logged here so the owner can review it anytime from
  // 👥 Access requests, instead of relying only on catching the DM ping live.
  async function addPendingRequest(uid, who) {
    await redis('HSET', 'access:pending', uid, JSON.stringify({ who: who || '', ts: Date.now() }))
  }
  async function removePendingRequest(uid) {
    await redis('HDEL', 'access:pending', uid)
  }
  async function listPendingRequests() {
    const { result } = await redis('HGETALL', 'access:pending')
    const out = []
    if (Array.isArray(result)) {
      for (let i = 0; i < result.length; i += 2) {
        try { out.push({ id: result[i], ...JSON.parse(result[i + 1]) }) } catch {}
      }
    }
    return out.sort((a, b) => (b.ts || 0) - (a.ts || 0))
  }
  async function listGrantedPasses() {
    const { result: ids } = await redis('SMEMBERS', 'access:granted:ids')
    if (!ids || !ids.length) return []
    const out = []
    for (const gid of ids) {
      const info = await passInfo(gid)
      const { result: metaRaw } = await redis('GET', `access:meta:${gid}`)
      let who = ''
      if (metaRaw) { try { who = JSON.parse(metaRaw).who || '' } catch {} }
      out.push({ id: gid, who, ...info })
    }
    return out.sort((a, b) => b.expires - a.expires)
  }

  async function passInfo(userId) {
    const { result } = await redis('GET', `pass:${userId}`)
    if (!result) return { valid: false, expires: 0 }
    const exp = parseInt(result) || 0
    return { valid: exp > Date.now(), expires: exp }
  }

  async function cookieInfo(userId) {
    const { result } = await redis('GET', `cookies:${userId}:meta`)
    if (!result) return { present: false, fresh: false, expires: 0 }
    try {
      const m = JSON.parse(result)
      const exp = parseInt(m.expires) || 0
      return { present: true, fresh: exp > Date.now() / 1000 + 86400, expires: exp }
    } catch { return { present: false, fresh: false, expires: 0 } }
  }

  async function oneTimeInfo(userId) {
    const { result } = await redis('GET', `onetime:${userId}`)
    return { remaining: parseInt(result) || 0 }
  }

  async function tierOf(userId) {
    if (isOwner) return 'owner'
    if ((await passInfo(userId)).valid) return 'paid'
    if ((await oneTimeInfo(userId)).remaining > 0) return 'onetime'
    // Once someone's used up their lifetime trial, they graduate to one free
    // /find or /findco a day (capped at DAILY_RESULT_CAP) for as long as the
    // owner keeps the free program (AUTO_TRIAL) switched on.
    if (AUTO_TRIAL) {
      const { result: everUsed } = await redis('GET', `trial:used:${userId}`)
      if (everUsed) {
        const { result: usedToday } = await redis('GET', `daily:used:${userId}:${todayKey()}`)
        if (!usedToday) return 'daily'
      }
    }
    if ((await cookieInfo(userId)).fresh) return 'byoc'
    return 'none'
  }

  async function grantPass(userId, days = PASS_DAYS, who = '') {
    await redis('SET', `pass:${userId}`, String(Date.now() + days * 86400000))
    await redis('SADD', 'access:granted:ids', userId)
    if (who) await redis('SET', `access:meta:${userId}`, JSON.stringify({ who }))
    await removePendingRequest(userId)
  }

  // A "once in a lifetime" search — exactly one /find or /findco run on the
  // shared session, spent the moment the job actually gets queued (not merely
  // when they start the command), so an abandoned flow never burns the credit.
  async function grantOneTime(userId, count = 1, who = '') {
    const { result } = await redis('INCRBY', `onetime:${userId}`, String(count))
    await redis('SADD', 'access:onetime:ids', userId)
    if (who) await redis('SET', `access:meta:${userId}`, JSON.stringify({ who }))
    await removePendingRequest(userId)
    return parseInt(result) || count
  }

  // ══════════════════════════════════════════════
  //  GIFT SYSTEM — owner-created gifts of searches or time-passes.
  //  A gift = a prize (N searches with a result cap, OR a days-pass)
  //  + an optional personal message + one of three distribution modes:
  //    everyone — every user can claim it once (optional max-claims cap)
  //    first    — exactly one winner: whoever taps Claim first
  //    quiz     — the gift shows a question; first correct answer wins
  //               (owner can also review attempts and award by hand)
  //  Winners are granted one-time credits (with a per-user result-cap
  //  override stored in giftcap:<uid>) or a pass, and get the gift
  //  message delivered by DM.
  // ══════════════════════════════════════════════
  async function resultCapFor(uid, base) {
    // A gift can raise a user's per-search result cap; it never lowers it.
    const { result } = await redis('GET', `giftcap:${uid}`)
    const g = parseInt(result) || 0
    return Math.max(base, g)
  }
  async function giftIds() {
    const { result } = await redis('ZRANGE', 'gifts:index', 0, -1)
    return result || []
  }
  async function getGift(id) {
    const { result } = await redis('GET', `gift:${id}`)
    if (!result) return null
    try { return JSON.parse(result) } catch { return null }
  }
  async function saveGift(g) {
    await redis('SET', `gift:${g.id}`, JSON.stringify(g))
    await redis('ZADD', 'gifts:index', String(g.created || Date.now()), g.id)
  }
  // Claims and quiz answers for the same gift must be serialized across Vercel
  // invocations; otherwise two simultaneous reads can overwrite the winner.
  async function withGiftLock(giftId, fn) {
    const key = `lock:gift:${giftId}`
    let acquired = false
    for (let i = 0; i < 8; i++) {
      const { ok, result } = await redis('SET', key, '1', 'NX', 'EX', '20')
      if (ok && result === 'OK') { acquired = true; break }
      await new Promise(r => setTimeout(r, 120))
    }
    if (!acquired) return false
    try { await fn(); return true } finally { await redis('DEL', key) }
  }
  function giftDismissed(g, uid) {
    return (g.dismissed || []).includes(String(uid))
  }
  function normAnswer(s) {
    return String(s || '').toLowerCase().replace(/[^\w\s]/g, ' ').replace(/\s+/g, ' ').trim()
  }
  function giftPrizeText(g) {
    if (g.kind === 'pass') return `${g.days || 30} days of full access`
    const n = g.searches || 1
    return `${n} search${n === 1 ? '' : 'es'} (up to ${g.cap || FREE_RESULT_CAP} results each)`
  }
  async function awardGiftTo(g, uid) {
    if (g.kind === 'pass') {
      await grantPass(uid, g.days || 30, '')
    } else {
      await redis('INCRBY', `onetime:${uid}`, String(g.searches || 1))
      await redis('SADD', 'access:onetime:ids', uid)
      const want = parseInt(g.cap) || 0
      if (want > FREE_RESULT_CAP) {
        const { result: cur } = await redis('GET', `giftcap:${uid}`)
        if ((parseInt(cur) || 0) < want) await redis('SET', `giftcap:${uid}`, String(want))
      }
    }
  }
  async function deliverGift(uid, g, extra) {
    await send(uid,
      `🎁 You won a gift!\n\n🎟️ ${giftPrizeText(g)}` +
      (g.message ? `\n\n💌 Message from the owner:\n${g.message}` : '') +
      (extra ? `\n\n${extra}` : '') +
      `\n\nSend /access anytime to check your status.`)
  }
  async function notifyOwnerGiftLine(g, uid, what) {
    if (!ADMIN_ID) return
    await tgCall('sendMessage', { chat_id: ADMIN_ID,
      text: `🎁 Gift "${(g.label || g.id).slice(0, 40)}" — ${what} — user ${uid}.` })
  }
  async function openGiftList() {
    const ids = await giftIds()
    const out = []
    for (const id of ids.slice(-30)) {
      const g = await getGift(id)
      if (g && g.status === 'open') out.push(g)
    }
    return out.reverse()
  }
  function giftInviteText(g) {
    return `🎁 New gift for you!\n\n🎟️ ${giftPrizeText(g)}` +
      (g.message ? `\n\n💌 ${g.message}` : '') +
      (g.mode === 'quiz' ? `\n\n❓ ${g.question}\n\nTap Answer, then send your answer as a normal message.` :
        g.mode === 'first' ? `\n\n⚡ First person to claim wins.` : `\n\nTap Claim to receive yours.`)
  }
  function giftInviteKeyboard(g) {
    return [[
      B(g.mode === 'quiz' ? '✏️ Answer' : '🎁 Claim', g.mode === 'quiz' ? `giftans:${g.id}` : `giftclaim:${g.id}`),
      B('🚫 Decline', `giftdecline:${g.id}`)
    ]]
  }
  async function publishGiftToAll(g) {
    const { result: ids } = await redis('SMEMBERS', 'bot:users')
    let delivered = 0, failed = 0
    const recipients = ids || []
    // Small parallel batches stay below Telegram's broadcast rate while avoiding
    // one long serial request chain inside a single Vercel invocation.
    for (let i = 0; i < recipients.length; i += 20) {
      const responses = await Promise.all(recipients.slice(i, i + 20).map(uid => tgCall('sendMessage', {
        chat_id: uid, text: giftInviteText(g),
        reply_markup: { inline_keyboard: giftInviteKeyboard(g) }
      })))
      for (const r of responses) { if (r?.ok) delivered++; else failed++ }
      if (i + 20 < recipients.length) await new Promise(resolve => setTimeout(resolve, 800))
    }
    return { delivered, failed }
  }
  function giftUnavailableText(g) {
    if (!g) return 'That gift could not be found. Open /gift to see the current gifts.'
    if ((g.winners || []).length) return 'This gift already has a winner.'
    return 'This gift was closed by the owner. No winner was recorded.'
  }
  async function claimGift(chatId, uid, giftId) {
    const ran = await withGiftLock(giftId, async () => {
      const g = await getGift(giftId)
      if (!g || g.status !== 'open') { await send(chatId, giftUnavailableText(g)); return }
      if (g.mode === 'quiz') { await send(chatId, `This is a quiz gift — tap Answer and send your answer.`); return }
      if ((g.winners || []).some(w => String(w.uid) === String(uid))) { await send(chatId, `You already claimed this one 🎁`); return }
      if (g.mode === 'first' && (g.winners || []).length >= 1) { await send(chatId, `Someone already grabbed this one — check the other open gifts!`); return }
      if (g.mode === 'everyone' && g.maxClaims > 0 && (g.winners || []).length >= g.maxClaims) { await send(chatId, `This gift is all claimed out — check back for the next one!`); return }
      g.winners = g.winners || []
      g.winners.push({ uid, ts: Date.now() })
      if (g.mode === 'first') g.status = 'closed'
      await saveGift(g)
      await awardGiftTo(g, uid)
      await deliverGift(uid, g)
      await notifyOwnerGiftLine(g, uid, 'claimed')
      await send(chatId, `🎁 Gift claimed — your prize has been added to your account.`)
    })
    if (!ran) await send(chatId, 'That gift is busy with another response. Please tap the button again in a moment.')
  }
  async function answerGift(chatId, uid, giftId, text) {
    const ran = await withGiftLock(giftId, async () => {
      const g = await getGift(giftId)
      if (!g || g.status !== 'open') { await send(chatId, giftUnavailableText(g)); return }
      if (g.mode !== 'quiz') { await send(chatId, 'This gift needs Claim rather than an answer.'); return }
      if ((g.winners || []).length >= 1) { await send(chatId, `Someone already won this one!`); return }
      g.attempts = g.attempts || {}
      g.attempts[String(uid)] = text.slice(0, 200)
      if (normAnswer(text) === normAnswer(g.answer)) {
        g.winners = [{ uid, ts: Date.now() }]
        g.status = 'closed'
        await saveGift(g)
        await awardGiftTo(g, uid)
        await deliverGift(uid, g)
        await notifyOwnerGiftLine(g, uid, 'WON (correct answer)')
        await send(chatId, `🎉 Correct! You won — your prize has been added to your account.`)
      } else {
        // Wrong attempts never close the gift or create a winner.
        await saveGift(g)
        await send(chatId, `❌ Not quite — tap Answer on the gift and try again. The gift is still open.`)
      }
    })
    if (!ran) {
      const q = await getUserQueue(uid)
      q.answeringGift = giftId
      await saveUserQueue(uid, q)
      await send(chatId, 'Another answer is being checked. Please send yours again in a moment.')
    }
  }

  // ── User tracking (stats) ──
  async function trackUser(uid) {
    if (!uid) return
    await redis('SADD', 'bot:users', uid)
    const dk = `bot:active:${todayKey()}`
    await redis('SADD', dk, uid)
    await redis('EXPIRE', dk, '172800')
  }

  // Is this uploaded file a cookie export (Cookie-Editor or Playwright)?
  function sniffCookies(text) {
    try {
      const arr = JSON.parse(text)
      if (!Array.isArray(arr) || !arr.length) return null
      if (!arr.every(c => c && typeof c === 'object' && 'name' in c && 'value' in c && 'domain' in c)) return null
      const domains = arr.map(c => String(c.domain || '').toLowerCase())
      if (domains.some(d => d.includes('google.'))) return { kind: 'google' }
      return null
    } catch { return null }
  }

  function cookieExpiry(arr) {
    let exp = 0
    for (const c of arr) {
      const e = parseFloat(c.expirationDate || c.expires || 0)
      if (e > exp) exp = e
    }
    return exp
  }

  async function sendAccessScreen(chatId, userId) {
    const pass = await passInfo(userId)
    const ot = await oneTimeInfo(userId)
    const ck = await cookieInfo(userId)
    let status = `No access yet${AUTO_TRIAL ? ' — try /find or /findco to start your free trial' : ''}.`
    if (pass.valid) {
      status = `Paid pass active until ${new Date(pass.expires).toISOString().slice(0, 10)}.`
    } else if (ot.remaining > 0) {
      status = `🎟️ ${ot.remaining} free search${ot.remaining === 1 ? '' : 'es'} left (covers /find, /findco or /scout, max ${FREE_RESULT_CAP} results each).`
    } else if (AUTO_TRIAL) {
      const { result: everUsed } = await redis('GET', `trial:used:${userId}`)
      if (everUsed) {
        const { result: usedToday } = await redis('GET', `daily:used:${userId}:${todayKey()}`)
        status = usedToday
          ? `⏳ Today's free search is used — resets at midnight UTC.`
          : `🎁 Your free daily search is ready — /find, /findco or /scout, max ${DAILY_RESULT_CAP} results.`
      }
    }
    if (status.startsWith('No access') && ck.present) {
      status = ck.fresh
        ? `Your own connection is active (refreshes until ${new Date(ck.expires * 1000).toISOString().slice(0, 10)}).`
        : 'Your connection has expired — re-send your session file to refresh.'
    }
    const kb = []
    if (PAYMENT_LINK) kb.push([B(`💳 Go unlimited — ${PASS_DAYS} days (${ACCESS_PRICE})`, 'pay:request')])
    kb.push([B('🔌 Connect my own account (free)', 'pay:byoc')])
    kb.push([B('🏠 Main menu', 'menu:main')])
    await tgCall('sendMessage', {
      chat_id: chatId, parse_mode: 'HTML',
      text:
        `<b>💎 This feature is part of the full version</b>\n\n` +
        (AUTO_TRIAL ? `🎁 Free plan: your first ${TRIAL_SIZE} searches are on us (up to ${FREE_RESULT_CAP} fresh results each) — ` +
                      `no card and no request needed, just run /find, /findco or /scout. After that you get one free ` +
                      `search every day (up to ${DAILY_RESULT_CAP} results), forever. ${RESULTS_ARE_YOURS_LINE}\n\n` : '') +
        `To unlock everything:\n` +
        `1️⃣ ${PASS_DAYS}-day all-access pass — ${ACCESS_PRICE}, every feature, no result caps\n` +
        `2️⃣ Ask the owner for extra one-time searches\n` +
        `3️⃣ Connect your own account (free) and search on your own private connection\n\n` +
        `Searches run one at a time so every result stays accurate — if there's a line, ` +
        `I'll hold your spot and message you the moment yours starts.\n\n` +
        `<b>Your status:</b> ${status}`,
      reply_markup: { inline_keyboard: kb }
    })
  }

  // cmdBase lets a one-time credit cover exactly what it's meant to (/find,
  // /findco) without also unlocking /scout, /fresh, etc. for free.
  async function gateOwnerSession(chatId, userId, cmdBase, who) {
    if (isOwner) return true
    const tier = await tierOf(userId)
    if (tier === 'paid' || tier === 'byoc') return true
    // The lifetime trial and the once-a-day follow-on both only ever cover /find and
    // /findco — never /scout, /fresh (which turns on INDEFINITE background monitoring,
    // not a bounded search), /freshoff, /scoutlist or /autopitch. Those stay paid/owner-only.
    if ((tier === 'onetime' || tier === 'daily') && FREE_TIER_CMDS.includes(cmdBase)) return true
    if (tier === 'none' && AUTO_TRIAL && FREE_TIER_CMDS.includes(cmdBase)) {
      // One free search per Telegram account, ever — trial:used is permanent, so
      // flipping auto-trial off/on or even revoking someone never hands out a second.
      const { result: used } = await redis('GET', `trial:used:${userId}`)
      if (!used) {
        await grantOneTime(userId, TRIAL_SIZE, who || '')
        await redis('SET', `trial:used:${userId}`, '1')
        await send(chatId, `🎁 You've got ${TRIAL_SIZE} free search${TRIAL_SIZE === 1 ? '' : 'es'} on the house — go ahead, ` +
          `each covers one /find, /findco or /scout run (max ${FREE_RESULT_CAP} results). After that you'll get one free ` +
          `search a day instead (max ${DAILY_RESULT_CAP} results), or get a pass for unlimited. ${RESULTS_ARE_YOURS_LINE}`)
        return true
      }
      // Already had the lifetime trial — are they just between daily uses?
      const { result: usedToday } = await redis('GET', `daily:used:${userId}:${todayKey()}`)
      if (usedToday) {
        await send(chatId,
          `⏳ You've already used today's free search (${DAILY_RESULT_CAP} results, /find, /findco or /scout). ` +
          `One free shot per account per day — resets at midnight UTC. Grab a pass for unlimited any time: /access`)
        return false
      }
    }
    await sendAccessScreen(chatId, userId)
    return false
  }

  // One shared Google session -> one job at a time. This both stops a person
  // flooding the queue with several requests and gives everyone a straight
  // answer: their place in line, and a ping the moment their turn comes.
  // Spends one unit of free access at the exact moment a search actually runs —
  // not just when the command starts — so an abandoned flow never burns a credit.
  // Shared by every FREE_TIER_CMDS entry: /find and /findco spend it right before
  // queueing (queueJob below); /scout, which never touches the job queue at all,
  // spends it right before its own search actually executes.
  async function spendFreeCredit(chatId, tier, userId) {
    if (tier === 'onetime') {
      const { result } = await redis('DECRBY', `onetime:${userId}`, '1')
      if ((parseInt(result) || 0) < 0) {
        await redis('SET', `onetime:${userId}`, '0')
        await send(chatId, `Your one-time search credit has already been used. Send /access to see other ways in.`)
        return false
      }
      return true
    }
    if (tier === 'daily') {
      // Atomic claim via SET...NX: two near-simultaneous taps can't both slip
      // through and double-spend the same day's single free use.
      const { result: claimed } = await redis('SET', `daily:used:${userId}:${todayKey()}`, '1', 'NX', 'EX', '172800')
      if (claimed !== 'OK') {
        await send(chatId, `Your free daily search was just used — come back tomorrow, or grab a pass: /access`)
        return false
      }
      return true
    }
    return true   // owner / paid / byoc -> nothing to spend
  }

  async function queueJob(chatId, userId, payload, description) {
    const ownerRunning = !ADMIN_ID || userId === ADMIN_ID
    let tier = null
    if (!ownerRunning) {
      // Self-healing inflight check. The marker is JSON {job, ts} with a 2h TTL;
      // anything older than 90 minutes (jobs are hard-capped at 30 min) is a
      // leftover from a crashed/interrupted run and gets reclaimed instead of
      // locking the user out forever. Legacy bare-job-id markers (written
      // before timestamps existed) are reclaimed once their job has left the
      // queue — if it's not queued anymore, it's not coming back.
      const { result: existing } = await redis('GET', `inflight:${userId}`)
      if (existing) {
        let stale = false
        try {
          const rec = JSON.parse(existing)
          stale = !rec.ts || (Date.now() - rec.ts) > 90 * 60 * 1000
        } catch {
          const { result: queued } = await redis('LRANGE', 'jobs:find', 0, -1)
          stale = !(queued || []).some(j => String(j).includes(existing))
        }
        if (!stale) {
          await send(chatId,
            `⏳ You already have a request queued or running — I'll message you the moment it starts, ` +
            `and again when it's done. Send another after that; one at a time keeps the queue moving for everyone.`)
          return false
        }
        await redis('DEL', `inflight:${userId}`)   // reclaim the stale marker
      }
      tier = await tierOf(userId)
      if (!(await spendFreeCredit(chatId, tier, userId))) return false
    }
    if (!payload.job_id) payload.job_id = `job-${Date.now()}`
    if (!ownerRunning) {
      // user_id rides on EVERY non-owner job (not just BYOC) so the daemon can
      // clear this person's inflight marker in its finally block the moment the
      // job ends. Before this, paid/trial/daily jobs ran without user_id, the
      // marker was never cleared, and those users were locked out permanently
      // with "already have a request queued or running". Only BYOC users also
      // get byoc:true (the daemon uses THEIR cookies and THEIR hourly budget).
      payload.user_id = userId
      if (tier === 'byoc') payload.byoc = true
    }
    await redis('RPUSH', 'jobs:find', JSON.stringify(payload))
    // Facebook jobs: drop this user's OLDER fb jobs from BOTH queues so a stale
    // deferred job can never wake up later and re-trigger the "queued for your
    // PC" message storm - every new scan starts from a single clean job.
    if (payload.type === 'fbscrape') {
      for (const qKey of ['jobs:find', 'jobs:find:fb']) {
        try {
          const { result: qJobs } = await redis('LRANGE', qKey, 0, -1)
          const stale = (qJobs || []).filter(j => {
            try { const d = JSON.parse(j); return d && d.type === 'fbscrape' && String(d.user_id || '') === String(userId) && String(d.job_id) !== String(payload.job_id) } catch { return false }
          })
          if (stale.length) {
            const staleSet = new Set(stale)
            const rest = (qJobs || []).filter(j => !staleSet.has(j))
            await redis('DEL', qKey)
            if (rest.length) await redis('RPUSH', qKey, ...rest)
          }
        } catch {}
      }
    }
    if (!ownerRunning) {
      await redis('SET', `inflight:${userId}`, JSON.stringify({ job: payload.job_id, ts: Date.now() }), 'EX', String(2 * 60 * 60))
    }
    // Queue visibility for EVERYONE (owner included): say exactly what was
    // queued and which job types sit ahead of it — a stale /find job can
    // never masquerade as the Facebook job you just posted again.
    try {
      const { result: queuedJobs } = await redis('LRANGE', 'jobs:find', 0, -1)
      const qList = queuedJobs || []
      const position = qList.length
      const jobTypeOf = (j) => { try { const d = JSON.parse(j); return d.type || (d.city ? 'find (maps)' : 'job') } catch { return 'job' } }
      const myType = payload.type || (payload.city ? 'find (maps)' : 'job')
      if (position > 1) {
        const ahead = qList.slice(0, -1).map(jobTypeOf)
        const aheadTxt = ahead.length <= 4 ? ` — ahead of you: ${ahead.join(', ')}` : ` — ${ahead.length} jobs ahead of yours`
        await send(chatId, `📥 Your ${myType} job is #${position} in line${aheadTxt}. One job runs at a time — I message you the moment EACH one starts.`)
      } else {
        await send(chatId, `📥 Your ${myType} job is next in line — starting within a minute or two.`)
      }
    } catch {}
    return true
  }

  // ── URL fixing / dedupe / filtering ──
  const LINK_PATTERN = /https?:\/\/[^\s,"'<>]+|[a-zA-Z0-9\-]+\.myshopify\.com[^\s,"'<>]*/g

  function fixUrl(raw) {
    if (!raw || !raw.trim()) return null
    let url = raw.trim().replace(/\|/g, '/').replace(/\s/g, '')
    url = url.replace(/\.myshopi(fy)?\.?c?o?m?$/i, '.myshopify.com')
    if (url && !url.startsWith('http')) {
      if (url.startsWith('//')) url = 'https:' + url
      else if (url.includes('.')) url = 'https://' + url
    }
    const domainMatch = url.match(/https?:\/\/([^/\s]+)/)
    if (!domainMatch) return null
    let domain = domainMatch[1].toLowerCase()
    if (!domain.includes('.') && domain.length > 3) return `https://${domain}.myshopify.com`
    url = url.split('?')[0].replace(/\/$/, '')
    return url
  }

  function normalizeForDedupe(url) {
    let u = url.toLowerCase().replace(/^https?:\/\//, '').replace(/^www\./, '')
    u = u.split('/')[0].split('?')[0].replace(/\.$/, '')
    return u
  }

  const NEVER_LEADS = ['wikipedia.org','google.com','youtube.com','facebook.com','twitter.com',
    'x.com','instagram.com','reddit.com','github.com','letsencrypt.org','apple.com',
    'microsoft.com','.gov','.edu','amazon.com','linkedin.com','tiktok.com','pinterest.com',
    'cloudflare.com','mozilla.org','w3.org','adobe.com']

  async function getExtraBlacklistSet() {
    const { result } = await redis('SMEMBERS', 'blacklist:extra')
    return new Set(result || [])
  }

  async function addToBlacklist(domains) {
    if (!domains.length) return 0
    await redis('SADD', 'blacklist:extra', ...domains)
    return domains.length
  }

  function parseBlacklistText(text) {
    const domains = new Set()
    for (let raw of text.split('\n')) {
      let line = raw.trim()
      if (!line || line.startsWith('#') || line.startsWith('!') || line.startsWith(';')) continue
      line = line.replace(/^\|\|/, '').replace(/\^$/, '').replace(/^\*\./, '')
      line = line.split(/\s+/).pop()
      if (line && line.includes('.') && !line.includes('/') && !line.includes('*')) {
        domains.add(line.toLowerCase().replace(/^www\./, ''))
      }
      if (domains.size >= 20000) break
    }
    return [...domains]
  }

  function looksLikeValidLead(url, extraBlacklistSet) {
    const u = url.toLowerCase()
    if (NEVER_LEADS.some(d => u.includes(d))) return false
    if (extraBlacklistSet && extraBlacklistSet.size) {
      const host = normalizeForDedupe(url)
      const parts = host.split('.')
      for (let i = 0; i < parts.length - 1; i++) {
        if (extraBlacklistSet.has(parts.slice(i).join('.'))) return false
      }
    }
    return true
  }

  function partitionLeads(rawLinks, extraBlacklistSet) {
    const fixed = [...new Set(rawLinks.map(fixUrl).filter(Boolean))]
    const cleaned = fixed.filter(u => looksLikeValidLead(u, extraBlacklistSet))
    const filteredOut = fixed.filter(u => !looksLikeValidLead(u, extraBlacklistSet))
    return { cleaned, filteredOut }
  }

  function extractAndCleanLinks(rawText, extraBlacklistSet) {
    const found = rawText.match(LINK_PATTERN) || []
    const fixed = found.map(fixUrl).filter(Boolean).filter(u => looksLikeValidLead(u, extraBlacklistSet))
    const seenKeys = new Map()
    for (const u of fixed) {
      const key = normalizeForDedupe(u)
      if (!seenKeys.has(key) || u.length < seenKeys.get(key).length) {
        seenKeys.set(key, u)
      }
    }
    return [...seenKeys.values()]
  }

  // ── Email + contact + socials ──
  function cleanEmails(text) {
    const emailPat = /[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}/g
    const junk = ['example','domain','sentry','shopify','wixpress','schema','pixel',
                  '.png','.jpg','yourstore','youremail','test@','user@','noreply','no-reply']
    const matches = text.match(emailPat) || []
    return matches.map(e => e.toLowerCase()).filter(e => !junk.some(j => e.includes(j)))
  }

  function bestEmail(emails) {
    const priority = emails.find(e => ['contact','info','hello','support','admin','help','sales','store','hi']
      .some(x => e.includes(x)))
    return priority || emails[0]
  }

  function isGenericEmail(email) {
    const generic = ['contact@','info@','support@','hello@','admin@','sales@','help@','hi@']
    return generic.some(p => email.startsWith(p))
  }

  const SOCIAL_HOSTS = {
    facebook: ['facebook.com'], instagram: ['instagram.com'],
    x: ['x.com', 'twitter.com'], linkedin: ['linkedin.com'],
    tiktok: ['tiktok.com'], youtube: ['youtube.com', 'youtu.be'],
    pinterest: ['pinterest.com'], whatsapp: ['wa.me', 'api.whatsapp.com', 'chat.whatsapp.com']
  }
  const SOCIAL_PLACEHOLDERS = new Set([
    'shopify', 'shopifyplus', 'shopifydevelopers', 'yourstore', 'yourbrand',
    'username', 'yourusername', 'example', 'examples', 'test', 'testing',
    'facebook', 'instagram', 'twitter', 'x', 'linkedin', 'home', 'login'
  ])
  // v10: stores very often link their socials protocol-relative ("//facebook.com/x")
  // or even bare ("facebook.com/x") — the old code required http(s):// and
  // silently missed those, which is the main reason strict-social hunts
  // starved to ~1 lead in hundreds of checks. Normalize every form here.
  function normalizeSocialUrl(platform, raw) {
    try {
      let cleaned = String(raw || '').replace(/[\\"'<>]+$/g, '').trim()
      if (cleaned.startsWith('//')) cleaned = 'https:' + cleaned
      else if (!/^https?:\/\//i.test(cleaned)) cleaned = 'https://' + cleaned.replace(/^\.+/, '')
      // fb.com / fb.me short links are Facebook pages — normalize to facebook.com
      if (platform === 'facebook') cleaned = cleaned.replace(/^https:\/\/(?:www\.)?(?:fb\.com|fb\.me)\//i, 'https://www.facebook.com/')
      const u = new URL(cleaned)
      const host = u.hostname.toLowerCase().replace(/^(www|m|mobile|web|mbasic)\./, '')
      if (!SOCIAL_HOSTS[platform].includes(host)) return null
      const parts = u.pathname.split('/').filter(Boolean)
      if (platform === 'linkedin') {
        if (!['company', 'in'].includes((parts[0] || '').toLowerCase()) || !parts[1]) return null
        if (SOCIAL_PLACEHOLDERS.has(parts[1].toLowerCase())) return null
      } else if (platform === 'whatsapp') {
        // wa.me answers 200 even for unused numbers — keep the link; the
        // WhatsApp app itself confirms whether the chat opens.
        if (host === 'chat.whatsapp.com') return 'https://chat.whatsapp.com' + u.pathname
        const digits = (u.pathname.replace(/\D/g, '') || (u.searchParams.get('phone') || '').replace(/\D/g, ''))
        return digits.length >= 6 ? `https://wa.me/${digits}` : null
      } else if (platform === 'tiktok') {
        if (parts.length === 1 && /^@[a-zA-Z0-9_.-]{2,}$/.test(parts[0])) return `https://www.tiktok.com/${parts[0]}`
        return null
      } else if (platform === 'youtube') {
        if (host === 'youtu.be') return `https://youtu.be${u.pathname}`
        if (parts.length >= 2 && (parts[0].startsWith('@') || ['channel', 'c', 'user'].includes(parts[0]))) return `https://www.youtube.com${u.pathname}`
        return null
      } else if (platform === 'pinterest') {
        if (parts.length >= 1 && /^[a-zA-Z0-9_.-]{2,}$/.test(parts[0]) && !['pin', 'search', 'ideas', 'topics'].includes(parts[0].toLowerCase())) return `https://www.pinterest.com/${parts.join('/')}`
        return null
      } else {
        if (parts.length !== 1 || !/^[a-zA-Z0-9_.-]+$/.test(parts[0])) return null
        if (SOCIAL_PLACEHOLDERS.has(parts[0].toLowerCase())) return null
        if (['sharer', 'sharer.php', 'share', 'share.php', 'intent', 'hashtag', 'explore', 'p', 'reel', 'reels', 'stories', 'plugins', 'plugin', 'like.php', 'flx', 'watch'].includes(parts[0].toLowerCase())) return null
      }
      return `https://${host}/${parts.join('/')}`
    } catch { return null }
  }
  function extractSocials(text) {
    const socials = {}
    const patterns = {
      facebook:  /(?:https?:)?\/\/(?:www\.|m\.|web\.)?facebook\.com\/[a-zA-Z0-9_.\-]+|(?<![\w\/@.])facebook\.com\/[a-zA-Z0-9_.\-]+|(?:https?:)?\/\/(?:www\.)?(?:fb\.com|fb\.me)\/[a-zA-Z0-9_.\-]+/gi,
      instagram: /(?:https?:)?\/\/(?:www\.)?instagram\.com\/[a-zA-Z0-9_.\-]+|(?<![\w\/@.])instagram\.com\/[a-zA-Z0-9_.\-]+/gi,
      x:         /(?:https?:)?\/\/(?:www\.|mobile\.)?(?:twitter|x)\.com\/[a-zA-Z0-9_.\-]+/gi,
      linkedin:  /(?:https?:)?\/\/(?:www\.)?linkedin\.com\/(?:company|in)\/[a-zA-Z0-9_.\-]+/gi,
      tiktok:    /(?:https?:)?\/\/(?:www\.)?tiktok\.com\/@[a-zA-Z0-9_.\-]+/gi,
      youtube:   /(?:https?:)?\/\/(?:www\.)?(?:youtube\.com\/(?:@[a-zA-Z0-9_.\-]+|channel\/[a-zA-Z0-9_\-]+|c\/[a-zA-Z0-9_.\-]+)|youtu\.be\/[a-zA-Z0-9_\-]{6,})/gi,
      pinterest: /(?:https?:)?\/\/(?:www\.)?pinterest\.[a-z.]+\/[a-zA-Z0-9_.\-/]+/gi,
      whatsapp:  /(?:https?:)?\/\/(?:wa\.me\/\d+|api\.whatsapp\.com\/send\?[^"'<>\s]+|chat\.whatsapp\.com\/[a-zA-Z0-9]+)/gi,
    }
    for (const [key, pat] of Object.entries(patterns)) {
      for (const m of text.match(pat) || []) {
        const clean = normalizeSocialUrl(key, m)
        if (clean) { socials[key] = clean; break }
      }
    }
    return socials
  }
  // A live 404, a platform "not found" page, or a redirect back to Shopify is
  // definite proof of a bad link. Network blocks (403/429/timeouts) are not
  // treated as proof that a real account is fake; the cleaned link is kept.
  // v8 Facebook: the plain fetch almost always hits a login wall, so dead FB
  // pages used to slip through. We now prove death with mbasic (real pages
  // answer 200 without login; fake ones 404) and the Page Plugin endpoint
  // (renders real public pages; says "page isn't available" for dead ones).
  async function validateFacebookUrl(url) {
    try {
      const mb = url.replace('//www.facebook.com', '//mbasic.facebook.com').replace('//facebook.com', '//mbasic.facebook.com')
      const r = await fetch(mb, {
        redirect: 'follow', signal: AbortSignal.timeout(5000),
        headers: { 'User-Agent': ROTATING_UAS[2] }
      })
      if ([404, 410].includes(r.status)) return false
      if (r.ok) {
        const body = (await r.text()).slice(0, 150000).toLowerCase()
        if (/page (?:isn't|is not) available|this content isn.?t available|content not found|page not found/.test(body)) return false
        if (!/log ?in|you must log/.test(body) || body.length > 3000) return true
      }
    } catch {}
    try {
      const plugin = 'https://www.facebook.com/plugins/page.php?href=' + encodeURIComponent(url) + '&tabs=false&small_header=false'
      const r = await fetch(plugin, {
        redirect: 'follow', signal: AbortSignal.timeout(5000),
        headers: { 'User-Agent': ROTATING_UAS[0] }
      })
      if (!r.ok) return true   // can't prove death — keep the link (lenient)
      const body = (await r.text()).slice(0, 150000)
      if (/page (?:isn't|is not) available|content not found|content isn.?t available|page not found/i.test(body)) return false
      return true
    } catch { return true }
  }
  async function validateSocialUrl(platform, url) {
    if (platform === 'whatsapp') return true   // wa.me answers 200 for every number; the app confirms on open
    if (platform === 'facebook') return validateFacebookUrl(url)
    try {
      const r = await fetch(url, {
        redirect: 'follow', signal: AbortSignal.timeout(4500),
        headers: { 'User-Agent': ROTATING_UAS[Math.floor(Math.random() * ROTATING_UAS.length)] }
      })
      const finalHost = new URL(r.url || url).hostname.toLowerCase().replace(/^(www|m|mobile)\./, '')
      if (!SOCIAL_HOSTS[platform].some(h => finalHost === h || finalHost.endsWith('.' + h))) return false
      if ([404, 410].includes(r.status)) return false
      if ([401, 403, 429, 999].includes(r.status)) return true
      if (!r.ok) return false
      const body = (await r.text()).slice(0, 250000).toLowerCase()
      if (/page (?:isn't|is not) available|this account doesn.?t exist|this page (?:could not|couldn't) be found|profile (?:does not|doesn't) exist/.test(body)) return false
      return true
    } catch { return true }
  }
  async function validateSocials(socials) {
    const entries = Object.entries(socials || {})
    const checked = await Promise.all(entries.map(async ([platform, url]) =>
      [platform, url, await validateSocialUrl(platform, url)]))
    return checked.filter(([, , valid]) => valid)
      .reduce((out, [platform, url]) => { out[platform] = url; return out }, {})
  }

  // Official, free Companies House "advanced search" — the one API endpoint
  // that's genuinely built for this (unlike crt.sh's wildcard search, this
  // is a documented, supported query pattern with a real 600-req/5min
  // budget, not something we're working around). Auth is HTTP Basic with
  // the API key as the username and an empty password — that's the
  // spec's own convention, not a workaround.
  async function fetchNewUKCompanies(fromDate, toDate, size) {
    const params = new URLSearchParams({
      incorporated_from: fromDate,
      incorporated_to: toDate,
      size: String(Math.min(Math.max(size, 1), 5000)),
    })
    const url = `https://api.company-information.service.gov.uk/advanced-search/companies?${params}`
    const auth = Buffer.from(`${COMPANIES_HOUSE_API_KEY}:`).toString('base64')
    try {
      const r = await fetch(url, { headers: { Authorization: `Basic ${auth}` } })
      if (!r.ok) {
        console.error('Companies House error:', r.status, await r.text().catch(() => ''))
        return null
      }
      return await r.json()
    } catch (e) {
      console.error('Companies House fetch failed:', e.message)
      return null
    }
  }

  // Parses a pasted or fetched company list into [{name, location, company_number}].
  // Understands "Name, City" / "Name | City" / bare names, numbered lines,
  // raw /newuk output, and even the junk around a sloppy copy-paste
  // (chat headers, browser link-previews, other bot replies). A line only
  // counts as a company if it looks like one — ALL-CAPS or carrying a
  // company suffix — which automatically skips addresses, dates, bot
  // chatter, and link previews. find-and-update links attach their
  // company number to the nearest company name.
  function looksLikeCompany(line) {
    const letters = line.replace(/[^a-zA-Z]/g, '')
    if (letters.length < 3) return false
    const upperRatio = letters.replace(/[^A-Z]/g, '').length / letters.length
    if (/\b(LTD|LIMITED|LLP|PLC|LLC|INC|LP)\b\.?$/.test(line)) return true
    if (upperRatio > 0.85) return true                    // PEAKWOOD LIMITED / WIDGETCO
    const words = line.split(/\s+/)
    const addressish = /\b(farm|road|rd|street|st\b|lane|ln|avenue|ave|court|ct|flat|apartment|apt|house|view|building|drive|dr|close|place|square|terrace|grove|way|park|estate|high\s?street)\b/i
    if (words.length >= 2 && words.length <= 5 && !/\d/.test(line)
        && /^[A-Z][a-zA-Z&'.\-]*(\s+[A-Z][a-zA-Z&'.\-]*)+$/.test(line)
        && !addressish.test(line)) return true            // Title Case names
    return false
  }

  function parseCompanyLines(raw) {
    const JUNK = [/total hits/i, /new UK compan/i, /overview - find/i,
      /free company information/i, /find-and-update/i,
      /company-information\.service\.gov\.uk/i, /job posted/i,
      /scraping google maps/i, /review cap/i, /reply with a number/i,
      /no leads collected/i, /results will land/i, /triggered github/i,
      /what's the max/i, /captcha/i, /^skip$/i, /try again later/i,
      /takes a while/i, /up to \d+ leads/i, /more reviews/i,
      /incorporated:/i, /^ltd\.?$/i]
    const companies = []
    const byName = new Map()
    let pendingNumber = ''
    const attach = (num) => {
      for (let i = companies.length - 1; i >= 0; i--) {
        if (!companies[i].company_number) { companies[i].company_number = num; break }
        break  // only the most recent company is eligible
      }
      pendingNumber = ''   // consumed — never leaks into the next company
    }
    for (let rawLine of raw.split('\n')) {
      const numMatch = rawLine.match(/company\/([A-Z0-9]{6,10})/i)
      if (numMatch) {
        pendingNumber = numMatch[1].toUpperCase()
        attach(pendingNumber)
      }
      let line = rawLine.trim()
      if (!line || line.startsWith('#')) continue
      if (/^https?:\/\//.test(line)) continue
      if (line.startsWith('/')) continue                   // pasted bot commands
      line = line.replace(/^[^\w(]+/, '').replace(/^\d+[.)]\s*/, '').trim()
      if (!line) continue
      if (JUNK.some(rx => rx.test(line))) continue
      if (line.length > 70) continue                       // sentences, not names
      if (/^[([\]].*[)\]]?$/.test(line) && line.length < 40) continue
      if (/^[\w.-]+\.[a-z]{2,}(\.[a-z]{2,})?$/.test(line)) continue
      if (/^[^\w]/.test(line)) continue

      let name = line, location = 'UK'
      if (line.includes('|')) {
        const parts = line.split('|').map(s => s.trim())
        name = parts[0]
        if (parts[1]) location = parts.slice(1).join(', ')
      } else if (line.includes(',')) {
        const idx = line.lastIndexOf(',')
        const maybeLoc = line.slice(idx + 1).trim()
        if (maybeLoc && maybeLoc.length <= 60 && !/^\d+$/.test(maybeLoc)
            && !/^(ltd|limited|llp|plc|inc|llc|uk)$/i.test(maybeLoc)) {
          name = line.slice(0, idx).trim()
          location = maybeLoc
        }
      }
      if (!looksLikeCompany(name)) continue
      const key = name.toLowerCase().replace(/\s+/g, ' ').trim()
      if (byName.has(key)) {
        const e = byName.get(key)
        if (pendingNumber && !e.company_number) e.company_number = pendingNumber
        if (e.location === 'UK' && location !== 'UK') e.location = location
      } else {
        const entry = { name, location, company_number: pendingNumber }
        companies.push(entry)
        byName.set(key, entry)
      }
      pendingNumber = ''
      if (companies.length >= 500) break
    }
    return companies
  }

  async function postDiscoveryJob(chatId, userId, companies) {
    const jobId = `co-${Date.now()}`
    // queueJob attaches user_id to every non-owner job (so the daemon can clear
    // their inflight marker when the job ends) and byoc:true only for genuine
    // BYOC users, whose own cookies + own hourly budget the discovery run then
    // uses. Everyone else borrows the owner's shared session.
    const tier = await tierOf(userId)
    // A free search (lifetime trial, or the once-a-day follow-on) is capped —
    // unlimited is what the paid pass is for.
    const cap = tier === 'onetime' ? await resultCapFor(userId, FREE_RESULT_CAP) : tier === 'daily' ? DAILY_RESULT_CAP : null
    let capped = false
    if (cap && companies.length > cap) {
      companies = companies.slice(0, cap)
      capped = true
    }
    const payload = {
      type: 'discovery', chat_id: chatId, job_id: jobId, companies, max: 40
    }
    const label = `${companies.length} compan${companies.length === 1 ? 'y' : 'ies'}`
    const queued = await queueJob(chatId, userId, payload, label)
    if (!queued) return
    const dispatched = await triggerGithubWorkflow()
    await send(chatId,
      `✅ Discovery job posted: ${label} (job ${jobId}).\n` +
      (capped ? `🎟️ You're on the free trial — capped at ${cap} companies per search, so only the first ${cap} from your list are included. ` +
                `${tier === 'daily' ? RESULTS_ARE_YOURS_LINE + ' ' : ''}Get a pass (/access) for the full list.\n` : '') +
      (dispatched
        ? `⚡ Starting now — first results land here within a couple of minutes.\n`
        : `⏳ Queued — it starts automatically on the next pass.\n`) +
      `⏱️ Give it a few minutes per company (~15-25/hour) — each one gets a full live profile built from scratch: ` +
      `the people behind the company, their website, phone and location, socials, and the best way to reach them. ` +
      `Nothing comes from a stale database; leftovers continue automatically and results arrive here as they're found.`)
  }

  async function getSpeedIndexSeconds(url) {
    try {
      const psKey = process.env.PAGESPEED_API_KEY || ''
      let apiUrl = `https://www.googleapis.com/pagespeedonline/v5/runPagespeed?url=${encodeURIComponent(url)}&strategy=mobile&category=performance`
      if (psKey) apiUrl += `&key=${psKey}`
      const controller = new AbortController()
      const t = setTimeout(() => controller.abort(), 4500)
      const r = await fetch(apiUrl, { signal: controller.signal })
      clearTimeout(t)
      const data = await r.json()
      const ms = data?.lighthouseResult?.audits?.['speed-index']?.numericValue
      return typeof ms === 'number' ? ms / 1000 : null
    } catch (e) { return null }
  }

  // A store's real age = its EARLIEST birthday signal across INDEPENDENT
  // sources. crt.sh alone lies: its history has gaps, so an old store's
  // renewal cert can compute as "12 days old". So we ask several free
  // sources and take the OLDEST answer — proof of old always wins:
  //   1. crt.sh + CertSpotter (two independent certificate indexes, so a
  //      gap in one is caught by the other)
  //   2. Wayback Machine first snapshot
  //   3. urlscan.io first sighting
  // Only myshopify.com hosts qualify; birthdays never change, so the final
  // answer is cached in Redis forever under a NEW key (age2:) — any wrong
  // "young" ages cached by the old buggy version are simply ignored.
  // "No source answered" is cached for 6h (-1) so a flaky day doesn't
  // stall every future batch. Uses CRTSH_RELAY_URL for the crt.sh leg.
  async function waybackFirstSeenMs(host) {
    try {
      const r = await fetch(
        `https://web.archive.org/cdx/search/cdx?url=${host}&matchType=domain&output=json&fl=timestamp&filter=statuscode:200&limit=1`,
        { signal: AbortSignal.timeout(6000) })
      if (!r.ok) return null
      const data = await r.json()
      if (!Array.isArray(data) || data.length < 2) return null
      const m = String(data[1][0] || '').match(/^(\d{4})(\d{2})(\d{2})/)
      return m ? Date.parse(`${m[1]}-${m[2]}-${m[3]}T00:00:00Z`) : null
    } catch { return null }
  }

  async function urlscanFirstSeenMs(host) {
    try {
      const r = await fetch(
        `https://urlscan.io/api/v1/search/?q=domain:${encodeURIComponent(host)}&size=1&sort=_time:asc`,
        { signal: AbortSignal.timeout(6000), headers: { 'User-Agent': 'lead-scraper-bot (shopify fresh-store watcher)' } })
      if (!r.ok) return null
      const t = (await r.json())?.results?.[0]?.task?.time
      return t ? Date.parse(t) : null
    } catch { return null }
  }

  async function productsJsonFirstSeenMs(host) {
    try {
      const r = await fetch(`https://${host}/products.json?limit=250`,
        { signal: AbortSignal.timeout(6000) })
      if (!r.ok) return null
      const data = await r.json()
      let earliest = null
      for (const p of data?.products || []) {
        const t = p.created_at ? Date.parse(p.created_at) : NaN
        if (!isNaN(t) && (earliest === null || t < earliest)) earliest = t
      }
      return earliest
    } catch { return null }
  }

  async function certspotterFirstSeenMs(host) {
    try {
      const r = await fetch(
        `https://api.certspotter.com/v1/issuances?domain=${encodeURIComponent(host)}&include_subdomains=false`,
        { signal: AbortSignal.timeout(6000) })
      if (!r.ok) return null
      const rows = await r.json()
      let earliest = null
      for (const row of rows || []) {
        const nb = row.not_before ? Date.parse(row.not_before) : NaN
        if (!isNaN(nb) && (earliest === null || nb < earliest)) earliest = nb
      }
      return earliest
    } catch { return null }
  }

  async function getStoreAgeDays(url) {
    const host = url.replace(/^https?:\/\//, '').split('/')[0].toLowerCase()
    if (!host.endsWith('.myshopify.com')) return null
    const cacheKey = `age2:${host}`
    const { result: cached } = await redis('GET', cacheKey)
    if (cached !== null && cached !== undefined) {
      const v = JSON.parse(cached)
      return v === -1 ? null : v
    }
    // All 5 sources in PARALLEL — sequentially this took up to ~30s per store
    // and made "hunt until N" impossible inside one run.
    async function crtshFirstSeenMs(host) {
      try {
        const controller = new AbortController()
        const t = setTimeout(() => controller.abort(), 6000)
        const r = await fetch(`${CRTSH_BASE}?q=${encodeURIComponent(host)}`, {
          signal: controller.signal, headers: { 'User-Agent': 'Mozilla/5.0' }
        })
        clearTimeout(t)
        if (!r.ok) return null
        let earliest = null
        for (const row of await r.json() || []) {
          const nb = row.not_before ? Date.parse(row.not_before) : NaN
          if (!isNaN(nb) && (earliest === null || nb < earliest)) earliest = nb
        }
        return earliest
      } catch { return null }
    }
    const [crt, cs, wb, us, pj] = await Promise.all([
      crtshFirstSeenMs(host),
      certspotterFirstSeenMs(host),
      waybackFirstSeenMs(host),
      urlscanFirstSeenMs(host),
      productsJsonFirstSeenMs(host),
    ])
    const signals = [crt, cs, wb, us, pj].filter(t => t)
    if (!signals.length) { await redis('SET', cacheKey, '-1', 'EX', 21600); return null }
    const earliest = Math.min(...signals)   // oldest answer = the truth
    const age = Math.floor((Date.now() - earliest) / 86400000)
    await redis('SET', cacheKey, JSON.stringify(age))
    return age
  }

  function scoreLead(r) {
    if (r.status !== 'OK') return { score: 0, reasons: [] }
    let score = 0
    const reasons = []

    if (r.sslValid === false) { score += 25; reasons.push('no SSL (http only)') }

    if (typeof r.ageDays === 'number') {
      if (r.ageDays <= 30) { score += 20; reasons.push(`brand-new store (${r.ageDays}d old)`) }
      else if (r.ageDays <= 90) { score += 10; reasons.push(`new store (${r.ageDays}d old)`) }
    }

    if (typeof r.loadSeconds === 'number') {
      if (r.loadSeconds >= 8) { score += 45; reasons.push(`very slow site (${r.loadSeconds.toFixed(1)}s load)`) }
      else if (r.loadSeconds >= 5) { score += 30; reasons.push(`slow site (${r.loadSeconds.toFixed(1)}s load)`) }
    }

    const socialCount = Object.keys(r.socials || {}).length
    if (socialCount >= 1) { score += 15; reasons.push('active on social media') }

    if (r.email === 'no email' && (r.contact_page || socialCount)) {
      score += 10; reasons.push('hard to reach directly — likely small/DIY setup')
    }

    return { score: Math.min(score, 100), reasons }
  }

  function auditHookLine(r) {
    if (typeof r.loadSeconds === 'number') {
      return `Your mobile site takes ${r.loadSeconds.toFixed(1)}s to load — most visitors leave after 3s.`
    }
    if (r.sslValid === false) {
      return `Your site loads over plain HTTP — no SSL certificate, which browsers flag as "Not Secure."`
    }
    return null
  }

  function personalizedMessage(r, niche) {
    const hook = auditHookLine(r) || `noticed a couple of quick technical wins on your site`
    return `Hey! Love ${r.store_name || 'your store'} 👋\n\n` +
      `Quick one — ${hook}\n\n` +
      `I help ${niche} brands fix exactly that kind of thing. Running a free pilot for a couple of stores this week — want a 30-sec look?`
  }

  // ════════════════════════════════════════════════════════════════
  //  DEEP NICHE CHECK — product-level verification, per platform.
  //  A candidate only "proves" its niche when the LIVE catalog matches:
  //    Shopify      → GET /products.json (titles + tags + product_type)
  //    Wix          → real product pages (homepage links + sitemap.xml)
  //    Etsy         → the shop's live listing slugs/titles
  //    WooCommerce  → public store API /wp-json/wc/store/v1/products
  //    Custom/other → common catalog endpoints + sitemap product slugs
  //  Requires NICHE_MATCH_MIN (3) matching PRODUCTS. A matching homepage
  //  title alone never satisfies this — but if the product source itself is
  //  blocked (403/429/captcha), the lead is still delivered tagged
  //  "title-only (blocked)" instead of silently vanishing (that exact
  //  starvation is what made an earlier strict build return 0 results).
  // ════════════════════════════════════════════════════════════════
  async function deepNicheCheck(url, homeHtml, nicheTerms, platform) {
    const out = { platform: PLATFORMS[platform]?.name || 'Shopify', checked: 0, matches: 0, samples: [], method: '', blocked: false, titleMatched: false }
    if (!nicheTerms || !nicheTerms.length) return out
    const base = url.replace(/\/$/, '')
    const homeTitle = (String(homeHtml || '').match(/<title[^>]*>([^<]+)<\/title>/i) || [])[1] || ''
    const homeMeta = (String(homeHtml || '').match(/<meta[^>]+name=["']description["'][^>]+content=["']([^"']{3,200})/i) || [])[1] || ''
    // v9: category product keywords (earrings, necklace, serum…) on top of
    // the raw niche words — products are how a store proves what it sells.
    const extraTerms = nicheExtraTerms(nicheTerms)
    out.titleMatched = nicheTextMatches(homeTitle + ' ' + homeMeta, nicheTerms, extraTerms)
    const matchProduct = (text) => {
      if (!text || out.matches >= 8) return
      out.checked++
      if (nicheTextMatches(text, nicheTerms, extraTerms)) {
        out.matches++
        if (out.samples.length < 3) out.samples.push(String(text).replace(/\s+/g, ' ').trim().slice(0, 60))
      }
    }

    const isShopify = platform === 'shopify' || /myshopify\.com|cdn\.shopify\.com/i.test(String(homeHtml || ''))
    const isWix = platform === 'wix' || /wixstatic\.com|wixsite\.com|parastorage/i.test(String(homeHtml || ''))
    const isEtsy = platform === 'etsy' || /etsy\.com/i.test(String(url))
    const isWoo = /woocommerce|wp-content/i.test(String(homeHtml || ''))

    try {
      if (isShopify) {
        out.platform = 'Shopify'
        out.method = '/products.json (live catalog)'
        const cat = await blockAwareFetch(base + '/products.json?limit=250', { timeout: 7000, json: true })
        if (cat.blocked && !(cat.json && cat.json.products)) { out.blocked = true; return out }
        const products = (cat.json && cat.json.products) || []
        if (!products.length) {
          // No public catalog: fall back to product-page slugs in the HTML
          out.method = 'product slugs (catalog closed)'
          const slugs = [...String(homeHtml || '').matchAll(/\/products\/([a-z0-9-]{4,80})/gi)].map(m => m[1])
          ;[...new Set(slugs)].slice(0, 12).forEach(s => matchProduct(s.replace(/-/g, ' ')))
          return out
        }
        for (const p of products) {
          const tags = Array.isArray(p.tags) ? p.tags.join(' ') : String(p.tags || '')
          matchProduct(`${p.title || ''} ${tags} ${p.product_type || ''}`.trim())
        }
        return out
      }

      if (isWix) {
        out.platform = 'Wix'
        out.method = 'live product pages'
        const hrefs = [...String(homeHtml || '').matchAll(/href=["']([^"']*(?:\/product-page\/|\/product\/)[^"']*)["']/gi)].map(m => m[1])
        let productUrls = [...new Set(hrefs)].slice(0, 8).map(h => h.startsWith('http') ? h : base + (h.startsWith('/') ? h : '/' + h))
        if (!productUrls.length) {
          const sm = await blockAwareFetch(base + '/sitemap.xml', { timeout: 5000 })
          if (sm.blocked) out.blocked = true
          if (sm.ok) {
            const locs = [...sm.html.matchAll(/<loc>\s*([^<]*(?:product-page|\/product\/)[^<]*)<\/loc>/gi)].map(m => m[1])
            productUrls = [...new Set(locs)].slice(0, 8)
          }
        }
        for (const pu of productUrls.slice(0, 6)) {
          const pr = await blockAwareFetch(pu, { timeout: 5000 })
          if (pr.blocked) { out.blocked = true; continue }
          if (!pr.ok) continue
          const t = (pr.html.match(/<title[^>]*>([^<]+)<\/title>/i) || [])[1] || ''
          const og = (pr.html.match(/property=["']og:title["'][^>]*content=["']([^"']{3,120})/i) || [])[1] || ''
          const jsonName = (pr.html.match(/"productName"\s*:\s*"([^"]{3,90})/i) || [])[1] || ''
          matchProduct(t.replace(/\s*[|–-]\s*.*$/, '') || og || jsonName)
        }
        return out
      }

      if (isEtsy) {
        out.platform = 'Etsy'
        out.method = 'live shop listings'
        let shopUrl = ''
        const shopM = String(url).match(/etsy\.com\/shop\/([A-Za-z0-9_-]+)/i) || String(homeHtml || '').match(/etsy\.com\/shop\/([A-Za-z0-9_-]+)/i)
        if (shopM) shopUrl = 'https://www.etsy.com/shop/' + shopM[1]
        if (shopUrl) {
          const r = await blockAwareFetch(shopUrl, { timeout: 7000 })
          if (r.blocked && !r.ok) { out.blocked = true; return out }
          if (r.ok) {
            const slugs = [...r.html.matchAll(/\/listing\/\d+\/([a-z0-9-]{6,90})/gi)].map(m => m[1])
            const titles = [...r.html.matchAll(/"title"\s*:\s*"([^"]{6,120})"/g)].map(m => m[1])
            ;[...new Set(slugs)].slice(0, 14).forEach(s => matchProduct(s.replace(/-/g, ' ')))
            ;[...new Set(titles)].slice(0, 14).forEach(t => matchProduct(t))
          }
        } else {
          // An Etsy listing/search page — its own title counts as one signal
          matchProduct(homeTitle)
        }
        return out
      }

      if (isWoo) {
        out.platform = 'WooCommerce'
        out.method = 'store API (live)'
        const api = await blockAwareFetch(base + '/wp-json/wc/store/v1/products?per_page=40', { timeout: 7000, json: true })
        if (api.blocked && !api.json) { out.blocked = true; return out }
        const items = Array.isArray(api.json) ? api.json : []
        if (items.length) items.forEach(p => matchProduct(p.name || ''))
        else {
          const slugs = [...String(homeHtml || '').matchAll(/\/product\/([a-z0-9-]{4,80})/gi)].map(m => m[1])
          ;[...new Set(slugs)].slice(0, 12).forEach(s => matchProduct(s.replace(/-/g, ' ')))
        }
        return out
      }

      // Custom/other builder — try the common catalog endpoints, then slugs
      out.platform = out.platform === 'More platforms' ? 'Custom store' : out.platform
      out.method = 'catalog endpoints + product slugs'
      const probes = [
        [base + '/products.json', true], [base + '/products.json?limit=250', true],
        [base + '/wp-json/wc/store/v1/products?per_page=30', true],
      ]
      for (const [probeUrl, asJson] of probes) {
        const pr = await blockAwareFetch(probeUrl, { timeout: 6000, json: asJson })
        if (pr.blocked) { out.blocked = true; continue }
        if (!pr.ok) continue
        if (asJson && Array.isArray(pr.json)) { pr.json.forEach(p => matchProduct(p.title || p.name || '')) }
        else if (asJson && pr.json && Array.isArray(pr.json.products)) { pr.json.products.forEach(p => matchProduct(`${p.title || ''} ${Array.isArray(p.tags) ? p.tags.join(' ') : ''}`)) }
        if (out.matches >= NICHE_MATCH_MIN) return out
      }
      if (out.matches < NICHE_MATCH_MIN) {
        const slugs = [...String(homeHtml || '').matchAll(/\/(?:products?|collections\/[^"']*)\/([a-z0-9-]{6,80})/gi)].map(m => m[1])
          .filter(s => !/^(all|best-sellers?|new-arrivals?|sale|featured)$/i.test(s))
        ;[...new Set(slugs)].slice(0, 14).forEach(s => matchProduct(s.replace(/-/g, ' ')))
      }
      return out
    } catch (e) {
      out.blocked = true
      return out
    }
  }

  // ── EMAIL VERIFICATION (real, not guessed) ──
  // What we CAN prove from a serverless function without sending mail:
  // does the domain actually run mail servers (MX / A record via free
  // DNS-over-HTTPS), and is it a disposable provider. If the domain has
  // mail servers, the address is deliverable; if not, it's dead. What no
  // one can prove without mailing the person is whether the exact mailbox
  // exists on catch-all domains — so 'verified' here means "mail server
  // confirmed", never a guess. Results cached per domain in Redis (24h).
  const DISPOSABLE_EMAIL_DOMAINS = new Set([
    'mailinator.com','tempmail.com','temp-mail.org','temp-mail.io','10minutemail.com',
    'guerrillamail.com','guerrillamail.net','yopmail.com','trashmail.com','getnada.com',
    'dispostable.com','maildrop.cc','sharklasers.com','yomail.info','tempinbox.com',
    'fakeinbox.com','emailondeck.com','mohmal.com','mailnesia.com','mintemail.com',
    'throwawaymail.com','tempail.com','mailsac.com','receiveee.com','tempmailo.com',
  ])
  async function verifyEmail(email) {
    const m = String(email || '').toLowerCase().match(/^([a-z0-9._%+-]+)@([a-z0-9.-]+\.[a-z]{2,})$/)
    if (!m) return { status: 'invalid', why: 'bad format' }
    const domain = m[2]
    if (DISPOSABLE_EMAIL_DOMAINS.has(domain)) return { status: 'invalid', why: 'disposable provider' }
    const cached = await redis('GET', `emailver:${domain}`)
    if (cached === 'mx')    return { status: 'verified', why: 'mail server (MX) found' }
    if (cached === 'nomx')  return { status: 'invalid',  why: 'domain has no mail server' }
    if (cached === 'unk')   return { status: 'unknown',  why: 'lookup unavailable' }
    // DNS-over-HTTPS MX lookup — dns.google first, Cloudflare fallback.
    for (const base of ['https://dns.google/resolve', 'https://cloudflare-dns.com/dns-query']) {
      try {
        const hdrs = base.includes('cloudflare') ? { accept: 'application/dns-json' } : {}
        const r  = await fetch(`${base}?name=${domain}&type=MX`, { signal: AbortSignal.timeout(4000), headers: hdrs })
        const d  = await r.json()
        const mx = (d.Answer || []).filter(a => a.type === 15)
        if (mx.length || d.Status === 0) {
          if (mx.length) {
            await redis('SET', `emailver:${domain}`, 'mx', 'EX', 86400)
            return { status: 'verified', why: 'mail server (MX) found' }
          }
          // No MX record — some domains accept mail via their A record (implicit MX)
          const r2 = await fetch(`${base}?name=${domain}&type=A`, { signal: AbortSignal.timeout(4000), headers: hdrs })
          const d2 = await r2.json()
          if ((d2.Answer || []).some(a => a.type === 1)) {
            await redis('SET', `emailver:${domain}`, 'mx', 'EX', 86400)
            return { status: 'verified', why: 'domain accepts mail (A record)' }
          }
          await redis('SET', `emailver:${domain}`, 'nomx', 'EX', 86400)
          return { status: 'invalid', why: 'domain has no mail server' }
        }
        if (d.Status === 3) {  // NXDOMAIN — the domain itself doesn't exist
          await redis('SET', `emailver:${domain}`, 'nomx', 'EX', 86400)
          return { status: 'invalid', why: 'domain does not exist' }
        }
      } catch { /* try next resolver */ }
    }
    await redis('SET', `emailver:${domain}`, 'unk', 'EX', 3600)
    return { status: 'unknown', why: 'email check unavailable' }
  }

  async function checkOneStore(url, checkCtx = {}) {
    const result = {
      url, store_name: '', email: 'no email', email_is_generic: false,
      contact_page: '', store_type: '', socials: {}, status: 'dead',
      sslValid: null, loadSeconds: null, ageDays: null, country: null, score: 0, scoreReasons: [],
      isPasswordProtected: false
    }
    try {
      const fr = await blockAwareFetch(url, { timeout: 6000 })
      if (fr.blocked && !fr.ok) {
        // Rate-limited / captcha'd / timed out — NOT proof the store is dead.
        // Mark it 'blocked' so the queue retries it instead of burning it.
        result.status = 'blocked'
        result.blocked = true
        return result
      }
      if (![200, 401, 403].includes(fr.status)) return result
      result.status = 'OK'
      result.sslValid = url.startsWith('https://')
      const speedPromise = getSpeedIndexSeconds(url)
      const agePromise = getStoreAgeDays(url)
      const html = fr.html || ''

      if (html.includes('myshopify.com') || html.includes('cdn.shopify.com')) result.store_type = 'Shopify'
      else if (html.includes('woocommerce')) result.store_type = 'WooCommerce'
      else if (html.includes('wp-content')) result.store_type = 'WordPress'
      else if (html.includes('wixsite.com') || html.includes('wixstatic.com')) result.store_type = 'Wix'
      else if (html.includes('squarespace.com')) result.store_type = 'Squarespace'
      else result.store_type = 'Custom/Other'

      const titleMatch = html.match(/<title[^>]*>([^<]+)<\/title>/i)
      if (titleMatch) result.store_name = titleMatch[1].split(/[–|—]/)[0].trim().slice(0, 60)

      const finalUrl = fr.finalUrl || url
      result.isPasswordProtected = (
        fr.status === 401 || finalUrl.includes('/password') ||
        html.includes('shopify-section-password') ||
        /this (store|shop) (will be back soon|is currently password protected)/i.test(html) ||
        /enter (using )?password/i.test(html) || /opening soon/i.test(html)
      )

      result.socials = await validateSocials(extractSocials(html))
      const homeEmails = cleanEmails(html)

      if (homeEmails.length) {
        const chosen = bestEmail(homeEmails)
        result.email = chosen
        result.email_is_generic = isGenericEmail(chosen)
        if (result.email_is_generic) result.contact_page = url.replace(/\/$/, '') + '/pages/contact'
      }
      // v9: when the user DEMANDS one social platform (e.g. Facebook-only),
      // don't give up because the homepage footer didn't show it — the
      // contact/about pages often carry the link. This was a main cause of
      // "0 usable of 22" on strict-social runs.
      if (!homeEmails.length || (checkCtx.requiredSocial && !result.socials[checkCtx.requiredSocial])) {
        const base = url.replace(/\/$/, '')
        const fallbackPages = [base + '/pages/contact', base + '/pages/contact-us', base + '/pages/about', base + '/pages/about-us', base + '/pages/faq', base + '/policies/privacy-policy', base + '/contact', base + '/about']
        const fallbackResults = await Promise.all(fallbackPages.map(async (pageUrl) => {
          try {
            const r = await fetch(pageUrl, { headers: { 'User-Agent': 'Mozilla/5.0' }, signal: AbortSignal.timeout(3500) })
            if (!r.ok) return { pageUrl, emails: [], exists: false }
            const pageHtml = await r.text()
            return { pageUrl, emails: cleanEmails(pageHtml), exists: true, socials: extractSocials(pageHtml) }
          } catch { return { pageUrl, emails: [], exists: false, socials: {} } }
        }))
        for (const fallback of fallbackResults) {
          if (!fallback.socials) continue
          result.socials = { ...result.socials, ...await validateSocials(fallback.socials) }
        }
        if (!homeEmails.length) {
          const withEmail = fallbackResults.find(r => r.emails.length > 0)
          if (withEmail) {
            result.email = bestEmail(withEmail.emails)
            result.email_is_generic = isGenericEmail(result.email)
            result.email_source = withEmail.pageUrl
          } else {
            const anyContactPage = fallbackResults.find(r => r.exists && r.pageUrl.includes('contact'))
            if (anyContactPage) result.contact_page = anyContactPage.pageUrl
          }
        }
      }

      result.country = detectStoreCountry(html, htmlToVisibleText(html).slice(0, 30000))
      result.loadSeconds = await speedPromise
      result.ageDays = await agePromise

      // v8: product-level niche verification (3+ live-catalog matches)
      if (checkCtx.nicheTerms && checkCtx.nicheTerms.length) {
        result.niche = await deepNicheCheck(url, html, checkCtx.nicheTerms, checkCtx.platform || 'shopify')
      }
    } catch (e) {}

    // Real email verification: MX lookup, cached per domain. Never a guess.
    if (result.email && result.email !== 'no email') {
      try { result.email_status = (await verifyEmail(result.email)).status } catch { result.email_status = 'unknown' }
    }

    const { score, reasons } = scoreLead(result)
    result.score = score
    result.scoreReasons = reasons
    return result
  }

  async function processBatch(urls, checkCtx = null) {
    const results = []
    for (let i = 0; i < urls.length; i += CONCURRENCY) {
      const chunk = urls.slice(i, i + CONCURRENCY)
      const chunkResults = await Promise.all(chunk.map(url => checkOneStore(url, checkCtx || {})))
      results.push(...chunkResults)
    }
    return results
  }

  function timeAgo(isoString) {
    if (!isoString) return 'unknown'
    const diffMs = Date.now() - new Date(isoString).getTime()
    const hours = diffMs / (1000 * 60 * 60)
    if (hours < 1) return 'less than an hour ago'
    if (hours < 24) return `${Math.floor(hours)}h ago`
    return `${Math.floor(hours / 24)}d ago`
  }

  // ══════════════════════════════════════════════
  //  AI SITE HUNTER — finds brand-new websites built by AI website builders
  //  (Lovable, Framer, v0/Bolt, Durable, Hostinger AI, Wix AI...).
  //  Source: crt.sh Certificate Transparency logs — every new subdomain cert
  //  on a builder's free host is a fresh AI-built site. This module only
  //  READS public pages and public APIs (no logins, no posting anywhere).
  // ══════════════════════════════════════════════
  // TIER A: every site on the host gets its OWN certificate, so one crt.sh
  // wildcard query enumerates the zone's newest sites. TIER B: the builder
  // covers ALL customer sites with ONE wildcard cert — verified live, crt.sh
  // holds exactly one `*.framer.website` row and nothing else — so certificate
  // logs can NEVER list these sites, and discovery goes through urlscan's
  // recent-scan index instead (fetchUrlscanBuilderDomains below).
  const AI_HUNT_SOURCES = {
    lovable: { label: 'Lovable',         tier: 'A',   suffixes: ['lovable.app'] },
    framer:  { label: 'Framer',          tier: 'B',   suffixes: ['framer.website'] },
    durable: { label: 'Durable',         tier: 'B',   suffixes: ['durable.site'] },
    wix:     { label: 'Wix sites',       tier: 'B',   suffixes: ['wixsite.com'] },
    all:     { label: 'All AI builders', tier: 'A+B', suffixes: ['lovable.app', 'framer.website', 'durable.site', 'wixsite.com'] }
  }
  // vercel.app / netlify.app / pages.dev cert logs are enormous — only keep
  // subdomains that look like a real small business (keyword filter).
  // Same gate for the two HUGE free-host zones (framer.website gets ~600
  // scans/4d, wixsite.com ~3300 — mostly phishing; the keywords cut that
  // noise before we spend a fetch on it). durable.site stays UNGATED: its
  // whole zone is ~30 scans/4d and its site slugs (alisayurkinaperformance)
  // rarely contain niche words — the classifier handles quality there.
  // lovable.app also ungated (small zone, high hit rate).
  const AI_HUNT_BIG_HOSTS = ['vercel.app', 'netlify.app', 'pages.dev', 'framer.website', 'wixsite.com']
  const AI_HUNT_KEYWORDS = ['roof','dental','law','plumb','agency','salon','clinic','landscap','clean','fitness','gym',
    'restaurant','bakery','cafe','coffee','food','realty','estate','coach','consult','repair','detail','movers','moving','pest','hvac',
    'electric','photo','wedding','tutor','account','insur','mortgage','chiro','therapy','spa','barber','auto',
    'studio','shop','store','care','homes','build','design','market','hotel','travel','yoga','nails','hair','fashion','beauty','event']

  // Subdomain zones where the host alone proves the builder. Values are
  // objects now (name + category + confidence) — wixsite.com sites are
  // no-code template sites, NOT AI builds, and must be labelled as such.
  const AI_SUBDOMAIN_BUILDERS = {
    'lovable.app':    { name: 'Lovable', category: 'AI_BUILDER', conf: 0.99 },
    'framer.website': { name: 'Framer',  category: 'AI_BUILDER', conf: 0.99 },
    'durable.site':   { name: 'Durable', category: 'AI_BUILDER', conf: 0.95 },
    'wixsite.com':    { name: 'Wix',     category: 'NO_CODE',    conf: 0.95 },
  }
  const AI_BUILDER_MARKERS = [
    { builder: 'Lovable',      category: 'AI_BUILDER', conf: 0.9,  tests: [/lovable-uploads\//i, /lovable-logo-mono/i] },
    { builder: 'Framer',       category: 'AI_BUILDER', conf: 0.9,  tests: [/framerusercontent\.com/i, /data-framer-/i] },
    { builder: 'Durable',      category: 'AI_BUILDER', conf: 0.9,  tests: [/cdn\.durable\.co/i, /<meta[^>]+generator[^>]+durable/i] },
    { builder: 'Hostinger AI', category: 'AI_BUILDER', conf: 0.85, tests: [/<meta[^>]+name=["']generator["'][^>]*hostinger/i] },
    { builder: 'Wix',          category: 'NO_CODE',    conf: 0.9,  tests: [/static\.wixstatic\.com/i, /<meta[^>]+generator[^>]+wix\.com/i] },
    { builder: 'Webflow',      category: 'NO_CODE',    conf: 0.9,  tests: [/cdn\.prod\.website-files\.com/i, /data-wf-page/i] },
    { builder: 'Squarespace',  category: 'NO_CODE',    conf: 0.9,  tests: [/static1\.squarespace\.com/i, /assets\.squarespace\.com/i, /squarespace\.com\/assets/i] },
  ]
  // Builder "site missing" pages — urlscan indexes plenty of taken-down
  // free-host sites (verified live: whole recent Framer/Wix result pages were
  // these). They carry no builder markers, but the title check is cheaper
  // than marker scanning and gives a cleaner "dead" verdict.
  const AI_DEAD_TITLES = [
    /^site not found\s*\|\s*framer/i,
    /^404 error:\s*page not found\s*\|\s*wix/i,
    /^page not found/i,
    /^site (not found|unavailable|suspended)/i,
  ]
  // "AI wrote this" copy heuristics — each match counts once (spec §5.2).
  const AI_COPY_PATTERNS = [
    /in today's fast-paced/i, /we pride ourselves on/i, /our journey began/i,
    /look no further/i, /elevate your/i, /seamless(?:ly)?/i, /game.?chang(?:er|ing)/i,
    /your one-stop/i, /whether you're a/i, /cutting-edge (?:solutions|technology)/i,
    /at .{2,30}, we believe/i, /unparalleled/i, /delve into/i,
    /transform(?:ing)? the way you/i, /a game-changer/i, /changed my business/i
  ]

  // ── Country identification (multi-signal, reliability order):
  //   1. ccTLD — .ng / .co.uk / .ca … (only meaningful on custom domains)
  //   2. printed phone prefixes — +234, +44, +91 … read from the page text
  //   3. LLM content guess (addresses, city names, currency, language) in the
  //      deep report
  // Server geo (urlscan page.country) is deliberately NOT used — free-builder
  // sites are served from the builder's CDN, which would label every
  // framer.website "US" no matter where the business actually is.
  const COUNTRY_LABELS = {
    NG: '🇳🇬 Nigeria', GH: '🇬🇭 Ghana', KE: '🇰🇪 Kenya', ZA: '🇿🇦 South Africa', EG: '🇪🇬 Egypt',
    US: '🇺🇸 United States', UK: '🇬🇧 United Kingdom', CA: '🇨🇦 Canada', AU: '🇦🇺 Australia',
    IN: '🇮🇳 India', PK: '🇵🇰 Pakistan', PH: '🇵🇭 Philippines', ID: '🇮🇩 Indonesia', MY: '🇲🇾 Malaysia', SG: '🇸🇬 Singapore',
    DE: '🇩🇪 Germany', FR: '🇫🇷 France', IT: '🇮🇹 Italy', ES: '🇪🇸 Spain', NL: '🇳🇱 Netherlands',
    IE: '🇮🇪 Ireland', PT: '🇵🇹 Portugal', BR: '🇧🇷 Brazil', MX: '🇲🇽 Mexico', AR: '🇦🇷 Argentina',
    JP: '🇯🇵 Japan', AE: '🇦🇪 UAE', SA: '🇸🇦 Saudi Arabia', TR: '🇹🇷 Turkey', VN: '🇻🇳 Vietnam'
  }
  const COUNTRY_CCTLDS = {
    ng: 'NG', gh: 'GH', ke: 'KE', za: 'ZA', eg: 'EG', tz: 'KE', ug: 'KE', ma: 'EG', et: 'KE',
    uk: 'UK', us: 'US', ca: 'CA', au: 'AU', nz: 'AU', ie: 'IE',
    in: 'IN', pk: 'PK', bd: 'IN', ph: 'PH', id: 'ID', my: 'MY', sg: 'SG',
    de: 'DE', fr: 'FR', it: 'IT', es: 'ES', pt: 'PT', nl: 'NL', be: 'NL', ch: 'DE', at: 'DE',
    se: 'DE', no: 'DE', dk: 'DE', fi: 'SE', pl: 'DE', cz: 'DE', ro: 'DE', gr: 'DE', tr: 'TR',
    br: 'BR', mx: 'MX', ar: 'AR', cl: 'AR', co: 'MX',
    jp: 'JP', kr: 'JP', cn: 'JP', hk: 'JP', tw: 'JP', vn: 'VN', th: 'VN',
    il: 'TR', ae: 'AE', sa: 'AE'
  }
  const COUNTRY_PHONE = [
    ['+880', 'IN'], ['+852', 'JP'], ['+886', 'JP'], ['+234', 'NG'], ['+254', 'KE'],
    ['+233', 'GH'], ['+255', 'KE'], ['+256', 'KE'], ['+212', 'EG'], ['+351', 'PT'],
    ['+358', 'DE'], ['+353', 'IE'], ['+972', 'TR'], ['+971', 'AE'], ['+966', 'AE'],
    ['+27', 'ZA'], ['+20', 'EG'], ['+44', 'UK'], ['+91', 'IN'], ['+92', 'PK'],
    ['+63', 'PH'], ['+62', 'ID'], ['+60', 'MY'], ['+65', 'SG'], ['+49', 'DE'],
    ['+33', 'FR'], ['+39', 'IT'], ['+34', 'ES'], ['+31', 'NL'], ['+32', 'NL'],
    ['+41', 'DE'], ['+43', 'DE'], ['+46', 'DE'], ['+47', 'DE'], ['+45', 'DE'],
    ['+48', 'DE'], ['+40', 'DE'], ['+30', 'DE'], ['+90', 'TR'], ['+55', 'BR'],
    ['+52', 'MX'], ['+54', 'AR'], ['+56', 'AR'], ['+57', 'MX'], ['+81', 'JP'],
    ['+82', 'JP'], ['+86', 'JP'], ['+84', 'VN'], ['+66', 'VN'], ['+61', 'AU'],
    ['+64', 'AU'], ['+1', 'US']
  ]
  const COUNTRY_LANG = { de: 'DE', fr: 'FR', es: 'ES', it: 'IT', nl: 'NL', pt: 'PT', tr: 'TR', vi: 'VN', id: 'ID', pl: 'DE' }
  function detectCountry(host, text, html) {
    const h = String(host || '').toLowerCase()
    const t = String(text || '')
    for (const [cc, code] of Object.entries(COUNTRY_CCTLDS)) {
      if (h.endsWith('.' + cc)) return { code, label: COUNTRY_LABELS[code], why: [`.${cc} domain`] }
    }
    const counts = new Map()
    for (const [prefix, code] of COUNTRY_PHONE) {
      const rx = code === 'US' ? /\+1[\s(.-]{0,2}\d/g : new RegExp('\\' + prefix + '[\\s(.-]{0,2}\\d', 'g')
      const n = (t.match(rx) || []).length
      if (n) counts.set(code, (counts.get(code) || 0) + n)
    }
    let best = null
    for (const [code, n] of counts) if (!best || n > best.n) best = { code, n }
    if (best) return { code: best.code, label: COUNTRY_LABELS[best.code], why: [`${best.code} phone numbers ×${best.n}`] }
    // Last-resort signal: the page's declared language (de/fr/es/it/nl/pt…).
    // Weak on its own — a .com with lang="en" proves nothing — so it only
    // fires when the domain and the phones stayed silent.
    const lang = (String(html || '').match(/<html[^>]*?\slang=["']([a-z]{2})(?:[-_][a-zA-Z]{2})?["']/i) || [])[1]
    if (lang && COUNTRY_LANG[lang.toLowerCase()]) {
      const code = COUNTRY_LANG[lang.toLowerCase()]
      return { code, label: COUNTRY_LABELS[code], why: [`page language "${lang}"`] }
    }
    return null
  }

  function aiDomainAllowed(host) {
    if (!/^[a-z0-9][a-z0-9.-]*$/.test(host) || host.includes('..')) return false
    const big = AI_HUNT_BIG_HOSTS.find(s => host === s || host.endsWith('.' + s))
    if (!big) return true   // lovable.app: every subdomain is an AI-built site
    const sub = host.slice(0, -(big.length + 1))
    return !!sub && AI_HUNT_KEYWORDS.some(k => sub.includes(k))
  }

  function huntCountButtons(srcKey, tier, mode = 'business', country = 'any', age = 'newest') {
    const countRow = tier === 'daily'   ? [[B(`🎁 Free hunt (${DAILY_RESULT_CAP})`, `huntgo:${srcKey}:${DAILY_RESULT_CAP}`)]]
                   : tier === 'onetime' ? [[B(`🎁 Free hunt (${FREE_RESULT_CAP})`, `huntgo:${srcKey}:${FREE_RESULT_CAP}`)]]
                   : [[B('10', `huntgo:${srcKey}:10`), B('20', `huntgo:${srcKey}:20`), B('50', `huntgo:${srcKey}:50`)]]
    const cbtn = (code, name) => B(country === code ? `${name} ✅` : name, `huntcountry:${code}`)
    return [...countRow, [
      B(mode === 'business' ? '🏢 Business sites only ✅' : '🏢 Business sites only', 'huntmode:business'),
      B(mode === 'all' ? '🌐 Show everything ✅' : '🌐 Show everything', 'huntmode:all')
    ], [
      B(country === 'any' ? '🌍 Any country ✅' : '🌍 Any country', 'huntcountry:any'),
      B('✍️ Other country', 'countryhint')
    ], [
      cbtn('ng', '🇳🇬 NG'), cbtn('us', '🇺🇸 US'), cbtn('uk', '🇬🇧 UK'), cbtn('in', '🇮🇳 IN'), cbtn('ca', '🇨🇦 CA')
    ], [
      cbtn('gh', '🇬🇭 GH'), cbtn('ke', '🇰🇪 KE'), cbtn('za', '🇿🇦 ZA'), cbtn('ph', '🇵🇭 PH'), cbtn('de', '🇩🇪 DE')
    ], [
      B(`🗓 Sites from: ${ageLabel(age)} ▸`, `huntage:${srcKey}`)
    ]]
  }

  // Per-user FB run mode — 'pc' (default: runs on the user's own computer,
  // safest for the FB login) or 'cloud' (GitHub Actions, needs the
  // FB_STATE_JSON secret + ALLOW_FB_ON_GITHUB=true).
  async function getFbRunOn(userId) {
    try {
      const { result } = await redis('GET', `fb:runon:${userId}`)
      return result === 'cloud' ? 'cloud' : 'pc'
    } catch { return 'pc' }
  }

  // Per-user AI Hunter filter mode — 'business' (default) drops developer
  // portfolios/demos/side projects; 'all' shows everything, tagged.
  async function getHuntMode(userId) {
    try {
      const { result } = await redis('GET', `hunt:mode:${userId}`)
      return result === 'all' ? 'all' : 'business'
    } catch { return 'business' }
  }

  // Per-user AI Hunter country filter — 'any' (default) or a 2-letter code.
  async function getHuntCountry(userId) {
    try {
      const { result } = await redis('GET', `hunt:country:${userId}`)
      return (result && COUNTRY_LABELS[result.toUpperCase()]) ? result.toLowerCase() : 'any'
    } catch { return 'any' }
  }

  // Per-user hunt freshness window — the /hunt twin of /scout's date picker.
  // 'newest' (default) prefers the freshest certs but WIDENS automatically
  // when a dig rounds past them, because an unseen 3-week-old site you never
  // received still beats an empty chat. Explicit picks stay strict.
  const HUNT_AGES = ['newest', 'last7', 'last30', 'thismonth', 'any']
  async function getHuntAge(userId) {
    try {
      const { result } = await redis('GET', `hunt:age:${userId}`)
      return HUNT_AGES.includes(result) ? result : 'newest'
    } catch { return 'newest' }
  }

  function ageLabel(age) {
    if (age === 'last7') return 'Last 7 days'
    if (age === 'last30') return 'Last 30 days'
    if (age === 'thismonth') return 'This month'
    if (age === 'any') return 'Any age'
    return 'Newest first (≤14 days)'
  }

  // Freshness cut for one pool candidate. `dig` = which archive round this
  // candidate came from; the default 'newest' window widens 14d → 30d → 90d
  // → any as the dig goes deeper. Candidates without a birth timestamp pass
  // (let the live checks decide).
  function huntAgeOk(c, age, dig = 0) {
    if (!c || !c.notBefore) return true
    if (age === 'any') return true
    if (age === 'last7') return Date.now() - c.notBefore <= 7 * 86400000
    if (age === 'last30') return Date.now() - c.notBefore <= 30 * 86400000
    if (age === 'thismonth') {
      const d = new Date()
      return c.notBefore >= Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1)
    }
    const days = dig <= 0 ? (parseInt(process.env.HUNT_MAX_CERT_AGE_DAYS) || 14)
               : dig === 1 ? 30
               : dig === 2 ? 90
               : 36500
    return Date.now() - c.notBefore <= days * 86400000
  }

  function huntAgeKeyboard(srcKey, age) {
    const row = (val, label) => [[{ text: age === val ? `${label} ✅` : label, callback_data: `hageset:${srcKey}:${val}` }]]
    return [
      ...row('newest', '🆕 Newest first (≤14 days)'),
      ...row('last7', '🕐 Last 7 days'),
      ...row('last30', '🕐 Last 30 days'),
      ...row('thismonth', '📅 This month'),
      ...row('any', '♾ Any age — digs the whole archive'),
      [{ text: '« Back', callback_data: `hunt:${srcKey}` }]
    ]
  }

  // How deep one hunt may dig into the archive. crt.sh zones (TIER A) slice
  // 400 certs per round from the 20h cache, so 12 rounds ≈ 4,800 certs deep.
  // urlscan zones (TIER B) physically cap at its ~30-day public index — round
  // 3 already covers it. Fixed age windows (last7/last30/thismonth) can't be
  // widened by digging, so 3 rounds covers their whole pool too.
  function huntMaxDig(src, age) {
    if (src && src.tier === 'B') return 3
    if (age === 'last7' || age === 'last30' || age === 'thismonth') return 3
    return parseInt(process.env.HUNT_MAX_DIG) || 12
  }

  // ── Seen-memory rules (v7.3 — fixes the "checked 0 domains, 0 matched" loop).
// Every checked domain used to be blocked forever, so after a day of testing
// the whole archive was "seen" and hunts checked literally nothing while the
// pings kept saying "digging". Now the seen memory is smart:
//   • dead sites          → blocked forever (re-checking them is wasted time)
//   • delivered leads     → blocked forever (you already got them — no dupes)
//   • developer-skipped   → re-checkable once the mode filter allows devs
//   • country-skipped     → re-checkable once the country filter changes/relaxes
//   • legacy entries (pre-v7.3, no skip info) → re-checkable exactly once,
//     then re-marked with the new format (one-time re-check wave, after which
//     the memory is precise again).
  const normC = c => { c = String(c || '').toUpperCase(); return c === 'CA' ? 'US' : c }
  function seenBlocks(s, mode, country) {
    if (!s) return false
    if (s.status !== 'OK') return true                       // dead — never again
    if (s.skip === '') return true                           // delivered — never re-deliver
    if (s.skip === 'dev') return mode !== 'all'              // devs now allowed? re-check
    if (s.skip === 'stub') return true                       // live-but-empty page — never again
    if (s.skip === 'country') {
      if (!country || country === 'any') return false        // filter gone → re-check
      return normC(s.skipC) === normC(country)               // same target? stays skipped
    }
    return false                                             // legacy entry — one re-check
  }

  // URLs of results that passed every hunt filter (live + builder + business
  // mode + country) — the pool the 🔬 DEEP SEARCH ALL button draws from.
  // After a top-up (h.topUpUsed) the country filter only drops PROVEN
  // mismatches, so the added unverified sites are deep-searchable too.
  function huntGoodUrls(h) {
    const isSkippedDev = r => h.mode === 'business' && r.kind === 'DEVELOPER'
    const hasC = !!(h.country && h.country !== 'any')
    const provenMiss = r => hasC && r.country &&
      (normC(h.country) === 'US'
        ? (r.country.code !== 'US' && r.country.code !== 'CA')
        : r.country.code !== h.country.toUpperCase())
    // STRICT (no top-up): a site must PROVE the country — no signal at all
    // counts as a miss while proven leads are still being found.
    // TOP-UP mode: only PROVEN mismatches are dropped.
    const countryOk = r => !hasC || (h.topUpUsed ? !provenMiss(r) : (!!r.country && !provenMiss(r)))
    return {
      urls: [...new Set(h.results.filter(r => r.status === 'OK' && r.builder && !isSkippedDev(r) && countryOk(r)).map(r => r.url))],
      skippedDev: h.results.filter(r => r.status === 'OK' && r.builder && isSkippedDev(r)).length,
      skippedCountry: (hasC && !h.topUpUsed) ? h.results.filter(r => r.status === 'OK' && r.builder && !isSkippedDev(r) && (!r.country || provenMiss(r))).length : 0,
      dead: h.results.filter(r => r.status !== 'OK').length
    }
  }

  // The 🔬 DEEP SEARCH ALL button — attached to EVERY hunt message that has
  // at least one deliverable result (progress pings included), so the button
  // is never "missing at the end" again. The queue it saves is an OFFER:
  // started=false until the user actually taps the button, so it can never
  // hijack the pings that are meant to keep the hunt digging.
  async function attachDeepButton(chatId, userId, userQueue, h, reply) {
    const good = huntGoodUrls(h)
    const done = new Set(h.deepDone || [])
    const urls = good.urls.filter(u => !done.has(u))
    if (!urls.length) return reply
    // A deep search the user explicitly started keeps its queue — never
    // clobber a run in progress with a fresh offer.
    if (userQueue.deepQ && userQueue.deepQ.started && userQueue.deepIdx < userQueue.deepQ.urls.length) return reply
    userQueue.deepQ = { urls, label: h.label, started: false }
    userQueue.deepIdx = 0
    await saveUserQueue(userId, userQueue)
    return { reply, keyboard: [[B(`🔬 DEEP SEARCH ALL ${urls.length}`, 'deepsearch:go'), B('✋ Skip', 'deepsearch:skip')]] }
  }

  // One round of pool building for a hunt. dig=0 fetches the newest slice;
  // each further round digs deeper: crt.sh steps 200 certs further back in
  // time, urlscan widens its scan window (public index holds ~30 days).
  // Cross-fallback: crt.sh zones fall back to urlscan when crt.sh 502s (it
  // does that a lot) and vice versa — a dead source never kills the run.
  async function buildHuntPool(src, dig = 0) {
    const pools = await Promise.all(src.suffixes.map(async s => {
      if (src.tier === 'A') {
        const crt = await fetchCrtshNewestDomains(s, 400, dig * 400)
        if (crt) return crt
        return await fetchUrlscanBuilderDomains(s, 200, 4 + dig * 10)
      }
      const us = await fetchUrlscanBuilderDomains(s, 200, 4 + dig * 10)
      if (us && us.length) return us
      return await fetchCrtshNewestDomains(s, 400, dig * 400) || []
    }))
    if (pools.every(p => p === null || (Array.isArray(p) && !p.length))) return []
    const byDom = new Map()
    for (const c of pools.filter(Boolean).flat()) {
      const prev = byDom.get(c.domain)
      if (!prev || c.notBefore > prev.notBefore) byDom.set(c.domain, c)
    }
    return [...byDom.values()].sort((a, b) => b.notBefore - a.notBefore)
  }

  // Newest certs for one builder suffix (TIER A only). Returns null on
  // failure (crt.sh 502s are normal under load — 3 attempts, growing
  // backoff), [] when genuinely empty. Uses the same CRTSH_RELAY_URL relay
  // as the store-age lookups when set.
  async function fetchCrtshNewestDomains(suffix, limit = 400, offset = 0) {
    // 20-hour Redis cache of the newest-first list — deep digs (round 1..12)
    // slice from the cache instead of re-downloading crt.sh's full JSON every
    // round, which also makes a slow/502-ing crt.sh unable to stall a dig.
    try {
      const { result } = await redis('GET', `hunt:crtcache:${suffix}`)
      if (result) {
        const cached = JSON.parse(result)
        if (Array.isArray(cached) && cached.length) return cached.slice(offset, offset + limit)
      }
    } catch { /* cache is best-effort */ }
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        const r = await fetch(`${CRTSH_BASE}?q=${encodeURIComponent('%.' + suffix)}&output=json`,
          { signal: AbortSignal.timeout(25000), headers: { 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AIHunter/1.0' } })
        if (!r.ok) { if (attempt < 2) await new Promise(r2 => setTimeout(r2, attempt ? 10000 : 4000)); continue }
        const rows = await r.json()
        const newest = new Map()
        for (const row of rows || []) {
          const nb = Date.parse(row.not_before || '') || 0
          for (let n of String(row.name_value || row.common_name || '').split('\n')) {
            n = n.trim().toLowerCase().replace(/^\*\./, '').replace(/\.$/, '')
            if (!n.endsWith('.' + suffix) || !aiDomainAllowed(n)) continue
            if (nb >= (newest.get(n) || 0)) newest.set(n, nb)
          }
        }
        const all = [...newest.entries()].sort((a, b) => b[1] - a[1]).slice(0, 6000)
          .map(([domain, notBefore]) => ({ domain, notBefore }))
        try { await redis('SET', `hunt:crtcache:${suffix}`, JSON.stringify(all), 'EX', 72000) } catch {}
        return all.slice(offset, offset + limit)
      } catch (e) {
        if (attempt < 2) await new Promise(r2 => setTimeout(r2, attempt ? 10000 : 4000))
      }
    }
    return null
  }

  // TIER B discovery — urlscan's index of recent public scans. These builder
  // zones sit behind a single wildcard certificate, so crt.sh can't enumerate
  // them (verified live: crt.sh holds exactly one `*.framer.website` row).
  // Two things this query must keep, both verified live today:
  //   1. page.status:200 — without it the pool is dominated by taken-down
  //      phishing/stub pages that will just burn the fetch stage.
  //   2. the FULL page.url, not just the domain — Wix free sites live at a
  //      PATH (sub.wixsite.com/mysite); the bare subdomain root 404s.
  // Same shape as the crt.sh pool: { domain, notBefore } plus url.
  async function fetchUrlscanBuilderDomains(suffix, limit = 200, daysBack = 4) {
    // urlscan's public search index only keeps ~30 days — clamp so deeper
    // digs stay inside what the API can actually answer.
    const span = Math.min(Math.max(daysBack, 1), 30)
    const to = new Date().toISOString().slice(0, 10)
    const from = new Date(Date.now() - span * 86400000).toISOString().slice(0, 10)
    const query = `page.domain:${suffix} AND page.status:200 AND date:[${from} TO ${to}]`
    const found = new Map()   // domain -> { domain, url, notBefore }
    let searchAfter = null
    for (let page = 0; page < 4 && found.size < limit; page++) {
      const data = await fetchUrlscanPage(query, searchAfter)
      if (!data) break
      const items = data.results || []
      if (!items.length) break
      for (const item of items) {
        const pageUrl = String(item.page?.url || '')
        const m = pageUrl.match(/^https?:\/\/([^/]+)/i)
        if (!m) continue
        const host = m[1].toLowerCase().replace(/^www\./, '')
        // Builder-internal preview/staging subdomains (verified live:
        // *.preview.durable.site is Durable's own test bench) are never leads.
        if (/(^|\.)preview\./.test(host)) continue
        if (!host.endsWith('.' + suffix) || !aiDomainAllowed(host)) continue
        const t = Date.parse(item.task?.time || '') || 0
        const prev = found.get(host)
        if (!prev || t > prev.notBefore) found.set(host, { domain: host, url: pageUrl, notBefore: t })
      }
      const last = items[items.length - 1]
      if (!last?.sort || items.length < 100) break
      searchAfter = last.sort.join(',')
    }
    return [...found.values()].sort((a, b) => b.notBefore - a.notBefore).slice(0, limit)
  }

  function htmlToVisibleText(html) {
    return String(html || '')
      .replace(/<script[\s\S]*?<\/script>/gi, ' ')
      .replace(/<style[\s\S]*?<\/style>/gi, ' ')
      .replace(/<[^>]+>/g, ' ')
      .replace(/&[a-z#0-9]+;/gi, ' ')
      .replace(/\s+/g, ' ')
      .trim()
  }

  function aiCopyScore(text) {
    const words = Math.max(1, text.split(' ').filter(Boolean).length)
    let hits = 0
    for (const p of AI_COPY_PATTERNS) if (p.test(text)) hits++
    return Math.min(40, Math.round((hits / (words / 100)) * 25))
  }

  function detectAiBuilder(host, html) {
    for (const [suffix, info] of Object.entries(AI_SUBDOMAIN_BUILDERS)) {
      if (host === suffix || host.endsWith('.' + suffix)) return { builder: info.name, confidence: info.conf, category: info.category }
    }
    for (const m of AI_BUILDER_MARKERS) {
      if (m.tests.some(t => t.test(html))) return { builder: m.builder, confidence: m.conf, category: m.category }
    }
    return null
  }

  // ── Business vs developer/portfolio classifier (rules only, no extra
  // network calls). Decides lead_kind for the 🏢 Business-sites-only toggle.
  // DEV_HOST_SEGMENTS are matched as EXACT hyphen/dot segments of the
  // subdomain label — "dev" must not match "devonplumbing".
  const AI_DEV_HOST_SEGMENTS = ['portfolio', 'demo', 'test', 'clone', 'playground', 'sandbox', 'staging', 'dev', 'v1', 'v2', 'v3', 'copy', 'backup', 'template', 'my', 'site']
  const AI_DEV_TEXT_SIGNALS = [
    ['portfolio',            /portfolio/i],
    ['developer wording',    /\b(software|web|front.?end|back.?end|full.?stack)\s+(engineer|developer)\b/i],
    ['"hire me"',            /\bhire me\b/i],
    ['resume / CV',          /\bmy (resume|cv)\b|download my (resume|cv)/i],
    ['side project',         /\bside project\b|\bhackathon\b/i],
    ['"built with" credit',  /built with (lovable|bolt|v0|framer|durable|wix|wordpress)/i],
    ['demo/test notice',     /this is a (demo|test|sample)|sample (project|site)|\bplayground\b/i],
    ['placeholder text',     /lorem ipsum/i],
    ['placeholder names',    /\b(john|jane) doe\b|\bacme (corp|inc|llc|company)\b|\byour (company|business) name\b/i],
    ['example.com email',    /@(example\.com|example\.org|test\.com)\b/i],
    ['github link',          /(www\.)?github\.com\//i],
  ]
  const AI_BIZ_TEXT_SIGNALS = [
    ['phone (tel: link)',    /href=["']tel:/i],
    ['prices',               /[$\u00a3\u20ac]\s?\d|\b\d{1,3}(?:[.,]\d{3})+\s?(?:\u20ac|USD|EUR|GBP)\b/i],
    ['booking widget',       /calendly\.com|booksy\.|squareup\.com\/appointments|acuityscheduling|setmore|simplybook/i],
    ['street address',       /\b(street|road|avenue|suite|boulevard|blvd|lane)\b/i],
    ['opening hours',        /opening hours|business hours|\bmon(day)?\s*[-\u2013]\s*(fri|sat|sun)/i],
    ['contact page',         /href=["'][^"']*contact[^"']*["']/i],
  ]

  function classifySiteKind(host, html) {
    const label = (host.split('.')[0] || '').toLowerCase()
    const segments = label.split(/[-_.]/)
    const text = htmlToVisibleText(html).slice(0, 8000)
    const raw = html.slice(0, 150000)
    const dev = [], biz = []
    for (const [name, rx] of AI_DEV_TEXT_SIGNALS) if (rx.test(raw) || rx.test(text)) dev.push(name)
    for (const [name, rx] of AI_BIZ_TEXT_SIGNALS) if (rx.test(raw) || rx.test(text)) biz.push(name)
    for (const w of AI_DEV_HOST_SEGMENTS) {
      if (segments.includes(w)) { dev.push(`"${w}" in the site address`); break }
    }
    if (AI_HUNT_KEYWORDS.some(k => label.includes(k))) biz.push('business niche in the site address')
    const internalLinks = new Set(raw.match(/href=["']\/[a-z0-9][a-z0-9\-/]{0,40}["']/gi) || [])
    if (!biz.length && internalLinks.size < 3) dev.push('single-page site with no business signals')
    let kind = 'UNCERTAIN'
    if (dev.length >= 2) kind = 'DEVELOPER'
    else if (biz.length >= 2) kind = 'REAL_BUSINESS'
    return { kind, dev, biz }
  }

  function aiSiteWeaknesses(html) {
    const w = []
    if (/lovable-logo-mono/i.test(html)) w.push("default Lovable logo still in place")
    if (!/<meta[^>]+name=["']description["']/i.test(html)) w.push('no meta description')
    const tm = html.match(/<title[^>]*>([^<]*)<\/title>/i)
    const title = tm ? tm[1].trim() : ''
    if (!title || /^(home|index|welcome|untitled|new (site|website|project))$/i.test(title)) w.push(`generic title tag${title ? ` ('${title}')` : ''}`)
    const internalLinks = new Set(html.match(/href=["']\/[a-z0-9][a-z0-9\-/]{0,40}["']/gi) || [])
    if (internalLinks.size < 3) w.push('single-page site (no real pages/nav)')
    if (/your[._-]?email@example\.com|lorem ipsum/i.test(html)) w.push('placeholder content left behind')
    return w
  }

  // Free, key-less RDAP fallback for the domain owner's email (custom domains
  // only — registrars often redact, so this is a fallback, never primary).
  async function rdapEmail(domain) {
    try {
      const r = await fetch(`https://rdap.org/domain/${domain}`,
        { signal: AbortSignal.timeout(6000), headers: { Accept: 'application/rdap+json' } })
      if (!r.ok) return null
      const data = await r.json()
      for (const ent of data.entities || []) {
        if (!(ent.roles || []).some(x => ['registrant', 'administrative', 'abuse', 'technical'].includes(x))) continue
        for (const item of ent.vcardArray?.[1] || []) {
          if (item[0] === 'email' && item[3]) return String(item[3])
        }
      }
    } catch {}
    return null
  }

  // Full single-site pass: fetch homepage raw HTML -> fingerprint the builder,
  // score the copy for "AI wrote this", pull contacts (homepage -> contact
  // pages -> socials -> RDAP), and list pitchable weaknesses.
  // certMs (optional) = the discovery timestamp (cert not_before / urlscan
  // scan time) — shown on the lead card as 🆕 date so you can see how new it is.
  async function analyzeAiSite(url, certMs = 0) {
    const host = url.replace(/^https?:\/\//, '').split('/')[0].toLowerCase()
    const out = { url, host, status: 'dead', builder: null, confidence: 0, category: 'HUMAN',
      ai_score: 0, emails: [], socials: {}, formUrl: '', weaknesses: [], title: '', country: null,
      kind: 'UNCERTAIN', kindWhy: null, certDate: certMs ? new Date(certMs).toISOString().slice(0, 10) : '' }
    let html = ''
    try {
      const r = await fetch(url, { signal: AbortSignal.timeout(8000), redirect: 'follow',
        headers: { 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36' } })
      if (![200, 401, 403].includes(r.status)) return out
      html = (await r.text()).slice(0, 500000)
      out.status = 'OK'
    } catch { return out }

    const tm = html.match(/<title[^>]*>([^<]*)<\/title>/i)
    out.title = tm ? tm[1].trim().slice(0, 60) : ''
    // Taken-down builder pages ("Site Not Found | Framer", Wix 404 stubs —
    // both seen live in urlscan's index) return HTTP 200 but are dead ends:
    // stop here before wasting contact-page fetches on them.
    if (AI_DEAD_TITLES.some(rx => rx.test(out.title))) return out
    const copyPts = aiCopyScore(htmlToVisibleText(html))
    const det = detectAiBuilder(host, html)
    if (det) {
      out.builder = det.builder; out.confidence = det.conf; out.category = det.category
      out.ai_score = Math.min(100, 60 + copyPts)
    } else {
      out.ai_score = copyPts
      // No stable v0/Bolt marker — Next.js signals + high AI-copy = heuristic hit.
      if ((html.includes('/_next/') || html.includes('__next')) && copyPts >= 40) {
        out.builder = 'v0/Bolt?'; out.confidence = 0.5; out.category = 'LIKELY_AI'
      }
    }
    out.weaknesses = aiSiteWeaknesses(html)
    out.country = detectCountry(host, htmlToVisibleText(html).slice(0, 12000), html)
    const kind = classifySiteKind(host, html)
    out.kind = kind.kind
    out.kindWhy = { dev: kind.dev, biz: kind.biz }

    // Contacts, in priority order: inline emails -> contact pages -> socials -> RDAP.
    out.emails = [...new Set(cleanEmails(html))].slice(0, 3)
    out.socials = extractSocials(html)
    if (!out.emails.length) {
      // Keep the original path when the site lives at one (Wix free sites:
      // sub.wixsite.com/mysite — probing /contact at the bare host 404s).
      const base = url.replace(/\/$/, '')
      const pages = await Promise.all(['/contact', '/contact-us', '/about'].map(async p => {
        try {
          const r2 = await fetch(base + p, { signal: AbortSignal.timeout(5000), redirect: 'follow',
            headers: { 'User-Agent': 'Mozilla/5.0' } })
          if (!r2.ok) return null
          const h2 = (await r2.text()).slice(0, 300000)
          return { url: base + p, emails: cleanEmails(h2), socials: extractSocials(h2), hasForm: /<form[\s>]/i.test(h2) }
        } catch { return null }
      }))
      for (const pg of pages.filter(Boolean)) {
        if (pg.emails.length && !out.emails.length) out.emails = [...new Set(pg.emails)].slice(0, 3)
        if (!out.formUrl && pg.hasForm) out.formUrl = pg.url
        out.socials = { ...out.socials, ...pg.socials }
      }
      const isBuilderSub = Object.keys(AI_SUBDOMAIN_BUILDERS).some(s => host.endsWith('.' + s)) ||
        AI_HUNT_BIG_HOSTS.some(s => host.endsWith('.' + s))
      if (!out.emails.length && !isBuilderSub) {
        const rdap = await rdapEmail(host)
        if (rdap) out.emails = [rdap]
      }
    }
    if (!out.formUrl && !out.emails.length && /<form[\s>]/i.test(html)) out.formUrl = url
    out.email_status = {}
    for (const em of out.emails.slice(0, 3)) {
      try { out.email_status[em] = (await verifyEmail(em)).status } catch { out.email_status[em] = 'unknown' }
    }
    out.socials = await validateSocials(out.socials)
    return out
  }

  const KIND_TAGS = { REAL_BUSINESS: '🏢 real business', DEVELOPER: '👨‍💻 developer/portfolio', UNCERTAIN: '❔ unclear' }

  function aiLeadCard(lead, idx, showWhy = false) {
    const contactBits = []
    if (lead.emails.length) {
      const marked = lead.emails.map(em => em + (lead.email_status?.[em] === 'verified' ? ' ✅' : lead.email_status?.[em] === 'invalid' ? ' ❌' : ' ⚠️'))
      contactBits.push(`📧 ${marked.join(', ')}`)
    }
    const socialBits = Object.entries(lead.socials || {}).map(([k, v]) => `${k}: ${v}`)
    if (socialBits.length) contactBits.push(`💬 ${socialBits.join(' · ')}`)
    if (lead.formUrl) contactBits.push(`📝 form: ${lead.formUrl}`)
    const conf = lead.confidence ? ` (conf ${lead.confidence.toFixed(2)})` : ''
    const kindTag = KIND_TAGS[lead.kind] || ''
    const whyLines = []
    if (showWhy && lead.kindWhy) {
      if (lead.kindWhy.dev.length) whyLines.push(`why dev: ${lead.kindWhy.dev.join(', ')}`)
      if (lead.kindWhy.biz.length) whyLines.push(`why business: ${lead.kindWhy.biz.join(', ')}`)
    }
    return `${idx}. 🔗 ${lead.url}` +
      (lead.title ? `\n    🏷️ ${lead.title}` : '') +
      `\n    🛠 ${lead.builder || 'unknown'}${conf} · ai_score: ${lead.ai_score}` +
      (kindTag ? ` · ${kindTag}` : '') +
      (lead.certDate ? `\n    🆕 spotted: ${lead.certDate}` : '') +
      (lead.country && lead.country.code ? `\n    🌍 ${lead.country.label}${lead.country.why && lead.country.why.length ? ` (${lead.country.why[0]})` : ''}` : '') +
      `\n    ${contactBits.length ? contactBits.join('\n    ') : '⚠️ no public contact found'}` +
      (lead.weaknesses.length ? `\n    ⚠️ Weak: ${lead.weaknesses.join('; ')}` : '') +
      whyLines.map(w => `\n    ℹ️ ${w}`).join('')
  }

  async function startAiHunt(chatId, userId, srcKey, want) {
    const src = AI_HUNT_SOURCES[srcKey]
    if (!src) { await send(chatId, 'Unknown builder — pick one from the 🤖 AI-Built Sites menu.'); return res.status(200).send('OK') }
    await redis('DEL', `wake:runs:${userId}`)   // fresh hunt → fresh auto-continue budget
    // Fresh hunt → a deep-search OFFER that was never tapped dies here, so an
    // old button (e.g. a 47-site queue from yesterday's hunt) can't eat the
    // pings meant for this hunt. A deep search the user explicitly started
    // pauses and stays resumable from its button.
    const preQ = await getUserQueue(userId)
    let preDirty = false
    if (preQ.deepQ) {
      if (preQ.deepQ.started) preQ.deepQ.started = false
      else { preQ.deepQ = null; preQ.deepIdx = 0 }
      preDirty = true
    }
    // A stale "send outreach messages" collector from an old finished batch
    // must never eat the pings this hunt is about to promise ("send anything
    // and I'll keep hunting"). Disarm it the moment a hunt starts.
    if (preQ.awaitingMessages) { preQ.awaitingMessages = false; preQ.messages = []; preDirty = true }
    if (preDirty) await saveUserQueue(userId, preQ)
    const mode = await getHuntMode(userId)
    const country = await getHuntCountry(userId)
    const age = await getHuntAge(userId)
    await send(chatId,
      `🤖 AI Site Hunter — ${src.label}\n\n` +
      `Scanning ${src.tier === 'A' ? 'certificate records' : 'public scans'} for ${src.label} sites, then opening each one live: ` +
      `builder check, AI-copy score, contacts, weaknesses. Hunting for ${want} lead${want === 1 ? '' : 's'}\n` +
      `Filter: ${mode === 'business' ? '🏢 business sites only (tap 🌐 in the hunt menu to include developers)' : '🌐 everything, developer sites tagged'}.\n` +
      `Country: ${country === 'any' ? '🌍 any country' : COUNTRY_LABELS[country.toUpperCase()] + ' — non-matching sites skipped'}.\n` +
      `🗓 Freshness: ${ageLabel(age)}${age === 'newest' ? ' — if you already got the newest, I dig deeper automatically' : ''}.\n\n` +
      `⏱️ Give it a few minutes — if the time budget cuts me short, send anything and I'll keep hunting.`)
    // Dig loop: round 0 = the newest slice of the zone. If every one of
    // those is already on your received list, round 1 digs 200 certs
    // deeper / widens urlscan's window instead of dying with "nothing new".
    let candidates = []
    let rawTotal = 0
    let dig = 0
    for (dig = 0; dig <= 1 && !candidates.length; dig++) {
      const pool = await buildHuntPool(src, dig)
      rawTotal += pool.length
      if (!pool.length) continue
      const seenMap = await getSeenBatch(pool.map(c => `ai:${c.domain}`))
      const unseen = pool.filter(c => !seenBlocks(seenMap[`ai:${c.domain}`], mode, country))
      const aged = unseen.filter(c => huntAgeOk(c, age, dig))
      if (aged.length) candidates = aged.slice(0, 300)
      else if (dig === 0 && age === 'newest' && unseen.length) {
        // old lenient fallback: a quiet week shouldn't zero the default run
        candidates = unseen.slice(0, 300)
      }
      if (candidates.length && dig > 0) {
        await send(chatId, `⛏ The newest sites were all ones you'd already received — dug deeper and found ${candidates.length} site${candidates.length === 1 ? '' : 's'} you haven't seen yet.`)
      }
    }
    if (!candidates.length && rawTotal) {
      // DON'T die here — queue the hunt with an empty pool and keep digging
      // (round 2, 3, … up to huntMaxDig) on every ping, exactly like a
      // mid-hunt dry pool. The archive is hundreds of certs deeper than the
      // first two slices.
      const q = await getUserQueue(userId)
      q.aiHunt = { srcKey, label: src.label, want, mode, country, age, dig, candidates: [], results: [], delivered: 0, done: false, topUpUsed: false }
      await saveUserQueue(userId, q)
      await send(chatId, `⛏ The newest ${rawTotal} certs are all already on your checked list — keeping it moving: I'll dig up to ${huntMaxDig(src, age) * 400} certs into the archive, and filter-skipped sites get re-checked where your filters now allow. Send anything to power the next dig.`)
      return await runAiHuntBatch(chatId, userId, q)
    }
    if (!candidates.length) {
      await send(chatId, `Nothing found right now — the discovery sources (crt.sh / urlscan) are overloaded or the zone is quiet. Try again in a few minutes.`)
      return res.status(200).send('OK')
    }
    const q = await getUserQueue(userId)
    q.aiHunt = { srcKey, label: src.label, want, mode, country, age, dig, candidates, results: [], delivered: 0, done: false, topUpUsed: false }
    await saveUserQueue(userId, q)
    return await runAiHuntBatch(chatId, userId, q)
  }

  // Same persistent-hunter pattern as /scout: check batches until `want` live
  // leads are found, the candidate pool runs dry, or the ~40s invocation
  // budget runs out (then one ping continues exactly where it stopped).
  async function runAiHuntBatch(chatId, userId, userQueue) {
    const h = userQueue.aiHunt
    if (!h) return res.status(200).send('OK')
    // A ping that continues this hunt proves the user isn't mid-outreach —
    // kill any stale collector from an old finished batch so it can't eat
    // the NEXT ping once this run ends.
    if (userQueue.awaitingMessages) { userQueue.awaitingMessages = false; userQueue.messages = [] }
    const deadline = Date.now() + 40000
    // Business mode: developer/portfolio leads don't count toward `want` and
    // are never delivered — but they're still checked, counted and skipped
    // loudly so you know the filter is alive.
    const isSkippedDev = r => h.mode === 'business' && r.kind === 'DEVELOPER'
    // Country filter: PROVEN mismatches (a page that shows another country)
    // always miss. A page with NO country signal at all misses too while the
    // hunt is running (proven leads fill `want` first) — but if the archive
    // runs dry before `want` is met, the top-up below delivers those tagged
    // "country unverified" instead of leaving you with zero.
    const provenMiss = r => h.country && h.country !== 'any' && r.country &&
      (normC(h.country) === 'US'
        ? (r.country.code !== 'US' && r.country.code !== 'CA')
        : r.country.code !== h.country.toUpperCase())
    const isCountryMiss = r => (h.country && h.country !== 'any') ? (!r.country || provenMiss(r)) : false
    const goodSoFar = () => h.results.filter(r => r.status === 'OK' && r.builder && !isSkippedDev(r) && !isCountryMiss(r))
    let archiveExhausted = false
    while (Date.now() < deadline && !h.done && goodSoFar().length < h.want) {
      // Pool dry mid-hunt → dig deeper instead of finishing. crt.sh steps
      // 400 certs further back each round, urlscan widens its window; the
      // dig counter lives in the Redis queue so any ping resumes the dig.
      if (!h.candidates.length) {
        if (!h.dig) h.dig = 1
        const src = AI_HUNT_SOURCES[h.srcKey]
        const maxDig = huntMaxDig(src, h.age || 'newest')
        if (!src || h.dig > maxDig) { h.done = true; break }
        await send(chatId, `⛏ Pool dry — dig round ${h.dig}/${maxDig} (archive depth ${Math.min(h.dig, maxDig) * 400} certs)…`)
        const pool = await buildHuntPool(src, h.dig)
        const round = h.dig
        h.dig++
        await saveUserQueue(userId, userQueue)
        if (!pool.length) {
          // Archive genuinely exhausted — no fake rounds, wrap up honestly.
          // archiveExhausted guards this against the h.done recomputation
          // below (dig is still < maxDig here, so without the flag the old
          // code flipped done back to false and the hunt said "dig continues
          // on your next message" FOREVER on an empty archive — the zero loop).
          archiveExhausted = true
          h.done = true
          await send(chatId, `⛏ Archive bottom reached for ${src.label} — every slice in this cache (~6,000 certs, refreshes every ~20h) is used up. Wrapping up with the honest count below.`)
          break
        }
        const seenMap = await getSeenBatch(pool.map(c => `ai:${c.domain}`))
        const fresh = pool.filter(c => !seenBlocks(seenMap[`ai:${c.domain}`], h.mode, h.country) && huntAgeOk(c, h.age || 'newest', round))
        const already = pool.length - fresh.length
        if (fresh.length) {
          h.candidates.push(...fresh.slice(0, 300))
          await send(chatId, `⛏ +${Math.min(fresh.length, 300)} site${fresh.length === 1 ? '' : 's'} to check (${already} already on your checked list) — checking now.`)
        } else {
          await send(chatId, `⛏ Round ${round}: all ${pool.length} certs already on your checked list — digging further back.`)
        }
        continue
      }
      const chunk = h.candidates.splice(0, CONCURRENCY)
      const results = await Promise.all(chunk.map(c => analyzeAiSite(c.url || `https://${c.domain}`, c.notBefore || 0)))
      h.results.push(...results)
      // Seen memory with the skip reason — delivered leads and dead sites
      // block forever, filter-skipped sites re-check when filters change.
      await markSeenBatch(chunk.map((c, i) => {
        const r = results[i]
        // 'stub' = HTTP 200 but an empty/taken-down page (dead title, no
        // builder fingerprint) — same as dead for re-check purposes.
        const skip = r.status !== 'OK' ? 'dead'
          : !r.builder ? 'stub'
          : isSkippedDev(r) ? 'dev'
          : isCountryMiss(r) ? 'country' : ''
        return [`ai:${c.domain}`, { status: r.status, builder: r.builder || '', checkedAt: new Date().toISOString(), skip, skipC: skip === 'country' ? String(h.country || '').toUpperCase() : '' }]
      }))
      await saveUserQueue(userId, userQueue)
    }
    const live = goodSoFar()
    const fresh = live.slice(h.delivered)
    const prevDelivered = h.delivered
    h.delivered = live.length
    const huntSrc = AI_HUNT_SOURCES[h.srcKey]
    const maxDig = huntMaxDig(huntSrc, h.age || 'newest')
    h.done = archiveExhausted || live.length >= h.want || (!h.candidates.length && (h.dig || 1) > maxDig)
    if (h.done && !(userQueue.deepQ && userQueue.deepQ.started && userQueue.deepIdx < userQueue.deepQ.urls.length)) await unwatchUser(userId)
    const gaveUpShort = h.done && live.length < h.want

    // ── TOP-UP (v7.3): hunt ended short of `want` with a country filter on.
    // Fill the gap from the live business sites whose page showed NO country
    // signal at all — tagged, never re-delivered, and back to excluded on
    // the next strict hunt. Better than "0 matched your filters".
    let topUp = []
    if (gaveUpShort && h.country && h.country !== 'any') {
      const chosen = new Set(live.map(r => r.url))
      const unvPool = h.results.filter(r => r.status === 'OK' && r.builder && !isSkippedDev(r) && !r.country && !chosen.has(r.url))
      if (unvPool.length) {
        const sm = await getSeenBatch(unvPool.map(r => `ai:${r.host}`))
        topUp = unvPool.filter(r => { const s = sm[`ai:${r.host}`]; return !s || s.skip === 'dev' || s.skip === 'country' }).slice(0, h.want - live.length)
      }
    }
    if (topUp.length) {
      h.topUpUsed = true
      await markSeenBatch(topUp.map(r => [`ai:${r.host}`, { status: 'OK', builder: r.builder || '', checkedAt: new Date().toISOString(), skip: '', skipC: '' }]))
      await saveUserQueue(userId, userQueue)
    }

    // Honest math of where every checked domain went (recomputed from raw
    // results — counts never disappear when they're zero, the lines do).
    // 'dead or parked' covers both unreachable sites and the HTTP-200
    // taken-down stub pages that carry no builder fingerprint.
    const deadCount = h.results.filter(r => r.status !== 'OK' || !r.builder).length
    const devCount = h.results.filter(r => r.status === 'OK' && r.builder && isSkippedDev(r)).length
    const otherC = h.results.filter(r => r.status === 'OK' && r.builder && !isSkippedDev(r) && r.country && provenMiss(r)).length
    const unvCount = h.results.filter(r => r.status === 'OK' && r.builder && !isSkippedDev(r) && !r.country).length
    const good = huntGoodUrls(h)
    const skippedDev = good.skippedDev
    const skippedCountry = good.skippedCountry

    let header
    if (live.length >= h.want) header = `✅ ALL DONE — ${live.length} AI-built sites as requested (${h.label}), checked ${h.results.length} new domains to find them.`
    else if (gaveUpShort) {
      // Dug to the bottom of the archive and still short of `want` — no dead
      // end. Honest math of every checked domain + one-tap filter loosening.
      const buckets = [deadCount ? `• ${deadCount} dead or parked` : '',
        devCount ? `• ${devCount} developer/portfolio — 🏢 business filter` : '',
        otherC ? `• ${otherC} proven other country — 🌍 ${COUNTRY_LABELS[h.country.toUpperCase()] || h.country.toUpperCase()} filter` : '',
        unvCount ? `• ${unvCount} live business sites with no country proof on the page` : ''
      ].filter(Boolean)
      header = `✓ Archive fully dug (${h.label}) — this hunt checked ${h.results.length} domain${h.results.length === 1 ? '' : 's'}` +
        (buckets.length ? `. Honest math:\n${buckets.join('\n')}\n` : ' — every site checked came back as a lead.\n') +
        (topUp.length
          ? `\n➕ Filling your ${h.want}: ${topUp.length} from the no-signal pile added below, tagged "country unverified" — could be anywhere, eyeball before pitching.`
          : h.results.length
            ? `\nThat's every ${h.label} site in reach right now — new ones land every day and I track them automatically.`
            : `\nNothing new was checkable this round — this zone's whole archive is already on your checked list (delivered leads and dead sites never re-check; skipped ones re-check automatically when a filter changes).`) +
        `\n\nWant different results? Loosen ONE filter and I restart instantly:`
    } else if (!h.candidates.length) header = `⏳ ${live.length} of ${h.want} — pool dry, the dig continues on your next message (archive round ${Math.min(h.dig || 1, maxDig)}/${maxDig}, ${h.results.length} checked so far).`
    else header = `⏳ ${live.length} of ${h.want} so far (checked ${h.results.length}) — send anything and I'll keep hunting.`
    if (h.mode === 'business' && skippedDev > 0 && !gaveUpShort) {
      header += `\n🏢 Skipped ${skippedDev} developer/portfolio site${skippedDev === 1 ? '' : 's'} — tap 🌐 Show everything in the hunt menu to include them.`
    }
    if (skippedCountry > 0 && !gaveUpShort) {
      header += `\n🌍 Country filter ${COUNTRY_LABELS[h.country.toUpperCase()] || h.country.toUpperCase()} — skipped ${skippedCountry} site${skippedCountry === 1 ? '' : 's'} that didn't match.`
    }

    let reply = header
    let n = prevDelivered
    for (const r of fresh) { n++; reply += `\n\n${aiLeadCard(r, n)}` }
    if (topUp.length) {
      reply += `\n\n🌍 FILLING THE GAP — no country proof on these pages, included so you don't end up with zero:`
      for (const r of topUp) { n++; reply += `\n\n${aiLeadCard(r, n)}` }
    }
    await saveUserQueue(userId, userQueue)

    // 🔬 DEEP SEARCH ALL rides on EVERY message that has results — progress
    // pings included — so the button is always right there at the end, not
    // only on the final wrap-up.
    const attached = await attachDeepButton(chatId, userId, userQueue, h, reply)
    let replyText = typeof attached === 'string' ? attached : attached.reply
    let keyboard = attached.keyboard ? [...attached.keyboard] : []
    if (gaveUpShort) {
      if (h.mode === 'business') keyboard.push([B('🌐 Include developer sites too', `huntrelax:${h.srcKey}:dev:${h.want}`)])
      if (h.country && h.country !== 'any') keyboard.push([B('🌍 Any country', `huntrelax:${h.srcKey}:country:${h.want}`)])
      if (h.age !== 'any') keyboard.push([B('♾ Any age (deepest archive)', `huntrelax:${h.srcKey}:age:${h.want}`)])
    }
    if (h.done) {
      replyText += `\n\n────────\n🔬 Deep-check one site: /check <url>\n🧠 DEEP SEARCH ALL = full crawl of every page + CSS → complete dossier, VISUAL DNA, paste-ready rebuild blueprint + pitch DM for each lead.`
    }
    if (keyboard.length) await sendKeyboard(chatId, replyText, keyboard)
    else await send(chatId, replyText)

    // v8 AUTO-CONTINUE for hunts: budget ran out with candidates still to
    // check — wake ourselves instead of waiting for a user ping.
    if (!h.done) {
      const woke = await scheduleAutoWake(chatId, userId, 'hunt')
      if (woke) await send(chatId, `🔁 Auto-continue: I'm digging further on my own — progress messages keep coming, no reply needed.`)
    }
    return res.status(200).send('OK')
  }

  // ══════════════════════════════════════════════
  //  DEEP SEARCH — full-crawl AI intelligence
  // ══════════════════════════════════════════════
  // Replaces the old 5-line /check card. Crawl the homepage + up to 7 inner
  // pages, extract everything visible, then (if an LLM key is configured)
  // the AI writes the complete dossier: business description, page-by-page
  // notes, every weakness, the likely prompt, a rebuild plan and a ready-
  // to-send pitch DM. No key → the same crawl comes back structured, just
  // without the AI prose.

  const DEEP_FETCH_UA = { 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36' }
  const DEEP_PATH_HINTS = /(about|contact|services?|pricing|prices?|shop|store|products?|book|menu|gallery|portfolio|team|faq|blog|offers?|packages?|quote|appointment)/i

  function clip(text, max) {
    const s = String(text || '').trim()
    return s.length <= max ? s : s.slice(0, max - 1) + '…'
  }

  async function deepFetch(url) {
    try {
      const r = await fetch(url, { signal: AbortSignal.timeout(7000), redirect: 'follow', headers: DEEP_FETCH_UA })
      if (![200, 401, 403].includes(r.status)) return null
      return (await r.text()).slice(0, 400000)
    } catch { return null }
  }

  function deepPageSummary(html) {
    const title = (String(html).match(/<title[^>]*>([^<]*)<\/title>/i) || [])[1] || ''
    const meta = (String(html).match(/<meta[^>]+name=["']description["'][^>]*content=["']([^"']{0,200})["']/i) || [])[1] || ''
    const headings = [...String(html).matchAll(/<h[12][^>]*>([\s\S]{0,120}?)<\/h[12]>/gi)]
      .map(m => htmlToVisibleText(m[1]).trim()).filter(Boolean).slice(0, 5)
    const text = htmlToVisibleText(html)
    const phones = [...new Set((text.match(/\+\d{1,3}[\d\s().-]{7,14}\d/g) || []).slice(0, 4))]
    return {
      title: title.trim().slice(0, 80), meta: meta.trim(), headings,
      text: text.slice(0, 700), textAll: text, phones,
      emails: [...new Set(cleanEmails(html))].slice(0, 3),
      socials: extractSocials(html),
      forms: /<form[\s>]/i.test(html)
    }
  }

  // Crawl homepage + up to 7 inner pages (business-looking paths first).
  // Returns [{ path, html }] or null when the site is unreachable.
  async function deepCrawlSite(url) {
    const base = url.replace(/\/+$/, '')
    const homeHtml = await deepFetch(base)
    if (!homeHtml) return null
    const seen = new Set([''])
    const links = []
    const re = /href=["'](\/[a-z0-9][a-z0-9\-\/.]{0,60})["']/gi
    let m
    while ((m = re.exec(homeHtml)) && links.length < 40) {
      const p = m[1].split('#')[0].replace(/\/+$/, '')
      if (!p || p.length < 2 || seen.has(p)) continue
      if (/\.(png|jpe?g|gif|css|js|svg|ico|webp|pdf|xml|txt)$/i.test(p)) continue
      seen.add(p)
      links.push(p)
    }
    links.sort((a, b) => (DEEP_PATH_HINTS.test(b) ? 1 : 0) - (DEEP_PATH_HINTS.test(a) ? 1 : 0))
    const picked = links.slice(0, 7)
    const inners = await Promise.all(picked.map(async p => {
      const html = await deepFetch(base + p)
      return html ? { path: p, html } : null
    }))
    return [{ path: '/ (home)', html: homeHtml }, ...inners.filter(Boolean)]
  }

  // ── VISUAL X-RAY — read the site's actual design DNA ──
  // The dossier above says WHAT the business is. This reads what the site
  // LOOKS like: every color with its exact hex, the real font families,
  // weights, type sizes, corner radii, gradients, shadows, Tailwind tokens,
  // plus the DOM outline in document order (nav items, headings, buttons,
  // CTAs, form fields, imagery). From this the bot assembles a paste-ready
  // REBUILD BLUEPRINT the user drops into Lovable / v0 / Bolt to get a
  // close rebuild of the site.
  function collectCssSources(html) {
    const inline = [...String(html).matchAll(/<style[^>]*>([\s\S]*?)<\/style>/gi)].map(m => m[1]).join('\n')
    const links = [...new Set([...String(html).matchAll(/<link[^>]+>/gi)]
      .filter(t => /rel=["']?stylesheet/i.test(t[0]))
      .map(t => (t[0].match(/href=["']([^"']+)["']/i) || [])[1])
      .filter(Boolean))].slice(0, 4)
    return { inline, links }
  }

  // Inline <style> + up to 3 linked stylesheets (Framer/Wix/Durable keep the
  // good tokens in external CSS on their CDNs — same-origin, fetchable).
  async function fetchCssBundle(baseUrl, sources) {
    const abs = sources.links.map(h => { try { return new URL(h, baseUrl).href } catch { return null } }).filter(Boolean).slice(0, 3)
    const sheets = await Promise.all(abs.map(async u => {
      try {
        const r = await fetch(u, { signal: AbortSignal.timeout(7000), redirect: 'follow', headers: DEEP_FETCH_UA })
        return r.ok ? (await r.text()).slice(0, 300000) : ''
      } catch { return '' }
    }))
    return (sources.inline + '\n' + sheets.join('\n')).slice(0, 700000)
  }

  function normHex(h) {
    h = h.toLowerCase()
    if (h.length === 4) return '#' + [...h.slice(1)].map(c => c + c).join('')
    if (h.length >= 8) return h.slice(0, 7)   // #rrggbbaa → drop alpha
    return h
  }
  function rgbToHex(s) {
    const m = s.match(/(\d{1,3})\D+(\d{1,3})\D+(\d{1,3})/)
    if (!m) return null
    const [r, g, b] = [+m[1], +m[2], +m[3]]
    if (r > 255 || g > 255 || b > 255) return null
    return '#' + [r, g, b].map(v => v.toString(16).padStart(2, '0')).join('')
  }
  function hexChroma(h) {
    const r = parseInt(h.slice(1, 3), 16), g = parseInt(h.slice(3, 5), 16), b = parseInt(h.slice(5, 7), 16)
    return Math.max(r, g, b) - Math.min(r, g, b)
  }
  function hexLum(h) {
    const r = parseInt(h.slice(1, 3), 16), g = parseInt(h.slice(3, 5), 16), b = parseInt(h.slice(5, 7), 16)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b
  }

  function extractVisualDNA(html, css) {
    const raw = String(html || '')
    const cssClean = String(css || '').replace(/\/\*[\s\S]*?\*\//g, ' ')
    // ── colors: hex + rgb() from CSS and inline styles, ranked by use ──
    const colors = new Map()
    const bump = h => { if (h && /^#[0-9a-f]{6}$/.test(h)) colors.set(h, (colors.get(h) || 0) + 1) }
    for (const m of (cssClean + ' ' + raw).matchAll(/#(?:[0-9a-f]{6}|[0-9a-f]{3})\b/gi)) bump(normHex(m[0]))
    for (const m of cssClean.matchAll(/rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}/g)) bump(rgbToHex(m[0]))
    const ranked = [...colors.entries()].sort((a, b) => b[1] - a[1])
    const neutrals = ranked.filter(([h]) => hexChroma(h) < 40).slice(0, 4)
    const accents = ranked.filter(([h]) => hexChroma(h) >= 40).slice(0, 5)
    // ── typography ──
    const fam = new Map()
    for (const m of cssClean.matchAll(/font-family\s*:\s*([^;}]{2,90})/gi)) {
      const f = m[1].split(',')[0].replace(/["']/g, '').trim()
      if (!f || !/[a-z]/i.test(f) || /^(inherit|initial|unset|sans-serif|serif|monospace|system-ui|ui-sans-serif|var\(--.*)$/i.test(f)) continue
      fam.set(f, (fam.get(f) || 0) + 1)
    }
    for (const m of cssClean.matchAll(/@font-face\s*{[^}]{0,300}?font-family\s*:\s*["']?([^;"'}]{2,40})/gi)) {
      const f = m[1].trim().replace(/["']/g, '')
      if (f && /[a-z]/i.test(f)) fam.set(f, (fam.get(f) || 0) + 2)
    }
    const google = []
    for (const m of raw.matchAll(/<link[^>]+fonts\.googleapis\.com[^>]*>/gi)) {
      const href = (m[0].match(/href=["']([^"']+)["']/i) || [])[1] || ''
      for (const f of href.matchAll(/[?&]family=([^&"'\s]+)/g)) {
        const name = decodeURIComponent(f[1]).replace(/\+/g, ' ').replace(/:.*$/, '').trim()
        if (name && !google.includes(name)) google.push(name)
      }
    }
    const weights = {}
    for (const m of cssClean.matchAll(/font-weight\s*:\s*(\d{3})/g)) weights[m[1]] = (weights[m[1]] || 0) + 1
    const sizes = {}
    for (const m of cssClean.matchAll(/font-size\s*:\s*([\d.]+)(px|rem|em)\b/g)) {
      const px = Math.round(parseFloat(m[1]) * (m[2] === 'px' ? 1 : 16))
      if (px >= 9 && px <= 120) sizes[px] = (sizes[px] || 0) + 1
    }
    const fonts = [...new Set([...google, ...[...fam.entries()].sort((a, b) => b[1] - a[1]).map(([n]) => n)])].slice(0, 5)
    // ── shapes ──
    const radii = {}
    for (const m of cssClean.matchAll(/border-radius\s*:\s*([\d.]+)(px|rem)\b/g)) {
      const px = Math.round(parseFloat(m[1]) * (m[2] === 'px' ? 1 : 16))
      if (px > 0 && px <= 60) radii[px] = (radii[px] || 0) + 1
    }
    for (const m of raw.matchAll(/rounded-(full|sm|md|lg|xl|2xl|3xl)\b/g)) radii[m[1]] = (radii[m[1]] || 0) + 1
    const topRadius = Object.entries(radii).sort((a, b) => b[1] - a[1]).slice(0, 3)
    const shadowCount = (cssClean.match(/box-shadow\s*:[^;{}]{4,120}/g) || []).filter(s => !/none/i.test(s)).length
    const gradients = [...new Set([...cssClean.matchAll(/linear-gradient\(([^;{}]{4,140})\)/g)].map(m => m[1].replace(/\s+/g, ' ').trim()))].slice(0, 2)
    // ── Tailwind tokens (Lovable/v0 output is Tailwind — these rebuild 1:1) ──
    const tw = {}
    for (const m of raw.matchAll(/\b(?:bg|text|from|to|via|border)-\[([0-9a-fA-F]{6})\]|\b(?:bg|text|border)-(red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose|slate|gray|zinc|neutral|stone)-(?:50|[1-9]00)\b/g)) {
      const key = m[1] ? '#' + m[1].toLowerCase() : `${m[2]}-${m[3]}`
      tw[key] = (tw[key] || 0) + 1
    }
    const tailwind = Object.entries(tw).sort((a, b) => b[1] - a[1]).slice(0, 5)
    // ── DOM outline, document order ──
    const headings = []
    const seenH = new Set()
    for (const m of raw.matchAll(/<h([123])[^>]*>([\s\S]{0,220}?)<\/h\1>/gi)) {
      const t = htmlToVisibleText(m[2]).replace(/\s+/g, ' ').trim()
      if (!t || headings.length >= 14) continue
      const key = t.toLowerCase()
      if (seenH.has(key)) continue   // repeated brand name in a sticky header/duplicate hero
      seenH.add(key)
      headings.push({ lvl: +m[1], text: clip(t, 90) })
    }
    const navM = raw.match(/<nav[\s\S]{0,4000}?<\/nav>/i)
    const navItems = navM ? [...new Set([...navM[0].matchAll(/<a[^>]*>([\s\S]{0,80}?)<\/a>/gi)]
      .map(m => htmlToVisibleText(m[1]).replace(/\s+/g, ' ').trim())
      .filter(t => t && t.length <= 30))].slice(0, 8) : []
    const buttons = []
    for (const m of raw.matchAll(/<button[^>]*>([\s\S]{0,120}?)<\/button>|<a[^>]*class=["'][^"']*(?:btn|button|cta)[^"']*["'][^>]*>([\s\S]{0,120}?)<\/a>/gi)) {
      const t = htmlToVisibleText(m[1] || m[2] || '').replace(/\s+/g, ' ').trim()
      if (t && t.length <= 40 && !buttons.includes(t)) buttons.push(t)
      if (buttons.length >= 8) break
    }
    const formFields = []
    for (const m of raw.matchAll(/<(?:input|textarea|select)\b[^>]*>/gi)) {
      const tag = m[0]
      const type = (tag.match(/type=["']([^"']{1,20})["']/i) || [])[1] || (/textarea/i.test(tag) ? 'message box' : 'select')
      if (/hidden|submit|checkbox|radio|file/i.test(type)) continue
      const ph = (tag.match(/(?:placeholder|name|aria-label)=["']([^"']{1,30})["']/i) || [])[1]
      const label = ph && ph.toLowerCase() !== type ? `${type} "${ph}"` : type
      if (!formFields.includes(label)) formFields.push(label)
      if (formFields.length >= 7) break
    }
    const imgCount = (raw.match(/<img\b/gi) || []).length
    const imgAlts = [...raw.matchAll(/<img[^>]*alt=["']([^"']{2,60})["']/gi)].map(m => m[1]).slice(0, 4)
    const videos = (raw.match(/<video\b/gi) || []).length
    // Role assignment: lightest neutral ≈ background, darkest ≈ text,
    // most-used chroma color ≈ primary accent.
    const bg = neutrals.length ? neutrals.slice().sort((a, b) => hexLum(b[0]) - hexLum(a[0]))[0] : null
    const text = neutrals.length ? neutrals.slice().sort((a, b) => hexLum(a[0]) - hexLum(b[0]))[0] : null
    return {
      bg, text, accent: accents[0] || null, accent2: accents[1] || null, neutrals, accents,
      fonts, weights, sizes, topRadius, shadowCount, gradients, tailwind,
      headings, navItems, buttons, formFields, imgCount, imgAlts, videos
    }
  }

  // Compact facts for the LLM dossier — the model must quote these, not
  // invent its own palette.
  function visualDnaLines(vd) {
    const top = (o, n = 3) => Object.entries(o).sort((a, b) => b[1] - a[1]).slice(0, n).map(([k, v]) => `${k}×${v}`).join(' ')
    const L = []
    if (vd.neutrals.length || vd.accents.length) {
      L.push('COLORS: ' + [...vd.neutrals, ...vd.accents].map(([h, n]) => `${h}×${n}`).join(' '))
    }
    if (vd.fonts.length) L.push(`FONTS: ${vd.fonts.join(', ')}${Object.keys(vd.weights).length ? ` | weights ${top(vd.weights, 3)}` : ''}${Object.keys(vd.sizes).length ? ` | sizes(px) ${top(vd.sizes, 4)}` : ''}`)
    if (vd.topRadius.length || vd.shadowCount || vd.gradients.length) {
      L.push(`SHAPES: radius ${vd.topRadius.map(([k, v]) => `${k}×${v}`).join(' ') || '—'} | shadows ${vd.shadowCount}${vd.gradients.length ? ` | gradient: ${clip(vd.gradients[0], 80)}` : ''}`)
    }
    if (vd.tailwind.length) L.push('TAILWIND TOKENS: ' + vd.tailwind.map(([k, v]) => `${k}×${v}`).join(' '))
    if (vd.navItems.length) L.push('NAV: ' + vd.navItems.join(' · '))
    if (vd.headings.length) L.push('OUTLINE: ' + vd.headings.slice(0, 10).map(h => `H${h.lvl} "${h.text}"`).join(' | '))
    if (vd.buttons.length) L.push('BUTTONS/CTAs: ' + vd.buttons.slice(0, 6).join(' | '))
    if (vd.formFields.length) L.push('FORM: ' + vd.formFields.join(', '))
    L.push(`IMAGERY: ${vd.imgCount} images${vd.imgAlts.length ? ` (e.g. "${vd.imgAlts.join('", "')}")` : ''}${vd.videos ? `, ${vd.videos} video element(s)` : ''}`)
    return L
  }

  // The paste-ready deliverable: a build prompt the user drops into Lovable /
  // v0 / Bolt. Deterministic style facts come from the Visual X-Ray (exact
  // hexes, real font names, real section order). When the AI brain is
  // connected, its blueprint narrative leads and the measured facts ride
  // along so the model can't drift from the real design.
  function buildRebuildBlueprint({ url, vd, homeSum, det, ai, pagePaths }) {
    const host = url.replace(/^https?:\/\//, '').split('/')[0]
    const name = clip(homeSum.title || host, 60)
    const b = det ? det.builder : 'unknown builder'
    const parts = []
    const aiBp = ai && ai.blueprint && String(ai.blueprint).trim().length > 80 ? String(ai.blueprint).trim() : null
    if (aiBp) {
      parts.push(clip(aiBp.replace(/[ \t]+\n/g, '\n'), 2300))
    } else {
      const what = clip(homeSum.meta || (vd.headings[0] ? vd.headings[0].text : '') || 'a small-business site', 160)
      const sizeTop = Object.entries(vd.sizes).sort((a, b) => b[1] - a[1])
      const bodyPx = sizeTop.length ? sizeTop[0][0] : '16'
      const heroPx = sizeTop.length ? Math.max(...sizeTop.map(([p]) => +p)) : null
      const wTop = Object.entries(vd.weights).sort((a, b) => b[1] - a[1]).map(([w]) => w)
      const fH = vd.fonts[0] || 'a bold modern sans-serif'
      const fB = vd.fonts[1] || vd.fonts[0] || 'a clean readable sans-serif'
      const colLine = vd.bg
        ? `background ${vd.bg[0]}, headings/body text ${vd.text ? vd.text[0] : 'near-black'}, primary accent ${vd.accent ? vd.accent[0] : 'one strong brand color'}${vd.accent2 ? `, secondary highlight ${vd.accent2[0]}` : ''} — exact codes from their current CSS`
        : 'not readable from their CSS — use a clean neutral background, near-black text and one strong accent color'
      const shapeBits = [vd.topRadius.length ? `corner radius ~${vd.topRadius[0][0]}px` : 'square corners',
        vd.shadowCount >= 3 ? 'soft drop shadows on cards' : 'flat surfaces, no heavy shadows']
      if (vd.gradients.length) shapeBits.push(`gradient accents (${clip(vd.gradients[0], 70)})`)
      parts.push(
        `Rebuild "${name}" (${b} site) as a fast, modern, mobile-first website.\n` +
        `WHAT IT IS: ${what}\n` +
        (pagePaths && pagePaths.length > 1 ? `PAGES: ${pagePaths.join(', ')}\n` : '') +
        `STYLE\n` +
        `- Colors: ${colLine}\n` +
        `- Fonts: headings "${fH}"${wTop.length ? ` weight ${wTop[0]}` : ''}, body "${fB}"; body text ~${bodyPx}px${heroPx ? `, biggest display text ~${heroPx}px` : ''}\n` +
        `- Shapes: ${shapeBits.join('; ')}\n` +
        (vd.tailwind.length ? `- Their accent tokens (Tailwind): ${vd.tailwind.map(([k]) => k).join(', ')}\n` : '') +
        `STRUCTURE (top to bottom)\n` +
        `- Header/nav: ${vd.navItems.length ? vd.navItems.join(' · ') : 'logo left, few links, one CTA'}${vd.buttons[0] ? ` — main CTA "${vd.buttons[0]}"` : ''}\n` +
        (vd.headings.length ? `- Sections in order: ${vd.headings.slice(0, 10).map(h => `H${h.lvl} "${h.text}"`).join(' → ')}\n` : '') +
        (vd.buttons.length > 1 ? `- Buttons/CTAs to include: ${vd.buttons.slice(0, 6).join(' | ')}\n` : '') +
        (vd.formFields.length ? `- Contact form fields: ${vd.formFields.join(', ')}\n` : '- No contact form on the original — add a simple one (name, email, message)\n') +
        `- Imagery: ${vd.imgCount} photos${vd.imgAlts.length ? ` (subjects: ${vd.imgAlts.join('; ')})` : ''}${vd.videos ? ' + embedded video' : ''}\n` +
        `TONE: keep their own wording — headline "${clip(vd.headings[0] ? vd.headings[0].text : name, 80)}"${homeSum.meta ? `, tagline "${clip(homeSum.meta, 90)}"` : ''}`
      )
    }
    if (aiBp) {
      const facts = []
      if (vd.bg) facts.push(`colors: background ${vd.bg[0]}, text ${vd.text ? vd.text[0] : '—'}, accent ${vd.accent ? vd.accent[0] : '—'}${vd.accent2 ? `, secondary ${vd.accent2[0]}` : ''}`)
      if (vd.fonts.length) facts.push(`fonts: ${vd.fonts.slice(0, 3).join(', ')}`)
      if (vd.topRadius.length) facts.push(`corners ~${vd.topRadius[0][0]}px`)
      if (vd.tailwind.length) facts.push(`tokens: ${vd.tailwind.map(([k]) => k).join(', ')}`)
      if (facts.length) parts.push('STYLE FACTS measured from their CSS (keep exact): ' + facts.join(' · '))
    }
    return clip(
      `🎨 REBUILD BLUEPRINT — ${url}\n` +
      `Paste everything between the lines into Lovable / v0 / Bolt to get close to this site.\n\n` +
      `───────── COPY BELOW ─────────\n${parts.join('\n\n')}\n` +
      `───────── COPY ABOVE ─────────`, 3800)
  }

  // LLM chain — Groq → Gemini → OpenRouter, all free tiers, all optional.
  // No key configured → returns null and the deep report degrades to the
  // structured crawl (still detailed, just no AI prose).
  async function llmJson(systemPrompt, userContent) {
    const attempts = []
    if (process.env.GROQ_API_KEY) attempts.push({
      url: 'https://api.groq.com/openai/v1/chat/completions',
      model: 'llama-3.3-70b-versatile',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${process.env.GROQ_API_KEY}` }
    })
    if (process.env.OPENROUTER_API_KEY) attempts.push({
      url: 'https://openrouter.ai/api/v1/chat/completions',
      model: 'meta-llama/llama-3.3-70b-instruct:free',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${process.env.OPENROUTER_API_KEY}`, 'X-Title': 'lead-scraper-bot' }
    })
    for (const a of attempts) {
      try {
        const r = await fetch(a.url, {
          method: 'POST', signal: AbortSignal.timeout(30000), headers: a.headers,
          body: JSON.stringify({ model: a.model, temperature: 0.3, max_tokens: 3000,
            response_format: { type: 'json_object' },
            messages: [{ role: 'system', content: systemPrompt }, { role: 'user', content: userContent }] }) })
        if (!r.ok) continue
        const txt = (await r.json()).choices?.[0]?.message?.content || ''
        const j = txt.match(/\{[\s\S]*\}/)
        if (j) return JSON.parse(j[0])
      } catch {}
    }
    if (process.env.GEMINI_API_KEY) {
      try {
        const r = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key=${process.env.GEMINI_API_KEY}`, {
          method: 'POST', signal: AbortSignal.timeout(30000), headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ contents: [{ parts: [{ text: systemPrompt + '\n\n' + userContent }] }],
            generationConfig: { temperature: 0.3, maxOutputTokens: 3000, responseMimeType: 'application/json' } }) })
        if (r.ok) {
          const txt = (await r.json()).candidates?.[0]?.content?.parts?.[0]?.text || ''
          const j = txt.match(/\{[\s\S]*\}/)
          if (j) return JSON.parse(j[0])
        }
      } catch {}
    }
    return null
  }

  const DEEP_SYSTEM_PROMPT = `You are a meticulous website analyst working for a freelance web designer who pitches paid redesigns to small businesses. You receive the raw crawl of a website (every page, top to bottom). Reply with ONLY a JSON object, no markdown:
{"business":"3-5 sentence description of what this business is, what it sells/does, who it serves and how it presents itself","structure":"one short sentence per crawled page saying what is on it","build":"how the site is built and feels: builder tool, design quality, mobile/completeness","blueprint":"a paste-ready build prompt of 180-300 words for an AI site builder (Lovable/v0/Bolt) that recreates this site closely: walk the page top to bottom — header/nav, hero with its real headline, every section in order using the OUTLINE headings, forms, footer — and specify the visual style using the COLORS/FONTS/SHAPES/IMAGERY data provided (quote the exact hex codes and font names, never invent new ones), plus imagery style and tone of voice. Written as build instructions ('Build...', 'Use...'), not analysis","weaknesses":["up to 6 SPECIFIC problems visible in the content or markup"],"prompt":"the likely prompt the owner typed into an AI site builder to generate this site, written as one quoted paragraph","rebuild":["up to 5 concrete improvements to offer"],"pitch":"a ready-to-send outreach DM of 60-110 words: friendly, mentions 2-3 specific weaknesses seen on THIS site, offers a paid redesign, ends with a light question","country":"best-guess country of the business from addresses, city names, phone codes, currency and language, or 'unknown'","country_why":"short reason for the country guess","quality":0}
quality is an integer 0-100 overall site quality. Be specific and concrete everywhere. Never invent facts you cannot see in the crawl.`

  // Full pipeline for one URL: crawl → heuristics → (LLM) → formatted report.
  async function deepAnalyzeUrl(url) {
    const host = url.replace(/^https?:\/\//i, '').split('/')[0].toLowerCase()
    const pages = await deepCrawlSite(url)
    if (!pages) return { main: `❌ Couldn't reach ${host} (down, blocking, or not a real site).`, blueprint: null }
    const pageData = pages.map(p => ({ path: p.path, sum: deepPageSummary(p.html), html: p.html }))
    const home = pageData[0]
    // Visual X-Ray: homepage CSS (inline + linked stylesheets) + DOM outline.
    const vd = extractVisualDNA(home.html, await fetchCssBundle(url, collectCssSources(home.html)))
    const det = detectAiBuilder(host, home.html)
    const copy = aiCopyScore(home.sum.textAll.slice(0, 8000))
    const kind = classifySiteKind(host, home.html)
    const weaknesses = [...new Set(pageData.flatMap(p => aiSiteWeaknesses(p.html)))]
    const emails = [...new Set(pageData.flatMap(p => p.sum.emails))].slice(0, 4)
    const phones = [...new Set(pageData.flatMap(p => p.sum.phones))].slice(0, 5)
    const socials = Object.assign({}, ...pageData.map(p => p.sum.socials))
    const allText = pageData.map(p => p.sum.textAll).join(' ')
    const country = detectCountry(host, allText, home.html)

    let dossier = `SITE: ${url}\nBUILDER: ${det ? det.builder + ' (' + det.category + ', confidence ' + det.conf + ')' : 'no stable builder marker'}\n`
    for (const p of pageData) {
      dossier += `\n=== PAGE ${p.path} ===\nTITLE: ${p.sum.title}\nMETA: ${p.sum.meta}\nHEADINGS: ${p.sum.headings.join(' | ')}\nTEXT: ${p.sum.text}\n`
      if (p.sum.emails.length) dossier += `EMAILS: ${p.sum.emails.join(', ')}\n`
      if (p.sum.phones.length) dossier += `PHONES: ${p.sum.phones.join(', ')}\n`
      if (p.sum.forms) dossier += `HAS CONTACT FORM\n`
    }
    dossier += `\nHEURISTIC FINDINGS: ${weaknesses.join('; ') || 'none'}\n`
    dossier += visualDnaLines(vd).map(l => `\n${l}`).join('') + '\n'
    if (country) dossier += `COUNTRY SIGNALS: ${country.label} (${country.why.join(', ')})\n`

    const ai = await llmJson(DEEP_SYSTEM_PROMPT, dossier.slice(0, 14000))
    const quality = ai && Number.isFinite(+ai.quality) ? Math.max(0, Math.min(100, Math.round(+ai.quality))) : null
    const cLabel = (ai && ai.country && ai.country !== 'unknown') ? String(ai.country) : (country ? country.label : 'unknown')
    const cWhy = country ? country.why.join(', ') : ((ai && ai.country_why) || '')
    const kindTag = kind.kind === 'REAL_BUSINESS' ? '🏢 real business' : kind.kind === 'DEVELOPER' ? '👨‍💻 developer/portfolio' : '❔ unclear'
    const contactLine = [
      emails.length ? `📧 ${emails.join(', ')}` : '',
      phones.length ? `📞 ${phones.join(', ')}` : '',
      Object.keys(socials).length ? `💬 ${Object.entries(socials).map(([k, v]) => `${k}: ${v}`).join(' · ')}` : ''
    ].filter(Boolean).join('\n') || '⚠️ no public contact found'

    // Report body — same two shapes as before, but now returned together with
    // the paste-ready rebuild blueprint so callers can send it as its own
    // Telegram message (the two together exceed the 4096-char cap).
    const main = !ai ? clip(
      `🔬🔬 DEEP CRAWL — ${url}\n` +
      `🌍 Country: ${cLabel}${cWhy ? ` — ${cWhy}` : ''}\n` +
      `🛠 ${det ? det.builder : 'unknown builder'} · AI-copy ${copy}/100 · ${kindTag}\n` +
      `📄 Pages crawled: ${pageData.map(p => p.path).join(' · ')}\n\n` +
      `📝 What's on the site:\n${pageData.map(p => `  • ${p.path} — ${p.sum.title || '(no title)'}: ${clip(p.sum.text, 150)}`).join('\n')}\n\n` +
      `⚠️ Issues found: ${weaknesses.length ? weaknesses.join('; ') : 'none obvious'}\n\n` +
      `💬 Likely prompt guess: ${home.sum.title ? `"a website for ${home.sum.title.toLowerCase()}"` : '—'}\n\n` +
      `${contactLine}\n\n` +
      `🎨 The REBUILD BLUEPRINT (colors, fonts, sections) follows in the next message — measured from their CSS, no AI key needed.\n\n` +
      `🧠 AI brain not connected — add GROQ_API_KEY (free at console.groq.com) to your Vercel env and redeploy to also unlock: business breakdown, the real likely prompt, rebuild plan and a ready-to-send pitch DM.`, 3900)
    : clip(
      `🔬🔬 DEEP INTEL — ${url}\n` +
      `🌍 Country: ${cLabel}${cWhy ? ` — ${cWhy}` : ''}${quality !== null ? `  ·  💯 site quality: ${quality}/100` : ''}\n` +
      `🛠 ${det ? det.builder : 'unknown builder'} · AI-copy ${copy}/100 · ${kindTag}\n` +
      `${contactLine}\n\n` +
      `🏢 WHAT THIS BUSINESS IS:\n${clip(ai.business, 700)}\n\n` +
      `📄 THE SITE, PAGE BY PAGE:\n${clip(ai.structure, 700)}\n\n` +
      `🧱 HOW IT'S BUILT:\n${clip(ai.build, 350)}\n\n` +
      `⚠️ WHAT'S WRONG:${weaknesses.length ? ` (${weaknesses.length} issues flagged)` : ''}\n${(Array.isArray(ai.weaknesses) ? ai.weaknesses : []).slice(0, 6).map((w, i) => `  ${i + 1}. ${clip(w, 160)}`).join('\n')}\n\n` +
      `💬 LIKELY PROMPT THEY USED:\n"${clip(ai.prompt, 600)}"\n\n` +
      `🔨 YOUR REBUILD PLAN:\n${(Array.isArray(ai.rebuild) ? ai.rebuild : []).slice(0, 5).map((r2, i) => `  ${i + 1}. ${clip(r2, 150)}`).join('\n')}\n\n` +
      `📨 READY-TO-SEND PITCH:\n"${clip(ai.pitch, 800)}"`, 3900)
    const blueprint = buildRebuildBlueprint({ url, vd, homeSum: home.sum, det, ai, pagePaths: pageData.map(p => p.path) })
    return { main, blueprint }
  }

  // Deep-search continuation loop: one site per round, persistent queue in
  // Redis, same "send anything to continue" pattern as the hunts.
  async function runDeepSearchBatch(chatId, userId, userQueue) {
    const dq = userQueue.deepQ
    if (!dq || !Array.isArray(dq.urls)) return res.status(200).send('OK')
    // Tapping the button (or resuming) flips the queue from OFFER to RUN —
    // from here on, pings belong to the deep search until it drains.
    if (!dq.started) { dq.started = true; await saveUserQueue(userId, userQueue) }
    // Same stale-collector kill as the hunt: deep-search pings are never
    // outreach drafts for a batch that already finished.
    if (userQueue.awaitingMessages) { userQueue.awaitingMessages = false; userQueue.messages = [] }
    const total = dq.urls.length
    const deadline = Date.now() + 40000
    while (userQueue.deepIdx < total && Date.now() < deadline) {
      const url = dq.urls[userQueue.deepIdx]
      const rep = await deepAnalyzeUrl(url)
      userQueue.deepIdx++
      // Remember what's been deep-searched inside this hunt so the button
      // never re-runs the same site after the queue rebuilds mid-hunt.
      if (userQueue.aiHunt) {
        if (!Array.isArray(userQueue.aiHunt.deepDone)) userQueue.aiHunt.deepDone = []
        userQueue.aiHunt.deepDone.push(url)
      }
      await saveUserQueue(userId, userQueue)
      await send(chatId, `📡 Deep intel ${userQueue.deepIdx}/${total}${dq.label ? ` — ${dq.label}` : ''}\n\n${rep.main}`)
      if (rep.blueprint) await send(chatId, rep.blueprint)
    }
    if (userQueue.deepIdx >= total) {
      userQueue.deepQ = null
      userQueue.deepIdx = 0
      if (!(userQueue.aiHunt && !userQueue.aiHunt.done)) await unwatchUser(userId)
      await saveUserQueue(userId, userQueue)
      await send(chatId, `✅ Deep search complete — ${total} full dossier${total === 1 ? '' : 's'} delivered, each with its paste-ready rebuild blueprint + pitch. Copy any blueprint into Lovable/v0 and pitch the owner.${userQueue.aiHunt && !userQueue.aiHunt.done ? '\n\n⛏ Your hunt was paused for this — send anything and it keeps digging.' : ''}`)
    } else {
      await send(chatId, `⏳ Deep intel ${userQueue.deepIdx}/${total} delivered — budget hit. 🔁 Auto-continuing on my own...`)
      await scheduleAutoWake(chatId, userId, 'deep')
    }
    return res.status(200).send('OK')
  }

  // /check <url> — now runs the FULL deep pipeline (crawl + AI dossier).
  async function sendAiSiteReport(chatId, rawUrl) {
    let url = String(rawUrl || '').trim().split(/\s/)[0]
    if (url && !/^https?:\/\//i.test(url)) url = 'https://' + url
    if (!/^https?:\/\/[a-z0-9.-]+\.[a-z]{2,}/i.test(url)) {
      await send(chatId, `That doesn't look like a URL — send e.g. https://some-site.com`)
      return
    }
    await send(chatId, `🔬 Deep-crawling ${url.replace(/^https?:\/\//, '')} — every page top to bottom + the CSS, then the dossier and a paste-ready rebuild blueprint. ~30–60s…`)
    const rep = await deepAnalyzeUrl(url)
    await send(chatId, rep.main)
    if (rep.blueprint) await send(chatId, rep.blueprint)
  }

  // ── URLSCAN.IO ──
  async function fetchUrlscanPage(query, searchAfter) {
    let apiUrl = `https://urlscan.io/api/v1/search/?q=${encodeURIComponent(query)}&size=100`
    if (searchAfter) apiUrl += `&search_after=${searchAfter}`
    // Date-filtered queries run slower on urlscan's side — 12s cap + one
    // retry. The old 5s cap silently killed every month-filtered search.
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const controller = new AbortController()
        const t = setTimeout(() => controller.abort(), 12000)
        const r = await fetch(apiUrl, { signal: controller.signal })
        clearTimeout(t)
        if (!r.ok) return null
        return await r.json()
      } catch (e) { /* retry once, then give up */ }
    }
    return null
  }

  // Does a checked store pass the user's reachability + freshness filters?
  // v8: requireNiche — niche searches demand NICHE_MATCH_MIN matching products
  // from the live catalog. If the product source itself was blocked (403/429),
  // a title-matching lead still passes but ships tagged "title-only".
  function isUsableLead(r, includeLocked, freshDays, requiredSocial = null, requireNiche = false, countryMissFn = null) {
    if (r.status !== 'OK') return false
    if (r.isPasswordProtected && !includeLocked) return false
    if (!(r.email !== 'no email' || r.contact_page || Object.keys(r.socials || {}).length)) return false
    if (requiredSocial && !r.socials?.[requiredSocial]) return false
    if (countryMissFn && countryMissFn(r)) return false
    if (requireNiche && r.niche) {
      const proven = r.niche.matches >= NICHE_MATCH_MIN
      const blockedTitleOnly = r.niche.blocked && r.niche.titleMatched
      if (!proven && !blockedTitleOnly) return false
    }
    // Freshness: provably-over-the-limit is dropped; an unknown age can't be
    // proven old, so it stays (it just won't carry a 🎂 tag).
    if (freshDays && typeof r.ageDays === 'number' && r.ageDays > freshDays) return false
    return true
  }

  // Pull the next page of urlscan candidates into userQueue.pending.
  // Returns true when more candidates were queued; false when the source is
  // exhausted OR the page fetch failed (the cursor is kept, so the next call
  // retries the same page instead of skipping it).
  async function pullNextCandidates(userQueue) {
    const ctx = userQueue.searchCtx
    if (!ctx || ctx.exhausted) return false
    const data = await fetchUrlscanPage(ctx.query, ctx.searchAfter)
    if (!data) return false
    if (ctx.total == null && typeof data.total === 'number') ctx.total = data.total
    const items = data.results || []
    if (!items.length) { ctx.exhausted = true; return false }
    const pageUrls = []
    for (const item of items) {
      const domain = item.page?.domain
      const url = domain ? `https://${domain}` : (item.page?.url || item.task?.url)
      if (url) pageUrls.push(url)
    }
    const extraBlacklistSet = await getExtraBlacklistSet()
    const { cleaned } = partitionLeads(pageUrls, extraBlacklistSet)
    const seenMap = await getSeenBatch(cleaned.map(normalizeForDedupe))
    const alreadyQueued = new Set(userQueue.pending)
    for (const u of cleaned) {
      if (!seenMap[normalizeForDedupe(u)] && !alreadyQueued.has(u)) {
        userQueue.pending.push(u)
        alreadyQueued.add(u)
      }
    }
    const last = items[items.length - 1]
    if (last?.sort) ctx.searchAfter = last.sort.join(',')
    else ctx.exhausted = true
    if (items.length < 100) ctx.exhausted = true
    return true
  }

  // Window length in days for the /scout age gate — from a custom range
  // (inclusive) or one of the month-picker presets. null = no computable window.
  function scoutWindowDays(dateRange, month) {
    if (dateRange && dateRange.from && dateRange.to) {
      const days = Math.round((Date.parse(dateRange.to + 'T00:00:00Z') - Date.parse(dateRange.from + 'T00:00:00Z')) / 86400000) + 1
      return days >= 1 ? days : null
    }
    if (month === 'last7') return 7
    if (month === 'last14') return 14
    if (month === 'last30') return 30
    if (month === 'thismonth') return Math.min(30, new Date().getUTCDate())
    return null
  }

  // Shared launcher: takes the pending search after the LAST filter question
  // (social → country) and actually starts the hunt. Used by the country
  // buttons, typed country answers, and any future last-step filters.
  async function launchScoutFromPending(chatId, userId) {
    const userQueue = await getUserQueue(userId)
    const search = userQueue.pendingSearch
    userQueue.awaitingScoutCountry = false
    userQueue.pendingSearch = null
    await saveUserQueue(userId, userQueue)
    if (!search) {
      await send(chatId, 'That search expired — send /scout to start again.')
      return res.status(200).send('OK')
    }
    // The multi-select picker already stored the countries when the user
    // tapped Done (or typed them) — just read the current list.
    const scoutCountries = await getScoutCountries(userId)
    if (!isOwner) {
      const scoutTier = await tierOf(userId)
      if (!(await spendFreeCredit(chatId, scoutTier, userId))) return res.status(200).send('OK')
    }
    // Age gate ON → the chosen window doubles as the store-age limit:
    // a 5-day range means only stores whose first-ever certificate falls
    // inside those 5 days get reported. Age gate OFF → the freshness
    // preset from the 🌱 question ("Any time" searches) applies as before.
    const gateDays = search.ageGate ? scoutWindowDays(search.dateRange, search.month) : null
    const scoutFresh = search.ageGate ? gateDays : (search.freshDays || null)
    const out = await startScoutJob(chatId, userId, search.query, search.label, search.wantCount,
      !!search.includeLocked, search.month, scoutFresh, search.dateRange || null,
      search.requiredSocial || null, !!search.ageGate, search.platform || await getScoutPlatform(userId),
      scoutCountries, search.nicheTerms || null)
    // v10: remember the exact search so a wrap-up that fell short can offer
    // one-tap filter relaxation (scoutrelax:*) without re-asking everything.
    const q2 = await getUserQueue(userId)
    q2.lastSearch = {
      query: search.query, label: search.label, wantCount: search.wantCount,
      includeLocked: !!search.includeLocked, month: search.month || null,
      dateRange: search.dateRange || null, freshDays: scoutFresh,
      requiredSocial: search.requiredSocial || null, ageGate: !!search.ageGate,
      platform: search.platform || 'shopify', scoutCountries: [...scoutCountries],
      nicheTerms: search.nicheTerms || null
    }
    await saveUserQueue(userId, q2)
    return out
  }

  async function startScoutJob(chatId, userId, query, label, wantCount, includeLocked, month = null, freshDays = null, dateRange = null, requiredSocial = null, ageGate = false, platform = 'shopify', scoutCountries = null, nicheTerms = null) {
    const scope = dateRange ? dateRangeLabel(dateRange) : ymLabel(month)
    const ageNote = ageGate && freshDays ? ` · 🎂 store age ≤${freshDays}d ✅ enforced` : ''
    const plat = PLATFORMS[platform] || PLATFORMS.shopify
    const platNote = platform && platform !== 'shopify' ? ` · ${plat.emoji} ${plat.name}` : ''
    // v9: niche terms come from the chosen niche preset (product-level catalog
    // matching), NOT parsed out of a title-filtered urlscan query.
    nicheTerms = (nicheTerms && nicheTerms.length) ? nicheTerms : extractNicheTerms(query)
    const requireNiche = nicheTerms.length > 0
    await redis('DEL', `wake:runs:${userId}`)   // fresh hunt → fresh auto-continue budget
    const scoutCountryArr = [...new Set((scoutCountries || []).map(c => String(c).toUpperCase()).filter(c => STORE_COUNTRY_LABELS[c]))]
    const countryNote = scoutCountryArr.length ? `, 🌍 ${scoutCountryArr.map(c => STORE_COUNTRY_LABELS[c]).join(' / ')}` : ''
    await send(chatId, `🔍 Hunting for ${wantCount} leads — "${label}" (${scope}${platNote}${freshDays ? `, ≤${freshDays}d old` : ''}${ageNote}${requiredSocial ? `, must have ${requiredSocial === 'x' ? 'X' : requiredSocial[0].toUpperCase() + requiredSocial.slice(1)}` : ''}${countryNote})...\n\n` +
      (requireNiche
        ? `🧪 Product-level check ON: every store must prove its niche with ${NICHE_MATCH_MIN}+ matching products from its LIVE catalog — page titles alone don't count.\n`
        : '') +
      (requiredSocial
        ? `📱 Strict ${requiredSocial} filter ON: every delivered store must have a LIVE, working ${requiredSocial} page link (dead/404 links don't count). Combined with a country + freshness filter this is the strictest possible search — if the source runs dry before your count, I'll add clearly-tagged near-misses and one-tap buttons to loosen ONE filter.\n`
        : '') +
      `🔁 Auto-continue ON: I keep going on my own until ${wantCount} pass or the source runs dry — no need to ping me.\n\n` +
      `⏱️ This can take several minutes: I keep pulling stores and checking each one live — age, email, socials, page speed — until I have ${wantCount} that pass your filters.`)
    const userQueue = {
      pending: [], results: [], delivered: 0, done: false,
      awaitingMessages: false, messages: [], awaitingCustomQuery: false,
      label: label || '', includeLocked: !!includeLocked,
      wantCount, freshDays, requiredSocial, ageGate: !!ageGate,
      platform, nicheTerms, requireNiche, scoutCountries: scoutCountryArr,
      searchCtx: { query: applyScoutDateFilter(query, month, dateRange), searchAfter: null, exhausted: false, total: null }
    }
    await saveUserQueue(userId, userQueue)
    return await runBatch(chatId, userId, userQueue)
  }

  async function startBatchJob(chatId, userId, rawLinks, sourceLabel, poolSet, scanTimes, includeLocked, wantCount = 0, freshDays = null) {
    if (!rawLinks.length) {
      await send(chatId, `No links found from ${sourceLabel}.`)
      return res.status(200).send('OK')
    }
    const dedupeKeys = rawLinks.map(normalizeForDedupe)
    const seenMap = await getSeenBatch(dedupeKeys)
    const newLinks = rawLinks.filter((u, i) => !seenMap[dedupeKeys[i]])
    const alreadySeen = rawLinks.length - newLinks.length
    if (!newLinks.length) {
      await send(chatId, `✓ ${rawLinks.length} from ${sourceLabel} — all already checked. Nothing new.`)
      return res.status(200).send('OK')
    }
    const userQueue = {
      pending: newLinks, results: [], delivered: 0, done: false,
      awaitingMessages: false, messages: [], awaitingCustomQuery: false,
      label: sourceLabel || '', includeLocked: !!includeLocked,
      wantCount, freshDays,
      searchCtx: null        // fixed list — nothing more to pull
    }
    await saveUserQueue(userId, userQueue)
    await send(chatId, `✓ ${sourceLabel}: found ${rawLinks.length} links (${alreadySeen} already seen, skipped).\n${newLinks.length} new to process.\n\n⏱️ Checking them now — results land as they pass your filters.`)
    return await runBatch(chatId, userId, userQueue)
  }

  // PERSISTENT HUNTER: keeps checking batches until `wantCount` leads PASS the
  // filters, the source is exhausted, or the run's time budget (~40s, one Vercel
  // invocation) runs out. v8: on timeout it now WAKES ITSELF (auto-continue)
  // instead of asking the user to ping it — the hunt just keeps going, with
  // progress messages along the way. Blocked (403/429/captcha) candidates are
  // re-queued and retried on the next round instead of being burned as dead.
  async function runBatch(chatId, userId, userQueue) {
    const deadline = Date.now() + 40000
    const want = userQueue.wantCount || 0
    const freshDays = userQueue.freshDays || null
    const includeLocked = !!userQueue.includeLocked
    const requiredSocial = userQueue.requiredSocial || null
    const requireNiche = !!userQueue.requireNiche
    // v9 country filter — LENIENT: only a PROVABLY different country drops a
    // store; a page that prints no currency/phones passes untagged, so the
    // run can never be starved to zero by silent pages.
    const scoutCountryList = [...new Set((userQueue.scoutCountries || []).map(c => String(c).toUpperCase()).filter(c => STORE_COUNTRY_LABELS[c]))]
    const provenCountryMiss = r => scoutCountryList.length > 0 && !!r.country && !scoutCountryList.includes(r.country.code)
    const checkCtx = { nicheTerms: userQueue.nicheTerms || null, platform: userQueue.platform || 'shopify', requiredSocial }
    let didWork = false

    while (Date.now() < deadline) {
      const usable = userQueue.results.filter(r => isUsableLead(r, includeLocked, freshDays, requiredSocial, requireNiche, provenCountryMiss))
      if (want && usable.length >= want) break
      if (!userQueue.pending.length) {
        if (!(await pullNextCandidates(userQueue))) break
        await saveUserQueue(userId, userQueue)
        continue
      }
      const batch = userQueue.pending.slice(0, BATCH_SIZE)
      userQueue.pending = userQueue.pending.slice(BATCH_SIZE)
      const results = await processBatch(batch, checkCtx)
      didWork = true
      // v8: blocked candidates are retried (up to 3 rounds) instead of being
      // marked seen as dead — a 429 is not proof a store is bad.
      const blockedUrls = results.filter(r => r.status === 'blocked').map(r => r.url)
      const keep = results.filter(r => r.status !== 'blocked')
      userQueue.results.push(...keep)
      // With the age gate on, record every provably-too-old store so /others
      // can show exactly what was dropped and why.
      const droppedOld = keep.filter(r => freshDays && typeof r.ageDays === 'number' && r.ageDays > freshDays)
        .map(r => `${r.url} — store too old (${r.ageDays}d, window ${freshDays}d)`)
      if (droppedOld.length) await saveFilteredOut(userId, droppedOld)
      await markSeenBatch(keep.map(r => [normalizeForDedupe(r.url), { status: r.status, email: r.email, checkedAt: new Date().toISOString() }]))
      if (blockedUrls.length && (userQueue.blockedRounds || 0) < 3) {
        userQueue.blockedRounds = (userQueue.blockedRounds || 0) + 1
        userQueue.pending.push(...blockedUrls)
        await send(chatId, `🛡 ${blockedUrls.length} site${blockedUrls.length === 1 ? '' : 's'} rate-limited me — re-queued for retry instead of dropped.`)
      }
      await saveUserQueue(userId, userQueue)
    }

    const usableAll = userQueue.results.filter(r => isUsableLead(r, includeLocked, freshDays, requiredSocial, requireNiche, provenCountryMiss))
    const fresh = usableAll.slice(userQueue.delivered || 0).sort((a, b) => (b.score || 0) - (a.score || 0))
    const prevDelivered = (userQueue.delivered || 0)
    userQueue.delivered = usableAll.length

    const sourceExhausted = !userQueue.pending.length && (!userQueue.searchCtx || userQueue.searchCtx.exhausted)
    const reached = !!(want && usableAll.length >= want)
    userQueue.done = !!(reached || sourceExhausted)
    // Scout finished for good → drop this user from the keep-alive watch list
    // (unless an AI hunt is also still live under the same queue).
    if (userQueue.done && !(userQueue.aiHunt && !userQueue.aiHunt.done)) await unwatchUser(userId)

    // Transparency: where every checked candidate went (the "checked 336,
    // saw 0" mystery gets an exact breakdown now).
    const deadC = userQueue.results.filter(r => r.status === 'dead').length
    const blockedC = userQueue.results.filter(r => r.status === 'blocked').length
    const noContactC = userQueue.results.filter(r => r.status === 'OK' && !(r.email !== 'no email' || r.contact_page || Object.keys(r.socials || {}).length)).length
    const nicheMissC = requireNiche ? userQueue.results.filter(r => r.status === 'OK' && r.niche && r.niche.matches < NICHE_MATCH_MIN && !(r.niche.blocked && r.niche.titleMatched)).length : 0
    const socialMissC = requiredSocial ? userQueue.results.filter(r => r.status === 'OK' && !r.socials?.[requiredSocial]).length : 0
    const countryMissC = scoutCountryList.length ? userQueue.results.filter(r => r.status === 'OK' && r.country && !scoutCountryList.includes(r.country.code)).length : 0
    const breakdown = []
    if (deadC) breakdown.push(`${deadC} dead`)
    if (blockedC) breakdown.push(`${blockedC} blocked (retrying)`)
    if (noContactC) breakdown.push(`${noContactC} no contact info`)
    if (nicheMissC) breakdown.push(`${nicheMissC} niche-miss (<${NICHE_MATCH_MIN} products)`)
    if (socialMissC) breakdown.push(`${socialMissC} missing ${requiredSocial === 'x' ? 'X' : requiredSocial}`)
    if (countryMissC) breakdown.push(`${countryMissC} wrong country (none of: ${scoutCountryList.map(c => STORE_COUNTRY_LABELS[c]).join(' / ')})`)
    const breakdownLine = breakdown.length ? ` — dropped: ${breakdown.join(', ')}` : ''

    let header
    if (reached) header = `✅ ALL DONE — ${usableAll.length} leads as requested${freshDays ? ` (≤${freshDays}d old)` : ''}, checked ${userQueue.results.length} stores to find them.`
    else if (sourceExhausted) header = `✓ Source finished — ${usableAll.length} usable of ${userQueue.results.length} checked.${breakdownLine}`
    else header = `⏳ ${usableAll.length} of ${want} so far (checked ${userQueue.results.length}${breakdownLine}) — AUTO-CONTINUING, no need to reply.`
    if (userQueue.ageGate && freshDays) header += `\n🎂 Store age ≤ ${freshDays}d enforced — older stores dropped (see /others).`
    if (scoutCountryList.length) header += `\n🌍 Country filter: ${scoutCountryList.map(c => STORE_COUNTRY_LABELS[c]).join(' / ')} — a store passes if it provably sells to ANY of them; unprovable ones kept. Change with /country.`
    if (userQueue.searchCtx && userQueue.searchCtx.total != null && !sourceExhausted) header += `\n📊 ${userQueue.searchCtx.total} total matches in this window.`

    // One shared formatter so the batch AND the final consolidated list
    // print identical cards.
    const leadCard = (r, leadNum) => {
      const nameLine = r.store_name ? `${r.store_name}\n    🔗 ${r.url}` : `🔗 ${r.url}`
      // Strict social search: when the user demanded ONE platform, the lead
      // line shows that platform's link first and only it.
      const socialsForLine = requiredSocial
        ? (r.socials?.[requiredSocial] ? { [requiredSocial]: r.socials[requiredSocial] } : {})
        : (r.socials || {})
      const socialsList = Object.entries(socialsForLine).map(([k, v]) => `${k === 'x' ? 'X' : k[0].toUpperCase() + k.slice(1)}: ${v}`).join('\n              ')
      const socialsNote = socialsList ? `\n    💬 social: ${socialsList}` : ''
      const contactNote = r.contact_page ? `\n    🌐 contact page: ${r.contact_page}` : ''
      const genericNote = r.email_is_generic ? ' (generic)' : ''
      const verMark = r.email_status === 'verified' ? ' ✅ verified'
        : r.email_status === 'invalid' ? ' ❌ no mail server'
        : r.email_status === 'unknown' ? ' ⚠️ unverified' : ''
      const emailNote = r.email !== 'no email' ? `\n    📧 ${r.email}${genericNote}${verMark}` : ''
      const hotTag = r.score >= 70 ? ' 🔥' : ''
      const scoreNote = `\n    📊 score: ${r.score}${hotTag}` + (r.scoreReasons?.length ? ` (${r.scoreReasons.join(', ')})` : '')
      const ageNote = (typeof r.ageDays === 'number') ? `\n    🎂 age: ${r.ageDays}d${r.ageDays <= 30 ? ' 🔥' : ''}` : (userQueue.ageGate ? '\n    🎂 age unknown — no source could prove it' : '')
      const countryNote = r.country ? `\n    🌍 ${r.country.label} — ${r.country.why}` : ''
      const nicheNote = r.niche && r.niche.checked
        ? `\n    🛍 niche proof: ${r.niche.matches}/${r.niche.checked} products matched via ${r.niche.method}` +
          (r.niche.samples?.length ? ` — e.g. "${r.niche.samples[0]}"` : '') +
          (r.niche.matches >= NICHE_MATCH_MIN ? '' : (r.niche.blocked ? ' ⚠️ title-only (product source blocked)' : ' ⚠️ below 3-product bar'))
        : ''
      const hook = auditHookLine(r)
      const hookNote = hook ? `\n    💡 ${hook}` : ''
      return `\n\n${leadNum}. ${nameLine}${scoreNote}${ageNote}${countryNote}${nicheNote}${hookNote}${socialsNote}${contactNote}${emailNote}`
    }
    let reply = header
    let leadNum = prevDelivered
    for (const r of fresh) {
      leadNum++
      reply += leadCard(r, leadNum)
    }
    if (!fresh.length && !userQueue.done) reply += `\n\n(The last batch didn't add any leads that pass your filters — still hunting.)`
    if (userQueue.done) reply += `\n\n────────\nSend anything to move to the message-writing step.`

    // ── SOCIAL NEAR-MISS TOP-UP (v10) ──
    // Strict-social + country + freshness can genuinely starve a run (a brand-new
    // US store with a PROVABLE live Facebook page is rare). Instead of ending
    // with 1 lead of 366 checked, ALSO deliver the stores that passed EVERY
    // OTHER filter but lack the demanded social — clearly tagged — and attach
    // one-tap buttons that rerun the same search with ONE filter loosened.
    let topUp = []
    const gaveUpShort = !!(userQueue.done && want && usableAll.length < want)
    if (gaveUpShort && requiredSocial) {
      const chosenUrls = new Set(usableAll.map(r => r.url))
      topUp = userQueue.results.filter(r =>
        r.status === 'OK' &&
        !(r.isPasswordProtected && !includeLocked) &&
        (r.email !== 'no email' || r.contact_page || Object.keys(r.socials || {}).length) &&
        !r.socials?.[requiredSocial] &&
        !(scoutCountryList.length && r.country && !scoutCountryList.includes(r.country.code)) &&
        !(freshDays && typeof r.ageDays === 'number' && r.ageDays > freshDays) &&
        !(requireNiche && r.niche && r.niche.matches < NICHE_MATCH_MIN && !(r.niche.blocked && r.niche.titleMatched)) &&
        !chosenUrls.has(r.url)
      ).slice(0, Math.max(want - usableAll.length, 5))
    }
    if (topUp.length) {
      reply += `\n\n⚠️ NEAR-MISSES — these pass ALL your filters except ${requiredSocial} (no working ${requiredSocial} link found on the site). Included so the run isn't empty — verify by hand before pitching:`
      for (const r of topUp) {
        leadNum++
        const nmLine = r.store_name ? `${r.store_name}\n    🔗 ${r.url}` : `🔗 ${r.url}`
        const nmVer = r.email_status === 'verified' ? ' ✅' : r.email_status === 'invalid' ? ' ❌' : r.email_status === 'unknown' ? ' ⚠️' : ''
        const nmEmail = r.email !== 'no email' ? `\n    📧 ${r.email}${r.email_is_generic ? ' (generic)' : ''}${nmVer}` : ''
        const nmSocials = Object.keys(r.socials || {})
        const nmSocial = nmSocials.length ? `\n    💬 has ${nmSocials.join(', ')} — but no ${requiredSocial}` : `\n    💬 no social links found at all`
        const nmAge = (typeof r.ageDays === 'number') ? `\n    🎂 age: ${r.ageDays}d` : ''
        const nmCountry = r.country ? `\n    🌍 ${r.country.label}` : ''
        reply += `\n\n${leadNum}. ${nmLine}${nmAge}${nmCountry}${nmSocial}${nmEmail}`
      }
      reply += `\n\n👇 Or rerun the SAME search with one filter loosened:`
    }
    await saveUserQueue(userId, userQueue)

    // ── CONSOLIDATED FULL LIST ── when the run is finished, re-print EVERY
    // store that passed the filters as one numbered list (1..N), chunked to
    // stay under Telegram's message cap. This is the "everything it found,
    // all in one place" recap — the same card format as the batches above.
    if (userQueue.done && (usableAll.length || topUp.length)) {
      // ── COMPACT LINK INDEX: every URL + email in ONE place first, so you
      // never scroll back through batches. Near-misses included, tagged.
      let indexMsg = `🔗 ALL FOUND LINKS — ${usableAll.length} lead${usableAll.length === 1 ? '' : 's'}${topUp.length ? ` + ${topUp.length} near-miss${topUp.length === 1 ? '' : 'es'}` : ''} (one place, no scrolling):`
      let idxN = 0
      const indexLine = (r, tag) => `${++idxN}. ${r.store_name ? r.store_name + ' — ' : ''}${r.url}` +
        (r.email && r.email !== 'no email' ? ` — 📧 ${r.email}${r.email_status === 'verified' ? ' ✅' : r.email_status === 'invalid' ? ' ❌' : r.email_status === 'unknown' ? ' ⚠️' : ''}` : '') + (tag || '')
      for (const r of usableAll) {
        const line = '\n' + indexLine(r)
        if ((indexMsg + line).length > 3800) { await send(chatId, indexMsg); indexMsg = '' }
        indexMsg += line
      }
      for (const r of topUp) {
        const line = '\n' + indexLine(r, '   ⚠️ near-miss')
        if ((indexMsg + line).length > 3800) { await send(chatId, indexMsg); indexMsg = '' }
        indexMsg += line
      }
      if (indexMsg.trim()) await send(chatId, indexMsg)
      let fullList = `📋 COMPLETE LIST — every store that passed your filters (${usableAll.length} total):`
      let listN = 0
      for (const r of usableAll) {
        listN++
        const block = leadCard(r, listN)
        if ((fullList + block).length > 3800) {
          await send(chatId, fullList)
          fullList = ''
        }
        fullList += block
      }
      if (fullList.trim()) await send(chatId, fullList)
    }

    const relaxKb = []
    if (gaveUpShort) {
      if (requiredSocial) relaxKb.push([B(`💬 Any social — drop the "${requiredSocial}" requirement`, `scoutrelax:social`)])
      if (scoutCountryList.length) relaxKb.push([B(`🌍 Any country — drop the country filter`, `scoutrelax:country`)])
      if (freshDays) relaxKb.push([B('🗓 Any store age — drop the freshness limit', `scoutrelax:age`)])
    }
    if (relaxKb.length) await sendKeyboard(chatId, reply, relaxKb)
    else await send(chatId, reply)

    // v8 AUTO-CONTINUE: budget ran out with work still queued — wake ourselves
    // instead of waiting for a user ping. Bounded by the wake:runs cap.
    if (!userQueue.done) {
      const woke = await scheduleAutoWake(chatId, userId, 'scout')
      if (!woke) await send(chatId, `⏳ Time budget hit — send anything and I'll pick up exactly where I stopped.`)
    }
    return res.status(200).send('OK')
  }

  async function sendFinalPairs(chatId, leads, messages) {
    const lines = []
    leads.forEach((lead, i) => {
      const msg = messages[i % messages.length]
      lines.push(`${lead.email}\n${msg}`)
    })
    let chunk = `📋 Ready to send — copy each pair:\n\n`
    for (const line of lines) {
      if ((chunk + line + '\n\n').length > 3800) { await send(chatId, chunk); chunk = '' }
      chunk += line + '\n\n'
    }
    if (chunk.trim()) await send(chatId, chunk)
  }


  // ══════════════════════════════════════════════
  //  MENU LAYER — button screens, "/" command list, guided flows
  // ══════════════════════════════════════════════

  // Set PUBLIC_ACCESS=true in Vercel to let other people use the SAFE features.
  // Everything that spends the owner's Google account / GitHub minutes / shared
  // lead database stays owner-only (see PUBLIC_CMDS).
  const PUBLIC_ACCESS = process.env.PUBLIC_ACCESS === 'true'
  const PUBLIC_CMDS = ['/start', '/menu', '/help', '/cancel', '/newuk', '/access', '/continue']
  const actorId = String(body.callback_query?.from?.id || body.message?.from?.id || '')
  await trackUser(actorId)
  const isOwner = !ADMIN_ID || actorId === ADMIN_ID
  // The SAME tier check /find and /findco use (gateOwnerSession), computed once
  // and reused everywhere a button or menu screen needs to know "can this
  // specific person actually use the paid/granted features" — not just
  // "is the free preview switched on." A granted user is never blocked by
  // PUBLIC_ACCESS being off, and never sees a 🔒 on something they can use.
  const actorTier = isOwner ? 'owner' : await tierOf(actorId)
  // The bot is open to everyone by default — nobody has to request access or
  // upload cookies just to reach the menu or try /find, /findco, /scout. The
  // ACTUAL enforcement (2 lifetime free searches, then 1/day, caps, and the
  // lock once that's used up) still lives entirely in gateOwnerSession below,
  // which checks actorTier directly — that logic is unchanged. This flag only
  // ever controlled whether someone could REACH a command at all, not what
  // they're allowed to do once there, so opening it up here doesn't loosen
  // any of the trial/daily/cap rules — it just removes a second, separate
  // wall that used to sit in front of all of them.
  const hasAccess = true

  const B = (text, data) => ({ text, callback_data: data })

  function screenFor(name, owner, hasAccessFlag) {
    const go = (label, data) => hasAccessFlag ? B(label, data) : B('🔒 ' + label, 'locked')
    const nav = (back) => [B('⬅️ Back', back || 'menu:main'), B('🏠 Main menu', 'menu:main')]

    switch (name) {
      case 'uk':
        return {
          text:
            `<b>🇬🇧 New UK Companies</b>\n\n` +
            `<b>What it does:</b> pulls brand-new companies straight from the official UK company register. Free and 100% real.\n\n` +
            `<b>Why it's useful:</b> a company this new has no suppliers, website or marketing yet — the perfect moment to pitch it.\n\n` +
            `<b>Pick how far back to look</b> (more days = bigger list):\n\n` +
            `🌐 <b>With website</b> / 🕸 <b>No website yet</b> — I check every company for a live site (domain guesses + real fetches). With-website results get the full verification: builder, email, socials, speed, age.`,
          kb: [
            [B('📅 Today · 20', 'run:/newuk 1 20'), B('📅 3 days · 50', 'run:/newuk 3 50')],
            [B('📅 7 days · 100', 'run:/newuk 7 100'), B('📅 30 days · 100', 'run:/newuk 30 100')],
            [B('🌐 Today · 20 · with website', 'run:/newuk 1 20 website'), B('🕸 Today · 20 · no website', 'run:/newuk 1 20 nowebsite')],
            [B('🌐 7 days · 50 · with website', 'run:/newuk 7 50 website')],
            [go('🕵️ Next step: find their contacts', 'menu:findco')],
            nav()
          ]
        }
      case 'findco':
        return {
          text:
            `<b>🕵️ Find Contacts</b>\n\n` +
            `Turns a list of company names into ways to reach them.\n\n` +
            `<b>3 easy steps</b>\n` +
            `1️⃣ Get a list from 🇬🇧 New UK Companies\n` +
            `2️⃣ Tap ▶️ Start below\n` +
            `3️⃣ Copy that whole list and paste it here\n\n` +
            `<b>For each company I check:</b> the people behind it (the founders) → their website → their business listing → each person's LinkedIn, Instagram and Facebook.\n\n` +
            `⏱ Roughly 15–25 companies per hour. Results arrive here as they're found; anything left continues automatically.\n\n` +
            `💡 A company only a day old often has nothing online yet. When that happens, the directors' profiles are your best lead.`,
          kb: [
            [go('▶️ Start — I\'ll paste my list', 'run:/findco')],
            [B('🇬🇧 Get a list first', 'menu:uk')],
            nav()
          ]
        }
      case 'local':
        return {
          text:
            `<b>🗺️ Local Businesses</b>\n\n` +
            `Finds real businesses in any city — restaurants, salons, gyms, car repair, real estate — with phone, website and email when available. You get a .txt report.\n\n` +
            `Tap Start and I'll ask 3 quick questions:\n` +
            `<b>city → type of business → how many</b>\n\n` +
            `Good to know: every run is fresh — businesses you already have are skipped.`,
          kb: [
            [go('▶️ Start guided search', 'wiz:find')],
            nav()
          ]
        }
      case 'shopify':
        return {
          text:
            `<b>🛍️ Shopify Stores</b>\n\n` +
            `Find online stores built on Shopify, check they're live, and grab their contact email.\n\n` +
            `🔍 <b>Search</b> — look for stores by niche (skincare, jewelry, pets…)\n` +
            `🌱 <b>Watch</b> — get a message the moment a brand-new store appears\n` +
            `📄 <b>Have your own list?</b> Just send me a .txt file of links and I'll check them all.\n\n` +
            `💡 Want Wix and Etsy too? Use 🏬 Online Stores on the main menu.`,
          kb: [
            [go('🔍 Search stores', 'run:/scout')],
            [go('🌱 Watch for new stores', 'run:/fresh 30'), go('🛑 Stop watching', 'run:/freshoff')],
            [B('🏬 All platforms (Wix, Etsy…)', 'menu:onlinestores')],
            nav()
          ]
        }
      case 'onlinestores':
        return {
          text:
            `<b>🏬 Online Stores</b>\n\n` +
            `Pick a platform — the SAME deep pipeline then verifies every candidate at <b>product level</b> against its live catalog (never just the page title):\n` +
            `🛍️ <b>Shopify</b> — live /products.json check · 3+ niche-matching products required\n` +
            `🧩 <b>Wix</b> — real product pages found & matched · 3+ required\n` +
            `🧵 <b>Etsy</b> — live shop listings matched · 3+ required\n` +
            `➕ <b>More</b> — WooCommerce store API, custom builders\n\n` +
            `Social filter stays strict everywhere: pick Facebook → Facebook-only links, exact count, dead pages proven dead.\n\n` +
            `🔁 Every search auto-continues until your count is filled.`,
          kb: [
            [B('🛍️ Shopify', 'plat:shopify'), B('🧩 Wix', 'plat:wix')],
            [B('🧵 Etsy', 'plat:etsy'), B('➕ More platforms', 'plat:more')],
            [B('🌐 All platforms mixed', 'plat:all')],
            nav()
          ]
        }
      case 'aihunter':
        return {
          text:
            `<b>🤖 AI Site Hunter</b>\n\n` +
            `Finds brand-new websites built by AI builders (Lovable, Framer, Durable, Wix, v0/Bolt...) — ` +
            `their owners usually need a proper redesign, and you can pitch exactly that.\n\n` +
            `Each lead comes with: the builder it was made with, an AI-copy score, the owner's ` +
            `contact channels (email / socials / contact form), the site's weaknesses, and whether it's a ` +
            `<b>real business</b> or a developer's portfolio.\n\n` +
            `🏢 <b>Business filter</b> — every hunt keyboard has a 🏢/🌐 row: business-only mode silently skips ` +
            `developer portfolios, demos and side projects and tells you how many it skipped.\n\n` +
            `⚡ <b>Hunt</b> — scan the newest sources for fresh AI-built sites\n` +
            `🔬 <b>Check one site</b> — full AI dossier of any URL: crawled page by page — business breakdown, weaknesses, the likely prompt, rebuild plan and a ready-to-send pitch DM`,
          kb: [
            [go('⚡ Hunt Lovable sites', 'hunt:lovable')],
            [go('🖼 Hunt Framer sites', 'hunt:framer')],
            [go('🧱 Hunt Durable sites', 'hunt:durable')],
            [go('🎨 Hunt Wix sites', 'hunt:wix')],
            [go('🌐 Hunt ALL AI builders', 'hunt:all')],
            [go('🔬 Check one site', 'huntcheck')],
            nav()
          ]
        }
      case 'leads':
        return {
          text:
            `<b>📂 My Leads</b>\n\n` +
            `Every lead has a status so you never contact the same person twice:\n` +
            `new → contacted → replied → interested → client\n` +
            `(or not interested / do not contact)\n\n` +
            `<b>To change one:</b> after any report, type /mark 3 contacted (3 = the number in the report).\n\n` +
            `<b>See your leads by status:</b>`,
          kb: [
            [go('🆕 New', 'run:/leads new'), go('📨 Contacted', 'run:/leads contacted')],
            [go('💬 Replied', 'run:/leads replied'), go('⭐ Interested', 'run:/leads interested')],
            [go('🤝 Clients', 'run:/leads client'), go('🚷 Do not contact', 'run:/leads do_not_contact')],
            [go('📋 My campaigns', 'run:/campaigns')],
            nav()
          ]
        }
      case 'tools':
        return {
          text:
            `<b>🧰 Tools</b>\n\nHandy extras and an emergency reset.\n\n` +
            `🧹 <b>Cancel / reset</b> — use this if the bot seems stuck waiting for something.`,
          kb: [
            [go('🚫 Blacklisted links', 'run:/others'), go('🧾 Activity log', 'run:/audit')],
            // Owner-only, deliberately — this is the real admin screen (grant/revoke/pricing),
            // so it checks true isOwner, never the broader "has access" flag.
            [owner ? B('👥 Access requests', 'menu:accesslist') : B('🔒 Access requests', 'locked')],
            [B('🧹 Cancel / reset', 'run:/cancel')],
            [B('📜 All commands', 'menu:cmds')],
            nav()
          ]
        }
      case 'fb':
        return {
          text:
            `<b>📘 Facebook Search</b>\n\n` +
            `Find people, pages, or keyword posts on Facebook, filtered by country, account age and <b>recent activity</b>: only profiles that posted within the last N days — or between two dates you pick — so you know they're alive. Profiles whose posts can't be dated are kept, tagged "activity unknown".\n\n` +
            `Runs on the PC running the daemon — it drives a real browser with your logged-in Facebook session (one-time <code>python fb_scraper.py login</code> there).`,
          kb: [
            [go('👤 Find people', 'fb:start:people'), go('📄 Find pages', 'fb:start:pages')],
            [go('📝 Posts by keyword', 'fb:start:posts')],
            nav()
          ]
        }
      case 'help':
        return {
          text:
            `<b>❓ How this bot works</b>\n\n` +
            `In one line: it finds businesses around the world — then finds a way to contact them.\n\n` +
            `<b>The main paths</b>\n` +
            `1️⃣ 🗺️ Local Businesses — scout any city worldwide; each lead comes with phone, website, email, reviews, socials and an opportunity score\n` +
            `2️⃣ 🇬🇧 New UK Companies — freshly incorporated UK companies, straight from the official register\n` +
            `3️⃣ 🕵️ Find Contacts — paste any company list; get websites, emails, phones, socials and the owners' LinkedIn\n\n` +
            `<b>Words used here</b>\n` +
            `• <b>Lead</b> — a business you could sell to\n` +
            `• <b>Director</b> — the person who started the company (the founder)\n\n` +
            `Stuck? Tap 🧹 Cancel in Tools, or send /start.`,
          kb: [
            [B('🗺️ Start with Local Businesses', 'menu:local')],
            [B('📜 All commands', 'menu:cmds')],
            nav()
          ]
        }
      case 'cmds':
        return {
          text:
            `<b>📜 All commands</b>\n(You can also just tap the buttons — no typing needed.)\n\n` +
            `/start — main menu\n` +
            `/newuk [days] [count] [website|nowebsite] — new UK companies\n` +
            `/findco — find contacts for a pasted company list\n` +
            `/find &lt;city&gt; &lt;niche&gt; [count] — local businesses\n` +
            `/scout — search online stores (Shopify / Wix / Etsy — pick in 🏬 Online Stores)\n` +
            `/continue — resume an unfinished search yourself (normally automatic)\n` +
            `/fresh [age_days] [count] — watch for new Shopify stores\n` +
            `/hunt &lt;lovable|framer|durable|wix|all&gt; [count] — find AI-built websites (🏢 business-only toggle on every hunt screen)\n` +
            `/check &lt;url&gt; — deep-check one site (builder, contacts, weaknesses)\n` +
            `/freshoff — stop watching\n` +
            `/campaigns — your campaigns\n` +
            `/leads &lt;status&gt; — leads by status\n` +
            `/mark &lt;number&gt; &lt;status&gt; — update a lead\n` +
            `/others — blacklisted links\n` +
            `/black &lt;url&gt; — add to the blacklist\n` +
            `/scoutlist &lt;url&gt; — scan a domain list\n` +
            `/audit — activity log\n` +
            `/cancel — stop whatever I'm waiting for\n` +
            `/gift — open the gift box (free searches/passes from the owner)\n` +
            `/admin — owner admin panel\n\n` +
            `📄 Send a .txt file of links and I'll extract, dedupe and check them.\n` +
            `When a scout finishes, send outreach messages separated by / and I'll pair them with emails.`,
          kb: [nav('menu:tools')]
        }
      case 'main':
      default: {
        const custom = START_TEXT
        return {
          text: custom
            ? (custom + (hasAccessFlag ? '' : `\n\n🔒 = needs access — tap 💳 Get Access below.`))
            : (
            `<b>👋 Lead Scraper Bot</b>\n\n` +
            `Find businesses around the world — their contact info, reviews, socials, and everything you need to reach them.\n\n` +
            `<b>New here?</b> Try 🗺️ Local Businesses to scout any city on Earth, or 🕵️ Find Contacts to turn a company list into real emails, phones and socials.\n\n` +
            (hasAccessFlag ? '' : `🔒 = needs access — tap 💳 Get Access below.\n\n`) +
            `<b>What do you want to do?</b>`),
          kb: [
            [go('🗺️ Local Businesses', 'menu:local'), go('🕵️ Find Contacts', 'menu:findco')],
            [B('🇬🇧 New UK Companies', 'menu:uk'), B('🏬 Online Stores', 'menu:onlinestores')],
            [go('🤖 AI-Built Sites', 'menu:aihunter'), go('📂 My Leads', 'menu:leads')],
            [go('📘 Facebook', 'menu:fb')],
            [B('🎁 Gifts', 'menu:gifts'), B('🧰 Tools', 'menu:tools')],
            [B('❓ How it works', 'menu:help')],
            owner ? [B('🛠 Admin', 'menu:admin')] : [B('💳 Get Access', 'run:/access')],
            [B('🆕 v8 — Online Stores · Auto-continue · Anti-block', 'menu:help')]
          ]
        }
      }
    }
  }

  async function tgCall(method, payload) {
    try {
      const r = await fetch(`https://api.telegram.org/bot${BOT_TOKEN}/${method}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      })
      return await r.json()
    } catch (e) { console.error(method, 'error:', e.message); return null }
  }

  // Replace the menu in place (like BasedBot). Falls back to a new message.
  async function pushScreen(chatId, messageId, s) {
    const base = { chat_id: chatId, text: s.text, parse_mode: 'HTML', reply_markup: { inline_keyboard: s.kb }, disable_web_page_preview: true }
    if (messageId) {
      const d = await tgCall('editMessageText', { ...base, message_id: messageId })
      if (d && (d.ok || /not modified/i.test(d.description || ''))) return
    }
    await tgCall('sendMessage', base)
  }
  async function showScreen(chatId, messageId, name, owner, hasAccessFlag) {
    await pushScreen(chatId, messageId, screenFor(name, owner, hasAccessFlag))
  }

  // Owner-only: who's waiting, who's already in, one tap to approve/deny/revoke,
  // and the two editable fields (contact + price) right at the top.
  async function listOneTimeHolders() {
    const { result: ids } = await redis('SMEMBERS', 'access:onetime:ids')
    if (!ids || !ids.length) return []
    const out = []
    for (const oid of ids) {
      const { remaining } = await oneTimeInfo(oid)
      if (remaining <= 0) continue
      const { result: metaRaw } = await redis('GET', `access:meta:${oid}`)
      let who = ''
      if (metaRaw) { try { who = JSON.parse(metaRaw).who || '' } catch {} }
      out.push({ id: oid, who, remaining })
    }
    return out
  }

  async function buildAccessListScreen() {
    const pending = await listPendingRequests()
    const granted = (await listGrantedPasses()).filter(g => g.valid)
    const oneTime = await listOneTimeHolders()
    let text =
      `<b>👥 Access requests</b>\n\n` +
      `💳 Price shown to people: <b>${ACCESS_PRICE}</b>\n` +
      `📇 Payment contact: <b>${PAY_CONTACT ? PAY_CONTACT.replace(/[<>&]/g, '') : '(not set — tap below to add one)'}</b>\n` +
      `⏳ Pass length: ${PASS_DAYS} days · 🎟️ one-time credit covers 1 search\n` +
      `🎁 Free trial (${TRIAL_SIZE} search${TRIAL_SIZE === 1 ? '' : 'es'}/account, max ${FREE_RESULT_CAP} results each, automatic): <b>${AUTO_TRIAL ? 'ON' : 'OFF'}</b>\n` +
      `📅 After that, free daily search: max ${DAILY_RESULT_CAP} results, once per account per day, same ${AUTO_TRIAL ? 'ON' : 'OFF'} switch, resets midnight UTC\n`
    const kb = []
    if (pending.length) {
      text += `\n<b>⏳ Pending (${pending.length})</b>\n`
      for (const p of pending.slice(0, 10)) {
        const age = Math.max(0, Math.round((Date.now() - (p.ts || 0)) / 3600000))
        const label = (p.who || p.id).replace(/[<>&]/g, '')
        text += `• <code>${p.id}</code>${p.who ? ' — ' + label : ''} (${age}h ago)\n`
        kb.push([B(`🎟️ 1 search`, `pay1:${p.id}`), B(`✅ ${PASS_DAYS}d pass`, `payok:${p.id}`), B('❌ Deny', `payno:${p.id}`)])
      }
      if (pending.length > 10) text += `…and ${pending.length - 10} more\n`
    } else {
      text += `\nNo pending requests right now.\n`
    }
    if (granted.length) {
      text += `\n<b>✅ Active passes (${granted.length})</b>\n`
      for (const g of granted.slice(0, 10)) {
        const label = (g.who || g.id).replace(/[<>&]/g, '')
        text += `• <code>${g.id}</code>${g.who ? ' — ' + label : ''} — until ${new Date(g.expires).toISOString().slice(0, 10)}\n`
        kb.push([B(`🚫 Revoke ${label}`.slice(0, 30), `payrevoke:${g.id}`)])
      }
    }
    if (oneTime.length) {
      text += `\n<b>🎟️ One-time credits (${oneTime.length})</b>\n`
      for (const o of oneTime.slice(0, 10)) {
        const label = (o.who || o.id).replace(/[<>&]/g, '')
        text += `• <code>${o.id}</code>${o.who ? ' — ' + label : ''} — ${o.remaining} remaining\n`
        kb.push([B(`🚫 Revoke ${label}`.slice(0, 30), `pay1revoke:${o.id}`)])
      }
    }
    kb.push([B('✏️ Change contact', 'payset:contact'), B('✏️ Change price', 'payset:price')])
    kb.push([B(AUTO_TRIAL ? '🎁 Turn free trial OFF' : '🎁 Turn free trial ON', 'payset:trial'), B('✏️ Change trial size', 'payset:trialsize')])
    kb.push([B('⬅️ Back', 'menu:tools'), B('🏠 Main menu', 'menu:main')])
    return { text, kb }
  }


  // ── Admin panel + gift screens (async builders, like buildAccessListScreen) ──
  async function buildAdminScreen() {
    const [{ result: qlen }, pending, granted, oneTime, giftsOpen] = await Promise.all([
      redis('LLEN', 'jobs:find'),
      listPendingRequests(),
      listGrantedPasses(),
      listOneTimeHolders(),
      openGiftList()
    ])
    const activePasses = (granted || []).filter(g => g.valid).length
    const text =
      `<b>🛠 Admin panel</b>\n\n` +
      `📊 Queue: ${parseInt(qlen) || 0} job(s) waiting · ⏳ ${(pending || []).length} access request(s)\n` +
      `✅ ${activePasses} active pass(es) · 🎟️ ${(oneTime || []).length} one-time holder(s)\n` +
      `🎁 ${(giftsOpen || []).length} open gift(s)\n\n` +
      `Everything owner-only lives here. Tap a section:`
    const kb = [
      [B('👥 Access requests', 'menu:accesslist')],
      [B('🎁 Gifts', 'menu:admingifts')],
      [B('📈 Stats', 'menu:stats'), B('📣 Broadcast', 'adminedit:broadcast')],
      [B('📜 Command reference', 'menu:admincmds')],
      [B('✏️ Edit /start message', 'adminedit:start')],
      [B('⬅️ Back', 'menu:tools'), B('🏠 Main menu', 'menu:main')]
    ]
    return { text, kb }
  }

  async function buildGiftAdminScreen() {
    const ids = (await giftIds()).slice(-20).reverse()
    let text =
      `<b>🎁 Gift admin</b>\n\n` +
      `A gift = a bundle of searches (with a result cap) or a days-pass, plus an optional personal message.\n` +
      `Modes: 👥 everyone (each user claims once) · ⚡ first (one winner, first tap) · ❓ quiz (question — first correct answer wins, or you pick the winner yourself).\n`
    const kb = [[B('➕ Create a gift', 'giftnew')]]
    for (const id of ids) {
      const g = await getGift(id)
      if (!g) continue
      const claims = (g.winners || []).length
      text += `\n• <code>${g.id}</code> — ${g.status === 'open' ? '🟢 open' : '🔴 closed'} — ${g.mode} — ${giftPrizeText(g)} — ${claims} winner(s)`
      if (g.message) text += `\n   💌 "${g.message.slice(0, 60)}"`
      if (g.mode === 'quiz' && g.question) text += `\n   ❓ ${g.question.slice(0, 80)}`
      if (g.status === 'open') kb.push([B(`🔒 Close ${g.id}`, `giftclose:${g.id}`)])
      if (g.mode === 'quiz') kb.push([B(`📝 Attempts (${Object.keys(g.attempts || {}).length})`, `giftatt:${g.id}`)])
    }
    if (ids.length === 0) text += `\n\nNo gifts yet — tap ➕ Create a gift.`
    kb.push([B('⬅️ Back', 'menu:admin'), B('🏠 Main menu', 'menu:main')])
    return { text, kb }
  }

  async function buildGiftAttemptsScreen(gid) {
    const g = await getGift(gid)
    if (!g) return null
    const attempts = g.attempts || {}
    const uids = Object.keys(attempts)
    let text = `<b>📝 Attempts — ${gid}</b>\n\n❓ ${g.question || ''}\n✅ Correct answer: ${g.answer || ''}\n`
    const kb = []
    if (!uids.length) text += `\nNo attempts yet.`
    for (const uid of uids.slice(-20)) {
      const won = (g.winners || []).some(w => w.uid === uid)
      text += `\n• <code>${uid}</code>: "${String(attempts[uid]).slice(0, 80)}" ${won ? '🏆 winner' : ''}`
      if (!won && g.status === 'open') kb.push([B(`🏆 Mark ${uid} as winner`, `giftwin:${gid}:${uid}`)])
    }
    kb.push([B('⬅️ Back', 'menu:admingifts')])
    return { text, kb }
  }

  async function buildFbScreen(userId) {
    const runon = await getFbRunOn(userId)
    const modeBlock = runon === 'cloud'
      ? `<b>☁️ Cloud mode ON</b> — runs on GitHub Actions, your PC can be off.\n` +
        `One-time setup:\n` +
        `1️⃣ On your PC: <code>python fb_scraper.py verify</code> — when it prints ✅ SESSION OK, copy the whole fb_state.json into the repo secret <code>FB_STATE_JSON</code> (Windows: <code>type fb_state.json</code> prints it)\n` +
        `2️⃣ Secret <code>ALLOW_FB_ON_GITHUB</code> = <code>true</code>\n` +
        `⚠️ GitHub's IP is a new device to Facebook — the session can get challenged there. If a search says the session died: re-export cookies on your PC, update the secret — or use 🖥 My PC mode.`
      : `<b>🖥 PC mode ON</b> — runs on YOUR computer (safest for the login).\n` +
        `• The PC must be ON with the daemon running: <code>python maps_daemon.py</code>\n` +
        `• First time only — log in: <code>python fb_scraper.py login</code>. A Chrome window opens: type your email + password, complete any "I'm not a robot" / 2FA IN THAT WINDOW, wait until the News Feed is fully loaded, then press ENTER in the terminal.\n` +
        `• Jobs start within ~2 min while the daemon is running.`
    return {
      text:
        `<b>📘 Facebook Search</b>\n\n` +
        `Find people, pages, or keyword posts on Facebook, filtered by country, account age and <b>recent activity</b> — only profiles that posted within the window you pick (undated profiles are kept, tagged).\n\n` +
        `<b>Where should it run?</b>\n\n` + modeBlock,
      kb: [
        [B('👤 Find people', 'fb:start:people'), B('📄 Find pages', 'fb:start:pages')],
        [B('📝 Posts by keyword', 'fb:start:posts')],
        [B(runon === 'cloud' ? '☁️ Cloud ✅' : '☁️ Run in cloud (PC can be off)', 'fbmode:cloud'),
         B(runon === 'pc' ? '🖥 My PC ✅' : '🖥 Run on my PC', 'fbmode:pc')],
        [B('⬅️ Back', 'menu:main'), B('🏠 Main menu', 'menu:main')]
      ]
    }
  }

  async function buildGiftsScreen(userId) {
    const open = (await openGiftList()).filter(g => !giftDismissed(g, userId))
    if (!open.length) {
      return { text: `<b>🎁 Gifts</b>\n\nNo open gifts right now — check back soon!`, kb: [[B('🏠 Main menu', 'menu:main')]] }
    }
    let text = `<b>🎁 Open gifts</b>\n\nFirst come, first served — tap to claim.`
    const kb = []
    for (const g of open) {
      const mine = (g.winners || []).some(w => w.uid === userId)
      const taken = g.mode === 'first' && (g.winners || []).length >= 1
      const exhausted = g.mode === 'everyone' && g.maxClaims > 0 && (g.winners || []).length >= g.maxClaims
      text += `\n\n🎁 <b>${giftPrizeText(g)}</b>`
      if (g.message) text += `\n💌 ${g.message}`
      if (g.mode === 'quiz') text += `\n❓ ${g.question}`
      if (mine) { text += `\n✅ You already claimed this one.`; continue }
      if (taken || exhausted) { text += `\n🔴 Already taken.`; continue }
      kb.push(g.mode === 'quiz'
        ? [B(`✏️ Answer for: ${giftPrizeText(g)}`, `giftans:${g.id}`)]
        : [B(`🎁 Claim: ${giftPrizeText(g)}`, `giftclaim:${g.id}`)])
    }
    kb.push([B('🏠 Main menu', 'menu:main')])
    return { text, kb }
  }

  function adminCommandsScreen() {
    return {
      text:
        `<b>📜 Admin command reference</b>\n\n` +
        `<b>/admin</b> — this panel (stats + shortcuts)\n` +
        `<b>/accesslist</b> — pending requests, active passes, one-time credits — approve / deny / revoke with buttons\n` +
        `<b>/grant &lt;user id&gt; [days]</b> — give a user a paid pass (default ${PASS_DAYS}d)\n` +
        `<b>/grant1 &lt;user id&gt; [count]</b> — give one-time search credits\n` +
        `<b>/revoke &lt;user id&gt;</b> — strip pass + credits and block their free trial\n\n` +
        `<b>🎁 Gifts</b> (also: /gift → 🎁 Gifts)\n` +
        `Create a gift: prize (searches with a result cap, or a days-pass) → who gets it (everyone / first claim / quiz question) → optional personal message. Publishing DMs every known user with Answer/Claim and Decline buttons. Decline hides the gift only for that user. Winners get their prize by DM; you get a DM on every claim. For quiz gifts, open 📝 Attempts to read answers and 🏆 mark a winner by hand.\n\n` +
        `<b>✏️ Text editing</b>\n` +
        `✏️ Edit /start message — replace the welcome text shown on /start for everyone ("clear" resets it)\n\n` +
        `<b>Other owner tools</b>\n` +
        `<b>/audit</b> — last 50 commands, who & when\n` +
        `<b>/others</b> — links filtered out of the last scout\n` +
        `<b>/black &lt;url&gt;</b> — import a raw domain blacklist\n` +
        `<b>/scoutlist &lt;url&gt;</b> — check a hosted domain list as leads`,
      kb: [[B('⬅️ Back', 'menu:admin'), B('🏠 Main menu', 'menu:main')]]
    }
  }

  async function buildStatsScreen() {
    const [{ result: total }, { result: starts }] = await Promise.all([
      redis('SCARD', 'bot:users'),
      redis('GET', 'stats:starts')
    ])
    const keys = []
    for (let i = 0; i < 7; i++) {
      const d = new Date(Date.now() - i * 86400000).toISOString().slice(0, 10)
      keys.push(`bot:active:${d}`)
    }
    await redis('SUNIONSTORE', 'bot:active:7d_tmp', ...keys)
    const { result: active7 } = await redis('SCARD', 'bot:active:7d_tmp')
    await redis('DEL', 'bot:active:7d_tmp')
    const { result: activeToday } = await redis('SCARD', `bot:active:${todayKey()}`)
    const text =
      `<b>📈 Bot stats</b>\n\n` +
      `👥 Total users (ever interacted): <b>${parseInt(total) || 0}</b>\n` +
      `🚀 /start clicks (all time): <b>${parseInt(starts) || 0}</b>\n` +
      `📅 Active today: <b>${parseInt(activeToday) || 0}</b>\n` +
      `🗓 Active in the last 7 days: <b>${parseInt(active7) || 0}</b>\n\n` +
      `A "user" is anyone who has ever sent a message or tapped a button.`
    return { text, kb: [
      [B('📣 Broadcast to all users', 'adminedit:broadcast')],
      [B('⬅️ Back', 'menu:admin'), B('🏠 Main menu', 'menu:main')]
    ] }
  }

  async function broadcastMessage(fromChatId, text) {
    const { result: ids } = await redis('SMEMBERS', 'bot:users')
    if (!ids || !ids.length) { await send(fromChatId, 'No users to broadcast to yet.'); return }
    let ok = 0, failed = 0
    for (const uid of ids) {
      try {
        const r = await fetch(`https://api.telegram.org/bot${BOT_TOKEN}/sendMessage`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ chat_id: uid, text: text.slice(0, 4096), disable_web_page_preview: true })
        })
        const d = await r.json()
        if (d.ok) ok++; else failed++
      } catch { failed++ }
      await new Promise(r => setTimeout(r, 35))
    }
    await send(fromChatId,
      `📣 Broadcast done — delivered to <b>${ok}</b> user(s)` +
      (failed ? `, ${failed} failed (they blocked the bot or deleted the chat)` : '') + `.`)
  }

  async function answerCb(id, text, alert) {
    await tgCall('answerCallbackQuery', { callback_query_id: id, ...(text ? { text, show_alert: !!alert } : {}) })
  }

  // Makes the "/" list in Telegram show /start (and the rest) + the Menu button.
  async function registerCommands(ownerChatId) {
    const pub = [
      ['start', '🏠 Open the main menu'], ['menu', '🏠 Main menu'], ['newuk', '🇬🇧 New UK companies'],
      ['hunt', '🤖 Hunt AI-built sites'], ['check', '🔬 Deep-check one site'],
      ['access', '💳 Get access / check status'], ['gift', '🎁 Open the gift box'],
      ['help', '❓ How this bot works'], ['cancel', '🧹 Stop what I\'m waiting for']
    ]
    const all = [
      ['start', '🏠 Open the main menu'], ['menu', '🏠 Main menu'], ['help', '❓ How this bot works'],
      ['newuk', '🇬🇧 New UK companies'], ['findco', '🕵️ Find contacts for companies'],
      ['find', '🗺️ Local businesses'], ['scout', '🛍️ Search Shopify stores'],
      ['fb', '📘 Facebook people/pages search'],
      ['hunt', '🤖 Hunt AI-built sites'], ['check', '🔬 Deep-check one site'],
      ['fresh', '🌱 Watch for brand-new stores'], ['freshoff', '🛑 Stop watching new stores'],
      ['campaigns', '📋 Your campaigns'], ['leads', '📂 Leads by status'], ['mark', '✅ Update a lead\'s status'],
      ['others', '🚫 Blacklisted links'], ['black', '🔒 Add to blacklist'], ['scoutlist', '🕵️ Scan a domain list'],
      ['audit', '🧾 Activity log'], ['cancel', '🧹 Stop what I\'m waiting for'],
      ['gift', '🎁 Gifts (manage, owner)'], ['admin', '🛠 Admin panel (owner)'],
      ['access', '🔑 My access status'], ['grant', '✅ Give a user a day-pass (owner)'],
      ['grant1', '🎟️ Give a user 1 search (owner)'], ['accesslist', '👥 Pending + active access (owner)']
    ].map(([command, description]) => ({ command, description }))
    await tgCall('setMyCommands', { commands: pub.map(([command, description]) => ({ command, description })) })
    await tgCall('setMyCommands', { commands: all, scope: { type: 'chat', chat_id: ownerChatId } })
    await tgCall('setChatMenuButton', { menu_button: { type: 'commands' } })
  }

  // ── Menu / guided-flow button presses (menu:, run:, wiz:, locked) ──
  if (body.callback_query && /^(menu:|run:|wiz:|locked|pay|gift|adminedit)/.test(body.callback_query.data || '')) {
    const cq = body.callback_query
    const d = cq.data
    const cbChat = cq.message.chat.id
    const cbMsg = cq.message.message_id

    const isPayCb = d === 'pay:request' || d === 'pay:byoc'
    // Same rule as the text gate: a granted user's taps always work, whether or
    // not PUBLIC_ACCESS is on — that toggle only governs a totally un-granted stranger.
    if (!isOwner && !PUBLIC_ACCESS && !isPayCb && !hasAccess) {
      await answerCb(cq.id, 'Private bot.', true)
      return res.status(200).send('OK')
    }
    if (d === 'locked') {
      await answerCb(cq.id, '🔒 Owner-only for now — this feature uses private accounts and limits.', true)
      return res.status(200).send('OK')
    }

    if (d.startsWith('menu:')) {
      await answerCb(cq.id)
      const wq = await getUserQueue(actorId)
      if (wq.wizard) { wq.wizard = null; await saveUserQueue(actorId, wq) }
      const screenName = d.slice(5)
      if (screenName === 'accesslist') {
        if (!isOwner) { await answerCb(cq.id, '🔒 Owner-only.', true); return res.status(200).send('OK') }
        await pushScreen(cbChat, cbMsg, await buildAccessListScreen())
        return res.status(200).send('OK')
      }
      if (screenName === 'gifts') {
        await pushScreen(cbChat, cbMsg, await buildGiftsScreen(actorId))
        return res.status(200).send('OK')
      }
      if (screenName === 'admin' || screenName === 'admingifts' || screenName === 'admincmds' || screenName === 'stats') {
        if (!isOwner) { await answerCb(cq.id, '🔒 Owner-only.', true); return res.status(200).send('OK') }
        if (screenName === 'admin') await pushScreen(cbChat, cbMsg, await buildAdminScreen())
        else if (screenName === 'admingifts') await pushScreen(cbChat, cbMsg, await buildGiftAdminScreen())
        else if (screenName === 'stats') await pushScreen(cbChat, cbMsg, await buildStatsScreen())
        else await pushScreen(cbChat, cbMsg, adminCommandsScreen())
        return res.status(200).send('OK')
      }
      if (screenName === 'fb') {
        await pushScreen(cbChat, cbMsg, await buildFbScreen(actorId))
        return res.status(200).send('OK')
      }
      await showScreen(cbChat, cbMsg, screenName, isOwner, hasAccess)
      return res.status(200).send('OK')
    }

    if (d.startsWith('wiz:')) {
      if (!hasAccess) { await answerCb(cq.id, '🔒 Tap 💳 Get Access first.', true); return res.status(200).send('OK') }
      await answerCb(cq.id)
      const wq = await getUserQueue(actorId)
      const parts = d.split(':')
      if (parts[1] === 'find' && !parts[2]) {
        wq.wizard = { cmd: 'find', step: 'city' }
        await saveUserQueue(actorId, wq)
        await tgCall('sendMessage', { chat_id: cbChat, parse_mode: 'HTML',
          text: `<b>🗺️ Step 1 of 3 — Where?</b>\n\nType the city or area.\nExamples: <i>Austin</i> · <i>Lagos Nigeria</i> · <i>banana island lagos</i>\n\n(Changed your mind? /cancel)` })
        return res.status(200).send('OK')
      }
      if (parts[1] === 'niche' && wq.wizard) {
        if (parts[2] === 'other') {
          wq.wizard.step = 'niche_text'
          await saveUserQueue(actorId, wq)
          await tgCall('sendMessage', { chat_id: cbChat, text: 'Type the business type as ONE word (e.g. dentist, barber, plumber).' })
          return res.status(200).send('OK')
        }
        wq.wizard.niche = parts[2]; wq.wizard.step = 'count'
        await saveUserQueue(actorId, wq)
        await tgCall('sendMessage', { chat_id: cbChat, parse_mode: 'HTML',
          text: `<b>🗺️ Step 3 of 3 — How many?</b>\n\n${wq.wizard.niche.replace(/_/g, ' ')} in ${wq.wizard.city}`,
          reply_markup: { inline_keyboard: countButtons(actorTier) } })
        return res.status(200).send('OK')
      }
      if (parts[1] === 'count' && wq.wizard && wq.wizard.city && wq.wizard.niche) {
        const cmd = `/find ${wq.wizard.city} ${wq.wizard.niche} ${parseInt(parts[2]) || 20}`
        wq.wizard = null
        await saveUserQueue(actorId, wq)
        body = { message: { chat: cq.message.chat, from: cq.from, text: cmd } }   // fall through as if typed
      } else {
        await tgCall('sendMessage', { chat_id: cbChat, text: 'That guided search expired — open 🗺️ Local Businesses to start again.' })
        return res.status(200).send('OK')
      }
    }

    if (d === 'pay:request') {
      await answerCb(cq.id)
      const who = [cq.from?.first_name, cq.from?.last_name, cq.from?.username ? '@' + cq.from.username : '']
        .filter(Boolean).join(' ')
      await addPendingRequest(actorId, who)
      if (ADMIN_ID) {
        await tgCall('sendMessage', {
          chat_id: ADMIN_ID, parse_mode: 'HTML',
          text:
            `💳 <b>Access request</b>\n` +
            `User ID: <code>${actorId}</code>${who ? '\nName: ' + who.replace(/[<>&]/g, '') : ''}\n` +
            `Price: ${ACCESS_PRICE}${PAY_CONTACT ? ' → pay to ' + PAY_CONTACT : ' (set a payment contact in 👥 Access requests)'}\n\n` +
            `🎟️ 1 search = exactly one /find or /findco run, then they're done.\n` +
            `✅ ${PASS_DAYS} days = unlimited runs until it expires.\n` +
            `This also sits under 🧰 Tools → 👥 Access requests if you miss it here.`,
          reply_markup: { inline_keyboard: [
            [B(`🎟️ 1 search`, `pay1:${actorId}`), B(`✅ ${PASS_DAYS} days`, `payok:${actorId}`)],
            [B('❌ Deny', `payno:${actorId}`)]
          ] }
        })
      }
      await tgCall('sendMessage', {
        chat_id: cbChat, parse_mode: 'HTML',
        text: `💳 <b>Access pass — ${ACCESS_PRICE} for ${PASS_DAYS} days</b>\n\n` +
          (PAYMENT_LINK
            ? `Pay ${PAY_CONTACT ? PAY_CONTACT.replace(/[<>&]/g, '') : 'here'} — once the owner confirms it, your access switches on:`
            : `The bot owner hasn't set up a payment contact yet — your request has been sent to them directly.`),
        reply_markup: PAYMENT_LINK ? { inline_keyboard: [[{ text: `💳 Pay ${ACCESS_PRICE}`, url: PAYMENT_LINK }]] } : undefined
      })
      return res.status(200).send('OK')
    }

    if (d === 'pay:byoc') {
      await answerCb(cq.id)
      await tgCall('sendMessage', {
        chat_id: cbChat, parse_mode: 'HTML',
        text:
          `<b>🔌 Connect your own account (free)</b>\n\n` +
          `1. In your browser, log into the account you normally search with\n` +
          `2. Export your session file with any cookie-export extension and save it as <code>cookies.json</code>\n` +
          `3. Send the file here as a document\n\n` +
          `From then on, your searches run privately through your own connection with your own ` +
          `limits — the shared one is never touched. Re-send the file anytime to refresh ` +
          `(sessions expire every few weeks).`
      })
      return res.status(200).send('OK')
    }

    if (d.startsWith('payok:') || d.startsWith('payno:')) {
      if (!isOwner) { await answerCb(cq.id, 'Owner only.', true); return res.status(200).send('OK') }
      const target = d.split(':')[1]
      const match = (await listPendingRequests()).find(p => p.id === target)
      if (d.startsWith('payok:')) {
        await grantPass(target, PASS_DAYS, match?.who || '')
        await tgCall('sendMessage', {
          chat_id: target,
          text: `✅ Your ${PASS_DAYS}-day access pass is active! /findco, /find, /scout and /fresh now work for you until ${new Date(Date.now() + PASS_DAYS * 86400000).toISOString().slice(0, 10)}. Send /access anytime to check your status.`
        })
        await answerCb(cq.id, `Granted ${target} ${PASS_DAYS} days.`)
      } else {
        await removePendingRequest(target)
        await tgCall('sendMessage', { chat_id: target, text: 'Your access request was declined. If you already paid, message the bot owner with your proof.' })
        await answerCb(cq.id, 'Denied.')
      }
      return res.status(200).send('OK')
    }

    if (d.startsWith('payrevoke:')) {
      if (!isOwner) { await answerCb(cq.id, 'Owner only.', true); return res.status(200).send('OK') }
      const target = d.split(':')[1]
      await redis('DEL', `pass:${target}`)
      await redis('SREM', 'access:granted:ids', target)
      await redis('SET', `trial:used:${target}`, '1')  // a revoke is a full block — no auto-trial fallback in
      await tgCall('sendMessage', { chat_id: target, text: 'Your access pass was revoked by the bot owner.' })
      await pushScreen(cbChat, cbMsg, await buildAccessListScreen())
      await answerCb(cq.id, `Revoked ${target}.`)
      return res.status(200).send('OK')
    }

    if (d.startsWith('pay1revoke:')) {
      if (!isOwner) { await answerCb(cq.id, 'Owner only.', true); return res.status(200).send('OK') }
      const target = d.split(':')[1]
      await redis('SET', `onetime:${target}`, '0')
      await redis('SREM', 'access:onetime:ids', target)
      await redis('SET', `trial:used:${target}`, '1')  // a revoke is a full block — no auto-trial fallback in
      await tgCall('sendMessage', { chat_id: target, text: 'Your one-time search credit was revoked by the bot owner.' })
      await pushScreen(cbChat, cbMsg, await buildAccessListScreen())
      await answerCb(cq.id, `Revoked ${target}'s credit.`)
      return res.status(200).send('OK')
    }

    if (d.startsWith('pay1:')) {
      if (!isOwner) { await answerCb(cq.id, 'Owner only.', true); return res.status(200).send('OK') }
      const target = d.split(':')[1]
      const match = (await listPendingRequests()).find(p => p.id === target)
      await grantOneTime(target, 1, match?.who || '')
      await tgCall('sendMessage', {
        chat_id: target,
        text: `✅ You've been granted one search! Send /find or /findco whenever you're ready — it covers exactly one of those, then it's used up. Send /access anytime to check your status.`
      })
      await pushScreen(cbChat, cbMsg, await buildAccessListScreen())
      await answerCb(cq.id, `Granted ${target} 1 search.`)
      return res.status(200).send('OK')
    }

    if (d === 'payset:trial') {
      if (!isOwner) { await answerCb(cq.id, '🔒 Owner-only.', true); return res.status(200).send('OK') }
      AUTO_TRIAL = !AUTO_TRIAL
      await redis('SET', 'config:auto_trial', AUTO_TRIAL ? 'true' : 'false')
      await pushScreen(cbChat, cbMsg, await buildAccessListScreen())
      await answerCb(cq.id, `Free trial turned ${AUTO_TRIAL ? 'ON' : 'OFF'}.`)
      return res.status(200).send('OK')
    }

    if (d === 'payset:contact' || d === 'payset:price' || d === 'payset:trialsize') {
      if (!isOwner) { await answerCb(cq.id, '🔒 Owner-only.', true); return res.status(200).send('OK') }
      await answerCb(cq.id)
      const pq = await getUserQueue(actorId)
      if (d === 'payset:contact') {
        pq.awaitingPayPrice = false; pq.awaitingTrialSize = false
        pq.awaitingPayContact = true
        await saveUserQueue(actorId, pq)
        await tgCall('sendMessage', {
          chat_id: cbChat, parse_mode: 'HTML',
          text: `<b>✏️ New payment contact</b>\n\nSend a Telegram username (e.g. <code>@zammynn</code>) or a full payment link ` +
                `(PayPal.me, bank link, etc).\n\nCurrent: ${PAY_CONTACT ? PAY_CONTACT.replace(/[<>&]/g, '') : '(not set)'}\n\n(/cancel to stop)`
        })
      } else if (d === 'payset:price') {
        pq.awaitingPayContact = false; pq.awaitingTrialSize = false
        pq.awaitingPayPrice = true
        await saveUserQueue(actorId, pq)
        await tgCall('sendMessage', {
          chat_id: cbChat, parse_mode: 'HTML',
          text: `<b>✏️ New price</b>\n\nSend the price text to show people, e.g. <code>$1</code> or <code>£2.50</code>.\n\nCurrent: ${ACCESS_PRICE}\n\n(/cancel to stop)`
        })
      } else {
        pq.awaitingPayContact = false; pq.awaitingPayPrice = false
        pq.awaitingTrialSize = true
        await saveUserQueue(actorId, pq)
        await tgCall('sendMessage', {
          chat_id: cbChat, parse_mode: 'HTML',
          text: `<b>✏️ Free searches per new account</b>\n\nSend a number, e.g. <code>2</code>.\n\nCurrent: ${TRIAL_SIZE}\n\n(/cancel to stop)`
        })
      }
      return res.status(200).send('OK')
    }

    if (d.startsWith('giftdecline:')) {
      const gid = d.slice('giftdecline:'.length)
      const ran = await withGiftLock(gid, async () => {
        const g = await getGift(gid)
        if (g && !giftDismissed(g, actorId)) {
          g.dismissed = g.dismissed || []
          g.dismissed.push(String(actorId))
          await saveGift(g)
        }
      })
      await tgCall('editMessageText', {
        chat_id: cbChat, message_id: cbMsg,
        text: ran ? '🎁 Gift declined. It is hidden only for you; nobody else is affected.' : 'Please tap Decline again in a moment.',
        reply_markup: { inline_keyboard: [[B('🎁 Other gifts', 'menu:gifts'), B('🏠 Main menu', 'menu:main')]] }
      })
      await answerCb(cq.id, ran ? 'Gift dismissed for you.' : 'Try again in a moment.')
      return res.status(200).send('OK')
    }

    if (d.startsWith('giftclaim:')) {
      await answerCb(cq.id)
      await claimGift(cbChat, actorId, d.slice('giftclaim:'.length))
      return res.status(200).send('OK')
    }

    if (d.startsWith('giftans:')) {
      await answerCb(cq.id)
      const gid = d.slice('giftans:'.length)
      const g0 = await getGift(gid)
      if (!g0 || g0.status !== 'open') { await send(cbChat, 'That gift is no longer available.'); return res.status(200).send('OK') }
      const gq2 = await getUserQueue(actorId)
      gq2.answeringGift = gid
      await saveUserQueue(actorId, gq2)
      await send(cbChat, `✏️ Send your answer as a normal message (one message = one answer).\n\n❓ ${g0.question}`)
      return res.status(200).send('OK')
    }

    if (d === 'giftnew') {
      if (!isOwner) { await answerCb(cq.id, 'Owner only.', true); return res.status(200).send('OK') }
      await answerCb(cq.id)
      const gq3 = await getUserQueue(actorId)
      gq3.giftDraft = { step: 'kind' }
      await saveUserQueue(actorId, gq3)
      await tgCall('sendMessage', { chat_id: cbChat, parse_mode: 'HTML',
        text: `<b>➕ New gift — step 1 of 4</b>\n\nWhat does the winner get?`,
        reply_markup: { inline_keyboard: [
          [B('🎟️ A bundle of searches', 'gifttype:credits'), B('⏳ A days-pass', 'gifttype:pass')]
        ] } })
      return res.status(200).send('OK')
    }

    if (d.startsWith('gifttype:') || d.startsWith('giftmode:')) {
      if (!isOwner) { await answerCb(cq.id, 'Owner only.', true); return res.status(200).send('OK') }
      await answerCb(cq.id)
      const gq5 = await getUserQueue(actorId)
      if (!gq5.giftDraft) return res.status(200).send('OK')
      if (d.startsWith('gifttype:')) {
        gq5.giftDraft.kind = d.split(':')[1]
        gq5.giftDraft.step = gq5.giftDraft.kind === 'pass' ? 'days' : 'searches'
        await saveUserQueue(actorId, gq5)
        await send(cbChat, gq5.giftDraft.kind === 'pass'
          ? `➕ How many days should the pass last? Send a number 1–365.`
          : `➕ How many searches should the gift include? Send a number 1–100.`)
        return res.status(200).send('OK')
      }
      const mode = d.split(':')[1]
      gq5.giftDraft.mode = mode
      if (mode === 'everyone') {
        gq5.giftDraft.step = 'maxclaims'
        await saveUserQueue(actorId, gq5)
        await send(cbChat, `👥 Max number of claims? Send 0 for unlimited, or a number (e.g. 10).`)
      } else if (mode === 'quiz') {
        gq5.giftDraft.step = 'question'
        await saveUserQueue(actorId, gq5)
        await send(cbChat, `❓ Send the quiz question as one message.`)
      } else {
        gq5.giftDraft.step = 'message'
        await saveUserQueue(actorId, gq5)
        await send(cbChat, `⚡ First claim wins.\n\nAttach a personal message for the winner? Send it now, or reply "skip".`)
      }
      return res.status(200).send('OK')
    }

    if (d.startsWith('giftclose:') || d.startsWith('giftatt:') || d.startsWith('giftwin:')) {
      if (!isOwner) { await answerCb(cq.id, 'Owner only.', true); return res.status(200).send('OK') }
      await answerCb(cq.id)
      const parts = d.split(':')
      const gid = parts[1]
      if (parts[0] === 'giftclose') {
        await withGiftLock(gid, async () => {
          const g = await getGift(gid)
          if (g) { g.status = 'closed'; await saveGift(g) }
        })
        await pushScreen(cbChat, cbMsg, await buildGiftAdminScreen())
      } else if (parts[0] === 'giftatt') {
        const s = await buildGiftAttemptsScreen(gid)
        if (s) await pushScreen(cbChat, cbMsg, s)
      } else {
        const uid2 = parts.slice(2).join(':')
        await withGiftLock(gid, async () => {
          const g = await getGift(gid)
          if (g && g.status === 'open' && !(g.winners || []).some(w => String(w.uid) === String(uid2))) {
            g.winners = g.winners || []
            g.winners.push({ uid: uid2, ts: Date.now() })
            g.status = 'closed'
            await saveGift(g)
            await awardGiftTo(g, uid2)
            await deliverGift(uid2, g, '🏆 Awarded by the owner.')
            await notifyOwnerGiftLine(g, uid2, 'awarded manually')
          }
        })
        await pushScreen(cbChat, cbMsg, await buildGiftAdminScreen())
      }
      return res.status(200).send('OK')
    }

    if (d === 'adminedit:start' || d === 'adminedit:broadcast') {
      if (!isOwner) { await answerCb(cq.id, '🔒 Owner-only.', true); return res.status(200).send('OK') }
      await answerCb(cq.id)
      const gq6 = await getUserQueue(actorId)
      if (d === 'adminedit:start') {
        gq6.awaitingBroadcast = false
        gq6.awaitingStartText = true
        await saveUserQueue(actorId, gq6)
        await tgCall('sendMessage', { chat_id: cbChat, parse_mode: 'HTML',
          text: `<b>✏️ Edit the /start message</b>\n\nSend the new welcome text (plain text, up to ~900 characters) — it replaces the default intro shown to everyone on /start.\n\nCurrent: ${START_TEXT ? '"' + START_TEXT.slice(0, 120) + '"' : '(default)'}\n\nSend "clear" via this same button to reset to default. (/cancel to stop)` })
      } else {
        gq6.awaitingStartText = false
        gq6.awaitingBroadcast = true
        await saveUserQueue(actorId, gq6)
        await tgCall('sendMessage', { chat_id: cbChat, parse_mode: 'HTML',
          text: `<b>📣 Broadcast</b>\n\nSend the message you want delivered to EVERY user of the bot.\n\nPlain text only (no photos/documents), up to ~4000 characters. Everyone gets it exactly as you send it. (/cancel to stop)` })
      }
      return res.status(200).send('OK')
    }

    if (d.startsWith('run:')) {
      const cmd = d.slice(4)
      const base = cmd.split(' ')[0].toLowerCase()
      if (!isOwner && !PUBLIC_CMDS.includes(base) && !OWNER_SESSION_CMDS.includes(base)) {
        await answerCb(cq.id, '🔒 Owner-only for now.', true)
        return res.status(200).send('OK')
      }
      await answerCb(cq.id)
      body = { message: { chat: cq.message.chat, from: cq.from, text: cmd } }   // fall through as if typed
    }
  }

  // ══════════════════════════════════════════════
  //  CALLBACK BUTTONS
  // ══════════════════════════════════════════════

  if (body.callback_query) {
    const cbChatId = body.callback_query.message.chat.id
    const cbUserId = String(body.callback_query.from?.id || '')
    const data     = body.callback_query.data || ''
    const cbId     = body.callback_query.id

    await answerCallback(cbId)

    // Audit log
    await redis('RPUSH', 'audit:commands', JSON.stringify({ ts: new Date().toISOString(), user: cbUserId, text: '/cb ' + data.slice(0, 90) }))
    await redis('LTRIM', 'audit:commands', 0, 499)

    // This block is the /scout flow only — same access rule as everywhere else:
    // owner always in, anyone else needs an actual tier (paid/trial/daily/byoc),
    // independent of whether PUBLIC_ACCESS happens to be on.
    if (!isOwner && !hasAccess) {
      await send(cbChatId, 'Private bot.')
      return res.status(200).send('OK')
    }

    const cbLocked = await acquireLock(cbUserId)
    if (!cbLocked) return res.status(200).send('OK')

    try {
      if (data === 'lockedyes' || data === 'lockedno') {
        const q = await getUserQueue(cbUserId)
        const search = q.pendingSearch
        q.awaitingLockedFilter = false
        if (!search) { await saveUserQueue(cbUserId, q); return res.status(200).send('OK') }
        search.includeLocked = data === 'lockedyes'
        if (search.isDirectList) {
          q.pendingSearch = null
          await saveUserQueue(cbUserId, q)
          const batchLinks = search.rawLinks.slice(0, search.wantCount)
          return await startBatchJob(cbChatId, cbUserId, batchLinks, search.label, null, null, search.includeLocked, search.wantCount, search.freshDays || null)
        }
        q.awaitingSocialFilter = true
        await saveUserQueue(cbUserId, q)
        await send(cbChatId,
          `📱 Social-media filter\n\nType ALL to show every usable store, or type ONE platform that every result must have: LinkedIn, Facebook, Instagram, or X.\n\n` +
          `If a store lacks a valid link for your chosen platform, it is skipped and does not count toward your requested total.`)
        return res.status(200).send('OK')
      }

      if (data === 'scout_custom') {
        await send(cbChatId, 'Send your custom search query now.')
        const q = await getUserQueue(cbUserId)
        q.awaitingCustomQuery = true
        await saveUserQueue(cbUserId, q)
        return res.status(200).send('OK')
      }

      if (data === 'scoutdatecustom') {
        const q = await getUserQueue(cbUserId)
        if (!q.pendingSearch || q.pendingSearch.isDirectList) {
          await send(cbChatId, 'That search expired — send /scout to start again.')
          return res.status(200).send('OK')
        }
        q.awaitingCustomDate = true
        q.customDate = { step: 'mode' }
        await saveUserQueue(cbUserId, q)
        await sendKeyboard(cbChatId, '📅 Custom date — choose a search type:', [
          [{ text: '1️⃣ One exact day', callback_data: 'scoutdatemode:single' }],
          [{ text: '↩️ Range counting backward', callback_data: 'scoutdatemode:range' }]
        ])
        return res.status(200).send('OK')
      }

      if (data.startsWith('scoutdatemode:')) {
        const q = await getUserQueue(cbUserId)
        if (!q.pendingSearch || !q.customDate) {
          await send(cbChatId, 'That custom date flow expired — send /scout to start again.')
          return res.status(200).send('OK')
        }
        q.customDate.mode = data.endsWith(':range') ? 'range' : 'single'
        q.customDate.step = 'year'
        await saveUserQueue(cbUserId, q)
        await send(cbChatId, `📅 ${q.customDate.mode === 'range' ? 'Backward range' : 'Single day'} selected.\n\nStep 1: type the YEAR (for example, 2026).`)
        return res.status(200).send('OK')
      }

      if (data.startsWith('scoutagegate:')) {
        const q = await getUserQueue(cbUserId)
        if (!q.pendingSearch || q.pendingSearch.isDirectList) {
          await send(cbChatId, 'That search expired — send /scout to start again.')
          return res.status(200).send('OK')
        }
        const enforce = data.endsWith(':enforce')
        q.pendingSearch.ageGate = enforce
        q.awaitingScoutAgeGate = false
        q.awaitingLockedFilter = true
        await saveUserQueue(cbUserId, q)
        await sendKeyboard(cbChatId,
          (enforce
            ? `🆕 Age gate ON — only stores whose first-ever certificate falls inside your window will be shown. Old ones get skipped and logged (see /others). Slower, since every candidate needs an age lookup.\n\n`
            : `♻️ Any store age — old stores scanned inside your window will show as before.\n\n`) +
          `🔐 Include password-protected / "coming soon" stores?`, [
          [{ text: '✅ Yes, show them', callback_data: 'lockedyes' }],
          [{ text: '🚫 No, skip them', callback_data: 'lockedno' }]
        ])
        return res.status(200).send('OK')
      }

      if (data.startsWith('scoutcountry:')) {
        // v11 multi-select: tap = toggle (✅), then press Done to launch.
        const code = data.slice('scoutcountry:'.length)
        const q0 = await getUserQueue(cbUserId)
        if (!q0.pendingSearch || !q0.awaitingScoutCountry) {
          await send(cbChatId, 'That search expired — send /scout to start again.')
          return res.status(200).send('OK')
        }
        if (code === 'any') await setScoutCountries(cbUserId, [])
        else await toggleScoutCountry(cbUserId, code)
        const sel = await getScoutCountries(cbUserId)
        try {
          await tgCall('editMessageReplyMarkup', {
            chat_id: cbChatId, message_id: body.callback_query.message.message_id,
            reply_markup: { inline_keyboard: scoutCountryKeyboard(sel) }
          })
        } catch {}
        return res.status(200).send('OK')
      }

      if (data === 'fbmode:cloud' || data === 'fbmode:pc') {
        await redis('SET', `fb:runon:${cbUserId}`, data === 'fbmode:cloud' ? 'cloud' : 'pc', 'EX', 2592000)
        try {
          await pushScreen(cbChatId, body.callback_query.message.message_id, await buildFbScreen(cbUserId))
        } catch { await send(cbChatId, (await buildFbScreen(cbUserId)).text) }
        return res.status(200).send('OK')
      }

      if (data.startsWith('fb:start:')) {
        if (!(await gateOwnerSession(cbChatId, cbUserId, '/fb', ''))) return res.status(200).send('OK')
        const wq = await getUserQueue(cbUserId)
        const _ft = data.endsWith(':people') ? 'people' : data.endsWith(':posts') ? 'posts' : 'pages'
        wq.wizard = { cmd: 'fb', ftype: _ft, step: 'query' }
        await saveUserQueue(cbUserId, wq)
        await send(cbChatId, _ft === 'posts'
          ? `📝 What keyword should I search POSTS for? Type a phrase, e.g. "myshopify.com" or "new cafe opening".`
          : `📘 What should I search for on Facebook? Type a phrase, e.g. "coffee shop owners".`)
        return res.status(200).send('OK')
      }
      if (data.startsWith('fbact:') || data.startsWith('fbcount:')) {
        const wq = await getUserQueue(cbUserId)
        if (!wq.wizard || wq.wizard.cmd !== 'fb') {
          await send(cbChatId, 'That search expired — open 📘 Facebook to start again.')
          return res.status(200).send('OK')
        }
        if (data.startsWith('fbact:')) {
          const choice = data.split(':')[1]
          if (choice === 'custom') {
            // Date-range activity filter: wizard asks for start, then end date.
            wq.wizard.active_within = 0
            wq.wizard.active_from = ''
            wq.wizard.active_until = ''
            wq.wizard.step = 'fbfrom'
            await saveUserQueue(cbUserId, wq)
            await send(cbChatId, `📅 Custom activity range — I'll only keep profiles whose most recent post falls between two dates.\n\nSend the START date as YYYY-MM-DD (e.g. 2026-10-01) — or "skip" for no start limit.`)
            return res.status(200).send('OK')
          }
          wq.wizard.active_within = parseInt(choice) || 0
          wq.wizard.active_from = ''
          wq.wizard.active_until = ''
          wq.wizard.step = 'count'
          await saveUserQueue(cbUserId, wq)
          await sendKeyboard(cbChatId, wq.wizard.ftype === 'posts'
            ? `✅ Posted-when filter set. How many posts should I collect (max 40)?`
            : `✅ Activity filter set. How many profiles should I visit (max 40)?`, [
            [{ text: '10', callback_data: 'fbcount:10' }, { text: '20', callback_data: 'fbcount:20' }, { text: '40', callback_data: 'fbcount:40' }]
          ])
          return res.status(200).send('OK')
        }
        const max = Math.min(Math.max(parseInt(data.split(':')[1]) || 20, 1), 40)
        const w = wq.wizard
        wq.wizard = null
        await saveUserQueue(cbUserId, wq)
        const runon = await getFbRunOn(cbUserId)
        const payload = { type: 'fbscrape', chat_id: cbChatId, query: w.query, ftype: w.ftype,
                          country: w.country || '', min_age_years: w.min_age_years || 0,
                          active_within: w.active_within || 0,
                          active_from: w.active_from || '', active_until: w.active_until || '',
                          runon, max, job_id: `fb-${Date.now()}` }
        const label = `${w.ftype} "${w.query}"`
        const queued = await queueJob(cbChatId, cbUserId, payload, label)
        if (!queued) return res.status(200).send('OK')
        const dispatched = await triggerGithubWorkflow()
        await send(cbChatId, `✅ Facebook job posted: ${label} (max ${max}, ${runon === 'cloud' ? '☁️ cloud' : '🖥 your PC'}). ` +
          (dispatched ? '⚡ Dispatch sent.' : '⏳ Queued.') + ' Results land here.')
        return res.status(200).send('OK')
      }

      if (data === 'scoutdone') {
        const q0 = await getUserQueue(cbUserId)
        if (!q0.pendingSearch || !q0.awaitingScoutCountry) {
          await send(cbChatId, 'That search expired — send /scout to start again.')
          return res.status(200).send('OK')
        }
        return await launchScoutFromPending(cbChatId, cbUserId)
      }

      // v10: one-tap filter relaxation from a "dug short" wrap-up — reruns the
      // SAME search with exactly one filter loosened (any social / any country /
      // any age). Already-checked stores stay skipped; the urlscan cursor starts
      // fresh and pages DEEPER into the index for new candidates.
      if (data.startsWith('scoutrelax:')) {
        const qR = await getUserQueue(cbUserId)
        const ls = qR.lastSearch
        if (!ls) { await send(cbChatId, 'That search has expired — send /scout to start again.'); return res.status(200).send('OK') }
        const what = data.slice('scoutrelax:'.length)
        const relaxed = { ...ls }
        if (what === 'social') {
          relaxed.requiredSocial = null
          await send(cbChatId, `🔁 Restarting the same search with ANY social accepted…`)
        } else if (what === 'country') {
          relaxed.scoutCountries = []
          await setScoutCountries(cbUserId, [])
          await send(cbChatId, `🔁 Restarting the same search with ANY country accepted…`)
        } else if (what === 'age') {
          relaxed.freshDays = null
          relaxed.ageGate = false
          await send(cbChatId, `🔁 Restarting the same search with ANY store age accepted…`)
        } else {
          return res.status(200).send('OK')
        }
        return await startScoutJob(cbChatId, cbUserId, relaxed.query, relaxed.label, relaxed.wantCount,
          relaxed.includeLocked, relaxed.month, relaxed.freshDays, relaxed.dateRange || null,
          relaxed.requiredSocial || null, relaxed.ageGate, relaxed.platform || 'shopify',
          relaxed.scoutCountries || null, relaxed.nicheTerms || null)
      }

      // ── 🏬 Online Stores platform picker (Shopify / Wix / Etsy / More) ──
      if (data.startsWith('plat:')) {
        const key = data.slice('plat:'.length)
        const p = PLATFORMS[key]
        if (!p) return res.status(200).send('OK')
        await setScoutPlatform(cbUserId, key)
        await sendKeyboard(cbChatId,
          `${p.emoji} <b>${p.name}</b> selected.\n\n${p.desc}\n\n` +
          `Every niche search now runs the deep product-level check for ${p.name} — a lead only counts with ${NICHE_MATCH_MIN}+ matching products from the live catalog.\n\n` +
          `Tap Search to start (you'll pick a niche, a date window and a count next):`, [
          [{ text: `🔍 Search ${p.name} stores`, callback_data: 'run:/scout' }],
          [{ text: '🏬 Choose a different platform', callback_data: 'menu:onlinestores' }],
          [{ text: '🏠 Main menu', callback_data: 'menu:main' }]
        ])
        return res.status(200).send('OK')
      }

      if (data.startsWith('scout_')) {
        const key = data.replace('scout_', '')
        const search = SAVED_SEARCHES[key]
        if (!search) return res.status(200).send('OK')
        const platform = await getScoutPlatform(cbUserId)
        const query = buildPlatformQuery(search.query, platform)
        const platPrefix = (platform && platform !== 'shopify' && platform !== 'all' && PLATFORMS[platform]) ? `${PLATFORMS[platform].emoji} ${PLATFORMS[platform].name} · ` : ''
        const q = await getUserQueue(cbUserId)
        const dispLabel = scoutSearchLabel(search, platform)
        q.pendingSearch = { query, label: platPrefix + dispLabel, platform, nicheTerms: search.niche ? [NICHE_TERMS[search.niche]] : null }
        q.awaitingScoutMonth = true
        await saveUserQueue(cbUserId, q)
        await sendKeyboard(cbChatId, `${platPrefix}${dispLabel}" — which month and year should I pull from?\n\nPick a window — the search index only reaches back 30 days, so older months aren't searchable.`, monthPickerKeyboard())
        return res.status(200).send('OK')
      }

      if (data.startsWith('scoutmonth:')) {
        const month = data.slice('scoutmonth:'.length)
        const q = await getUserQueue(cbUserId)
        if (!q.pendingSearch || q.pendingSearch.isDirectList) {
          await send(cbChatId, 'That search expired — send /scout to start again.')
          return res.status(200).send('OK')
        }
        q.pendingSearch.month = month
        q.pendingSearch.dateRange = null
        q.customDate = null
        q.awaitingCustomDate = false
        q.awaitingScoutMonth = false
        q.awaitingLeadCount = true
        await saveUserQueue(cbUserId, q)
        const scope = ymLabel(month)
        await send(cbChatId, `✅ ${scope.charAt(0).toUpperCase() + scope.slice(1)} it is.\n\nHow many NEW leads? Reply with a number (max 300).`)
        return res.status(200).send('OK')
      }

      if (data.startsWith('scoutfresh:')) {
        const days = data.slice('scoutfresh:'.length)
        const q = await getUserQueue(cbUserId)
        if (!q.pendingSearch) {
          await send(cbChatId, 'That search expired — send /scout to start again.')
          return res.status(200).send('OK')
        }
        q.pendingSearch.freshDays = days === 'any' ? null : parseInt(days)
        q.awaitingFreshFilter = false
        q.awaitingLockedFilter = true
        await saveUserQueue(cbUserId, q)
        await sendKeyboard(cbChatId, `🔐 Include password-protected / "coming soon" stores?`, [
          [{ text: '✅ Yes, show them', callback_data: 'lockedyes' }],
          [{ text: '🚫 No, skip them', callback_data: 'lockedno' }]
        ])
        return res.status(200).send('OK')
      }

      // ── 🤖 AI Site Hunter buttons ──
      if (data === 'huntcheck') {
        const q = await getUserQueue(cbUserId)
        q.awaitingHuntUrl = true
        await saveUserQueue(cbUserId, q)
        await send(cbChatId,
          `🔬 Send me the URL of the site you want deep-checked (e.g. https://some-site.com).\n\n` +
          `I'll crawl every page top-to-bottom and write the full AI dossier: business breakdown, weaknesses, the likely prompt they used, a rebuild plan and a ready-to-send pitch DM.`)
        return res.status(200).send('OK')
      }

      if (data.startsWith('huntmode:')) {
        const mode = data.endsWith(':all') ? 'all' : 'business'
        await redis('SET', `hunt:mode:${cbUserId}`, mode, 'EX', 604800)
        await send(cbChatId, mode === 'business'
          ? `🏢 Business sites only — from now on developer portfolios, demos and side projects are skipped during hunts (each run tells you how many were skipped).`
          : `🌐 Show everything — developer/portfolio sites come back in the results, tagged 👨‍💻 so you can tell at a glance.`)
        return res.status(200).send('OK')
      }

      if (data.startsWith('huntcountry:')) {
        const code = data.slice('huntcountry:'.length).toLowerCase()
        if (code === 'any') await redis('SET', `hunt:country:${cbUserId}`, 'any', 'EX', 43200)
        else if (COUNTRY_LABELS[code.toUpperCase()]) await redis('SET', `hunt:country:${cbUserId}`, code.toLowerCase(), 'EX', 43200)
        const saved = await getHuntCountry(cbUserId)
        await send(cbChatId, saved === 'any'
          ? `🌍 Any country — hunts scan every country again.`
          : `🌍 Country filter set: ${COUNTRY_LABELS[saved.toUpperCase()]} (auto-expires after 12h) — future hunts only deliver sites that look ${COUNTRY_LABELS[saved.toUpperCase()].replace(/^\S+\s/, '')} (matched by domain ending, phone numbers and page content).`)
        return res.status(200).send('OK')
      }

      if (data.startsWith('huntage:')) {
        const srcKey = data.slice('huntage:'.length)
        if (!AI_HUNT_SOURCES[srcKey]) return res.status(200).send('OK')
        await sendKeyboard(cbChatId,
          `🗓 How old can the sites be?\n\nFresh sites pitch best — but when the newest ones are already on your received list, ♾ Any age makes me dig the whole archive for sites you've never received instead of giving up.`,
          huntAgeKeyboard(srcKey, await getHuntAge(cbUserId)))
        return res.status(200).send('OK')
      }

      if (data.startsWith('hageset:')) {
        const [, srcKey, val] = data.split(':')
        if (!AI_HUNT_SOURCES[srcKey] || !HUNT_AGES.includes(val)) return res.status(200).send('OK')
        await redis('SET', `hunt:age:${cbUserId}`, val, 'EX', 604800)
        await send(cbChatId, val === 'any'
          ? `♾ Any age — from now on hunts dig the whole archive for sites you've never received, newest first. That pool basically never runs dry.`
          : `🗓 Freshness set: ${ageLabel(val)} — hunts only deliver sites born in that window (by certificate/scan date).`)
        const huntTier = isOwner ? 'owner' : await tierOf(cbUserId)
        await sendKeyboard(cbChatId,
          `🤖 ${AI_HUNT_SOURCES[srcKey].label} — how many fresh AI-built sites?`,
          huntCountButtons(srcKey, huntTier, await getHuntMode(cbUserId), await getHuntCountry(cbUserId), val))
        return res.status(200).send('OK')
      }

      if (data === 'countryhint') {
        await send(cbChatId, `✍️ To target another country, just send:\n/country NG — or US, UK, IN, GH, KE, ZA, PH, DE, BR, CA, AU…\n\n/country any removes the filter.`)
        return res.status(200).send('OK')
      }

      if (data.startsWith('huntgo:')) {
        const [, srcKey, nStr] = data.split(':')
        const want = Math.min(Math.max(parseInt(nStr) || 10, 1), 50)
        return await startAiHunt(cbChatId, cbUserId, srcKey, want)
      }

      if (data === 'deepsearch:go') {
        const dq = await getUserQueue(cbUserId)
        if (!dq.deepQ || !Array.isArray(dq.deepQ.urls) || dq.deepIdx >= dq.deepQ.urls.length) {
          // No live deepQ — rebuild it straight from the hunt's results so
          // the button works mid-hunt too (before the hunt's final message).
          if (dq.aiHunt && Array.isArray(dq.aiHunt.results) && dq.aiHunt.results.length) {
            const already = new Set(dq.aiHunt.deepDone || [])
            const urls = huntGoodUrls(dq.aiHunt).urls.filter(u => !already.has(u))
            if (urls.length) {
              dq.deepQ = { urls, label: dq.aiHunt.label }
              dq.deepIdx = 0
              await saveUserQueue(cbUserId, dq)
            }
          }
        }
        if (!dq.deepQ || !Array.isArray(dq.deepQ.urls) || dq.deepIdx >= dq.deepQ.urls.length) {
          await send(cbChatId, `Nothing queued — run a hunt first, then tap the deep search button under the results.`)
          return res.status(200).send('OK')
        }
        return await runDeepSearchBatch(cbChatId, cbUserId, dq)
      }

      if (data === 'deepsearch:skip') {
        const dq = await getUserQueue(cbUserId)
        dq.deepQ = null
        dq.deepIdx = 0
        await saveUserQueue(cbUserId, dq)
        await send(cbChatId, `Skipped. Deep-check any single site anytime with /check <url>.`)
        return res.status(200).send('OK')
      }

      if (data.startsWith('huntrelax:')) {
        // One-tap filter loosening from a "dug to the bottom" message —
        // saves the new preference, then restarts the hunt with the same
        // requested count.
        const [, srcKey, what, wantStr] = data.split(':')
        if (!AI_HUNT_SOURCES[srcKey]) return res.status(200).send('OK')
        const want = Math.min(Math.max(parseInt(wantStr) || 10, 1), 50)
        if (what === 'dev') { await redis('SET', `hunt:mode:${cbUserId}`, 'all', 'EX', 604800); await send(cbChatId, `🌐 Developers included — restarting the hunt…`) }
        else if (what === 'country') { await redis('SET', `hunt:country:${cbUserId}`, 'any', 'EX', 43200); await send(cbChatId, `🌍 Any country — restarting the hunt…`) }
        else if (what === 'age') { await redis('SET', `hunt:age:${cbUserId}`, 'any', 'EX', 604800); await send(cbChatId, `♾ Any age — restarting with the full archive open…`) }
        return await startAiHunt(cbChatId, cbUserId, srcKey, want)
      }

      if (data.startsWith('hunt:')) {
        const srcKey = data.slice('hunt:'.length)
        if (!AI_HUNT_SOURCES[srcKey]) return res.status(200).send('OK')
        const huntTier = isOwner ? 'owner' : await tierOf(cbUserId)
        const huntMode = await getHuntMode(cbUserId)
        const huntCountry = await getHuntCountry(cbUserId)
        const huntAge = await getHuntAge(cbUserId)
        await sendKeyboard(cbChatId,
          `🤖 ${AI_HUNT_SOURCES[srcKey].label} — how many fresh AI-built sites?`,
          huntCountButtons(srcKey, huntTier, huntMode, huntCountry, huntAge))
        return res.status(200).send('OK')
      }

      return res.status(200).send('OK')
    } finally {
      await releaseLock(cbUserId)
    }
  }

  // ══════════════════════════════════════════════
  //  NORMAL MESSAGES
  // ══════════════════════════════════════════════

  const msg = body.message
  if (!msg) return res.status(200).send('OK')

  const chatId = msg.chat.id
  const userId = String(msg.from?.id || '')
  const text   = (msg.text || '').trim()
  const doc    = msg.document

  // Audit log — every command ever sent, who sent it, when.
  await redis('RPUSH', 'audit:commands', JSON.stringify({ ts: new Date().toISOString(), user: userId, text: text.slice(0, 100) }))
  await redis('LTRIM', 'audit:commands', 0, 499)

  // Access gate — owner gets everything; strangers get nothing unless PUBLIC_ACCESS=true,
  // and then only the safe commands in PUBLIC_CMDS. /access is the one exception: it's
  // the paid door in, so it always works even while the rest of the bot stays private.
  const isAccessCmd = /^\/access(@\w+)?$/.test(text)
  const isGiftCmd = /^\/gift(@\w+)?$/.test(text)
  // A non-command reply (pasting a company list, answering "what's the review cap?",
  // a wizard answer, a cookies.json upload...) must NOT hit the "type a command"
  // wall below — those flows only ever start after the real gate already passed,
  // so a reply to one of them is always legitimate, command or not.
  const midFlowQueue = (!isOwner && text && !text.startsWith('/')) ? await getUserQueue(userId) : null
  const midFlow = !!(midFlowQueue && (
    midFlowQueue.awaitingCompanyList || midFlowQueue.awaitingReviewCap ||
    midFlowQueue.awaitingMessages || midFlowQueue.awaitingCustomQuery ||
    midFlowQueue.awaitingLeadCount || midFlowQueue.awaitingLockedFilter ||
    midFlowQueue.awaitingScoutMonth || midFlowQueue.awaitingFreshFilter || midFlowQueue.awaitingScoutAgeGate ||
    midFlowQueue.awaitingCustomDate || midFlowQueue.awaitingSocialFilter ||
    midFlowQueue.awaitingScoutCountry ||
    midFlowQueue.awaitingHuntUrl || (midFlowQueue.deepQ && midFlowQueue.deepQ.started) ||
    midFlowQueue.wizard || midFlowQueue.answeringGift
  ))
  if (!isOwner && !isAccessCmd && !isGiftCmd && !midFlow && !doc) {
    // A granted user (paid pass / one-time credit / own cookies) always gets through,
    // whether or not PUBLIC_ACCESS is on — that toggle only governs whether a complete
    // stranger with no grant at all can browse the free preview.
    const baseCmd = text.split(/[\s@]/)[0].toLowerCase()
    // A brand-new stranger's very first /find or /findco still needs to reach
    // gateOwnerSession below — that's where the free trial actually gets granted,
    // so auto-trial has to work even while the rest of the bot stays private.
    const couldAutoTrial = AUTO_TRIAL && FREE_TIER_CMDS.includes(baseCmd)
    if (!PUBLIC_ACCESS && !hasAccess && !couldAutoTrial) {
      await send(chatId, 'Private bot.')
      return res.status(200).send('OK')
    }
    if (!text.startsWith('/')) {
      await send(chatId, 'Tap /start to open the menu 👇')
      return res.status(200).send('OK')
    }
    if (OWNER_SESSION_CMDS.includes(baseCmd)) {
      // Still the precise per-tier check — a one-time credit only ever covers /find or
      // /findco, never /scout, /fresh, etc., so this stays even for a hasAccess user.
      const whoName = [msg.from?.first_name, msg.from?.last_name, msg.from?.username ? '@' + msg.from.username : '']
        .filter(Boolean).join(' ')
      if (!(await gateOwnerSession(chatId, userId, baseCmd, whoName))) return res.status(200).send('OK')
    } else if (!PUBLIC_CMDS.includes(baseCmd) && !hasAccess) {
      // Not a free-tier command and this person has no grant at all -> locked.
      // A granted user reaches everything else here (campaigns, leads, mark, black,
      // others, audit...) — only the truly admin-only commands further down (grant,
      // revoke, accesslist, pricing) still check isOwner on their own and stay closed.
      await tgCall('sendMessage', { chat_id: chatId, text: '🔒 That feature needs access. Tap below to see how.',
        reply_markup: { inline_keyboard: [[B('🏠 Main menu', 'menu:main')]] } })
      return res.status(200).send('OK')
    }
  }

  // ── Owner typed a new payment contact / price (from 👥 Access requests) ──
  if (isOwner && text && !text.startsWith('/')) {
    const pq = await getUserQueue(userId)
    // Yield to any live user flow (scout count, /find review cap, wizard...):
    // a stale edit flag must never eat an answer meant for another prompt.
    const adminEditLive = !activeFlowFlags(pq) && (pq.awaitingPayContact || pq.awaitingPayPrice || pq.awaitingTrialSize)
    if (pq.awaitingPayContact && adminEditLive) {
      // Pull the first usable token out of whatever was pasted — a full URL,
      // an @handle, or a bare domain like paypal.me/you buried inside a
      // multi-line browser copy-paste (which surrounds the link with page
      // text and whitespace, and used to fail validation and get stuck).
      let v = text.trim()
      const urlM = v.match(/https?:\/\/[^\s<>"']+/i)
      const handleM = !urlM && v.match(/@[A-Za-z0-9_]{5,32}/)
      const domainM = !urlM && !handleM && v.match(/\b(?:[a-z0-9-]+\.)+[a-z]{2,}(?:\/[^\s<>"']*)?/i)
      if (urlM) v = urlM[0].slice(0, 120)
      else if (handleM) v = handleM[0]
      else if (domainM) v = 'https://' + domainM[0].replace(/[.,;:?!]+$/, '').slice(0, 120)
      else {
        await send(chatId, `You're mid-edit of the payment contact (from 👥 Access requests), and that doesn't look like a Telegram username or a link.\n\nSend e.g. @zammynn or https://paypal.me/you — or /cancel to drop the edit and get your bot back.`)
        return res.status(200).send('OK')
      }
      const saved = handleM && !v.startsWith('@') ? '@' + v : v
      await redis('SET', 'config:pay_contact', saved)
      PAY_CONTACT = saved
      PAYMENT_LINK = payUrlFrom(saved)
      pq.awaitingPayContact = false
      await saveUserQueue(userId, pq)
      await tgCall('sendMessage', {
        chat_id: chatId, parse_mode: 'HTML',
        text: `✅ Payment contact updated to <b>${saved.replace(/[<>&]/g, '')}</b>. New access requests will point here.`,
        reply_markup: { inline_keyboard: [[B('👥 Access requests', 'menu:accesslist')]] }
      })
      return res.status(200).send('OK')
    }
    if (pq.awaitingTrialSize && adminEditLive) {
      const n = parseInt(text.trim())
      if (!n || n < 1 || n > 20) {
        await send(chatId, 'Send a number from 1 to 20 — or /cancel.')
        return res.status(200).send('OK')
      }
      await redis('SET', 'config:trial_size', String(n))
      TRIAL_SIZE = n
      pq.awaitingTrialSize = false
      await saveUserQueue(userId, pq)
      await tgCall('sendMessage', {
        chat_id: chatId, parse_mode: 'HTML',
        text: `✅ Free trial updated to <b>${n} search${n === 1 ? '' : 'es'}</b> per new account.`,
        reply_markup: { inline_keyboard: [[B('👥 Access requests', 'menu:accesslist')]] }
      })
      return res.status(200).send('OK')
    }
    if (pq.awaitingPayPrice && adminEditLive) {
      const v = text.trim().slice(0, 20)
      if (!v) { await send(chatId, 'Send the price text, e.g. $1 — or /cancel.'); return res.status(200).send('OK') }
      await redis('SET', 'config:pay_price', v)
      ACCESS_PRICE = v
      pq.awaitingPayPrice = false
      await saveUserQueue(userId, pq)
      await tgCall('sendMessage', {
        chat_id: chatId, parse_mode: 'HTML',
        text: `✅ Price updated to <b>${v.replace(/[<>&]/g, '')}</b>.`,
        reply_markup: { inline_keyboard: [[B('👥 Access requests', 'menu:accesslist')]] }
      })
      return res.status(200).send('OK')
    }
  }

  // ── Owner: gift-creation wizard + /start text editing ──
  if (isOwner && text && !text.startsWith('/')) {
    const gq = await getUserQueue(userId)
    if (gq.awaitingStartText && !activeFlowFlags(gq)) {
      if (/^clear$/i.test(text.trim())) {
        await redis('DEL', 'config:start_text')
        START_TEXT = ''
        gq.awaitingStartText = false
        await saveUserQueue(userId, gq)
        await send(chatId, '✅ /start text reset to the default.')
        return res.status(200).send('OK')
      }
      const v = text.trim().slice(0, 900)
      await redis('SET', 'config:start_text', v)
      START_TEXT = v
      gq.awaitingStartText = false
      await saveUserQueue(userId, gq)
      await tgCall('sendMessage', { chat_id: chatId, parse_mode: 'HTML',
        text: `✅ /start message updated (${v.length} chars) — it now shows for everyone.`,
        reply_markup: { inline_keyboard: [[B('🛠 Admin', 'menu:admin')]] } })
      return res.status(200).send('OK')
    }
    if (gq.awaitingBroadcast && !activeFlowFlags(gq)) {
      if (!text.trim()) { await send(chatId, 'Send the message text to broadcast (or /cancel).'); return res.status(200).send('OK') }
      gq.awaitingBroadcast = false
      await saveUserQueue(userId, gq)
      await send(chatId, `📣 Broadcasting to all users — one moment...`)
      await broadcastMessage(chatId, text.trim())
      return res.status(200).send('OK')
    }
    if (gq.giftDraft) {
      const dft = gq.giftDraft
      const numOf = (t) => { const m = String(t).match(/\d+/) ; return m ? parseInt(m[0]) : NaN }
      if (dft.step === 'searches') {
        const n = numOf(text)
        if (!n || n < 1 || n > 100) { await send(chatId, 'Send a number 1–100 — how many searches does the gift include?'); return res.status(200).send('OK') }
        dft.searches = n; dft.step = 'cap'
        await saveUserQueue(userId, gq)
        await send(chatId, `🎁 ${n} searches.\n\nMax results per search? (free default is ${FREE_RESULT_CAP} — e.g. 25 gives bigger reports). Send a number 1–50.`)
        return res.status(200).send('OK')
      }
      if (dft.step === 'cap') {
        const n = numOf(text)
        if (!n || n < 1 || n > 50) { await send(chatId, 'Send a number 1–50 — max results per search.'); return res.status(200).send('OK') }
        dft.cap = n; dft.step = 'mode'
        await saveUserQueue(userId, gq)
        await tgCall('sendMessage', { chat_id: chatId, text: `✅ Up to ${n} results per search.\n\nWho gets it?`,
          reply_markup: { inline_keyboard: [
            [B('👥 Everyone (each claims once)', 'giftmode:everyone')],
            [B('⚡ First person to claim', 'giftmode:first')],
            [B('❓ Quiz — first correct answer wins', 'giftmode:quiz')]
          ] } })
        return res.status(200).send('OK')
      }
      if (dft.step === 'days') {
        const n = numOf(text)
        if (!n || n < 1 || n > 365) { await send(chatId, 'Send a number 1–365 — how many days does the pass last?'); return res.status(200).send('OK') }
        dft.days = n; dft.step = 'mode'
        await saveUserQueue(userId, gq)
        await tgCall('sendMessage', { chat_id: chatId, text: `⏳ ${n}-day pass.\n\nWho gets it?`,
          reply_markup: { inline_keyboard: [
            [B('👥 Everyone (each claims once)', 'giftmode:everyone')],
            [B('⚡ First person to claim', 'giftmode:first')],
            [B('❓ Quiz — first correct answer wins', 'giftmode:quiz')]
          ] } })
        return res.status(200).send('OK')
      }
      if (dft.step === 'maxclaims') {
        const t = text.trim()
        if (!/^\d+$/.test(t) || parseInt(t) > 10000) { await send(chatId, 'Send 0 for unlimited claims, or a max number (e.g. 10).'); return res.status(200).send('OK') }
        dft.maxClaims = parseInt(t); dft.step = 'message'
        await saveUserQueue(userId, gq)
        await send(chatId, `👥 ${dft.maxClaims === 0 ? 'Unlimited claims' : 'Up to ' + dft.maxClaims + ' claims'}.\n\nAttach a personal message for the winners? Send it now (it lands in their DMs), or reply "skip".`)
        return res.status(200).send('OK')
      }
      if (dft.step === 'question') {
        if (text.trim().length < 5) { await send(chatId, 'Send the quiz question (at least a few words).'); return res.status(200).send('OK') }
        dft.question = text.trim().slice(0, 300); dft.step = 'answer'
        await saveUserQueue(userId, gq)
        await send(chatId, `❓ "${dft.question}"\n\nNow send the CORRECT answer (case & punctuation don't matter).`)
        return res.status(200).send('OK')
      }
      if (dft.step === 'answer') {
        if (!text.trim()) { await send(chatId, 'Send the correct answer.'); return res.status(200).send('OK') }
        dft.answer = text.trim().slice(0, 200); dft.step = 'message'
        await saveUserQueue(userId, gq)
        await send(chatId, `✅ Answer saved.\n\nAttach a personal message for the winner? Send it now, or reply "skip".`)
        return res.status(200).send('OK')
      }
      if (dft.step === 'message') {
        if (!/^skip$/i.test(text.trim())) dft.message = text.trim().slice(0, 500)
        const gid = 'gift-' + Date.now().toString(36)
        const gift = {
          id: gid, kind: dft.kind, searches: dft.searches || 0,
          cap: dft.cap || FREE_RESULT_CAP, days: dft.days || 0,
          mode: dft.mode, maxClaims: dft.maxClaims || 0,
          question: dft.question || '', answer: dft.answer || '',
          message: dft.message || '', status: 'open', winners: [], attempts: {},
          created: Date.now()
        }
        await saveGift(gift)
        gq.giftDraft = null
        await saveUserQueue(userId, gq)
        const notice = await publishGiftToAll(gift)
        await tgCall('sendMessage', { chat_id: chatId, parse_mode: 'HTML',
          text: `✅ Gift <code>${gid}</code> is LIVE.\n\n🎁 ${giftPrizeText(gift)} · mode: ${gift.mode}${gift.message ? '\n💌 "' + gift.message.slice(0, 80) + '"' : ''}\n\n📨 Direct notification delivered to ${notice.delivered} user(s)${notice.failed ? `; ${notice.failed} failed (blocked bot or deleted chat)` : ''}. It also remains under 🎁 Gifts unless a user declines it.`,
          reply_markup: { inline_keyboard: [[B('🎁 Gift admin', 'menu:admingifts')]] } })
        return res.status(200).send('OK')
      }
    }
  }

  // ── Guided flow answers (typed city / niche) ──
  if (text) {
    const wq = await getUserQueue(userId)
    if (wq.wizard) {
      if (wq.wizard.cmd === 'fb') {
        if (text.startsWith('/')) {
          // a real command cancels the wizard and falls through to normal handling
          wq.wizard = null
          await saveUserQueue(userId, wq)
        } else
        if (wq.wizard.step === 'query') {
          wq.wizard.query = text.slice(0, 80)
          if (wq.wizard.ftype === 'posts') {
            // Posts search: no country/age steps — jump to the posted-when picker.
            await saveUserQueue(userId, wq)
            await sendKeyboard(chatId, `🕒 "posted when?" — keep only posts published in:`, [
              [{ text: '🕐 Today', callback_data: 'fbact:1' }],
              [{ text: '🕐 Last 3 days', callback_data: 'fbact:3' }],
              [{ text: '🕐 Last 7 days', callback_data: 'fbact:7' }],
              [{ text: '📅 Custom date range', callback_data: 'fbact:custom' }],
              [{ text: '♾ Any time', callback_data: 'fbact:0' }]
            ])
            return res.status(200).send('OK')
          }
          wq.wizard.step = 'country'
          await saveUserQueue(userId, wq)
          await send(chatId, `🌍 Country filter? Reply with a code like GB, US, NG — or "skip" for any country.`)
          return res.status(200).send('OK')
        } else if (wq.wizard.step === 'country') {
          const c = text.trim().toLowerCase()
          wq.wizard.country = (c && c !== 'skip' && /^[a-z]{2}$/.test(c)) ? c.toUpperCase() : ''
          wq.wizard.step = 'minage'
          await saveUserQueue(userId, wq)
          await send(chatId, `🎂 Minimum account age in years? Reply with a number (e.g. 3) — or "skip".`)
          return res.status(200).send('OK')
        } else if (wq.wizard.step === 'minage') {
          const n = parseInt(text)
          wq.wizard.min_age_years = (!isNaN(n) && n > 0) ? n : 0
          await saveUserQueue(userId, wq)
          await sendKeyboard(chatId, `🕒 Recent-activity filter — only keep profiles that posted within:`, [
            [{ text: '🟢 Last 7 days', callback_data: 'fbact:7' }],
            [{ text: '🟡 Last 30 days', callback_data: 'fbact:30' }],
            [{ text: '🟠 Last 90 days', callback_data: 'fbact:90' }],
            [{ text: '📅 Custom date range', callback_data: 'fbact:custom' }],
            [{ text: '♾ Any activity', callback_data: 'fbact:0' }]
          ])
          return res.status(200).send('OK')
        } else if (wq.wizard.step === 'fbfrom') {
          const t = text.trim()
          if (!/^\d{4}-\d{2}-\d{2}$/.test(t) && !/^skip$/i.test(t)) {
            await send(chatId, `Send the start date as YYYY-MM-DD (e.g. 2026-10-01) — or "skip" for no start limit.`)
            return res.status(200).send('OK')
          }
          wq.wizard.active_from = /^skip$/i.test(t) ? '' : t
          wq.wizard.step = 'fbuntil'
          await saveUserQueue(userId, wq)
          await send(chatId, `📅 Start date saved${wq.wizard.active_from ? ': ' + wq.wizard.active_from : ' — no start limit'}.\n\nNow the END date — the profile's most recent post must be on or before it. Send YYYY-MM-DD (e.g. 2026-11-25) — or "skip" for no end limit.`)
          return res.status(200).send('OK')
        } else if (wq.wizard.step === 'fbuntil') {
          const t = text.trim()
          if (!/^\d{4}-\d{2}-\d{2}$/.test(t) && !/^skip$/i.test(t)) {
            await send(chatId, `Send the end date as YYYY-MM-DD — or "skip" for no end limit.`)
            return res.status(200).send('OK')
          }
          const endDate = /^skip$/i.test(t) ? '' : t
          if (endDate && wq.wizard.active_from && endDate < wq.wizard.active_from) {
            await send(chatId, `⚠️ The end date can't be before the start date (${wq.wizard.active_from}). Send the end date again — YYYY-MM-DD — or "skip".`)
            return res.status(200).send('OK')
          }
          wq.wizard.active_until = endDate
          wq.wizard.step = 'count'
          await saveUserQueue(userId, wq)
          const rangeTxt = (wq.wizard.active_from || wq.wizard.active_until)
            ? `📅 Activity range: ${wq.wizard.active_from || '…any time'} → ${wq.wizard.active_until || '…today'}. `
            : ''
          await sendKeyboard(chatId, `${rangeTxt}How many profiles should I visit (max 40)?`, [
            [{ text: '10', callback_data: 'fbcount:10' }, { text: '20', callback_data: 'fbcount:20' }, { text: '40', callback_data: 'fbcount:40' }]
          ])
          return res.status(200).send('OK')
        }
      }
      if (text.startsWith('/')) {
        wq.wizard = null
        await saveUserQueue(userId, wq)
      } else {
        const nicheButtons = [
          [B('🍽️ Restaurant', 'wiz:niche:restaurant'), B('💇 Salon', 'wiz:niche:salon')],
          [B('🏋️ Gym', 'wiz:niche:gym'), B('🔧 Auto repair', 'wiz:niche:auto_repair')],
          [B('🏠 Real estate', 'wiz:niche:real_estate'), B('🚚 Food truck', 'wiz:niche:food_truck')],
          [B('✏️ Something else', 'wiz:niche:other')]
        ]
        if (wq.wizard.step === 'city') {
          wq.wizard.city = text.slice(0, 60).replace(/[\n\r]+/g, ' ').trim()
          wq.wizard.step = 'niche'
          await saveUserQueue(userId, wq)
          await tgCall('sendMessage', { chat_id: chatId, parse_mode: 'HTML',
            text: `<b>🗺️ Step 2 of 3 — What kind of business?</b>\n\nIn <i>${wq.wizard.city.replace(/[<>&]/g, '')}</i>. Pick one:`,
            reply_markup: { inline_keyboard: nicheButtons } })
        } else if (wq.wizard.step === 'niche_text') {
          wq.wizard.niche = text.trim().split(/\s+/)[0].toLowerCase().replace(/[^a-z0-9_]/g, '').slice(0, 30)
          if (!wq.wizard.niche) {
            await send(chatId, 'Please type one plain word, like: dentist')
          } else {
            wq.wizard.step = 'count'
            await saveUserQueue(userId, wq)
            await tgCall('sendMessage', { chat_id: chatId, parse_mode: 'HTML',
              text: `<b>🗺️ Step 3 of 3 — How many?</b>\n\n${wq.wizard.niche} in ${wq.wizard.city.replace(/[<>&]/g, '')}`,
              reply_markup: { inline_keyboard: countButtons(actorTier) } })
          }
        } else {
          await send(chatId, 'Please tap one of the buttons above — or /cancel to stop.')
        }
        return res.status(200).send('OK')
      }
    }
  }

  // ── /start, /menu, /help ──
  if (/^\/(start|menu)(@\w+)?(\s|$)/.test(text)) {
    if (isOwner) {
      await registerCommands(chatId)     // makes "/" show the command list + Menu button
      // Opening the menu also abandons any half-finished admin edit — otherwise
      // a forgotten edit flag keeps eating every plain message sent afterwards.
      const q0 = await getUserQueue(userId)
      let dirty = false
      for (const f of ['awaitingPayContact', 'awaitingPayPrice', 'awaitingTrialSize', 'awaitingStartText', 'awaitingBroadcast']) {
        if (q0[f]) { q0[f] = false; dirty = true }
      }
      if (q0.giftDraft) { q0.giftDraft = null; dirty = true }
      if (dirty) {
        await saveUserQueue(userId, q0)
        await send(chatId, '🧹 Discarded the unfinished admin edit you had open — the bot is no longer waiting for it.')
      }
    }
    if (/^\/start/.test(text)) await redis('INCR', 'stats:starts')
    await showScreen(chatId, null, 'main', isOwner, hasAccess)
    return res.status(200).send('OK')
  }
  if (/^\/help(@\w+)?$/.test(text)) {
    await showScreen(chatId, null, 'help', isOwner, hasAccess)
    return res.status(200).send('OK')
  }

  // ── /find <city> <niche> [count] [sample] [rescan] ──
  if (/^\/find(@\w+)?(\s|$)/.test(text)) {
    let parts = text.split(' ').slice(1)
    if (parts.length < 2) {
      await send(chatId, 'Usage: /find <city> <niche> [count] [sample] [rescan]\nExample: /find Austin restaurant 20\nExample: /find Austin restaurant 20 sample\nExample: /find Austin restaurant 20 rescan\nExample: /find banana island lagos nigeria restaurants 30\n\nNiches: restaurant, food_truck, salon, gym, auto_repair, real_estate\n\n"sample" = capped, contact-info-masked run (10-20 leads) suitable to hand to a prospective buyer.\n"rescan" = also include businesses you\'ve already scraped before (normally skipped so every run is fresh).')
      return res.status(200).send('OK')
    }
    let sampleMode = false
    let includeSeen = false
    while (parts.length && ['sample', 'rescan'].includes(parts[parts.length - 1].toLowerCase())) {
      const flag = parts.pop().toLowerCase()
      if (flag === 'sample') sampleMode = true
      if (flag === 'rescan') includeSeen = true
    }
    if (parts.length < 2) {
      await send(chatId, 'Usage: /find <city> <niche> [count] [sample] [rescan]')
      return res.status(200).send('OK')
    }
    let count = 20
    let nicheIndex = parts.length - 1
    const lastNum = parseInt(parts[parts.length - 1])
    if (!isNaN(lastNum) && lastNum > 0) {
      count = Math.min(lastNum, 50)
      nicheIndex = parts.length - 2
    }
    if (nicheIndex < 1) {
      await send(chatId, 'Usage: /find <city> <niche> [count] [sample] [rescan]\nExample: /find Austin restaurant 20\nExample: /find banana island lagos nigeria restaurants 30')
      return res.status(200).send('OK')
    }
    const niche = parts[nicheIndex]
    const city = parts.slice(0, nicheIndex).join(' ')

    const q = await getUserQueue(userId)
    q.pendingFindJob = { city, niche, count, sampleMode, includeSeen }
    q.awaitingReviewCap = true
    await saveUserQueue(userId, q)

    const flagsTxt = [sampleMode ? 'SAMPLE mode' : null, includeSeen ? 'including previously-seen' : null].filter(Boolean).join(', ')
    await send(chatId,
      `📍 ${niche} in ${city} (max ${count} results${flagsTxt ? ', ' + flagsTxt : ''})\n\n` +
      `What's the max review count you want to target?\n` +
      `I'll skip any business with MORE reviews than this — lower numbers ` +
      `bias toward newer/smaller businesses, higher numbers include more ` +
      `established ones too.\n\n` +
      `Reply with a number (e.g. 200), or "skip" for no limit.`
    )
    return res.status(200).send('OK')
  }

  // ── /fresh [age_days] [count] — turn ON fresh-store monitoring ──
  // No job is posted. It sets a config in Redis; every daemon run with an
  // empty queue runs one "tick": one crt.sh letter-slice + a batch of
  // age-checks. Full alphabet covered in about a day, all deduped, all
  // spread across cron runs so no single run looks like a burst to crt.sh.
  if (text.startsWith('/fresh')) {
    const nums = text.split(' ').slice(1).map(p => parseInt(p)).filter(n => !isNaN(n) && n > 0)
    const maxAge = Math.min(nums[0] || 30, 90)
    const count  = Math.min(nums[1] || 15, 30)
    await redis('SET', 'fresh:config', JSON.stringify({ chat_id: String(chatId), max_age_days: maxAge, count }), 'EX', 14 * 86400)
    const dispatched = await triggerGithubWorkflow()
    await send(chatId,
      `🌱 Fresh-store monitoring ON for 14 days: crt.sh stores ≤ ${maxAge}d old, up to ${count} reported per tick.\n` +
      (dispatched ? 'First tick starting within a minute or two. ' : 'Ticks run on the cron schedule. ') +
      `A full crt.sh sweep refreshes the candidate pool roughly once every 20 hours; every run in between just age-checks a batch from that pool. Results arrive after each tick.\n\n` +
      `Send /freshoff anytime to stop.`)
    return res.status(200).send('OK')
  }

  if (/^\/cancel(@\w+)?$/.test(text)) {
    const q = await getUserQueue(userId)
    q.awaitingMessages = false; q.awaitingReviewCap = false; q.awaitingCompanyList = false
    q.awaitingCustomQuery = false; q.awaitingLeadCount = false; q.awaitingLockedFilter = false; q.awaitingScoutMonth = false; q.awaitingFreshFilter = false; q.awaitingScoutAgeGate = false
    q.awaitingCustomDate = false; q.awaitingSocialFilter = false; q.awaitingScoutCountry = false; q.customDate = null; q.pendingSearch = null
    q.awaitingHuntUrl = false; q.aiHunt = null
    q.awaitingPayContact = false; q.awaitingPayPrice = false; q.awaitingTrialSize = false
    q.answeringGift = null; q.giftDraft = null; q.awaitingStartText = false; q.awaitingBroadcast = false
    q.pendingFindJob = null; q.pending = []; q.results = []; q.messages = []; q.wizard = null
    await saveUserQueue(userId, q)
    await redis('DEL', `wake:runs:${userId}`)   // /cancel also stops the auto-continue loop
    await redis('DEL', `inflight:${userId}`)    // free the job slot too (this is what the fix doc already promised)
    // Purge the user's jobs from BOTH queues - the PC-only FB queue
    // (jobs:find:fb) used to keep stale Facebook jobs alive forever, which is
    // one of the ways the "queued for your PC" message kept coming back.
    try {
      let removedTotal = 0
      for (const qKey of ['jobs:find', 'jobs:find:fb']) {
        const { result: allJobs } = await redis('LRANGE', qKey, 0, -1)
        const mine = (allJobs || []).filter(j => { try { return String(JSON.parse(j).user_id || '') === String(userId) } catch { return false } })
        if (mine.length) {
          const mineSet = new Set(mine)
          const rest = (allJobs || []).filter(j => !mineSet.has(j))
          await redis('DEL', qKey)
          if (rest.length) await redis('RPUSH', qKey, ...rest)
          removedTotal += mine.length
        }
      }
      if (removedTotal) {
        await send(chatId, `🗑 Also removed ${removedTotal} of your queued job(s) from the shared queue.`)
      }
    } catch {}
    await unwatchUser(userId)
    await send(chatId, '🧹 Cleared. The bot is no longer waiting for anything — old scout results and pending batches were dropped. Auto-continue stopped too.')
    return res.status(200).send('OK')
  }

  if (text === '/freshoff') {
    await redis('DEL', 'fresh:config')
    await send(chatId, '🛑 Fresh-store monitoring stopped.')
    return res.status(200).send('OK')
  }
  // ── /findco — company web discovery via authenticated Google ──
  // Two ways to use:
  //   /findco https://example.com/list.txt   (list hosted online)
  //   /findco                                 then paste the list as your
  //                                            next message (multi-line OK —
  //                                            even raw /newuk output works)
  if (/^\/findco(@\w+)?(\s|$)/.test(text)) {
    const url = text.split(' ')[1]
    if (url && url.startsWith('http')) {
      await send(chatId, `📥 Fetching company list...`)
      try {
        const controller = new AbortController()
        const t = setTimeout(() => controller.abort(), 8000)
        const r = await fetch(url, { signal: controller.signal, headers: { 'User-Agent': 'Mozilla/5.0' } })
        clearTimeout(t)
        if (!r.ok) { await send(chatId, `Fetch failed (HTTP ${r.status}).`); return res.status(200).send('OK') }
        const companies = parseCompanyLines(await r.text())
        if (!companies.length) { await send(chatId, `No parseable companies found.`); return res.status(200).send('OK') }
        return await postDiscoveryJob(chatId, userId, companies)
      } catch (e) { await send(chatId, `Couldn't fetch that URL.`); return res.status(200).send('OK') }
    }
    // Same-message paste: "/findco <blob>" — parse the rest of THIS message
    const inline = text.replace(/^\/findco(@\w+)?\s*/, '')
    if (inline.trim().length > 0) {
      const companies = parseCompanyLines(inline)
      if (!companies.length) {
        await send(chatId, `Couldn't parse any companies from that. Send /findco alone, then paste the list as your next message.`)
        return res.status(200).send('OK')
      }
      return await postDiscoveryJob(chatId, userId, companies)
    }
    // No URL, no paste — arm the paste-catcher and wait for their list
    const q = await getUserQueue(userId)
    q.awaitingReviewCap = false
    q.pendingFindJob = null
    q.awaitingMessages = false
    q.awaitingCompanyList = true
    await saveUserQueue(userId, q)
    await send(chatId,
      `📋 Paste your company list as your next message — one per line.\n\n` +
      `Formats that work:\n` +
      `  Acme Ltd, London\n` +
      `  WidgetCo | Manchester\n` +
      `  SoloCompany\n\n` +
      `You can even paste /newuk output straight in — the extra lines ` +
      `(dates, links, addresses) are ignored automatically.`)
    return res.status(200).send('OK')
  }

  // ── /newuk [days] [count] [website|nowebsite] — newly incorporated UK companies ──
  // Official free Companies House API, no daemon needed — runs straight from Vercel.
  // v8 fixes:
  //   • default count is now 100 (was 20 → looked like "10 leads only" once the
  //     free cap sliced it; owner runs are never capped)
  //   • STRICT date-range match: every returned company is re-checked client-side
  //     against [from .. to] — Companies House sometimes leaks out-of-range rows
  //   • 🌐 website / 🕸 no-website mode: every company gets a live website hunt
  //     (name-based domain guesses, real HTTP checks); with-website hits get the
  //     full verification dossier (builder, email, socials, speed, age)
  if (text.startsWith('/newuk')) {
    if (!COMPANIES_HOUSE_API_KEY) {
      await send(chatId,
        `🇬🇧 Companies House isn't set up yet.\n\n` +
        `It's free — register at developer.company-information.service.gov.uk, ` +
        `create an application, then "Create new key" (REST API key type). ` +
        `Add it to Vercel as COMPANIES_HOUSE_API_KEY, then redeploy.`)
      return res.status(200).send('OK')
    }
    const parts = text.split(/\s+/).slice(1)
    // Website filter flag: "website"/"web" → must have a site; "nowebsite"/"noweb" → must NOT have one
    let webMode = 'all'
    const flagIdx = parts.findIndex(p => /^(website|withwebsite|with_website|web|nowebsite|no_website|noweb|nosite|nosites)$/i.test(p))
    if (flagIdx >= 0) {
      webMode = /^no/i.test(parts[flagIdx]) ? 'no' : 'yes'
      parts.splice(flagIdx, 1)
    }
    const days = Math.min(Math.max(parseInt(parts[0]) || 1, 1), 30)
    const requestedCount = Math.min(Math.max(parseInt(parts[1]) || 100, 1), 100)
    // /newuk is always free to run (free government API, costs the owner nothing) and
    // never spends a search credit — but the RESULT SIZE still follows the same free-vs-
    // paid shape as everything else, so a free account can't pull the full 100 at once.
    const newukTier = isOwner ? 'owner' : await tierOf(userId)
    const newukCap = (newukTier === 'paid' || newukTier === 'owner' || newukTier === 'byoc')
      ? null : (newukTier === 'onetime' ? FREE_RESULT_CAP : DAILY_RESULT_CAP)
    const count = newukCap ? Math.min(requestedCount, newukCap) : requestedCount
    if (newukCap && requestedCount > count) {
      await send(chatId, `🎟️ You're on the free tier — capped at ${newukCap} at a time, so showing ${count} of the ${requestedCount} you asked for. Get a pass (/access) for the full list.`)
    }

    const today = new Date()
    const fromDate = new Date(today)
    fromDate.setDate(fromDate.getDate() - days)
    const fmt = d => d.toISOString().slice(0, 10)
    const fromIso = fmt(fromDate)
    const toIso = fmt(today)

    await send(chatId, `🇬🇧 Pulling UK companies incorporated ${fromIso} → ${toIso}${webMode === 'yes' ? ' · 🌐 with-website mode' : webMode === 'no' ? ' · 🕸 no-website mode' : ''}...`)
    const data = await fetchNewUKCompanies(fromIso, toIso, Math.min(count * 3, 200))
    if (!data) {
      await send(chatId, `Companies House request failed — check the API key is valid in Vercel, or try again shortly.`)
      return res.status(200).send('OK')
    }

    const allItems = (data.items || []).slice(0, Math.min(count * 3, 200))
    if (!allItems.length) {
      await send(chatId, `No UK companies found for that window (${data.hits || 0} total hits before capping).`)
      return res.status(200).send('OK')
    }

    // v8 STRICT date-range enforcement — the register sometimes returns
    // companies incorporated OUTSIDE the requested window; drop them here so
    // results always match the dates you asked for.
    const items = allItems.filter(it => {
      const d = it.date_of_creation
      return typeof d === 'string' && d.length >= 10 && d >= fromIso && d <= toIso
    })
    const droppedDates = allItems.length - items.length
    if (!items.length) {
      await send(chatId, `All ${allItems.length} rows came back outside ${fromIso} → ${toIso} (register lag) — nothing strictly in your date range yet. Try again later today.`)
      return res.status(200).send('OK')
    }

    // Dedup against previously-sent companies, same "seen" hash the /scout flow uses
    const ukScope = isOwner ? '' : `${userId}:`   // public users get their own 'already seen' list
    const dedupeKeys = items.map(it => `ukco:${ukScope}${it.company_number}`)
    const seenMap = await getSeenBatch(dedupeKeys)
    let fresh = items.filter((it, i) => !seenMap[dedupeKeys[i]])
    if (fresh.length) {
      await markSeenBatch(fresh.map(it => [`ukco:${ukScope}${it.company_number}`, { sentAt: new Date().toISOString() }]))
    }

    if (!fresh.length) {
      await send(chatId, `✓ ${items.length} in range — all already sent to you before. Nothing new.`)
      return res.status(200).send('OK')
    }

    // ── 🌐/🕸 Website hunt + verification (v8) ──
    // Domain guesses from the company name, then REAL fetches. A guess counts
    // as a live site when it answers 200 (or is bot-blocked but alive: 401/403/429).
    // In with-website mode every hit then gets the full storefront dossier.
    let siteResults = null
    if (webMode !== 'all' && fresh.length) {
      const webCap = Math.min(fresh.length, 24)
      await send(chatId, webMode === 'yes'
        ? `🌐 Website hunt on ${webCap} brand-new companies (domain guesses + live fetches) — hits get the full verification. A minute or two...`
        : `🕸 No-website mode: hunting each company's site so I can drop anyone who already has one. A minute or two...`)
      const checkCompanySite = async (it) => {
        const slug = String(it.company_name || '')
          .toLowerCase()
          .replace(/\b(ltd|limited|llp|plc|llc|inc|company|co|uk|the)\b/g, ' ')
          .replace(/&/g, 'and').replace(/[^a-z0-9]+/g, '')
          .slice(0, 28)
        if (!slug || slug.length < 3) return { it, url: '', status: 'none' }
        const guesses = [`https://${slug}.co.uk`, `https://${slug}.com`, `https://${slug}.uk`]
        for (const g of guesses) {
          const fr = await blockAwareFetch(g, { timeout: 4000 })
          if (fr.ok) return { it, url: g, status: 'live', html: fr.html }
          if (fr.blocked && [401, 403, 429, 503].includes(fr.status)) return { it, url: g, status: 'live-blocked' }
          if (fr.status === 200) return { it, url: g, status: 'live' }
        }
        return { it, url: '', status: 'none' }
      }
      siteResults = []
      const webList = fresh.slice(0, webCap)
      for (let i = 0; i < webList.length; i += 8) {
        siteResults.push(...await Promise.all(webList.slice(i, i + 8).map(checkCompanySite)))
      }
      const withSite = siteResults.filter(s => s.status !== 'none')
      const withoutSite = siteResults.filter(s => s.status === 'none')
      await send(chatId, webMode === 'yes'
        ? `🌐 Site hunt done: ${withSite.length}/${siteResults.length} companies have a live website${webCap < fresh.length ? ` (checked the newest ${webCap} of ${fresh.length})` : ''}.`
        : `🕸 Done: ${withoutSite.length}/${siteResults.length} companies have NO website found${webCap < fresh.length ? ` (checked the newest ${webCap} of ${fresh.length})` : ''}.`)
      fresh = (webMode === 'yes' ? withSite : withoutSite).map(s => s.it)
      if (!fresh.length) {
        await send(chatId, webMode === 'yes'
          ? `No website found for any of the newest ${webCap} companies in this window — try a wider date range, or run /newuk without the website filter.`
          : `Every checked company already has a website — that's a great sign the market moves fast. Run /newuk 1 100 (plain mode) for the full list.`)
        return res.status(200).send('OK')
      }
    }

    // ── Build the report ──
    const reportCap = Math.min(fresh.length, count)
    const listed = fresh.slice(0, reportCap)
    let reply = `🇬🇧 ${fresh.length} new UK compan${fresh.length === 1 ? 'y' : 'ies'}${webMode === 'yes' ? ' with a live website' : webMode === 'no' ? ' without a website' : ''}` +
      ` (${items.length} strictly in range${droppedDates ? `, ${droppedDates} out-of-range rows dropped` : ''}, ${data.hits || 0} total hits):` +
      (webMode === 'yes' ? `\n🌐 Every site below is LIVE-VERIFIED (real fetch, not a guess on paper).` : '')
    const dossierList = []
    for (let i = 0; i < listed.length; i++) {
      const it = listed[i]
      const addr = it.registered_office_address || {}
      const addrLine = [addr.address_line_1, addr.locality, addr.postal_code].filter(Boolean).join(', ')
      const siteLine = siteResults ? (() => {
        const s = siteResults.find(x => x.it === it || x.it.company_number === it.company_number)
        return s && s.url ? `\n    🌐 ${s.url}${s.status === 'live-blocked' ? ' (alive, bot-protected)' : ''}` : ''
      })() : ''
      reply += `\n\n${i + 1}. ${it.company_name}` +
        `\n    📅 Incorporated: ${it.date_of_creation}` +
        `\n    🏢 ${it.company_type || 'unknown type'}` +
        (addrLine ? `\n    📍 ${addrLine}` : '') +
        siteLine +
        `\n    🔗 https://find-and-update.company-information.service.gov.uk/company/${it.company_number}`
      if (siteResults) {
        const s = siteResults.find(x => x.it === it || x.it.company_number === it.company_number)
        if (s && s.url) dossierList.push({ num: i + 1, name: it.company_name, url: s.url, inc: it.date_of_creation })
      }
    }
    if (fresh.length > reportCap) reply += `\n\n(+${fresh.length - reportCap} more in range — run again with a bigger count to see them.)`
    await send(chatId, reply)

    // ── HIGH-STRENGTH verification for brand-new companies WITH a website ──
    // The strongest check in the bot: full storefront dossier on each site.
    if (webMode === 'yes' && dossierList.length) {
      await send(chatId, `🔬 High-strength verification: running the full storefront dossier (builder, email, socials, speed, age) on ${Math.min(dossierList.length, 10)} live site${dossierList.length === 1 ? '' : 's'}...`)
      const toVerify = dossierList.slice(0, 10)
      const dossiers = await Promise.all(toVerify.map(v => checkOneStore(v.url)))
      for (let i = 0; i < toVerify.length; i++) {
        const v = toVerify[i]
        const d = dossiers[i]
        if (d.status !== 'OK') continue
        const socialsList = Object.entries(d.socials || {}).map(([k, link]) => `${k}: ${link}`).join(' · ')
        const ageTxt = typeof d.ageDays === 'number' ? `${d.ageDays}d` : 'unknown'
        const loadTxt = typeof d.loadSeconds === 'number' ? `${d.loadSeconds.toFixed(1)}s` : '—'
        await send(chatId,
          `✅ VERIFIED #${v.num} — ${v.name}\n` +
          `    🌐 ${v.url}\n` +
          `    🏗 builder: ${d.store_type || 'unknown'}${d.isPasswordProtected ? ' · 🔒 password page (pre-launch!)' : ''}\n` +
          `    📧 ${d.email}${d.email_is_generic ? ' (generic)' : ''}\n` +
          `    💬 ${socialsList || 'no socials found'}\n` +
          `    ⚡ load: ${loadTxt} · 🎂 site age: ${ageTxt}\n` +
          `    📊 score: ${d.score}${d.score >= 70 ? ' 🔥' : ''}${d.scoreReasons?.length ? ` (${d.scoreReasons.join(', ')})` : ''}\n` +
          `    📅 company incorporated: ${v.inc}`)
      }
    }

    await tgCall('sendMessage', { chat_id: chatId, text: 'Next step 👇  Copy the list above, then tap Find Contacts and paste it.',
      reply_markup: { inline_keyboard: [[isOwner ? B('🕵️ Find Contacts', 'menu:findco') : B('🔒 Find Contacts', 'locked')], [B('🏠 Main menu', 'menu:main')]] } })
    return res.status(200).send('OK')
  }

  // ── /gift — users: open gift box · owner: gift admin ──
  if (/^\/gift(@\w+)?$/.test(text)) {
    const s = isOwner ? await buildGiftAdminScreen() : await buildGiftsScreen(userId)
    await tgCall('sendMessage', { chat_id: chatId, text: s.text, parse_mode: 'HTML',
      reply_markup: { inline_keyboard: s.kb }, disable_web_page_preview: true })
    return res.status(200).send('OK')
  }

  // ── /admin — owner-only control panel ──
  if (/^\/admin(@\w+)?$/.test(text)) {
    if (!isOwner) { await send(chatId, 'Owner only.'); return res.status(200).send('OK') }
    const s = await buildAdminScreen()
    await tgCall('sendMessage', { chat_id: chatId, text: s.text, parse_mode: 'HTML',
      reply_markup: { inline_keyboard: s.kb }, disable_web_page_preview: true })
    return res.status(200).send('OK')
  }

  // ── /access — anyone: check own access status / buy / upload cookies ──
  if (/^\/access(@\w+)?$/.test(text)) {
    await sendAccessScreen(chatId, userId)
    return res.status(200).send('OK')
  }

  // ── /grant <userId> [days] — owner only: activate a paid pass ──
  if (text.startsWith('/grant')) {
    if (!isOwner) { await send(chatId, 'Owner only.'); return res.status(200).send('OK') }
    const parts = text.split(' ').slice(1)
    const target = parts[0] || ''
    const days = Math.min(Math.max(parseInt(parts[1]) || PASS_DAYS, 1), 365)
    if (!/^\d+$/.test(target)) {
      await send(chatId, `Usage: /grant <telegram user id> [days]\ne.g. /grant 123456789 30`)
      return res.status(200).send('OK')
    }
    const match = (await listPendingRequests()).find(p => p.id === target)
    await grantPass(target, days, match?.who || '')
    await tgCall('sendMessage', { chat_id: target, text: `✅ Access granted: ${days} days. Send /access anytime to check your status.` })
    await send(chatId, `✓ ${target} now has ${days} days of access.`)
    return res.status(200).send('OK')
  }

  // ── /revoke <id> — owner only: cut someone off right now, pass or one-time ──
  if (text.startsWith('/revoke')) {
    if (!isOwner) { await send(chatId, 'Owner only.'); return res.status(200).send('OK') }
    const target = text.split(' ')[1] || ''
    if (!/^\d+$/.test(target)) {
      await send(chatId, `Usage: /revoke <telegram user id>`)
      return res.status(200).send('OK')
    }
    await redis('DEL', `pass:${target}`)
    await redis('SREM', 'access:granted:ids', target)
    await redis('SET', `onetime:${target}`, '0')
    await redis('SREM', 'access:onetime:ids', target)
    await redis('SET', `trial:used:${target}`, '1')  // a revoke is a full block — no auto-trial fallback in
    await tgCall('sendMessage', { chat_id: target, text: 'Your access was revoked by the bot owner.' })
    await send(chatId, `✓ ${target}'s access has been revoked (pass + one-time credit cleared, free-trial blocked too).`)
    return res.status(200).send('OK')
  }

  // ── /grant1 <id> [count] — owner only: N one-time search credits (default 1) ──
  if (text.startsWith('/grant1')) {
    if (!isOwner) { await send(chatId, 'Owner only.'); return res.status(200).send('OK') }
    const parts = text.split(' ').slice(1)
    const target = parts[0] || ''
    const count = Math.min(Math.max(parseInt(parts[1]) || 1, 1), 50)
    if (!/^\d+$/.test(target)) {
      await send(chatId, `Usage: /grant1 <telegram user id> [count]\ne.g. /grant1 123456789  or  /grant1 123456789 3`)
      return res.status(200).send('OK')
    }
    const match = (await listPendingRequests()).find(p => p.id === target)
    const total = await grantOneTime(target, count, match?.who || '')
    await tgCall('sendMessage', { chat_id: target, text: `✅ You've been granted ${count} search${count === 1 ? '' : 'es'}. Send /find or /findco whenever you're ready. Send /access anytime to check your status.` })
    await send(chatId, `✓ ${target} now has ${total} one-time search${total === 1 ? '' : 'es'} available.`)
    return res.status(200).send('OK')
  }

  // ── /accesslist — owner only: pending requests + active passes, one place ──
  if (/^\/accesslist(@\w+)?$/.test(text)) {
    if (!isOwner) { await send(chatId, 'Owner only.'); return res.status(200).send('OK') }
    const s = await buildAccessListScreen()
    await tgCall('sendMessage', { chat_id: chatId, text: s.text, parse_mode: 'HTML', reply_markup: { inline_keyboard: s.kb }, disable_web_page_preview: true })
    return res.status(200).send('OK')
  }

  // ── /campaigns ──
  if (text === '/campaigns') {
    const { result: names } = await redis('SMEMBERS', 'campaigns:all')
    if (!names || !names.length) {
      await send(chatId, `No campaigns yet — they're created automatically the first time you run /find.`)
      return res.status(200).send('OK')
    }
    const lines = []
    for (const name of names) {
      const { result: count } = await redis('SCARD', `campaign:${name}:leads`)
      lines.push(`• ${name} — ${count || 0} lead(s)`)
    }
    await send(chatId, `📋 Campaigns:\n\n` + lines.join('\n'))
    return res.status(200).send('OK')
  }

  // ── /leads <status> ──
  if (text.startsWith('/leads')) {
    const status = text.split(' ')[1]
    if (!status || !LEAD_STATUSES.includes(status)) {
      await send(chatId, `Usage: /leads <status>\nStatuses: ${LEAD_STATUSES.join(', ')}`)
      return res.status(200).send('OK')
    }
    const { result: ids } = await redis('SMEMBERS', `status:${status}`)
    if (!ids || !ids.length) {
      await send(chatId, `No leads with status "${status}" yet.`)
      return res.status(200).send('OK')
    }
    const shown = ids.slice(0, 25)
    const { result: recordsRaw } = await redis('HMGET', 'leads:status', ...shown)
    const lines = shown.map((id, i) => {
      try {
        const r = JSON.parse(recordsRaw[i])
        return `${i + 1}. ${r.name} — ${r.phone || 'no phone'} — ${r.email || 'no email'} (score ${r.score}, ${r.campaign})`
      } catch { return `${i + 1}. (unreadable record)` }
    })
    const more = ids.length > shown.length ? `\n…and ${ids.length - shown.length} more` : ''
    await send(chatId, `📋 ${status} (${ids.length} total):\n\n` + lines.join('\n') + more)
    return res.status(200).send('OK')
  }

  // ── /mark <number> <status> ──
  if (text.startsWith('/mark')) {
    const parts = text.split(' ').slice(1)
    const num = parseInt(parts[0], 10)
    const status = parts[1]
    if (!num || !status || !LEAD_STATUSES.includes(status)) {
      await send(chatId, `Usage: /mark <number> <status>\nNumber = the [N] position from your last .txt report.\nStatuses: ${LEAD_STATUSES.join(', ')}`)
      return res.status(200).send('OK')
    }
    const { result: lastRaw } = await redis('GET', `lastfind:${chatId}`)
    if (!lastRaw) {
      await send(chatId, `No recent /find report to reference — run /find first.`)
      return res.status(200).send('OK')
    }
    let last
    try { last = JSON.parse(lastRaw) } catch { last = [] }
    const entry = last.find(e => e.index === num)
    if (!entry || !entry.dedup_id) {
      await send(chatId, `Couldn't find #${num} in your last report.`)
      return res.status(200).send('OK')
    }
    const { result: existingRaw } = await redis('HGET', 'leads:status', entry.dedup_id)
    let record = existingRaw ? JSON.parse(existingRaw) : { name: entry.name, phone: entry.phone, email: entry.email, score: entry.score, campaign: '' }
    const oldStatus = record.status || 'new'
    record.status = status
    record.updated = new Date().toISOString().slice(0, 16).replace('T', ' ')
    await redis('HSET', 'leads:status', entry.dedup_id, JSON.stringify(record))
    if (oldStatus !== status) {
      await redis('SREM', `status:${oldStatus}`, entry.dedup_id)
      await redis('SADD', `status:${status}`, entry.dedup_id)
    }
    await send(chatId, `✓ ${entry.name} marked as "${status}".`)
    return res.status(200).send('OK')
  }

  // ── /audit — view the command audit log ──
  if (/^\/clearjobs(@\w+)?$/.test(text)) {
    if (!isOwner) { await send(chatId, 'Owner only.'); return res.status(200).send('OK') }
    const { result: nJobs } = await redis('LLEN', 'jobs:find')
    const { result: nFb } = await redis('LLEN', 'jobs:find:fb')
    await redis('DEL', 'jobs:find')
    await redis('DEL', 'jobs:find:fb')
    await send(chatId, `🗑 Cleared the job queues: ${parseInt(nJobs) || 0} main job(s) + ${parseInt(nFb) || 0} PC-only FB job(s) removed. Stale jobs from the broken-token era are gone; new jobs queue normally.`)
    return res.status(200).send('OK')
  }

  if (text === '/audit') {
    const { result: entries } = await redis('LRANGE', 'audit:commands', 0, 49)
    if (!entries || !entries.length) {
      await send(chatId, 'Audit log is empty.')
      return res.status(200).send('OK')
    }
    const lines = entries.map(e => { try { const r = JSON.parse(e); return `${r.ts.slice(0, 16)} — ${r.user} — ${r.text}` } catch { return '(unreadable)' } })
    await send(chatId, `🧾 Last ${lines.length} commands:\n\n` + lines.join('\n'))
    return res.status(200).send('OK')
  }

  // ── /others ──
  if (text === '/others') {
    const filtered = await getFilteredOut(userId)
    if (!filtered.length) {
      await send(chatId, `No filtered links saved yet — these show up after a /scout run finds blacklisted domains.`)
      return res.status(200).send('OK')
    }
    const shown = filtered.slice(0, 30)
    const more = filtered.length > shown.length ? `\n…and ${filtered.length - shown.length} more` : ''
    await send(chatId, `🚫 Filtered links — ${filtered.length} total:\n\n` + shown.join('\n') + more)
    return res.status(200).send('OK')
  }

  // ── /black <url> ──
  if (text.startsWith('/black')) {
    const url = text.split(' ')[1]
    if (!url || !url.startsWith('http')) {
      await send(chatId, `Usage: /black <url to raw domain-list>\ne.g. /black https://example.com/list.txt`)
      return res.status(200).send('OK')
    }
    await send(chatId, `📥 Fetching blacklist...`)
    try {
      const controller = new AbortController()
      const t = setTimeout(() => controller.abort(), 8000)
      const r = await fetch(url, { signal: controller.signal, headers: { 'User-Agent': 'Mozilla/5.0' } })
      clearTimeout(t)
      if (!r.ok) { await send(chatId, `Fetch failed (HTTP ${r.status}).`); return res.status(200).send('OK') }
      const domains = parseBlacklistText(await r.text())
      if (!domains.length) { await send(chatId, `No parseable domains found.`); return res.status(200).send('OK') }
      const added = await addToBlacklist(domains)
      await send(chatId, `✓ Blacklist updated: ${added} domain(s) added.`)
    } catch (e) { await send(chatId, `Couldn't fetch that URL.`) }
    return res.status(200).send('OK')
  }

  // ── /scoutlist <url> ──
  if (text.startsWith('/scoutlist')) {
    const url = text.split(' ')[1]
    if (!url || !url.startsWith('http')) {
      await send(chatId, `Usage: /scoutlist <url to raw domain-list>\ne.g. /scoutlist https://example.com/list.txt`)
      return res.status(200).send('OK')
    }
    await send(chatId, `📥 Fetching domain list...`)
    try {
      const controller = new AbortController()
      const t = setTimeout(() => controller.abort(), 8000)
      const r = await fetch(url, { signal: controller.signal, headers: { 'User-Agent': 'Mozilla/5.0' } })
      clearTimeout(t)
      if (!r.ok) { await send(chatId, `Fetch failed (HTTP ${r.status}).`); return res.status(200).send('OK') }
      const domains = parseBlacklistText(await r.text())
      if (!domains.length) { await send(chatId, `No parseable domains found.`); return res.status(200).send('OK') }
      const rawLinks = domains.map(d => `https://${d}`)
      const q = await getUserQueue(userId)
      q.pendingSearch = { rawLinks, label: 'domain list', isDirectList: true }
      q.awaitingLeadCount = true
      await saveUserQueue(userId, q)
      await send(chatId, `✓ Parsed ${rawLinks.length} domains. How many to check? Reply with a number (max 300).`)
    } catch (e) { await send(chatId, `Couldn't fetch that URL.`) }
    return res.status(200).send('OK')
  }

  // ── /scout ──
  if (text === '/scout') {
    const platform = await getScoutPlatform(userId)
    const p = PLATFORMS[platform] || PLATFORMS.shopify
    const keyboard = Object.entries(SAVED_SEARCHES).map(([key, s]) =>
      [{ text: scoutSearchLabel(s, platform), callback_data: `scout_${key}` }]
    )
    keyboard.push([{ text: '✏️ Custom search term', callback_data: 'scout_custom' }])
    const platNote = platform && platform !== 'shopify'
      ? `\n\n🏬 Platform: ${p.emoji} ${p.name} — every option below searches ${platform === 'all' ? 'ALL online stores across every platform (Shopify + Wix + Etsy)' : 'stores built with ' + p.name}. Switch under 🏬 Online Stores in the menu.`
      : ''
    await sendKeyboard(chatId, `Which search do you want to run?${platNote}\n\n(build v12 — platform fix · email verification · all-links summary)`, keyboard)
    return res.status(200).send('OK')
  }

  // ── /hunt [lovable|framer|all] [count] — AI Site Hunter ──
  // Free public reads (crt.sh + the sites themselves), like /newuk — no
  // session, no credit spent; only the result COUNT follows the tier caps.
  if (/^\/hunt(@\w+)?(\s|$)/.test(text)) {
    const parts = text.split(/\s+/).slice(1)
    const srcKey = (parts[0] || '').toLowerCase()
    const n = Math.min(Math.max(parseInt(parts[1]) || 10, 1), 50)
    if (AI_HUNT_SOURCES[srcKey]) {
      const huntTier = isOwner ? 'owner' : await tierOf(userId)
      const huntCap = huntTier === 'onetime' ? FREE_RESULT_CAP : huntTier === 'daily' ? DAILY_RESULT_CAP : null
      const want = huntCap ? Math.min(n, huntCap) : n
      if (huntCap && n > huntCap) {
        await send(chatId, `🎟️ Free accounts see up to ${huntCap} leads per hunt — hunting ${want} instead of ${n}. Get a pass (/access) for up to 50.`)
      }
      return await startAiHunt(chatId, userId, srcKey, want)
    }
    // No/invalid builder -> open the same button screen as 🤖 AI-Built Sites
    const s = screenFor('aihunter', isOwner, hasAccess)
    await tgCall('sendMessage', { chat_id: chatId, text: s.text, parse_mode: 'HTML',
      reply_markup: { inline_keyboard: s.kb }, disable_web_page_preview: true })
    return res.status(200).send('OK')
  }

  // ── /check <url> — deep single-site AI analysis ──
  if (/^\/check(@\w+)?(\s|$)/.test(text)) {
    const url = text.replace(/^\/check(@\w+)?\s*/, '').trim()
    if (url) {
      await sendAiSiteReport(chatId, url)
      return res.status(200).send('OK')
    }
    const q = await getUserQueue(userId)
    q.awaitingHuntUrl = true
    await saveUserQueue(userId, q)
    await send(chatId, `🔬 Send me the URL of the site you want deep-checked (e.g. https://some-site.com).\n\nI'll crawl every page top-to-bottom and write the full AI dossier: business breakdown, weaknesses, the likely prompt, rebuild plan and a ready-to-send pitch DM.`)
    return res.status(200).send('OK')
  }

  // ── /fb — Facebook people/pages search (same screen as the 📘 menu button) ──
  if (/^\/fb(@\w+)?(\s|$)/.test(text)) {
    await showScreen(chatId, null, 'fb', isOwner, hasAccess)
    return res.status(200).send('OK')
  }

  // ── /country XX [YY ZZ...] — set country filters for BOTH hunters ──
  // Store searches: MULTI — every code you list is accepted (a store passes
  // if it provably sells to ANY of them). AI hunts: single — when you pass
  // exactly one code it sets the hunt filter too; with several, hunts stay
  // as they were (they're one-country by design).
  if (/^\/country(@\w+)?(\s|$)/.test(text)) {
    const arg = text.replace(/^\/country(@\w+)?\s*/, '').trim().toLowerCase()
    const scoutSel = await getScoutCountries(userId)
    if (!arg) {
      const popular = 'NG 🇳🇬 · US 🇺🇸 · UK 🇬🇧 · IN 🇮🇳 · GH 🇬🇭 · KE 🇰🇪 · ZA 🇿🇦 · PH 🇵🇭 · DE 🇩🇪 · BR 🇧🇷 · CA 🇨🇦 · AU 🇦🇺'
      await send(chatId,
        `🌍 Country filters right now:\n` +
        `• 🏬 Online-store searches: ${scoutSel.length ? scoutSel.map(c => STORE_COUNTRY_LABELS[c]).join(' / ') : 'Any country'}\n` +
        `• 🤖 AI hunts: ${(await getHuntCountry(userId)) === 'any' ? 'Any country' : COUNTRY_LABELS[(await getHuntCountry(userId)).toUpperCase()]}\n\n` +
        `Set them with one or more codes:\n/country NG\n/country NG US GH   ← multi-select for store searches\n/country US         ← a single code also sets the AI-hunt filter\n\n` +
        `Popular: ${popular}\n\n` +
        `Detection uses the site's domain ending (.ng, .co.uk…), the phone numbers it prints (+234, +44…), store currency (₦ £ € R$…) and page content.\n` +
        `/country any removes every country filter.`)
      return res.status(200).send('OK')
    }
    if (arg === 'any' || arg === 'all') {
      await setScoutCountries(userId, [])
      await redis('SET', `hunt:country:${userId}`, 'any', 'EX', 43200)
      await send(chatId, `🌍 All country filters removed — store searches AND AI hunts scan every country again.`)
      return res.status(200).send('OK')
    }
    const codes = [...new Set(arg.toUpperCase().split(/[\s,]+/).filter(Boolean))]
    const valid = codes.filter(c => STORE_COUNTRY_LABELS[c])
    if (!valid.length) {
      await send(chatId, `❓ Unknown country code(s) "${codes.join(' ')}". Use 2-letter codes like /country NG, /country US, /country UK — or /country any to remove the filters.`)
      return res.status(200).send('OK')
    }
    await setScoutCountries(userId, valid)
    if (valid.length === 1) await redis('SET', `hunt:country:${userId}`, valid[0].toLowerCase(), 'EX', 43200)
    const cLbl = valid.map(c => STORE_COUNTRY_LABELS[c]).join(' / ')
    await send(chatId,
      `🌍 Country filter set: ${cLbl} (auto-expires after 12h).\n` +
      `• 🏬 Online-store searches now accept ANY of these countries — matched by domain ending, phone numbers, store currency (₦, £, €, R$…) and page content.` +
      (valid.length === 1 ? `\n• 🤖 AI hunts now also target ${COUNTRY_LABELS[valid[0]]}.` : `\n• 🤖 AI hunts stay single-country — send /country XX with one code if you want to filter them too.`))
    return res.status(200).send('OK')
  }

  // ══════════════════════════════════════════════
  //  MAIN MESSAGE FLOW (lock protected)
  // ══════════════════════════════════════════════

  const locked = await acquireLock(userId)
  if (!locked) {
    if (isAutoWake) {
      // The previous round is still running — nudge ourselves again instead
      // of messaging the user; the wake:runs cap keeps this bounded.
      await scheduleAutoWake(chatId, userId, 'busy')
    } else {
      await send(chatId, '⏳ Still working on your last request — one sec.')
    }
    return res.status(200).send('OK')
  }

  try {
    const userQueue = await getUserQueue(userId)

    // ── Answering a gift quiz question ──
    if (userQueue.answeringGift && text) {
      const gid = userQueue.answeringGift
      userQueue.answeringGift = null
      await saveUserQueue(userId, userQueue)
      await answerGift(chatId, userId, gid, text)
      return res.status(200).send('OK')
    }

    // ── Awaiting pasted company list for /findco ──
    if (userQueue.awaitingCompanyList) {
      const companies = parseCompanyLines(text)
      userQueue.awaitingCompanyList = false
      await saveUserQueue(userId, userQueue)
      if (!companies.length) {
        await send(chatId, `Couldn't parse any companies from that. One per line, e.g.:\n  Acme Ltd, London\n  WidgetCo, Manchester\nSend /findco to try again.`)
        return res.status(200).send('OK')
      }
      return await postDiscoveryJob(chatId, userId, companies)
    }

    // ── Awaiting review cap for /find ──
    if (userQueue.awaitingReviewCap) {
      if (text.includes('\n') || text.length > 30) {
        await send(chatId, `That doesn't look like a review cap — reply with just a number (e.g. 200) or "skip".`)
        return res.status(200).send('OK')
      }
      const raw = text.trim().toLowerCase()
      let reviewCap = null
      if (raw !== 'skip' && raw !== 'no' && raw !== 'none' && raw !== '0') {
        const n = parseInt(raw.replace(/[^0-9]/g, ''), 10)
        if (!n || n < 1) {
          await send(chatId, `Reply with just a number (e.g. 200), or "skip" for no limit.`)
          return res.status(200).send('OK')
        }
        reviewCap = n
      }
      const job = userQueue.pendingFindJob
      userQueue.awaitingReviewCap = false
      userQueue.pendingFindJob = null
      await saveUserQueue(userId, userQueue)
      if (!job) {
        await send(chatId, `Something went wrong — run /find again.`)
        return res.status(200).send('OK')
      }
      // queueJob attaches user_id (and byoc:true only for genuine BYOC users) —
      // free/trial users borrow the owner's shared gm_cookies.json, BYOC users
      // get their own session and their own hourly search budget.
      const tier = await tierOf(userId)
      // A free search (lifetime trial, or the once-a-day follow-on) is capped —
      // unlimited is what the paid pass is for.
      const cap = tier === 'onetime' ? await resultCapFor(userId, FREE_RESULT_CAP) : tier === 'daily' ? DAILY_RESULT_CAP : null
      let count = job.count
      let capped = false
      if (cap && count > cap) {
        count = cap
        capped = true
      }
      const payload = {
        chat_id: chatId, city: job.city, niche: job.niche,
        count, review_cap: reviewCap,
        sample_mode: !!job.sampleMode,
        include_seen: !!job.includeSeen,
        job_id: `find-${Date.now()}`
      }
      const queued = await queueJob(chatId, userId, payload, `${job.niche} in ${job.city}`)
      if (!queued) return res.status(200).send('OK')
      const dispatched = await triggerGithubWorkflow()
      await send(chatId,
        `✅ Job posted: ${job.niche} in ${job.city} (max ${count}` +
        `${reviewCap ? `, review cap ${reviewCap}` : ', no review cap'}` +
        `${job.sampleMode ? ', SAMPLE mode' : ''}` +
        `${job.includeSeen ? ', including previously-seen' : ''})\n\n` +
        (capped ? `🎟️ You're on the free trial — searches are capped at ${cap} results (you asked for ${job.count}), ` +
                  `so this run returns ${cap}. ${tier === 'daily' ? RESULTS_ARE_YOURS_LINE + ' ' : ''}` +
                  `Get a pass (/access) for unlimited runs and bigger batches.\n\n` : '') +
        (dispatched
          ? `⚡ Starting now — first results land here within a couple of minutes.\n`
          : `⏳ Queued — it starts automatically on the next pass.\n`) +
        `\n⏱️ Give it a few minutes — every lead is gathered live, right now, just for you. ` +
        `Nothing is served from an old database: each business is found fresh, then its real website is ` +
        `opened and checked for email, booking, socials and speed, one by one. ` +
        `Results land here in batches, plus downloadable .txt/.html reports at the end.`
      )
      return res.status(200).send('OK')
    }

    // ── Awaiting custom search query ──
    if (userQueue.awaitingCustomQuery) {
      const platform = await getScoutPlatform(userId)
      const platPrefix = (platform && platform !== 'shopify' && platform !== 'all' && PLATFORMS[platform]) ? `${PLATFORMS[platform].emoji} ${PLATFORMS[platform].name} · ` : ''
      userQueue.awaitingCustomQuery = false
      // v9: custom niche = broad platform pool + your word matched against the
      // live product catalog (title filtering missed most real stores).
      const customTerm = text.trim().slice(0, 40).toLowerCase()
      userQueue.pendingSearch = {
        query: buildPlatformQuery('page.domain:myshopify.com', platform),
        label: `${platPrefix}Custom: "${customTerm}"`,
        platform,
        nicheTerms: [[customTerm]],
      }
      userQueue.awaitingScoutMonth = true
      await saveUserQueue(userId, userQueue)
      await sendKeyboard(chatId, `${platPrefix}Custom search: "${text.slice(0, 80)}" — which month and year should I pull from?`, monthPickerKeyboard())
      return res.status(200).send('OK')
    }

    // ── Custom Scout date: year → month → day → optional backward range ──
    if (userQueue.awaitingCustomDate && userQueue.customDate) {
      const cd = userQueue.customDate
      if (cd.step === 'mode') {
        await send(chatId, 'Tap One exact day or Range counting backward on the date buttons above.')
        return res.status(200).send('OK')
      }
      if (cd.step === 'year') {
        const year = Number(text.trim())
        if (!/^\d{4}$/.test(text.trim()) || year < 2000 || year > new Date().getUTCFullYear()) {
          await send(chatId, `Type a valid four-digit year from 2000 to ${new Date().getUTCFullYear()}.`)
          return res.status(200).send('OK')
        }
        cd.year = year; cd.step = 'month'
        await saveUserQueue(userId, userQueue)
        await send(chatId, 'Step 2: type the MONTH — a number 1–12 or a name such as October.')
        return res.status(200).send('OK')
      }
      if (cd.step === 'month') {
        const rawMonth = text.trim().toLowerCase()
        const namedMonth = MONTH_NAMES.findIndex(name => name.toLowerCase() === rawMonth || name.slice(0, 3).toLowerCase() === rawMonth)
        const month = namedMonth >= 0 ? namedMonth + 1 : Number(rawMonth)
        if (!Number.isInteger(month) || month < 1 || month > 12) {
          await send(chatId, 'Type a month from 1–12, or its name (for example, 10 or October).')
          return res.status(200).send('OK')
        }
        cd.month = month; cd.step = 'day'
        await saveUserQueue(userId, userQueue)
        await send(chatId, `Step 3: type the DAY of ${MONTH_NAMES[month - 1]} ${cd.year}.`)
        return res.status(200).send('OK')
      }
      if (cd.step === 'day') {
        const day = Number(text.trim())
        const iso = validIsoDay(cd.year, cd.month, day)
        if (!iso) {
          await send(chatId, `That is not a real day in ${MONTH_NAMES[cd.month - 1]} ${cd.year}. Type a valid day number.`)
          return res.status(200).send('OK')
        }
        cd.to = iso
        if (cd.mode === 'range') {
          cd.step = 'rangeDays'
          await saveUserQueue(userId, userQueue)
          await send(chatId, `↩️ Range end: ${iso}.\n\nHow many days in total, counting backward and INCLUDING this end date? Type 2–30.\nExample: 5 days ending on the 10th = the 6th through the 10th.`)
          return res.status(200).send('OK')
        }
        cd.from = iso
      } else if (cd.step === 'rangeDays') {
        const days = Number(text.trim())
        if (!/^\d+$/.test(text.trim()) || days < 2 || days > 30) {
          await send(chatId, 'Type a whole number from 2–30. The range includes the selected end date.')
          return res.status(200).send('OK')
        }
        cd.from = new Date(Date.parse(cd.to + 'T00:00:00Z') - (days - 1) * 86400000).toISOString().slice(0, 10)
      } else if (cd.step !== 'day') {
        await send(chatId, 'That date step could not be read. Send /cancel, then start /scout again.')
        return res.status(200).send('OK')
      }
      const windowError = customDateWindowError(cd.from, cd.to)
      if (windowError) {
        await send(chatId, windowError + (cd.mode === 'range' ? '\n\nType a shorter number of days, or /cancel to start over.' : '\n\nType a different day, or /cancel to start over.'))
        return res.status(200).send('OK')
      }
      userQueue.pendingSearch.month = null
      userQueue.pendingSearch.dateRange = { from: cd.from, to: cd.to }
      userQueue.awaitingCustomDate = false
      userQueue.customDate = null
      userQueue.awaitingScoutMonth = false
      userQueue.awaitingLeadCount = true
      await saveUserQueue(userId, userQueue)
      await send(chatId, `✅ Date set: ${dateRangeLabel(userQueue.pendingSearch.dateRange)}.\n\nHow many NEW leads? Reply with a number (max 300).`)
      return res.status(200).send('OK')
    }

    // ── Awaiting lead count ──
    if (userQueue.awaitingLeadCount) {
      const n = parseInt(text.replace(/[^0-9]/g, ''), 10)
      if (!n || n < 1) { await send(chatId, `Reply with just a number, e.g. 30.`); return res.status(200).send('OK') }
      // A free (trial/daily) search shares the same cap as /find and /findco — capped
      // here, up front, so there's no "ask for 50, silently get 5" surprise later.
      const scoutTier = isOwner ? 'owner' : await tierOf(userId)
      const scoutCap = scoutTier === 'onetime' ? await resultCapFor(userId, FREE_RESULT_CAP) : scoutTier === 'daily' ? DAILY_RESULT_CAP : null
      const wantCount = Math.min(n, scoutCap || 300)
      if (scoutCap && n > scoutCap) {
        await send(chatId, `🎟️ You're on the free trial — capped at ${scoutCap} leads per search, so I'll search for ${scoutCap} instead of ${n}. Get a pass (/access) for up to 300.`)
      }
      userQueue.awaitingLeadCount = false
      userQueue.pendingSearch.wantCount = wantCount
      // If the user already pinned a date window (Last 7/14/30 days, This month,
      // or a custom day/range), that window IS the freshness rule — the urlscan
      // date:[from TO to] filter in the query enforces it strictly. Asking
      // "how fresh should the stores be" again would be a redundant second
      // question, so skip it and go straight to the password-store question.
      // Only "Any time" searches (and direct link lists) still need an age filter.
      const s0 = userQueue.pendingSearch
      const windowChosen = !s0.isDirectList && !!(s0.dateRange || (s0.month && s0.month !== 'any'))
      if (windowChosen) {
        s0.freshDays = null
        userQueue.awaitingFreshFilter = false
        userQueue.awaitingScoutAgeGate = true
        await saveUserQueue(userId, userQueue)
        const chosenScope = s0.dateRange ? dateRangeLabel(s0.dateRange) : ymLabel(s0.month)
        // The urlscan window filters when stores were last SCANNED, not when
        // they were created — an old store scanned inside the window still
        // matches. Offer the strict real-age gate here (root cause of the
        // "1000-day-old store in a 5-day window" reports).
        await sendKeyboard(chatId,
          `✅ Got it — ${wantCount} leads, strictly from ${chosenScope}.\n\n` +
          `Heads-up: that window filters when stores were last SCANNED — an old store scanned inside your window still matches it.\n\n` +
          `Want me to also enforce the window on the store's REAL age (its first-ever certificate)?`, [
          [{ text: '🆕 Only stores born in this window', callback_data: 'scoutagegate:enforce' }],
          [{ text: '♻️ Any store age (faster)', callback_data: 'scoutagegate:any' }]
        ])
        return res.status(200).send('OK')
      }
      userQueue.awaitingFreshFilter = true
      await saveUserQueue(userId, userQueue)
      await sendKeyboard(chatId, `🌱 How fresh should the stores be?\n\nI keep checking until I have ${wantCount} that pass this — old stores get skipped, not counted.`, [
        [{ text: '🌱 Brand new (≤30 days)', callback_data: 'scoutfresh:30' },
         { text: '🌱 Under 3 months (≤90 days)', callback_data: 'scoutfresh:90' }],
        [{ text: '🌱 Under a year (≤365 days)', callback_data: 'scoutfresh:365' },
         { text: '🌍 Any age', callback_data: 'scoutfresh:any' }]
      ])
      return res.status(200).send('OK')
    }

    // ── Final Scout filter: show all, or require one real social platform ──
    if (userQueue.awaitingSocialFilter) {
      const aliases = { linkedin: 'linkedin', facebook: 'facebook', instagram: 'instagram', ig: 'instagram', x: 'x', twitter: 'x' }
      const choice = text.trim().toLowerCase()
      const requiredSocial = aliases[choice] || null
      if (choice !== 'all' && !requiredSocial) {
        await send(chatId, 'Type ALL, LinkedIn, Facebook, Instagram, or X. A chosen platform is required on every returned store.')
        return res.status(200).send('OK')
      }
      const search = userQueue.pendingSearch
      search.requiredSocial = requiredSocial
      userQueue.awaitingSocialFilter = false
      userQueue.awaitingScoutCountry = true
      await saveUserQueue(userId, userQueue)
      await sendKeyboard(chatId,
        `✅ Social filter set: ${requiredSocial ? (requiredSocial === 'x' ? 'X' : requiredSocial[0].toUpperCase() + requiredSocial.slice(1)) + ' — required on every store' : 'any social'}` +
        `\n\n🌍 Last filter — pick the country/countries the stores should sell to.\nTap to toggle (✅ = selected — pick as many as you like, e.g. NG + US + GH), then press Done. ` +
        `I read the country off each page: prices (£/€/₦…), phone prefixes, language, addresses. Stores I can't place are KEPT, not dropped.`,
        scoutCountryKeyboard(await getScoutCountries(userId)))
      return res.status(200).send('OK')
    }

    // ── Country answer for a store search (typed instead of tapped) ──
    if (userQueue.awaitingScoutCountry) {
      const low = text.trim().toLowerCase()
      if (low === 'any' || low === 'all' || low === 'none') {
        await setScoutCountries(userId, [])
        return await launchScoutFromPending(chatId, userId)
      }
      const codes = [...new Set((text.toUpperCase().match(/\b[A-Z]{2}\b/g) || []))]
      const valid = codes.filter(c => STORE_COUNTRY_LABELS[c])
      if (!valid.length) {
        await send(chatId, 'Type one or more country codes like US, UK, NG, GH — or tap the buttons above and press Done. "any" = every country.')
        return res.status(200).send('OK')
      }
      await setScoutCountries(userId, valid)
      return await launchScoutFromPending(chatId, userId)
    }

    // ── Awaiting a URL for the AI Site Hunter deep check ──
    if (userQueue.awaitingHuntUrl) {
      userQueue.awaitingHuntUrl = false
      await saveUserQueue(userId, userQueue)
      await sendAiSiteReport(chatId, text)
      return res.status(200).send('OK')
    }

    // ── File upload: .txt of links, OR a cookie export (.json/.txt) ──
    if (doc) {
      const fname = doc.file_name || ''
      if (fname && !fname.endsWith('.txt') && !/\.json$/i.test(fname)) {
        await send(chatId, 'Only .txt and .json files are supported.')
        return res.status(200).send('OK')
      }
      await send(chatId, '📄 Reading file...')
      const content = await getFileContent(doc.file_id)
      // Cookie export? Store it as THIS user's session instead of scanning links.
      const sniffed = sniffCookies(content)
      if (sniffed) {
        const arr = JSON.parse(content)
        const exp = cookieExpiry(arr)
        await redis('SET', `cookies:${userId}:google`, content)
        await redis('SET', `cookies:${userId}:meta`, JSON.stringify({
          saved_at: Math.floor(Date.now() / 1000), expires: exp, count: arr.length }))
        await send(chatId,
          `🔌 Your own connection is saved — /findco and /find now run privately through your account.\n` +
          `${arr.length} session entries, active until ${exp ? new Date(exp * 1000).toISOString().slice(0, 10) : 'unknown'}.\n\n` +
          `Re-send this file anytime to refresh (sessions expire every few weeks). Send /access to check status.`)
        return res.status(200).send('OK')
      }
      const extraBlacklistSet = await getExtraBlacklistSet()
      const rawLinks = extractAndCleanLinks(content, extraBlacklistSet)
      return await startBatchJob(chatId, userId, rawLinks, `file (${rawLinks.length} links)`, null, null, true)
    }

    // ── /autopitch ──
    if (text === '/autopitch') {
      const usable = userQueue.results.filter(r => r.status === 'OK' && r.email !== 'no email' && (r.score || 0) >= 70)
      if (!usable.length) {
        await send(chatId, `No 70+ scored leads with emails yet. Run /scout first.`)
        return res.status(200).send('OK')
      }
      const niche = (userQueue.label || '').replace(/ niche$/i, '').toLowerCase() || 'ecommerce'
      const messages = usable.map(r => personalizedMessage(r, niche))
      await sendFinalPairs(chatId, usable, messages)
      userQueue.awaitingMessages = false
      userQueue.pending = []
      userQueue.results = []
      userQueue.messages = []
      await saveUserQueue(userId, userQueue)
      return res.status(200).send('OK')
    }

    // ── A pasted UK company list is never an outreach message ──
    if (userQueue.awaitingMessages && /company-information\.service\.gov\.uk|Incorporated:/i.test(text)) {
      const companies = parseCompanyLines(text)
      if (companies.length) {
        userQueue.awaitingMessages = false
        await saveUserQueue(userId, userQueue)
        return await postDiscoveryJob(chatId, userId, companies)
      }
    }

    // ── Awaiting outreach messages ──
    // A live run outranks this collector: an AI hunt still digging (or a deep
    // search the user explicitly started) has the bot's promise "send anything
    // and I'll keep going" — that ping must never be eaten as an outreach
    // message for a stale, already-finished batch (the "Got 4 message(s).
    // Need 46 more" hijack).
    const huntAlive = !!(userQueue.aiHunt && !userQueue.aiHunt.done)
    const deepAlive = !!(userQueue.deepQ && userQueue.deepQ.started && userQueue.deepIdx < userQueue.deepQ.urls.length)
    if (userQueue.awaitingMessages && !huntAlive && !deepAlive) {
      const withEmail = userQueue.results.filter(r => r.email !== 'no email')
      const parts = text.split('/').map(s => s.trim()).filter(Boolean)
      userQueue.messages.push(...parts)
      await saveUserQueue(userId, userQueue)
      const have = userQueue.messages.length
      const need = withEmail.length
      if (have < need) {
        await send(chatId, `Got ${have} message(s). Need ${need - have} more (separate with /).`)
        return res.status(200).send('OK')
      }
      await sendFinalPairs(chatId, withEmail, userQueue.messages)
      userQueue.awaitingMessages = false
      userQueue.pending = []
      userQueue.results = []
      userQueue.messages = []
      await saveUserQueue(userId, userQueue)
      return res.status(200).send('OK')
    }

    // ── Resume whatever is in progress (a deep search the user started, a
    // live AI hunt, or a scout still short of its target). Same dispatcher
    // the keep-alive ping uses — any message or callback continues the run.
    const resumedWork = await resumeQueuedWork(chatId, userId, userQueue)
    if (resumedWork) return resumedWork

    // Re-offer outreach collection only for users who never moved on to AI
    // hunts — once a hunt session exists, an idle ping must land on the menu,
    // never resurrect this collector (it ate hunt pings as outreach drafts).
    if (userQueue.results.length > 0 && !userQueue.awaitingMessages && userQueue.done && !userQueue.aiHunt) {
      await unwatchUser(userId)
      const withEmail = userQueue.results.filter(r => r.email !== 'no email')
      userQueue.awaitingMessages = true
      await saveUserQueue(userId, userQueue)
      await send(chatId, `✓ All done! ${userQueue.results.length} processed, ${withEmail.length} have emails.\n\nSend outreach messages separated by /. Need ${withEmail.length}.`)
      return res.status(200).send('OK')
    }

    await send(chatId, 'Send a .txt file of links, use /scout to search stores, /find for local businesses, or /fresh to watch for brand-new stores.')
    return res.status(200).send('OK')
  } finally {
    await releaseLock(userId)
  }
}


